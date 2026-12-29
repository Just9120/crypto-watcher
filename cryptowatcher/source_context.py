"""Public ticker/instrument snapshots with explicit historical availability."""

from __future__ import annotations

import json
import zlib
from collections.abc import Callable, Collection
from typing import Any

from .storage import Store, encode

CONTEXT_PREFIX = "source-context:v1:"
CONTEXT_WINDOW_MS = 3_600_000


def prefix(kind: str, instrument: str) -> str:
    return f"{CONTEXT_PREFIX}{kind}:{instrument}:"


def save(store: Store, kind: str, instrument: str, value: dict[str, Any]) -> None:
    if store.bounded and kind != "mapping":
        from .market_storage import save_context

        save_context(store.db, kind, instrument, value)
        return
    key = prefix(kind, instrument) + f"{value['available_at_ms']:016d}"
    previous = store.get_runtime(key)
    if previous is not None and encode(previous) != encode(value):
        raise ValueError("Conflicting public source snapshot")
    store.db.execute("INSERT OR IGNORE INTO runtime VALUES (?,?)", (key, encode(value)))

    # A late close can still need the snapshot preceding the last complete hourly bar.
    # Keep that predecessor even when instrument metadata changes infrequently.
    start = prefix(kind, instrument)
    cutoff = start + f"{max(0, value['available_at_ms'] - CONTEXT_WINDOW_MS):016d}"
    store.db.execute(
        "DELETE FROM runtime WHERE key>=? AND key<(SELECT max(key) FROM runtime WHERE key>=? AND key<=?)",
        (start, start, cutoff),
    )


def expire_retired_context(
    store: Store, cursor: str, instruments: Collection[str], discovered: Collection[str], now_ms: int
) -> str:
    """Visit a single snapshot family after delivery, using completed market discovery."""
    if store.bounded or now_ms <= CONTEXT_WINDOW_MS or not discovered:
        return cursor
    with store.db:
        row = store.db.execute(
            "SELECT key FROM runtime WHERE key>=? AND key<? ORDER BY key LIMIT 1",
            (cursor, CONTEXT_PREFIX + "~"),
        ).fetchone()
        if row is None:
            return CONTEXT_PREFIX
        group, _, stamp = row[0].rpartition(":")
        instrument = group.rsplit(":", 1)[-1]
        start, end = group + ":", group + ":~"
        if len(stamp) != 16 or not stamp.isdecimal():
            return row[0] + "\x00"
        if instrument.partition("/")[0] in discovered and instrument not in instruments:
            cutoff = start + f"{now_ms - CONTEXT_WINDOW_MS:016d}"
            store.db.execute("DELETE FROM runtime WHERE key>=? AND key<?", (start, cutoff))
        return end


def at(store: Store, kind: str, instrument: str, cutoff_ms: int) -> dict[str, Any] | None:
    if store.bounded and kind != "mapping":
        from .market_storage import read_context

        return read_context(store.db, kind, instrument, cutoff_ms)
    start = prefix(kind, instrument)
    row = store.db.execute(
        "SELECT payload_json FROM runtime WHERE key>=? AND key<=? ORDER BY key DESC LIMIT 1",
        (start, start + f"{cutoff_ms:016d}"),
    ).fetchone()
    return json.loads(row[0]) if row else None


def mapping_count(store: Store) -> int:
    return store.db.execute(
        "SELECT COUNT(DISTINCT substr(key, 1, length(key)-16)) FROM runtime "
        "WHERE key GLOB 'source-context:v1:mapping:*'"
    ).fetchone()[0]


def context(
    store: Store,
    instrument: str,
    cutoff_ms: int,
    *,
    on_error: Callable[[str, Exception], None] | None = None,
) -> dict[str, Any]:
    values = {}
    for kind in ("ticker", "instrument"):
        try:
            values[kind] = at(store, kind, instrument, cutoff_ms)
        except (ValueError, TypeError, KeyError, zlib.error) as exc:
            if on_error is None:
                raise
            on_error(kind, exc)
            values[kind] = None
    return values
