"""Bounded private regrouping with unchanged logical records and retention.

Capture never changes state. Relocation requires the caller's writer transaction
and checks every actual binding/value/head/anchor again before any deletion.
Existing SQL guards own reference release/admission; no GC runs in the gap.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from . import (
    domain_packets,
    numeric_pool,
    packet_store,
    record_blocks,
    record_catalog,
    record_masks,
    source_windows,
)
from .catalogue_sql import read_snapshot
from .record_ownership import retain_bodies
from .storage import StateError, Store, encode

Binding = tuple[int, int, int | None, int | None, int]


@dataclass(frozen=True)
class Record:
    coordinate: record_blocks.Coordinate
    binding: Binding
    expires: int
    value: dict[str, Any]
    projection: dict[str, Any] | None

    @property
    def charge(self) -> int:
        return len(encode(self.value).encode()) + len(encode(self.projection).encode()) + 128


def capture(store: Store, coordinate: record_blocks.Coordinate) -> Record:
    with read_snapshot(store):
        return _capture(
            store, coordinate, lambda packet: domain_packets.read(store.db, packet, store.cached_bytes)
        )


def _capture(
    store: Store, coordinate: record_blocks.Coordinate, read_packet: Callable[[int], bytes]
) -> Record:
    saved = record_catalog.row(store.db, coordinate)
    if saved is None:
        raise StateError("Missing relocation record; data preserved")
    packet, slot, parent, expires, current = saved
    raw = read_packet(packet)
    value = record_blocks.read(raw, slot, coordinate, store.cached_bytes)
    projected = record_blocks.checked_projected(raw, slot, coordinate, store.cached_bytes)
    if parent is not None:
        root = store.db.execute("SELECT expires FROM market_record_parents WHERE id=?", (parent,)).fetchone()
        if root is None:
            raise StateError("Missing relocation parent; data preserved")
        expires = root[0]
    if type(expires) is not int:
        raise StateError("Missing relocation deadline; data preserved")
    return Record(coordinate, tuple(saved), expires, value, projected)


def _same(store: Store, expected: Record, read_packet: Callable[[int], bytes]) -> None:
    actual = _capture(store, expected.coordinate, read_packet)
    if (
        actual.binding != expected.binding
        or actual.expires != expected.expires
        or encode(actual.value) != encode(expected.value)
        or encode(actual.projection) != encode(expected.projection)
    ):
        raise StateError("Stale or changed relocation snapshot; data preserved")


_OLD_FROZEN = """CREATE TRIGGER market_record_frozen
    BEFORE UPDATE OF kind,public_uuid,revision,packet,slot ON market_records
    BEGIN SELECT RAISE(ABORT,'Immutable record coordinate'); END"""
_MOVE_GUARDS = {
    "market_record_frozen": """CREATE TRIGGER market_record_frozen BEFORE UPDATE OF kind,public_uuid,revision ON market_records
                BEGIN SELECT RAISE(ABORT,'Immutable record coordinate'); END""",
    "market_record_move_guard": """CREATE TRIGGER market_record_move_guard BEFORE UPDATE OF packet,slot ON market_records BEGIN
                SELECT CASE WHEN cw_record_move_qualified(OLD.kind,OLD.public_uuid,OLD.revision,
                       OLD.packet,OLD.slot,NEW.packet,NEW.slot)<>1 OR OLD.packet=NEW.packet
                    OR OLD.current<>NEW.current OR OLD.expires IS NOT NEW.expires
                    OR NOT EXISTS(SELECT 1 FROM market_packets WHERE id=OLD.packet AND refs>0)
                    OR NOT EXISTS(SELECT 1 FROM market_packets WHERE id=NEW.packet)
                    OR cw_owner_record(OLD.kind,OLD.public_uuid,OLD.revision,OLD.packet,OLD.slot,OLD.expires)<>1
                    OR cw_owner_record(NEW.kind,NEW.public_uuid,NEW.revision,NEW.packet,NEW.slot,NEW.expires)<>1
                    THEN RAISE(ABORT,'Unqualified immutable record move') END;
            END""",
    "market_record_slot_moved": """CREATE TRIGGER market_record_slot_moved AFTER UPDATE OF packet,slot ON market_records BEGIN
                UPDATE market_packets SET refs=refs+1 WHERE id=NEW.packet;
                UPDATE market_packets SET refs=refs-1 WHERE id=OLD.packet;
                UPDATE market_record_owners SET slots=cw_owner_remove(slots,OLD.slot),
                    checksum=cw_owner_digest(parent,packet,cw_owner_remove(slots,OLD.slot))
                    WHERE packet=OLD.packet AND cw_owner_has(slots,OLD.slot)=1;
                DELETE FROM market_record_owners WHERE packet=OLD.packet AND slots=zeroblob(8);
            END""",
}
_Move = tuple[int, bytes, int, int, int, int, int]
_MOVE_AUTHORITY: ContextVar[tuple[sqlite3.Connection, set[_Move]] | None] = ContextVar(
    "record_move_authority", default=None
)


def install_functions(db: sqlite3.Connection) -> None:
    def qualified(*row: Any) -> int:
        authority = _MOVE_AUTHORITY.get()
        return int(authority is not None and authority[0] is db and row in authority[1])

    db.create_function("cw_record_move_qualified", 7, qualified)


def install(store: Store) -> None:
    db = store.db
    if record_catalog.layout(db) != 3:
        return
    marker = db.execute("SELECT value FROM market_meta WHERE key='record_physical_move'").fetchone()
    installed = dict(
        db.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name IN (?,?,?)",
            tuple(_MOVE_GUARDS),
        )
    )
    expected = _MOVE_GUARDS if marker is not None else {"market_record_frozen": _OLD_FROZEN}
    if (
        (marker is not None and marker[0] != "1")
        or installed.keys() != expected.keys()
        or any(" ".join(installed[name].split()) != " ".join(sql.split()) for name, sql in expected.items())
    ):
        raise StateError("Unknown physical record relocation layout; database preserved")
    if marker is not None:
        return
    if db.in_transaction:
        raise StateError("Physical catalogue installation requires an outer boundary")
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DROP TRIGGER market_record_frozen")
        for sql in _MOVE_GUARDS.values():
            db.execute(sql)
        db.execute("INSERT INTO market_meta VALUES('record_physical_move','1')")


def check_move_leases(store: Store, records: list[Record]) -> None:
    numeric = Counter(identity for record in records for identity in numeric_pool.metric_ids(record.value))
    windows = Counter(
        identity for record in records for identity in source_windows.reference_ids(record.value)
    )
    raw = numeric_pool.raw_many(store.db, set(numeric))
    if any(raw[identity][1] < required for identity, required in numeric.items()):
        raise StateError("Missing catalogue numeric lease for physical relocation")
    keys = list(windows)
    for offset in range(0, len(keys), 128):
        batch = keys[offset : offset + 128]
        marks = ",".join("?" for _ in batch)
        counts = dict(
            store.db.execute(f"SELECT id,refs FROM market_source_windows WHERE id IN({marks})", batch)
        )
        if any(counts.get(identity, 0) < windows[identity] for identity in batch):
            raise StateError("Missing catalogue source lease for physical relocation")


def move_existing(store: Store, records: list[Record], proposed: bytes, bucket: int) -> None:
    db = store.db
    check_move_leases(store, records)
    publish = packet_store.append(db, "detail_packets", bucket, proposed)
    retain_bodies(db, publish, [record.value for record in records])
    record_masks.bind(db, publish, [record.binding[2] for record in records])
    qualified: set[_Move] = set()
    rows = []
    for slot, old in enumerate(records):
        key = (
            record_blocks.KINDS.index(old.coordinate.kind),
            record_catalog.binary(old.coordinate.identity),
            old.coordinate.revision,
        )
        qualified.add((*key, *old.binding[:2], publish, slot))
        rows.append((publish, slot, *key, *old.binding[:2], old.binding[4], old.binding[3]))
    token = _MOVE_AUTHORITY.set((db, qualified))
    try:
        for row in rows:
            changed = db.execute(
                "UPDATE market_records SET packet=?,slot=? WHERE kind=? "
                "AND public_uuid=? AND revision=? AND packet=? AND slot=? AND current=? AND expires IS ?",
                row,
            )
            if changed.rowcount != 1:
                raise StateError("Concurrent immutable record move; data preserved")
    finally:
        _MOVE_AUTHORITY.reset(token)


def relocate(store: Store, records: list[Record]) -> int:
    """Return the new/existing packet ID; an unchanged fresh retry has no DML.

    Failed validation/deletion/publication rolls back only this savepoint. The
    caller can preserve its other changes. Obsolete snapshots must be recaptured.
    """
    if store.readonly or not store.db.in_transaction:
        raise StateError("Relocation requires an outer writer transaction")
    if not 0 < len(records) <= record_blocks.MAX_RECORDS:
        raise StateError("Relocation record cardinality bound")
    if len({r.coordinate for r in records}) != len(records):
        raise StateError("Duplicate relocation coordinate")
    charge = 0
    for record in records:
        record.coordinate.validate()
        binding = record.binding
        if (
            len(binding) != 5
            or type(binding[0]) is not int
            or not 0 < binding[0] < 2**63
            or type(binding[1]) is not int
            or not 0 <= binding[1] < 64
            or type(binding[4]) is not int
            or binding[4] not in (0, 1)
            or (binding[2] is None) == (binding[3] is None)
            or binding[2] is not None
            and (type(binding[2]) is not int or not 0 < binding[2] < 2**63)
            or binding[3] is not None
            and type(binding[3]) is not int
            or type(record.expires) is not int
        ):
            raise StateError("Invalid relocation binding; data preserved")
        charge += record.charge
        if charge > record_blocks.MAX_EXPANDED:
            raise StateError("Relocation expanded group bound")
    buckets = {r.expires // 86400000 for r in records}
    if len(buckets) != 1:
        raise StateError("Relocation crosses retention day")
    entries = [(r.coordinate, r.value, r.projection) for r in records]
    proposed = record_blocks.pack(entries)

    @lru_cache(maxsize=8)
    def read_packet(packet: int) -> bytes:
        return domain_packets.read(store.db, packet, store.cached_bytes)

    with packet_store.atomic(store.db):
        # Each validation pass shares one writer snapshot. Every packet is
        # freshly authenticated on entry, and every coordinate is checked.
        for record in records:
            _same(store, record, read_packet)
        packets = {r.binding[0] for r in records}
        if len(packets) == 1:
            packet = next(iter(packets))
            if read_packet(packet) == proposed:
                return packet
        read_packet.cache_clear()  # Publication must read fresh bytes, including reused packet IDs.
        if (
            record_catalog.layout(store.db) == 3
            and store.db.execute("SELECT 1 FROM market_meta WHERE key='record_physical_move'").fetchone()
        ):
            move_existing(store, records, proposed, next(iter(buckets)))
        else:
            # Deletion releases each logical numeric/window lease and clears its
            # old owner bit through existing guards. Keep parents/membership intact.
            for record in records:
                coordinate, binding = record.coordinate, record.binding
                deleted = store.db.execute(
                    "DELETE FROM market_records WHERE kind=? AND public_uuid=? AND revision=? "
                    "AND packet=? AND slot=? AND current=? AND expires IS ?",
                    (
                        record_blocks.KINDS.index(coordinate.kind),
                        record_catalog.binary(coordinate.identity),
                        coordinate.revision,
                        binding[0],
                        binding[1],
                        binding[4],
                        binding[3],
                    ),
                ).rowcount
                if deleted != 1:
                    raise StateError("Concurrent relocation change; data preserved")
            added = record_catalog.append(
                store.db,
                entries,
                bucket=next(iter(buckets)),
                owners={r.coordinate: r.binding[2] for r in records},
                deadlines={r.coordinate: r.binding[3] for r in records},
                current=[r.coordinate for r in records if r.binding[4]],
            )
            if added != len(records):
                raise StateError("Incomplete relocation publication; data preserved")
        published: int | None = None
        for previous in records:
            actual = _capture(store, previous.coordinate, read_packet)
            if published is None:
                published = actual.binding[0]
            if (
                actual.binding[0] != published
                or actual.binding[2:] != previous.binding[2:]
                or actual.expires != previous.expires
                or encode(actual.value) != encode(previous.value)
                or encode(actual.projection) != encode(previous.projection)
            ):
                raise StateError("Relocation readback mismatch; data preserved")
        assert published is not None
        if packet_store.read(store.db, published) != proposed:
            raise StateError("Relocation frame changed; data preserved")
        return published
