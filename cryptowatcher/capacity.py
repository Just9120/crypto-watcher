"""Read-only capacity evidence. Deep scans are explicit boundary measurements only."""

from __future__ import annotations

import math
import re
import sqlite3
import time
from typing import Any

from .config import (
    CLOSED_CANDLE_GRACE_MS,
    METADATA_REFRESH_SECONDS,
    SOURCE_REFRESH_GRACE_SECONDS,
    TICKER_REFRESH_SECONDS,
)
from .events import PREFIX
from .queue_health import snapshot as queue_snapshot
from .storage import StateError, Store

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
    markets = store.snapshot().settings.scan_markets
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
    if any(key not in ("spot", "linear") or key in markets for key in ingestion.get("market_errors", {})):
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
            for market in markets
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
