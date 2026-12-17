"""Read-only snapshot races and bounded recovery completion must not wait a minute."""

import asyncio
import copy
import time
from unittest.mock import AsyncMock

import pytest

from cryptowatcher.analytics_recovery import AnalyticsRecovery
from cryptowatcher.bot import Controller
from cryptowatcher.events import History, identity
from cryptowatcher.ingestion import BybitRadar
from cryptowatcher.market_storage import enable
from cryptowatcher.outcomes import MINUTE, OutcomeWorker, pending_key
from cryptowatcher.sources import Sources
from cryptowatcher.storage import Store
from tests.test_outcomes import NOW, future, observe


def prepare(store):
    enable(store.db)
    store.bounded = True
    now = NOW + 5 * MINUTE + 200
    store.clock_ms = lambda: now
    snapshot = store.snapshot()
    store.update(snapshot.revision, snapshot.settings.changed(outcome_horizons=(5,)))
    radar = BybitRadar(store)
    radar.server_now = lambda: now
    recovery = AnalyticsRecovery(store, radar)
    worker = OutcomeWorker(store, recovery.request)
    observe(store, worker)
    h = History(store)
    job = h.items("outcome-job:")[0][1]
    event = h.get(f"event:{job['event_id']}:{job['event_revision']:010d}")
    return now, radar, recovery, worker, job, event


async def test_source_arrived_between_snapshot_and_publication_requeues_without_second_calculation(store):
    now, radar, recovery, worker, job, event = prepare(store)
    try:
        stale = worker.calculate(store, job, event)
        assert stale["state"] == "INCOMPLETE"
        Sources(store).put(job["stream"], future())
        worker.apply(job, event, {"outcome_id": job["outcome_id"]}, stale, now)
        current = worker.history.get("outcome-job:" + job["outcome_id"])
        assert current["next_attempt_ms"] == now and current["due_ms"] == NOW + 5 * MINUTE
        assert worker.history.get("outcome-head:" + job["outcome_id"])["state"] == "INCOMPLETE"
        worker.work(now + 1000)
        assert worker.history.get("outcome-head:" + job["outcome_id"])["state"] == "COMPLETE"
    finally:
        await radar.close()


@pytest.mark.parametrize("transport", ["websocket", "rest"])
async def test_completed_source_gap_wakes_due_job_before_one_minute_retry(store, transport):
    now, radar, recovery, worker, job, event = prepare(store)
    try:
        stale = worker.calculate(store, job, event)
        worker.apply(job, event, {"outcome_id": job["outcome_id"]}, stale, now)
        current = worker.history.get("outcome-job:" + job["outcome_id"])
        assert current["next_attempt_ms"] == now + MINUTE
        admitted = store.get_runtime("analytics_progress:outcome")["admitted_total"]
        radar._get = AsyncMock(
            return_value={
                "time": now,
                "result": {"list": [c.row() for c in reversed(future())]},
            }
        )
        if transport == "websocket":
            Sources(store).put(job["stream"], future())
            await recovery.retire_satisfied(now + 1000)
            radar._get.assert_not_awaited()
        else:
            await recovery.work(now + 1000)
            radar._get.assert_awaited_once()
        current = worker.history.get("outcome-job:" + job["outcome_id"])
        assert current["next_attempt_ms"] <= now + 1000
        assert current["due_ms"] == NOW + 5 * MINUTE
        assert store.get_runtime("analytics_progress:outcome")["admitted_total"] == admitted
        worker.work(now + 2000)
        assert worker.history.get("outcome-head:" + job["outcome_id"])["state"] == "COMPLETE"
        assert recovery.history.count("analytics-gap-pending:") == 0
    finally:
        await radar.close()


