"""Read-only capacity evidence. Deep scans are explicit boundary measurements only."""

from __future__ import annotations

import math
import os
import re
import sqlite3
import time
from collections import Counter, defaultdict
from collections.abc import Generator
from typing import Any

from . import catalogue_service, priority_ack, runtime_resources
from .backup_space import measure as measure_backup_space
from .config import (
    CLOSED_CANDLE_GRACE_MS,
    METADATA_REFRESH_SECONDS,
    SOURCE_REFRESH_GRACE_SECONDS,
    TICKER_REFRESH_SECONDS,
)
from .events import PREFIX, History
from .history_codec import Codec
from .queue_health import snapshot as queue_snapshot
from .storage import StateError, Store, json_payload
from .storage_meter import measure_indexes, report

DAY_MS = 86_400_000
# Packet reads retain compact membership metadata instead of a set per cohort.
# Size the separate defensive population bound for two boundaries of the live 24h run.
CATALOGUE_MEMBERSHIPS = 150_000
LEGACY_MEMBERSHIPS = 100_000
DETAILS = {
    "event",
    "event-head",
    "episode",
    "episode-head",
    "outcome",
    "outcome-head",
    "comparison",
    "comparison-head",
}
COHORT_FIELDS = (
    "day",
    "detector",
    "version",
    "settings",
    "profile",
    "market",
    "timeframe",
    "instrument",
    "universe",
    "direction",
    "horizon",
    "methodology",
)


def boundary_blockers(value: dict[str, Any]) -> list[str]:
    """Missing/partial evidence is never a complete clean boundary."""
    reasons = []
    for name, expected in (
        ("runtime_ledger", "MEASURED"),
        ("prospective_cohorts", "MEASURED_PROSPECTIVE"),
        ("quality_actual", "MEASURED"),
        ("physical_snapshot", "PASS"),
    ):
        if value.get(name, {}).get("state") != expected:
            reasons.append("BOUNDARY_" + name.upper() + "_INCOMPLETE")
    if (
        value.get("storage", {}).get("catalogue_layout", {}).get("state") == "MIXED_DOMAIN_CATALOGUE"
        and value.get("runtime_ledger", {}).get("catalogue", {}).get("state") != "MEASURED"
    ):
        reasons.append("BOUNDARY_CATALOGUE_LEDGER_INCOMPLETE")
    if (
        value.get("storage", {}).get("numeric_layout", {}).get("frame_mode") is not None
        and value.get("runtime_ledger", {}).get("numeric_frames", {}).get("state") != "MEASURED"
    ):
        reasons.append("BOUNDARY_NUMERIC_FRAME_LEDGER_INCOMPLETE")
    if (
        value.get("storage", {}).get("shared_record_layout", {}).get("installed")
        and value.get("runtime_ledger", {}).get("shared_records", {}).get("state") != "MEASURED"
    ):
        reasons.append("BOUNDARY_SHARED_RECORD_LEDGER_INCOMPLETE")
    accounting = value.get("physical_page_accounting")
    if accounting is not None and accounting.get("state") != "MEASURED":
        reasons.append("BOUNDARY_DATABASE_PAGE_ACCOUNTING_INCOMPLETE")
    if not re.fullmatch(r"[0-9a-f]{40}", value.get("source_revision", "")):
        reasons.append("BOUNDARY_SOURCE_UNSET")
    generation = value.get("history_generation") or {}
    instance = value.get("runtime_instance") or {}
    if not generation.get("id") or not instance.get("id"):
        reasons.append("BOUNDARY_IDENTITY_UNSET")
    revision = value.get("configuration_revision")
    if type(revision) is not int or revision < 1:
        reasons.append("BOUNDARY_CONFIGURATION_UNSET")
    return reasons


def namespace(key: str) -> str:
    return key[len(PREFIX) :].split(":", 1)[0] if key.startswith(PREFIX) else key.split(":", 1)[0]


def lifetime(kind: str, detail_days: int, candle_days: int) -> str:
    if kind in DETAILS or kind in {"decision", "history", "episode-event"}:
        return f"event detail TTL{detail_days}d; linked episodes survive only retained members"
    if kind in {"outcome-job", "comparison-job", "hold"}:
        return "delete on completion; unfinished bounded by parent event detail TTL"
    if kind in {"analytics-gap", "outbox", "agent", "digest-outbox"}:
        return "terminal receipt1d; retry/pending bounded by event deadline/explicit delivery expiry"
    if kind in {"condition", "condition-state", "diagnostic", "oi-attempt"}:
        return f"per-stream state, candle TTL{candle_days}d renewal, not one retained row per observation"
    return (
        "singleton/per-stream index or parent-bound service; inspect lifecycle, no blanket annual multiplier"
    )


def runtime_ledger(store: Store, seconds: float = 50) -> dict[str, Any]:
    """Sequential transient rowid scan; no durable rowid cursor or SQL temp sort."""
    from .runtime_meter import read

    measured = read(store.db)
    deadline = time.monotonic() + seconds
    counts: dict[str, dict[str, int]] = measured or {}
    cursor: int | None = None
    complete = measured is not None
    catalogue: dict[str, Any] = {"state": "NOT_MEASURED"}
    numeric: dict[str, Any] = {"state": "NOT_MEASURED"}
    shared: dict[str, Any] = {"state": "NOT_MEASURED"}
    store.db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    try:
        while not complete and time.monotonic() < deadline:
            rows = store.db.execute(
                "SELECT rowid,key,CASE typeof(payload_json) WHEN 'blob' THEN length(payload_json) "
                "ELSE length(CAST(payload_json AS BLOB)) END FROM runtime WHERE rowid"
                + (">=?" if cursor is None else ">?")
                + " ORDER BY rowid LIMIT 4096",
                (-(2**63) if cursor is None else cursor,),
            ).fetchall()
            for rid, key, size in rows:
                entry = counts.setdefault(namespace(key), {"records": 0, "key_bytes": 0, "payload_bytes": 0})
                entry["records"] += 1
                entry["key_bytes"] += len(key.encode())
                entry["payload_bytes"] += size
                cursor = rid
            if len(rows) < 4096:
                complete = True
                break
        if complete:
            from .catalogue_accounting import measure as catalogue_ledger

            catalogue = catalogue_ledger(store, counts)
            from .numeric_frame_work import measure as numeric_ledger

            numeric = numeric_ledger(store.db, deadline, store.cached_bytes)
            from .shared_record_work import verify as shared_ledger

            shared = shared_ledger(store.db, deadline)
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_INTERRUPT:
            raise
        complete = False
    finally:
        store.db.set_progress_handler(None, 0)
    settings = store.archived_settings()
    public_counts = catalogue.get(
        "public_namespace_records", {key: value["records"] for key, value in counts.items()}
    )
    return {
        "state": "MEASURED" if complete else "PARTIAL_BUDGET",
        "numeric_frames": numeric,
        "shared_records": shared,
        "method": "TRANSACTIONAL_NAMESPACE_COUNTERS_AFTER_COMPLETE_FINITE_SCAN"
        if measured is not None
        else "BOUNDED_EXPLICIT_ROWID_SCAN",
        "namespaces": {
            k: {**v, "lifetime": lifetime(k, settings.detail_retention_days, settings.candle_retention_days)}
            for k, v in counts.items()
        },
        "records_scanned": 0 if measured is not None else sum(v["records"] for v in counts.values()),
        "records_accounted": sum(v["records"] for v in counts.values()),
        "catalogue": catalogue,
        "scope": "runtime snapshot; encoded values and UTF8 keys only; NOT physical pages/indexes",
        "partial_cursor": None if complete else cursor,
        "revision_multiplicity": {
            kind: {
                "revisions": public_counts.get(kind, 0),
                "heads": public_counts.get(kind + "-head", 0),
                "revisions_per_head": public_counts.get(kind, 0) / public_counts[kind + "-head"]
                if public_counts.get(kind + "-head")
                else None,
            }
            for kind in ("event", "episode", "outcome", "comparison")
        },
    }


