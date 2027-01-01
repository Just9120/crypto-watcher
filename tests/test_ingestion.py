import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from cryptowatcher import ingestion
from cryptowatcher.bot import Controller
from cryptowatcher.config import TIMEFRAMES, InstrumentProfile, OwnerSettings
from cryptowatcher.events import History
from cryptowatcher.ingestion import BybitRadar, shards, topic
from cryptowatcher.market import MarketError
from cryptowatcher.source_context import at
from cryptowatcher.sources import Candle
from cryptowatcher.storage import Store
from cryptowatcher.universe import classify

from .conftest import update
from .test_universe import metadata

NOW = 1_800_000_000_000


async def test_telegram_market_filters_change_real_subscriptions_without_moving_pins(
    store, infrastructure, monkeypatch
):
    radar = BybitRadar(store)
    for category in ("spot", "linear"):
        item, _ = classify(category, metadata(symbol="BTCUSDT", market=category))
        assert item is not None
        radar.instruments[item.key] = item
        radar.tickers[item.key] = {"turnover24h": "9000000", "lastPrice": "100"}

    async def held_session(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(radar, "_session", held_session)
    controller = Controller(infrastructure, store, radar)
    pins = ("spot/BTCUSDT", "linear/BTCUSDT")
    controller.change(watchlist=pins)

    async def apply(button: str) -> None:
        await controller.handle(update(callback=button), None)
        await radar.reconcile(store.snapshot().settings)

    try:
        await radar.reconcile(store.snapshot().settings)
        assert len(radar.streams) == 8
        await apply(f"ui:scanmarket:linear:{store.snapshot().revision}")
        assert radar.streams == {f"linear/BTCUSDT/{tf}" for tf in TIMEFRAMES}
        await controller.handle(update(callback="ui:exclude"), None)
        await controller.handle(update("linear/BTC"), None)
        await radar.reconcile(store.snapshot().settings)
        assert not radar.streams
        assert store.snapshot().settings.excluded_instruments == ("linear/BTCUSDT",)
        await apply(f"ui:cardset:bybit_category:linear:{store.snapshot().revision}")
        assert not radar.streams
        await apply(f"ui:scanmarket:both:{store.snapshot().revision}")
        assert radar.streams == {f"spot/BTCUSDT/{tf}" for tf in TIMEFRAMES}
        await apply(f"ui:unexclude:0:{store.snapshot().revision}")
        assert len(radar.streams) == 8
        actual = store.snapshot().settings
        assert actual.instruments() == pins and actual.bybit_category == "linear"
        assert "scan_markets" not in actual.payload() and "excluded_instruments" not in actual.payload()
    finally:
        await radar.close()


async def test_tiered_scope_promotes_and_retires_only_fast_timeframes(store, monkeypatch):
    radar = BybitRadar(store)
    for market, symbol in (("spot", "BTCUSDT"), ("spot", "LINKUSDT"), ("linear", "LINKUSDT")):
        row = metadata(symbol=symbol, market=market)
        instrument, _ = classify(market, row)
        assert instrument is not None
        radar.instruments[instrument.key] = instrument
        radar.tickers[instrument.key] = {"turnover24h": "2000000", "lastPrice": "100"}

    async def held_session(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(radar, "_session", held_session)
    followed = set()
    radar.followed_instruments = lambda: followed
    settings = store.snapshot().settings.changed(watchlist=("spot/LINKUSDT",))
    try:
        await radar.reconcile(settings)
        candidate = "linear/LINKUSDT"
        assert {s for s in radar.streams if s.startswith(candidate + "/")} == {
            f"{candidate}/{tf}" for tf in ("5m", "15m")
        }
        assert {"spot/BTCUSDT/1m", "spot/LINKUSDT/3m"} <= radar.streams
        base_sessions = dict(radar._sessions)
        followed.add(candidate)
        await radar.reconcile(settings)
        assert {f"{candidate}/1m", f"{candidate}/3m"} <= radar.streams
        assert f"{candidate}/1m" in radar._pending
        assert radar._groups["linear:auto:0"] == (f"{candidate}/1m", f"{candidate}/3m")
        assert all(radar._sessions[name] is task for name, task in base_sessions.items())
        followed.clear()
        await radar.reconcile(settings)
        assert f"{candidate}/1m" not in radar._pending
        assert f"{candidate}/5m" in radar.streams
        assert radar._sessions == base_sessions
    finally:
        await radar.close()


def test_instrument_profile_limits_fast_subscriptions_but_keeps_both_base_timeframes():
    settings = OwnerSettings().with_instrument_profile("spot/BTCUSDT", InstrumentProfile(("3m",)))
    settings = settings.with_instrument_profile("linear/BTCUSDT", InstrumentProfile(("15m",)))
    instruments = [
        classify(market, metadata(symbol="BTCUSDT", market=market))[0] for market in ("spot", "linear")
    ]
    assert all(instrument is not None for instrument in instruments)
    base, automatic = BybitRadar._scope_layers(instruments, settings, frozenset({"linear/BTCUSDT"}))
    assert base == {
        "spot/BTCUSDT/3m",
        "spot/BTCUSDT/5m",
        "spot/BTCUSDT/15m",
        "linear/BTCUSDT/5m",
        "linear/BTCUSDT/15m",
    }
    assert not automatic


async def test_fast_watchlist_overflow_preserves_global_streams_and_owner_list(store, monkeypatch):
    radar = BybitRadar(store)
    keys = []
    for i in range(18):
        symbol = f"COIN{i:02d}USDT"
        instrument, _ = classify("spot", metadata(symbol=symbol))
        assert instrument is not None
        keys.append(instrument.key)
        radar.instruments[instrument.key] = instrument
        radar.tickers[instrument.key] = {"turnover24h": "2000000", "lastPrice": "100"}

    async def held_session(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(radar, "_session", held_session)
    before = store.snapshot()
    store.update(before.revision, before.settings.changed(watchlist=tuple(keys)))
    owner = store.snapshot()
    try:
        await radar.reconcile(owner.settings)
        radar.persist_diagnostics()
        assert len(radar.streams) == 18 * 2 + 10 * 2
        assert {f"{keys[-1]}/{tf}" for tf in ("5m", "15m")} <= radar.streams
        assert store.get_runtime("ingestion")["timeframe_profile"] == {
            "fast_instruments": 10,
            "watchlist_without_fast": 8,
        }
        assert store.snapshot() == owner
    finally:
        await radar.close()


def test_sync_work_timing_keeps_results_failures_and_excludes_unrelated_work(store, monkeypatch):
    radar = BybitRadar(store)
    wall, cpu = [0.0], [0.0]
    monkeypatch.setattr(
        ingestion, "time", SimpleNamespace(monotonic=lambda: wall[0], thread_time=lambda: cpu[0])
    )

    def source_write():
        wall[0] += 0.5
        cpu[0] += 0.25
        return True

    assert radar._measure("closed_ws_source", source_write) is True
    wall[0] += 10
    cpu[0] += 8

    def observation():
        wall[0] += 0.75
        cpu[0] += 0.5
        raise MarketError("original_failure")

    with pytest.raises(MarketError, match="original_failure"):
        radar._measure("observation", observation)
    assert radar._work_timing["closed_ws_source"] == {
        "calls": 1,
        "failures": 0,
        "active_seconds": 0.5,
        "cpu_seconds": 0.25,
    }
    assert radar._work_timing["observation"] == {
        "calls": 1,
        "failures": 1,
        "active_seconds": 0.75,
        "cpu_seconds": 0.5,
    }
    assert all(value["calls"] == 0 for value in BybitRadar(store)._work_timing.values())


def history(tf="1m", count=256):
    step = int(tf[:-1]) * 60_000
    return [
        [
            NOW - (i + 1) * step,
            "100",
            "104",
            "98",
            "103" if i == 0 else "100",
            "10",
            "4000" if i == 0 else "1000",
        ]
        for i in range(count)
    ]


def test_nested_sync_timers_charge_each_stage_once_and_unwind_on_error(store, monkeypatch):
    radar = BybitRadar(store)
    wall, cpu = [0.0], [0.0]
    monkeypatch.setattr(
        ingestion, "time", SimpleNamespace(monotonic=lambda: wall[0], thread_time=lambda: cpu[0])
    )

    def observation():
        wall[0] += 0.75
        cpu[0] += 0.5
        raise MarketError("nested failure")

    def source():
        wall[0] += 0.5
        cpu[0] += 0.25
        radar._measure("observation", observation)

    with pytest.raises(MarketError, match="nested failure"):
        radar._measure("closed_ws_source", source)
    assert radar._timing_stack == []
    assert radar._work_timing["closed_ws_source"] == {
        "calls": 1,
        "failures": 1,
        "active_seconds": 0.5,
        "cpu_seconds": 0.25,
    }
    assert radar._work_timing["observation"] == {
        "calls": 1,
        "failures": 1,
        "active_seconds": 0.75,
        "cpu_seconds": 0.5,
    }


def message(tf="1m", symbol="BTCUSDT", confirm=True, start=NOW, **changes):
    step = int(tf[:-1]) * 60_000
    return {
        "topic": f"kline.{tf[:-1]}.{symbol}",
        "ts": start + step,
        "data": [
            {
                "start": start,
                "end": start + step - 1,
                "interval": tf[:-1],
                "open": "103",
                "close": "106",
                "high": "107",
                "low": "102",
                "volume": "20",
                "turnover": "12000",
                "confirm": confirm,
                **changes,
            }
        ],
    }


@pytest.fixture
def radar(store, request):
    layout = getattr(request, "param", "plain")
    if layout != "plain":
        from cryptowatcher import candle_blocks

        from .test_bounded_storage import bounded

        bounded(store)
        if layout == "tiles":
            candle_blocks.install(store.db, store.cached_text, store.cached_bytes)
            with store.db:
                store.db.execute("INSERT INTO market_meta VALUES('candle_block_runtime','1')")
    instance = BybitRadar(store)
    instance.connector = lambda *args, **kwargs: Socket()
    instance.observe_clock(NOW)
    for market in ("spot", "linear"):
        item, _ = classify(market, metadata(market=market))
        instance.instruments[item.key] = item
        instance.tickers[item.key] = {"turnover24h": "1000000", "lastPrice": "106"}
        instance.metadata_at[market] = instance.tickers_at[market] = 1
        for tf in TIMEFRAMES:
            stream = f"{item.key}/{tf}"
            instance.streams.add(stream)
            candles = [Candle.parse(row, tf, "rest", NOW, NOW) for row in history(tf)]
            instance.sources.put(stream, candles, recovery=True)
    yield instance


@pytest.mark.parametrize("radar", ["plain", "tiles"], indirect=True)
async def test_status_snapshot_timing_preserves_full_quotes_settings_and_readonly_behavior(radar):
    radar.server_now = lambda: NOW
    settings = radar.store.snapshot()
    changes = radar.store.db.total_changes
    try:
        first = await radar.snapshot(settings.settings)
        await asyncio.sleep(0)
        second = await radar.snapshot(settings.settings)
        assert first == second
        assert len(first.quotes) == first.requested == 8
        assert radar.store.snapshot() == settings and radar.store.db.total_changes == changes
        stage = radar._work_timing["status_snapshot"]
        assert stage["calls"] == 2 and stage["failures"] == 0
        assert 0 <= stage["cpu_seconds"] <= stage["active_seconds"] + 0.05
        assert radar._timing_stack == []
    finally:
        await radar.close()


@pytest.mark.parametrize("radar", ["plain", "tiles"], indirect=True)
async def test_ticker_persistence_timer_keeps_commit_and_rollback_without_charging_async_wait(
    radar, monkeypatch
):
    radar.server_now = lambda: NOW
    monkeypatch.setattr(
        radar,
        "_get",
        AsyncMock(
            return_value={
                "time": NOW,
                "result": {"list": [{"symbol": "BTCUSDT", "turnover24h": "2000000", "lastPrice": "107"}]},
            }
        ),
    )
    try:
        await radar.refresh_tickers("spot", max_age=0)
        assert radar.tickers["spot/BTCUSDT"]["lastPrice"] == "107"
        before = list(radar.store.db.iterdump())
        memory = dict(radar.tickers)
        original = ingestion.save

        def failing_save(*args, **kwargs):
            original(*args, **kwargs)
            raise MarketError("original_persistence_failure")

        monkeypatch.setattr(ingestion, "save", failing_save)
        with pytest.raises(MarketError, match="original_persistence_failure"):
            await radar.refresh_tickers("spot", max_age=0)
        assert list(radar.store.db.iterdump()) == before
        assert radar.tickers == memory and not radar.store.db.in_transaction
        stage = radar._work_timing["ticker_persistence"]
        assert stage["calls"] == 2 and stage["failures"] == 1
        assert radar._timing_stack == []
        unchanged = dict(stage)
        await asyncio.sleep(0.01)
        assert stage == unchanged
        radar.persist_diagnostics()
        assert stage == unchanged
        assert radar._work_timing["diagnostics"]["calls"] == 1
        assert radar._work_timing["diagnostics"]["failures"] == 0
    finally:
        await radar.close()


def test_confirmed_source_freshness_uses_actual_closed_candles_and_a_bounded_sample(radar):
    at_boundary = radar.confirmed_source_diagnostic(NOW + 90000)
    assert at_boundary["state"] == "MEASURED" and at_boundary["streams"] == len(radar.streams)
    assert at_boundary["unknown_streams"] == at_boundary["late_streams"] == 0
    assert at_boundary["earliest_deadline_ms"] == NOW + 90000
    late = radar.confirmed_source_diagnostic(NOW + 90001)
    assert late["late_streams"] == 2
    assert {v["stream"] for v in late["samples"]} == {"spot/BTCUSDT/1m", "linear/BTCUSDT/1m"}
    assert all(v["lag_ms"] == 30001 for v in late["samples"])
    missing = "linear/BTCUSDT/15m"
    radar.sources.remove_window(missing)
    assert radar.confirmed_source_diagnostic(NOW)["unknown_streams"] == 1
    assert radar.confirmed_source_diagnostic(0)["state"] == "CLOCK_UNKNOWN"
    for i in range(28):
        stream = f"spot/EXTRA{i}USDT/1m"
        radar.streams.add(stream)
        radar.sources.windows[stream] = dict(radar.sources.windows["spot/BTCUSDT/1m"])
    crowded = radar.confirmed_source_diagnostic(NOW + 90001)
    assert crowded["late_streams"] > 20 and len(crowded["samples"]) == 20 and crowded["samples_truncated"]


@pytest.mark.parametrize("tf", TIMEFRAMES)
async def test_freshness_uses_latest_actual_candle_after_out_of_order_recovery(store, tf):
    radar = BybitRadar(store)
    stream = "spot/BTCUSDT/" + tf
    step = int(tf[:-1]) * 60000
    boundary = NOW // step * step
    starts = [boundary - i * step for i in (3, 1, 2, 8)]
    candles = [Candle.parse([t, 100, 101, 99, 100, 1, 100], tf, "rest", NOW, NOW) for t in starts]
    try:
        radar.streams = {stream}
        radar.sources.put(stream, candles, recovery=True)
        exact = radar.confirmed_source_diagnostic(boundary + step + 30000)
        assert exact["earliest_deadline_ms"] == boundary + step + 30000
        assert exact["late_streams"] == 0
        late = radar.confirmed_source_diagnostic(boundary + step + 30001)
        assert late["samples"] == [{"stream": stream, "latest_closed_ms": boundary, "lag_ms": 30001}]
        radar.sources.remove_window(stream)
        assert radar.confirmed_source_diagnostic(NOW)["unknown_streams"] == 1
        radar.sources.load(stream)
        assert radar.confirmed_source_diagnostic(boundary + step + 30001) == late
    finally:
        await radar.close()


@pytest.mark.parametrize("bounded", [False, True])
async def test_old_frame_outside_memory_window_is_saved_without_empty_observation(store, bounded):
    from cryptowatcher.market_storage import enable, read
    from cryptowatcher.sources import WINDOW_SIZE, Sources

    if bounded:
        enable(store.db)
        store.bounded = True
    instance = BybitRadar(store)
    item, _ = classify("spot", metadata(market="spot"))
    instance.instruments[item.key] = item
    instance.tickers[item.key] = {"turnover24h": "1000000", "lastPrice": "106"}
    stream = item.key + "/1m"
    instance.streams.add(stream)
    instance.observe_clock(NOW)
    instance.sources.put(
        stream,
        [Candle.parse(row, "1m", "rest", NOW, NOW) for row in history(count=WINDOW_SIZE)],
        recovery=True,
    )
    original = dict(instance.sources.windows[stream])
    instance.on_observation = Mock(side_effect=lambda *args: args[1][-1])
    old_start = min(original) - 60000
    try:
        instance.accept_message("spot", message(start=old_start), {stream}, received_ms=NOW)
        instance.on_observation.assert_not_called()
        assert instance.sources.windows[stream] == original
        if bounded:
            persisted = read(store.db, stream, old_start, old_start + 60000, cache=store.cached_bytes)
            assert len(persisted) == 1 and persisted[0]["close"] == 106
        else:
            assert store.get_runtime(Sources.prefix(stream) + f"{old_start:016d}") is None
        instance.observe_clock(NOW + 60000)
        instance.accept_message("spot", message(), {stream}, received_ms=NOW + 60000)
        instance.on_observation.assert_called_once()
        assert instance.on_observation.call_args.args[1][-1].start == NOW
        instance.persist_diagnostics()
        timing = store.get_runtime("ingestion")["work_timing"]
        assert timing["schema"] == "cryptowatcher.ingestion-work.v1"
        assert timing["stages"]["closed_ws_source"]["calls"] == 2
        assert timing["stages"]["observation"]["calls"] == 1
        assert all(value["failures"] == 0 for value in timing["stages"].values())
    finally:
        await instance.close()


def test_persisted_block_diagnostics_are_exact_bounded_and_distinguish_inactive_streams(radar):
    active = sorted(radar.streams)[0]
    radar.sources.blocked = {active: "conflicting_closed_candle"}
    radar.sources.blocked.update({f"spot/SYNTHETIC{i:02d}USDT/1m": "candle_gap" for i in range(27)})
    radar.persist_diagnostics()
    value = radar.store.get_runtime("ingestion")
    assert value["blocked_streams"] == 28
    assert value["blocked_reasons"] == {"candle_gap": 27, "conflicting_closed_candle": 1}
    assert len(value["blocked_stream_samples"]) == 20
    assert value["blocked_stream_samples_truncated"]
    assert any(row["stream"] == active and row["active"] for row in value["blocked_stream_samples"])
    assert any(not row["active"] for row in value["blocked_stream_samples"])
    radar.sources.blocked.clear()
    radar.persist_diagnostics()
    value = radar.store.get_runtime("ingestion")
    assert value["blocked_streams"] == 0
    assert value["blocked_reasons"] == {} and value["blocked_stream_samples"] == []
    assert not value["blocked_stream_samples_truncated"]


async def test_retiring_session_cannot_freeze_discovery_and_partial_scope_is_retryable(radar, monkeypatch):
    entered = asyncio.Event()
    closing = asyncio.Event()
    release = asyncio.Event()

    async def old_socket():
        try:
            entered.set()
            await asyncio.Event().wait()
        finally:
            closing.set()
            await release.wait()

    old = asyncio.create_task(old_socket())
    retained = asyncio.create_task(asyncio.Event().wait())
    await entered.wait()
    radar._groups = {
        market + ":0": tuple(sorted(s for s in radar.streams if s.startswith(market + "/")))
        for market in ("spot", "linear")
    }
    radar._sessions = {"linear:0": old, "spot:0": retained}
    radar.connections = {
        name: {"state": "CONNECTED", "requested": len(group), "acknowledged": len(group)}
        for name, group in radar._groups.items()
    }
    before = radar.store.snapshot()
    radar.tickers["spot/BTCUSDT"]["turnover24h"] = "2000000"
    current = radar.store.update(
        before.revision,
        before.settings.changed(liquidity_floor_24h=1500000),
    )
    monkeypatch.setattr(ingestion, "SESSION_SHUTDOWN_SECONDS", 0.01, raising=False)
    try:
        with pytest.raises(MarketError, match="subscription_shutdown_timeout"):
            await asyncio.wait_for(radar.reconcile(current.settings), 0.5)
        assert closing.is_set()
        assert radar.streams == {"spot/BTCUSDT/" + tf for tf in TIMEFRAMES}
        assert radar._groups["linear:0"] and not radar.scope_synced()
        await asyncio.sleep(0)
        await asyncio.wait_for(radar.reconcile(current.settings), 0.5)
        assert set(radar._groups) == set(radar._sessions) == {"spot:0"}
        assert radar._sessions["spot:0"] is retained and not retained.done()
        assert radar.scope_synced() and radar.components_healthy()
        assert radar.store.snapshot() == current
    finally:
        release.set()
        await radar.close()


async def test_manager_retains_sanitized_failure_and_continues_refresh(radar, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def refresh(settings):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise sqlite3.OperationalError("fixture_private_error_body")
        entered.set()
        await release.wait()

    monkeypatch.setattr(radar, "refresh", refresh)
    monkeypatch.setattr(ingestion, "MANAGER_INTERVAL_SECONDS", 0.01, raising=False)
    task = asyncio.create_task(radar._manager())
    radar._tasks = [task]
    try:
        await asyncio.wait_for(entered.wait(), 0.5)
        assert not task.done() and calls == 2
        radar.persist_diagnostics()
        value = radar.store.get_runtime("ingestion")
        assert value["manager_failures"]["count"] == 1
        assert value["manager_failures"]["last_error_class"] == "OperationalError"
        assert "fixture_private_error_body" not in json.dumps(value)
    finally:
        release.set()
        await radar.close()


async def test_configuration_retries_partial_scope_after_retirement_timeout(radar, monkeypatch):
    retried = asyncio.Event()
    release = asyncio.Event()
    calls = 0
    current = radar.store.snapshot()

    async def reconcile(settings):
        nonlocal calls
        calls += 1
        radar._scope_revision = current.revision
        if calls == 1:
            raise MarketError("subscription_shutdown_timeout")
        retried.set()
        await release.wait()

    monkeypatch.setattr(radar, "reconcile", reconcile)
    monkeypatch.setattr(ingestion, "MANAGER_INTERVAL_SECONDS", 0.01)
    task = asyncio.create_task(radar._configuration_loop())
    radar._tasks = [task]
    try:
        await asyncio.wait_for(retried.wait(), 0.5)
        assert calls == 2 and not task.done()
        assert radar.market_errors["configuration"] == "subscription_shutdown_timeout"
        assert radar.store.snapshot() == current
    finally:
        release.set()
        await radar.close()


async def test_independent_diagnostics_expose_finished_component_and_discovery_ages(radar):
    task = asyncio.create_task(asyncio.sleep(0))
    await task
    radar._tasks = [task]
    # Fixture refresh stamps are1. Age must not depend on runner uptime;
    # freeze only this synchronous snapshot, restoring before any await.
    with patch.object(ingestion.time, "monotonic", return_value=1000):
        radar.persist_diagnostics()
    value = radar.store.get_runtime("ingestion")
    assert value["components_healthy"] is False
    assert value["components"][0]["state"] == "FINISHED"
    for market in ("spot", "linear"):
        assert value["discovery"][market]["metadata_age_seconds"] > 600
        assert value["discovery"][market]["ticker_age_seconds"] > 300
        assert value["discovery"][market]["metadata_age_seconds"] == 999
        assert value["discovery"][market]["ticker_age_seconds"] == 999
    await radar.close()


async def test_diagnostics_retry_recovers_delivery_readiness_after_snapshot_failure(store, monkeypatch):
    radar = BybitRadar(store)
    now = ingestion.time.monotonic()
    radar.metadata_at = radar.tickers_at = dict.fromkeys(("spot", "linear"), now)
    result = ingestion.RadarResult({}, {}, 0)
    failing = True
    put_runtime = store.put_runtime

    def save(key, value):
        if key == "ingestion" and failing:
            raise sqlite3.OperationalError("fixture_private_error_body")
        put_runtime(key, value)

    async def idle():
        await asyncio.Event().wait()

    monkeypatch.setattr(store, "put_runtime", save)
    monkeypatch.setattr(radar, "_manager", idle)
    monkeypatch.setattr(radar, "_configuration_loop", idle)
    monkeypatch.setattr(radar, "_worker", idle)
    monkeypatch.setattr(ingestion, "MANAGER_INTERVAL_SECONDS", 0.01)
    await radar.start()
    try:
        task = next(task for task in radar._tasks if task.get_name() == "ingestion:diagnostics")
        await wait_condition(lambda: "diagnostics" in radar.market_errors)
        assert not task.done()
        assert not radar.delivery_ready(result)
        assert store.get_runtime("ingestion") is None

        failing = False
        await wait_condition(lambda: radar.delivery_ready(result))
        await radar.start()
        assert task in radar._tasks and not task.done()
        value = store.get_runtime("ingestion")
        assert value["components_healthy"]
        assert "diagnostics" not in value["market_errors"]
        assert value["diagnostic_failures"] == {
            "count": 1,
            "last_error_class": "OperationalError",
            "last_failure_code": "SNAPSHOT_WRITE_FAILED",
            "last_failure_ms": value["diagnostic_failures"]["last_failure_ms"],
        }
        assert "fixture_private_error_body" not in json.dumps(value)
    finally:
        await radar.close()


async def test_owner_scope_applies_while_rest_manager_is_waiting(radar, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def waiting_refresh(settings):
        entered.set()
        await release.wait()

    monkeypatch.setattr(radar, "refresh", waiting_refresh)
    manager = asyncio.create_task(radar._manager())
    await asyncio.wait_for(entered.wait(), 1)
    before = radar.store.snapshot()
    changed = radar.store.update(before.revision, before.settings.changed(liquidity_floor_24h=2000000))
    configuration = asyncio.create_task(radar._configuration_loop())
    try:
        await wait_condition(lambda: not radar.streams)
        diagnostic = radar.store.get_runtime("ingestion")
        assert diagnostic["configuration_revision"] == changed.revision
        assert diagnostic["active_streams"] == 0
        assert set(diagnostic["discovery"]) == {"spot", "linear"}
        assert not manager.done() and not release.is_set()
        assert radar.store.snapshot() == changed
    finally:
        manager.cancel()
        configuration.cancel()
        await asyncio.gather(manager, configuration, return_exceptions=True)
        await radar.close()


def test_closed_observation_honors_current_scope_before_subscription_reconcile(radar):
    radar.on_observation = Mock()
    stream = "spot/BTCUSDT/1m"
    radar.publish_observation(stream, live=True)
    radar.on_observation.assert_called_once()
    radar.on_observation.reset_mock()
    before = radar.store.snapshot()
    radar.store.update(before.revision, before.settings.changed(alert_universe_mode="custom"))
    radar.publish_observation(stream, live=True)
    radar.on_observation.assert_called_once()
    radar.on_observation.reset_mock()
    assert stream in radar.streams and radar.sources.windows[stream]
    current = radar.store.snapshot()
    radar.store.update(
        current.revision, current.settings.changed(alert_universe_mode="top", liquidity_floor_24h=2e6)
    )
    radar.publish_observation(stream, live=True)
    radar.on_observation.assert_not_called()


async def test_discovery_keeps_public_context_without_duplicate_classification_rows(radar, monkeypatch):
    instrument, _ = classify("spot", metadata(symbol="BTCUSDT"))
    key = instrument.key
    rejected = "spot/OLDUSDT"
    discovery = AsyncMock(side_effect=[({key: instrument}, {rejected: "ineligible"}), ({}, {})])
    radar.metadata_at.clear()
    monkeypatch.setattr(ingestion, "discover", discovery)
    monkeypatch.setattr(radar, "refresh_tickers", AsyncMock())
    monkeypatch.setattr(radar, "reconcile", AsyncMock())
    await radar.refresh(radar.store.snapshot().settings)
    assert discovery.await_count == 2
    assert radar.quarantine[rejected] == "ineligible"
    assert at(radar.store, "instrument", key, radar.server_now())["metadata"] == instrument.metadata
    assert radar.store.get_runtime(f"source:v1:metadata:{key}") is None
    assert radar.store.get_runtime(f"source:v1:quarantine:{rejected}") is None


async def test_rest_refresh_cannot_restore_scope_from_before_owner_change(radar, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def waiting_tickers(market):
        entered.set()
        await release.wait()

    now = __import__("time").monotonic()
    radar.metadata_at = {"spot": now, "linear": now}
    monkeypatch.setattr(radar, "refresh_tickers", waiting_tickers)
    before = radar.store.snapshot()
    refresh = asyncio.create_task(radar.refresh(before.settings))
    await asyncio.wait_for(entered.wait(), 1)
    changed = radar.store.update(before.revision, before.settings.changed(liquidity_floor_24h=2000000))
    release.set()
    await asyncio.wait_for(refresh, 2)
    assert not radar.streams and radar._scope_revision == changed.revision
    await radar.close()


def test_initial_bucket_windows_are_not_starved_by_an_ongoing_one_minute_gap_queue(radar):
    buckets = {(market, tf) for market in ("spot", "linear") for tf in TIMEFRAMES}
    streams = {f"{market}/BTCUSDT/{tf}" for market, tf in buckets}
    busy = {f"linear/GAP{i}USDT/1m" for i in range(40)}
    radar.streams = streams | busy | {"spot/HISTORYUSDT/1m"}
    for stream in sorted(busy):
        radar.request_recovery(stream, 0)
    for stream in sorted(streams):
        radar.request_recovery(stream, 10)
    radar.request_recovery("spot/HISTORYUSDT/1m", 20)
    seeded = []
    for _ in range(8):
        stream, (priority, _) = radar.next_recovery()
        radar._pending.pop(stream)
        bucket = radar.recovery_bucket(stream)
        seeded.append(bucket)
        assert priority != 20
        radar._recovered_buckets.add(bucket)
        radar._last_market = bucket[0]
    assert set(seeded) == buckets and len(set(seeded)) == 8
    assert len(radar._pending) == len(radar.streams) - 8
    assert radar.next_recovery()[1][0] == 0


def test_initial_recovery_workers_do_not_all_claim_the_same_missing_bucket(radar):
    radar.streams = {
        f"{market}/{symbol}/{tf}"
        for market in ("spot", "linear")
        for symbol in ("BTCUSDT", "ETHUSDT")
        for tf in TIMEFRAMES
    }
    for stream in sorted(radar.streams):
        radar.request_recovery(stream, 10)
    claimed = []
    for _ in range(4):
        stream, _ = radar.next_recovery()
        radar._pending.pop(stream)
        radar._working.add(stream)
        claimed.append(radar.recovery_bucket(stream))
    assert len(set(claimed)) == 4


def test_seed_requires_fresh_usable_baseline_not_just_a_successful_rest_response(radar):
    assert radar.recovery_window_usable("spot/BTCUSDT/1m")
    rows = history("1m")
    for row in rows:
        row[5] = row[6] = "0"
    candles = [Candle.parse(row, "1m", "rest", NOW, NOW) for row in rows]
    radar.sources.windows["spot/BTCUSDT/1m"] = {c.start: c for c in candles}
    assert not radar.recovery_window_usable("spot/BTCUSDT/1m")


@pytest.mark.asyncio
async def test_failed_initial_window_does_not_mark_bucket_recovered(radar):
    radar.streams = {"spot/BTCUSDT/1m"}
    radar.request_recovery("spot/BTCUSDT/1m", 10)
    radar.restore_current_window = Mock(return_value=False)
    radar.backfill = AsyncMock(side_effect=MarketError("fixture_failure"))
    task = asyncio.create_task(radar._worker())
    try:
        for _ in range(20):
            if radar.backfill.called:
                break
            await asyncio.sleep(0)
        assert radar.backfill.called and radar._recovered_buckets == set()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_native_interleaved_streams_duplicates_and_no_bootstrap_alert(radar):
    before = await radar.snapshot(OwnerSettings())
    assert len(before.quotes) == 8 and not any(q["live"] for q in before.quotes.values())
    for market in ("spot", "linear"):
        for tf in TIMEFRAMES:
            open_message = message(tf, confirm=False)
            open_message["ts"] = NOW + 30_000
            radar.accept_message(market, open_message, radar.streams)
            assert not radar.sources.live
    radar.accept_message("spot", message("1m"), radar.streams)
    radar.accept_message("linear", message("3m"), radar.streams)
    changes = radar.store.db.total_changes
    radar.accept_message("spot", message("1m"), radar.streams)
    assert radar.store.db.total_changes == changes
    result = await radar.snapshot(OwnerSettings())
    assert len(result.quotes) == 8
    assert result.quotes["linear/BTCUSDT/3m"]["market"] == "linear"
    assert result.quotes["spot/BTCUSDT/1m"]["freshness"] == "STALE"  # later exchange clock, not receipt time
    assert result.quotes["linear/BTCUSDT/3m"]["freshness"] == "FRESH"


@pytest.mark.parametrize("tf", ["1m", "3m"])
@pytest.mark.parametrize("radar", ["plain", "blocks"], indirect=True)
async def test_missing_close_is_recovered_before_the_next_ws_bar(radar, tf, monkeypatch):
    step = int(tf[:-1]) * 60_000
    stream = f"spot/BTCUSDT/{tf}"
    close = NOW + step
    ws = message(tf)
    raw = ws["data"][0]
    clock = close + 10_000
    monkeypatch.setattr(radar, "server_now", lambda: clock)
    radar.on_observation = Mock()
    radar.queue_missing_closes()
    assert stream not in radar._pending
    clock = close + 18_000
    radar.queue_missing_closes()
    assert stream in radar._pending
    radar.queue_missing_closes()
    assert radar._close_repairs[stream] == close

    radar._get = AsyncMock(
        return_value={
            "time": clock,
            "result": {
                "list": [[raw[f] for f in ("start", "open", "high", "low", "close", "volume", "turnover")]]
            },
        }
    )
    assert await radar.repair_missing_close(stream, close)
    radar._get.assert_awaited_once()
    assert radar._get.await_args.args[1]["start"] == NOW
    assert radar._get.await_args.args[1]["end"] == close - 1
    assert radar.sources.windows[stream][NOW].source == "rest"
    assert radar.confirmed_source_diagnostic(close + 30_001)["late_streams"] == 0 or all(
        item["stream"] != stream for item in radar.confirmed_source_diagnostic(close + 30_001)["samples"]
    )
    radar.on_observation.assert_not_called()
    assert stream not in radar.sources.live

    radar.accept_message("spot", ws, radar.streams)
    assert radar.sources.live[stream] == NOW
    assert radar.sources.windows[stream][NOW].source == "rest"
    assert radar.on_observation.call_args.args[-1] is True
    radar.on_observation.assert_called_once()
    radar.accept_message("spot", ws, radar.streams)
    radar.on_observation.assert_called_once()


@pytest.mark.parametrize("reason", ["stream_disconnected", "rest_recovery_failed"])
async def test_disconnected_close_is_recovered_once_the_new_socket_is_acknowledged(
    radar, monkeypatch, reason
):
    stream = "spot/BTCUSDT/5m"
    close = NOW + 300_000
    clock = close + 18_000
    monkeypatch.setattr(radar, "server_now", lambda: clock)
    ready = [False]
    radar._groups = {"spot:0": (stream,)}
    monkeypatch.setattr(radar, "_subscription_ready", lambda _name: ready[0])
    radar.sources.blocked[stream] = reason
    radar.on_observation = Mock()

    radar.queue_missing_closes()
    assert stream not in radar._pending
    ready[0] = True
    radar.queue_missing_closes()
    assert radar._pending[stream][0] == 0 and radar._close_repairs[stream] == close

    ws = message("5m")
    row = ws["data"][0]
    radar._get = AsyncMock(
        return_value={
            "time": clock,
            "result": {
                "list": [
                    [row[key] for key in ("start", "open", "high", "low", "close", "volume", "turnover")]
                ]
            },
        }
    )
    assert await radar.repair_missing_close(stream, close)
    radar._get.assert_awaited_once()
    assert stream not in radar.sources.blocked
    assert radar.sources.windows[stream][NOW].source == "rest"
    radar.on_observation.assert_not_called()

    radar.accept_message("spot", ws, radar.streams)
    radar.accept_message("spot", ws, radar.streams)
    radar.on_observation.assert_called_once()
    assert radar.on_observation.call_args.args[-1] is True


@pytest.mark.parametrize("queued", [False, True])
async def test_verified_current_websocket_window_clears_transient_rest_failure(radar, monkeypatch, queued):
    stream = "linear/BTCUSDT/15m"
    close = NOW + 15 * 60_000
    monkeypatch.setattr(radar, "server_now", lambda: close + 18_000)
    radar._groups = {"linear:0": (stream,)}
    readiness = [False]
    monkeypatch.setattr(radar, "_subscription_ready", lambda _name: readiness[0])
    radar.accept_message("linear", message("15m"), radar.streams)
    radar.sources.blocked[stream] = "rest_recovery_failed"
    radar._get = AsyncMock(side_effect=AssertionError("A current local window must not request REST"))
    radar.on_observation = Mock()
    assert not radar._pending
    assert not radar.restore_current_window(stream)
    readiness[0] = True

    if queued:
        assert await radar.repair_missing_close(stream, close)
    else:
        radar.queue_missing_closes()

    assert stream not in radar.sources.blocked
    assert radar.sources.windows[stream][NOW].source == "websocket"
    assert stream not in radar._pending
    radar.on_observation.assert_not_called()
    radar._get.assert_not_awaited()


@pytest.mark.parametrize("expired", [False, True])
async def test_verified_ws_receipt_clears_rest_failure_while_repair_is_in_flight(radar, monkeypatch, expired):
    stream = "linear/BTCUSDT/15m"
    step = 15 * 60_000
    close = NOW + step
    clock = close + 18_000
    monkeypatch.setattr(radar, "server_now", lambda: clock)
    radar._groups = {"linear:0": (stream,)}
    monkeypatch.setattr(radar, "_subscription_ready", lambda _name: True)
    radar.sources.blocked[stream] = "rest_recovery_failed"
    radar.queue_missing_closes()
    assert radar._close_repairs[stream] == close

    async def rest(*args):
        nonlocal clock
        radar.accept_message("linear", message("15m"), radar.streams)
        if expired:
            clock = close + step
        return {"time": clock, "result": {"list": []}}

    radar._get = AsyncMock(side_effect=rest)
    assert await radar.repair_missing_close(stream, close)
    assert (stream in radar.sources.blocked) is expired
    radar._get.assert_awaited_once()


async def test_current_close_with_a_real_window_hole_keeps_rest_recovery_required(radar, monkeypatch):
    stream = "linear/BTCUSDT/15m"
    close = NOW + 15 * 60_000
    monkeypatch.setattr(radar, "server_now", lambda: close + 18_000)
    radar._groups = {"linear:0": (stream,)}
    monkeypatch.setattr(radar, "_subscription_ready", lambda _name: True)
    radar.accept_message("linear", message("15m"), radar.streams)
    radar.sources.windows[stream].pop(NOW - 2 * 15 * 60_000)
    radar.sources.blocked[stream] = "rest_recovery_failed"
    assert not await radar.repair_missing_close(stream, close)
    radar.queue_missing_closes()
    assert radar.sources.blocked[stream] == "rest_recovery_failed"


def test_missing_close_repairs_share_a_bounded_queue_without_retry_fanout(radar, monkeypatch):
    original = radar.sources.windows["spot/BTCUSDT/1m"]
    streams = {f"spot/TEST{i}USDT/1m" for i in range(8)}
    radar.streams = streams
    for stream in streams:
        radar.sources.windows[stream] = dict(original)
    stale = sorted(streams)[0]
    radar.sources.windows[stale].pop(NOW - 60_000)
    already_due = sorted(streams)[1]
    radar.request_recovery(already_due, priority=-1)
    monkeypatch.setattr(radar, "server_now", lambda: NOW + 78_000)
    radar.queue_missing_closes()
    first = dict(radar._pending)
    assert len(radar._close_repairs) == ingestion.CLOSE_REPAIR_LIMIT
    assert stale not in first
    assert already_due not in radar._close_repairs and first[already_due][0] == -1
    radar.queue_missing_closes()
    assert radar._pending == first


async def test_missing_current_rest_does_not_consume_the_real_ws_alert(radar, infrastructure, monkeypatch):
    stream = "spot/BTCUSDT/1m"
    close = NOW + 60_000
    clock = close + 18_000
    monkeypatch.setattr(radar, "server_now", lambda: clock)
    Controller(infrastructure, radar.store, radar)
    saved = History(radar.store)
    radar.queue_missing_closes()
    row = message()["data"][0]
    radar._get = AsyncMock(
        return_value={
            "time": clock,
            "result": {
                "list": [[row[k] for k in ("start", "open", "high", "low", "close", "volume", "turnover")]]
            },
        }
    )
    assert await radar.repair_missing_close(stream, close)
    assert not saved.events() and not saved.items("pending:")
    radar.accept_message("spot", message(), radar.streams)
    assert saved.events() and all(event["live"] for event in saved.events())
    assert saved.items("pending:telegram:")
    count = len(saved.events())
    radar.accept_message("spot", message(), radar.streams)
    assert len(saved.events()) == count


async def test_missing_close_without_a_ws_receipt_enters_history_after_live_window(radar, monkeypatch):
    stream = "spot/BTCUSDT/1m"
    close = NOW + 60_000
    clock = close + 18_000
    monkeypatch.setattr(radar, "server_now", lambda: clock)
    radar.on_observation = Mock()
    radar.queue_missing_closes()
    row = message()["data"][0]
    radar._get = AsyncMock(
        return_value={
            "time": clock,
            "result": {
                "list": [[row[k] for k in ("start", "open", "high", "low", "close", "volume", "turnover")]]
            },
        }
    )
    assert await radar.repair_missing_close(stream, close)
    radar.on_observation.assert_not_called()
    clock = close + 60_001
    radar.queue_missing_closes()
    assert stream not in radar._close_repairs
    radar.on_observation.assert_called_once()
    assert radar.on_observation.call_args.args[-1] is False


async def test_missing_close_repair_yields_to_a_ws_receipt_during_rest(radar, monkeypatch):
    stream = "spot/BTCUSDT/1m"
    close = NOW + 60_000
    clock = close + 18_000
    monkeypatch.setattr(radar, "server_now", lambda: clock)
    radar.on_observation = Mock()
    radar.queue_missing_closes()

    async def rest(*args):
        radar.accept_message("spot", message(), radar.streams)
        return {"time": clock, "result": {"list": []}}

    radar._get = AsyncMock(side_effect=rest)
    assert await radar.repair_missing_close(stream, close)
    radar.on_observation.assert_called_once()
    assert radar.on_observation.call_args.args[-1] is True
    assert radar.sources.windows[stream][NOW].source == "websocket"


async def test_gap_priority_recovery_never_promotes_historical_to_live(radar):
    stream = "spot/BTCUSDT/1m"
    radar.request_recovery(stream, 10)
    radar.accept_message("spot", message(start=NOW + 60_000), radar.streams)
    assert radar.sources.blocked[stream] == "candle_gap"
    assert radar._pending[stream][0] == 0 and len(radar._pending) == 1
    assert stream not in (await radar.snapshot(OwnerSettings())).quotes
    rows = history()
    rows = [[int(row[0]) + 120_000, *row[1:]] for row in rows]
    radar._get = AsyncMock(return_value={"time": NOW + 120_000, "result": {"list": rows}})
    await radar.backfill(stream)
    assert stream not in radar.sources.blocked and stream not in radar.sources.live
    assert not (await radar.snapshot(OwnerSettings())).quotes[stream]["live"]
    assert radar._get.call_args.args[1]["limit"] == 258


async def test_invalid_end_conflict_and_old_frame_are_not_live(radar):
    stream = "linear/BTCUSDT/1m"
    radar.accept_message("linear", message(end=NOW), radar.streams)
    assert radar.sources.blocked[stream] == "candle_end_mismatch"
    assert not radar.sources.live
    radar.sources.blocked.clear()
    old = message(start=NOW - 180_000)
    old["ts"] = NOW
    radar.accept_message("linear", old, radar.streams)
    assert radar.sources.blocked[stream] == "conflicting_closed_candle"
    assert not radar.sources.live


async def test_recovery_open_candle_and_invalid_response(radar):
    stream = "linear/BTCUSDT/1m"
    rows = [[NOW, "1", "999", "1", "999", "1", "99999"], *history()]
    radar._get = AsyncMock(return_value={"time": NOW, "result": {"list": rows}})
    await radar.backfill(stream)
    assert max(radar.sources.windows[stream]) == NOW - 60_000
    radar._get = AsyncMock(return_value={"time": NOW, "result": {"list": [["bad"]]}})
    with pytest.raises(MarketError, match="invalid_recovery_history"):
        await radar.backfill(stream)


def test_wide_subscription_shards_preserve_every_tf_and_spot_batch_limits():
    streams = [f"spot/C{i}USDT/{tf}" for i in range(1000) for tf in TIMEFRAMES]
    groups = shards(streams)
    assert len(groups) > 1
    assert all(len(group) <= 100 for group in groups)
    assert sum(map(len, groups)) == len(streams)
    assert set(s for g in groups for s in g) == set(streams)
    assert all(len(json.dumps([topic(s) for s in group])) <= 20_000 for group in groups)


def test_small_universe_changes_keep_full_shards_and_consolidate_only_sparse_groups():
    streams = {f"spot/C{i:03d}USDT/{tf}" for i in range(100) for tf in TIMEFRAMES}
    original = ingestion._subscription_groups("spot", streams, {})
    before = dict(original)
    added = {f"spot/AAUSDT/{tf}" for tf in TIMEFRAMES}
    expanded = ingestion._subscription_groups("spot", streams | added, original)
    assert original == before and all(expanded[name] == group for name, group in original.items())
    assert len(expanded) == 5
    removed = {f"spot/C000USDT/{tf}" for tf in TIMEFRAMES}
    desired = (streams | added) - removed
    compacted = ingestion._subscription_groups("spot", desired, expanded)
    changed = {
        name for name in expanded.keys() | compacted.keys() if expanded.get(name) != compacted.get(name)
    }
    assert len(changed) == 2 and len(compacted) == len(shards(list(desired))) == 4
    assert {s for group in compacted.values() for s in group} == desired
    assert sum(map(len, compacted.values())) == len(desired)
    assert ingestion._subscription_groups("spot", desired, compacted) == compacted


def test_subscription_churn_keeps_exact_coverage_market_isolation_and_original_byte_bounds():
    previous = {}
    for market in ("spot", "linear"):
        universe = [f"{market}/{'X' * 600}{i:03d}USDT/{tf}" for i in range(28) for tf in TIMEFRAMES]
        for desired in (
            set(universe),
            set(universe[3:]),
            set(universe[20:]),
            set(universe[::3]),
            set(universe),
            set(),
        ):
            groups = ingestion._subscription_groups(market, desired, previous)
            assert {s for group in groups.values() for s in group} == desired
            assert sum(map(len, groups.values())) == len(desired)
            assert len(groups) <= len(shards(list(desired)))
            assert all(group and len(group) <= 100 for group in groups.values())
            assert all(len(json.dumps([topic(s) for s in group])) <= 20_000 for group in groups.values())
            assert all(name.startswith(market + ":") for name in groups)
            other = {name: group for name, group in previous.items() if not name.startswith(market + ":")}
            previous = other | groups


async def test_universe_prepend_retires_only_partial_socket_and_preserves_other_markets(radar):
    for i in range(100):
        item, _ = classify("spot", metadata(f"C{i:03d}USDT"))
        assert item is not None
        radar.instruments[item.key] = item
        radar.tickers[item.key] = {"turnover24h": "1000000", "lastPrice": "106"}

    async def hold(*args):
        await asyncio.Event().wait()

    radar._session = AsyncMock(side_effect=hold)
    try:
        await radar.reconcile(OwnerSettings())
        await asyncio.sleep(0)
        before = dict(radar._sessions)
        assert set(before) == {"spot:0", "spot:1", "spot:2", "linear:0"}
        item, _ = classify("spot", metadata("AAUSDT"))
        assert item is not None
        radar.instruments[item.key] = item
        radar.tickers[item.key] = {"turnover24h": "1000000", "lastPrice": "106"}
        await radar.reconcile(OwnerSettings())
        assert radar._sessions["spot:2"] is not before["spot:2"] and before["spot:2"].cancelled()
        assert all(
            radar._sessions[name] is before[name] and not before[name].cancelled()
            for name in before
            if name != "spot:2"
        )
        assert {s for s in radar.streams if s.startswith("spot/AAUSDT/")} == {
            "spot/AAUSDT/5m",
            "spot/AAUSDT/15m",
        }
        assert len(radar._pending) <= len(radar.streams)
        await radar.reconcile(OwnerSettings(liquidity_floor_24h=2000000))
        assert not radar._sessions and not radar.streams and not radar._pending
    finally:
        await radar.close()


class Socket:
    def __init__(self, rejected=False):
        self.messages = asyncio.Queue()
        self.sent = []
        self.rejected = rejected
        self.closed = False

    async def send(self, raw):
        payload = json.loads(raw)
        self.sent.append(payload)
        if payload["op"] == "subscribe":
            await self.messages.put(
                json.dumps({"op": "subscribe", "req_id": payload["req_id"], "success": not self.rejected})
            )

    async def recv(self):
        return await self.messages.get()

    async def close(self):
        self.closed = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        self.closed = True


@pytest.mark.parametrize("rejected", [False, True])
async def test_planned_rotation_keeps_active_topics_until_replacement_ack(store, monkeypatch, rejected):
    radar = BybitRadar(store)
    btc, _ = classify("spot", metadata(symbol="BTCUSDT"))
    link, _ = classify("spot", metadata(symbol="LINKUSDT"))
    radar.instruments[btc.key] = btc
    radar.tickers[btc.key] = {"turnover24h": "2000000", "lastPrice": "100"}
    mark = ingestion.time.monotonic()
    radar.metadata_at = {"spot": mark, "linear": mark}
    radar.tickers_at = {"spot": mark, "linear": mark}
    monkeypatch.setattr(radar, "server_now", lambda: NOW + 12_000)
    wall_ms = [NOW + 12_000]
    monkeypatch.setattr(ingestion.time, "time", lambda: wall_ms[0] / 1_000)
    radar._started = True
    subscribed = asyncio.Event()
    release = asyncio.Event()
    old = Socket()

    class SlowAck(Socket):
        async def send(self, raw):
            payload = json.loads(raw)
            if payload["op"] == "subscribe":
                subscribed.set()
                await release.wait()
            await super().send(raw)

    standby = SlowAck(rejected=rejected)
    sockets = iter((old, standby))
    radar.connector = lambda *args, **kwargs: next(sockets)
    transition = None
    try:
        await radar.reconcile(store.snapshot().settings)
        await wait_condition(lambda: radar._subscription_ready("spot:0"))
        active = set(radar.streams)
        previous_task = radar._sessions["spot:0"]
        radar.instruments[link.key] = link
        radar.tickers[link.key] = {"turnover24h": "2000000", "lastPrice": "100"}
        transition = asyncio.create_task(radar.reconcile(store.snapshot().settings))
        await asyncio.wait_for(subscribed.wait(), 1)
        assert radar.scope_synced()
        assert radar.streams == active and radar._sessions["spot:0"] is previous_task
        assert radar.connections["spot:0"]["acknowledged"] == len(active)
        assert not old.closed
        wall_ms[0] += 500
        release.set()
        await asyncio.wait_for(transition, 1)
        assert radar.scope_synced()
        if rejected:
            assert radar.streams == active and radar._sessions["spot:0"] is previous_task
            assert not old.closed and standby.closed
            assert radar.connections["spot:0"]["last_received_ms"] == NOW + 12_000
        else:
            assert radar._sessions["spot:0"] is not previous_task
            assert radar.connections["spot:0"]["acknowledged"] == len(radar.streams)
            assert radar.connections["spot:0"]["last_received_ms"] == wall_ms[0]
            assert "spot/LINKUSDT/5m" in radar.streams
            await wait_condition(lambda: old.closed)
    finally:
        if transition is not None and not transition.done():
            transition.cancel()
            await asyncio.gather(transition, return_exceptions=True)
        await radar.close()


@pytest.mark.parametrize("short_history", [False, True])
async def test_fast_reactivation_subscribes_before_rest_and_preserves_live_confirmation(
    store, monkeypatch, short_history
):
    from cryptowatcher.market_storage import enable
    from cryptowatcher.sources import Sources

    enable(store.db)
    store.bounded = True
    store.clock_ms = lambda: NOW
    radar = BybitRadar(store, connector=lambda *args, **kwargs: Socket())
    radar._started = True
    market, symbol = "linear", "LITUSDT"
    key = f"{market}/{symbol}"
    instrument, _ = classify(market, metadata(symbol=symbol, market=market))
    radar.instruments[key] = instrument
    radar.tickers[key] = {"turnover24h": "2000000", "lastPrice": "100"}
    mark = ingestion.time.monotonic()
    radar.metadata_at = radar.tickers_at = {market: mark}
    monkeypatch.setattr(radar, "server_now", lambda: NOW + 12_000)
    followed = set()
    radar.followed_instruments = lambda: followed
    for tf in ("1m",) if short_history else ("1m", "3m"):
        rows = [[row[0] - 5 * 3_600_000, *row[1:]] for row in history(tf, 77)]
        Sources(store).put(
            f"{key}/{tf}", [Candle.parse(row, tf, "rest", NOW, NOW) for row in rows], recovery=True
        )
    previous_gap = dict(state="PENDING", start=NOW - 28_800_000, end=NOW - 27_000_000)
    store.put_runtime(f"source:v1:gap:{key}/1m", previous_gap)
    settings = store.snapshot().settings
    radar.on_observation = Mock()
    try:
        await radar.reconcile(settings)
        await wait_condition(lambda: radar._subscription_ready("linear:0"))
        old_streams = set(radar.streams)
        old_task = radar._sessions["linear:0"]
        radar._pending.clear()
        followed.add(key)
        radar._get = AsyncMock(side_effect=MarketError("temporary_fixture_failure"))
        await radar.reconcile(settings)
        radar._get.assert_not_awaited()
        fast = {f"{key}/1m", f"{key}/3m"}
        assert radar.scope_synced() and not radar._scope_deferred
        assert radar.streams == old_streams | fast
        assert radar._sessions["linear:0"] is old_task
        assert radar._subscription_ready("linear:auto:0")
        assert {stream: v[0] for stream, v in radar._pending.items()} == dict.fromkeys(fast, 0)
        with pytest.raises(MarketError, match="temporary_fixture_failure"):
            await radar.backfill(f"{key}/1m")
        assert radar._sessions["linear:0"] is old_task and radar._subscription_ready("linear:auto:0")

        async def rest(path, params):
            assert radar.streams == old_streams | fast
            assert radar._sessions["linear:0"] is old_task
            count = 3 if short_history and params["interval"] == "3" else params["limit"]
            return {"time": NOW + 12_000, "result": {"list": history(params["interval"] + "m", count)}}

        radar._get = AsyncMock(side_effect=rest)
        await radar.backfill(f"{key}/1m")
        await radar.backfill(f"{key}/3m")
        assert radar._get.await_count == 2
        assert [call.args[1]["limit"] for call in radar._get.await_args_list] == [
            258,
            24 if short_history else 258,
        ]
        assert radar.scope_synced() and not radar._scope_deferred
        assert radar._sessions["linear:0"] is old_task
        assert radar.streams == old_streams | {f"{key}/1m", f"{key}/3m"}
        assert all(
            max(radar.sources.windows[f"{key}/{tf}"]) == NOW - int(tf[:-1]) * 60_000 for tf in ("1m", "3m")
        )
        assert not radar.sources.blocked and not radar.sources.live
        assert radar._history[f"{key}/1m"]["state"] == "PENDING"
        assert {stream: v[0] for stream, v in radar._pending.items()} == dict.fromkeys(fast, 0)
        radar.on_observation.assert_not_called()

        start, open_, high, low, close, volume, turnover = history("3m")[0]
        ws = message(
            "3m",
            symbol,
            start=start,
            open=open_,
            high=high,
            low=low,
            close=close,
            volume=volume,
            turnover=turnover,
        )
        radar.accept_message(market, ws, radar.streams)
        radar.accept_message(market, ws, radar.streams)
        radar.on_observation.assert_called_once()
        assert radar.on_observation.call_args.args[-1] is True
        if short_history:
            assert len(radar.on_observation.call_args.args[1]) == 3
            assert radar._pending[f"{key}/3m"][0] == 0
    finally:
        await radar.close()


def test_rotation_batches_keep_both_owners_of_a_moved_topic():
    old = {"linear:0": ("A",), "linear:1": ("B",), "spot:0": ("C",), "spot:auto:0": ("D",)}
    new = {"linear:0": ("A", "B"), "spot:0": ("E",), "spot:auto:0": ("F",)}
    assert ingestion._rotation_batch(old, new, set(old)) == {"linear:0", "linear:1"}
    assert ingestion._rotation_batch(old, new, {"spot:0", "spot:auto:0"}) == {"spot:0", "spot:auto:0"}


async def test_simultaneous_market_and_fast_scope_changes_are_applied_in_bounded_batches(store, monkeypatch):
    radar = BybitRadar(store, connector=lambda *args, **kwargs: Socket())
    radar._started = True
    followed = {"linear/LITUSDT", "spot/LITUSDT"}
    radar.followed_instruments = lambda: followed
    mark = ingestion.time.monotonic()
    radar.metadata_at = radar.tickers_at = {"spot": mark, "linear": mark}
    monkeypatch.setattr(radar, "server_now", lambda: NOW + 12_000)
    for market, symbol in (("spot", "LITUSDT"), ("linear", "LITUSDT"), ("linear", "RUNEUSDT")):
        instrument, _ = classify(market, metadata(symbol=symbol, market=market))
        radar.instruments[instrument.key] = instrument
        radar.tickers[instrument.key] = {"turnover24h": "2000000", "lastPrice": "100"}
    settings = store.snapshot().settings
    try:
        await radar.reconcile(settings)
        await wait_condition(lambda: all(radar._subscription_ready(name) for name in radar._groups))
        before = dict(radar._sessions)
        assert "spot/LITUSDT/3m" in radar.streams
        assert "linear/LITUSDT/3m" in radar.streams
        followed.clear()
        radar.tickers["linear/RUNEUSDT"]["turnover24h"] = "1"

        await radar.reconcile(settings)
        assert radar._scope_deferred
        assert radar.scope_synced()
        assert "spot/LITUSDT/3m" in radar.streams
        assert "linear/LITUSDT/3m" in radar.streams
        assert "linear/RUNEUSDT/5m" not in radar.streams
        assert radar._sessions["linear:0"] is not before["linear:0"]
        assert radar._sessions["spot:auto:0"] is before["spot:auto:0"]
        assert all(radar._subscription_ready(name) for name in radar._groups)
        await wait_condition(lambda: not radar._retiring_sessions)

        await radar.reconcile(settings)
        assert radar.scope_synced() and not radar._scope_deferred
        assert {"spot/LITUSDT/3m", "linear/LITUSDT/3m"}.isdisjoint(radar.streams)
        assert {"linear/LITUSDT/5m", "spot/LITUSDT/15m"} <= radar.streams
        assert radar._sessions["spot:0"] is before["spot:0"]
        assert all(radar._subscription_ready(name) for name in radar._groups)
    finally:
        await radar.close()


async def test_linked_scope_rotation_keeps_existing_topic_owners_when_three_sockets_would_move(
    store, monkeypatch
):
    initial_groups = {
        "spot:0": ("spot/AUSDT/5m", "spot/BUSDT/1m"),
        "spot:1": ("spot/CUSDT/1m", "spot/FUSDT/5m"),
        "spot:auto:0": ("spot/DUSDT/1m", "spot/EUSDT/3m"),
    }
    desired_groups = {
        "spot:0": ("spot/AUSDT/5m",),
        "spot:1": ("spot/BUSDT/1m", "spot/FUSDT/5m", "spot/GUSDT/5m"),
        "spot:auto:0": ("spot/CUSDT/1m", "spot/DUSDT/1m"),
    }
    groups = initial_groups
    radar = BybitRadar(store, connector=lambda *args, **kwargs: Socket())
    radar._started = True
    for allocation in (initial_groups, desired_groups):
        for group in allocation.values():
            for stream in group:
                radar.tickers[stream.rsplit("/", 1)[0]] = {"turnover24h": "2000000", "lastPrice": "100"}

    def layers(*_):
        return set(groups["spot:0"] + groups["spot:1"]), set(groups["spot:auto:0"])

    original_packing = ingestion._subscription_groups

    def packing(label, streams, previous, **options):
        if not options.get("compact", True):
            return original_packing(label, streams, previous, **options)
        return {name: group for name, group in groups.items() if name.rsplit(":", 1)[0] == label}

    monkeypatch.setattr(radar, "_scope_layers", layers)
    monkeypatch.setattr(ingestion, "_subscription_groups", packing)
    monkeypatch.setattr(radar, "server_now", lambda: NOW + 12_000)
    settings = store.snapshot().settings
    try:
        await radar.reconcile(settings)
        await wait_condition(lambda: all(radar._subscription_ready(name) for name in initial_groups))
        before = dict(radar._sessions)
        groups = desired_groups

        await radar.reconcile(settings)
        assert radar.scope_synced() and all(radar._subscription_ready(name) for name in radar._groups)
        assert sum(radar._sessions.get(name) is old for name, old in before.items()) >= 1
        assert radar.streams == {stream for group in desired_groups.values() for stream in group}
        assert "spot/BUSDT/1m" in radar._groups["spot:0"]
        assert "spot/CUSDT/1m" in radar._groups["spot:1"]
        assert sum(len(group) for group in radar._groups.values()) == len(radar.streams)
    finally:
        await radar.close()


async def test_retired_socket_does_not_block_the_replacement_owner(store):
    class RetiringSocket(Socket):
        async def recv(self):
            raw = await super().recv()
            if raw == "fixture disconnect":
                raise ConnectionError("fixture disconnect after ownership changed")
            return raw

    old = RetiringSocket()
    radar = BybitRadar(store, connector=lambda *args, **kwargs: old)
    instrument, _ = classify("spot", metadata(symbol="BTCUSDT"))
    radar.instruments[instrument.key] = instrument
    radar.tickers[instrument.key] = {"turnover24h": "2000000", "lastPrice": "100"}
    try:
        await radar.reconcile(store.snapshot().settings)
        await wait_condition(lambda: radar._subscription_ready("spot:0"))
        task = radar._sessions["spot:0"]
        retiring = radar.connections["spot:0"]
        radar.connections["spot:0"] = dict(retiring)
        await old.messages.put("fixture disconnect")
        await wait_condition(lambda: task.done() or retiring["state"] == "RECONNECTING")
        assert task.done()
        assert not radar.sources.blocked
        assert radar.connections["spot:0"]["state"] == "CONNECTED"
    finally:
        await radar.close()


async def test_planned_scope_repairs_the_existing_socket_before_applying_new_topics(store, monkeypatch):
    radar = BybitRadar(store, connector=lambda *args, **kwargs: Socket())
    radar._started = True
    tick_at = ingestion.time.monotonic()
    radar.metadata_at = radar.tickers_at = {"spot": tick_at, "linear": tick_at}
    monkeypatch.setattr(radar, "server_now", lambda: NOW + 12_000)
    for market, symbol in (("spot", "BTCUSDT"), ("linear", "BTCUSDT")):
        item, _ = classify(market, metadata(symbol=symbol, market=market))
        radar.instruments[item.key] = item
        radar.tickers[item.key] = {"turnover24h": "2000000", "lastPrice": "100"}
    settings = store.snapshot().settings
    try:
        await radar.reconcile(settings)
        await wait_condition(lambda: all(radar._subscription_ready(name) for name in radar._groups))
        current = set(radar.streams)
        unaffected = radar._sessions["linear:0"]
        failed = radar._sessions["spot:0"]
        failed.cancel()
        await asyncio.gather(failed, return_exceptions=True)

        link, _ = classify("spot", metadata(symbol="LINKUSDT"))
        radar.instruments[link.key] = link
        radar.tickers[link.key] = {"turnover24h": "2000000", "lastPrice": "100"}
        await radar.reconcile(settings)
        await wait_condition(lambda: all(radar._subscription_ready(name) for name in radar._groups))
        assert radar.scope_synced() and radar._scope_deferred
        assert radar.streams == current
        assert radar._sessions["spot:0"] is not failed
        assert radar._sessions["linear:0"] is unaffected

        await radar.reconcile(settings)
        assert radar.scope_synced() and not radar._scope_deferred
        assert "spot/LINKUSDT/5m" in radar.streams
        assert radar._sessions["linear:0"] is unaffected
    finally:
        await radar.close()


async def wait_condition(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_global_signal_promotes_fast_subscription_and_delivers_without_agent(store, infrastructure):
    radar = BybitRadar(store)
    clock = NOW
    radar.server_now = lambda: clock
    sockets = []

    def connector(url, **options):
        socket = Socket()
        sockets.append((url.rsplit("/", 1)[-1], socket))
        return socket

    async def rest(path, params):
        assert path == "/v5/market/kline"
        tf = params["interval"] + "m"
        step = int(params["interval"]) * 60_000
        end = clock // step * step
        rows = history(tf, count=params["limit"])
        for row in rows:
            row[0] += end - NOW
        return {"time": clock, "result": {"list": rows}}

    def socket_for(market, topic_name):
        return next(
            socket
            for name, socket in sockets
            if name == market and any(topic_name in request.get("args", []) for request in socket.sent)
        )

    radar.connector = connector
    radar._get = rest
    for market in ("spot", "linear"):
        instrument, _ = classify(market, metadata("LINKUSDT", market))
        assert instrument is not None
        radar.instruments[instrument.key] = instrument
        radar.tickers[instrument.key] = {"turnover24h": "2000000", "lastPrice": "106"}
    controller = Controller(infrastructure, store, radar)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=8)))
    context = SimpleNamespace(bot=bot)
    recovery = asyncio.create_task(radar._worker())
    try:
        settings = store.snapshot().settings
        await radar.reconcile(settings)
        assert len(radar.streams) == 4
        await wait_condition(lambda: radar.scope_synced() and not radar._pending and not radar._working)
        assert not controller.history.items("pending:telegram:")
        base_socket = socket_for("spot", "kline.5.LINKUSDT")
        clock += 300_000
        broad = message("5m", symbol="LINKUSDT", close="115", high="116")
        await base_socket.messages.put(json.dumps(broad))
        await wait_condition(lambda: bool(controller.history.items("pending:telegram:")))
        clock += 2_001
        await controller.deliver(context)
        bot.send_message.assert_awaited_once()
        assert "LINKUSDT" in bot.send_message.call_args.args[1]
        assert not controller.history.items("pending:telegram:")

        assert not controller.history.items("outcome-job:")
        clock += 20_000  # Allow the confirmed broad signal into automatic selection.
        await radar.reconcile(settings)
        await wait_condition(lambda: radar.scope_synced() and not radar._pending and not radar._working)
        assert not base_socket.closed
        assert not controller.history.items("pending:telegram:")
        fast_socket = socket_for("spot", "kline.1.LINKUSDT")
        assert fast_socket is not base_socket
        clock = NOW + 360_000
        fast = message("1m", symbol="LINKUSDT", start=NOW + 300_000, close="125", high="126")
        await fast_socket.messages.put(json.dumps(fast))
        await wait_condition(lambda: bool(controller.history.items("pending:telegram:")))
        clock += 2_001
        await controller.deliver(context)
        assert bot.send_message.await_count == 2
        assert not controller.history.items("pending:telegram:")
        assert not controller.history.items("agent:intent:")
    finally:
        recovery.cancel()
        await asyncio.gather(recovery, return_exceptions=True)
        await radar.close()


async def test_live_read_ahead_prioritizes_watchlist_and_followed_frames_in_market_order(radar, monkeypatch):
    before = radar.store.snapshot()
    radar.store.update(before.revision, before.settings.changed(watchlist=("spot/LINKUSDT",)))
    radar.followed_instruments = lambda: {"spot/ETHUSDT", "linear/SOLUSDT"}
    radar.connections["spot:0"] = {}
    frames = [
        message("5m", symbol="SOLUSDT"),
        message("5m", symbol="LINKUSDT"),
        message("5m", symbol="ETHUSDT"),
        message("5m", symbol="LINKUSDT", start=NOW + 300_000),
        message("5m", symbol="BTCUSDT"),
        message("1m", symbol="ETHUSDT"),
        message("1m", symbol="LINKUSDT"),
        message("1m", symbol="ETHUSDT", start=NOW + 60_000),
    ]
    socket = SimpleNamespace(
        recv=AsyncMock(side_effect=[*(json.dumps(frame) for frame in frames), OSError("closed")])
    )
    accepted = []
    monkeypatch.setattr(
        radar, "accept_message", lambda market, frame, allowed, *, received_ms: accepted.append(frame)
    )
    with pytest.raises(OSError, match="closed"):
        await radar._receive_messages(socket, "spot:0", "spot", set())
    assert accepted == [frames[i] for i in (5, 7, 1, 2, 3, 6, 0, 4)]
    assert radar.connections["spot:0"]["last_received_ms"] > 0


async def test_acknowledged_resubscribe_after_rejection_and_bounded_batches(radar):
    sockets = []

    def connector(url, **options):
        assert url == "wss://stream.bybit.com/v5/public/spot"
        assert options["max_queue"] == 16 and options["ping_interval"] is None
        socket = Socket(rejected=not sockets)
        sockets.append(socket)
        return socket

    radar.connector = connector
    streams = [f"spot/C{i}USDT/1m" for i in range(21)]
    radar.streams.update(streams)
    task = asyncio.create_task(radar._session("spot:0", "spot", streams))
    try:
        await wait_condition(lambda: radar.connections.get("spot:0", {}).get("state") == "CONNECTED")
        assert len(sockets) == 2 and sockets[0].closed
        assert radar.connections["spot:0"]["acknowledged"] == 21
        assert [len(p["args"]) for p in sockets[1].sent if p["op"] == "subscribe"] == [10, 10, 1]
        assert len(radar._pending) <= len(radar.streams)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await radar.close()
    assert sockets[1].closed


@pytest.mark.parametrize("delayed", [False, True])
async def test_all_subscription_ack_precede_candle_work_and_receipt_survives(radar, monkeypatch, delayed):
    streams = [f"spot/C{i}USDT/1m" for i in range(21)]
    radar.streams.update(streams)
    receipt = NOW + 60_007
    monkeypatch.setattr(ingestion.time, "time", lambda: receipt / 1000)

    class BeforeAck(Socket):
        async def send(self, raw):
            payload = json.loads(raw)
            if payload["op"] == "subscribe":
                for candle_topic in payload["args"]:
                    symbol = candle_topic.rsplit(".", 1)[1]
                    await self.messages.put(json.dumps(message(symbol=symbol)))
                if delayed and payload["req_id"] == "cw20":
                    radar.observe_clock(NOW + 4 * 60_000)
            await super().send(raw)

    socket = BeforeAck()
    radar.connector = lambda *args, **kwargs: socket
    original = radar.accept_message
    seen = []

    def observe(market, payload, allowed, **kwargs):
        assert radar.connections["spot:0"]["acknowledged"] == len(streams)
        assert radar.connections["spot:0"]["state"] == "CONNECTED"
        original(market, payload, allowed, **kwargs)
        seen.append(payload)

    monkeypatch.setattr(radar, "accept_message", observe)
    task = asyncio.create_task(radar._session("spot:0", "spot", streams))
    try:
        await wait_condition(lambda: len(seen) == len(streams))
        for stream in streams:
            assert radar.sources.windows[stream][NOW].received_ms == receipt
            assert (stream in radar.sources.live) is not delayed
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await radar.close()


@pytest.mark.parametrize("bound", ["messages", "bytes"])
async def test_subscription_buffer_overflow_blocks_signal_and_requests_recovery(radar, monkeypatch, bound):
    if bound == "messages":
        monkeypatch.setattr(ingestion, "SUBSCRIPTION_BUFFER_MESSAGES", 1)
    else:
        monkeypatch.setattr(ingestion, "SUBSCRIPTION_BUFFER_BYTES", 1)
    stream = "spot/BTCUSDT/1m"

    class FloodBeforeAck(Socket):
        async def send(self, raw):
            if json.loads(raw)["op"] == "subscribe":
                for _ in range(3):
                    await self.messages.put(json.dumps(message()))
            await super().send(raw)

    socket = FloodBeforeAck()
    radar.connector = lambda *args, **kwargs: socket
    radar.on_observation = Mock()
    task = asyncio.create_task(radar._session("spot:0", "spot", [stream]))
    try:
        await wait_condition(lambda: radar.connections.get("spot:0", {}).get("state") == "CONNECTED")
        assert radar.connections["spot:0"]["acknowledged"] == 1
        assert radar.connections["spot:0"]["buffer_overflows"] >= 2
        assert radar.sources.blocked[stream] == "subscription_buffer_overflow"
        assert radar._pending[stream][0] == 0
        radar.on_observation.assert_not_called()
        radar._get = AsyncMock(return_value={"time": NOW, "result": {"list": history()}})
        await radar.backfill(stream)
        assert stream not in radar.sources.blocked and stream not in radar.sources.live
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await radar.close()


async def test_rejected_subscription_discards_buffer_before_any_candle_write(radar):
    class RejectWithData(Socket):
        async def send(self, raw):
            if json.loads(raw)["op"] == "subscribe":
                await self.messages.put(json.dumps(message()))
            await super().send(raw)

    socket = RejectWithData(rejected=True)
    radar.connector = lambda *args, **kwargs: socket
    stream = "spot/BTCUSDT/1m"
    before = {k: v.row() for k, v in radar.sources.windows[stream].items()}
    task = asyncio.create_task(radar._session("spot:0", "spot", [stream]))
    try:
        await wait_condition(lambda: radar.connections.get("spot:0", {}).get("state") == "RECONNECTING")
        assert radar.connections["spot:0"]["acknowledged"] == 0
        assert {k: v.row() for k, v in radar.sources.windows[stream].items()} == before
        assert atomic_source_value(radar.store, stream, NOW) is None
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await radar.close()


async def test_continuous_open_updates_cannot_extend_subscription_deadline(radar, monkeypatch):
    clock = iter(range(10000))
    monkeypatch.setattr(
        ingestion, "time", SimpleNamespace(monotonic=lambda: next(clock), time=lambda: NOW / 1000)
    )

    class NoAcknowledgement(Socket):
        async def send(self, raw):
            if json.loads(raw)["op"] == "subscribe":
                for _ in range(100):
                    await self.messages.put(json.dumps(message(confirm=False)))

    socket = NoAcknowledgement()
    radar.connector = lambda *args, **kwargs: socket
    task = asyncio.create_task(radar._session("spot:0", "spot", ["spot/BTCUSDT/1m"]))
    try:
        await wait_condition(lambda: radar.connections.get("spot:0", {}).get("state") == "RECONNECTING")
        assert radar.connections["spot:0"]["reason"] == "TimeoutError"
        assert radar.connections["spot:0"]["phase"] == "SUBSCRIBE_ACK"
        assert radar.connections["spot:0"]["acknowledged"] == 0
        assert socket.messages.qsize() > 50  # timeout despite recv being continuously ready
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await radar.close()


async def test_cancel_at_subscription_ack_completion_is_not_lost(radar):
    class CancellingAck(Socket):
        async def recv(self):
            raw = await super().recv()
            asyncio.get_running_loop().call_soon(task.cancel)
            return raw

    socket = CancellingAck()
    radar.connector = lambda *args, **kwargs: socket
    task = asyncio.create_task(radar._session("spot:0", "spot", ["spot/BTCUSDT/1m"]))
    try:
        done, pending = await asyncio.wait({task}, timeout=0.5)
        assert done == {task} and not pending and task.cancelled()
        assert socket.closed
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await radar.close()


@pytest.mark.parametrize("first_market", ["spot", "linear"])
@pytest.mark.parametrize("existing_scope_change", [False, True])
async def test_second_market_does_not_use_live_rotation_to_start_its_first_scope(
    store, monkeypatch, first_market, existing_scope_change
):
    from cryptowatcher.market_storage import enable

    enable(store.db)
    store.bounded = True
    radar = BybitRadar(store, connector=lambda *args, **kwargs: Socket())
    radar._started = True
    monkeypatch.setattr(radar, "server_now", lambda: NOW + 31_000)
    settings = store.snapshot().settings
    second = "linear" if first_market == "spot" else "spot"

    def discover_market(market, symbols):
        for name in symbols:
            instrument, _ = classify(market, metadata(symbol=name, market=market))
            assert instrument is not None
            radar.instruments[instrument.key] = instrument
            radar.tickers[instrument.key] = {"turnover24h": "2000000", "lastPrice": "100"}
        radar.metadata_at[market] = radar.tickers_at[market] = ingestion.time.monotonic()

    try:
        discover_market(first_market, ["EXAMPLEUSDT"])
        await radar.reconcile(settings)
        name = f"{first_market}:0"
        await wait_condition(lambda: radar._subscription_ready(name))
        original = radar._sessions[name]
        original_streams = set(radar.streams)
        radar._get = AsyncMock(side_effect=MarketError("fixture_should_use_the_normal_recovery_workers"))
        if existing_scope_change:
            discover_market(first_market, ["EXISTINGCHANGEUSDT"])
        symbols = [f"DEFER{i}USDT" for i in range(55)]
        discover_market(second, symbols)
        expected = {f"{second}/{symbol}/{tf}" for symbol in symbols for tf in ("5m", "15m")}
        await radar.reconcile(settings)
        assert radar._sessions[name] is original and not original.done()
        assert radar.streams == original_streams | expected
        assert expected <= radar._pending.keys()
        radar._get.assert_not_awaited()
        assert radar._scope_deferred is existing_scope_change
        await wait_condition(lambda: all(radar._subscription_ready(group) for group in radar._groups))
        if existing_scope_change:
            await radar.reconcile(settings)
            assert radar._scope_deferred
            assert radar._sessions[name] is original and radar.streams == original_streams | expected
    finally:
        await radar.close()


async def test_wide_linear_shards_ack_independently_before_closed_candle_work(radar, monkeypatch):
    streams = [f"linear/C{i}USDT/{tf}" for i in range(90) for tf in TIMEFRAMES]
    radar.streams = set(streams)
    sockets = []

    class InitialBurst(Socket):
        async def send(self, raw):
            payload = json.loads(raw)
            if payload["op"] == "subscribe":
                for value in payload["args"]:
                    _, interval, symbol = value.split(".")
                    await self.messages.put(json.dumps(message(interval + "m", symbol)))
            await super().send(raw)

    def connector(*args, **kwargs):
        socket = InitialBurst()
        sockets.append(socket)
        return socket

    seen = []

    def accept(market, payload, allowed, **kwargs):
        name = names[next(s for s in allowed)]
        assert radar.connections[name]["acknowledged"] == len(allowed)
        seen.append(payload["topic"])

    groups = shards(streams)
    names = {s: f"linear:{i}" for i, group in enumerate(groups) for s in group}
    monkeypatch.setattr(radar, "accept_message", accept)
    radar.connector = connector
    tasks = [
        asyncio.create_task(radar._session(f"linear:{i}", "linear", group)) for i, group in enumerate(groups)
    ]
    try:
        await wait_condition(lambda: len(seen) == len(streams))
        assert len(sockets) == 4
        assert len(set(seen)) == len(streams)
        assert all(len(s.sent) == 1 for s in sockets)  # one bounded linear subscribe per shard
        assert all(c["state"] == "CONNECTED" for c in radar.connections.values())
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await radar.close()


async def test_delivery_requires_both_metadata_all_ack_and_each_tf(radar):
    result = await radar.snapshot(OwnerSettings())
    radar.connections["spot:0"] = {"state": "CONNECTED", "requested": 4, "acknowledged": 3}
    assert not radar.delivery_ready(result)
    radar.connections["spot:0"]["acknowledged"] = 4
    assert radar.delivery_ready(result)
    radar.market_errors["linear"] = "rate_limited"
    assert not radar.delivery_ready(result)
    assert (await radar.snapshot(OwnerSettings())).errors["linear"] == "rate_limited"


async def test_warmup_keeps_polling_when_discovery_precedes_first_subscription(
    radar, infrastructure, monkeypatch
):
    clock = [NOW / 1000]
    monkeypatch.setattr("cryptowatcher.bot.time.time", lambda: clock[0])
    controller = Controller(infrastructure, radar.store, radar)
    radar._started = True
    radar.streams.clear()
    now = ingestion.time.monotonic()
    radar.metadata_at = radar.tickers_at = dict.fromkeys(("spot", "linear"), now)
    try:
        # Both discoveries can finish while reconcile has yet to publish its first scope.
        assert radar.scope_synced()
        await controller.warmup_poll(None)
        first = radar.store.get_runtime("last_poll_status")
        assert (first["state"], first["available"], first["requested"]) == ("WARMING", 0, 8)
        assert not controller.first_ready_poll

        await radar.reconcile(radar.store.snapshot().settings)
        await wait_condition(
            lambda: (
                bool(radar.connections)
                and radar.scope_synced()
                and all(connection["state"] == "CONNECTED" for connection in radar.connections.values())
            )
        )
        clock[0] += 6
        await controller.warmup_poll(None)
        current = radar.store.get_runtime("last_poll_status")
        assert current["state"] == "OK" and current["available"] == current["requested"] == 8
        assert current["at"] == clock[0] and controller.first_ready_poll
    finally:
        await radar.close()


async def test_typed_owner_list_validation_restart_and_market_mutes(radar, infrastructure):
    controller = Controller(infrastructure, radar.store, radar)
    controller.change(watchlist=("spot/ETHUSDT",))
    before = radar.store.snapshot()
    request = update("/setlist spot/BTC,linear/BTC")
    await controller.handle(request, None)
    assert radar.store.snapshot() == before
    confirm = request.effective_message.reply_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0]
    await controller.handle(update(callback=confirm.callback_data), None)
    saved = radar.store.snapshot()
    assert saved.settings.instruments() == ("spot/BTCUSDT", "linear/BTCUSDT")
    reopened = Store(radar.store.path, radar.store.owner_id, readonly=True)
    try:
        assert reopened.snapshot() == saved
    finally:
        reopened.close()
    invalid = update("/setlist spot/PAXG")
    await controller.handle(invalid, None)
    assert radar.store.snapshot() == saved
    assert "не выполнено" in invalid.effective_message.reply_text.call_args.args[0]
    await controller.handle(update(callback="al:mute:BYBIT:linear:BTCUSDT:3600"), None)
    assert radar.store.muted("linear/BTCUSDT", 0)
    assert not radar.store.muted("spot/BTCUSDT", 0)
    before = radar.store.db.total_changes
    await controller.handle(update(callback="al:mute:BYBIT:BTCUSDT:3600"), None)
    assert radar.store.db.total_changes == before  # ambiguous legacy callback cannot guess a market
    request = update("/clearlist")
    await controller.handle(request, None)
    assert radar.store.snapshot() == saved
    confirm = request.effective_message.reply_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0]
    await controller.handle(update(callback=confirm.callback_data), None)
    assert radar.store.snapshot().settings.instruments() == ()


async def test_pending_queue_bounded_under_repeated_promotions_and_empty_universe(radar):
    for _ in range(100):
        for stream in radar.streams:
            radar.request_recovery(stream, 10)
            radar.request_recovery(stream, 0)
    assert len(radar._pending) == len(radar.streams)
    radar._sessions = {}
    settings = OwnerSettings(liquidity_floor_24h=2000000)
    await radar.reconcile(settings)
    assert not radar.streams and not radar._pending and not radar.sources.windows
    result = await radar.snapshot(settings)
    assert result.requested == 0 and radar.delivery_ready(result)


async def test_recovery_rejects_conflicting_duplicate_without_state_mutation(radar):
    before = radar.store.db.total_changes
    rows = history()
    rows.append([rows[0][0], "100", "110", "98", "109", "10", "4000"])
    radar._get = AsyncMock(return_value={"time": NOW, "result": {"list": rows}})
    with pytest.raises(MarketError, match="conflicting_recovery_candle"):
        await radar.backfill("spot/BTCUSDT/1m")
    assert radar.store.db.total_changes == before


async def test_stale_queued_gap_does_not_fetch_or_publish(radar):
    stream = "spot/BTCUSDT/1m"
    radar._history[stream] = {"start": NOW - 3_600_000, "end": NOW - 3_000_001, "state": "PENDING"}
    radar.on_observation = Mock()
    radar._get = AsyncMock()
    await radar.history_page(stream)
    radar._get.assert_not_awaited()
    radar.on_observation.assert_not_called()
    assert stream not in radar._history
    assert radar.store.get_runtime("source:v1:gap:" + stream)["state"] == "OUTSIDE_WINDOW"


async def test_new_radar_fetches_only_its_calculation_window_at_bootstrap(radar):
    stream = "spot/BTCUSDT/1m"
    radar.sources.windows[stream] = {}
    radar._get = AsyncMock(return_value={"time": NOW, "result": {"list": history()}})
    await radar.backfill(stream)
    needed = radar._calculation_window_size(radar.store.snapshot().settings, stream)
    assert needed < ingestion.WINDOW_SIZE
    assert radar._get.call_args.args[1]["limit"] == needed + 2
    assert len(radar.sources.windows[stream]) == needed
    assert stream not in radar.sources.live


async def test_long_outage_recovers_current_window_without_historical_live(radar):
    stream = "spot/BTCUSDT/1m"
    old_start = NOW - 1500 * 60_000
    radar.sources.windows[stream] = {
        old_start: Candle.parse(
            [old_start, 100, 101, 99, 100, 1, 100], "1m", "rest", old_start + 60_000, old_start + 60_000
        )
    }
    radar._get = AsyncMock(return_value={"time": NOW, "result": {"list": history()}})
    await radar.backfill(stream)
    assert len(radar.sources.windows[stream]) == 256
    assert stream not in radar._history
    assert not radar.sources.live
    radar._get.assert_awaited_once()


async def test_watchlist_effective_thresholds_do_not_rewrite_custom_owner_values(radar):
    settings = OwnerSettings(watchlist=("spot/BTCUSDT",), watchlist_multiplier=0.6)
    before = radar.store.snapshot()
    result = await radar.snapshot(settings)
    spot = result.quotes["spot/BTCUSDT/3m"]
    linear = result.quotes["linear/BTCUSDT/3m"]
    assert spot["effective_settings"]["price_move_min"] == 1.2
    assert spot["effective_settings"]["turnover_spike_min"] == pytest.approx(1.8)
    assert linear["effective_settings"]["price_move_min"] == 2
    assert radar.store.snapshot() == before


def snapshot_population(radar):
    for market in ("spot", "linear"):
        for symbol in ("ETHUSDT", "ADAUSDT"):
            item, reason = classify(market, metadata(symbol, market))
            assert reason == "eligible"
            radar.instruments[item.key] = item
            radar.tickers[item.key] = {"turnover24h": "2000000", "lastPrice": "106"}
            for tf in TIMEFRAMES:
                stream = f"{item.key}/{tf}"
                radar.streams.add(stream)
                radar.sources.windows[stream] = dict(radar.sources.windows[f"{market}/BTCUSDT/{tf}"])


@pytest.mark.parametrize("radar", ["plain", "tiles"], indirect=True)
@pytest.mark.parametrize("mode", ["top", "custom", "legacy", "unit-multiplier"])
async def test_snapshot_settings_stay_exact_for_each_market_tf_and_watchlist_cohort(radar, mode):
    snapshot_population(radar)
    radar.server_now = lambda: NOW
    parameters = (
        ("price_1m", 1.125),
        ("price_3m", 2.625),
        ("price_5m", 3.125),
        ("price_15m", 4.875),
        ("turnover_ratio", 3.625),
        ("turnover_lookback", 14),
    )
    settings = OwnerSettings(
        detector_parameters=parameters,
        bybit_category="linear",
        watchlist=() if mode == "legacy" else ("spot/BTCUSDT", "linear/ETHUSDT"),
        custom_pairs=("BTCUSDT", "ETHUSDT") if mode == "legacy" else (),
        alert_universe_mode="custom" if mode == "custom" else "top",
        watchlist_multiplier=1.0 if mode == "unit-multiplier" else 0.75,
    )
    before = radar.store.snapshot()
    changes = radar.store.db.total_changes
    try:
        result = await radar.snapshot(settings)
        assert not result.errors
        assert len(result.quotes) == result.requested == 20
        for stream, quote in result.quotes.items():
            market, symbol, tf = stream.split("/")
            multiplier = (
                settings.watchlist_multiplier if f"{market}/{symbol}" in settings.instruments() else 1
            )
            actual = quote["effective_settings"]
            assert actual["alert_universe_mode"] == "top"
            assert (
                float(actual["price_move_min"]).hex()
                == float(dict(parameters)[f"price_{tf}"] * multiplier).hex()
            )
            assert float(actual["turnover_spike_min"]).hex() == float(3.625 * multiplier).hex()
            assert actual["sma_periods"] == 14
            assert actual["signal_timeframe"] == tf and actual["bybit_category"] == market
            assert actual["watchlist"] == settings.watchlist
        payloads = [q["effective_settings"] for q in result.quotes.values()]
        assert len({id(value) for value in payloads}) == len(payloads)
        untouched = [dict(value) for value in payloads[1:]]
        payloads[0]["profile"] = "caller mutation"
        payloads[0]["price_move_min"] = -100
        assert payloads[1:] == untouched
        assert radar.store.snapshot() == before and radar.store.db.total_changes == changes
    finally:
        await radar.close()


@pytest.mark.parametrize("radar", ["plain", "tiles"], indirect=True)
async def test_snapshot_rederives_after_owner_revision_and_keeps_per_stream_failures(radar):
    snapshot_population(radar)
    radar.server_now = lambda: NOW
    before = radar.store.snapshot()
    try:
        first = await radar.snapshot(before.settings)
        updated = radar.store.update(
            before.revision,
            before.settings.changed(
                watchlist=("spot/ETHUSDT",), watchlist_multiplier=0.8, price_move_min=3.25
            ),
        )
        updated = radar.store.snapshot()
        assert updated.revision == before.revision + 1
        radar.sources.blocked["spot/ADAUSDT/15m"] = "original_source_error"
        radar.sources.remove_window("linear/ADAUSDT/5m")
        second = await radar.snapshot(updated.settings)
        assert second.errors["spot/ADAUSDT/15m"] == "original_source_error"
        assert second.errors["linear/ADAUSDT/5m"] == "bootstrap_pending"
        assert second.quotes["spot/ETHUSDT/1m"]["effective_settings"]["price_move_min"] == 2.6
        assert second.quotes["spot/BTCUSDT/1m"]["effective_settings"]["price_move_min"] == 3.25
        assert first.quotes["spot/BTCUSDT/1m"]["effective_settings"]["price_move_min"] == 2
        assert radar.store.snapshot() == updated
    finally:
        await radar.close()


async def test_universe_delta_keeps_unchanged_market_session(radar):
    async def hold(*args):
        await asyncio.Event().wait()

    radar._session = AsyncMock(side_effect=hold)
    radar.streams.clear()
    await radar.reconcile(OwnerSettings())
    linear_task = radar._sessions["linear:0"]
    spot_task = radar._sessions["spot:0"]
    radar.tickers["spot/BTCUSDT"]["turnover24h"] = "0"
    try:
        await radar.reconcile(OwnerSettings())
        assert radar._sessions["linear:0"] is linear_task
        assert not linear_task.cancelled() and spot_task.cancelled()
        assert "spot:0" not in radar._sessions
        assert all(s.startswith("linear/") for s in radar.sources.windows)
    finally:
        await radar.close()


async def test_restart_subscribes_without_eager_windows_and_snapshot_does_not_load_all(radar, monkeypatch):
    # Persisted windows exist, but a restart must connect before reading every window.
    radar.streams.clear()
    radar.sources.windows.clear()

    async def hold(*args):
        await asyncio.Event().wait()

    radar._session = AsyncMock(side_effect=hold)
    original = radar.sources.load
    loader = Mock(side_effect=AssertionError("eager startup window read"))
    monkeypatch.setattr(radar.sources, "load", loader)
    try:
        await radar.reconcile(OwnerSettings())
        assert set(radar._sessions) == {"spot:0", "linear:0"}
        result = await radar.snapshot(OwnerSettings())
        assert result.requested == 8 and not result.quotes
        assert set(result.errors.values()) == {"bootstrap_pending"}
        assert not radar.delivery_ready(result)
        loader.assert_not_called()
        monkeypatch.setattr(radar.sources, "load", original)
        # Recovery reuses persisted candles, yet the historical window is never live.
        radar._get = AsyncMock(return_value={"time": NOW, "result": {"list": history()}})
        await radar.backfill("spot/BTCUSDT/1m")
        result = await radar.snapshot(OwnerSettings())
        assert len(result.quotes) == 1 and not result.quotes["spot/BTCUSDT/1m"]["live"]
        assert not radar.delivery_ready(result)  # other market/TF remain pending
        # A closed live candle still loads only its own persisted window.
        radar.accept_message("linear", message("3m"), radar.streams)
        assert "linear/BTCUSDT/3m" in radar.sources.windows
        assert len(radar.sources.windows) == 2
    finally:
        await radar.close()


@pytest.mark.parametrize("bounded", [False, True])
async def test_restart_worker_reuses_all_market_tf_windows_without_rest_or_live(radar, bounded):
    if bounded:
        from cryptowatcher.market_storage import enable

        windows = {s: list(w.values()) for s, w in radar.sources.windows.items()}
        radar.store.db.execute("DELETE FROM runtime")
        radar.store.db.commit()
        enable(radar.store.db)
        radar.store.bounded = True
        radar.sources.windows.clear()
        for stream, candles in windows.items():
            radar.sources.put(stream, candles, recovery=True)
    radar.sources.windows.clear()
    radar.sources.live.clear()
    radar._get = AsyncMock(side_effect=AssertionError("Unnecessary REST bootstrap"))
    radar.on_observation = Mock()
    for stream in sorted(radar.streams):
        radar.sources.blocked[stream] = "stream_disconnected"
        radar.request_recovery(stream, 10)
    turns = []

    async def witness():
        while radar._pending or radar._working:
            turns.append(len(radar.sources.windows))
            await asyncio.sleep(0)

    witness_task = asyncio.create_task(witness())
    worker = asyncio.create_task(radar._worker())
    try:
        await wait_condition(lambda: not radar._pending and not radar._working)
        await witness_task
        result = await radar.snapshot(radar.store.snapshot().settings)
        assert len(result.quotes) == 8 and radar.delivery_ready(result)
        assert not radar.sources.blocked and not radar.sources.live
        assert any(0 < n < 8 for n in turns)  # no synchronous whole-universe restore
        radar._get.assert_not_called()
        radar.on_observation.assert_not_called()
        # The next actual closed WS observation remains eligible for live delivery.
        radar.accept_message("spot", message(), radar.streams)
        assert radar.sources.live["spot/BTCUSDT/1m"] == NOW
        assert radar.on_observation.call_args.args[-1] is True
    finally:
        worker.cancel()
        witness_task.cancel()
        await asyncio.gather(worker, witness_task, return_exceptions=True)
        await radar.close()


@pytest.mark.parametrize("condition", ["stale", "gap", "short", "conflict", "larger_lookback"])
async def test_local_restart_restore_does_not_bypass_required_rest(radar, condition):
    stream = "spot/BTCUSDT/1m"
    window = radar.sources.windows[stream]
    if condition == "stale":
        del window[max(window)]
    elif condition == "gap":
        del window[sorted(window)[-3]]
    elif condition == "short":
        radar.sources.windows[stream] = dict(sorted(window.items())[-5:])
    elif condition == "conflict":
        radar.sources.blocked[stream] = "conflicting_closed_candle"
    else:
        radar.sources.windows[stream] = dict(sorted(window.items())[-25:])
        settings = radar.store.snapshot()
        radar.store.update(settings.revision, settings.settings.changed(sma_periods=40))
    radar._get = AsyncMock(return_value={"time": NOW, "result": {"list": history()}})
    radar.on_observation = Mock()
    radar.request_recovery(stream, 0)
    worker = asyncio.create_task(radar._worker())
    try:
        await wait_condition(lambda: not radar._pending and not radar._working)
        radar._get.assert_awaited_once()
        assert stream not in radar.sources.live
        assert all(not call.args[-1] for call in radar.on_observation.call_args_list)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await radar.close()


async def test_inflight_recovery_cannot_resurrect_removed_stream(radar):
    stream = "spot/BTCUSDT/1m"

    async def response(*args):
        radar.streams.remove(stream)
        radar.sources.remove_window(stream)
        return {"time": NOW, "result": {"list": history()}}

    radar._get = response
    changes = radar.store.db.total_changes
    await radar.backfill(stream)
    assert stream not in radar.sources.windows
    assert radar.store.db.total_changes == changes


@pytest.mark.parametrize("priority", [0, 20])
async def test_failed_inflight_recovery_does_not_resurrect_retired_block_or_history_error(radar, priority):
    stream = "spot/BTCUSDT/1m"
    failed = asyncio.Event()
    radar.sources.blocked[stream] = "candle_gap"
    if priority == 20:
        radar._history[stream] = {"start": NOW - 60000, "end": NOW - 1, "state": "PENDING"}

    async def response(*args):
        radar.streams.remove(stream)
        radar.sources.remove_window(stream)
        radar._history.pop(stream, None)
        failed.set()
        raise MarketError("fixture_removed_during_http")

    radar._get = response
    radar.request_recovery(stream, priority)
    worker = asyncio.create_task(radar._worker())
    try:
        await asyncio.wait_for(failed.wait(), 1)
        assert stream not in radar.sources.blocked
        assert stream not in radar._history_errors
        assert stream not in radar._working and stream not in radar._pending
        assert not worker.done()
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await radar.close()


async def test_socket_failure_after_scope_change_blocks_only_remaining_active_streams(radar):
    retired = "spot/BTCUSDT/1m"
    retained = "spot/BTCUSDT/3m"

    class RemovedSocket(Socket):
        async def __aenter__(self):
            radar.streams.remove(retired)
            radar.sources.remove_window(retired)
            raise MarketError("fixture_removed_during_connect")

    radar.connector = lambda *args, **kwargs: RemovedSocket()
    task = asyncio.create_task(radar._session("spot:0", "spot", [retired, retained]))
    try:
        await wait_condition(lambda: radar.connections.get("spot:0", {}).get("state") == "RECONNECTING")
        assert retired not in radar.sources.blocked
        assert radar.sources.blocked[retained] == "stream_disconnected"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await radar.close()


async def test_no_gap_reconnect_preserves_current_window_without_rest_fanout(radar):
    stream = "spot/BTCUSDT/1m"
    socket = Socket()
    radar.connector = lambda *args, **kwargs: socket
    radar.sources.blocked[stream] = "stream_disconnected"
    task = asyncio.create_task(radar._session("spot:0", "spot", [stream]))
    try:
        await wait_condition(lambda: radar.connections.get("spot:0", {}).get("state") == "CONNECTED")
        assert stream not in radar._pending and stream not in radar.sources.blocked
        assert not radar.sources.live
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await radar.close()


async def test_reconnect_recovers_known_gap_even_when_latest_boundary_is_current(radar):
    stream = "spot/BTCUSDT/1m"
    socket = Socket()
    radar.connector = lambda *args, **kwargs: socket
    radar.sources.blocked[stream] = "candle_gap"
    task = asyncio.create_task(radar._session("spot:0", "spot", [stream]))
    try:
        await wait_condition(lambda: radar.connections.get("spot:0", {}).get("state") == "CONNECTED")
        assert radar._pending[stream][0] == 0
        assert radar.sources.blocked[stream] == "candle_gap"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await radar.close()


async def test_persisted_ws_producer_durable_delivery_no_legacy_double_send(
    radar, infrastructure, monkeypatch
):
    # Keep exchange ticks without wall-time drift across the 2s notification coalescing boundary.
    monkeypatch.setattr(radar, "server_now", lambda: radar._server_ms)
    controller = Controller(infrastructure, radar.store, radar)
    stream = "spot/BTCUSDT/1m"
    history_store = History(radar.store)
    radar.accept_message("spot", message("1m", confirm=False), radar.streams)
    assert not history_store.events()
    radar.accept_message("spot", message("1m"), radar.streams)
    events = history_store.events()
    assert {e["detector_id"] for e in events} >= {"price", "turnover", "breakout", "composite"}
    assert all(e["market_observation_ms"] == NOW + 60_000 and e["candle_close"] == 106 for e in events)
    source_row = radar.store.get_runtime(radar.sources.prefix(stream) + f"{NOW:016d}")
    assert source_row["source"] == "websocket"
    before = radar.store.db.total_changes
    radar.accept_message("spot", message("1m"), radar.streams)
    assert radar.store.db.total_changes == before
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=8)))
    await controller.poll(SimpleNamespace(bot=bot))
    bot.send_message.assert_not_called()
    radar.server_now = lambda: NOW + 62_001
    await controller.deliver(SimpleNamespace(bot=bot))
    bot.send_message.assert_awaited_once()
    text = bot.send_message.call_args.args[1]
    assert "Совпадение цены и оборота" in text and "1m" in text
    assert "Интенсивность" in text and "Оборот —" in text and "UTC ·" in text
    assert all(
        event["source_context"]["alert_candle"]["price_return"] == pytest.approx(100 * (106 / 103 - 1))
        for event in events
    )
    assert all(event["source_context"]["alert_candle"]["turnover_ratio"] > 1 for event in events)
    assert all(event["source_context"]["alert_candle"]["liquidity_24h"] == 1_000_000 for event in events)
    assert all(e["settings_revision"] == 1 for e in events)
    radar.sources.blocked[stream] = "candle_gap"
    count = len(history_store.events())
    radar.publish_observation(stream, live=True)
    assert len(history_store.events()) == count
    await radar.close()