@pytest.mark.parametrize(("missing_minutes", "live_queued_first"), [(1, True), (5, True), (5, False)])
async def test_due_outcome_promotes_queued_source_tail(store, missing_minutes, live_queued_first):
    now, radar, recovery, worker, job, event = prepare(store)
    try:
        stream = job["stream"]
        earlier = "spot/OTHERUSDT/1m"
        radar.streams.update((earlier, stream))
        if missing_minutes < 5:
            Sources(store).put(stream, future()[:-missing_minutes])
        radar.request_recovery(earlier)
        if live_queued_first:
            radar.request_recovery(stream, priority=10)
        assert radar.next_recovery()[0] == earlier

        incomplete = worker.calculate(store, job, event)
        assert incomplete["missing_ranges"] == [(job["due_ms"] - missing_minutes * MINUTE, job["due_ms"])]
        worker.apply(job, event, {"outcome_id": job["outcome_id"]}, incomplete, now)
        if not live_queued_first:
            assert stream not in radar._pending
            radar.request_recovery(stream, priority=10)
            await recovery.retire_satisfied(now)
        assert radar.next_recovery()[0] == stream
        assert set(radar._pending) == {earlier, stream}

        radar._get = AsyncMock(
            return_value={"time": now + 1000, "result": {"list": [c.row() for c in reversed(future())]}},
        )
        await radar.backfill(stream)
        await recovery.retire_satisfied(now + 1000)
        await worker.async_work(lambda: now + 2000)
        outcome = worker.history.get("outcome-head:" + job["outcome_id"])
        assert outcome["state"] == "COMPLETE"
        assert outcome["window_end_ms"] == job["due_ms"]
        assert outcome["available_at_ms"] - job["due_ms"] <= 60_000
        assert earlier in radar._pending
        radar._get.assert_awaited_once()
    finally:
        await radar.close()


@pytest.mark.parametrize("recovered_after_ms", [30_000, 62_000])
async def test_live_bootstrap_blocks_only_rest_and_still_wakes_arrived_outcomes(
    store, infrastructure, recovered_after_ms
):
    now, radar, recovery, worker, job, event = prepare(store)
    try:
        controller = Controller(infrastructure, store, radar)
        feed = {
            "at": time.time(),
            "bootstrap_pending_streams": 0,
            "blocked_streams": 0,
            "recovery_pending": 0,
            "recovery_working": 0,
        }
        store.put_runtime("ingestion", feed)
        store.put_runtime(
            "last_poll_status", {"state": "OK", "at": time.time(), "available": 1, "requested": 1}
        )
        assert controller.maintenance_ready()
        store.put_runtime("ingestion", {**feed, "recovery_pending": 1})
        worker.apply(job, event, {"outcome_id": job["outcome_id"]}, worker.calculate(store, job, event), now)
        assert recovery.history.count("analytics-gap-pending:") == 1
        radar._get = AsyncMock()
        later = now + recovered_after_ms
        radar.server_now = lambda: later
        assert not controller.maintenance_ready()
        await controller.backfill_job(None)
        assert recovery.history.count("analytics-gap-pending:") == 1

        Sources(store).put(job["stream"], future())
        await controller.backfill_job(None)
        assert worker.history.get("outcome-job:" + job["outcome_id"]) is None
        assert not recovery.history.count("analytics-gap-pending:")
        assert store.get_runtime("analytics_recovery_worker")["mode"] == "LOCAL_ONLY"
        radar._get.assert_not_awaited()
        outcome = worker.history.get("outcome-head:" + job["outcome_id"])
        assert outcome["state"] == "COMPLETE" and outcome["available_at_ms"] == later
        assert outcome["window_end_ms"] == NOW + 5 * MINUTE
    finally:
        await radar.close()


async def test_ready_websocket_outcome_overtakes_its_inflight_rest_response(store, infrastructure):
    _, radar, recovery, worker, job, event = prepare(store)
    due = job["due_ms"]
    clock = [due + 30_366]
    radar.server_now = lambda: clock[0]
    controller = Controller(infrastructure, store, radar)
    store.put_runtime(
        "ingestion",
        {
            "at": time.time(),
            "bootstrap_pending_streams": 0,
            "blocked_streams": 0,
            "recovery_pending": 0,
            "recovery_working": 0,
        },
    )
    store.put_runtime("last_poll_status", {"state": "OK", "at": time.time(), "available": 1, "requested": 1})
    Sources(store).put(job["stream"], future()[:-1])
    worker.apply(job, event, {"outcome_id": job["outcome_id"]}, worker.calculate(store, job, event), clock[0])
    assert recovery.history.count("analytics-gap-pending:") == 1
    head = "outcome-head:" + job["outcome_id"]
    assert worker.history.get(head)["state"] == "INCOMPLETE"
    entered, release = asyncio.Event(), asyncio.Event()

    async def response(endpoint, params):
        entered.set()
        await release.wait()
        return {"time": clock[0], "result": {"list": [future()[-1].row()]}}

    radar._get = AsyncMock(side_effect=response)
    task = asyncio.create_task(controller.backfill_job(None))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        clock[0] = due + 37_799
        Sources(store).put(job["stream"], future()[-1:])
        clock[0] = due + 40_000
        await controller.analytics_job(None)
        assert not task.done() and not release.is_set()
        outcome = worker.history.get(head)
        assert outcome["state"] == "COMPLETE" and outcome["available_at_ms"] - due == 40_000
        assert not recovery.history.count("analytics-gap-pending:")
        clock[0] = due + 60_096
        release.set()
        await task
        assert worker.history.get(head) == outcome
        assert not recovery.history.count("analytics-gap-pending:")
        radar._get.assert_awaited_once()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await radar.close()


