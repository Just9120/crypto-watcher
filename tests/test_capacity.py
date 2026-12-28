import copy
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from cryptowatcher.capacity import (
    explain_forecast,
    interval,
    prospective_cohorts,
    runtime_ledger,
    snapshot,
    stable_reason,
)
from cryptowatcher.events import DECISION_HEAD, PREFIX, EventEngine, History, identity
from cryptowatcher.market_storage import enable
from cryptowatcher.storage import StateError, Store
from cryptowatcher.storage_repack import VERSION, async_work, work
from scripts import observe_capacity as observer
from scripts.observe_capacity import advance, atomic

from .test_bounded_storage import legacy_method  # noqa: F401, F811 (legacy contract fixture)
from .test_outcomes import DAY, NOW, OutcomeWorker, Retention, Sources, future, observe


@pytest.mark.parametrize("analytics", (None, {}, {"state": "FAILED"}))
def test_incomplete_repack_and_absent_analytics_report_blockers_without_crashing(store, analytics):
    store.put_runtime("analytics", analytics)
    reasons = stable_reason(store)
    assert "REPACK" in reasons
    assert "ANALYTICS_NOT_CURRENT" in reasons


@pytest.mark.parametrize(
    "stamp", [None, True, {}, [], "now", NOW + 60001, pytest.param(10**400, id="huge-future")]
)
def test_malformed_or_future_analytics_timestamp_is_an_actionable_blocker(store, monkeypatch, stamp):
    monkeypatch.setattr("cryptowatcher.capacity.time.time", lambda: NOW / 1000)
    store.put_runtime("analytics", {"state": "OK", "at_ms": stamp})
    assert "ANALYTICS_NOT_CURRENT" in stable_reason(store)


@pytest.mark.parametrize("stamp", [NOW - 60000, NOW, float(NOW), NOW + 1000])
def test_analytics_timestamp_keeps_current_window_and_small_exchange_clock_skew(store, monkeypatch, stamp):
    monkeypatch.setattr("cryptowatcher.capacity.time.time", lambda: NOW / 1000)
    store.put_runtime("analytics", {"state": "OK", "at_ms": stamp})
    assert "ANALYTICS_NOT_CURRENT" not in stable_reason(store)


@pytest.mark.parametrize(
    "working_bytes", (25_000_000_000, 25_340_000_000, 30_000_000_000, 35_000_000_000, 35_000_000_001)
)
def test_owner_desired_target_is_advisory_and_complete_thirty_five_gb_limit_is_inclusive(
    store, monkeypatch, working_bytes
):
    from cryptowatcher.storage_meter import report

    enable(store.db)
    store.bounded = True
    original_stat = Path.stat
    sidecars = sum(
        path.stat().st_size
        for suffix in ("-wal", "-shm", "-journal")
        if (path := Path(str(store.path) + suffix)).exists()
    )

    def stat(path, *args, **kwargs):
        value = original_stat(path, *args, **kwargs)
        if path == store.path:
            fields = list(value)
            fields[6] = working_bytes - sidecars
            return os.stat_result(fields)
        return value

    monkeypatch.setattr(Path, "stat", stat)
    changes = store.db.total_changes
    value = report(store, 1_800_000_000_000)
    assert value["working_bytes"] == working_bytes == sum(value["files"].values())
    assert value["target_bytes"] == 25_000_000_000
    assert value["budget_bytes"] == 35_000_000_000
    assert value["target_exceeded"] is (working_bytes > 25_000_000_000)
    assert (value["state"] == "BUDGET_EXCEEDED") is (working_bytes > 35_000_000_000)
    assert store.db.total_changes == changes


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


