"""Prepare historical packet fixtures for offline codec verification."""

from __future__ import annotations

import time
from contextlib import closing
from pathlib import Path

from cryptowatcher import indexed_frame, packet_store, record_blocks
from cryptowatcher import shared_records as shared
from cryptowatcher.storage import Store

PREPARE_SECONDS = 5


def _budget(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise TimeoutError("Shared read preparation deadline exceeded")


def read_batch(
    path: Path, owner: int, identities: list[int], now: int, *, scalar_units: bool = False
) -> shared.Prepared | None:
    """One snapshot and maximal original prefix within both expanded bounds."""
    if not 0 < len(identities) <= 32:
        raise ValueError("Invalid shared read preparation bound")
    deadline = time.monotonic() + PREPARE_SECONDS
    with closing(Store(path, owner, readonly=True)) as store:
        store.clock_ms = lambda: now
        store.db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        store.db.execute("BEGIN")
        selected: list[int] = []
        projection_size = body_size = 0
        for identity in identities:
            _budget(deadline)
            row = store.db.execute(
                "SELECT refs,bundle_checked FROM market_packets WHERE id=?", (identity,)
            ).fetchone()
            if (
                row is None
                or row[0] <= 0
                or row[1] != 1
                or store.db.execute(
                    "SELECT 1 FROM market_shared_members WHERE packet=?", (identity,)
                ).fetchone()
            ):
                return None
            raw = packet_store.read(store.db, identity)
            if not raw.startswith(record_blocks.MAGIC):
                raise ValueError("Unsupported shared source encoding; old data preserved")
            projection, body = record_blocks.frames(raw)
            p = indexed_frame.layout(projection)[0][-1]
            b = indexed_frame.layout(body)[0][-1]
            if selected and max(projection_size + p, body_size + b) > indexed_frame.MAX_BYTES:
                break
            projection_size += p
            body_size += b
            selected.append(identity)
        while selected:
            _budget(deadline)
            try:
                prepared = shared.prepare(store.db, selected, scalar_units=scalar_units)
            except indexed_frame.FrameSizeError:
                if len(selected) == 1:
                    raise
                selected = selected[: len(selected) // 2]
                continue
            _budget(deadline)
            return prepared
    return None
