"""Controlled-socket tests of live fast routes, handoff and historical fallback."""

import asyncio
import json
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from cryptowatcher import ingestion
from cryptowatcher.bot import Controller
from cryptowatcher.ingestion import BybitRadar
from cryptowatcher.market_storage import enable, read
from cryptowatcher.sources import Candle, Sources
from cryptowatcher.storage import Store
from cryptowatcher.universe import classify

from .test_ingestion import NOW, Socket, message, metadata, wait_condition


def instrument(radar, market, symbol):
    item, reason = classify(market, metadata(symbol=symbol, market=market))
    assert item is not None, reason
    radar.instruments[item.key] = item
    radar.tickers[item.key] = {"lastPrice": "106", "turnover24h": "2000000"}
    return item.key


class Routes(Socket):
    def __init__(self, opened, market, delayed=None):
        super().__init__()
        self.opened = opened
        self.market = market
        self.topics = set()
        self.waiting = asyncio.Event()
        self.delayed = delayed

    async def __aenter__(self):
        self.opened.append(self)
        return await super().__aenter__()

    async def send(self, raw):
        data = json.loads(raw)
        if data["op"] == "subscribe":
            self.topics.update(data["args"])
            if data["req_id"] == self.delayed:
                self.waiting.set()
                await self.messages.put(json.dumps({"op": "subscribe", "req_id": "foreign", "success": True}))
                return
        await super().send(raw)

    async def acknowledge(self, success):
        await self.messages.put(json.dumps({"op": "subscribe", "req_id": self.delayed, "success": success}))

    async def publish(self, frame):
        assert frame["topic"] in self.topics
        await self.messages.put(json.dumps(frame))


@pytest.fixture
def routes(store, monkeypatch):
    enable(store.db)
    store.bounded = True
    clock = [NOW]
    store.clock_ms = lambda: clock[0]
    opened = []
    delay = [None]

    def connect(url, **kwargs):
        pending = delay.pop() if delay else None
        return Routes(opened, url.rsplit("/", 1)[-1], pending)

    radar = BybitRadar(store, connector=connect)
    radar._started = True
    mark = ingestion.time.monotonic()
    radar.metadata_at = radar.tickers_at = {"spot": mark, "linear": mark}
    monkeypatch.setattr(radar, "server_now", lambda: clock[0])
    monkeypatch.setattr(ingestion, "FAST_HANDOFF_OVERLAP_SECONDS", 0.02)
    return radar, clock, opened, delay


def seed_window(store, stream, end=NOW):
    _, _, tf = stream.split("/")
    minute = int(tf[:-1]) * 60_000
    candles = [
        Candle.parse([stamp, 90, 105, 89, 100, 2, 900], tf, "rest", end, end)
        for stamp in range(end - 23 * minute, end, minute)
    ]
    Sources(store).put(stream, candles, recovery=True)