async def test_controller_retention_records_actual_sync_work_without_an_additional_runtime_write(
    store, infrastructure, monkeypatch
):
    from cryptowatcher.bot import Controller
    from cryptowatcher.ingestion import BybitRadar

    radar = BybitRadar(store)
    controller = Controller(infrastructure, store, radar)
    writes = Mock(wraps=store.put_runtime)
    monkeypatch.setattr(store, "put_runtime", writes)
    try:
        monkeypatch.setattr(controller.retention, "work", Mock(return_value=None))
        controller.retention_once(NOW)
        controller.retention.work.assert_called_once_with(NOW)
        assert writes.call_count == 1 and writes.call_args.args[0] == "retention_worker"
        timing = radar._work_timing["retention"]
        assert timing["calls"] == 1 and timing["failures"] == 0 and timing["cpu_seconds"] >= 0
        monkeypatch.setattr(controller.retention, "work", Mock(side_effect=RuntimeError("retention failure")))
        with pytest.raises(RuntimeError, match="retention failure"):
            controller.retention_once(NOW)
        assert timing["calls"] == 2 and timing["failures"] == 1
        assert writes.call_count == 2 and writes.call_args.args[0] == "retention_worker"
    finally:
        await radar.close()


def bounded(store):
    enable(store.db)
    store.bounded = True
    store.clock_ms = lambda: NOW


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


def test_ledger_is_exact_no_sql_temp_sort_and_cohort_ablation_matches_frozen_events(store):
    bounded(store)
    worker = OutcomeWorker(store)
    observe(store, worker)
    Sources(store).put("spot/BTCUSDT/1m", future())
    worker.work(NOW + 61 * 60_000)
    with closing(Store(store.path, store.owner_id, readonly=True)) as reader:
        # It must work with SQLite temp storage unavailable; no GROUP BY sort of runtime.
        reader.db.execute("PRAGMA temp_store=FILE")
        ledger = runtime_ledger(reader, seconds=5)
        assert ledger["state"] == "MEASURED"
        exact = reader.db.execute(
            "SELECT COUNT(*),SUM(length(CAST(key AS BLOB))),SUM(length(CAST(payload_json AS BLOB))) FROM runtime"
        ).fetchone()
        for field, expected in zip(("records", "key_bytes", "payload_bytes"), exact):
            assert sum(v[field] for v in ledger["namespaces"].values()) == expected
        cohorts = prospective_cohorts(reader)
        assert cohorts["state"] == "MEASURED_PROSPECTIVE"
        assert cohorts["facts_if_archived"] == cohorts["episode_records"] * 4
        assert cohorts["membership_facts_if_archived"] == cohorts["event_records"] * 4
        assert cohorts["dimension_cardinality"]["horizon"] == 4
        assert cohorts["distinct_without_dimension"]["horizon"] * 4 == cohorts["cohort_days_if_archived"]
        partial = runtime_ledger(reader, seconds=0)
        assert partial["state"] == "MEASURED" and partial["namespaces"] == ledger["namespaces"]
        with patch("cryptowatcher.runtime_meter.read", return_value=None):
            partial = runtime_ledger(reader, seconds=0)
        assert partial["state"] == "PARTIAL_BUDGET" and partial["records_scanned"] == 0


def test_quick_capacity_never_walks_runtime_or_quality_and_interval_does_not_invent_day(store):
    bounded(store)
    with closing(Store(store.path, store.owner_id, readonly=True)) as reader:
        queries = []
        reader.db.set_trace_callback(queries.append)
        value = snapshot(reader)
        assert value["runtime_ledger"]["state"] == value["physical_snapshot"]["state"] == "NOT_REQUESTED"
        assert value["quality_actual"]["state"] == "COUNTERS_ONLY"
        assert not any(
            "FROM market_quality" in q or "FROM dbstat" in q or "ORDER BY rowid" in q for q in queries
        )
    value["stability_blockers"] = []
    later = copy.deepcopy(value)
    later["at_ms"] += 120_000
    later["storage"]["working_bytes"] += 100
    result = interval(value, later)
    assert result["working_net_bytes"] == 100 and result["daily_extrapolation_bytes"] is None
    later["at_ms"] = value["at_ms"] + DAY
    assert interval(value, later)["state"] == "PARTIAL_OR_UNSTABLE"
    for boundary in (value, later):
        boundary.update(
            source_revision="f" * 40,
            history_generation={"id": "one"},
            runtime_instance={"id": "same"},
            runtime_ledger={"state": "MEASURED", "namespaces": {}},
            prospective_cohorts={"state": "MEASURED_PROSPECTIVE"},
            quality_actual={"state": "MEASURED"},
            physical_snapshot={"state": "PASS", "tables": {}, "total_index_bytes": 0},
        )
    assert interval(value, later)["state"] == "OBSERVED_24H"
    later["configuration_revision"] += 1
    assert interval(value, later)["state"] == "PARTIAL_OR_UNSTABLE"