def comparator_sample(store: Store, limit: int = 128) -> dict[str, Any]:
    history = History(store)
    from itertools import islice

    keys = list(islice(store.scan_runtime(PREFIX + "comparison:"), limit))
    sizes: Counter[int] = Counter()
    nonempty: Counter[str] = Counter()
    for key, _ in keys:
        value = history.metadata(key[len(PREFIX) :])
        samples = value.get("samples", [])
        sizes[len(samples)] += 1
        if samples:
            # Hash exact numerical samples, not envelope/event IDs or the empty set.
            import hashlib

            from .storage import encode

            nonempty[hashlib.sha256(encode(samples).encode()).hexdigest()] += 1
    return {
        "n": len(keys),
        "sample_sizes": dict(sizes),
        "distinct_nonempty_sets": len(nonempty),
        "repeated_nonempty_observations": sum(n - 1 for n in nonempty.values()),
        "kind": "BOUNDED_LEXICOGRAPHIC_NOT_RANDOM; public metadata, not encoded-byte attribution",
        "empty_sets_are_not_dedup_evidence": True,
    }


def _catalogue_episode_membership(
    store: Store, history: History, deadline: float
) -> tuple[bool, str, int, int, int, dict[tuple[Any, ...], int], set[float]]:
    """Aggregate by episode after reading each retained packet at most once per namespace."""
    import json
    from contextlib import closing
    from functools import lru_cache

    from .catalogue_reader import cohort_packets
    from .config import ArchivedOwnerSettings
    from .history_codec import MARKER, SCHEMA
    from .storage import encode

    @lru_cache(maxsize=128)
    def horizons(payload: str) -> tuple[int, ...]:
        return ArchivedOwnerSettings.decode(
            history.codec.unpack(json.loads(payload))["settings_snapshot"]
        ).outcome_horizons

    def frozen_horizons(event: dict[str, Any]) -> tuple[int, ...]:
        settings = {"settings_snapshot": event["settings_snapshot"]}
        if MARKER in event:
            storage = event[MARKER]
            fields = storage["fields"]
            if storage["schema"] != SCHEMA:
                raise StateError("Invalid cohort origin storage schema")
            if "settings_snapshot" in fields:
                settings[MARKER] = {
                    "schema": SCHEMA,
                    "fields": {"settings_snapshot": fields["settings_snapshot"]},
                }
        return horizons(encode(settings))

    def retained(kind: str) -> Generator[tuple[str, dict[str, Any]], None, None]:
        namespace = kind + (":" if kind == "event" else "-head:")
        prefix = PREFIX + namespace
        hot = set()
        with closing(
            store.db.execute("SELECT key FROM runtime WHERE key>=? AND key<?", (prefix, prefix + "~"))
        ) as rows:
            for (key,) in rows:
                if kind == "episode":
                    identity = key[len(prefix) :]
                    value = history.metadata(namespace + identity)
                else:
                    value = history.codec.record_value(store.get_runtime(key))
                    if not isinstance(value, dict) or value.get("revision") != 1:
                        continue
                    identity = value["event_id"]
                hot.add(key)
                yield identity, value
        with closing(cohort_packets(store.db, kind, cache=store.cached_bytes)) as rows:
            for coordinate, value, head in rows:
                key = prefix + coordinate.identity if kind == "episode" else PREFIX + coordinate.key
                if key in hot:
                    continue
                if kind == "episode" and (
                    head is None
                    or encode(head) != encode(history._head(kind, value, coordinate.key, bounded=True))
                ):
                    raise StateError("Missing or conflicting history head revision")
                yield coordinate.identity, value

    origins: dict[str, str] = {}
    roots: dict[str, tuple[int, tuple[int, ...]]] = {}
    memberships: dict[str, list[tuple[Any, ...]]] = defaultdict(list)
    dimensions: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    strengths: set[float] = set()
    counts: Counter[tuple[Any, ...]] = Counter()
    members = 0
    reason = "TIME_OR_POPULATION_BUDGET"
    complete = False
    try:
        with closing(retained("episode")) as episode_rows:
            for episode, head in episode_rows:
                if time.monotonic() >= deadline or len(origins) >= CATALOGUE_MEMBERSHIPS:
                    break
                if episode in origins:
                    raise StateError("Conflicting current record revisions")
                origins[episode] = head["origin_event_id"]
            else:
                with closing(retained("event")) as events:
                    for event_id, event in events:
                        if time.monotonic() >= deadline or members >= CATALOGUE_MEMBERSHIPS:
                            break
                        if event.get("outcome_unit") != "EPISODE":
                            reason = "MIXED_LEGACY_EVENT_UNITS"
                            break
                        episode = event["episode_id"]
                        origin = origins.get(episode)
                        if origin is None:
                            reason = "MISSING_FROZEN_ORIGIN"
                            break
                        if event_id == origin:
                            roots[episode] = (event["reference_time_ms"] // DAY_MS, frozen_horizons(event))
                        settings = event["settings_snapshot"]
                        key = (
                            event["detector_id"],
                            event["detector_version"],
                            event["settings_revision"],
                            settings.get("profile", "custom"),
                            event["market_type"],
                            event["timeframe"],
                            event["symbol"],
                            settings["alert_universe_mode"],
                            event["direction"],
                        )
                        memberships[episode].append(dimensions.setdefault(key, key))
                        strengths.add(event["strength"])
                        members += 1
                    else:
                        complete = True
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_INTERRUPT:
            raise
    # Use the canonical origin path for a retained membership whose origin did not appear
    # in the first-revision scan (for example, a very old hot record).
    facts = 0
    episodes = 0
    for episode, groups in memberships.items():
        if time.monotonic() >= deadline:
            complete = False
            break
        root = roots.get(episode)
        if root is None:
            if not complete:
                continue
            origin = history.metadata(f"event:{origins[episode]}:0000000001")
            if origin is None:
                complete = False
                reason = "MISSING_FROZEN_ORIGIN"
                break
            root = (
                origin["reference_time_ms"] // DAY_MS,
                ArchivedOwnerSettings.decode(origin["settings_snapshot"]).outcome_horizons,
            )
        day, selected = root
        facts += len(selected)
        episodes += 1
        for group in set(groups):
            for horizon in selected:
                counts[(day, *group, horizon, "2")] += 1
    return complete, reason, members, episodes, facts, counts, strengths


def prospective_episode_cohorts(store: Store, seconds: float) -> dict[str, Any]:
    """Explicit bounded metadata-only diagnostic; never a periodic bot scan."""
    import json

    from .catalogue_reader import reading
    from .catalogue_sql import source
    from .config import ArchivedOwnerSettings
    from .storage import read_transaction

    deadline = time.monotonic() + seconds
    history = History(store)
    with read_transaction(store):
        if store.bounded and reading(store.db):
            from .episode_cohort_index import installed
            from .episode_cohorts import read_cohorts

            if store.readonly and installed(store.db):
                indexed = read_cohorts(store, max(0, deadline - time.monotonic()))
                if indexed.get("reason") != "COHORT_INDEX_BACKFILL":
                    return indexed
                (cold_revisions,) = store.db.execute(
                    "SELECT coalesce(sum(n),0) FROM market_cold_cohort_revisions WHERE revision=1"
                ).fetchone()
                if cold_revisions > CATALOGUE_MEMBERSHIPS:
                    return indexed
            store.db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            try:
                report = _episode_cohort_report(
                    *_catalogue_episode_membership(store, history, deadline),
                    population_limit=CATALOGUE_MEMBERSHIPS,
                )
                if time.monotonic() >= deadline and report["state"] == "MEASURED_PROSPECTIVE":
                    report.update(state="PARTIAL_BUDGET", reason="TIME_OR_POPULATION_BUDGET")
                return report
            finally:
                store.db.set_progress_handler(None, 0)
    counts: dict[tuple[Any, ...], set[str]] = defaultdict(set)
    roots: dict[str, tuple[int, tuple[int, ...]]] = {}
    facts: set[tuple[str, int]] = set()
    strengths: set[float] = set()
    members = 0
    complete = False
    reason = "TIME_OR_POPULATION_BUDGET"
    store.db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    try:
        with read_transaction(store):
            prefix = PREFIX + "event:"
            query = (
                "SELECT cw_record_json(payload_json) FROM "
                + source(store, "event")
                + " WHERE key>=? AND key<? AND json_extract(cw_record_json(payload_json),'$.revision')=1"
            )
            for (payload,) in store.db.execute(query, (prefix, prefix + "~")):
                if time.monotonic() >= deadline or members >= LEGACY_MEMBERSHIPS:
                    break
                event = json.loads(payload)
                if event.get("outcome_unit") != "EPISODE":
                    reason = "MIXED_LEGACY_EVENT_UNITS"
                    break
                episode = event["episode_id"]
                if episode not in roots:
                    head = history.metadata("episode-head:" + episode)
                    origin = history.metadata(f"event:{head['origin_event_id']}:0000000001") if head else None
                    if origin is None:
                        reason = "MISSING_FROZEN_ORIGIN"
                        break
                    roots[episode] = (
                        origin["reference_time_ms"] // DAY_MS,
                        ArchivedOwnerSettings.decode(origin["settings_snapshot"]).outcome_horizons,
                    )
                day, horizons = roots[episode]
                settings = event["settings_snapshot"]
                members += 1
                strengths.add(event["strength"])
                for horizon in horizons:
                    facts.add((episode, horizon))
                    key = (
                        day,
                        event["detector_id"],
                        event["detector_version"],
                        event["settings_revision"],
                        settings.get("profile", "custom"),
                        event["market_type"],
                        event["timeframe"],
                        event["symbol"],
                        settings["alert_universe_mode"],
                        event["direction"],
                        horizon,
                        "2",
                    )
                    counts[key].add(episode)
            else:
                complete = True
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_INTERRUPT:
            raise
    finally:
        store.db.set_progress_handler(None, 0)
    return _episode_cohort_report(
        complete,
        reason,
        members,
        len(roots),
        len(facts),
        {group: len(ids) for group, ids in counts.items()},
        strengths,
    )


def _episode_cohort_report(
    complete: bool,
    reason: str,
    members: int,
    episodes: int,
    facts: int,
    counts: dict[tuple[Any, ...], int],
    strengths: set[float],
    *,
    population_limit: int = LEGACY_MEMBERSHIPS,
) -> dict[str, Any]:
    marginal: dict[str, set[Any]] = defaultdict(set)
    for group in counts:
        for field, value in zip(COHORT_FIELDS, group):
            marginal[field].add(value)
    density = sorted(counts.values())
    return {
        "state": "MEASURED_PROSPECTIVE" if complete else "PARTIAL_BUDGET",
        "reason": None if complete else reason,
        "unit": "EPISODE",
        "event_records": members,
        "event_revisions": {1: members},
        "episode_records": episodes,
        "facts_if_archived": facts,
        "membership_facts_if_archived": sum(density),
        "cohort_days_if_archived": len(counts),
        "density_histogram": dict(Counter(density)),
        "density_mean": sum(density) / max(1, len(density)),
        "density_median": density[len(density) // 2] if density else None,
        "dimension_cardinality": {k: len(v) for k, v in marginal.items()},
        "distinct_without_dimension": {
            name: len({key[:i] + key[i + 1 :] for key in counts}) for i, name in enumerate(COHORT_FIELDS)
        },
        "distinct_strengths": len(strengths),
        "groups_overlap": True,
        "limitations": [
            "Live first-revision membership only; archived summaries are separate",
            "One numeric result per episode/horizon; group Ns are not additive",
            f"Explicit metadata diagnostic bounded by time and {population_limit} memberships; not physical capacity proof",
        ],
    }


def prospective_cohorts(store: Store, seconds: float = 60) -> dict[str, Any]:
    """Measure frozen event grouping, explicitly distinct from actually archived facts."""
    from .cohort_meter import report as cohort_counters

    if (
        store.get_runtime(PREFIX + "outcome-method:2") is not None
        and store.get_runtime(PREFIX + "outcome-method:1") is None
    ):
        return prospective_episode_cohorts(store, seconds)
    measured = cohort_counters(store.db, seconds)
    if measured is not None:
        if measured.get("published_methods") == [PREFIX + "outcome-method:2"]:
            return prospective_episode_cohorts(store, seconds)
        return measured
    deadline = time.monotonic() + seconds
    codec = Codec(store.db)
    counts: Counter[tuple[Any, ...]] = Counter()
    revisions: Counter[int] = Counter()
    marginal: dict[str, set[Any]] = defaultdict(set)
    strengths: set[float] = set()
    complete = False
    published = [
        r[0]
        for r in store.db.execute(
            "SELECT key FROM runtime WHERE key>=? AND key<?",
            (PREFIX + "outcome-method:", PREFIX + "outcome-method:~"),
        )
    ]
    # Multiple historical methods need outcome-linked counting, not a guessed
    # Cartesian multiplication of every event by every published methodology.
    if published == [PREFIX + "outcome-method:2"]:
        return prospective_episode_cohorts(store, seconds)
    if published != [PREFIX + "outcome-method:1"]:
        return {"state": "UNSET_MULTIPLE_OR_UNKNOWN_METHODS", "published_methods": published}
    store.db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    try:
        for key, payload in store.db.execute(
            "SELECT key,payload_json FROM runtime NOT INDEXED WHERE key>=? AND key<? ORDER BY rowid",
            (PREFIX + "event:", PREFIX + "event:~"),
        ):
            if time.monotonic() >= deadline:
                break
            event = codec.unpack(
                json_payload(payload),
                omit_fields=frozenset({"source_inputs", "future_inputs", "source_context", "enrichment"}),
            )
            settings = event["settings_snapshot"]
            revisions[event["revision"]] += 1
            strengths.add(event["strength"])
            for horizon in settings["outcome_horizons"]:
                counts[
                    (
                        event["market_observation_ms"] // DAY_MS,
                        event["detector_id"],
                        event["detector_version"],
                        event["settings_revision"],
                        settings.get("profile", "custom"),
                        event["market_type"],
                        event["timeframe"],
                        event["symbol"],
                        settings["alert_universe_mode"],
                        event["direction"],
                        horizon,
                        "1",
                    )
                ] += 1
        else:
            complete = True
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_INTERRUPT:
            raise
    finally:
        store.db.set_progress_handler(None, 0)
    for group in counts:
        for field, value in zip(COHORT_FIELDS, group):
            marginal[field].add(value)
    density = sorted(counts.values())
    return {
        "state": "MEASURED_PROSPECTIVE" if complete else "PARTIAL_BUDGET",
        "event_revisions": dict(revisions),
        "event_records": sum(revisions.values()),
        "facts_if_archived": sum(density),
        "cohort_days_if_archived": len(counts),
        "density_histogram": dict(Counter(density)),
        "density_mean": sum(density) / max(1, len(density)),
        "density_median": density[len(density) // 2] if density else None,
        "dimension_cardinality": {k: len(v) for k, v in marginal.items()},
        "distinct_without_dimension": {
            name: len({key[:i] + key[i + 1 :] for key in counts}) for i, name in enumerate(COHORT_FIELDS)
        },
        "distinct_strengths": len(strengths),
        "limitations": [
            "Frozen event horizons and published outcome methodology1; not archived production summaries",
            "One calendar-day density may be partial; event revisions are counted explicitly",
            "Strength is a numeric fact, not a stored cohort dimension; ablation is explanatory, not a scope change",
            "Future comparator availability and additional settings/methods are not observed by this calculation",
        ],
    }


def confirmed_source_reason(ingestion: dict[str, Any], frame_age: float) -> str | None:
    value = ingestion.get("confirmed_sources")
    if (
        not isinstance(value, dict)
        or value.get("state") != "MEASURED"
        or type(value.get("grace_ms")) is not int
        or value.get("grace_ms") != CLOSED_CANDLE_GRACE_MS
        or any(
            type(value.get(k)) is not int or value[k] < 0
            for k in ("streams", "unknown_streams", "late_streams")
        )
        or type(ingestion.get("active_streams")) is not int
        or value["streams"] != ingestion.get("active_streams")
        or value["streams"] <= 0
        or value["unknown_streams"] > value["streams"]
        or value["late_streams"] > value["streams"] - value["unknown_streams"]
        or value["unknown_streams"]
        or type(value.get("earliest_deadline_ms")) is not int
        or value["earliest_deadline_ms"] <= 0
    ):
        return "CLOSED_SOURCE_UNKNOWN"
    server_ms = ingestion.get("server_ms")
    at = ingestion.get("at")
    if type(server_ms) is not int or not isinstance(at, (int, float)) or isinstance(at, bool):
        return "CLOSED_SOURCE_CLOCK_UNKNOWN"
    if not math.isfinite(at) or abs(server_ms - at * 1000) > 5000 or at > time.time() + 5:
        return "CLOSED_SOURCE_CLOCK_UNKNOWN"
    if value["earliest_deadline_ms"] > server_ms + 15 * 60_000 + CLOSED_CANDLE_GRACE_MS:
        return "CLOSED_SOURCE_UNKNOWN"
    if value["late_streams"] or server_ms + math.ceil(frame_age * 1000) > value["earliest_deadline_ms"]:
        return "CLOSED_SOURCE_LAG"
    return None


def stable_reason(store: Store) -> list[str]:
    ingestion = store.get_runtime("ingestion", {})
    reasons = []
    if time.time() - ingestion.get("at", 0) > 30:
        reasons.append("INGESTION_STALE")
    for key in (
        "bootstrap_pending_streams",
        "blocked_streams",
        "recovery_pending",
        "recovery_working",
        "historical_gaps_pending",
    ):
        if ingestion.get(key, 1) != 0:
            reasons.append(key.upper())
    if ingestion.get("market_errors"):
        reasons.append("MARKET_ERRORS")
    if ingestion.get("components_healthy") is not True:
        reasons.append("INGESTION_COMPONENTS_NOT_CURRENT")
    if ingestion.get("scope_synced") is not True:
        reasons.append("SUBSCRIPTION_SCOPE_PENDING")
    discovery = ingestion.get("discovery", {})
    frame_age = max(0, time.time() - ingestion.get("at", 0))
    if source_reason := confirmed_source_reason(ingestion, frame_age):
        reasons.append(source_reason)
    for kind, field, ready, cadence in (
        ("METADATA", "metadata_age_seconds", "metadata_ready", METADATA_REFRESH_SECONDS),
        ("TICKERS", "ticker_age_seconds", "tickers_ready", TICKER_REFRESH_SECONDS),
    ):
        if any(
            discovery.get(market, {}).get(ready) is not True
            or type(age := discovery.get(market, {}).get(field)) not in (int, float)
            or not math.isfinite(age)
            or not 0 <= age
            or age + frame_age > cadence + SOURCE_REFRESH_GRACE_SECONDS
            for market in ("spot", "linear")
        ):
            reasons.append(kind + "_STALE_OR_UNKNOWN")
    connections = ingestion.get("subscriptions", {})
    if not connections or any(
        c.get("state") != "CONNECTED" or c.get("requested") != c.get("acknowledged")
        for c in connections.values()
    ):
        reasons.append("SUBSCRIPTION_ACK")
    if any(c.get("task_state") != "RUNNING" for c in connections.values()):
        reasons.append("SUBSCRIPTION_TASK_NOT_CURRENT")
    if any(
        type(received := c.get("last_received_ms")) is not int
        or not -5000 <= int(time.time() * 1000) - received <= 90000
        for c in connections.values()
    ):
        reasons.append("SUBSCRIPTION_STALE")
    if not store.get_runtime("radar:v1:outcome-admission", {}).get("complete"):
        reasons.append("OUTCOME_BOOTSTRAP")
    # Referenced analytics backfill has a different queue from live ingestion
    # recovery. A populated queue must not be mistaken for a settled baseline.
    queues = queue_snapshot(store, int(time.time() * 1000))
    if queues["analytics-gap"]["state"] not in ("EMPTY", "CURRENT"):
        reasons.append("ANALYTICS_RECOVERY_PENDING")
    for name in ("outcome", "comparison"):
        if queues[name]["state"] in ("OVERDUE", "ORPHAN_OR_UNKNOWN", "SOURCE_LIMITED_OR_UNKNOWN"):
            reasons.append(name.upper() + "_BACKLOG")
    from .storage_repack import VERSION

    repack = store.get_runtime("storage_repack", {})
    if (
        not isinstance(repack, dict)
        or repack.get("state") != "COMPLETE"
        or type(repack.get("version")) is not int
        or repack.get("version") != VERSION
    ):
        reasons.append("REPACK")
    elif repack.get("catalogue_complete") is not True:
        reasons.append("CATALOGUE_INITIAL_INCOMPLETE")
    elif repack.get("initial_reclaim_complete") is not True:
        reasons.append("CATALOGUE_INITIAL_RECLAIM_PENDING")
    else:
        from . import (
            catalogue_repack,
            context_tile_maintenance,
            context_tiles,
            numeric_frame_work,
            numeric_frames,
            numeric_refs,
            parent_affinity,
            quality_frames,
        )

        try:
            leases = repack.get("numeric_refs", {})
            numeric_refs.validate(leases)
            if leases.get("complete") is not True or not numeric_refs.installed(store.db):
                reasons.append("NUMERIC_LEASE_INITIAL_INCOMPLETE")
        except (ValueError, StateError, sqlite3.Error):
            reasons.append("NUMERIC_LEASE_CHECKPOINT_UNKNOWN")
        try:
            numeric = repack.get("numeric_frames", {})
            numeric_frame_work.validate(numeric)
            layout = numeric_frame_work.header(store.db)
            numeric_frames.header(store.db)
            if numeric.get("initial_complete") is not True or not numeric_frame_work.through(
                store.db, numeric["queue_upper"]
            ):
                reasons.append("NUMERIC_FRAME_INITIAL_INCOMPLETE")
            elif layout != "1":
                reasons.append("NUMERIC_FRAME_COMPAT_UNQUALIFIED")
            elif repack.get("numeric_frame_initial_reclaim_complete") is not True:
                reasons.append("NUMERIC_FRAME_INITIAL_RECLAIM_PENDING")
            else:
                pending_numeric = numeric_frame_work.status(store.db, int(time.time() * 1000))
                if pending_numeric["clock_unknown"]:
                    reasons.append("NUMERIC_FRAME_CLOCK_UNKNOWN")
                elif (
                    pending_numeric["oldest_age_ms"] is not None and pending_numeric["oldest_age_ms"] > 60000
                ):
                    reasons.append("NUMERIC_FRAME_BACKLOG")
        except (ValueError, StateError, sqlite3.Error):
            reasons.append("NUMERIC_FRAME_CHECKPOINT_UNKNOWN")
        try:
            frames = repack.get("quality_frames", {})
            quality_frames.validate(frames)
            if frames.get("initial_complete") is not True or not quality_frames.installed(store.db):
                reasons.append("QUALITY_FRAME_INITIAL_INCOMPLETE")
            elif not quality_frames.column_writing(store.db):
                reasons.append("QUALITY_FRAME_COLUMNS_INCOMPLETE")
            elif repack.get("quality_frame_initial_reclaim_complete") is not True:
                reasons.append("QUALITY_FRAME_INITIAL_RECLAIM_PENDING")
            else:
                frame_pending = quality_frames.status(store.db, int(time.time() * 1000))
                if frame_pending["clock_unknown"]:
                    reasons.append("QUALITY_FRAME_CLOCK_UNKNOWN")
                elif frame_pending["oldest_age_ms"] is not None and frame_pending["oldest_age_ms"] > 60000:
                    reasons.append("QUALITY_FRAME_BACKLOG")
        except (ValueError, StateError, sqlite3.Error):
            reasons.append("QUALITY_FRAME_CHECKPOINT_UNKNOWN")
        try:
            context = repack.get("context_tiles", {})
            context_tile_maintenance.validate(context)
            if context.get("initial_complete") is not True or not context_tiles.installed(store.db):
                reasons.append("CONTEXT_TILE_INITIAL_INCOMPLETE")
            elif repack.get("context_tile_initial_reclaim_complete") is not True:
                reasons.append("CONTEXT_TILE_INITIAL_RECLAIM_PENDING")
            else:
                context_pending = context_tile_maintenance.status(store.db, int(time.time() * 1000))
                if context_pending["clock_unknown"]:
                    reasons.append("CONTEXT_TILE_CLOCK_UNKNOWN")
                elif context_pending["unsupported_pending"]:
                    reasons.append("CONTEXT_TILE_UNQUALIFIED_FALLBACK")
                elif (
                    context_pending["oldest_age_ms"] is not None and context_pending["oldest_age_ms"] > 60000
                ):
                    reasons.append("CONTEXT_TILE_BACKLOG")
        except (ValueError, StateError, sqlite3.Error):
            reasons.append("CONTEXT_TILE_CHECKPOINT_UNKNOWN")
        try:
            affinity = repack.get("parent_affinity", {})
            parent_affinity.validate(affinity)
            if affinity.get("initial_complete") is not True or not parent_affinity.header(store.db):
                reasons.append("PARENT_AFFINITY_INITIAL_INCOMPLETE")
            elif repack.get("parent_affinity_initial_reclaim_complete") is not True:
                reasons.append("PARENT_AFFINITY_INITIAL_RECLAIM_PENDING")
        except (ValueError, StateError, sqlite3.Error):
            reasons.append("PARENT_AFFINITY_CHECKPOINT_UNKNOWN")
        try:
            catalogue_repack.validate(store, repack, VERSION)
            pending = catalogue_repack.status(store, int(time.time() * 1000))
            if pending["oldest_ms"] is not None and pending["oldest_ms"] > time.time() * 1000 + 30000:
                reasons.append("CATALOGUE_CLOCK_UNKNOWN")
            elif (
                pending["oldest_age_ms"] is not None
                and pending["oldest_age_ms"] > catalogue_repack.BACKLOG_AGE_MS
            ):
                reasons.append("CATALOGUE_BACKLOG")
            bundles = pending["bundles"]
            if (
                bundles is None
                or bundles["unknown"]
                or repack.get("packet_bundles", {}).get("initial_complete") is not True
            ):
                reasons.append("CATALOGUE_BUNDLE_INITIAL_INCOMPLETE")
            elif bundles["oldest_ms"] is not None and bundles["oldest_ms"] > time.time() * 1000 + 30000:
                reasons.append("CATALOGUE_BUNDLE_CLOCK_UNKNOWN")
            elif bundles["oldest_age_ms"] is not None and bundles["oldest_age_ms"] > 60000:
                reasons.append("CATALOGUE_BUNDLE_BACKLOG")
        except (ValueError, StateError, sqlite3.Error):
            reasons.append("CATALOGUE_CHECKPOINT_UNKNOWN")
    try:
        from .shared_record_work import status as shared_status

        shared = shared_status(store.db, int(time.time() * 1000))
        if shared["installed"]:
            if not shared.get("work_installed"):
                reasons.append("SHARED_RECORD_WORK_NOT_INSTALLED")
            elif shared.get("checkpoint_unknown"):
                reasons.append("SHARED_RECORD_CHECKPOINT_UNKNOWN")
            elif shared.get("clock_unknown"):
                reasons.append("SHARED_RECORD_CLOCK_UNKNOWN")
            elif shared.get("checkpoint_stale"):
                reasons.append("SHARED_RECORD_WORKER_STALE")
            elif not shared.get("writer_enabled"):
                reasons.append("SHARED_RECORD_WRITER_DISABLED")
            elif not shared.get("initial_complete"):
                reasons.append("SHARED_RECORD_INITIAL_INCOMPLETE")
            elif not shared.get("initial_reclaim_complete"):
                reasons.append("SHARED_RECORD_INITIAL_RECLAIM_PENDING")
            elif shared.get("pending_work"):
                reasons.append("SHARED_RECORD_BACKLOG")
    except (ValueError, StateError, sqlite3.Error):
        reasons.append("SHARED_RECORD_CHECKPOINT_UNKNOWN")
    if store.bounded:
        try:
            from .source_column_work import status as source_column_status

            columns = source_column_status(store.db)
            if columns["enabled"]:
                if columns["pending_work"]:
                    reasons.append("SOURCE_COLUMN_INITIAL_INCOMPLETE")
                elif repack.get("source_column_initial_reclaim_complete") is not True:
                    reasons.append("SOURCE_COLUMN_INITIAL_RECLAIM_PENDING")
        except (ValueError, StateError, sqlite3.Error):
            reasons.append("SOURCE_COLUMN_CHECKPOINT_UNKNOWN")
    for key in ("repack_worker", "analytics_recovery_worker", "retention_worker", "shared_record_worker"):
        if store.get_runtime(key, {}).get("state") == "FAILED":
            reasons.append(key.upper() + "_FAILED")
    analytics = store.get_runtime("analytics", {})
    stamp = analytics.get("at_ms") if isinstance(analytics, dict) else None
    now_ms = time.time() * 1000
    if (
        not isinstance(analytics, dict)
        or analytics.get("state") != "OK"
        or not isinstance(stamp, (int, float))
        or isinstance(stamp, bool)
        or not now_ms - 60000 <= stamp <= now_ms + 60000
    ):
        reasons.append("ANALYTICS_NOT_CURRENT")
    return reasons


def explain_forecast(value: dict[str, Any], ledger: dict[str, Any]) -> dict[str, Any]:
    """Reconcile the existing point estimate; do not call an allocation a measured flow."""
    namespaces = ledger.get("namespaces", {})
    detail_bytes = sum(v["payload_bytes"] for k, v in namespaces.items() if k in DETAILS)
    factor = value.get("page_overhead_factor", 1)
    details: dict[str, Any] = next((x for x in value.get("forecast", []) if x["category"] == "details"), {})
    projected_details = details.get("projected_logical_bytes")
    allocated = {
        k: {
            **v,
            "retention_days": details.get("retention_days_for_estimate"),
            "allocated_logical_forecast_bytes": projected_details * v["payload_bytes"] / detail_bytes
            if projected_details is not None and detail_bytes
            else None,
        }
        for k, v in namespaces.items()
        if k in DETAILS
    }
    return {
        "kind": "EXPLANATION_OF_EXISTING_FLOW_MODEL_NOT_A_NEW_MEASUREMENT",
        "runtime_namespace_allocation": allocated,
        "allocation_formula": "details projected_logical_bytes * namespace current payload / current details payload",
        "physical_formula": "MAX(actual working files, SUM(non-summary projected logical)*occupied-page/logical factor + MAX(projected archived results/members with all indexes, observed annual archive flow*factor) + free pages + journal reserve)",
        "factor": factor,
        "categories": value.get("forecast"),
        "quality_model": value.get("quality_forecast_model"),
        "quality_scenarios": value.get("forecast_scenarios"),
        "journal_reserve": value.get("journal_reserve"),
        "point_bytes": value.get("projected_working_bytes"),
        "limitations": [
            "Allocation is current mix, NOT observed per-namespace daily insert flow",
            "Physical indexes already reside in page factor; NEVER add them a second time",
            "Annual quality uses synthetic numeric facts; cardinality/rehearsal/24h data are separate evidence",
            "Services use occupancy plus positive net; short post-restart or repack samples are not steady state",
        ],
    }


def page_accounting(storage: dict[str, Any], measured: dict[str, Any]) -> dict[str, Any]:
    if measured.get("state") != "PASS":
        return {"state": "UNMEASURED"}
    allocated = storage["allocated_database_bytes"]
    free = storage["freelist_bytes"]
    tables = sum(
        size for name, size in measured["tables"].items() if name not in ("sqlite_schema", "sqlite_master")
    )
    indexes = measured["total_index_bytes"]
    other = allocated - tables - indexes - free
    if other < 0:
        return {"state": "INCONSISTENT", "unreconciled_bytes": other}
    files = storage["files"]
    return {
        "state": "MEASURED",
        "table_pages_bytes": tables,
        "index_pages_bytes": indexes,
        "freelist_bytes": free,
        "other_database_pages_bytes": other,
        "sqlite_snapshot_database_bytes": allocated,
        "database_file_bytes": files["database"],
        "snapshot_minus_database_file_bytes": allocated - files["database"],
        "wal_bytes": files["wal"],
        "shm_bytes": files["shm"],
        "rollback_journal_bytes": files["rollback_journal"],
        "working_file_bytes": sum(files.values()),
    }


def snapshot(store: Store, *, deep: bool = False, cohorts: bool = False) -> dict[str, Any]:
    if not store.readonly:
        raise ValueError("Capacity probe requires a dedicated readonly Store")
    if store.db.in_transaction:
        raise ValueError("Capacity probe owns its short read snapshot")
    if not store.bounded:
        return {
            "schema": "cryptowatcher.capacity-evidence.v1",
            "state": "N/A_LEGACY_LAYOUT",
            "storage": report(store),
            "stability_blockers": ["UNMETERED_LEGACY_LAYOUT"],
        }
    started = time.monotonic()
    if cohorts:
        store.db.execute("PRAGMA temp_store=FILE")
    store.db.execute("BEGIN")
    try:
        catalogue_captured_ms = time.time_ns() // 1_000_000
        repack = store.get_runtime("storage_repack", {})
        runtime = store.get_runtime("runtime_instance")
        catalogue = catalogue_service.snapshot(
            store, repack or {}, catalogue_captured_ms, (runtime or {}).get("id")
        )
        storage = report(store)
        backup_space = measure_backup_space(store.path, storage)
        blockers = stable_reason(store)
        at_ms = int(time.time() * 1000)
        priority_window = priority_ack.snapshot(store, at_ms, deep=deep)
        recent_ack = priority_window.get("recent", {})
        if priority_window["started_ms"] is None or recent_ack.get("state") == "UNMEASURED":
            blockers.append("PRIORITY_ACK_EVIDENCE_UNAVAILABLE")
        elif recent_ack.get("state") == "FAIL":
            blockers.append("PRIORITY_ACK_DEADLINE_MISSED")
        if storage["state"] == "BUDGET_EXCEEDED":
            blockers.append("WORKING_SET_BUDGET_EXCEEDED")
        if backup_space.get("current_snapshot", {}).get("state") == "INSUFFICIENT_SPACE":
            blockers.append("BACKUP_SPACE_INSUFFICIENT")
        quality: dict[str, Any] = {
            "blocks": storage.get("categories", {}).get("quality", {}).get("records", 0),
            "facts": None,
            "encoded_fact_bytes": storage.get("categories", {}).get("quality", {}).get("logical_bytes", 0),
            "state": "COUNTERS_ONLY",
        }
        if deep:
            deadline = time.monotonic() + 5
            store.db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            try:
                from .quality_meter import read as quality_totals

                row = quality_totals(store.db)
                if row is None:
                    row = store.db.execute(
                        "SELECT COUNT(*),COALESCE(SUM(n),0) FROM market_quality"
                    ).fetchone()
                quality.update(blocks=row[0], facts=row[1], state="MEASURED")
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_INTERRUPT:
                    raise
                quality["state"] = "PARTIAL_BUDGET"
            finally:
                store.db.set_progress_handler(None, 0)
        value = {
            "schema": "cryptowatcher.capacity-evidence.v1",
            "at_ms": at_ms,
            "source_revision": os.getenv("SOURCE_REVISION", "UNSET"),
            "history_generation": store.get_runtime("history_generation"),
            "configuration_revision": store.snapshot().revision,
            "storage": storage,
            "backup_space": backup_space,
            "runtime_resources": runtime_resources.measure(),
            "telegram_delivery": {
                key: val
                for key, val in store.get_runtime("telegram_delivery", {"state": "PENDING"}).items()
                if key in ("at", "state")
            },
            "telegram_ack_slo": store.get_runtime("telegram_ack_slo", {}),
            "priority_ack_window": priority_window,
            "stability_blockers": blockers,
            "ingestion": store.get_runtime("ingestion"),
            "repack": repack,
            "catalogue_service": catalogue,
            "analytics": store.get_runtime("analytics"),
            "queues": queue_snapshot(store, int(time.time() * 1000)),
            "runtime_instance": runtime,
            "analytics_progress": {
                name: store.get_runtime("analytics_progress:" + name, {})
                for name in ("outcome", "comparison", "analytics-gap")
            },
            "retention": store.get_runtime("market_retention"),
            "retention_worker": store.get_runtime("retention_worker"),
            "retention_totals": store.get_runtime("market_retention_totals", {}),
            "quality_actual": quality,
            "comparator_sample": comparator_sample(store) if deep else {"state": "NOT_REQUESTED"},
            "runtime_ledger": runtime_ledger(store) if deep else {"state": "NOT_REQUESTED"},
            "prospective_cohorts": prospective_cohorts(store) if cohorts else {"state": "NOT_REQUESTED"},
            "physical_snapshot": measure_indexes(store, seconds=10) if deep else {"state": "NOT_REQUESTED"},
            "backups_and_experiments": "EXCLUDED_FROM_WORKING_TOTAL; separate operator inventory",
            "capacity_verdict": "UNPROVEN; tests/CD success does not establish fit within the35GB hard limit;25GB remains desired",
        }
        value["forecast_explanation"] = explain_forecast(storage, value["runtime_ledger"])
        if deep:
            value["physical_page_accounting"] = page_accounting(storage, value["physical_snapshot"])
            missing = boundary_blockers(value)
            value["boundary_validation"] = {"state": "FAIL" if missing else "PASS", "reasons": missing}
            value["stability_blockers"].extend(missing)
        value["elapsed_seconds"] = round(time.monotonic() - started, 3)
    finally:
        store.db.set_progress_handler(None, 0)
        store.db.rollback()
    if deep:
        # The scan pins old values; reread current health after releasing it.
        # Both snapshots are retained, including failures during the boundary.
        store.db.execute("BEGIN")
        try:
            end = {
                "at_ms": int(time.time() * 1000),
                "stability_blockers": stable_reason(store),
                "runtime_instance": store.get_runtime("runtime_instance"),
                "history_generation": store.get_runtime("history_generation"),
                "configuration_revision": store.snapshot().revision,
                "analytics_progress": {
                    name: store.get_runtime("analytics_progress:" + name, {})
                    for name in ("outcome", "comparison", "analytics-gap")
                },
            }
            if any(
                p.get("last_slo_violation_ms", 0) > value["at_ms"] for p in end["analytics_progress"].values()
            ):
                end["stability_blockers"].append("BOUNDARY_ANALYTICS_SLO_VIOLATION")
            for name in ("runtime_instance", "history_generation", "configuration_revision"):
                if end[name] != value[name]:
                    end["stability_blockers"].append("BOUNDARY_" + name.upper() + "_CHANGED")
            value["boundary_end"] = end
            value["stability_blockers"] = list(
                dict.fromkeys(value["stability_blockers"] + end["stability_blockers"])
            )
        finally:
            store.db.rollback()
    return value


def interval(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    seconds = (after["at_ms"] - before["at_ms"]) / 1000
    if seconds <= 0:
        raise ValueError("Positive measurement interval required")
    compatible = before.get("history_generation") == after.get("history_generation")
    same_config = before.get("configuration_revision") == after.get("configuration_revision")
    same_source = before.get("source_revision") == after.get("source_revision")
    same_instance = before.get("runtime_instance") == after.get("runtime_instance")
    stable = not before.get("stability_blockers") and not after.get("stability_blockers")
    missing = {"baseline": boundary_blockers(before), "final": boundary_blockers(after)}
    complete = not any(missing.values())
    full_day = (
        seconds >= 86400
        and compatible
        and stable
        and same_config
        and same_source
        and same_instance
        and complete
    )
    b, a = before["storage"], after["storage"]
    start_ms = priority_ack.start_of_window(before["at_ms"])
    ack_window = priority_ack.window(
        after.get("priority_ack_window", {}), start_ms, start_ms + priority_ack.DAY_MS
    )
    if not (compatible and same_config and same_source and same_instance):
        ack_window["state"] = "UNMEASURED"
    result: dict[str, Any] = {
        "state": "OBSERVED_24H" if full_day else "PARTIAL_OR_UNSTABLE",
        "seconds": seconds,
        "generation_unchanged": compatible,
        "configuration_unchanged": same_config,
        "source_unchanged": same_source,
        "runtime_instance_unchanged": same_instance,
        "boundary_completeness": {"state": "PASS" if complete else "FAIL", "reasons": missing},
        "working_net_bytes": a["working_bytes"] - b["working_bytes"],
        "file_deltas": {k: a["files"].get(k, 0) - b["files"].get(k, 0) for k in a["files"]},
        "daily_extrapolation_bytes": (a["working_bytes"] - b["working_bytes"]) / seconds * 86400
        if full_day
        else None,
        "namespace_changes": {},
        "namespace_measurement_state": "UNSET_PARTIAL_OR_MISSING_BOUNDARY_LEDGER",
        "runtime_resource_delta": runtime_resources.interval(
            before.get("runtime_resources", {}), after.get("runtime_resources", {}), seconds
        )
        if same_instance and same_source
        else {"state": "UNMEASURED", "reason": "RUNTIME_IDENTITY_CHANGED"},
        "analytics_flows": {},
        "priority_ack_window": ack_window,
        "catalogue_service": catalogue_service.interval(
            before.get("catalogue_service", {}),
            after.get("catalogue_service", {}),
            same_runtime=compatible
            and same_config
            and same_source
            and same_instance
            and bool((before.get("runtime_instance") or {}).get("id")),
        ),
        "limitations": [
            "Boundary stability alone cannot prove stability between samples; inspect observation log",
            "WAL size is checkpoint-sensitive; DB and journals measured separately",
            "A measured day is not proof of annual population/method/comparator mix",
        ],
    }
    for name in ("outcome", "comparison", "analytics-gap"):
        old = before.get("analytics_progress", {}).get(name, {})
        new = after.get("analytics_progress", {}).get(name, {})
        if not old or not new:
            result["analytics_flows"][name] = {"state": "UNSET_NO_BOUNDARY_PROGRESS"}
            continue
        delta = {
            field: new.get(field, 0) - old.get(field, 0)
            for field in (
                "admitted_total",
                "completed_total",
                "work_seconds_total",
                "read_seconds_total",
                "apply_seconds_total",
            )
        }
        if any(v < 0 for v in delta.values()):
            result["analytics_flows"][name] = {"state": "RESET_OR_INCOMPATIBLE"}
            result["state"] = "PARTIAL_OR_UNSTABLE"
            result["daily_extrapolation_bytes"] = None
            continue
        result["analytics_flows"][name] = {
            "state": "MEASURED_BOUNDARY_DELTA",
            **delta,
            "admitted_per_second": delta["admitted_total"] / seconds,
            "completed_per_second": delta["completed_total"] / seconds,
            "completed_per_work_second": delta["completed_total"] / delta["work_seconds_total"]
            if delta["work_seconds_total"] > 0
            else None,
            "work_fraction": delta["work_seconds_total"] / seconds,
            "basis": "wall time including read/calculation/apply/yields; gap durations not measured; not CPU attribution or universal capacity",
            "admission_scope": "all horizons, including future work; admission minus completion is not due-backlog growth",
            "due_backlog_basis": "oldest due/blocked state and SLO counters; future horizons are not overdue",
        }
    bp, ap = before.get("physical_snapshot", {}), after.get("physical_snapshot", {})
    if bp.get("state") == ap.get("state") == "PASS":
        result["physical_page_changes"] = {
            "index_bytes": ap["total_index_bytes"] - bp["total_index_bytes"],
            "tables": {
                key: ap["tables"].get(key, 0) - bp["tables"].get(key, 0)
                for key in ap["tables"].keys() | bp["tables"].keys()
            },
            "indexes_are_part_of_database_delta": True,
        }
    result["cleanup_changes"] = {
        k: after.get("retention_totals", {}).get(k, 0) - before.get("retention_totals", {}).get(k, 0)
        for k in after.get("retention_totals", {})
        if k not in ("at_ms", "last_transaction_work_seconds")
    }
    old_pages = before.get("physical_page_accounting", {})
    new_pages = after.get("physical_page_accounting", {})
    comparable_cleanup = (
        full_day
        and bool(b.get("scope_key"))
        and b.get("scope_key") == a.get("scope_key")
        and old_pages.get("state") == new_pages.get("state") == "MEASURED"
        and bool(before.get("retention_totals"))
        and before["at_ms"] <= (after.get("retention_totals") or {}).get("at_ms", 0) <= after["at_ms"]
        and not any(v < 0 for v in result["cleanup_changes"].values())
    )
    result["net_growth_after_cleanup"] = {"state": "UNMEASURED"}
    if comparable_cleanup:
        fields = (
            "table_pages_bytes",
            "index_pages_bytes",
            "freelist_bytes",
            "other_database_pages_bytes",
            "database_file_bytes",
            "wal_bytes",
            "shm_bytes",
            "rollback_journal_bytes",
            "working_file_bytes",
        )
        result["net_growth_after_cleanup"] = {
            "state": "MEASURED",
            "byte_deltas": {field: new_pages[field] - old_pages[field] for field in fields},
            "working_bytes_per_day": result["working_net_bytes"] / seconds * 86400,
            "projected_working_bytes_at_configured_retention": a.get("projected_working_bytes"),
            "forecast_kind": a.get("forecast_kind"),
        }
    if (
        before.get("runtime_ledger", {}).get("state")
        == after.get("runtime_ledger", {}).get("state")
        == "MEASURED"
    ):
        result["namespace_measurement_state"] = "MEASURED_BOUNDARY_DELTA"
        bns, ans = before["runtime_ledger"]["namespaces"], after["runtime_ledger"]["namespaces"]
        result["namespace_changes"] = {
            k: {
                field: ans.get(k, {}).get(field, 0) - bns.get(k, {}).get(field, 0)
                for field in ("records", "key_bytes", "payload_bytes")
            }
            for k in bns.keys() | ans.keys()
        }
    return result