@pytest.mark.parametrize("failure", ["timeout", "rejected", "stale_revision"])
async def test_unconfirmed_fast_route_preserves_healthy_socket_and_recovers_history(
    store, routes, monkeypatch, failure
):
    radar, clock, opened, delay = routes
    instrument(radar, "spot", "BTCUSDT")
    instrument(radar, "linear", "BTCUSDT")
    requested = instrument(radar, "spot", "LINKUSDT")
    followed = set()
    radar.followed_instruments = lambda: followed
    radar.on_observation = Mock()
    monkeypatch.setattr(ingestion, "ROTATION_ACK_SECONDS", 0.30)
    seed_window(store, "spot/BTCUSDT/1m")
    settings = store.snapshot().settings
    transition = None
    try:
        await radar.reconcile(settings)
        await wait_condition(lambda: all(radar._subscription_ready(name) for name in radar._groups))
        owners = dict(radar._sessions)
        baseline = set(radar.streams)
        live = next(socket for socket in opened if socket.market == "spot")
        clock[0] += 60_000
        followed.add(requested)
        delay.append("cw0")
        transition = asyncio.create_task(radar.reconcile(settings))
        await wait_condition(lambda: len(opened) > len(owners) and opened[-1].waiting.is_set())
        standby = opened[-1]
        assert radar.streams == baseline and radar._sessions == owners
        await live.publish(message(start=NOW))
        await wait_condition(lambda: bool(radar.on_observation.call_count))
        assert radar.on_observation.call_args.args[-1] is True
        if failure == "rejected":
            await standby.acknowledge(False)
        elif failure == "stale_revision":
            snapshot = store.snapshot()
            settings = store.update(snapshot.revision, snapshot.settings.changed(radar_poll_sec=70)).settings
            await standby.acknowledge(True)
        await transition
        assert (
            radar._fast_scope_state
            == {
                "rejected": "SUBSCRIBE_ACK_FAILED",
                "timeout": "SUBSCRIBE_ACK_TIMEOUT",
                "stale_revision": "STALE_CONFIGURATION",
            }[failure]
        )
        assert radar.streams == baseline and radar._sessions == owners
        # A late ACK for the closed standby cannot change the published scope.
        await standby.acknowledge(True)
        assert standby.closed and not live.closed
        await radar.reconcile(settings)
        assert radar.streams == baseline | {requested + "/1m", requested + "/3m"}
        assert all(radar._sessions[name] is task for name, task in owners.items())

        clock[0] += 60_000
        row = [NOW, 103, 107, 102, 106, 20, 12000]
        radar._get = AsyncMock(
            return_value={
                "time": clock[0],
                "result": {"category": "spot", "symbol": "LINKUSDT", "list": [row]},
            }
        )
        await radar.backfill(requested + "/1m")
        # The historical fallback must never announce this earlier close live.
        assert radar.on_observation.call_args.args[0] == requested + "/1m"
        assert radar.on_observation.call_args.args[-1] is False
        with closing(Store(store.path, store.owner_id, readonly=True)) as reader:
            (recovered,) = read(reader.db, requested + "/1m", start=NOW, end=NOW + 1)
            assert tuple(
                recovered[k] for k in ("open", "high", "low", "close", "volume", "turnover")
            ) == tuple(row[1:])
            assert recovered["source"] == "rest"
    finally:
        if transition is not None and not transition.done():
            transition.cancel()
            await asyncio.gather(transition, return_exceptions=True)
        await radar.close()


async def test_fast_merge_preserves_exact_closes_and_peaks_at_four_sockets(store, routes):
    radar, clock, opened, delay = routes
    spots = [instrument(radar, "spot", f"PAIR{i:02}USDT") for i in range(52)]
    linear = instrument(radar, "linear", "OTHERUSDT")
    followed = set([*spots, linear])
    radar.followed_instruments = lambda: followed
    radar.on_observation = Mock()
    transition = None
    try:
        await radar.reconcile(store.snapshot().settings)
        await wait_condition(lambda: all(radar._subscription_ready(name) for name in radar._groups))
        base = {name: task for name, task in radar._sessions.items() if ":auto:" not in name}
        assert len(radar._sessions) == len(base) + 3
        old = next(socket for socket in opened if "kline.1.PAIR00USDT" in socket.topics)
        duplicate = "spot/PAIR00USDT/1m"
        seed_window(store, duplicate)
        keep = set([*spots[:25], linear])
        followed.intersection_update(keep)
        delay.append("cw40")
        clock[0] += 60_000
        transition = asyncio.create_task(radar.reconcile(store.snapshot().settings))
        await wait_condition(lambda: len(opened) == len(base) + 4 and opened[-1].waiting.is_set())
        standby = opened[-1]
        frame = message(symbol="PAIR00USDT", start=NOW)
        await old.publish(frame)
        await standby.publish(frame)
        await wait_condition(lambda: radar.on_observation.call_count == 1)
        assert len([socket for socket in opened if not socket.closed]) == len(base) + 4
        assert not old.closed
        await standby.acknowledge(True)
        await transition
        assert len(radar._sessions) == len(base) + 2
        assert all(radar._sessions[name] is task for name, task in base.items())
        assert len(radar.streams) == len(set(radar.streams))
        assert sum(len(group) for group in radar._groups.values()) == len(radar.streams)
        assert {f"{item}/{tf}" for item in [*spots, linear] for tf in ("5m", "15m")} <= radar.streams
        assert {f"{item}/{tf}" for item in keep for tf in ("1m", "3m")} == {
            stream for stream in radar.streams if stream.endswith(("/1m", "/3m"))
        }
        assert radar.on_observation.call_count == 1 and radar.on_observation.call_args.args[-1] is True
        with closing(Store(store.path, store.owner_id, readonly=True)) as reader:
            (candle,) = read(reader.db, duplicate, start=NOW, end=NOW + 1)
            assert tuple(candle[k] for k in ("open", "high", "low", "close", "volume", "turnover")) == (
                103,
                107,
                102,
                106,
                20,
                12000,
            )
            assert candle["source"] == "websocket"
    finally:
        if transition is not None and not transition.done():
            transition.cancel()
            await asyncio.gather(transition, return_exceptions=True)
        await radar.close()


