"""Bounded durable evidence for cohorts of admitted priority Telegram alerts."""

from __future__ import annotations

from typing import Any

from .storage import RUNTIME_UPSERT, Store, encode, json_payload

MINUTE_MS = 60_000
DAY_MS = 24 * 60 * MINUTE_MS
ACK_LIMIT_MS = 60_000
BUCKETS = 26 * 60
PREFIX = "telegram_priority_ack_minute:"
STARTED = "telegram_priority_ack_started_ms"
COUNTERS = ("admitted", "on_time", "late", "invalid_clock")


def initialize(store: Store, now_ms: int) -> None:
    """Called inside the writer transaction, even when no priority alerts occur."""
    store.db.execute(
        "INSERT OR IGNORE INTO runtime(key,payload_json) VALUES (?,?)", (STARTED, encode(now_ms))
    )


def _key(minute: int) -> str:
    return f"{PREFIX}{minute % BUCKETS:04d}"


def admit(store: Store, candidate: dict[str, Any], admitted_ms: int) -> None:
    initialize(store, admitted_ms)
    candidate["priority_admitted_ms"] = admitted_ms
    minute = admitted_ms // MINUTE_MS
    key = _key(minute)
    bucket = store.get_runtime(key, {})
    if bucket.get("minute", -1) > minute:
        # A regressed writer clock cannot overwrite evidence for a newer cohort.
        store.db.execute(RUNTIME_UPSERT, (PREFIX + "clock_fault", encode(bucket["minute"] * MINUTE_MS)))
        return
    if bucket.get("minute") != minute:
        bucket = {"minute": minute, "max_lag_ms": None, **dict.fromkeys(COUNTERS, 0)}
    bucket["admitted"] += 1
    store.db.execute(RUNTIME_UPSERT, (key, encode(bucket)))


def record(store: Store, candidate: dict[str, Any], close_ms: int, ack_ms: int) -> None:
    admitted_ms = candidate.get("priority_admitted_ms")
    if type(admitted_ms) is not int:
        return  # A pre-upgrade delivery cannot increase a measured cohort's numerator.
    minute = admitted_ms // MINUTE_MS
    key = _key(minute)
    bucket = store.get_runtime(key, {})
    if bucket.get("minute") != minute:
        return  # An old retry cannot overwrite another cohort after ring rotation.
    if not 0 < close_ms <= admitted_ms <= ack_ms:
        bucket["invalid_clock"] += 1
    else:
        lag_ms = ack_ms - close_ms
        bucket["on_time" if lag_ms <= ACK_LIMIT_MS else "late"] += 1
        bucket["max_lag_ms"] = max(bucket["max_lag_ms"] or 0, lag_ms)
    store.db.execute(RUNTIME_UPSERT, (key, encode(bucket)))


def _minute_rows(store: Store, start: int, end: int) -> list[dict[str, int]]:
    if end - start == BUCKETS:
        return [
            bucket for _, bucket in store.scan_runtime(PREFIX, BUCKETS + 1, before=PREFIX + "clock_fault")
        ]
    keys = [_key(minute) for minute in range(start, end)]
    placeholders = ",".join("?" for _ in keys)
    return [
        json_payload(row[0])
        for row in store.db.execute(f"SELECT payload_json FROM runtime WHERE key IN ({placeholders})", keys)
    ]


def snapshot(store: Store, now_ms: int, *, deep: bool) -> dict[str, Any]:
    state = {
        "started_ms": store.get_runtime(STARTED),
        "captured_ms": now_ms,
        "clock_fault_ms": store.get_runtime(PREFIX + "clock_fault"),
    }
    if deep:
        end = now_ms // MINUTE_MS + 1
        return {**state, "buckets": _minute_rows(store, end - BUCKETS, end)}
    end_ms = (now_ms - ACK_LIMIT_MS) // MINUTE_MS * MINUTE_MS
    started_ms = state["started_ms"]
    if type(started_ms) is not int:
        return {**state, "recent": {"state": "UNMEASURED"}}
    start_ms = max(start_of_window(started_ms), end_ms - 12 * MINUTE_MS)
    if start_ms >= end_ms:
        return {**state, "recent": {"state": "WARMING"}}
    rows = _minute_rows(store, start_ms // MINUTE_MS, end_ms // MINUTE_MS)
    return {**state, "recent": window({**state, "buckets": rows}, start_ms, end_ms)}


def start_of_window(baseline_ms: int) -> int:
    return ((baseline_ms + MINUTE_MS - 1) // MINUTE_MS) * MINUTE_MS


def window(evidence: dict[str, Any], start_ms: int, end_ms: int) -> dict[str, Any]:
    result: dict[str, Any] = {"state": "UNMEASURED", "from_ms": start_ms, "until_ms": end_ms}
    started = evidence.get("started_ms")
    captured = evidence.get("captured_ms")
    fault = evidence.get("clock_fault_ms")
    rows = evidence.get("buckets")
    if (
        start_ms % MINUTE_MS
        or end_ms % MINUTE_MS
        or end_ms <= start_ms
        or type(started) is not int
        or started > start_ms
        or type(captured) is not int
        or captured < end_ms + ACK_LIMIT_MS
        or captured // MINUTE_MS - start_ms // MINUTE_MS >= BUCKETS
        or (fault is not None and (type(fault) is not int or fault >= start_ms))
        or not isinstance(rows, list)
        or len(rows) > BUCKETS
    ):
        return result
    totals = dict.fromkeys(COUNTERS, 0)
    seen = set()
    max_lag_ms: int | None = None
    for row in rows:
        if not isinstance(row, dict) or type(row.get("minute")) is not int:
            return result
        minute = row["minute"]
        if not start_ms <= minute * MINUTE_MS < end_ms:
            continue
        if minute in seen or any(type(row.get(k)) is not int or row[k] < 0 for k in COUNTERS):
            return result
        if sum(row[k] for k in COUNTERS[1:]) > row["admitted"]:
            return result
        lag = row.get("max_lag_ms")
        if row["on_time"] or row["late"]:
            if type(lag) is not int or lag < 0 or (lag > ACK_LIMIT_MS) != (row["late"] > 0):
                return result
            max_lag_ms = max(max_lag_ms or 0, lag)
        elif lag is not None:
            return result
        seen.add(minute)
        for key in COUNTERS:
            totals[key] += row[key]
    admitted, on_time = totals["admitted"], totals["on_time"]
    return {
        **result,
        **totals,
        "state": ("NO_PRIORITY_ALERTS" if not admitted else "PASS" if admitted == on_time else "FAIL"),
        "without_ack": admitted - on_time - totals["late"] - totals["invalid_clock"],
        "on_time_share": on_time / admitted if admitted else None,
        "max_lag_ms": max_lag_ms,
    }
