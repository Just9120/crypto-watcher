import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace

from cryptowatcher import catalogue_service, packet_io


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