async def test_rest_bootstrap_history_never_queues_live(radar, infrastructure):
    Controller(infrastructure, radar.store, radar)
    radar._get = AsyncMock(return_value={"time": NOW, "result": {"list": history()}})
    await radar.backfill("spot/BTCUSDT/1m")
    saved = History(radar.store)
    assert radar.sources.rows("spot/BTCUSDT/1m", 1)
    assert not saved.events()
    assert not radar.store.db.execute("SELECT 1 FROM radar_digest_signal LIMIT 1").fetchone()
    assert not saved.items("pending:") and not saved.items("active:")
    await radar.close()


@pytest.mark.parametrize("radar", ["plain", "normalized", "tiles"], indirect=True)
async def test_matching_websocket_close_confirms_rest_tail_in_a_producer_transaction(
    radar, infrastructure, monkeypatch
):
    monkeypatch.setattr(radar, "server_now", lambda: radar._server_ms)
    controller = Controller(infrastructure, radar.store, radar)
    observed = Mock(wraps=controller.engine.observe)
    monkeypatch.setattr(controller.engine, "observe", observed)
    stream = "linear/BTCUSDT/1m"
    frame = message("1m")
    candle = frame["data"][0]
    rest = Candle.parse(
        [candle[k] for k in ("start", "open", "high", "low", "close", "volume", "turnover")],
        "1m",
        "rest",
        frame["ts"] + 1,
        frame["ts"],
    )
    try:
        radar.sources.put(stream, [rest], recovery=True)
        assert stream not in radar.sources.live
        radar._close_repairs[stream] = rest.end
        radar.accept_message("linear", frame, radar.streams, received_ms=rest.end + 2)
        assert radar.sources.live[stream] == rest.start and stream not in radar._close_repairs
        observed.assert_called_once()
        assert observed.call_args.kwargs["live"] and observed.call_args.kwargs["commit"] is False
        assert atomic_source_value(radar.store, stream, rest.start)["source"] == "rest"
        assert not radar.store.db.in_transaction
        radar.accept_message("linear", frame, radar.streams, received_ms=rest.end + 3)
        observed.assert_called_once()
    finally:
        await radar.close()


