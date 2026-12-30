"""Resumable episode metadata projection for the cold detail catalogue."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from functools import lru_cache
from typing import Any

from . import domain_packets, record_blocks, record_catalog, record_masks
from .config import ArchivedOwnerSettings
from .events import History
from .history_codec import MARKER, SCHEMA
from .storage import StateError, Store, encode

DAY_MS = 86_400_000
PENDING_OVERLAY_LIMIT = 4096
EVENT, EPISODE = (record_blocks.KINDS.index(name) for name in ("event", "episode"))


def installed(db: sqlite3.Connection) -> bool:
    return (
        db.execute("SELECT 1 FROM sqlite_master WHERE name='market_episode_projection_scan'").fetchone()
        is not None
    )


def install(db: sqlite3.Connection) -> None:
    if installed(db):
        return
    if db.in_transaction:
        raise StateError("Episode projection installation requires an outer boundary")
    try:
        db.executescript("""BEGIN IMMEDIATE;
        CREATE TABLE market_episode_projection_scan(id INTEGER PRIMARY KEY CHECK(id=1),
          ceiling INTEGER NOT NULL, cursor INTEGER NOT NULL CHECK(cursor<=ceiling));
        INSERT INTO market_episode_projection_scan SELECT 1,coalesce(max(id),0),0 FROM market_packets;
        CREATE TABLE market_episode_projection_pending(kind INTEGER NOT NULL, identity BLOB NOT NULL,
          PRIMARY KEY(kind,identity)) WITHOUT ROWID;
        CREATE TABLE market_episode_projection_events(event BLOB PRIMARY KEY,episode BLOB NOT NULL,day INTEGER NOT NULL,
          horizons TEXT NOT NULL,detector TEXT NOT NULL,version TEXT NOT NULL,settings INTEGER NOT NULL,
          profile TEXT NOT NULL,market TEXT NOT NULL,timeframe TEXT NOT NULL,instrument TEXT NOT NULL,
          universe TEXT NOT NULL,direction TEXT NOT NULL,strength) WITHOUT ROWID;
        CREATE INDEX market_episode_projection_by_episode ON market_episode_projection_events(episode,event);
        CREATE INDEX market_episode_projection_by_day ON market_episode_projection_events(day,event);
        CREATE TABLE market_episode_projection_heads(episode BLOB PRIMARY KEY,origin BLOB NOT NULL) WITHOUT ROWID;
        CREATE TABLE market_episode_projection_unknown(event BLOB PRIMARY KEY) WITHOUT ROWID;
    """)
        for operation, row in (("INSERT", "NEW"), ("DELETE", "OLD"), ("UPDATE OF current", "NEW")):
            condition = (
                f"({row}.kind={EPISODE} AND NEW.current<>OLD.current)"
                if operation.startswith("UPDATE")
                else f"({row}.kind={EVENT} AND {row}.revision=1) OR ({row}.kind={EPISODE} AND {row}.current=1)"
            )
            db.execute(f"""CREATE TRIGGER market_episode_projection_note_{operation.split()[0].lower()}
                AFTER {operation} ON market_records WHEN {condition} BEGIN
                    INSERT INTO market_episode_projection_pending VALUES({row}.kind,{row}.public_uuid)
                    ON CONFLICT(kind,identity) DO NOTHING;
                END""")
        for table, estimate in (
            (
                "market_episode_projection_events",
                "120+length(CAST({row}.instrument AS BLOB))+length(CAST({row}.horizons AS BLOB))",
            ),
            ("market_episode_projection_heads", "48"),
            ("market_episode_projection_pending", "32"),
            ("market_episode_projection_unknown", "32"),
        ):
            inserted, deleted = estimate.format(row="NEW"), estimate.format(row="OLD")
            db.execute(f"""CREATE TRIGGER {table}_meter_insert AFTER INSERT ON {table} BEGIN
                INSERT INTO market_counts VALUES('prospective_indexes',1,{inserted},{inserted},0)
                ON CONFLICT(category) DO UPDATE SET records=records+1,
                  logical_bytes=logical_bytes+excluded.logical_bytes,inserted_bytes=inserted_bytes+excluded.inserted_bytes;
            END""")
            db.execute(f"""CREATE TRIGGER {table}_meter_delete AFTER DELETE ON {table} BEGIN
                UPDATE market_counts SET records=records-1,logical_bytes=logical_bytes-{deleted},
                    deleted_bytes=deleted_bytes+{deleted} WHERE category='prospective_indexes';
            END""")
        db.commit()
    except BaseException:
        db.rollback()
        raise


class Projector:
    def __init__(self, store: Store, *, temporary: bool = False) -> None:
        self.store = store
        self.history = History(store)
        self.horizons = lru_cache(maxsize=128)(self.read_horizons)
        self.schema = "temp" if temporary else "main"

    def read_horizons(self, form: str) -> str:
        item = self.history.codec.unpack(json.loads(form))["settings_snapshot"]
        return json.dumps(ArchivedOwnerSettings.decode(item).outcome_horizons)

    def save(
        self, coordinate: record_blocks.Coordinate, value: dict[str, Any], head: dict[str, Any] | None
    ) -> None:
        db = self.store.db
        identity = uuid.UUID(coordinate.identity).bytes
        if coordinate.kind == "episode":
            if encode(head) != encode(self.history._head("episode", value, coordinate.key, bounded=True)):
                raise StateError("Invalid projected episode origin")
            self.save_head(coordinate.identity, value["origin_event_id"])
            return
        if coordinate.kind != "event" or coordinate.revision != 1:
            raise StateError("Unexpected episode projection coordinate")
        if value.get("outcome_unit") != "EPISODE":
            db.execute(
                f"DELETE FROM {self.schema}.market_episode_projection_events WHERE event=?", (identity,)
            )
            db.execute(
                f"INSERT OR IGNORE INTO {self.schema}.market_episode_projection_unknown VALUES(?)",
                (identity,),
            )
            return
        settings = value["settings_snapshot"]
        frozen = {"settings_snapshot": settings}
        if MARKER in value:
            storage = value[MARKER]
            if storage["schema"] != SCHEMA:
                raise StateError("Invalid cohort origin storage schema")
            if reference := storage["fields"].get("settings_snapshot"):
                frozen[MARKER] = {"schema": SCHEMA, "fields": {"settings_snapshot": reference}}
        projected = (
            identity,
            uuid.UUID(value["episode_id"]).bytes,
            value["reference_time_ms"] // DAY_MS,
            self.horizons(encode(frozen)),
            value["detector_id"],
            value["detector_version"],
            value["settings_revision"],
            settings.get("profile", "custom"),
            value["market_type"],
            value["timeframe"],
            value["symbol"],
            settings["alert_universe_mode"],
            value["direction"],
            value["strength"],
        )
        existing = db.execute(
            f"SELECT * FROM {self.schema}.market_episode_projection_events WHERE event=?", (identity,)
        ).fetchone()
        if existing is not None and tuple(existing) == projected:
            return
        self.delete_event(identity)
        db.execute(
            f"INSERT INTO {self.schema}.market_episode_projection_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            projected,
        )

    def save_head(self, episode: str, origin: str) -> None:
        self.store.db.execute(
            f"INSERT INTO {self.schema}.market_episode_projection_heads VALUES(?,?) "
            "ON CONFLICT(episode) DO UPDATE SET origin=excluded.origin "
            "WHERE origin<>excluded.origin",
            (uuid.UUID(episode).bytes, uuid.UUID(origin).bytes),
        )

    def packet(self, packet: int) -> None:
        db = self.store.db
        raw = domain_packets.read(db, packet, self.store.cached_bytes)
        selected = []
        bindings = []
        for slot, (coordinate, _) in enumerate(record_blocks.projections(raw)):
            if (
                coordinate.kind == "event"
                and coordinate.revision != 1
                or coordinate.kind not in ("event", "episode")
            ):
                continue
            identity = uuid.UUID(coordinate.identity).bytes
            kind = record_blocks.KINDS.index(coordinate.kind)
            row = db.execute(
                "SELECT packet,slot,expires,current FROM market_records "
                "WHERE kind=? AND public_uuid=? AND revision=?",
                (kind, identity, coordinate.revision),
            ).fetchone()
            if row is not None and row[0] == packet and (kind == EVENT or row[3]):
                if row[1] != slot:
                    raise StateError("Invalid episode projection packet binding")
                bindings.append((slot, row[2]))
                selected.append((slot, coordinate))
        if record_catalog.layout(db) == 3:
            record_masks.check_packet_owners(db, packet, bindings)
        found = record_blocks.read_slots(raw, selected)
        for (_, coordinate), (value, head) in zip(selected, found, strict=True):
            self.save(coordinate, value, head)

    def reconcile(self, kind: int, identity: bytes) -> None:
        db = self.store.db
        if kind == EVENT:
            clause = "revision=1"
        elif kind == EPISODE:
            clause = "current=1"
        else:
            raise StateError("Invalid pending episode projection kind")
        rows = db.execute(
            "SELECT packet,slot,revision,expires FROM market_records "
            "WHERE kind=? AND public_uuid=? AND " + clause + " LIMIT 2",
            (kind, identity),
        ).fetchall()
        if len(rows) > 1:
            raise StateError("Conflicting current episode projection")
        if rows:
            packet, slot, revision, expires = rows[0]
            coordinate = record_blocks.Coordinate(
                record_blocks.KINDS[kind], str(uuid.UUID(bytes=identity)), revision
            )
            if record_catalog.layout(db) == 3:
                record_masks.check_packet_owners(db, packet, [(slot, expires)])
            raw = domain_packets.read(db, packet, self.store.cached_bytes)
            [(value, head)] = record_blocks.read_slots(raw, [(slot, coordinate)])
            self.save(coordinate, value, head)
        elif kind == EVENT:
            self.delete_event(identity)
        else:
            db.execute(
                f"DELETE FROM {self.schema}.market_episode_projection_heads WHERE episode=?", (identity,)
            )
        if self.schema == "main":
            db.execute(
                "DELETE FROM main.market_episode_projection_pending WHERE kind=? AND identity=?",
                (kind, identity),
            )

    def delete_event(self, identity: bytes) -> None:
        self.store.db.execute(
            f"DELETE FROM {self.schema}.market_episode_projection_events WHERE event=?", (identity,)
        )
        self.store.db.execute(
            f"DELETE FROM {self.schema}.market_episode_projection_unknown WHERE event=?", (identity,)
        )


def advance(store: Store, batch: int, deadline: float) -> bool:
    if not store.db.in_transaction:
        raise StateError("Episode projection advancement requires a writer transaction")
    db = store.db
    ceiling, cursor = db.execute(
        "SELECT ceiling,cursor FROM market_episode_projection_scan WHERE id=1"
    ).fetchone()
    if not 0 <= cursor <= ceiling:
        raise StateError("Invalid episode projection checkpoint")
    projector = Projector(store)
    rows = db.execute(
        """SELECT p.id,CASE WHEN p.refs>0 THEN a.category END FROM market_packets p JOIN market_packet_arenas a ON p.arena=a.id
        WHERE p.id>? AND p.id<=? ORDER BY p.id LIMIT ?""",
        (cursor, ceiling, batch),
    ).fetchall()
    if not rows:
        cursor = ceiling
    for packet, category in rows:
        if time.monotonic() >= deadline:
            break
        if category == "detail_packets":
            projector.packet(packet)
        cursor = packet
    db.execute("UPDATE market_episode_projection_scan SET cursor=? WHERE id=1", (cursor,))
    rows = db.execute(
        "SELECT kind,identity FROM market_episode_projection_pending ORDER BY kind,identity LIMIT ?", (batch,)
    ).fetchall()
    for kind, identity in rows:
        if time.monotonic() >= deadline:
            break
        projector.reconcile(kind, identity)
    return (
        cursor == ceiling
        and not db.execute("SELECT 1 FROM market_episode_projection_pending LIMIT 1").fetchone()
    )


def backfill_pending(db: sqlite3.Connection) -> bool:
    row = db.execute("SELECT ceiling,cursor FROM market_episode_projection_scan WHERE id=1").fetchone()
    if row is None or not 0 <= row[1] <= row[0]:
        raise StateError("Invalid episode projection checkpoint")
    return row[1] != row[0]


def pending(db: sqlite3.Connection) -> bool:
    return (
        backfill_pending(db)
        or db.execute("SELECT 1 FROM market_episode_projection_pending LIMIT 1").fetchone() is not None
    )


def blocks_cohort_measurement(db: sqlite3.Connection) -> bool:
    return (
        backfill_pending(db)
        or db.execute(
            "SELECT 1 FROM market_episode_projection_pending ORDER BY kind,identity LIMIT 1 OFFSET ?",
            (PENDING_OVERLAY_LIMIT,),
        ).fetchone()
        is not None
    )