def test_stable_baseline_distinguishes_referenced_backfill_from_normal_pending_horizons(store):
    bounded(store)
    with store.db:
        store.put_runtime(
            "ingestion",
            {
                "at": NOW / 1000,
                "bootstrap_pending_streams": 0,
                "blocked_streams": 0,
                "recovery_pending": 0,
                "recovery_working": 0,
                "historical_gaps_pending": 0,
                "components_healthy": True,
                "scope_synced": True,
                "server_ms": NOW,
                "active_streams": 1,
                "confirmed_sources": {
                    "state": "MEASURED",
                    "streams": 1,
                    "unknown_streams": 0,
                    "late_streams": 0,
                    "earliest_deadline_ms": NOW + 90000,
                    "grace_ms": 30000,
                },
                "discovery": {
                    market: {
                        "metadata_ready": True,
                        "tickers_ready": True,
                        "metadata_age_seconds": 0,
                        "ticker_age_seconds": 0,
                    }
                    for market in ("spot", "linear")
                },
                "subscriptions": {
                    "spot:0": {
                        "state": "CONNECTED",
                        "requested": 1,
                        "acknowledged": 1,
                        "task_state": "RUNNING",
                        "last_received_ms": NOW,
                    }
                },
            },
        )
        store.put_runtime("radar:v1:outcome-admission", {"complete": True})
        store.put_runtime("analytics", {"state": "OK", "at_ms": NOW})
        History(store).put("outcome-pending:future-horizon", {"outcome_id": "normal-scheduled-work"})
        History(store).put(
            "outcome-job:normal-scheduled-work", {"state": "PENDING", "next_attempt_ms": NOW + 60000}
        )
    for _ in range(100):
        complete = work(store, NOW, seconds=1)
        if complete["state"] == "COMPLETE":
            break
    assert complete["state"] == "COMPLETE"
    with patch("cryptowatcher.capacity.time.time", return_value=NOW / 1000):
        assert stable_reason(store) == []
        import copy

        healthy = store.get_runtime("ingestion")
        for changed, expected in (
            ({k: v for k, v in healthy.items() if k != "confirmed_sources"}, "CLOSED_SOURCE_UNKNOWN"),
            (
                {**healthy, "confirmed_sources": {**healthy["confirmed_sources"], "unknown_streams": 1}},
                "CLOSED_SOURCE_UNKNOWN",
            ),
            (
                {**healthy, "confirmed_sources": {**healthy["confirmed_sources"], "late_streams": 1}},
                "CLOSED_SOURCE_LAG",
            ),
            ({**healthy, "server_ms": NOW - 6000}, "CLOSED_SOURCE_CLOCK_UNKNOWN"),
        ):
            store.put_runtime("ingestion", changed)
            assert stable_reason(store) == [expected]
        # A heartbeat remains current while the saved closed-source deadline
        # expires between diagnostic snapshots. Advance the snapshot age too.
        changed = {
            **healthy,
            "confirmed_sources": {**healthy["confirmed_sources"], "earliest_deadline_ms": NOW + 1000},
        }
        store.put_runtime("ingestion", changed)
        with patch("cryptowatcher.capacity.time.time", return_value=(NOW + 1001) / 1000):
            assert stable_reason(store) == ["CLOSED_SOURCE_LAG"]
        store.put_runtime("ingestion", healthy)
        for field, limit, reason in (
            ("metadata_age_seconds", 660, "METADATA_STALE_OR_UNKNOWN"),
            ("ticker_age_seconds", 360, "TICKERS_STALE_OR_UNKNOWN"),
        ):
            for invalid in (None, True, -1, limit + 0.001, 40 * 3600):
                changed = copy.deepcopy(healthy)
                changed["discovery"]["linear"][field] = invalid
                store.put_runtime("ingestion", changed)
                assert stable_reason(store) == [reason]
            changed["discovery"]["linear"][field] = limit
            store.put_runtime("ingestion", changed)
            assert stable_reason(store) == []
            store.put_runtime("ingestion", healthy)
        for field, reason in (
            ("components_healthy", "INGESTION_COMPONENTS_NOT_CURRENT"),
            ("scope_synced", "SUBSCRIPTION_SCOPE_PENDING"),
        ):
            changed = {**healthy, field: False}
            store.put_runtime("ingestion", changed)
            assert stable_reason(store) == [reason]
        changed = copy.deepcopy(healthy)
        changed["subscriptions"]["spot:0"]["last_received_ms"] = NOW - 40 * 3600 * 1000
        store.put_runtime("ingestion", changed)
        assert stable_reason(store) == ["SUBSCRIPTION_STALE"]
        changed["subscriptions"]["spot:0"]["last_received_ms"] = NOW
        changed["subscriptions"]["spot:0"]["task_state"] = "STOPPING"
        store.put_runtime("ingestion", changed)
        assert stable_reason(store) == ["SUBSCRIPTION_TASK_NOT_CURRENT"]
        store.put_runtime("ingestion", healthy)
        assert stable_reason(store) == []
        store.put_runtime("retention_worker", {"state": "FAILED", "error_class": "RuntimeError"})
        assert stable_reason(store) == ["RETENTION_WORKER_FAILED"]
        store.put_runtime("retention_worker", {"state": "OK"})
        assert stable_reason(store) == []
        changed = copy.deepcopy(healthy)
        changed["at"] -= 20
        changed["server_ms"] -= 20000
        changed["discovery"]["linear"]["ticker_age_seconds"] = 350
        store.put_runtime("ingestion", changed)
        assert stable_reason(store) == ["TICKERS_STALE_OR_UNKNOWN"]
        store.put_runtime("ingestion", healthy)
        with store.db:
            History(store).put("analytics-gap-pending:queued", {"id": "referenced-backfill"})
        assert stable_reason(store) == ["ANALYTICS_RECOVERY_PENDING"]
        with store.db:
            History(store).delete("analytics-gap-pending:queued")
        assert stable_reason(store) == []
        with store.db:
            store.put_runtime("analytics_recovery_worker", {"state": "FAILED"})
        assert stable_reason(store) == ["ANALYTICS_RECOVERY_WORKER_FAILED"]
        with store.db:
            store.put_runtime("analytics_recovery_worker", {"state": "OK"})
        assert stable_reason(store) == []
        for version in (3, 11, 12, 13, 14, None, str(VERSION), float(VERSION)):
            store.put_runtime("storage_repack", {"state": "COMPLETE", "version": version})
            assert stable_reason(store) == ["REPACK"]
        store.put_runtime("storage_repack", complete)
        assert stable_reason(store) == []


