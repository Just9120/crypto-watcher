"""Schema checks for reading installed generation-two episode tables."""

from __future__ import annotations

import sqlite3

from .storage import StateError


def installed(db: sqlite3.Connection) -> bool:
    marker = db.execute("SELECT value FROM market_meta WHERE key='episode_summary'").fetchone()
    tables = db.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
        "AND name IN ('market_episode_results','market_episode_members','market_episode_provenance')"
    ).fetchone()[0]
    if marker is None and not tables:
        return False
    if marker is None or marker[0] != "1" or tables != 3:
        raise StateError("Unknown or incomplete episode summary layout; database preserved")
    return True


def install(db: sqlite3.Connection) -> None:
    if installed(db):
        return
    if db.in_transaction:
        raise StateError("Episode summary installation requires an outer boundary")
    try:
        db.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE market_episode_provenance(
                id TEXT PRIMARY KEY, payload TEXT NOT NULL,
                refs INTEGER NOT NULL DEFAULT 0 CHECK(refs>=0)) WITHOUT ROWID;
            CREATE INDEX market_episode_provenance_unused ON market_episode_provenance(id) WHERE refs=0;
            CREATE TABLE market_episode_results(
                episode_id TEXT NOT NULL, horizon INTEGER NOT NULL,
                method TEXT NOT NULL, day INTEGER NOT NULL, expires_day INTEGER NOT NULL,
                fact TEXT NOT NULL, provenance TEXT NOT NULL REFERENCES market_episode_provenance(id),
                PRIMARY KEY(episode_id,horizon,method)) WITHOUT ROWID;
            CREATE INDEX market_episode_results_expiry ON market_episode_results(expires_day,episode_id);
            CREATE INDEX market_episode_results_day ON market_episode_results(day,episode_id);
            CREATE TABLE market_episode_members(
                episode_id TEXT NOT NULL, signature TEXT NOT NULL,
                dimensions TEXT NOT NULL, provenance TEXT NOT NULL REFERENCES market_episode_provenance(id),
                PRIMARY KEY(episode_id,signature)) WITHOUT ROWID;
            INSERT INTO market_meta VALUES('episode_summary','1');
        """)
        for table in ("market_episode_results", "market_episode_members"):
            db.execute(
                f"CREATE TRIGGER {table}_provenance_insert AFTER INSERT ON {table} BEGIN "
                "UPDATE market_episode_provenance SET refs=refs+1 WHERE id=NEW.provenance; END"
            )
            db.execute(
                f"CREATE TRIGGER {table}_provenance_delete AFTER DELETE ON {table} BEGIN "
                "UPDATE market_episode_provenance SET refs=refs-1 WHERE id=OLD.provenance; END"
            )
            db.execute(
                f"CREATE TRIGGER {table}_immutable BEFORE UPDATE ON {table} BEGIN "
                "SELECT RAISE(ABORT,'Immutable episode summary'); END"
            )
        # Small exact counters; diagnostics never scan the summary population.
        for table, columns in (
            ("market_episode_provenance", ("id", "payload")),
            ("market_episode_results", ("episode_id", "method", "fact", "provenance")),
            ("market_episode_members", ("episode_id", "signature", "dimensions", "provenance")),
        ):

            def size(alias: str) -> str:
                return "+".join(f"length(CAST({alias}.{c} AS BLOB))" for c in columns)

            for event, statement in (
                (
                    "INSERT",
                    f"INSERT INTO market_counts VALUES('quality_episodes',1,{size('NEW')},{size('NEW')},0) "
                    "ON CONFLICT(category) DO UPDATE SET records=records+1,"
                    "logical_bytes=logical_bytes+excluded.logical_bytes,"
                    "inserted_bytes=inserted_bytes+excluded.inserted_bytes;",
                ),
                (
                    "DELETE",
                    f"UPDATE market_counts SET records=records-1,logical_bytes=logical_bytes-({size('OLD')}),"
                    f"deleted_bytes=deleted_bytes+({size('OLD')}) WHERE category='quality_episodes';",
                ),
            ):
                db.execute(
                    f"CREATE TRIGGER {table}_{event.lower()} AFTER {event} ON {table} BEGIN {statement} END"
                )
        db.commit()
    except BaseException:
        db.rollback()
        raise