async def test_retiring_socket_commits_frames_already_read_before_handoff(store, routes, monkeypatch):
    radar, clock, _, _ = routes
    streams = {instrument(radar, "spot", symbol) + "/1m" for symbol in ("BTCUSDT", "LINKUSDT")}
    radar.streams = streams
    for stream in streams:
        seed_window(store, stream)
    clock[0] += 60_000
    socket = Socket()
    await socket.messages.put(json.dumps(message(start=NOW)))
    appended = asyncio.Event()

    async def read_ahead(websocket, batch, size):
        batch.append((message(start=NOW, symbol="LINKUSDT"), clock[0]))
        appended.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(radar, "_read_ahead", read_ahead)
    receiver = asyncio.create_task(radar._receive_messages(socket, "spot:retired", "spot", streams, {}))
    try:
        await asyncio.wait_for(appended.wait(), 1)
        radar._retiring_sessions.add(receiver)
        receiver.add_done_callback(radar._retiring_sessions.discard)
        receiver.cancel()
        await asyncio.gather(receiver, return_exceptions=True)
        with closing(Store(store.path, store.owner_id, readonly=True)) as reader:
            assert all(
                read(reader.db, stream, start=NOW, end=NOW + 1)[0]["source"] == "websocket"
                for stream in streams
            )
    finally:
        receiver.cancel()
        await asyncio.gather(receiver, return_exceptions=True)
        await radar.close()


