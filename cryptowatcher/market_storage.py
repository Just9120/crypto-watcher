"""Optional v2 market layout: one immutable candle value and shared window references.

Enabled only by the explicit fresh-history reset, never while opening an old DB.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import zlib
from collections.abc import Generator
from typing import Any

DAY = 86_400_000
FIELDS = (
    "start",
    "step",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "turnover",
    "source",
    "received_ms",
    "server_ms",
)


def detail_source_retained(anchor: int, detail_days: int, cutoff: int) -> bool:
    return anchor > 0 and anchor + detail_days * DAY > cutoff


def due_source_rows(
    db: sqlite3.Connection,
    table: str,
    order: tuple[str, ...],
    fields: str,
    now: int,
    batch: int,
    *,
    protected: bool,
) -> Generator[Any, None, None]:
    """Page past retained inputs without extending their stored expiry timestamps."""
    marker = "retention_source_cursor:" + table
    columns = ",".join(order)
    query = f"SELECT {columns},{fields} FROM {table} WHERE {order[0]}<=?"
    tail = f" ORDER BY {columns} LIMIT ?"
    saved = db.execute("SELECT value FROM market_meta WHERE key=?", (marker,)).fetchone()
    rows = []
    if saved is not None and protected:
        after = json.loads(saved[0])
        if not isinstance(after, list) or len(after) != len(order):
            raise ValueError("Invalid source retention cursor")
        placeholders = ",".join("?" for _ in order)
        rows = db.execute(
            query + f" AND ({columns})>({placeholders})" + tail, (now, *after, batch)
        ).fetchall()
    if not rows:
        rows = db.execute(query + tail, (now, batch)).fetchall()
    last = None
    completed = False
    try:
        for row in rows:
            yield row[len(order) :]
            last = tuple(row[: len(order)])
        completed = True
    finally:
        if protected and last is not None and (not completed or len(rows) == batch):
            db.execute(
                "INSERT INTO market_meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (marker, json.dumps(last, separators=(",", ":"))),
            )
        elif saved is not None and (completed or not protected):
            db.execute("DELETE FROM market_meta WHERE key=?", (marker,))


def candle_deadline(
    db: sqlite3.Connection,
    stream: int,
    start: int,
    step: int,
    anchor: int,
    now: int,
    candle_days: int,
    detail_days: int,
) -> int:
    """One existing retention/hold rule shared by legacy rows and source tiles."""
    expiry = max(start + step + candle_days * DAY, anchor + detail_days * DAY)
    held = db.execute(
        "SELECT MAX(expires) FROM market_holds WHERE stream=? AND start<=? AND end>? AND expires>?",
        (stream, start, start, now),
    ).fetchone()[0]
    return max(expiry, min(held, now + 3600000)) if held else expiry


def enable(db: sqlite3.Connection) -> None:
    if db.execute("SELECT 1 FROM runtime LIMIT 1").fetchone():
        raise ValueError("Fresh market layout requires empty runtime")
    # Only the empty, newly prepared reset candidate reaches this path.
    # Incremental vacuum later releases expired pages in small bounded batches.
    db.execute("PRAGMA auto_vacuum=INCREMENTAL")
    db.execute("VACUUM")
    # Large immutable JSON envelopes use the ordinary rowid table. WITHOUT
    # ROWID's quarter-page local payload threshold otherwise creates a mostly
    # empty overflow page per1..2KiB record. Narrow normalized tables remain
    # WITHOUT ROWID; this choice is qualified by the storage measurement fixture.
    db.executescript("""
        CREATE TABLE market_streams(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
        CREATE TABLE market_candles(
            stream INTEGER NOT NULL REFERENCES market_streams(id),
            start INTEGER NOT NULL, revision INTEGER NOT NULL,
            payload BLOB NOT NULL, needed_until INTEGER NOT NULL DEFAULT 0, purge_after INTEGER NOT NULL,
            PRIMARY KEY(stream,start,revision)) WITHOUT ROWID;
        CREATE INDEX market_candle_expiry ON market_candles(purge_after,stream,start,revision);
        CREATE TABLE market_context_bodies(id INTEGER PRIMARY KEY,digest BLOB NOT NULL UNIQUE,payload BLOB NOT NULL,refs INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX market_context_garbage ON market_context_bodies(refs,id);
        CREATE TABLE market_context(
            stream INTEGER NOT NULL REFERENCES market_streams(id), kind TEXT NOT NULL,
            at INTEGER NOT NULL, body INTEGER NOT NULL REFERENCES market_context_bodies(id),
            timing BLOB NOT NULL, needed_anchor INTEGER NOT NULL DEFAULT 0, purge_after INTEGER NOT NULL,
            PRIMARY KEY(stream,kind,at)) WITHOUT ROWID;
        CREATE INDEX market_context_body ON market_context(body);
        CREATE INDEX market_context_expiry ON market_context(purge_after,stream,kind,at);
        CREATE TABLE market_holds(key TEXT PRIMARY KEY, stream INTEGER NOT NULL,
            start INTEGER NOT NULL,end INTEGER NOT NULL,expires INTEGER NOT NULL) WITHOUT ROWID;
        CREATE INDEX market_hold_stream ON market_holds(stream,start,end);
        CREATE TABLE market_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL) WITHOUT ROWID;
        CREATE TABLE market_lifetimes(
            key TEXT PRIMARY KEY, expires INTEGER NOT NULL, category TEXT NOT NULL,event_id TEXT) WITHOUT ROWID;
        CREATE INDEX market_lifetime_event ON market_lifetimes(event_id,key);
        CREATE INDEX market_lifetime_expiry ON market_lifetimes(expires,key);
        CREATE TABLE market_body_counts(body TEXT PRIMARY KEY,refs INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID;
        CREATE INDEX market_body_garbage ON market_body_counts(refs,body);
        CREATE TRIGGER market_blob_insert AFTER INSERT ON runtime WHEN NEW.key GLOB 'historyblob:v1:*' BEGIN
            INSERT OR IGNORE INTO market_body_counts VALUES (substr(NEW.key,16),0);
        END;
        CREATE TABLE market_body_links(
            owner TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(owner,body)) WITHOUT ROWID;
        CREATE INDEX market_body_reverse ON market_body_links(body,owner);
        CREATE TABLE market_counts(category TEXT PRIMARY KEY, records INTEGER NOT NULL,
            logical_bytes INTEGER NOT NULL) WITHOUT ROWID;
        CREATE TRIGGER market_link_insert AFTER INSERT ON market_body_links BEGIN
            UPDATE market_body_counts SET refs=refs+1 WHERE body=NEW.body;
        END;
        CREATE TRIGGER market_link_delete AFTER DELETE ON market_body_links BEGIN
            UPDATE market_body_counts SET refs=refs-1 WHERE body=OLD.body;
        END;
        CREATE TRIGGER market_context_insert AFTER INSERT ON market_context BEGIN
            UPDATE market_context_bodies SET refs=refs+1 WHERE id=NEW.body;
        END;
        CREATE TRIGGER market_context_delete AFTER DELETE ON market_context BEGIN
            UPDATE market_context_bodies SET refs=refs-1 WHERE id=OLD.body;
        END;
        PRAGMA user_version=2;
    """)

    from .quality_summary import create
    from .storage_meter import create as create_meter

    create(db)
    create_meter(db)
    from .episode_summary import install as install_episodes

    install_episodes(db)
    from .expiry_index import install as install_expiry

    install_expiry(db)
    from .quality_layout import install as install_quality

    install_quality(db)
    from .source_windows import install as install_windows

    install_windows(db)
    from .numeric_pool import install as install_numeric

    install_numeric(db)
    from .quality_packets import install as install_packets

    install_packets(db)
    from .context_integrity import install as install_context_integrity

    install_context_integrity(db)
    from .reference_layout import install as install_references

    install_references(db)
    from .quality_meter import install as install_quality_meter

    install_quality_meter(db)
    from .cohort_meter import install as install_cohort_meter

    install_cohort_meter(db)
    from .runtime_meter import install as install_runtime_meter

    install_runtime_meter(db)
    from .cohort_meter import align_empty

    align_empty(db)


def active(db: sqlite3.Connection) -> bool:
    return db.execute("PRAGMA user_version").fetchone()[0] == 2


def encoded(value: Any) -> bytes:
    raw = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()
    compressed = zlib.compress(raw, 1)
    return b"Z" + compressed if len(compressed) < len(raw) else b"J" + raw


def decoded(payload: bytes, maximum: int = 8192) -> Any:
    if payload.startswith((b"CW2\x00", b"CW3\x00", b"CH1\x00")):
        from .record_codec import binary_payload

        raw = binary_payload(payload).encode()
        if len(raw) > maximum:
            raise ValueError("Compact value exceeds decoder bound")
        return json.loads(raw)
    if not payload or payload[:1] not in (b"J", b"Z"):
        raise ValueError("Invalid compact candle encoding")
    if payload[:1] == b"Z":
        reader = zlib.decompressobj()
        raw = reader.decompress(payload[1:], maximum + 1)
        if not reader.eof or reader.unused_data or reader.unconsumed_tail:
            raise ValueError("Invalid compact candle frame")
    else:
        raw = payload[1:]
    if len(raw) > maximum:
        raise ValueError("Compact candle exceeds decoder bound")
    return json.loads(raw)


def stream_id(db: sqlite3.Connection, name: str, *, create: bool = False) -> int | None:
    if create:
        db.execute("INSERT OR IGNORE INTO market_streams(name) VALUES (?)", (name,))
    row = db.execute("SELECT id FROM market_streams WHERE name=?", (name,)).fetchone()
    return row[0] if row else None


def admit(
    db: sqlite3.Connection, stream: str, candle: dict[str, Any], needed_until: int = 0
) -> tuple[int, int, int]:
    return admit_many(db, stream, [candle], needed_until)[0]


def admit_many(
    db: sqlite3.Connection,
    stream: str,
    candles: list[dict[str, Any]],
    needed_until: int = 0,
    *,
    cache: Any = None,
) -> list[tuple[int, int, int]]:
    from .candle_access import admit_many as tiled_admit
    from .candle_access import writing
    from .sources import Candle

    if not candles:
        return []
    if writing(db):
        return tiled_admit(db, stream, candles, needed_until, cache=cache)
    validated = []
    for candle in candles:
        c = Candle(**candle)
        if c != Candle.parse(c.row(), stream.rsplit("/", 1)[1], c.source, c.received_ms, c.server_ms):
            raise ValueError("Invalid normalized candle")
        validated.append(c)
    sid = stream_id(db, stream, create=True)
    assert sid is not None
    settings = json.loads(db.execute("SELECT settings_json FROM owner_settings LIMIT 1").fetchone()[0])
    result = []
    for candle, c in zip(candles, validated, strict=True):
        value = encoded([candle[f] for f in FIELDS])
        expiry = max(
            c.end + settings.get("candle_retention_days", 3) * DAY,
            needed_until + settings.get("detail_retention_days", 30) * DAY,
        )
        result.append(admit_value(db, int(sid), c.start, needed_until, expiry, value))
    return result


def admit_value(
    db: sqlite3.Connection, sid: int, start: int, needed_until: int, expiry: int, value: bytes
) -> tuple[int, int, int]:
    """Insert one already validated value; source admission owns validation."""
    from .storage import encode
    from .storage_meter import record_source

    weight = len(encode(decoded(value)).encode())
    previous = db.execute(
        "SELECT revision,payload,needed_until FROM market_candles WHERE stream=? AND start=? ORDER BY revision DESC",
        (sid, start),
    ).fetchall()
    for row in previous:
        if bytes(row[1]) == value:
            if needed_until and not row[2]:
                record_source(db, "candles", 0, weight)
            if needed_until > row[2]:
                db.execute(
                    "UPDATE market_candles SET needed_until=?,purge_after=max(purge_after,?) WHERE stream=? AND start=? AND revision=?",
                    (needed_until, expiry, sid, start, row[0]),
                )
            return sid, start, row[0]
    revision = previous[0][0] + 1 if previous else 0
    db.execute(
        "INSERT INTO market_candles VALUES (?,?,?,?,?,?)",
        (sid, start, revision, value, needed_until, expiry),
    )
    record_source(db, "candles", weight, weight if needed_until else 0)
    return sid, start, revision


def public(payload: bytes) -> dict[str, Any]:
    values = decoded(payload)
    if not isinstance(values, list) or len(values) != len(FIELDS):
        raise ValueError("Invalid compact candle fields")
    return dict(zip(FIELDS, values))


def read(
    db: sqlite3.Connection,
    stream: str,
    start: int = 0,
    end: int = 2**63 - 1,
    limit: int | None = None,
    *,
    cache: Any = None,
) -> list[dict[str, Any]]:
    sid = stream_id(db, stream)
    if sid is None:
        return []
    from .candle_access import installed
    from .candle_access import read as mixed_read

    if installed(db):
        return mixed_read(db, sid, start, end, limit, cache)
    suffix = " ORDER BY c.start DESC" if limit is not None else " ORDER BY c.start"
    query = (
        """SELECT c.payload FROM market_candles c WHERE c.stream=? AND c.start>=? AND c.start<?
        AND c.revision=(SELECT MAX(v.revision) FROM market_candles v WHERE v.stream=c.stream AND v.start=c.start)"""
        + suffix
    )
    args: tuple[Any, ...] = (sid, start, end)
    if limit is not None:
        query += " LIMIT ?"
        args += (limit,)
    return [public(bytes(r[0])) for r in db.execute(query, args)]


def window(
    db: sqlite3.Connection, stream: str, candles: list[dict[str, Any]], expires: int, *, cache: Any = None
) -> dict[str, Any]:
    from .candle_access import admit_window, writing

    tiled = writing(db)
    if tiled:
        points, all_tiled = admit_window(db, stream, candles, expires, cache=cache)
    else:
        points, all_tiled = admit_many(db, stream, candles, expires, cache=cache), False
    if not points:
        raise ValueError("Empty source window")
    raw = json.dumps(
        candles, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()
    reference = compact_reference(
        points[0][0], [[p[1], p[2]] for p in points], hashlib.sha256(raw).hexdigest()
    )
    if all_tiled and db.in_transaction:
        # Admission just checked these actual values/revisions and renewed all
        # exact leases. No writer or await intervenes before this descriptor.
        return {"mode": "source-cells", "stream": reference["stream"], "runs": reference["runs"]}
    if tiled:
        from .source_cells import convert

        cells = convert(db, reference, cache=cache)
        if cells is not None:
            return cells
    from .source_windows import intern, lease_deadline

    return intern(db, reference, lease_deadline(db, expires, max(c["start"] + c["step"] for c in candles)))


def compact_reference(stream: int, points: list[list[int]], sha: str) -> dict[str, Any]:
    """Exact arithmetic runs, including order, gaps and candle revisions."""
    runs: list[list[int]] = []
    for start, revision in points:
        if runs and revision == runs[-1][3]:
            previous = runs[-1]
            delta = start - (previous[0] + previous[1] * (previous[2] - 1))
            if previous[2] == 1 or delta == previous[1]:
                if previous[2] == 1:
                    previous[1] = delta
                previous[2] += 1
                continue
        runs.append([start, 0, 1, revision])
    return {"mode": "source-runs", "stream": stream, "runs": runs, "sha256": sha}


def reference_points(reference: dict[str, Any]) -> list[Any]:
    import base64

    if reference.get("mode") in ("source-runs", "source-cells"):
        fields = {"mode", "stream", "runs"} | ({"sha256"} if reference["mode"] == "source-runs" else set())
        if set(reference) != fields or not isinstance(reference["runs"], list):
            raise ValueError("Invalid source runs")
        points: list[Any] = []
        for run in reference["runs"]:
            if (
                not isinstance(run, list)
                or len(run) != 4
                or any(type(v) is not int for v in run)
                or not 0 <= run[0] < 2**63
                or not 0 <= run[3] < 2**63
                or not -(2**63) < run[1] < 2**63
                or run[2] < 1
                or len(points) + run[2] > 65536
            ):
                raise ValueError("Invalid source run coordinate")
            if not 0 <= run[0] + (run[2] - 1) * run[1] < 2**63:
                raise ValueError("Invalid source run endpoint")
            points.extend([[run[0] + i * run[1], run[3]] for i in range(run[2])])
        return points
    if (
        set(reference) != {"mode", "stream", "points", "sha256"}
        or reference.get("mode") != "source"
        or not isinstance(reference["points"], str)
        or len(reference["points"]) > 4 * 1024 * 1024
    ):
        raise ValueError("Invalid source window reference")
    return decoded(base64.b64decode(reference["points"], validate=True), 2 * 1024 * 1024)


def restore_window(db: sqlite3.Connection, reference: dict[str, Any], *, cache: Any = None) -> bytes:
    return checked_window(db, reference, cache=cache)[0]


def checked_window(
    db: sqlite3.Connection, reference: dict[str, Any], *, cache: Any = None
) -> tuple[bytes, bool]:
    """Full old hash plus an ephemeral proof that every value came from a tile."""
    if isinstance(reference, dict) and reference.get("mode") == "source-ref":
        from .source_windows import load

        if set(reference) != {"mode", "id"}:
            raise ValueError("Invalid shared source reference")
        reference = load(db, reference["id"])

    if type(reference.get("stream")) is not int:
        raise ValueError("Invalid source window reference")
    points = reference_points(reference)
    if not isinstance(points, list) or not 0 < len(points) <= 65536:
        raise ValueError("Invalid source window coordinates")
    from .candle_access import Lookup

    cells = reference.get("mode") == "source-cells"
    reader = Lookup(db, reference["stream"], cache, require_tiles=cells)
    candles = []
    for point in points:
        if (
            not isinstance(point, list)
            or len(point) != 2
            or any(type(v) is not int or not 0 <= v < 2**63 for v in point)
        ):
            raise ValueError("Invalid candle coordinate")
        candles.append(reader.point(*point))
    raw = json.dumps(
        candles, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()
    if not cells and hashlib.sha256(raw).hexdigest() != reference["sha256"]:
        raise ValueError("Source window hash mismatch")
    return raw, reader.all_frozen


def context_public(db: sqlite3.Connection, row: Any) -> dict[str, Any]:
    body = db.execute("SELECT payload FROM market_context_bodies WHERE id=?", (row[0],)).fetchone()
    if body is None:
        raise ValueError("Missing context body")
    return {**decoded(bytes(body[0]), 131072), **decoded(bytes(row[1]), 8192)}


def save_context(
    db: sqlite3.Connection, kind: str, instrument: str, value: dict[str, Any], anchor: int = 0
) -> tuple[int, str, int]:
    from .storage import encode
    from .storage_meter import record_source

    sid = stream_id(db, instrument, create=True)
    assert sid is not None
    when = value["available_at_ms"]
    settings = json.loads(db.execute("SELECT settings_json FROM owner_settings LIMIT 1").fetchone()[0])
    expires = max(
        when + settings.get("candle_retention_days", 3) * DAY,
        anchor + settings.get("detail_retention_days", 30) * DAY,
    )
    from . import context_tile_codec, context_tiles

    tiled = context_tiles.cold(db, sid, kind, when)
    if tiled is not None:
        if encode(context_tile_codec.public(context_tile_codec.get(*tiled))) != encode(value):
            raise ValueError("Conflicting public source snapshot")
        before = context_tile_codec.get(*tiled)
        context_tiles.renew(db, tiled, anchor=anchor, purge=expires)
        if anchor and not before.anchor:
            record_source(db, "context", 0, len(encode(value).encode()))
        return sid, kind, when
    timing = {k: v for k, v in value.items() if k in ("available_at_ms", "market_observation_ms")}
    stable = {k: v for k, v in value.items() if k not in timing}
    raw = encoded(stable)
    digest = hashlib.sha256(
        json.dumps(
            stable, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode()
    ).digest()
    db.execute("INSERT OR IGNORE INTO market_context_bodies(digest,payload) VALUES (?,?)", (digest, raw))
    body = db.execute("SELECT id,payload FROM market_context_bodies WHERE digest=?", (digest,)).fetchone()
    if decoded(bytes(body[1]), 131072) != stable:
        raise ValueError("Conflicting context digest")
    previous = db.execute(
        "SELECT body,timing,needed_anchor FROM market_context WHERE stream=? AND kind=? AND at=?",
        (sid, kind, when),
    ).fetchone()
    if previous is not None and encode(context_public(db, previous)) != encode(value):
        raise ValueError("Conflicting public source snapshot")
    db.execute(
        "INSERT INTO market_context(stream,kind,at,body,timing,needed_anchor,purge_after) VALUES (?,?,?,?,?,?,?) ON CONFLICT(stream,kind,at) DO UPDATE SET needed_anchor=max(needed_anchor,excluded.needed_anchor),purge_after=max(purge_after,excluded.purge_after)",
        (sid, kind, when, body[0], encoded(timing), anchor, expires),
    )
    weight = len(encode(value).encode())
    record_source(
        db,
        "context",
        weight if previous is None else 0,
        weight if anchor and (previous is None or not previous[2]) else 0,
    )
    return sid, kind, when


def read_context(db: sqlite3.Connection, kind: str, instrument: str, cutoff: int) -> dict[str, Any] | None:
    from . import context_tile_codec, context_tiles

    sid = stream_id(db, instrument)
    if sid is None:
        return None
    point = context_tiles.lookup(db, sid, kind, cutoff, exact=False)
    return context_tile_codec.public(point) if point is not None else None


def context_window(db: sqlite3.Connection, stream: str, value: dict[str, Any], anchor: int) -> dict[str, Any]:
    points = {
        k: list(save_context(db, k, stream.rsplit("/", 1)[0], v, anchor)) if v is not None else None
        for k, v in value.items()
    }
    raw = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()
    from .context_integrity import freeze

    return freeze(db, {k: [p[0], p[2]] if p is not None else None for k, p in points.items()}, raw)


def restore_context(db: sqlite3.Connection, ref: dict[str, Any]) -> bytes:
    if (
        set(ref) != {"mode", "points", "sha256"}
        or not isinstance(ref["points"], dict)
        or set(ref["points"]) - {"ticker", "instrument"}
    ):
        raise ValueError("Invalid context reference")
    result: dict[str, Any] = {}
    for kind, point in ref["points"].items():
        if point is None:
            result[kind] = None
            continue
        if (
            not isinstance(point, list)
            or len(point) != 3
            or type(point[0]) is not int
            or type(point[2]) is not int
            or point[1] != kind
        ):
            raise ValueError("Invalid context coordinate")
        from . import context_tile_codec, context_tiles

        found = context_tiles.lookup(db, point[0], kind, point[2])
        if found is None:
            raise ValueError("Missing retained context")
        result[kind] = context_tile_codec.public(found)
    raw = json.dumps(
        result, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()
    if hashlib.sha256(raw).hexdigest() != ref["sha256"]:
        raise ValueError("Context hash mismatch")
    return raw
