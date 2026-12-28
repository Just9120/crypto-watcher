"""Indexed, bounded expiry. Detail deletion and numeric aggregation are atomic."""

from __future__ import annotations

import re
import time
from typing import Any

from .expiry_index import expires as saved_expiry
from .expiry_index import member_deadline
from .expiry_index import put as put_expiry
from .expiry_index import remove as remove_expiry
from .expiry_index import renew as renew_expiry
from .reference_layout import owner_refs, remove_owner
from .storage import RUNTIME_UPSERT, Store, encode, json_payload

DAY = 86400000
PREFIX = "radar:v1:"
FIXED = ("detector-metadata:", "outcome-method:", "comparison-method:", "enrichment-method:")
PRIVATE = {"agent:preference", "digest-preferences"}
TERMINAL_DELIVERY = frozenset(
    (
        "DELIVERED",
        "DELIVERED_PRIOR_SETTINGS",
        "DELIVERED_PRIOR_PREFERENCE",
        "EXPIRED",
        "EXPIRED_LIVE",
        "CANCELLED",
        "OBSOLETE_CONFIGURATION",
        "SUPERSEDED",
        "MUTED",
        "ALERTS_DISABLED",
        "DIGEST_DISABLED",
        "DIGEST_PREFERENCE_CHANGED",
        "SUPERSEDED_PERIOD",
        "CANCELED_AFTER_FAILED_ATTEMPT",
        "UNKNOWN",
    )
)


def body_links(store: Store, owner: str, value: Any) -> None:
    keys: set[str] = set()

    def visit(item: Any) -> None:
        if isinstance(item, list):
            for v in item:
                visit(v)
        elif isinstance(item, dict):
            for reference in item.get("_history_storage", {}).get("fields", {}).values():
                if reference.get("mode") == "value2":
                    keys.add(reference["id"])
                elif reference.get("mode") in ("value", "window"):
                    keys.update(reference["ids"])
            for name, v in item.items():
                if name != "_history_storage":
                    visit(v)

    visit(value)
    existing = owner_refs(store.db, owner)
    if existing == keys:
        return
    remove_owner(store.db, owner)
    store.db.executemany("INSERT INTO market_body_links VALUES (?,?)", ((owner, k) for k in keys))