async def test_overdue_outcome_gets_one_shared_recovery_after_initial_readiness(store, infrastructure):
    now, radar, recovery, worker, job, event = prepare(store)
    clock = [now]
    radar.server_now = lambda: clock[0]
    try:
        controller = Controller(infrastructure, store, radar)
        feed = {
            "at": time.time(),
            "bootstrap_pending_streams": 0,
            "blocked_streams": 0,
            "recovery_pending": 0,
            "recovery_working": 0,
        }
        store.put_runtime("ingestion", feed)
        store.put_runtime(
            "last_poll_status", {"state": "OK", "at": time.time(), "available": 1, "requested": 1}
        )
        await controller.backfill_job(None)
        assert store.get_runtime("analytics_recovery_worker")["mode"] == "FULL"

        worker.apply(job, event, {"outcome_id": job["outcome_id"]}, worker.calculate(store, job, event), now)
        other = "linear/OTHERUSDT/1m"
        with store.db:
            worker.history.put("hold:" + other + ":owner", {"start": NOW, "end": job["due_ms"]})
        clock[0] += 1_000
        recovery.request(other, NOW, job["due_ms"])
        assert recovery.history.count("analytics-gap-pending:") == 2

        store.put_runtime("ingestion", {**feed, "recovery_working": 1})
        radar._working.add("spot/BUSYUSDT/5m")
        radar._get = AsyncMock(
            return_value={"time": now + 21_000, "result": {"list": [c.row() for c in reversed(future())]}}
        )
        clock[0] = now + 19_999
        await controller.backfill_job(None)
        radar._get.assert_not_awaited()

        clock[0] = now + 21_000
        urgent = "spot/URGENTUSDT/1m"
        radar._pending[urgent] = (-1, 1)
        await controller.backfill_job(None)
        radar._get.assert_not_awaited()
        radar._pending.pop(urgent)

        await controller.backfill_job(None)
        radar._get.assert_awaited_once()
        assert radar._get.call_args.args[1]["symbol"] == event["symbol"]
        assert store.get_runtime("analytics_recovery_worker")["mode"] == "OVERDUE"
        assert recovery.history.count("analytics-gap-pending:") == 1
        outcome = worker.history.get("outcome-head:" + job["outcome_id"])
        assert outcome["state"] == "COMPLETE"
        assert outcome["window_end_ms"] == job["due_ms"]
        assert outcome["available_at_ms"] - job["due_ms"] == 21_200
    finally:
        await radar.close()