def atomic_source_value(store, stream, start):
    if store.bounded:
        from cryptowatcher.market_storage import read

        rows = read(store.db, stream, start=start, end=start + 60000)
        return rows[0] if rows else None
    return store.get_runtime("source:v1:candle:" + stream + ":" + f"{start:016d}")


@pytest.mark.parametrize("radar", ["plain", "normalized", "tiles"], indirect=True)
def test_live_source_and_signal_commit_once_and_are_invisible_until_commit(
    radar, infrastructure, monkeypatch
):
    monkeypatch.setattr(radar, "server_now", lambda: radar._server_ms)
    controller = Controller(infrastructure, radar.store, radar)
    stream = "spot/BTCUSDT/1m"
    observer = Store(radar.store.path, radar.store.owner_id, readonly=True)
    original = controller.engine.history.save_signal
    callbacks, statements = [], []
    try:

        def inside(event):
            original(event)
            assert radar.store.db.in_transaction
            assert atomic_source_value(radar.store, stream, NOW)["start"] == NOW
            assert NOW not in radar.sources.windows[stream]
            assert atomic_source_value(observer, stream, NOW) is None
            assert not History(observer).get("event-head:" + event["event_id"])
            callbacks.append(event["event_id"])

        monkeypatch.setattr(controller.engine.history, "save_signal", inside)
        radar.store.db.set_trace_callback(statements.append)
        radar.accept_message("spot", message("1m"), radar.streams)
        assert callbacks and statements.count("COMMIT") == 1
        assert all(History(observer).get("event-head:" + event_id) for event_id in callbacks)
        assert atomic_source_value(observer, stream, NOW)["start"] == NOW
        assert radar.sources.windows[stream][NOW].start == NOW
        assert History(observer).items("pending:telegram:")
        before = radar.store.db.total_changes
        radar.accept_message("spot", message("1m"), radar.streams)
        assert radar.store.db.total_changes == before
    finally:
        radar.store.db.set_trace_callback(None)
        observer.close()


