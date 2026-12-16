import time
from contextlib import closing

from cryptowatcher import cohort_meter, disk_validation, storage_repack
from cryptowatcher.capacity import prospective_cohorts
from cryptowatcher.episode_cohort_index import EPISODE, advance, install, pending
from cryptowatcher.episode_cohorts import read_cohorts
from cryptowatcher.events import EventEngine, identity
from cryptowatcher.market_storage import enable
from cryptowatcher.outcomes import MINUTE, OutcomeWorker
from cryptowatcher.storage import Store
from tests.catalogue_fixture import move_events
from tests.test_events import NOW, observe, selected


def test_projection_gets_a_turn_when_legacy_cohort_rebuild_uses_its_entire_slice(store, monkeypatch):
    enable(store.db)
    store.bounded = True
    store.clock_ms = lambda: NOW
    worker = OutcomeWorker(store)
    engine = EventEngine(store, selected("price", "composite"), on_event=worker.admit)
    observe(engine, market="spot")
    move_events(store, ("event", "episode"))
    assert store.get_runtime("radar:v1:outcome-method:2") is not None
    clock = [0.0]
    meter_calls = []

    def slow_legacy_meter(db, batch, deadline):
        meter_calls.append(clock[0])
        clock[0] += 1  # Historical meter cleanup can overrun the budget.
        return False

    monkeypatch.setattr(storage_repack.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cohort_meter, "drain", slow_legacy_meter)
    for _ in range(2):
        state = store.get_runtime("storage_repack", {})
        with store.db:
            store.put_runtime("storage_repack", {**state, "next_phase": 8})
        storage_repack.work(store, NOW, batch=1, seconds=0.04)
    cursor = store.db.execute("SELECT cursor FROM market_episode_projection_scan").fetchone()[0]
    events = store.db.execute("SELECT count(*) FROM market_episode_projection_events").fetchone()[0]
    assert cursor > 0 and events > 0
    assert meter_calls


def test_episode_projection_preserves_mixed_report_and_resumes_after_rollback(store, tmp_path, monkeypatch):
    enable(store.db)
    store.bounded = True
    store.clock_ms = lambda: NOW
    worker = OutcomeWorker(store)
    engine = EventEngine(store, selected("price", "composite"), on_event=worker.admit)
    for market in ("spot", "linear"):
        for at in (NOW, NOW + MINUTE, NOW + 2 * MINUTE):
            observe(engine, at, market=market)
    move_events(store, ("event", "episode"))
    origin = engine.history.events()[0]
    with store.db:
        engine.history.version(
            "event",
            {
                **origin,
                "event_id": identity("index-test-hot-confirmation"),
                "settings_snapshot": {**origin["settings_snapshot"], "outcome_horizons": [5]},
            },
        )

    def measured():
        with closing(Store(store.path, store.owner_id, readonly=True)) as reader:
            reader.db.execute("PRAGMA temp_store=FILE")
            result = prospective_cohorts(reader)
            assert not reader.db.in_transaction
            assert not reader.db.execute("SELECT 1 FROM sqlite_temp_master LIMIT 1").fetchone()
            return result

    original = measured()
    assert original["state"] == "MEASURED_PROSPECTIVE"
    assert original["event_records"] == 5

    install(store.db)
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        assert not advance(store, 1, time.monotonic())
    for _ in range(100):
        with store.db:
            store.db.execute("BEGIN IMMEDIATE")
            if advance(store, 1, time.monotonic() + 0.1):
                break
    assert not pending(store.db)
    projection = measured()
    assert "Exact indexed metadata" in projection.pop("limitations")[2]
    original.pop("limitations")
    assert projection == original
    with closing(Store(store.path, store.owner_id, readonly=True)) as reader:
        reader.db.execute("BEGIN")
        assert read_cohorts(reader, 0)["state"] == "PARTIAL_BUDGET"
        assert reader.db.in_transaction
        assert not reader.db.execute("SELECT 1 FROM sqlite_temp_master LIMIT 1").fetchone()

    public_id, rev = store.db.execute(
        "SELECT public_uuid,revision FROM market_records WHERE kind=? AND current=1 LIMIT 1", (EPISODE,)
    ).fetchone()
    update = "UPDATE market_records SET current=? WHERE kind=? AND public_uuid=? AND revision=?"
    store.db.execute("BEGIN IMMEDIATE")
    store.db.execute(update, (0, EPISODE, public_id, rev))
    assert pending(store.db)
    store.db.rollback()
    assert not pending(store.db)
    with store.db:
        store.db.execute(update, (0, EPISODE, public_id, rev))
    assert pending(store.db)
    assert measured()["reason"] == "MISSING_FROZEN_ORIGIN"
    with store.db:
        store.db.execute(update, (1, EPISODE, public_id, rev))
    assert pending(store.db)
    result = measured()
    result.pop("limitations")
    assert result == original
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        assert advance(store, 1, time.monotonic() + 0.1)
    assert not pending(store.db)
    assert store.db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    assert not store.db.execute("PRAGMA foreign_key_check").fetchall()
    monkeypatch.setattr(disk_validation, "LARGE_DISK_BYTES", 0)
    destination = tmp_path / "cohorts-backup.sqlite3"
    assert store.backup(destination)["phase"] == "COMPLETE"
    with closing(Store(destination, store.owner_id, readonly=True)) as reader:
        backed_up = prospective_cohorts(reader)
        backed_up.pop("limitations")
        assert backed_up == original
    with store.db:
        store.db.execute(
            "DELETE FROM market_episode_projection_events WHERE event=("
            "SELECT event FROM market_episode_projection_events LIMIT 1)"
        )
    assert measured()["reason"] == "COHORT_INDEX_POPULATION_MISMATCH"