def test_forecast_attribution_does_not_add_indexes_twice_and_sampling_is_finite():
    value = {
        "page_overhead_factor": 2,
        "forecast": [{"category": "details", "projected_logical_bytes": 300}],
        "projected_working_bytes": 1000,
    }
    ledger = {"namespaces": {"event": {"payload_bytes": 10}, "outcome": {"payload_bytes": 20}}}
    result = explain_forecast(value, ledger)
    assert (
        sum(v["allocated_logical_forecast_bytes"] for v in result["runtime_namespace_allocation"].values())
        == 300
    )
    assert result["point_bytes"] == 1000
    state = {"state": "WAITING_STABLE", "created_at": 0}
    pending = {"at_ms": 1000, "stability_blockers": ["REPACK"]}
    assert advance(state, pending, 1)["state"] == "WAITING_STABLE"
    good = {"at_ms": 2000, "stability_blockers": []}
    state = advance(state, good, 2)
    assert state["state"] == "WAITING_STABLE"
    for seconds in range(302, 1802, 300):
        state = advance(state, {**good, "at_ms": seconds * 1000}, seconds)
        assert state["state"] == "WAITING_STABLE"
    assert advance(state, {**good, "at_ms": 1802000}, 1802)["state"] == "READY_FOR_BASELINE"
    assert advance(state, pending, 12 * 3600 + 1)["state"] == "WAIT_LIMIT_REACHED"
    observing = {"state": "OBSERVING", "created_at": 0, "baseline_ms": 2000}
    assert advance(observing, good, 86402)["state"] == "READY_FOR_FINAL"