@pytest.mark.parametrize("radar", ["plain", "normalized", "tiles"], indirect=True)
def test_live_failure_rolls_back_candle_signal_delivery_and_movement(radar, infrastructure, monkeypatch):
    controller = Controller(infrastructure, radar.store, radar)
    stream = "spot/BTCUSDT/1m"
    previous = dict(radar.sources.windows[stream])
    original = controller.engine.history.save_movement

    def fail(movement):
        original(movement)
        assert controller.history.events()
        raise RuntimeError("failure after movement write")

    monkeypatch.setattr(controller.engine.history, "save_movement", fail)
    with pytest.raises(RuntimeError, match="failure after movement write"):
        radar.accept_message("spot", message("1m"), radar.streams)
    assert radar.sources.windows[stream] == previous
    assert atomic_source_value(radar.store, stream, NOW) is None
    assert not controller.history.events() and not controller.history.items("pending:telegram:")
    assert radar.store.db.execute("SELECT count(*) FROM radar_movement").fetchone()[0] == 0
    assert not radar.store.db.in_transaction and radar._timing_stack == []


@pytest.mark.parametrize("radar", ["plain", "normalized", "tiles"], indirect=True)
def test_corrupt_optional_spot_ticker_keeps_source_families_and_other_market(
    radar, infrastructure, monkeypatch
):
    from cryptowatcher.source_context import prefix, save
    from cryptowatcher.telegram_views import diagnostic_summary

    monkeypatch.setattr(radar, "server_now", lambda: radar._server_ms)
    store = radar.store
    controller = Controller(infrastructure, store, radar)
    good = {"available_at_ms": NOW, "market_observation_ms": NOW, "source": "fixture-good-context"}
    broken = {**good, "source": "fixture-corrupt-private-input"}
    with store.db:
        save(store, "instrument", "spot/BTCUSDT", good)
        save(store, "ticker", "spot/BTCUSDT", broken)
        save(store, "ticker", "linear/BTCUSDT", good)
        if store.bounded:
            store.db.execute(
                "UPDATE market_context_bodies SET payload=? WHERE id=(SELECT c.body FROM market_context c "
                "JOIN market_streams s ON s.id=c.stream WHERE s.name='spot/BTCUSDT' AND c.kind='ticker')",
                (b"invalid-body",),
            )
        else:
            key = prefix("ticker", "spot/BTCUSDT") + f"{NOW:016d}"
            store.db.execute("UPDATE runtime SET payload_json='invalid-body' WHERE key=?", (key,))

    for market in ("spot", "linear"):
        radar.accept_message(market, message(), radar.streams)
        assert atomic_source_value(store, f"{market}/BTCUSDT/1m", NOW) is not None

    for market in ("spot", "linear"):
        events = [event for event in controller.history.events() if event["market_type"] == market]
        assert {"price", "composite"}.issubset({event["detector_id"] for event in events})
        for event in events:
            value = event["source_context"]
            assert value["ticker"] == (None if market == "spot" else good)
            assert value["instrument"] == (good if market == "spot" else None)
    diagnostic = controller.diagnostics()
    errors = diagnostic["radar"]["context_errors"]
    key = "context-diagnostic:spot/BTCUSDT/1m"
    assert list(errors) == [key]
    assert errors[key]["state"] == "DEGRADED"
    assert errors[key]["components"] == {"ticker": "ValueError" if store.bounded else "JSONDecodeError"}
    assert "fixture-corrupt-private-input" not in json.dumps(errors)
    assert "Часть дополнительного контекста недоступна" in diagnostic_summary(diagnostic)


