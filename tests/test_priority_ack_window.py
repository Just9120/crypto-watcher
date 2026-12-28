from contextlib import closing

from cryptowatcher import priority_ack
from cryptowatcher.capacity import page_accounting
from cryptowatcher.storage import Store
from scripts.observe_capacity import advance

M = priority_ack.MINUTE_MS
START = 1_800_000_000_000


def test_priority_window_uses_exact_admission_cohort_and_retains_failures_across_restart(tmp_path):
    path = tmp_path / "ack.sqlite3"
    candidates = [{}, {}, {}, {}, {}, {}]
    early, on_time, late, lost, invalid, outside = candidates
    end = START + priority_ack.DAY_MS
    with closing(Store(path, 1)) as store, store.db:
        for candidate, admitted in zip(candidates, (START - 1, START, START + M, START + M, START + M, end)):
            priority_ack.admit(store, candidate, admitted)
    with closing(Store(path, 1)) as store, store.db:
        priority_ack.record(store, early, START - 4 * M, START + 2)  # larger ACK outside the admission cohort
        priority_ack.record(store, on_time, START, START + M)  # exactly 60 seconds
        priority_ack.record(store, late, START + M, START + 2 * M + 1)
        priority_ack.record(store, invalid, START + M + 1, START + 2 * M)
        priority_ack.record(store, outside, end, end + 1)  # after the exclusive right boundary
        priority_ack.record(store, {}, START, START + 1)  # old queued delivery without durable admission
        captured = priority_ack.snapshot(store, end + M, deep=True)
    result = priority_ack.window(captured, START, end)
    assert result["state"] == "FAIL"
    assert (result["admitted"], result["on_time"], result["late"], result["invalid_clock"]) == (4, 1, 1, 1)
    assert result["without_ack"] == 1 and result["on_time_share"] == 0.25
    assert result["max_lag_ms"] == M + 1
    assert lost["priority_admitted_ms"] == START + M


def test_ack_window_requires_maturity_and_cannot_pass_without_real_alerts():
    start = START
    end = START + M
    evidence = {"started_ms": start, "captured_ms": end + M, "buckets": []}
    assert priority_ack.window(evidence, start, end)["state"] == "NO_PRIORITY_ALERTS"
    assert priority_ack.window({**evidence, "captured_ms": end + M - 1}, start, end)["state"] == "UNMEASURED"
    assert priority_ack.window({**evidence, "started_ms": start + 1}, start, end)["state"] == "UNMEASURED"
    assert priority_ack.window({**evidence, "clock_fault_ms": end}, start, end)["state"] == "UNMEASURED"
    invalid = {"minute": START // M, "admitted": 1, "on_time": 2, "late": 0, "invalid_clock": 0}
    assert priority_ack.window({**evidence, "buckets": [invalid]}, start, end)["state"] == "UNMEASURED"


def test_expired_retry_cannot_replace_reused_minute_bucket(tmp_path):
    with closing(Store(tmp_path / "ack.sqlite3", 1)) as store, store.db:
        past, current = {}, {}
        now = START + priority_ack.BUCKETS * M
        priority_ack.admit(store, past, START)
        priority_ack.admit(store, current, now)
        priority_ack.record(store, past, START, now)
        priority_ack.record(store, current, now, now + 1)
        evidence = priority_ack.snapshot(store, now + 2 * M, deep=True)
        assert len(evidence["buckets"]) == 1
        assert priority_ack.window(evidence, now, now + M)["state"] == "PASS"
        assert priority_ack.window(evidence, START, START + M)["state"] == "UNMEASURED"


def test_observer_sample_gap_interrupts_and_final_waits_for_ack_grace():
    state = {
        "state": "OBSERVING",
        "baseline_ms": START,
        "final_not_before_ms": START + priority_ack.DAY_MS + M,
        "last_sample_ms": START,
    }
    end = START + priority_ack.DAY_MS
    value = {"at_ms": end, "stability_blockers": []}
    current = advance(state, value, end / 1000)
    assert current["state"] == "OBSERVING"
    assert current["interrupted_samples"] == 1
    assert current["last_blockers"] == ["OBSERVATION_SAMPLE_GAP_OR_CLOCK"]
    assert advance(current, {**value, "at_ms": end + M}, (end + M) / 1000)["state"] == "READY_FOR_FINAL"


def test_settling_waits_until_last_admission_minute_can_prove_ack():
    state = {
        "state": "WAITING_STABLE",
        "created_at": START / 1000,
        "stable_samples": 6,
        "stable_since_ms": START,
        "last_sample_ms": START + 25 * M,
    }
    end = START + 30 * M
    current = {"at_ms": end, "stability_blockers": [], "priority_ack_window": {}}
    pending = advance(state, current, end / 1000)
    assert pending["state"] == "WAITING_STABLE"
    assert advance(pending, {**current, "at_ms": end + M}, (end + M) / 1000)["state"] == "READY_FOR_BASELINE"


def test_page_accounting_uses_sqlite_pages_once_and_keeps_uncheckpointed_bytes_separate():
    storage = {
        "allocated_database_bytes": 400,
        "freelist_bytes": 50,
        "files": {"database": 350, "wal": 80, "shm": 10, "rollback_journal": 2},
    }
    measured = {"state": "PASS", "tables": {"data": 200, "sqlite_schema": 25}, "total_index_bytes": 75}
    result = page_accounting(storage, measured)
    assert result["table_pages_bytes"] == 200
    assert result["other_database_pages_bytes"] == 75  # includes schema bookkeeping
    assert result["working_file_bytes"] == 442
    assert result["snapshot_minus_database_file_bytes"] == 50
    assert page_accounting(storage, {**measured, "total_index_bytes": 350})["state"] == "INCONSISTENT"
