import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from cryptowatcher import capacity, catalogue_service, packet_io
from cryptowatcher.outcomes import OutcomeWorker
from cryptowatcher.storage import Store
from cryptowatcher.storage_repack import work
from tests.legacy_market import MINUTE, NOW, observe
from tests.test_bounded_storage import bounded
from tests.test_catalogue_repack import complete


def test_catalogue_interval_reads_actual_admission_retirement_and_examined_without_restart(store):
    bounded(store)
    complete(store)
    store.put_runtime("runtime_instance", {"id": "test-instance"})
    meter = catalogue_service.ServiceMeter("test-instance")
    store.put_runtime("repack_worker", {"catalogue_service": meter.snapshot()})
    with closing(Store(store.path, store.owner_id, readonly=True)) as reader:
        before = capacity.snapshot(reader)
        observe(store, OutcomeWorker(store), NOW + 10 * MINUTE)
        admitted = capacity.snapshot(reader)["catalogue_service"]
        live = admitted["admitted_total"] - before["catalogue_service"]["admitted_total"]
        assert live > 2 and admitted["pending"] == live

        # An out-of-band registry cascade is retirement, with no work examined.
        with store.db:
            store.db.execute(
                "DELETE FROM market_runtime_keys WHERE id = (SELECT rid FROM market_record_pending ORDER BY id LIMIT 1)"
            )
        removed = capacity.snapshot(reader)["catalogue_service"]
        assert removed["retired_total"] == admitted["retired_total"] + 1
        assert removed["examined_total"] == admitted["examined_total"]

        for _ in range(30):
            work(store, NOW + 10 * MINUTE, batch=1, seconds=0.1, catalogue_service=meter)
            if meter.totals["backlogged_gaps"] > 0:
                break
        store.put_runtime("repack_worker", {"catalogue_service": meter.snapshot()})
        after = capacity.snapshot(reader)
        summary = capacity.interval(before, after)["catalogue_service"]
        assert summary["state"] == "MEASURED"
        assert summary["admitted"] == live
        assert summary["retired"] == live - summary["pending_end"]
        assert summary["examined"] > 0
        timing = summary["timing"]
        assert timing["state"] == "MEASURED" and timing["turns"] >= 2
        assert timing["sql_call_wall_ns"] > 0 and timing["shared_commit_wall_ns"] > 0
        assert timing["retired_in_service"] == summary["retired"] - 1 > 0
        assert timing["outside_sql_wall_ns"] > 0
        assert sum(timing["gap_buckets"]) == timing["backlogged_gaps"] > 0
        assert (
            capacity.interval(before, {**after, "runtime_instance": {"id": "restart"}})["catalogue_service"][
                "state"
            ]
            == "UNMEASURED"
        )

        store.put_runtime("runtime_instance", {"id": "restart"})
        assert capacity.snapshot(reader)["catalogue_service"]["timing"] is None


def test_catalogue_insert_and_service_roll_back_with_shared_checkpoint(store, monkeypatch):
    bounded(store)
    complete(store)
    meter = catalogue_service.ServiceMeter("test-instance")
    observe(store, OutcomeWorker(store), NOW + 10 * MINUTE)
    state = store.get_runtime("storage_repack")
    before = catalogue_service.snapshot(store, state, NOW + 10 * MINUTE, None)
    rid = store.db.execute("SELECT rid FROM market_record_pending ORDER BY id LIMIT 1").fetchone()[0]
    with pytest.raises(ValueError, match="rollback admission"):
        with store.db:
            # Queue admission and its counters share the foreground transaction.
            store.db.execute("DELETE FROM market_record_pending WHERE rid=?", (rid,))
            store.db.execute("INSERT INTO market_record_pending(rid,at_ms) VALUES (?,?)", (rid, NOW))
            raise ValueError("rollback admission")
    assert catalogue_service.snapshot(store, state, NOW + 10 * MINUTE, None) == before

    def fail_commit():
        raise sqlite3.OperationalError("injected commit failure")

    monkeypatch.setattr(store.db, "commit", fail_commit)
    with pytest.raises(sqlite3.OperationalError, match="injected commit failure"):
        work(store, NOW + 10 * MINUTE, seconds=0.5, catalogue_service=meter)
    assert not store.db.in_transaction
    assert (
        catalogue_service.snapshot(store, store.get_runtime("storage_repack"), NOW + 10 * MINUTE, None)
        == before
    )
    assert not any(meter.totals.values())


def test_catalogue_wait_measures_only_gaps_with_continuously_pending_rows(monkeypatch):
    clock = [0]
    fake = SimpleNamespace(perf_counter_ns=lambda: clock[0], time_ns=time.time_ns)
    monkeypatch.setattr(catalogue_service, "time", fake)
    monkeypatch.setattr(packet_io, "time", fake)
    millisecond = 1_000_000
    with closing(sqlite3.connect(":memory:", factory=packet_io.Connection)) as db:
        db.execute("CREATE TABLE market_record_pending (id INTEGER PRIMARY KEY AUTOINCREMENT)")
        db.executescript("""
            CREATE TABLE market_counts (category TEXT PRIMARY KEY, deleted_bytes INTEGER);
            INSERT INTO market_counts VALUES('record_pending',0);
            CREATE TRIGGER retired AFTER DELETE ON market_record_pending BEGIN
                UPDATE market_counts SET deleted_bytes=deleted_bytes+32 WHERE category='record_pending';
            END;
        """)
        db.executemany("INSERT INTO market_record_pending DEFAULT VALUES", [(), ()])
        meter = catalogue_service.ServiceMeter("test-instance")

        def charge():
            clock[0] += millisecond
            return db.execute("SELECT 1").fetchone()[0]

        db.create_function("charge", 0, charge)

        def retire():
            clock[0] += 5 * millisecond
            assert list(
                db.execute("SELECT charge() FROM market_record_pending")
            )  # SQL re-entry and iteration.
            db.execute(
                "DELETE FROM market_record_pending WHERE id=(SELECT min(id) FROM market_record_pending)"
            )

        first = meter.measure(db, retire)
        assert first is not None and first.gap_ns is None
        assert first.sql_ns == 2 * millisecond and first.other_ns == 5 * millisecond
        meter.committed(first, 3 * millisecond)
        clock[0] += 500 * millisecond
        second = meter.measure(db, retire)
        assert second is not None and second.gap_ns == 500 * millisecond
        meter.committed(second, millisecond)
        db.execute("INSERT INTO market_record_pending DEFAULT VALUES")
        third = meter.measure(db, retire)
        assert third is not None and third.gap_ns is None
        meter.committed(third, 2 * millisecond)
        assert meter.totals == {
            "turns": 3,
            "retired_in_service": 3,
            "sql_call_wall_ns": 4 * millisecond,
            "outside_sql_wall_ns": 15 * millisecond,
            "shared_commit_wall_ns": 6 * millisecond,
            "backlogged_gaps": 1,
            "backlogged_gap_wall_ns": 500 * millisecond,
        }
        assert meter.gaps == [0, 0, 1, 0, 0, 0, 0, 0]
        assert type(db.execute("SELECT 1")) is sqlite3.Cursor
