from contextlib import closing

from cryptowatcher import priority_ack
from cryptowatcher.capacity import page_accounting
from cryptowatcher.storage import Store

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


def test_wave_requires_comparable_timestamps_even_when_total_ack_meets_the_deadline():
    from scripts.tiered_radar_probe import valid_priority_timing

    receipt = dict(
        close_ms=100, receipt_ms=101, detection_ms=105, first_send_ms=110, last_send_ms=120, ack_ms=125
    )
    assert valid_priority_timing(receipt, 124)
    assert valid_priority_timing(receipt, 125)
    assert not valid_priority_timing({**receipt, "receipt_ms": 99}, 125)
    assert not valid_priority_timing({**receipt, "detection_ms": None}, 125)
    assert not valid_priority_timing(receipt, 119)
    assert not valid_priority_timing(receipt, 126)