async def test_large_owner_fanout_is_bounded_restartable_and_keeps_future_stale_and_other_owners(store):
    now, radar, recovery, worker, template, event = prepare(store)
    restored = other_radar = None
    try:
        h = worker.history
        jobs = []
        for index in range(140):
            job = copy.deepcopy(template)
            outcome_id = identity(f"wake-fanout/{index}")
            job.update(outcome_id=outcome_id, state="INCOMPLETE", next_attempt_ms=now + MINUTE)
            job["pending_key"] = pending_key(job["next_attempt_ms"], outcome_id)
            job["hold_key"] = f"hold:{job['stream']}:{outcome_id}"
            if index == 0:
                job["due_ms"] = now + 10 * MINUTE
            if index == 1:
                job["state"] = "COMPLETE"
            if index == 2:
                job["stream"] = "linear/OTHERUSDT/1m"
            with store.db:
                h.put("outcome-job:" + outcome_id, job)
                h.put(job["hold_key"], {"start": NOW, "end": job["due_ms"]})
                if index != 3:
                    h.put(job["pending_key"], {"outcome_id": outcome_id})
            jobs.append(job)
        assert recovery.request(template["stream"], NOW, NOW + 5 * MINUTE)
        Sources(store).put(template["stream"], future())
        await recovery.retire_satisfied(now + 1000)
        gap = h.items("analytics-gap:")[0][1]
        assert gap["state"] == "PENDING" and gap["closed_data_ready"] is True
        assert gap["outcome_wake_after"] and gap["cursor_end"] == gap["end"]
        changed = sum(h.get("outcome-job:" + j["outcome_id"])["next_attempt_ms"] <= now + 1000 for j in jobs)
        assert 0 < changed <= 64
        # Reconstruct on the same committed database; do not rely on process RAM.
        restored = Store(store.path, store.owner_id)
        restored.clock_ms = lambda: now + 1000
        other_radar = BybitRadar(restored)
        other_radar.server_now = lambda: now + 1000
        restarted = AnalyticsRecovery(restored, other_radar)
        for _ in range(160):
            await restarted.retire_satisfied(now + 1000)
            if restarted.history.count("analytics-gap-pending:") == 0:
                break
        assert restarted.history.count("analytics-gap-pending:") == 0
        for index, job in enumerate(jobs):
            current = restarted.history.get("outcome-job:" + job["outcome_id"])
            if index < 4:
                assert current == job
            else:
                assert current["next_attempt_ms"] == now + 1000
                assert current["due_ms"] == job["due_ms"] and current["state"] == "INCOMPLETE"
        assert restored.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not restored.db.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        if other_radar is not None:
            await other_radar.close()
        if restored is not None:
            restored.close()
        await radar.close()


async def test_recovery_owner_wakeup_rolls_back_pending_rekey_and_durable_cursor(store, monkeypatch):
    now, radar, recovery, worker, job, event = prepare(store)
    try:
        worker.apply(job, event, {"outcome_id": job["outcome_id"]}, worker.calculate(store, job, event), now)
        Sources(store).put(job["stream"], future())
        gap = recovery.history.items("analytics-gap:")[0][1]
        before = worker.history.get("outcome-job:" + job["outcome_id"])
        original = recovery.history.put

        def fail(key, value):
            if key.startswith("outcome-job:"):
                raise RuntimeError("Injected wakeup transaction failure")
            return original(key, value)

        with monkeypatch.context() as patch:
            patch.setattr(recovery.history, "put", fail)
            with pytest.raises(RuntimeError, match="transaction failure"):
                recovery.finish_local(copy.deepcopy(gap), gap["pending_key"], now + 1000)
        assert worker.history.get("outcome-job:" + job["outcome_id"]) == before
        assert worker.history.get(before["pending_key"]) == {"outcome_id": job["outcome_id"]}
        assert recovery.history.get("analytics-gap:" + gap["id"]) == gap
    finally:
        await radar.close()


@pytest.mark.parametrize("arrival", ["before_publish", "during_recovery", "missing"])
async def test_exact_recent_outcome_tail_uses_existing_source_grace(store, arrival):
    from cryptowatcher.config import CLOSED_CANDLE_GRACE_MS

    now, radar, recovery, worker, job, event = prepare(store)
    try:
        history = worker.history
        job_key = "outcome-job:" + job["outcome_id"]
        head_key = "outcome-head:" + job["outcome_id"]
        warning_key = "analytics-blocked:outcome:" + job["outcome_id"]
        due = job["due_ms"]
        admitted = store.get_runtime("analytics_progress:outcome")["admitted_total"]
        Sources(store).put(job["stream"], future()[:-1])
        snapshot = worker.calculate(store, job, event)
        assert snapshot["missing_ranges"] == [(due - MINUTE, due)]
        if arrival == "before_publish":
            Sources(store).put(job["stream"], future()[-1:])
        worker.apply(job, event, {"outcome_id": job["outcome_id"]}, snapshot, now)
        pending = history.get(job_key)
        assert pending["state"] == "PENDING" and pending["due_ms"] == due
        assert history.get(head_key) is None and history.get(warning_key) is None
        assert recovery.history.count("analytics-gap-pending:") == int(arrival != "before_publish")

        if arrival == "missing":
            later = due + CLOSED_CANDLE_GRACE_MS
        else:
            later = now + 1000
            if arrival == "during_recovery":
                assert pending["next_attempt_ms"] > later
                Sources(store).put(job["stream"], future()[-1:])
                await recovery.retire_satisfied(later)
                assert history.get(job_key)["next_attempt_ms"] == later
        radar.server_now = lambda: later
        await worker.async_work(lambda: later)
        outcome = history.get(head_key)
        assert outcome["available_at_ms"] == later and outcome["revision"] == 1
        assert store.get_runtime("analytics_progress:outcome")["admitted_total"] == admitted
        if arrival == "missing":
            assert outcome["state"] == "INCOMPLETE"
            assert history.get(warning_key)["state"] == "INCOMPLETE"
        else:
            assert outcome["state"] == "COMPLETE" and later - due < 60000
            assert history.get(job_key) is None and history.get(warning_key) is None
    finally:
        await radar.close()


