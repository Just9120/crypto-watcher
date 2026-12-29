import asyncio
import time
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from cryptowatcher.bot import Controller, application
from cryptowatcher.events import History
from cryptowatcher.ingestion import BybitRadar
from cryptowatcher.market import RadarResult
from cryptowatcher.market_storage import enable
from cryptowatcher.record_codec import TYPED_MAGIC, pack_binary, pack_binary_v2
from cryptowatcher.storage import StateError, Store, encode
from cryptowatcher.storage_repack import work
from tests.legacy_market import NOW


def test_repack_finishes_captured_range_despite_new_writes_and_keeps_progress(store):
    enable(store.db)
    store.bounded = True
    original = encode({"metrics": {"price_return_pct": -0.0}, "source": "retained"})
    with store.db:
        for i in range(8):
            store.db.execute(
                "INSERT INTO runtime VALUES (?,?)", (f"radar:v1:fixture:{i}", pack_binary_v2(original))
            )
    first = work(store, NOW, batch=1, seconds=1)
    assert not first["records_complete"]
    upper = first["records_upper"]
    with closing(Store(store.path, store.owner_id)) as reopened:
        for i in range(30):
            with reopened.db:
                History(reopened).put(f"zzz-new:{i:04}", {"new": i})
            state = work(reopened, NOW + i, batch=1, seconds=1)
            assert state["records_upper"] == upper and state["records"] >= first["records"]
            if state.get("records_complete"):
                break
        assert state["records_complete"] and state["records"] == 8
        assert [encode(reopened.get_runtime(f"radar:v1:fixture:{i}")) for i in range(8)] == [original] * 8
        assert History(reopened).get(f"zzz-new:{i:04}") == {"new": i}


def test_repack_validates_typed_envelopes_without_recompressing_them(store):
    enable(store.db)
    store.bounded = True
    raw = encode({"source_inputs": [], "settings_revision": 1, "metrics": {"price_return_pct": 1.25}})
    packed = pack_binary(raw)
    assert packed.startswith(TYPED_MAGIC)
    with store.db:
        store.db.execute("INSERT INTO runtime VALUES (?,?)", ("radar:v1:fixture", packed))
    with patch("cryptowatcher.record_codec.pack_binary", side_effect=AssertionError("Recompressed target")):
        assert work(store, NOW, seconds=1)["records_complete"]
    assert (
        store.db.execute("SELECT payload_json FROM runtime WHERE key='radar:v1:fixture'").fetchone()[0]
        == packed
    )
    with store.db:
        store.db.execute("DELETE FROM runtime WHERE key='storage_repack'")
        store.db.execute("UPDATE runtime SET payload_json=? WHERE key='radar:v1:fixture'", (packed[:-1],))
    with pytest.raises(StateError):
        work(store, NOW, seconds=1)
    assert store.get_runtime("storage_repack") is None


def test_slow_repack_phase_cannot_starve_later_phases_across_checkpoints(store):
    enable(store.db)
    store.bounded = True
    with store.db:
        for i in range(8):
            History(store).put(f"fixture:{i}", {"source": "retained", "metrics": {"v": i}})
        store.put_runtime("storage_repack", {"next_phase": 1})
    clock = [0.0]

    def slow_decisions(store, state, batch, deadline):
        clock[0] += 1  # One SQL operation overruns a40ms slice.

    with (
        patch("cryptowatcher.storage_repack.time.monotonic", side_effect=lambda: clock[0]),
        patch("cryptowatcher.storage_repack.decision_heads", side_effect=slow_decisions),
    ):
        first = work(store, NOW)
        assert first["records"] == 0
        with closing(Store(store.path, store.owner_id)) as reopened:
            second = work(reopened, NOW + 1)
            assert second["records"] == 8 and second["records_complete"]
            assert History(reopened).get("fixture:7") == {"source": "retained", "metrics": {"v": 7}}


async def test_warmup_refreshes_cached_readiness_before_normal_poll_and_stops(
    store, infrastructure, monkeypatch
):
    radar = BybitRadar(store)
    radar._get = AsyncMock()
    controller = Controller(infrastructure, store, radar)
    before = store.snapshot()
    clock = [time.time()]
    monkeypatch.setattr("cryptowatcher.bot.time.time", lambda: clock[0])
    radar.snapshot = AsyncMock(return_value=RadarResult({"spot/BTCUSDT/1m": {}}, {}, 1))
    radar.delivery_ready = Mock(side_effect=[False, True])
    context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await controller.poll(context)
    assert store.get_runtime("last_poll_status")["state"] == "WARMING"
    clock[0] += 6
    await controller.warmup_poll(context)
    assert radar.snapshot.await_count == 2 and store.get_runtime("last_poll_status")["state"] == "OK"
    assert controller.first_ready_poll
    clock[0] += 6
    await controller.warmup_poll(context)
    await controller.poll(context)
    assert radar.snapshot.await_count == 2  # Normal60s owner cadence is unchanged.
    assert store.snapshot() == before
    radar._get.assert_not_awaited()
    context.bot.send_message.assert_not_awaited()
    await radar.close()


async def test_maintenance_misfires_coalesce_without_parallel_replays(store, infrastructure, monkeypatch):
    radar = BybitRadar(store)
    radar._get = AsyncMock()
    controller = Controller(infrastructure, store, radar)
    app = application(controller)
    selected = {
        controller.poll,
        controller.warmup_poll,
        controller.heartbeat,
        controller.deliver,
        controller.enrichment_job,
    }
    jobs = app.job_queue.jobs()
    assert {job.callback for job in app.job_queue.jobs()} == selected
    assert len(jobs) == 5
    for job in jobs:
        assert job.job.max_instances == 1 and job.job.coalesce
        assert job.job.misfire_grace_time == 30
    await radar.close()


async def test_real_scheduler_executes_briefly_late_heartbeat_and_rejects_expired_run(
    store, infrastructure, monkeypatch
):
    from datetime import datetime, timedelta, timezone

    from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_MISSED
    from apscheduler.executors.asyncio import run_coroutine_job

    radar = BybitRadar(store)
    radar._get = AsyncMock()
    controller = Controller(infrastructure, store, radar)
    app = application(controller)
    scheduler = app.job_queue.scheduler
    scheduler.start(paused=True)  # Resolve real scheduler defaults without running other callbacks.
    job = next(j.job for j in app.job_queue.jobs() if j.callback == controller.heartbeat)
    calls = []

    async def heartbeat():
        await controller.heartbeat(None)
        calls.append(store.get_runtime("heartbeat"))

    job.modify(func=heartbeat, args=(), kwargs={})
    try:
        recent = datetime.now(timezone.utc) - timedelta(seconds=4)
        events = await run_coroutine_job(job, "default", [recent], "test.scheduler")
        assert [e.code for e in events] == [EVENT_JOB_EXECUTED]
        assert len(calls) == 1 and calls[0]["components_healthy"] is True
        expired = datetime.now(timezone.utc) - timedelta(seconds=31)
        events = await run_coroutine_job(job, "default", [expired], "test.scheduler")
        assert [e.code for e in events] == [EVENT_JOB_MISSED]
        assert len(calls) == 1  # The finite grace is not permission to run arbitrary old work.
    finally:
        scheduler.shutdown(wait=False)
        await asyncio.sleep(0)
        await radar.close()
