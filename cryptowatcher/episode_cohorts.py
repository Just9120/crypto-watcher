"""Exact indexed episode cohort reports on the caller's fixed read snapshot."""

from __future__ import annotations

import sqlite3
import time
import uuid
from collections import Counter, defaultdict
from contextlib import closing
from typing import Any

from .episode_cohort_index import EPISODE, EVENT, PENDING_OVERLAY_LIMIT, Projector
from .events import PREFIX, History
from .record_blocks import Coordinate
from .storage import StateError, Store


class ProjectionBudget(Exception):
    pass


def copy_projection(db: sqlite3.Connection, deadline: float) -> None:
    for table, key in (
        ("market_episode_projection_events", "event"),
        ("market_episode_projection_heads", "episode"),
        ("market_episode_projection_unknown", "event"),
    ):
        schema = db.execute("SELECT sql FROM main.sqlite_master WHERE name=?", (table,)).fetchone()[0]
        db.execute(schema.replace("CREATE TABLE", "CREATE TEMP TABLE", 1))
        if table == "market_episode_projection_events":
            db.execute("CREATE INDEX temp.overlay_episode ON market_episode_projection_events(episode,event)")
            db.execute("CREATE INDEX temp.overlay_day ON market_episode_projection_events(day,event)")
        after = b""
        while time.monotonic() < deadline:
            boundary = db.execute(
                f"SELECT max({key}) FROM (SELECT {key} FROM main.{table} "
                f"WHERE {key}>? ORDER BY {key} LIMIT 4096)",
                (after,),
            ).fetchone()[0]
            if boundary is None:
                break
            db.execute(
                f"INSERT INTO temp.{table} SELECT * FROM main.{table} WHERE {key}>? AND {key}<=?",
                (after, boundary),
            )
            after = boundary
        else:
            raise ProjectionBudget


def read_cohorts(store: Store, seconds: float = 60) -> dict[str, Any]:
    if not store.readonly or not store.db.in_transaction:
        raise StateError("Episode cohorts require a dedicated read snapshot")
    db = store.db
    deadline = time.monotonic() + seconds
    if db.execute("SELECT ceiling<>cursor FROM market_episode_projection_scan").fetchone()[0]:
        return {"state": "PARTIAL_BUDGET", "reason": "COHORT_INDEX_BACKFILL"}
    pending = db.execute(
        "SELECT kind,identity FROM market_episode_projection_pending ORDER BY kind,identity LIMIT ?",
        (PENDING_OVERLAY_LIMIT + 1,),
    ).fetchall()
    if len(pending) > PENDING_OVERLAY_LIMIT:
        return {"state": "PARTIAL_BUDGET", "reason": "COHORT_INDEX_PENDING_BUDGET"}
    db.execute("SAVEPOINT projected_episode_snapshot")
    try:
        # Interruptible writes auto-roll back the whole SQLite transaction,
        # including the caller's snapshot. Limit scratch copies by key range.
        copy_projection(db, deadline)
        projection = Projector(store, temporary=True)
        for kind, identity in pending:
            if time.monotonic() >= deadline:
                raise ProjectionBudget
            projection.reconcile(kind, identity)
        coverage = db.execute("""SELECT (SELECT count(*) FROM temp.market_episode_projection_events) +
                         (SELECT count(*) FROM temp.market_episode_projection_unknown),
                         (SELECT count(*) FROM temp.market_episode_projection_heads)""").fetchone()
        exact = db.execute(
            """SELECT (SELECT count(*) FROM market_records WHERE kind=? AND revision=1),
                         (SELECT heads FROM market_catalogue_counts WHERE kind=?)""",
            (EVENT, EPISODE),
        ).fetchone()
        if tuple(coverage) != tuple(exact):
            return {"state": "PARTIAL_BUDGET", "reason": "COHORT_INDEX_POPULATION_MISMATCH"}
        history = History(store)
        prefix = PREFIX + "event:"
        with closing(
            db.execute("SELECT key FROM runtime WHERE key>=? AND key<?", (prefix, prefix + "~"))
        ) as keys:
            for (key,) in keys:
                if time.monotonic() >= deadline:
                    raise ProjectionBudget
                value = history.codec.record_value(store.get_runtime(key))
                if not isinstance(value, dict) or value.get("revision") != 1:
                    continue
                identity = value["event_id"]
                projection.delete_event(uuid.UUID(identity).bytes)
                projection.save(Coordinate("event", identity, 1), value, None)
        if db.execute("SELECT 1 FROM temp.market_episode_projection_unknown LIMIT 1").fetchone():
            return {"state": "PARTIAL_BUDGET", "reason": "MIXED_LEGACY_EVENT_UNITS"}
        prefix = PREFIX + "episode-head:"
        with closing(
            db.execute("SELECT key FROM runtime WHERE key>=? AND key<?", (prefix, prefix + "~"))
        ) as keys:
            for (key,) in keys:
                if time.monotonic() >= deadline:
                    raise ProjectionBudget
                episode = key[len(prefix) :]
                head = history.metadata("episode-head:" + episode)
                projection.save_head(episode, head["origin_event_id"])
        db.execute(
            "CREATE TEMP VIEW episode_cohort_members AS SELECT * FROM temp.market_episode_projection_events"
        )
        db.execute(
            "CREATE TEMP VIEW episode_cohort_heads AS SELECT * FROM temp.market_episode_projection_heads"
        )
        return report(db, max(0, deadline - time.monotonic()))
    except ProjectionBudget:
        return {"state": "PARTIAL_BUDGET", "reason": "TIME_OR_POPULATION_BUDGET"}
    finally:
        db.set_progress_handler(None, 0)
        if db.in_transaction:
            db.execute("ROLLBACK TO projected_episode_snapshot")
            db.execute("RELEASE projected_episode_snapshot")