def test_retention_telemetry_is_transactional_and_completed_receipts_expire(store):
    bounded(store)
    h = History(store)
    with store.db:
        h.put("analytics-gap:completed", {"state": "COMPLETE", "completed_ms": NOW, "id": "completed"})
        h.put("analytics-gap:pending", {"state": "PENDING", "id": "pending"})
    retention = Retention(store)
    retention.work(NOW + DAY - 1)
    assert h.get("analytics-gap:completed") is not None
    retention.work(NOW + DAY + 1)
    assert h.get("analytics-gap:completed") is None and h.get("analytics-gap:pending") is not None
    totals = store.get_runtime("market_retention_totals")
    assert totals["removed_services"] >= 1 and totals["runs"] == 2
    store.db.executescript("""CREATE TEMP TRIGGER interrupt_retention BEFORE UPDATE ON runtime
        WHEN NEW.key='market_retention_totals' BEGIN SELECT RAISE(ABORT,'Injected telemetry write failure'); END;""")
    with pytest.raises(sqlite3.IntegrityError):
        retention.work(NOW + 31 * DAY)
    assert store.get_runtime("market_retention_totals") == totals
    assert h.get("analytics-gap:pending") is not None


def test_resource_observation_distinguishes_no_quota_from_missing_evidence(tmp_path):
    from cryptowatcher import runtime_resources
    from scripts.observe_capacity import host_resources, resource_extrema

    group = tmp_path / "cgroup"
    group.mkdir()
    files = {
        "cpu.stat": "usage_usec 2000000\nthrottled_usec 0\n",
        "cpu.max": "max 100000\n",
        "memory.max": "max\n",
        "memory.current": "2000\n",
        "memory.events": "oom_kill 0\n",
        "io.stat": "8:0 rbytes=50 wbytes=80 rios=1 wios=2\n",
    }
    for name, contents in files.items():
        (group / name).write_text(contents, encoding="ascii")
    baseline = runtime_resources.measure(group)
    assert baseline["state"] == "MEASURED"
    assert baseline["memory_limit_bytes"] is None and baseline["cpu_limit_cores"] is None
    after = {
        **baseline,
        "cpu_usage_usec": 5_000_000,
        "memory_current_bytes": 1000,
        "io_by_device": {"8:0": {"rbytes": 150, "wbytes": 300, "rios": 3, "wios": 7}},
    }
    delta = runtime_resources.interval(baseline, after, 10)
    assert delta["cpu_average_cores"] == pytest.approx(0.3)
    assert delta["io_delta_by_device"]["8:0"] == {"rbytes": 100, "wbytes": 220, "rios": 2, "wios": 5}
    assert runtime_resources.interval(after, baseline, 10)["state"] == "UNMEASURED"
    assert runtime_resources.measure(tmp_path)["state"] == "UNMEASURED"

    pressure = tmp_path / "pressure"
    pressure.mkdir()
    (tmp_path / "meminfo").write_text("MemAvailable: 3210 kB\n", encoding="ascii")
    (pressure / "cpu").write_text("some avg10=1.20 avg60=0.04 total=100\n", encoding="ascii")
    for name in ("memory", "io"):
        (pressure / name).write_text("full avg10=0.25 avg60=0.02 total=500\n", encoding="ascii")
    host = host_resources(tmp_path)
    assert host["pressure_avg10"] == {"cpu": 1.2, "memory": 0.25, "io": 0.25}
    first = {
        "storage": {"working_bytes": 400},
        "runtime_resources": baseline,
        "host_resources": host,
        "backup_space": {"backup_volume_available_bytes": 15_000},
    }
    second = {
        **first,
        "storage": {"working_bytes": 600},
        "runtime_resources": after,
        "host_resources": {**host, "available_memory_bytes": 3000},
        "backup_space": {"backup_volume_available_bytes": 12_000},
    }
    extrema = resource_extrema(resource_extrema({}, first), second)
    assert extrema["max_sampled_working_bytes"] == 600
    assert extrema["max_sampled_cgroup_memory_bytes"] == 2000
    assert extrema["min_sampled_host_available_memory_bytes"] == 3000
    assert extrema["min_sampled_backup_volume_available_bytes"] == 12_000
    assert extrema["max_sampled_host_cpu_pressure_avg10"] == 1.2