def test_optional_context_storage_error_still_rolls_back_joined_publication(
    radar, infrastructure, monkeypatch
):
    from cryptowatcher import source_context

    monkeypatch.setattr(radar, "server_now", lambda: radar._server_ms)
    controller = Controller(infrastructure, radar.store, radar)
    stream = "spot/BTCUSDT/1m"

    def inaccessible(*args):
        raise sqlite3.OperationalError("fixture I/O failure")

    monkeypatch.setattr(source_context, "at", inaccessible)
    with pytest.raises(sqlite3.OperationalError, match="fixture I/O failure"):
        radar.accept_message("spot", message(), radar.streams)
    assert atomic_source_value(radar.store, stream, NOW) is None
    assert NOW not in radar.sources.windows[stream]
    assert not controller.history.events()
    assert not controller.history.diagnostics()["context_errors"]


def test_replaced_observer_retains_standalone_post_commit_semantics(radar, infrastructure):
    Controller(infrastructure, radar.store, radar)
    seen = []

    def replacement(stream, candles, liquidity, tick, now, live):
        assert not radar.store.db.in_transaction
        assert radar.sources.windows[stream][NOW] == candles[-1]
        seen.append((stream, live))

    radar.on_observation = replacement
    radar.accept_message("spot", message("1m"), radar.streams)
    assert seen == [("spot/BTCUSDT/1m", True)]
    assert not History(radar.store).events()


