"""Read-only boundary evidence for the online catalogue inbox."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .catalogue_queue import BYTES, CATEGORY
from .packet_io import Connection
from .storage import Store

TIMINGS = (
    "turns",
    "retired_in_service",
    "sql_call_wall_ns",
    "outside_sql_wall_ns",
    "shared_commit_wall_ns",
    "backlogged_gaps",
    "backlogged_gap_wall_ns",
)
# Noncumulative buckets within a snapshot; each bucket accumulates over time.
GAP_UPPER_MS = (50, 200, 1_000, 2_000, 5_000, 30_000, 60_000)


@dataclass
class ServiceMeter:
    runtime_id: str
    totals: dict[str, int] = field(default_factory=lambda: dict.fromkeys(TIMINGS, 0))
    gaps: list[int] = field(default_factory=lambda: [0] * (len(GAP_UPPER_MS) + 1))
    previous: tuple[int, int] | None = None  # end monotonic ns, newest still queued ID

    def measure(self, db: sqlite3.Connection, operation: Callable[[], None]) -> ServiceTurn | None:
        if not isinstance(db, Connection):
            operation()
            return None
        before = db.execute(
            "SELECT deleted_bytes,(SELECT id FROM market_record_pending ORDER BY id LIMIT 1)"
            " FROM market_counts WHERE category=?",
            (CATEGORY,),
        ).fetchone()
        if before is None or before[1] is None:
            operation()
            return None
        with db.measure_sql() as sql:
            started = time.perf_counter_ns()
            operation()
            finished = time.perf_counter_ns()
        after = db.execute(
            "SELECT deleted_bytes,(SELECT id FROM market_record_pending ORDER BY id DESC LIMIT 1)"
            " FROM market_counts WHERE category=?",
            (CATEGORY,),
        ).fetchone()
        if after is None or type(after[0]) is not int or type(before[0]) is not int:
            return None
        retired_bytes = after[0] - before[0]
        if retired_bytes < 0 or retired_bytes % BYTES:
            return None
        # Only count the gap if at least one row survived the entire wait.
        # AUTOINCREMENT IDs make this valid even if retention removed other rows.
        gap = started - self.previous[0] if self.previous and before[1] <= self.previous[1] else None
        return ServiceTurn(
            sql.wall_ns,
            max(0, finished - started - sql.wall_ns),
            gap,
            finished,
            after[1],
            retired_bytes // BYTES,
        )

    def committed(self, turn: ServiceTurn, commit_ns: int) -> None:
        self.totals["turns"] += 1
        self.totals["retired_in_service"] += turn.retired
        self.totals["sql_call_wall_ns"] += turn.sql_ns
        self.totals["outside_sql_wall_ns"] += turn.other_ns
        self.totals["shared_commit_wall_ns"] += commit_ns
        if turn.gap_ns is not None:
            self.totals["backlogged_gaps"] += 1
            self.totals["backlogged_gap_wall_ns"] += turn.gap_ns
            bucket = next(
                (i for i, bound in enumerate(GAP_UPPER_MS) if turn.gap_ns <= bound * 1_000_000),
                len(GAP_UPPER_MS),
            )
            self.gaps[bucket] += 1
        self.previous = (
            (turn.finished_ns, turn.remaining_through) if turn.remaining_through is not None else None
        )

    def snapshot(self) -> dict[str, Any]:
        return {
            "runtime_id": self.runtime_id,
            "published_ms": time.time_ns() // 1_000_000,
            "totals": dict(self.totals),
            "gap_buckets": list(self.gaps),
            "remaining_at_turn_end": self.previous,
        }


@dataclass(frozen=True)
class ServiceTurn:
    sql_ns: int
    other_ns: int
    gap_ns: int | None
    finished_ns: int
    remaining_through: int | None
    retired: int


def snapshot(
    store: Store, repack: dict[str, Any], captured_ms: int, runtime_id: str | None
) -> dict[str, Any]:
    row = store.db.execute(
        "SELECT records,inserted_bytes,deleted_bytes FROM market_counts WHERE category=?", (CATEGORY,)
    ).fetchone()
    if row is None:
        return {"state": "UNAVAILABLE", "reason": "QUEUE_NOT_INSTALLED"}
    pending, inserted, deleted = row
    if (
        any(type(value) is not int or value < 0 for value in row)
        or inserted % BYTES
        or deleted % BYTES
        or inserted - deleted != pending * BYTES
    ):
        return {"state": "UNAVAILABLE", "reason": "INCONSISTENT_QUEUE_COUNTERS"}
    oldest = store.db.execute("SELECT id,at_ms FROM market_record_pending ORDER BY id LIMIT 1").fetchone()
    if (oldest is None) != (pending == 0):
        return {"state": "UNAVAILABLE", "reason": "INCONSISTENT_QUEUE_COUNTERS"}
    timing = store.get_runtime("repack_worker", {}).get("catalogue_service")
    if timing and timing.get("runtime_id") != runtime_id:
        timing = None
    carry = timing.get("remaining_at_turn_end") if timing else None
    return {
        "state": "MEASURED",
        "captured_ms": captured_ms,
        "pending": pending,
        "admitted_total": inserted // BYTES,
        "retired_total": deleted // BYTES,
        "examined_total": repack.get("catalogue_queue", {}).get("queue_rows_examined", 0),
        "oldest_pending_age_ms": captured_ms - oldest[1] if oldest and 0 < oldest[1] <= captured_ms else None,
        "open_backlogged_gap_ns": time.perf_counter_ns() - carry[0]
        if carry and oldest and oldest[0] <= carry[1]
        else None,
        "timing": timing,
    }


def interval(old: dict[str, Any], new: dict[str, Any], *, same_runtime: bool) -> dict[str, Any]:
    if not same_runtime or old.get("state") != "MEASURED" or new.get("state") != "MEASURED":
        return {"state": "UNMEASURED", "reason": "MISSING_OR_DIFFERENT_RUNTIME_BOUNDARIES"}
    seconds = (new["captured_ms"] - old["captured_ms"]) / 1000
    if seconds <= 0:
        return {"state": "UNMEASURED", "reason": "NONPOSITIVE_COUNTER_INTERVAL"}
    counts = {
        name: new[name + "_total"] - old[name + "_total"] for name in ("admitted", "retired", "examined")
    }
    backlog = new["pending"] - old["pending"]
    if min(counts.values()) < 0 or counts["admitted"] - counts["retired"] != backlog:
        return {"state": "UNMEASURED", "reason": "RESET_OR_INCONSISTENT_COUNTERS"}
    result: dict[str, Any] = {
        "state": "MEASURED",
        "start_capture_ms": old["captured_ms"],
        "end_capture_ms": new["captured_ms"],
        **counts,
        "pending_start": old["pending"],
        "pending_end": new["pending"],
        "oldest_pending_age_ms_end": new.get("oldest_pending_age_ms"),
        "open_backlogged_gap_ns_end": new.get("open_backlogged_gap_ns"),
        "admitted_per_second": counts["admitted"] / seconds,
        "retired_per_second": counts["retired"] / seconds,
        "timing": {"state": "UNMEASURED"},
    }
    start, end = old.get("timing"), new.get("timing")
    if (
        start
        and end
        and start["runtime_id"] == end["runtime_id"]
        and end["published_ms"] > start["published_ms"]
    ):
        totals = {name: end["totals"][name] - start["totals"][name] for name in TIMINGS}
        gaps = [b - a for a, b in zip(start["gap_buckets"], end["gap_buckets"], strict=True)]
        if min(*totals.values(), *gaps) >= 0 and sum(gaps) == totals["backlogged_gaps"]:
            result["timing"] = {
                "state": "MEASURED",
                "start_publication_ms": start["published_ms"],
                "end_publication_ms": end["published_ms"],
                **totals,
                "gap_bucket_upper_ms": [*GAP_UPPER_MS, None],
                "gap_buckets": gaps,
            }
    return result