def test_observer_metadata_write_is_atomic_and_private(tmp_path):
    path = tmp_path / "status.json"
    atomic(path, {"state": "WAITING_STABLE"})
    atomic(path, {"state": "OBSERVING"})
    assert json.loads(path.read_text(encoding="utf-8"))["state"] == "OBSERVING"
    assert not path.with_suffix(".tmp").exists()
    with patch.object(path.__class__, "is_symlink", return_value=True), pytest.raises(ValueError):
        atomic(path, {"state": "must not write"})


def test_baseline_settles_current_queue_without_accepting_the_blocked_probe():
    initial = {"at_ms": 1000, "stability_blockers": []}
    pending = {"at_ms": 301000, "stability_blockers": ["ANALYTICS_RECOVERY_PENDING"]}
    cleared = {"at_ms": 311000, "stability_blockers": [], "measured": "actual later snapshot"}
    with (
        patch.object(observer, "probe", side_effect=[pending, cleared]) as probe,
        patch.object(observer.time, "sleep") as sleep,
    ):
        value = observer.sample_for_state("f" * 40, "WAITING_STABLE")
    assert probe.call_count == 2 and all(not call.kwargs for call in probe.call_args_list)
    sleep.assert_called_once_with(10)
    assert value["at_ms"] == cleared["at_ms"] and value["stability_blockers"] == []
    assert value["baseline_settling_attempts"] == [
        {"at_ms": pending["at_ms"], "blockers": pending["stability_blockers"]}
    ]
    assert "baseline_settling_attempts" not in cleared
    state = advance({"state": "WAITING_STABLE", "created_at": 0}, initial, 1)
    assert state["state"] == "WAITING_STABLE" and state["stable_samples"] == 1
    settled = advance(state, value, 311)
    assert settled["state"] == "WAITING_STABLE" and settled["stable_since_ms"] == 311000
    for seconds in range(611, 2111, 300):
        settled = advance(settled, {"at_ms": seconds * 1000, "stability_blockers": []}, seconds)
        assert settled["state"] == "WAITING_STABLE"
    assert (
        advance(settled, {"at_ms": 2111000, "stability_blockers": []}, 2111)["state"] == "READY_FOR_BASELINE"
    )
    # The original wait deadline still takes precedence over a cleared queue.
    assert advance(state, value, 12 * 3600 + 1)["state"] == "WAIT_LIMIT_REACHED"


def test_persistent_queue_cannot_pass_baseline_and_rechecks_are_finite():
    pending = {"at_ms": 301000, "stability_blockers": ["ANALYTICS_RECOVERY_PENDING"]}
    with (
        patch.object(observer, "probe", return_value=pending) as probe,
        patch.object(observer.time, "sleep") as sleep,
    ):
        value = observer.sample_for_state("f" * 40, "WAITING_STABLE")
    assert probe.call_count == 4 and sleep.call_count == 3
    assert len(value["baseline_settling_attempts"]) == 3
    assert value["stability_blockers"] == pending["stability_blockers"]
    state = advance({"state": "WAITING_STABLE", "stable_samples": 1, "created_at": 0}, value, 301)
    assert state["state"] == "WAITING_STABLE" and state["stable_samples"] == 0


@pytest.mark.parametrize(
    "blockers",
    [[], ["REPACK"], ["ANALYTICS_RECOVERY_PENDING", "INGESTION_STALE"]],
)
def test_baseline_rechecks_never_ignore_other_blockers(blockers):
    actual = {"at_ms": 301000, "stability_blockers": blockers}
    with (
        patch.object(observer, "probe", return_value=actual) as probe,
        patch.object(observer.time, "sleep") as sleep,
    ):
        value = observer.sample_for_state("f" * 40, "WAITING_STABLE")
    assert value == actual and probe.call_count == 1
    sleep.assert_not_called()