def parent_event(store: Store, value: Any, key: str) -> str | None:
    if isinstance(value, dict):
        if isinstance(value.get("event_id"), str):
            return value["event_id"]
        for field, prefixes in (
            ("outcome_id", ("outcome-job:",)),
            ("delivery_id", ("outbox:telegram:", "agent:outbox:")),
            ("key", ("",)),
        ):
            if not isinstance(value.get(field), str):
                continue
            for prefix in prefixes:
                row = store.db.execute(
                    "SELECT payload_json FROM runtime WHERE key=?", (PREFIX + prefix + value[field],)
                ).fetchone()
                if row:
                    raw = json_payload(row[0])
                    event_id = raw.get("event_id") or raw.get("intent", {}).get("event_id")
                    if event_id:
                        return event_id
                    ids = raw.get("event_ids", [])
                    if ids:
                        return ids[0]
        for child in ("intent", "event", "episode_snapshot"):
            result = parent_event(store, value.get(child), key)
            if result:
                return result
    for candidate in re.findall(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", key):
        from .catalogue_lifecycle import parent_expiry

        if (
            store.db.execute(
                "SELECT 1 FROM runtime WHERE key=?", (PREFIX + "event-head:" + candidate,)
            ).fetchone()
            or parent_expiry(store.db, candidate) is not None
        ):
            return candidate
        for prefix in ("outcome-job:", "outbox:telegram:", "agent:outbox:"):
            parent = store.get_runtime(PREFIX + prefix + candidate)
            if isinstance(parent, dict):
                result = (
                    parent.get("event_id")
                    or parent.get("intent", {}).get("event_id")
                    or next(iter(parent.get("event_ids", [])), None)
                )
                if result:
                    return result
    return None


def track(store: Store, key: str, value: Any) -> None:
    if not store.bounded or not key.startswith(PREFIX):
        return
    name = key[len(PREFIX) :]
    if (
        name in PRIVATE
        or name in ("target:telegram", "agent:target")
        or name.startswith(FIXED)
        or ":" not in name
    ):
        return
    if name.startswith("condition-state:"):
        from .condition_state import deadline

        put_expiry(
            store.db,
            key,
            deadline(value, stream=name[len("condition-state:") :]),
            "condition-state",
            None,
        )
        body_links(store, key, value)
        return
    now = store.clock_ms()
    event_id = parent_event(store, value, name)
    days = store.snapshot().settings.detail_retention_days
    previous = saved_expiry(store.db, key)
    expiry = previous[0] if previous else now + days * DAY
    if isinstance(value, dict):
        anchor = value.get(
            "market_observation_ms",
            value.get("reference_time_ms", value.get("started_ms", value.get("created_ms"))),
        )
        if type(anchor) is int:
            expiry = anchor + days * DAY
    parent = None
    if event_id:
        parent = saved_expiry(store.db, PREFIX + "event-head:" + event_id)
        from .catalogue_lifecycle import parent_expiry

        cold_parent = parent_expiry(store.db, event_id)
        if cold_parent is not None:
            if parent is not None and parent[0] != cold_parent:
                raise ValueError("Conflicting frozen parent expiry")
            parent = (cold_parent,)
        if parent:
            expiry = parent[0]
    if isinstance(value, dict) and type(value.get("expires_ms")) is int:
        # A historical Agent retry follows its retained event's deadline.
        # Its immutable live freshness timestamp still goes to the receiver.
        if not (
            parent and name.startswith("agent:outbox:") and value.get("kind") == "HISTORICAL_OUTCOME_UPDATE"
        ):
            expiry = min(expiry, value["expires_ms"])
    category = name.split(":", 1)[0]
    # Active per-stream state may renew; immutable/per-event/service state cannot.
    if category in ("active", "historical-active", "suppressed-active"):
        expiry = now + days * DAY
    elif category in ("condition", "diagnostic", "context-diagnostic", "oi-attempt"):
        expiry = now + store.snapshot().settings.candle_retention_days * DAY
    put_expiry(store.db, key, expiry, category, event_id)
    if (
        isinstance(value, dict)
        and value.get("state") in TERMINAL_DELIVERY | {"COMPLETE", "EXPIRED_RETENTION_INCOMPLETE"}
        and name.startswith(
            ("agent:attempt:", "agent:outbox:", "outbox:telegram:", "analytics-gap:", "digest-outbox:")
        )
    ):
        finished = value.get("completed_ms", value.get("at_ms", now))
        if type(finished) is not int:
            finished = now
        renew_expiry(store.db, key, finished + DAY, shorten=True)
    body_links(store, key, value)
    if name.startswith("hold:"):
        from .market_storage import stream_id

        stream = name.split(":")[1]
        sid = stream_id(store.db, stream, create=True)
        store.db.execute(
            "INSERT INTO market_holds VALUES (?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET start=excluded.start,end=excluded.end,expires=excluded.expires",
            (key, sid, value["start"], value["end"], expiry),
        )


def forget(store: Store, key: str) -> None:
    remove_owner(store.db, key)
    remove_expiry(store.db, key)
    store.db.execute("DELETE FROM market_holds WHERE key=?", (key,))


def remove(store: Store, key: str) -> None:
    forget(store, key)
    store.db.execute("DELETE FROM runtime WHERE key=?", (key,))


class BoundedRetention:
    def __init__(self, store: Store) -> None:
        self.store = store

    def work(self, now_ms: int, batch: int = 200) -> int:
        from .events import History
        from .history_codec import BLOB_PREFIX
        from .quality_summary import archive_event, archive_facts, prepare_event_facts
        from .storage import encode

        store = self.store
        started = time.monotonic()
        history = History(store)
        removed = 0
        # Chronological history index, no scan over the current candle universe.
        settings = store.snapshot().settings
        cutoff = now_ms - settings.detail_retention_days * DAY
        from . import catalogue_retention

        selected = catalogue_retention.due_events(store, now_ms, cutoff, batch)
        due = selected.rows
        deadline = time.monotonic() + 0.05
        processed = 0
        retired: set[str] = set()
        due_keys = {row[0] for row in due}
        with store.db:
            # Repair only these two singleton scheduling indexes from initial v2.
            # A permanent target failure is retained until an owner re-enables it.
            for singleton in (PREFIX + "target:telegram", PREFIX + "agent:target"):
                remove_expiry(store.db, singleton)
            for row in due:
                if row[0] in retired:
                    continue
                if processed >= batch or time.monotonic() >= deadline:
                    break
                eid = row[1]["event_id"]
                event = history.metadata("event-head:" + eid)
                if event is not None:
                    events = [(row[0], event)]
                    prepared = None
                    charge = 0
                    if min(8, batch - processed) > 1:
                        for key, candidate in catalogue_retention.archive_candidates(
                            store, event, now_ms, cutoff, deadline
                        ):
                            if key in retired:
                                continue
                            if prepared is None:
                                prepared = prepare_event_facts(store, event)
                                charge = len(encode(prepared).encode())
                            if charge >= 1024 * 1024 or time.monotonic() >= deadline:
                                break
                            facts = prepare_event_facts(store, candidate)
                            extra = len(encode(facts).encode())
                            if charge + extra > 1024 * 1024:
                                break
                            prepared.extend(facts)
                            charge += extra
                            events.append((key, candidate))
                            if len(events) >= min(8, batch - processed):
                                break
                    if len(events) > 1:
                        assert prepared is not None
                        archive_facts(store, prepared)
                    else:
                        archive_event(store, event)
                else:
                    from .storage import StateError

                    raise StateError("Missing retained event head during expiry; data preserved")
                for key, current in events:
                    removed += catalogue_retention.remove_event(store, current["event_id"], self._terminal)
                    remove(store, key)
                    retired.add(key)
                    processed += 1
            store.db.execute(
                "INSERT INTO market_meta VALUES('retention_history_cursor',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (selected.cursor if due_keys <= retired else "",),
            )
            # Service receipts expire first. They do not keep detail alive indefinitely.
            from .expiry_index import due_services

            service = due_services(store.db, now_ms, batch)
            service_removed = 0
            condition_members_expired = 0
            condition_groups_updated = 0
            for row in service:
                if row[1] == "episode-event":
                    # This is an owned membership, not an independent service.
                    # Keep it until remove_event archives/removes its parent;
                    # a bounded batch can leave the already expired parent for
                    # its next pass. Query/scan budgets remain unchanged.
                    continue
                if row[1] == "condition-state":
                    from .condition_state import expire

                    expired, owner_removed = expire(history, row[0][len(PREFIX) :], now_ms)
                    condition_members_expired += expired
                    condition_groups_updated += int(bool(expired) and not owner_removed)
                    removed += int(owner_removed)
                    service_removed += int(owner_removed)
                    continue
                if row[1] in ("episode", "episode-head"):
                    episode_id = row[0].split(":")[3]
                    prefix = PREFIX + "episode-event:" + episode_id + ":"
                    keep = member_deadline(store.db, prefix)
                    if keep is not None:
                        if keep > now_ms:
                            renew_expiry(store.db, row[0], keep)
                        # Expired but not yet archived members still need this
                        # shared origin in their next bounded cleanup batch.
                        continue
                # Store a bounded terminal-status counter, instead of retaining whole jobs.
                raw = store.get_runtime(row[0], {})
                if (
                    row[1] in ("outcome-job", "comparison-job")
                    and isinstance(raw, dict)
                    and raw.get("event_id")
                ):
                    # Preserve original pending methodology/revision until its
                    # parent is aggregated, even across a split expiry batch.
                    if history.metadata("event-head:" + raw["event_id"]) is not None:
                        continue
                if (
                    row[0].startswith(PREFIX + "agent:outbox:")
                    and isinstance(raw, dict)
                    and (
                        raw.get("kind") == "HISTORICAL_OUTCOME_UPDATE"
                        and raw.get("state") in ("PENDING", "IN_FLIGHT", "BLOCKED")
                    )
                ):
                    # Repair the legacy live-TTL index before deleting a recoverable retry.
                    track(store, row[0], raw)
                    repaired = saved_expiry(store.db, row[0])
                    if repaired and repaired[0] > now_ms:
                        continue
                state = raw.get("state") if isinstance(raw, dict) else None
                if state in ("PENDING", "RETRY", "IN_FLIGHT", "BLOCKED", "INVALID_SOURCE", "INCOMPLETE"):
                    self._terminal(row[1], state)
                remove(store, row[0])
                removed += 1
                service_removed += 1
            for index, (coordinate, _) in enumerate(catalogue_retention.due_services(store, now_ms, batch)):
                if index and time.monotonic() >= deadline:
                    break
                count = catalogue_retention.service(store, coordinate, now_ms)
                removed += count
                service_removed += count
            removed += history.prune_pending()
            # Bounded detail deletion can leave overdue references until a later slice.
            # Derive the source cutoff from durable hot/cold history in this transaction.
            detail_cutoff = catalogue_retention.source_gc_cutoff(
                store, now_ms, settings.detail_retention_days * DAY
            )
            from .market_storage import candle_deadline, detail_source_retained, due_source_rows, public

            protect_sources = detail_cutoff < now_ms
            candidates = due_source_rows(
                store.db,
                "market_candles",
                ("purge_after", "stream", "start", "revision"),
                "stream,start,revision,payload,needed_until",
                now_ms,
                batch * 4,
                protected=protect_sources,
            )
            candles = []
            for candidate in candidates:
                value = public(bytes(candidate[3]))
                real_expiry = candle_deadline(
                    store.db,
                    candidate[0],
                    value["start"],
                    value["step"],
                    candidate[4],
                    now_ms,
                    settings.candle_retention_days,
                    settings.detail_retention_days,
                )
                if real_expiry > now_ms:
                    store.db.execute(
                        "UPDATE market_candles SET purge_after=? WHERE stream=? AND start=? AND revision=?",
                        (real_expiry, *candidate[:3]),
                    )
                elif not detail_source_retained(candidate[4], settings.detail_retention_days, detail_cutoff):
                    candles.append(candidate[:3])
            store.db.executemany(
                "DELETE FROM market_candles WHERE stream=? AND start=? AND revision=?", candles
            )
            from .candle_access import installed as source_tiles_installed

            removed_source_versions = 0
            if source_tiles_installed(store.db):
                from .candle_blocks import gc as collect_source_tiles

                removed_source_versions = collect_source_tiles(
                    store.db, now_ms, batch=min(16, batch), seconds=0.01, detail_cutoff=detail_cutoff
                )
            context_candidates = due_source_rows(
                store.db,
                "market_context",
                ("purge_after", "stream", "kind", "at"),
                "stream,kind,at,needed_anchor",
                now_ms,
                batch,
                protected=protect_sources,
            )
            contexts = []
            for candidate in context_candidates:
                real_expiry = max(
                    candidate[2] + settings.candle_retention_days * DAY,
                    candidate[3] + settings.detail_retention_days * DAY,
                )
                if real_expiry > now_ms:
                    store.db.execute(
                        "UPDATE market_context SET purge_after=? WHERE stream=? AND kind=? AND at=?",
                        (real_expiry, *candidate[:3]),
                    )
                elif not detail_source_retained(candidate[3], settings.detail_retention_days, detail_cutoff):
                    contexts.append(candidate[:3])
            store.db.executemany("DELETE FROM market_context WHERE stream=? AND kind=? AND at=?", contexts)
            from .context_tiles import expire as expire_context_tiles

            removed_context_tiles = expire_context_tiles(
                store.db, now_ms, batch=1, detail_cutoff=detail_cutoff
            )
            context_garbage = store.db.execute(
                "SELECT id FROM market_context_bodies WHERE refs=0 LIMIT ?",
                (batch,),
            ).fetchall()
            store.db.executemany(
                "DELETE FROM market_context_bodies WHERE id=?", (tuple(r) for r in context_garbage)
            )
            quality = store.db.execute(
                "SELECT day,cohort,chunk FROM market_quality WHERE expires_day<=? LIMIT ?",
                (now_ms // DAY, batch),
            ).fetchall()
            for day, cohort, chunk in quality:
                remove_owner(store.db, f"quality:{day}:{cohort}:{chunk}")
                store.db.execute(
                    "DELETE FROM market_quality WHERE day=? AND cohort=? AND chunk=?", (day, cohort, chunk)
                )
            from .episode_summary import collect as collect_episodes

            removed_episode_summaries = collect_episodes(store.db, now_ms // DAY, batch)
            from .expiry_index import collect_garbage as collect_events
            from .quality_layout import collect_garbage as collect_quality

            if store.db.execute("SELECT 1 FROM sqlite_master WHERE name='market_expiry'").fetchone():
                collect_events(store.db, batch)
            if store.db.execute("SELECT 1 FROM sqlite_master WHERE name='market_quality_blocks'").fetchone():
                collect_quality(store.db, batch)
            from .source_windows import collect as collect_windows

            removed_windows = collect_windows(store.db, now_ms, batch)
            from .numeric_pool import collect as collect_numeric
            from .quality_packets import collect as collect_packets

            removed_packets = collect_packets(store.db, batch)
            from .packet_store import collect as collect_record_packets

            removed_record_packets = (
                collect_record_packets(store.db, min(256, batch))
                if store.db.execute("SELECT 1 FROM market_meta WHERE key='packet_layout'").fetchone()
                else 0
            )
            removed_numeric = collect_numeric(store.db, batch)
            from .cohort_meter import collect_current

            removed_cohort_counters = collect_current(store.db, batch)
            garbage = store.db.execute(
                "SELECT body FROM market_body_counts WHERE refs=0 LIMIT ?", (batch,)
            ).fetchall()
            for row in garbage:
                store.db.execute("DELETE FROM runtime WHERE key=?", (BLOB_PREFIX + row[0],))
                store.db.execute("DELETE FROM market_body_counts WHERE body=?", (row[0],))
            telemetry = {
                "at_ms": now_ms,
                "expired_events": processed,
                "remaining_due_batch": len(due_keys - retired),
                "removed_services": service_removed,
                "condition_members_expired": condition_members_expired,
                "condition_groups_updated": condition_groups_updated,
                "removed_candles": len(candles) + removed_source_versions,
                "removed_context": len(contexts) + removed_context_tiles,
                "removed_summaries": len(quality),
                "removed_episode_summary_records": removed_episode_summaries,
                "removed_bodies": len(garbage),
                "removed_source_windows": removed_windows,
                "removed_numeric": removed_numeric,
                "removed_quality_components": removed_packets,
                "removed_record_packets": removed_record_packets,
                "removed_cohort_counters": removed_cohort_counters,
                "batch": batch,
                "state": "OK",
                "terminal_status": "EXPIRED_RETENTION_INCOMPLETE",
            }
            totals = store.get_runtime("market_retention_totals", {})
            for key, count in {
                "runs": 1,
                "expired_events": processed,
                "removed_services": service_removed,
                "condition_members_expired": condition_members_expired,
                "condition_groups_updated": condition_groups_updated,
                "removed_candles": len(candles) + removed_source_versions,
                "removed_context": len(contexts) + removed_context_tiles,
                "removed_summary_blocks": len(quality),
                "removed_episode_summary_records": removed_episode_summaries,
                "removed_bodies": len(garbage),
                "removed_source_windows": removed_windows,
                "removed_numeric": removed_numeric,
                "removed_quality_components": removed_packets,
                "removed_record_packets": removed_record_packets,
                "removed_cohort_counters": removed_cohort_counters,
            }.items():
                totals[key] = totals.get(key, 0) + count
            totals["at_ms"] = now_ms
            totals["last_transaction_work_seconds"] = round(time.monotonic() - started, 6)
            store.db.executemany(
                RUNTIME_UPSERT,
                (("market_retention", encode(telemetry)), ("market_retention_totals", encode(totals))),
            )
        progress = (
            removed
            + len(candles)
            + removed_source_versions
            + len(contexts)
            + removed_context_tiles
            + len(quality)
            + removed_episode_summaries
            + len(garbage)
            + removed_windows
            + removed_numeric
            + removed_packets
            + removed_record_packets
            + removed_cohort_counters
        )
        if progress and store.db.execute("PRAGMA freelist_count").fetchone()[0] > 256:
            store.db.execute("PRAGMA incremental_vacuum(32)").fetchall()
        return progress

    def _terminal(self, category: str, state: str) -> None:
        row = self.store.db.execute("SELECT value FROM market_meta WHERE key='expired_work'").fetchone()
        counts = json_payload(row[0]) if row else {}
        key = category + ":" + state + "->EXPIRED_RETENTION_INCOMPLETE"
        counts[key] = counts.get(key, 0) + 1
        self.store.db.execute(
            "INSERT INTO market_meta VALUES ('expired_work',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (encode(counts),),
        )