@pytest.mark.parametrize("arrival", ["websocket", "missing"])
async def test_exact_outcome_tail_after_source_grace_rechecks_until_its_original_deadline(store, arrival):
    _, radar, recovery, worker, job, event = prepare(store)
    due = job["due_ms"]
    clock = [due + 36_768]
    radar.server_now = lambda: clock[0]
    history = worker.history
    head = "outcome-head:" + job["outcome_id"]
    key = "outcome-job:" + job["outcome_id"]
    try:
        Sources(store).put(job["stream"], future()[:-1])
        await worker.async_work(lambda: clock[0])
        assert history.get(head)["state"] == "INCOMPLETE"
        assert history.get(key)["next_attempt_ms"] == due + 41_768
        assert recovery.history.count("analytics-gap-pending:") == 1
        if arrival == "websocket":
            clock[0] = due + 37_179
            Sources(store).put(job["stream"], future()[-1:])
            clock[0] = due + 45_000
            await worker.async_work(lambda: clock[0])
            outcome = history.get(head)
            assert outcome["state"] == "COMPLETE" and outcome["revision"] == 2
            assert outcome["available_at_ms"] - due == 45_000
            assert history.get(key) is None
        else:
            clock[0] = due + 59_000
            await worker.async_work(lambda: clock[0])
            assert history.get(key)["next_attempt_ms"] == due + 60_000
            clock[0] = due + 60_000
            await worker.async_work(lambda: clock[0])
            assert history.get(key)["next_attempt_ms"] == due + 120_000
            assert history.get(head)["state"] == "INCOMPLETE"
    finally:
        await radar.close()


@pytest.mark.parametrize(("per_job", "completed"), [(0.001, 6), (0.007, 4)])
async def test_ready_outcome_recovery_keeps_active_budget_when_market_tasks_run(
    store, monkeypatch, per_job, completed
):
    from types import SimpleNamespace

    from cryptowatcher import analytics_recovery
    from cryptowatcher.sources import Candle

    enable(store.db)
    store.bounded = True
    radar = BybitRadar(store)
    active = 40.0
    now = NOW + 200
    monkeypatch.setattr(radar, "server_now", lambda: now + int((active - 40.0) * 1000))
    store.clock_ms = radar.server_now
    recovery = AnalyticsRecovery(store, radar)
    streams = [f"linear/SIM{i:03d}USDT/1m" for i in range(6)]
    start, end = NOW - MINUTE, NOW
    for stream in streams:
        with store.db:
            recovery.history.put("hold:" + stream + ":owner", {"start": start, "end": end})
        assert recovery.request(stream, start, end) == "REFERENCED_RECOVERY_PENDING"
        Sources(store).put(
            stream, [Candle.parse([start, 100, 101, 99, 100, 1, 400], "1m", "websocket", now, now)]
        )

    async def let_market_work_run(delay):
        nonlocal active
        assert delay == 0
        active += 0.035

    complete_locally = recovery.complete_locally

    def check_local_range(*args):
        nonlocal active
        active += per_job
        return complete_locally(*args)

    monkeypatch.setattr(analytics_recovery, "time", SimpleNamespace(monotonic=lambda: active))
    monkeypatch.setattr(analytics_recovery, "asyncio", SimpleNamespace(sleep=let_market_work_run))
    monkeypatch.setattr(recovery, "complete_locally", check_local_range)
    try:
        await recovery.retire_satisfied(now)
        assert recovery.history.count("analytics-gap-pending:") == len(streams) - completed
        final = [job for _, job in recovery.history.items("analytics-gap:") if job["state"] == "COMPLETE"]
        assert len(final) == completed
        assert max(job["completed_ms"] for job in final) > now
        assert store.get_runtime("analytics_progress:analytics-gap")["completed_total"] == completed
    finally:
        await radar.close()
