import copy
import json
import os
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from cryptowatcher.capacity import (
    interval,
    prospective_cohorts,
    runtime_ledger,
    snapshot,
    stable_reason,
)
from cryptowatcher.events import DECISION_HEAD, PREFIX, EventEngine, History, identity
from cryptowatcher.market_storage import enable
from cryptowatcher.outcomes import OutcomeWorker
from cryptowatcher.sources import Sources
from cryptowatcher.storage import StateError, Store
from cryptowatcher.storage_repack import VERSION, async_work, work
from tests.legacy_market import DAY, NOW, future, observe

from .test_bounded_storage import legacy_method  # noqa: F401, F811 (legacy contract fixture)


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


def test_legacy_capacity_is_explicitly_unmetered_and_flags_do_not_affect_other_commands(
    store, monkeypatch, infrastructure, capsys
):
    from .test_cli import cli

    assert cli(monkeypatch, infrastructure, "capacity") == 0
    value = json.loads(capsys.readouterr().out)
    assert value["state"] == "N/A_LEGACY_LAYOUT"
    assert cli(monkeypatch, infrastructure, "diagnostics", "--capacity-ledger") == 2
