from unittest.mock import AsyncMock, Mock

from cryptowatcher import ingestion
from cryptowatcher.ingestion import (
    ROTATION_MAX_NEW_WINDOWS,
    SUBSCRIPTION_SHARD_TOPICS,
    BybitRadar,
    _admit_rotation_windows,
)
from cryptowatcher.market_storage import enable
from cryptowatcher.universe import classify
from tests.test_ingestion import NOW, Socket, history, metadata, wait_condition


def test_large_rotation_admits_priority_pairs_before_replacing_every_window():
    steady = tuple(f"linear/KEEP{i:02}/1m" for i in range(38))
    outgoing = tuple(f"linear/OLD{i:02}/1m" for i in range(33))
    incoming = tuple(f"linear/ADD{i:02}/1m" for i in range(33))
    active = {"linear:auto:0": steady + outgoing}
    desired = {"linear:auto:0": steady + incoming}
    for i in range(6):
        now = _admit_rotation_windows(active, desired, ("linear/ADD32",))
        previous = {stream for group in active.values() for stream in group}
        topics = {stream for group in now.values() for stream in group}
        assert set(steady) <= topics
        assert len(topics - previous) <= ROTATION_MAX_NEW_WINDOWS
        assert all(len(group) <= SUBSCRIPTION_SHARD_TOPICS for group in now.values())
        if not i:
            assert "linear/ADD32/1m" in topics
            assert set(outgoing).intersection(topics)
        active = now
        if active == desired:
            break
    assert active == desired


def test_admission_keeps_retained_topic_transfer_and_does_not_multiply_sockets():
    old = {"spot:0": ("spot/KEEP/5m", "spot/KEEP/15m"), "spot:1": ("spot/MOVE/5m", "spot/MOVE/15m")}
    new = {
        "spot:0": ("spot/KEEP/5m", "spot/KEEP/15m", "spot/MOVE/5m", "spot/MOVE/15m"),
        "spot:1": tuple(f"spot/ADD{i:02}/5m" for i in range(33)),
    }
    planned = _admit_rotation_windows(old, new, ())
    assert set(planned) == set(new)
    assert planned["spot:0"] == new["spot:0"]
    active = {stream for group in planned.values() for stream in group}
    assert len(active) == sum(len(group) for group in planned.values())


async def test_reconcile_warms_large_window_sets_in_existing_rotation_budget(store, monkeypatch):
    enable(store.db)
    store.bounded = True
    store.clock_ms = lambda: NOW
    radar = BybitRadar(store, connector=lambda *args, **kwargs: Socket())
    radar._started = True
    mark = ingestion.time.monotonic()
    radar.metadata_at = radar.tickers_at = {"spot": mark}
    monkeypatch.setattr(radar, "server_now", lambda: NOW + 12_000)
    radar.on_observation = Mock()

    def add(symbol):
        instrument, _ = classify("spot", metadata(symbol=symbol))
        radar.instruments[instrument.key] = instrument
        radar.tickers[instrument.key] = {"turnover24h": "2000000", "lastPrice": "100"}

    added = set()
    requested = set()
    count = 0

    async def rest(_path, params):
        nonlocal count
        count += 1
        assert count <= ROTATION_MAX_NEW_WINDOWS
        assert previous <= radar.streams
        requested.add(f"spot/{params['symbol']}/{params['interval']}m")
        return {"time": NOW + 12_000, "result": {"list": history(params["interval"] + "m", params["limit"])}}

    try:
        add("BTCUSDT")
        settings = store.snapshot().settings
        await radar.reconcile(settings)
        await wait_condition(lambda: radar._subscription_ready("spot:0"))
        previous = set(radar.streams)
        retained = previous.copy()
        radar._pending.clear()
        for i in range(18):
            symbol = f"ADD{i:02}USDT"
            add(symbol)
            added.update(f"spot/{symbol}/{tf}" for tf in ("5m", "15m"))
        radar._get = AsyncMock(side_effect=rest)
        for turn in range(1, 10):
            count = 0
            previous = set(radar.streams)
            await radar.reconcile(settings)
            assert radar.scope_synced() and retained <= radar.streams
            assert 0 < len(radar.streams - previous) <= ROTATION_MAX_NEW_WINDOWS
            assert not radar.sources.live
            await wait_condition(lambda: not radar._retiring_sessions)
            if not radar._scope_deferred:
                break
        assert turn > 1
        assert radar.streams == retained | added and requested == added
        radar.on_observation.assert_not_called()
    finally:
        await radar.close()
