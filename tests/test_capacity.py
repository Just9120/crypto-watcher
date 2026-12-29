from contextlib import closing
from unittest.mock import patch

import pytest

from cryptowatcher.events import DECISION_HEAD, PREFIX, EventEngine, History, identity
from cryptowatcher.storage import StateError, Store
from cryptowatcher.storage_repack import VERSION, async_work, work
from tests.legacy_market import NOW
from tests.test_bounded_storage import bounded


def test_backup_space_accounts_for_working_growth_and_archive_reserves(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cryptowatcher import backup_space
    from cryptowatcher.native_disk_backup import archive_overhead, capacity

    database = tmp_path / "state.sqlite3"
    database.touch()
    backups = tmp_path / "backups"
    backups.mkdir()
    gib = 1024**3
    raw = 4 * gib
    free = 9 * gib + gib // 2
    monkeypatch.setattr(backup_space, "disk_usage", lambda path: SimpleNamespace(free=free))
    storage = {
        "allocated_database_bytes": gib,
        "working_bytes": gib + 1024,
        "projected_working_bytes": raw,
        "budget_bytes": 35_000_000_000,
    }

    result = backup_space.measure(database, storage)
    assert result["working_and_backup_share_volume"] is True
    current = result["current_snapshot"]
    assert current["mode"] == "DISK_STREAMING" and current["state"] == "FITS_WITHOUT_COMPRESSION"
    assert current["minimum_headroom_bytes"] == gib + 1536 * 1024**2
    projected = result["projected_working_set"]
    assert projected["available_after_working_growth_bytes"] == free - (raw - storage["working_bytes"])
    assert projected["minimum_headroom_bytes"] == raw + 7 * gib + archive_overhead(raw) + 1
    assert projected["uncompressed_headroom_bytes"] == 2 * raw + 7 * gib + archive_overhead(raw)
    assert projected["state"] == "INSUFFICIENT_SPACE"
    assert result["working_budget"]["state"] == "INSUFFICIENT_SPACE"

    storage.update(allocated_database_bytes=raw, working_bytes=raw, projected_working_bytes=None)
    free = raw + 7 * gib + archive_overhead(raw) + gib
    result = backup_space.measure(database, storage)
    assert result["projected_working_set"] is None
    assert result["current_snapshot"]["state"] == "FITS_IF_ARCHIVE_COMPRESSES"
    assert capacity(raw, free) == archive_overhead(raw) + gib
    free = raw * 2 + 7 * gib + archive_overhead(raw)
    assert backup_space.measure(database, storage)["current_snapshot"]["state"] == "FITS_WITHOUT_COMPRESSION"


async def test_repack_sync_measurement_wraps_each_slice_and_preserves_result_and_failure(store):
    bounded(store)
    measured = []

    def measure(name, operation):
        measured.append(name)
        return operation()

    with patch(
        "cryptowatcher.storage_repack.work",
        side_effect=[{"state": "IN_PROGRESS"}, {"state": "COMPLETE"}],
    ) as advance:
        assert (await async_work(store, NOW, measure=measure))["state"] == "COMPLETE"
        assert advance.call_count == 2 and measured == ["storage_repack", "storage_repack"]
    with patch("cryptowatcher.storage_repack.work", side_effect=RuntimeError("bounded failure")):
        with pytest.raises(RuntimeError, match="bounded failure"):
            await async_work(store, NOW, measure=measure)
    assert measured == ["storage_repack"] * 3


def test_decision_pointer_keeps_revisions_reads_and_restart_and_refuses_corruption(store):
    bounded(store)
    engine = EventEngine(store)
    eid = identity("decision-fixture")
    first = {"event_id": eid, "reason": "original", "at_ms": NOW}
    with store.db:
        engine.decision(eid, first)
    key = "decision:telegram:" + eid
    h = History(store)
    assert store.get_runtime(PREFIX + key) == {DECISION_HEAD: 1}
    assert h.get(key) == {**first, "revision": 1}
    assert h.metadata(key) == h.get(key)
    with pytest.raises(RuntimeError), store.db:
        engine.decision(eid, {**first, "reason": "rollback"})
        raise RuntimeError()
    assert h.get(key)["revision"] == 1
    with store.db:
        engine.decision(eid, {**first, "reason": "retry"})
    with closing(Store(store.path, store.owner_id, readonly=True)) as reader:
        assert History(reader).get(key)["reason"] == "retry"
        assert History(reader).get(key + ":0000000001") == {**first, "revision": 1}
    with store.db:
        h.delete(key + ":0000000002")
    with pytest.raises(StateError, match="Missing or conflicting"):
        h.get(key)
    with pytest.raises(StateError, match="Invalid decision"):
        h.resolve("wrong-key", {DECISION_HEAD: 1})


def test_completed_repack_resumes_decision_pass_without_discarding_progress(store):
    bounded(store)
    h = History(store)
    key = "decision:telegram:" + identity("old-full-decision")
    value = {
        "event_id": identity("old-full-decision"),
        "reason": "historical_observation",
        "at_ms": NOW,
        "revision": 1,
    }
    previous = {
        "version": 3,
        "state": "COMPLETE",
        "records": 1000,
        "cursor": "radar:v1:zzz",
        "saved_payload_bytes": 123,
        "saved_categories": {"details": 123},
        "records_complete": True,
        "quality_complete": True,
    }
    with store.db:
        h.put(key, value)
        h.put(key + ":0000000001", value)
        store.put_runtime("storage_repack", previous)
    original = store.put_runtime

    def fail_checkpoint(name, content):
        if name == "storage_repack":
            raise RuntimeError("Interrupted before durable checkpoint")
        return original(name, content)

    with patch.object(store, "put_runtime", side_effect=fail_checkpoint), pytest.raises(RuntimeError):
        work(store, NOW, batch=10, seconds=1)
    assert store.get_runtime("storage_repack") == previous
    assert store.get_runtime(PREFIX + key) == value
    for _ in range(100):
        state = work(store, NOW, batch=10, seconds=1)
        if state["state"] == "COMPLETE":
            break
    assert state["state"] == "COMPLETE" and state["decisions_complete"]
    assert state["version"] == VERSION and state["previous_run"]["records"] == 1000
    assert state["previous_run"]["cursor"] == previous["cursor"] and state["records"] >= 2
    assert state["saved_payload_bytes"] > 123
    assert h.get(key) == value and store.get_runtime(PREFIX + key) == {DECISION_HEAD: 1}
    assert work(store, NOW + 1) == state


@pytest.mark.asyncio
async def test_repack_slices_yield_and_stop_when_finite_queue_completes(store):
    import asyncio

    bounded(store)
    scheduled = []

    async def telegram_like_task():
        for _ in range(12):
            scheduled.append("delivery")
            await asyncio.sleep(0)

    task = asyncio.create_task(telegram_like_task())
    try:
        with patch("cryptowatcher.storage_repack.work", return_value={"state": "IN_PROGRESS"}) as tick:
            result = await async_work(store, NOW)
        assert tick.call_count == 8 and result["state"] == "IN_PROGRESS"
        assert len(scheduled) >= 7  # Delivery can run between maintenance transactions.
        with patch("cryptowatcher.storage_repack.work", return_value={"state": "COMPLETE"}) as tick:
            assert (await async_work(store, NOW))["state"] == "COMPLETE"
        assert tick.call_count == 1
    finally:
        await task