DIMENSIONS = (
    "detector",
    "version",
    "settings",
    "profile",
    "market",
    "timeframe",
    "instrument",
    "universe",
    "direction",
)
FIELDS = ("day", *DIMENSIONS, "horizon", "methodology")


def report(db: sqlite3.Connection, seconds: float = 60) -> dict[str, Any]:
    """Aggregate authenticated rows with the source proving its own completeness.

    Each member row has immutable metadata from event revision 1. Each head is
    the origin reference of one current retained episode. Callers build the
    merged hot/cold views with hot precedence on the same read transaction.
    """
    deadline = time.monotonic() + seconds
    dimensions = ",".join(DIMENSIONS)
    selected = ",".join("m." + name for name in DIMENSIONS)
    fields_without_day = (*DIMENSIONS, "horizon")
    projected = ",".join(fields_without_day)
    database_table = "temp.episode_cohort_without_day"
    created = False
    members = episodes = facts = strengths = groups = membership_facts = 0
    marginal: dict[str, set[Any]] = defaultdict(set)
    without: Counter[str] = Counter()
    histogram: Counter[int] = Counter()
    reason: str | None = "TIME_OR_POPULATION_BUDGET"
    try:
        db.execute(f"""CREATE TABLE {database_table}(
            {",".join(name + " NOT NULL" for name in fields_without_day)},
            PRIMARY KEY ({projected})
        ) WITHOUT ROWID""")
        created = True
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        members, missing = db.execute("""
            SELECT count(*),count(*) FILTER (WHERE root.event IS NULL)
            FROM episode_cohort_members m LEFT JOIN episode_cohort_heads h ON h.episode=m.episode
            LEFT JOIN episode_cohort_members root ON root.event=h.origin AND root.episode=h.episode
        """).fetchone()
        if missing:
            reason = "MISSING_FROZEN_ORIGIN"
        else:
            episodes, facts = db.execute("""
                SELECT count(*),coalesce(sum(json_array_length(root.horizons)),0)
                FROM episode_cohort_heads h
                JOIN episode_cohort_members root ON root.event=h.origin AND root.episode=h.episode
            """).fetchone()
            strengths = db.execute("SELECT count(DISTINCT strength) FROM episode_cohort_members").fetchone()[
                0
            ]
            with closing(
                db.execute("""
                SELECT DISTINCT root.day FROM episode_cohort_heads h
                JOIN episode_cohort_members root ON root.event=h.origin AND root.episode=h.episode
                ORDER BY root.day
            """)
            ) as days:
                for (day,) in days:
                    groups_of_day = []
                    query = f"""
                        SELECT {dimensions},horizon,count(*) FROM (
                            SELECT DISTINCT m.episode,{selected},json_each.value AS horizon
                            FROM episode_cohort_members root
                            JOIN episode_cohort_heads h ON h.origin=root.event AND h.episode=root.episode
                            JOIN episode_cohort_members m ON m.episode=h.episode
                            CROSS JOIN json_each(root.horizons) WHERE root.day=?
                        ) GROUP BY {dimensions},horizon
                    """
                    with closing(db.execute(query, (day,))) as data:
                        for *key, density in data:
                            membership_facts += density
                            groups += 1
                            histogram[density] += 1
                            groups_of_day.append(tuple(key))
                            marginal["day"].add(day)
                            for name, value in zip(fields_without_day, key, strict=True):
                                marginal[name].add(value)
                    db.set_progress_handler(None, 0)
                    for offset in range(0, len(groups_of_day), 4096):
                        if time.monotonic() >= deadline:
                            raise ProjectionBudget
                        db.executemany(
                            f"INSERT OR IGNORE INTO {database_table} VALUES ({','.join('?' for _ in fields_without_day)})",
                            groups_of_day[offset : offset + 4096],
                        )
                    db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                    for index, name in enumerate(fields_without_day):
                        without[name] += len({key[:index] + key[index + 1 :] for key in groups_of_day})
                    if time.monotonic() >= deadline:
                        break
                else:
                    without["day"] = db.execute(f"SELECT count(*) FROM {database_table}").fetchone()[0]
                    without["methodology"] = groups
                    if groups:
                        marginal["methodology"].add("2")
                    if time.monotonic() < deadline:
                        reason = None
    except ProjectionBudget:
        pass
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_INTERRUPT:
            raise
    finally:
        db.set_progress_handler(None, 0)
        if created:
            db.execute(f"DROP TABLE IF EXISTS {database_table}")

    median = None
    cumulative = 0
    for density, count in sorted(histogram.items()):
        cumulative += count
        if cumulative > groups // 2:
            median = density
            break
    return {
        "state": "MEASURED_PROSPECTIVE" if reason is None else "PARTIAL_BUDGET",
        "reason": reason,
        "unit": "EPISODE",
        "event_records": members,
        "event_revisions": {1: members},
        "episode_records": episodes,
        "facts_if_archived": facts,
        "membership_facts_if_archived": membership_facts,
        "cohort_days_if_archived": groups,
        "density_histogram": dict(histogram),
        "density_mean": membership_facts / max(1, groups),
        "density_median": median,
        "dimension_cardinality": {key: len(values) for key, values in marginal.items()},
        "distinct_without_dimension": {field: without[field] for field in FIELDS},
        "distinct_strengths": strengths,
        "groups_overlap": True,
        "limitations": [
            "Live first-revision membership only; archived summaries are separate",
            "One numeric result per episode/horizon; group Ns are not additive",
            "Exact indexed metadata on a single snapshot within the diagnostic time budget",
        ],
    }