def test_observed_current_queue_is_an_interruption_without_rechecks():
    actual = {"at_ms": 301000, "stability_blockers": ["ANALYTICS_RECOVERY_PENDING"]}
    with (
        patch.object(observer, "probe", return_value=actual) as probe,
        patch.object(observer.time, "sleep") as sleep,
    ):
        value = observer.sample_for_state("f" * 40, "OBSERVING")
    assert value == actual and probe.call_count == 1
    sleep.assert_not_called()
    state = advance({"state": "OBSERVING", "baseline_ms": 1000}, value, 301)
    assert state["state"] == "OBSERVING" and state["interrupted_samples"] == 1


def test_baseline_recheck_failure_is_not_a_clean_sample():
    pending = {"at_ms": 301000, "stability_blockers": ["ANALYTICS_RECOVERY_PENDING"]}
    with (
        patch.object(observer, "probe", side_effect=[pending, ValueError("Changed revision")]),
        patch.object(observer.time, "sleep"),
        pytest.raises(ValueError, match="Changed revision"),
    ):
        observer.sample_for_state("f" * 40, "WAITING_STABLE")


def test_legacy_capacity_is_explicitly_unmetered_and_flags_do_not_affect_other_commands(
    store, monkeypatch, infrastructure, capsys
):
    from .test_cli import cli

    assert cli(monkeypatch, infrastructure, "capacity") == 0
    value = json.loads(capsys.readouterr().out)
    assert value["state"] == "N/A_LEGACY_LAYOUT"
    assert cli(monkeypatch, infrastructure, "diagnostics", "--capacity-ledger") == 2


@pytest.mark.parametrize("compact", [False, True])
def test_controlled_62week_population_plateaus_and_all_numeric_results_survive(tmp_path, compact):
    from scripts.rehearse_retention import measure

    value = measure(tmp_path / "rolling-retention.sqlite3", compact=compact)
    assert len(value["families"]) == 5 and value["markets"] == 2 and len(value["timeframes"]) == 4
    assert value["episode_numeric_and_membership_equality"] == value["private_equality"] == "PASS"
    assert value["restarts"] == 1 and not any(value["final_remaining"].values())
    if compact:
        assert value["storage_layout"] == f"MIXED_BLOCKS_REPACK{VERSION}"
        assert value["compaction"]["state"] == "COMPLETE" and value["compaction"]["version"] == VERSION
        assert value["issued_numeric_ids_after_final_gc"] > 0
    stable = value["steady_detail_population"][-8:]
    assert {s["events"] for s in stable} == {50}
    assert {s["quality_facts"] for s in stable} == {768}  # 48 archived weeks ×4episodes ×4horizons
    assert {s["quality_memberships"] for s in stable} == {480}
    assert {s["source_rows"] for s in stable} == {824}  # Current168 +4prior weeks ×164 actually used inputs
    # Observed file variation fits within already allocated free-page slack.
    # This is an isolated allocator observation, not a production20GB proof.
    assert max(s["allocated_bytes"] for s in stable) - min(s["allocated_bytes"] for s in stable) <= max(
        s["free_bytes"] for s in stable
    )


