"""Bounded read-only diagnostics; expensive queue counts cannot gate liveness."""

from __future__ import annotations

import json
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .events import History
from .source_context import mapping_count
from .storage import Store

STORAGE_SAMPLES = "radar:v1:storage_samples"
STORAGE_SAMPLE_MS = 15 * 60_000
DATABASE_FILES = {"database": "", "wal": "-wal", "shm": "-shm", "rollback_journal": "-journal"}


def measure_indexes(store: Store, seconds: float = 0.25) -> dict[str, Any]:
    # APSW supplies dbstat on hosts whose standard sqlite3 lacks it. A separate
    # process keeps its SQLite library and locks independent of the active writer.
    try:
        result = subprocess.run(
            [sys.executable, "-m", "cryptowatcher.storage_pages", str(store.path.resolve()), str(seconds)],
            capture_output=True,
            check=True,
            timeout=seconds + 2,
        )
    except subprocess.TimeoutExpired:
        return {"state": "UNAVAILABLE", "reason": "PAGE_MEASUREMENT_TIMEOUT"}
    return json.loads(result.stdout)


def working_storage(store: Store) -> dict[str, Any]:
    files = {}
    for name, suffix in DATABASE_FILES.items():
        try:
            files[name] = store.path.with_name(store.path.name + suffix).stat().st_size
        except FileNotFoundError:
            files[name] = 0
    page_size = store.db.execute("PRAGMA page_size").fetchone()[0]
    free_pages = store.db.execute("PRAGMA freelist_count").fetchone()[0]
    pages = store.db.execute("PRAGMA page_count").fetchone()[0]
    return {
        "at_ms": time.time_ns() // 1_000_000,
        "working_bytes": sum(files.values()),
        "files": files,
        "free_page_bytes": free_pages * page_size,
        "occupied_page_bytes": (pages - free_pages) * page_size,
    }


def file_inventory(database: Path, logs: list[Path], temporary: list[Path]) -> dict[str, Any]:
    """Count named files once, including hard links across categories. Read metadata only."""
    seen = set()
    groups: dict[str, Any] = {}
    for label, paths in (
        ("sqlite", [database.with_name(database.name + suffix) for suffix in DATABASE_FILES.values()]),
        ("application_logs", logs),
        ("temporary", temporary),
    ):
        size = aliases = missing = 0
        for path in paths:
            try:
                info = path.stat()
            except FileNotFoundError:
                if label != "sqlite" or path == database:
                    missing += 1
                continue
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Storage inventory expects individual regular files")
            identity = (info.st_dev, info.st_ino) if info.st_ino else path.resolve()
            if identity in seen:
                aliases += 1
            else:
                seen.add(identity)
                size += info.st_size
        groups[label] = {"bytes": size if paths else None, "duplicates": aliases, "missing": missing}
    return {
        "scope": "SQLITE_AND_NAMED_FILES",
        "at_ms": time.time_ns() // 1_000_000,
        "observed_bytes": sum(group["bytes"] or 0 for group in groups.values()),
        "groups": groups,
    }


def sample_storage(store: Store) -> None:
    now_ms = time.time_ns() // 1_000_000
    points = store.get_runtime(STORAGE_SAMPLES, [])
    if points and 0 <= now_ms - points[-1]["at_ms"] < STORAGE_SAMPLE_MS:
        return
    latest = working_storage(store)
    # A backwards clock starts a new series. Keep exactly two actual measurements.
    prior = points[-1:] if points and points[-1]["at_ms"] < latest["at_ms"] else []
    store.put_runtime(STORAGE_SAMPLES, [*prior, latest])


def storage_report(store: Store) -> dict[str, Any]:
    current = working_storage(store)
    points = store.get_runtime(STORAGE_SAMPLES, [])
    previous = next((point for point in points if point["at_ms"] < current["at_ms"]), None)
    current["change"] = (
        {
            "since_ms": previous["at_ms"],
            "elapsed_ms": current["at_ms"] - previous["at_ms"],
            "working_bytes": current["working_bytes"] - previous["working_bytes"],
            "occupied_page_bytes": current["occupied_page_bytes"] - previous["occupied_page_bytes"],
            "files": {name: size - previous["files"][name] for name, size in current["files"].items()},
        }
        if previous is not None
        else None
    )
    return current


def snapshot(store: Store, seconds: float = 3) -> dict[str, Any]:
    history = History(store)
    settings = store.snapshot()
    deadline = time.monotonic() + seconds

    def bounded(read: Callable[[], Any]) -> Any:
        query_deadline = min(deadline, time.monotonic() + 0.5)
        store.db.set_progress_handler(lambda: int(time.monotonic() > query_deadline), 1000)
        try:
            return read()
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_INTERRUPT:
                raise
            return {"state": "PENDING", "reason": "DIAGNOSTIC_QUERY_BUDGET"}
        finally:
            store.db.set_progress_handler(None, 0)

    ingestion = store.get_runtime("ingestion", {"state": "PENDING"})
    stamp = ingestion.get("at")
    age = time.time() - stamp if type(stamp) in (int, float) and stamp > 0 else None
    ingestion.update(
        diagnostic_age_seconds=round(age, 1) if age is not None else None,
        diagnostic_state="FRESH" if age is not None and 0 <= age <= 30 else "STALE",
    )

    return {
        "at_ms": int(time.time() * 1000),
        "storage": storage_report(store),
        "database": {
            "layout": "personal_radar" if store.has_radar_cards and not store.bounded else "legacy",
            "schema": store.db.execute("PRAGMA user_version").fetchone()[0],
            "snapshot_bytes": store.db.execute("PRAGMA page_count").fetchone()[0]
            * store.db.execute("PRAGMA page_size").fetchone()[0],
        },
        "configuration_revision": settings.revision,
        "heartbeat": store.get_runtime("heartbeat", {}),
        "last_poll": store.get_runtime("last_poll_status", {"state": "PENDING"}),
        "telegram_delivery": store.get_runtime("telegram_delivery", {"state": "PENDING"}),
        "telegram_ack_slo": store.get_runtime("telegram_ack_slo", {}),
        "ingestion": ingestion,
        "radar": bounded(history.diagnostics),
        "enrichment": {
            "enabled": settings.settings.enrichment_enabled,
            "ticker_cadence_ms": 60_000,
            "oi_cadence_ms": 300_000,
            "worker": store.get_runtime("enrichment", {"state": "PENDING"}),
            "mapping_count": bounded(lambda: mapping_count(store)),
            "optional": True,
        },
        "digest": {
            "preferences": history.get("digest-preferences", {"enabled": False}),
            "pending": bounded(lambda: history.count("digest-pending:")),
            "last_unknown": history.get("digest-ack:last-unknown"),
            "target": history.get("target:telegram", {"state": "READY"}),
        },
    }