async def test_two_combined_waves_keep_global_frames_and_deliver_priority_while_merging(
    store, routes, infrastructure
):
    radar, clock, opened, delay = routes
    spots = [instrument(radar, "spot", f"PAIR{i:02}USDT") for i in range(52)]
    linear = instrument(radar, "linear", "OTHERUSDT")
    pinned = (spots[0], linear)
    owner = store.snapshot()
    settings = store.update(
        owner.revision,
        owner.settings.changed(watchlist=pinned, active_detectors=("price",), alert_detectors=("price",)),
    ).settings
    controller = Controller(infrastructure, store, radar)
    followed = {*spots, linear}
    radar.followed_instruments = lambda: followed
    for stream in (
        f"{item}/{tf}"
        for item in [*spots, linear]
        for tf in (("1m", "3m", "5m", "15m") if item in pinned else ("5m", "15m"))
    ):
        tf = stream.rsplit("/", 1)[1]
        seed_window(store, stream, NOW - int(tf[:-1]) * 60_000)
    transition = None
    paid = {}
    sent = 0

    async def ack(*args, **kwargs):
        nonlocal sent
        clock[0] += 120
        sent += 1
        return SimpleNamespace(message_id=sent)

    context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock(side_effect=ack)))

    async def publish_wave(close, frames, price):
        clock[0] = close + 2000
        expected = {}
        for item, tf in frames:
            market, symbol = item.split("/")
            start = close - int(tf[:-1]) * 60_000
            frame = message(
                tf,
                symbol,
                start=start,
                open=100,
                high=max(101, price),
                low=99,
                close=price,
                volume=20,
                turnover=12000,
            )
            matches = [
                socket
                for socket in opened
                if not socket.closed and socket.market == market and frame["topic"] in socket.topics
            ]
            assert matches, (item, tf)
            for socket in matches:
                await socket.publish(frame)
            expected[(f"{item}/{tf}", start)] = (100, max(101, price), 99, price, 20, 12000)
        async with asyncio.timeout(10):
            while not all(start in radar.sources.windows.get(stream, {}) for stream, start in expected):
                await asyncio.sleep(0.01)
        paid.update(expected)

    async def deliver_wave():
        assert controller.history.count("pending:telegram:") > 0
        for _ in range(10):
            clock[0] += 2000  # Allow the existing two-second coalescing timer to mature.
            await controller.deliver(context)
            if not controller.history.count("pending:telegram:"):
                break
        assert controller.history.count("pending:telegram:") == 0

    base = [(item, tf) for item in [*spots, linear] for tf in ("5m", "15m")]
    fast = [(item, tf) for item in pinned for tf in ("1m", "3m")]
    try:
        await radar.reconcile(settings)
        await wait_condition(lambda: all(radar._subscription_ready(name) for name in radar._groups))
        original_base = {name: task for name, task in radar._sessions.items() if ":auto:" not in name}
        await publish_wave(NOW, [*base, *fast], 106)
        await deliver_wave()
        first = store.get_runtime("telegram_ack_slo")
        assert first["measured_acks"] >= 2 and first["late_acks"] == 0
        assert sent > first["measured_acks"]  # Ordinary alerts shared this wave.

        for minute in range(1, 15):
            quiet = [(item, "1m") for item in pinned]
            if minute % 3 == 0:
                quiet += [(item, "3m") for item in pinned]
            if minute % 5 == 0:
                quiet += [(item, "5m") for item in [*spots, linear]]
            await publish_wave(NOW + minute * 60_000, quiet, 106)
        followed.intersection_update([*spots[:25], linear])
        delay.append("cw40")
        transition = asyncio.create_task(radar.reconcile(settings))
        await wait_condition(lambda: len(opened) == len(original_base) + 4 and opened[-1].waiting.is_set())
        replacement = opened[-1]
        await publish_wave(NOW + 15 * 60_000, [*base, *fast], 118)
        assert not replacement.closed and not transition.done()
        await replacement.acknowledge(True)
        await transition
        await deliver_wave()
        final = store.get_runtime("telegram_ack_slo")
        assert final["measured_acks"] - first["measured_acks"] >= 2
        assert final["measured_acks"] == final["admitted_priority_alerts"] == final["acked_tracked_alerts"]
        assert final["late_acks"] == 0 and final["max_lag_ms"] <= 60_000
        assert len(paid) == 362
        assert all(item["state"] == "DELIVERED" for _, item in controller.history.items("outbox:telegram:"))
        assert all(radar._sessions.get(name) is task for name, task in original_base.items())
        with closing(Store(store.path, store.owner_id, readonly=True)) as reader:
            for (stream, start), expected in paid.items():
                (candle,) = read(reader.db, stream, start=start, end=start + 1)
                assert (
                    tuple(candle[key] for key in ("open", "high", "low", "close", "volume", "turnover"))
                    == expected
                )
                assert candle["source"] == "websocket"
    finally:
        if transition is not None and not transition.done():
            transition.cancel()
            await asyncio.gather(transition, return_exceptions=True)
        await radar.close()