async def test_wrong_ticker_category_preserves_the_last_saved_market(radar, monkeypatch):
    from cryptowatcher.source_context import at

    monkeypatch.setattr(radar, "server_now", lambda: NOW)
    result = {
        "time": NOW,
        "result": {
            "category": "spot",
            "list": [
                {"symbol": "BTCUSDT", "lastPrice": "105", "turnover24h": "1200000"},
            ],
        },
    }
    radar._get = AsyncMock(return_value=result)
    try:
        await radar.refresh_tickers("spot", max_age=0)
        before = at(radar.store, "ticker", "spot/BTCUSDT", NOW)
        saved = dict(radar.tickers)
        for bad in ({"category": "linear"}, {"list": [{"symbol": "BTCUSDT", "category": "linear"}]}):
            result["result"] = {**result["result"], "category": "spot", **bad}
            with pytest.raises(MarketError, match="category_mismatch"):
                await radar.refresh_tickers("spot", max_age=0)
            assert radar.tickers == saved and at(radar.store, "ticker", "spot/BTCUSDT", NOW) == before
    finally:
        await radar.close()


async def test_fast_rotation_keeps_healthy_sockets_at_candle_close(store, monkeypatch):
    radar = BybitRadar(store)
    settings = store.snapshot().settings
    link, _ = classify("spot", metadata(symbol="LINKUSDT"))
    assert link is not None
    radar.instruments[link.key] = link
    radar.tickers[link.key] = {"turnover24h": "2000000", "lastPrice": "100"}
    clock = [NOW - 12_000]
    followed = set()

    async def held_session(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(radar, "_session", held_session)
    monkeypatch.setattr(radar, "scope_synced", lambda: True)
    monkeypatch.setattr(radar, "server_now", lambda: clock[0])
    radar.followed_instruments = lambda: followed
    try:
        await radar.reconcile(settings)
        followed.add(link.key)
        await radar.reconcile(settings)
        stream = link.key + "/1m"
        group = radar._sessions["spot:auto:0"]
        assert stream in radar.streams
        followed.clear()
        clock[0] = NOW - 1_000
        await radar.reconcile(settings)
        assert radar._scope_deferred
        assert stream in radar.streams
        assert radar._sessions["spot:auto:0"] is group
        clock[0] = NOW + ingestion.ROTATION_CLOSE_GRACE_MS + 1
        await radar.reconcile(settings)
        assert not radar._scope_deferred
        assert stream not in radar.streams
        assert "spot:auto:0" not in radar._sessions
    finally:
        await radar.close()


async def test_failed_auto_socket_recovers_without_rotating_healthy_base_at_close(store, monkeypatch):
    radar = BybitRadar(store)
    settings = store.snapshot().settings
    for symbol in ("BTCUSDT", "LINKUSDT", "ATOMUSDT"):
        instrument, _ = classify("spot", metadata(symbol=symbol))
        assert instrument is not None
        radar.instruments[instrument.key] = instrument
        radar.tickers[instrument.key] = {"turnover24h": "2000000", "lastPrice": "100"}
    clock = [NOW + 12_000]
    radar.followed_instruments = lambda: {"spot/LINKUSDT"}

    async def held_session(name, market, streams):
        radar.connections[name] = {
            "state": "CONNECTED",
            "requested": len(streams),
            "acknowledged": len(streams),
        }
        await asyncio.Event().wait()

    monkeypatch.setattr(radar, "_session", held_session)
    monkeypatch.setattr(radar, "server_now", lambda: clock[0])
    try:
        await radar.reconcile(settings)
        await asyncio.sleep(0)
        assert radar.scope_synced()
        base = radar._sessions["spot:0"]
        auto = radar._sessions["spot:auto:0"]
        auto.cancel()
        await asyncio.gather(auto, return_exceptions=True)
        radar.tickers["spot/ATOMUSDT"]["turnover24h"] = "1"
        clock[0] = NOW + 59_000

        await radar.reconcile(settings)
        await asyncio.sleep(0)
        assert radar.scope_synced() and radar._scope_deferred
        assert radar._sessions["spot:0"] is base and not base.done()
        healed = radar._sessions["spot:auto:0"]
        assert healed is not auto and not healed.done()
        assert "spot/ATOMUSDT/5m" in radar.streams

        clock[0] = NOW + 60_000 + ingestion.ROTATION_CLOSE_GRACE_MS
        await radar.reconcile(settings)
        assert not radar._scope_deferred
        assert radar._sessions["spot:0"] is not base
        assert radar._sessions["spot:auto:0"] is healed
        assert "spot/ATOMUSDT/5m" not in radar.streams
    finally:
        await radar.close()


@pytest.mark.parametrize("offset", [-11_000, -1_000, 5_000, 19_000])
@pytest.mark.parametrize("owner_update", [False, True])
async def test_base_scope_refresh_preserves_unchanged_topics_across_the_close(
    store, monkeypatch, offset, owner_update
):
    radar = BybitRadar(store)
    settings = store.snapshot().settings
    for symbol in ("BTCUSDT", "LINKUSDT"):
        instrument, _ = classify("spot", metadata(symbol=symbol))
        assert instrument is not None
        radar.instruments[instrument.key] = instrument
        radar.tickers[instrument.key] = {"turnover24h": "2000000", "lastPrice": "100"}
    clock = [NOW - 20_000]

    async def held_session(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(radar, "_session", held_session)
    monkeypatch.setattr(radar, "scope_synced", lambda: True)
    monkeypatch.setattr(radar, "server_now", lambda: clock[0])
    try:
        await radar.reconcile(settings)
        group = radar._sessions["spot:0"]
        stream = "spot/BTCUSDT/5m"
        previous = Candle.parse([NOW - 600_000, 100, 102, 99, 101, 1, 100], "5m", "websocket", NOW, NOW)
        radar.sources.windows[stream] = {previous.start: previous}
        clock[0] = NOW + offset
        radar.tickers["spot/LINKUSDT"]["turnover24h"] = "1"
        if owner_update:
            snapshot = store.snapshot()
            store.update(snapshot.revision, settings.changed(watchlist=("spot/BTCUSDT",)))
            settings = store.snapshot().settings
        await radar.reconcile(settings)
        if owner_update:
            assert not radar._scope_deferred
            assert radar._sessions["spot:0"] is not group
        else:
            assert radar._scope_deferred and radar._sessions["spot:0"] is group
            assert not group.done()
            assert "spot/LINKUSDT/5m" in radar.streams
            clock[0] = max(clock[0], NOW + ingestion.ROTATION_CLOSE_GRACE_MS)
            await radar.reconcile(settings)
            assert radar._scope_deferred and radar._sessions["spot:0"] is group
            confirmed = Candle.parse(
                [NOW - 300_000, 101, 103, 99, 102, 1, 100], "5m", "websocket", clock[0], clock[0]
            )
            radar.sources.windows[stream][confirmed.start] = confirmed
            await radar.reconcile(settings)
            assert not radar._scope_deferred
            assert radar._sessions["spot:0"] is not group
        assert stream in radar.streams
        assert "spot/LINKUSDT/5m" not in radar.streams
    finally:
        await radar.close()


async def test_read_ahead_deadline_does_not_report_a_live_session_as_stopping(radar, monkeypatch):
    name = "spot:0"
    stream = "spot/BTCUSDT/1m"
    now = int(ingestion.time.time() * 1000)
    radar.streams = {stream}
    radar._groups = {name: (stream,)}
    radar.connections = {
        name: {
            "state": "CONNECTED",
            "phase": "RECEIVE",
            "requested": 1,
            "acknowledged": 1,
            "last_received_ms": now,
        },
    }
    deadline_reached = asyncio.Event()
    release_read = asyncio.Event()
    read_processed = asyncio.Event()
    keep_reading = asyncio.Event()

    class DeadlineSocket:
        calls = 0

        async def recv(self):
            self.calls += 1
            if self.calls == 1:
                return json.dumps({"topic": "kline.1.BTCUSDT", "data": []})
            if self.calls != 2:
                return await keep_reading.wait()
            try:
                return await keep_reading.wait()
            except asyncio.CancelledError:
                deadline_reached.set()
                await release_read.wait()
                raise

    def accept(*_, **__):
        read_processed.set()

    monkeypatch.setattr(radar, "accept_message", accept)
    monkeypatch.setattr(ingestion, "LIVE_READ_AHEAD_SECONDS", 0.005)
    task = asyncio.create_task(radar._receive_messages(DeadlineSocket(), name, "spot", {stream}))
    radar._sessions[name] = task
    try:
        await asyncio.wait_for(deadline_reached.wait(), timeout=1)
        assert radar.scope_synced() and radar.components_healthy()
        assert radar._subscription_ready(name)
        radar.persist_diagnostics()
        persisted = radar.store.get_runtime("ingestion")
        assert persisted["subscriptions"][name]["task_state"] == "RUNNING"
        release_read.set()
        await asyncio.wait_for(read_processed.wait(), timeout=1)
        task.cancel()
        assert not radar.scope_synced() and not radar.components_healthy()
        assert not radar._subscription_ready(name)
    finally:
        release_read.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