@pytest.mark.usefixtures("legacy_method")
def test_twenty_comparators_frozen_versions_retention_boundaries_and_source_leases(store):
    from cryptowatcher.analytics import ComparisonWorker, cohorts
    from cryptowatcher.outcomes import DEFINITION, MINUTE
    from cryptowatcher.quality_packets import unpack as unpack_quality

    from .test_analytics import series
    from .test_outcomes import Candle

    bounded(store)
    config = store.snapshot()
    store.update(config.revision, config.settings.changed(outcome_horizons=(5, 15)))
    series(store, days=6)
    worker = OutcomeWorker(store)
    observe(store, worker)
    sources = [
        Candle.parse(
            [NOW + i * MINUTE, 102, 104, 100, 103, 1, 400],
            "1m",
            "fixture",
            NOW + 16 * MINUTE,
            NOW + 16 * MINUTE,
        )
        for i in range(15)
    ]
    Sources(store).put("spot/BTCUSDT/1m", sources, recovery=True)
    h = History(store)
    comparison = ComparisonWorker(store)
    with store.db:
        for event in h.events(20):
            comparison.requeue(event["event_id"], NOW)
    for _ in range(h.count("comparison-pending:")):
        comparison.work(NOW + 16 * MINUTE)
    worker.work(NOW + 16 * MINUTE, batch=200)
    comparisons = [value for _, value in h.items("comparison-head:")]
    assert max(v["sample_size"] for v in comparisons) == 20
    event = next(e for e in h.events(20) if e["detector_id"] == "price")
    original = h.get("outcome-head:" + identity(f"outcome/{event['event_id']}/5/1"))
    alternate = {
        **original,
        "methodology_version": "fixture-2",
        "outcome_id": identity("alternate-method"),
        "revision": 1,
    }
    with store.db:
        h.put("outcome-method:fixture-2", {**DEFINITION, "version": "fixture-2"})
        h.version("outcome", alternate)
    before = cohorts(store)
    assert {r["group"]["methodology_version"] for r in before["cohorts"]} == {"1", "fixture-2"}
    retention = Retention(store)
    retention.work(NOW + 30 * DAY - 1)
    assert h.get("comparison-head:" + identity(f"comparison/{event['event_id']}/1"))["sample_size"] == 20
    for _ in range(100):
        retention.work(NOW + 30 * DAY + 1)
        if h.count("history:") == 0:
            break
    assert h.count("event-head:") == h.count("outcome-job:") == h.count("hold:") == 0
    after = cohorts(store)
    assert after["cohorts"] == before["cohorts"]
    metric_sets = [
        f["comparator_metrics"]
        for r in store.db.execute("SELECT facts FROM market_quality")
        for f in unpack_quality(store.db, bytes(r[0]))
    ]
    assert max(map(len, metric_sets)) == 20
    # A retry of detail cleanup must not duplicate numeric admissions.
    facts = store.db.execute("SELECT SUM(n) FROM market_quality").fetchone()[0]
    retention.work(NOW + 31 * DAY)
    assert store.db.execute("SELECT SUM(n) FROM market_quality").fetchone()[0] == facts
    for _ in range(100):
        retention.work(NOW + 36 * DAY)
    assert store.db.execute("SELECT COUNT(*) FROM market_candles").fetchone()[0] == 0
    assert h.count("comparison-job:") == 0
    for _ in range(100):
        retention.work(NOW + 400 * DAY)
    assert store.db.execute("SELECT COUNT(*) FROM market_quality").fetchone()[0] == 0


async def test_ownerless_recovery_skips_source_scan_and_terminal_receipt_can_rearm(store, monkeypatch):
    from cryptowatcher.analytics_recovery import AnalyticsRecovery
    from cryptowatcher.ingestion import BybitRadar
    from cryptowatcher.outcomes import MINUTE

    bounded(store)
    radar = BybitRadar(store)
    monkeypatch.setattr(radar, "server_now", lambda: NOW + 6 * MINUTE)
    radar._get = AsyncMock(side_effect=AssertionError("No REST for unused work"))
    recovery = AnalyticsRecovery(store, radar)
    h = History(store)
    stream = "spot/BTCUSDT/1m"
    hold = "hold:" + stream + ":test-owner"
    with store.db:
        h.put(hold, {"start": NOW, "end": NOW + 5 * MINUTE})
    recovery.request(stream, NOW, NOW + 5 * MINUTE)
    original = recovery.complete_locally
    with store.db:
        h.delete(hold)
    monkeypatch.setattr(
        recovery,
        "complete_locally",
        lambda *args: (_ for _ in ()).throw(AssertionError("Ownerless source scan")),
    )
    await recovery.work(NOW + 6 * MINUTE)
    job = h.items("analytics-gap:")[0][1]
    assert job["completion"] == "NO_RETAINED_OWNER" and h.count("analytics-gap-pending:") == 0
    with store.db:
        h.put(hold, {"start": NOW, "end": NOW + 5 * MINUTE})
    monkeypatch.setattr(recovery, "complete_locally", original)
    recovery.request(stream, NOW, NOW + 5 * MINUTE)
    assert h.get("analytics-gap:" + job["id"])["state"] == "PENDING"
    assert h.count("analytics-gap-pending:") == 1
    Sources(store).put(stream, future())
    await recovery.work(NOW + 6 * MINUTE)
    assert h.get("analytics-gap:" + job["id"])["state"] == "COMPLETE"
    assert h.count("analytics-gap-pending:") == 0
    radar._get.assert_not_awaited()
    await radar.close()
