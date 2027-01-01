import asyncio
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ConnectTimeout, PoolTimeout, ReadTimeout, WriteTimeout
from telegram import MessageEntity
from telegram.error import Forbidden, NetworkError, RetryAfter, TimedOut

from cryptowatcher.config import InstrumentProfile, OwnerSettings
from cryptowatcher.detectors import FORMULAS, Detection, evaluate
from cryptowatcher.events import EventEngine
from cryptowatcher.render import notification_text
from cryptowatcher.sources import Candle
from cryptowatcher.storage import StateError, Store, encode
from cryptowatcher.telegram_delivery import TelegramDelivery

NOW = 1_800_000_000_000


def window(now=NOW, tf="1m", close=102, turnover=1200):
    step = int(tf[:-1]) * 60_000
    return [
        Candle.parse(
            [
                now - (24 - i) * step,
                100,
                max(101, close) if i == 23 else 101,
                min(99, close) if i == 23 else 99,
                close if i == 23 else 100,
                1,
                turnover if i == 23 else 400,
            ],
            tf,
            "websocket",
            now,
            now,
        )
        for i in range(24)
    ]


def selected(*families):
    def detector(family, candles, *args):
        if family in families:
            return evaluate(family, candles, *args)
        return Detection(family, False, "NEUTRAL", 0, {}, ())

    return detector


@pytest.fixture
def state(tmp_path):
    store = Store(tmp_path / "radar.db", 233382575)
    store.initialize(OwnerSettings())
    yield store
    store.close()


def observe(engine, now=NOW, tf="1m", close=102, *, live=True, market="spot"):
    engine.observe(f"{market}/BTCUSDT/{tf}", window(now, tf, close), 1e6, 0.01, now, live=live)


def candidate(history):
    bindings = history.items("pending:telegram:")
    return history.get("outbox:telegram:" + bindings[0][1]["delivery_id"])


def delivery(state):
    return TelegramDelivery(
        state,
        state.owner_id,
        lambda event, outbox, now: event["event_id"] + ":" + outbox["reason"],
        lambda event: None,
    )


def test_instrument_alert_timeframes_do_not_disable_market_observations(state):
    owner = state.snapshot()
    state.update(
        owner.revision, owner.settings.with_instrument_profile("spot/BTCUSDT", InstrumentProfile(("5m",)))
    )
    engine = EventEngine(state, selected("composite"))
    observe(engine)
    (legacy_timeframe_event,) = engine.history.events()
    assert legacy_timeframe_event["timeframe"] == "1m"
    assert (
        engine.history.get("decision:telegram:" + legacy_timeframe_event["event_id"])["reason"]
        == "timeframe_silent"
    )
    assert not engine.history.items("pending:telegram:")
    observe(engine, tf="5m")
    followup = candidate(engine.history)
    assert followup["notification_state"]["timeframes"] == ["5m"]
    observe(engine, market="linear")
    assert len(engine.history.items("pending:telegram:")) == 2


def test_atomic_history_identity_markets_settings_and_inputs(state):
    engine = EventEngine(state)
    observe(engine)
    history = engine.history
    events = history.events()
    assert {e["detector_id"] for e in events} == {"price", "turnover", "breakout", "composite"}
    assert all(
        e["candle_close"] == 102 and e["settings_revision"] == 1 and e["reference_time_ms"] == NOW
        for e in events
    )
    assert all(e["trading_authorized"] is False and e["model_invoked"] is False for e in events)
    assert all("source_inputs" not in e and "continuation_threshold_pct" not in e for e in events)
    rows = state.db.execute("SELECT count(*) FROM runtime").fetchone()[0]
    observe(engine)
    assert state.db.execute("SELECT count(*) FROM runtime").fetchone()[0] == rows
    observe(engine, market="linear")
    assert len(history.events()) == 8
    assert len(history.items("active:")) == 4  # Directional/neutral, independent markets.
    before = state.snapshot()
    state.update(before.revision, before.settings.changed(price_move_min=1.5))
    observe(engine)
    assert all(e["settings_revision"] == 1 for e in history.events())
    observe(engine, NOW + 60_000)
    assert {e["settings_revision"] for e in history.events()} == {1, 2}
    assert history.get("event:" + events[0]["event_id"] + ":0000000001") == events[0]


def test_observation_context_is_resolved_once_only_for_new_events_and_keeps_every_family_snapshot(state):
    calls = []
    context = {"ticker": {"available_at_ms": NOW}, "instrument": {"tick_size": 0.01}}
    enrichment = {"state": "DISABLED", "optional": True, "detector_input": False}

    def provide():
        calls.append(NOW)
        return context, enrichment

    silent = EventEngine(state, selected())
    prior = NOW - 60_000
    silent.observe("spot/BTCUSDT/1m", window(prior), 1e6, 0.01, prior, live=True, context_provider=provide)
    assert not calls and not silent.history.events()
    engine = EventEngine(state)
    engine.observe("spot/BTCUSDT/1m", window(), 1e6, 0.01, NOW, live=True, context_provider=provide)
    events = engine.history.events()
    assert len(events) == 4 and calls == [NOW]
    assert all(e["source_context"] == context and e["enrichment"] == enrichment for e in events)
    engine.observe("spot/BTCUSDT/1m", window(), 1e6, 0.01, NOW, live=True, context_provider=provide)
    assert calls == [NOW] and engine.history.events() == events


@pytest.mark.parametrize("bounded", [False, True])
def test_context_provider_failure_or_ambiguous_input_preserves_the_whole_transaction(state, bounded):
    if bounded:
        from cryptowatcher.market_storage import enable

        enable(state.db)
        state.bounded = True
    engine = EventEngine(state)

    def saved():
        return {
            name: sorted(repr(tuple(row)) for row in state.db.execute('SELECT * FROM "' + name + '"'))
            for (name,) in state.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

    def fail():
        raise RuntimeError("context unavailable")

    before = saved()
    with pytest.raises(RuntimeError):
        engine.observe("spot/BTCUSDT/1m", window(), 1e6, 0.01, NOW, live=True, context_provider=fail)
    assert saved() == before
    with pytest.raises(ValueError):
        engine.observe(
            "spot/BTCUSDT/1m", window(), 1e6, 0.01, NOW, live=True, source_context={}, context_provider=fail
        )
    assert saved() == before


def test_transaction_failure_rolls_back_event_episode_and_outbox(state, monkeypatch):
    engine = EventEngine(state)
    original = engine.history.put

    def fail(key, value):
        if key.startswith("outbox:"):
            raise sqlite3.OperationalError("injected full disk")
        original(key, value)

    monkeypatch.setattr(engine.history, "put", fail)
    with pytest.raises(sqlite3.OperationalError):
        observe(engine)
    assert (
        not engine.history.events()
        and not engine.history.items("active:")
        and not engine.history.items("pending:")
    )


def test_detector_fault_isolated_and_secret_safe(state):
    def fault(family, *args):
        if family == "price":
            raise ValueError("sensitive injected details")
        return evaluate(family, *args)

    engine = EventEngine(state, fault)
    observe(engine)
    assert any(e["detector_id"] == "composite" for e in engine.history.events())
    errors = engine.history.diagnostics()["detector_errors"]
    assert errors["diagnostic:spot/BTCUSDT/1m:price"]["reason"] == "ValueError"
    assert "sensitive" not in str(errors)


async def test_coalesce_escalation_success_baseline_and_restart(state):
    engine = EventEngine(state, selected("price", "composite"))
    settings = state.snapshot()
    state.update(settings.revision, settings.settings.changed(alert_detectors=("price", "composite")))
    observe(engine)
    history = engine.history
    assert len(history.items("pending:telegram:")) == 1
    first = candidate(history)
    assert len(first["event_ids"]) == 2
    assert history.get("episode-head:" + first["episode_id"])["last_notified"] is None
    transport = delivery(state)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=3)))
    await transport.send_due(bot, NOW + 1999)
    bot.send_message.assert_not_called()
    await transport.send_due(bot, NOW + 2000)
    receipt = history.get("outbox:telegram:" + first["delivery_id"])
    assert receipt["state"] == "DELIVERED" and receipt["attempts"][-1]["message_id"] == 3
    assert receipt["event_ids"] == first["event_ids"]
    assert {"episode_snapshot", "notification_state", "text", "text_entities"}.isdisjoint(receipt)
    assert (
        history.get("episode-head:" + first["episode_id"])["last_notified"]["delivery_id"]
        == first["delivery_id"]
    )
    observe(engine, NOW + 60_000)
    assert not history.items("pending:telegram:")  # Unchanged signal adds neither research nor another alert.
    observe(engine, NOW + 120_000)
    observe(engine, NOW + 180_000, tf="3m")
    escalation = candidate(history)
    assert escalation["reason"] == "new_timeframe"
    reopened = Store(state.path, state.owner_id)
    try:
        engine2 = EventEngine(reopened)
        assert engine2.history.get("outbox:telegram:" + escalation["delivery_id"]) == escalation
        assert engine2.history.events()
    finally:
        reopened.close()


def test_forced_closure_and_two_complete_bars_rearm(state):
    engine = EventEngine(state, selected("composite"))
    observe(engine)
    for minutes in range(1, 61):
        observe(engine, NOW + minutes * 60_000)
    history = engine.history
    episodes = [
        history.get("episode-head:" + row[0])
        for row in state.db.execute("SELECT episode_id FROM radar_movement")
    ]
    assert any(e.get("close_reason") == "max_lifetime" for e in episodes)
    assert not history.items("active:")
    assert [card["market_observation_ms"] for card in history.events()] == [NOW]
    observe(engine, NOW + 61 * 60_000, close=100)
    observe(engine, NOW + 62 * 60_000, close=100)
    observe(engine, NOW + 63 * 60_000)
    assert len(history.items("active:")) == 1
    assert history.events(1)[0]["live"] is True
    engine.tick(NOW + 65 * 60_000)
    assert not history.items("active:")  # Two longest-TF periods of inactivity.


def test_historical_and_stale_inputs_never_create_live_episode_or_notification(state):
    engine = EventEngine(state, selected("composite"))
    observe(engine, live=False)
    assert not engine.history.events()
    assert not engine.history.items("active:") and not engine.history.items("pending:")
    old = window()
    engine.observe("linear/BTCUSDT/1m", old, 1e6, 0.01, NOW + 60_001, live=True)
    assert not engine.history.events()
    assert not engine.history.items("active:")
    assert not state.db.execute("SELECT 1 FROM radar_digest_signal").fetchone()
    assert not state.db.execute("SELECT 1 FROM radar_movement").fetchone()
    observe(engine)
    observe(engine)
    assert len(engine.history.events()) == len(engine.history.items("pending:telegram:")) == 1


def test_two_complete_recovered_non_signal_bars_rearm_after_restart(state):
    engine = EventEngine(state, selected("composite"))
    observe(engine)
    engine.tick(NOW + 120_000)
    assert not engine.history.items("active:")
    reopened = Store(state.path, state.owner_id)
    try:
        restarted = EventEngine(reopened, selected("composite"))
        # Persisted window proves the two intervening bars did not satisfy the condition.
        restarted.observe("spot/BTCUSDT/1m", window(NOW + 180_000), 1e6, 0.01, NOW + 180_000, live=True)
        event = restarted.history.events(1)[0]
        assert event["live"] and event["rearm_from_complete_sources"]
        assert len(restarted.history.items("active:")) == 1
    finally:
        reopened.close()


async def test_independent_alert_after_completed_movement_uses_its_telegram_buttons(state):
    from cryptowatcher.render import live_alert_keyboard, notification_text

    snapshot = state.snapshot()
    state.update(
        snapshot.revision, snapshot.settings.changed(active_detectors=("price",), alert_detectors=("price",))
    )
    engine = EventEngine(state, selected("price"))
    transport = TelegramDelivery(state, state.owner_id, notification_text, live_alert_keyboard)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=5)))

    observe(engine)
    await transport.send_due(bot, NOW + 2_000)
    first = bot.send_message.await_args
    assert first.kwargs["reply_markup"].inline_keyboard[-1][0].text == "📋 Подробнее"
    assert "Новое движение цены" not in first.args[1]
    engine.tick(NOW + 120_000)
    assert not engine.history.items("active:")

    rearmed_at = NOW + 180_000
    observe(engine, rearmed_at)
    event = engine.history.events(1)[0]
    assert event["rearm_from_complete_sources"]
    await transport.send_due(bot, rearmed_at + 2_000)
    latest = bot.send_message.await_args
    assert "⚡ Новое движение цены\n• Предыдущее движение завершено" in latest.args[1]
    markup = latest.kwargs["reply_markup"].inline_keyboard
    assert [[item.text for item in row] for row in markup] == [
        ["Открыть Bybit ↗"],
        ["📌 Закрепить", "🔕 Заглушить"],
        ["Подробнее"],
    ]
    assert markup[0][0].url.endswith("/trade/spot/BTC/USDT")
    assert markup[-1][0].callback_data == "ui:freshnessterms"


def test_signal_and_movement_do_not_create_research_history(state):
    engine = EventEngine(state, selected("composite"))
    observe(engine)
    card = engine.history.events(1)[0]
    assert "settings_snapshot" not in card and "source_inputs" not in card
    assert engine.history.get("event-head:" + card["event_id"]) == card
    assert engine.history.get("episode-head:" + card["episode_id"])["state"] == "ACTIVE"
    for prefix in ("event:", "event-head:", "episode:", "episode-event:", "history:"):
        assert state.count_runtime("radar:v1:" + prefix) == 0


@pytest.mark.parametrize("muted", [False, True])
def test_alert_toggle_mute_preserve_all_history(state, muted):
    if muted:
        state.mute("spot/BTCUSDT", (NOW + 3_600_000) / 1000)
    else:
        state.set_enabled(False)
    engine = EventEngine(state)
    observe(engine)
    assert engine.history.events() and not engine.history.items("pending:")


@pytest.mark.parametrize(
    ("market", "price", "direction", "label", "boundary_label", "url"),
    [
        ("spot", 106, "UP", "максимума", "Верхняя", "https://www.bybit.com/trade/spot/BTC/USDT"),
        ("linear", 94, "DOWN", "минимума", "Нижняя", "https://www.bybit.com/trade/usdt/BTCUSDT"),
    ],
)
async def test_real_breakout_alert_explains_boundary_and_freezes_retry(
    state, market, price, direction, label, boundary_label, url
):
    from cryptowatcher.render import live_alert_keyboard, notification_entities

    snapshot = state.snapshot()
    state.update(
        snapshot.revision,
        snapshot.settings.changed(active_detectors=("breakout",), alert_detectors=("breakout",)),
    )
    engine = EventEngine(state)
    observe(engine, close=price, market=market)
    item = candidate(engine.history)
    event = engine.history.events()[0]
    assert event["detector_id"] == "breakout" and event["direction"] == direction
    boundary = event["metrics"]["range_high" if direction == "UP" else "range_low"]
    transport = TelegramDelivery(
        state, state.owner_id, notification_text, live_alert_keyboard, emphasis=notification_entities
    )
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=NetworkError("unknown receipt")))
    await transport.send_due(bot, NOW + 2000)
    first = bot.send_message.await_args
    text = first.args[1]
    assert f"Пробой локального {label}" in text and f"{boundary_label} граница — {boundary:g} USDT" in text
    assert f"{price} USDT" in text and "Сценарий для" not in text
    assert len(text.encode("utf-16-le")) // 2 < 4096
    assert first.kwargs["entities"]
    assert url in {b.url for row in first.kwargs["reply_markup"].inline_keyboard for b in row}
    bot.send_message.side_effect = None
    bot.send_message.return_value = SimpleNamespace(message_id=7)
    await transport.send_due(bot, NOW + 4000)
    assert bot.send_message.await_args.args[1] == text
    assert [entity.to_dict() for entity in bot.send_message.await_args.kwargs["entities"]] == [
        entity.to_dict() for entity in first.kwargs["entities"]
    ]
    assert engine.history.get("outbox:telegram:" + item["delivery_id"])["state"] == "DELIVERED"


async def test_retry_after_network_permanent_and_success_are_durable(state):
    engine = EventEngine(state, selected("composite"))
    observe(engine)
    first = candidate(engine.history)
    transport = delivery(state)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=RetryAfter(4)))
    await transport.send_due(bot, NOW + 2000)
    current = candidate(engine.history)
    assert current["state"] == "RETRY" and current["next_attempt_ms"] == NOW + 6000
    assert engine.history.get("episode-head:" + first["episode_id"])["last_notified"] is None
    bot.send_message.side_effect = NetworkError("redacted fixture")
    await transport.send_due(bot, NOW + 6000)
    assert candidate(engine.history)["attempts"][-1]["acknowledgement"] == "UNKNOWN"
    bot.send_message.side_effect = Forbidden("blocked")
    await transport.send_due(bot, NOW + 11_000)
    assert engine.history.get("target:telegram")["state"] == "BLOCKED"
    transport.resume()
    bot.send_message.side_effect = None
    bot.send_message.return_value = SimpleNamespace(message_id=7)
    await transport.send_due(bot, NOW + 12_000)
    completed = engine.history.get("outbox:telegram:" + first["delivery_id"])
    assert completed["state"] == "DELIVERED" and completed["attempts"][-1]["message_id"] == 7
    assert len(set(call.args[1] for call in bot.send_message.call_args_list)) == 1
    assert len(engine.history.events()) == 1


@pytest.mark.parametrize(
    ("cause", "phase"),
    [
        (None, "UNKNOWN"),
        (PoolTimeout, "POOL"),
        (ConnectTimeout, "CONNECT"),
        (WriteTimeout, "WRITE"),
        (ReadTimeout, "READ"),
    ],
)
async def test_timeout_preserves_only_safe_transport_details(state, monkeypatch, cause, phase):
    engine = EventEngine(state, selected("composite"))
    observe(engine)
    send_times = iter([10_000_000, 15_000_000])
    monkeypatch.setattr("cryptowatcher.telegram_delivery.time.monotonic_ns", lambda: next(send_times))
    from telegram.error import TimedOut

    failure = TimedOut("sensitive transport message")
    if cause is not None:
        failure.__cause__ = cause("sensitive underlying request")
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=failure))
    await delivery(state).send_due(bot, NOW + 2000)
    current = candidate(engine.history)
    assert current["state"] == "RETRY" and current["next_attempt_ms"] == NOW + 4000
    assert current["attempts"][-1] == {
        "acknowledgement": "UNKNOWN",
        "at_ms": NOW + 2000,
        "result": "TimedOut",
        "send_ms": NOW + 2000,
        "failed_ms": NOW + 2000,
        "timeout_elapsed_ms": 5,
        "timeout_phase": phase,
    }


async def test_expiry_config_race_and_unknown_ack_on_restart(state):
    engine = EventEngine(state, selected("composite"))
    observe(engine)
    original = candidate(engine.history)
    original["state"] = "IN_FLIGHT"
    original["attempts"].append({"at_ms": NOW + 2000, "result": "IN_FLIGHT"})
    with state.db:
        engine.history.put("outbox:telegram:" + original["delivery_id"], original)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=3)))
    observe(engine, NOW + 60_000)  # Continuous condition keeps its episode active during delivery outage.
    await delivery(state).send_due(bot, NOW + 60_001)
    completed = engine.history.get("outbox:telegram:" + original["delivery_id"])
    assert completed["state"] == "EXPIRED_LIVE"
    assert completed["attempts"][-1]["result"] == "AMBIGUOUS_AFTER_RESTART"
    bot.send_message.assert_not_called()

    observe(engine, NOW + 120_000)
    observe(engine, NOW + 180_000, tf="3m")  # Closed TF boundary, meaningful update.
    current = candidate(engine.history)
    snapshot = state.snapshot()
    state.update(snapshot.revision, snapshot.settings.changed(price_move_min=3))
    await delivery(state).send_due(bot, NOW + 182_000)
    assert (
        engine.history.get("outbox:telegram:" + current["delivery_id"])["state"] == "OBSOLETE_CONFIGURATION"
    )
    bot.send_message.assert_not_called()


async def test_strength_boundary_new_family_and_send_time_settings_race(state):
    engine = EventEngine(state, selected("price", "composite"))
    s = state.snapshot()
    state.update(s.revision, s.settings.changed(alert_detectors=("price", "composite")))
    engine.observe("spot/BTCUSDT/1m", window(turnover=400), 1e6, 0.01, NOW, live=True)
    transport = delivery(state)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)))
    await transport.send_due(bot, NOW + 2000)
    observe(engine, NOW + 60_000)
    assert candidate(engine.history)["reason"] == "new_detector"
    await transport.send_due(bot, NOW + 62_000)
    observe(engine, NOW + 120_000, close=103)
    assert candidate(engine.history)["reason"] == "strengthening"  # Exactly 1.5 of notified price strength.

    async def changing(*args, **kwargs):
        snapshot = state.snapshot()
        state.update(snapshot.revision, snapshot.settings.changed(price_move_min=4))
        return SimpleNamespace(message_id=2)

    bot.send_message.side_effect = changing
    queued = candidate(engine.history)
    await transport.send_due(bot, NOW + 122_000)
    completed = engine.history.get("outbox:telegram:" + queued["delivery_id"])
    assert completed["state"] == "DELIVERED_PRIOR_SETTINGS"
    episode = engine.history.get("episode-head:" + queued["episode_id"])
    assert episode["last_notified"]["settings_revision"] != state.snapshot().revision


@pytest.mark.parametrize("timeframes", [("3m",), ("3m", "5m")])
async def test_confirmation_during_send_gets_followup_with_frozen_revisions(state, timeframes):
    engine = EventEngine(state, selected("composite"))
    observe(engine)
    first = candidate(engine.history)
    original = engine.history.get("event:" + first["event_ids"][0] + ":0000000001")
    with state.db:
        engine.history.version(
            "event",
            {
                **original,
                "revision": 2,
                "available_at_ms": NOW + 1000,
                "metrics": {**original["metrics"], "price_return": 999},
            },
        )
    clock = [NOW + 2000]
    transport = TelegramDelivery(
        state,
        state.owner_id,
        lambda event, outbox, now: f"{event['revision']}:{event['metrics']['price_return']:g}",
        lambda event: None,
        engine.reconcile_notifications,
    )

    async def interleaved(*args, **kwargs):
        assert not state.db.in_transaction
        for index, tf in enumerate(timeframes):
            clock[0] = NOW + 3000 + index
            engine.observe("spot/BTCUSDT/" + tf, window(tf=tf), 1e6, 0.01, clock[0], live=True)
        clock[0] = NOW + 4000
        return SimpleNamespace(message_id=1)

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=interleaved))
    await transport.send_due(bot, clock[0], clock=lambda: clock[0])
    assert bot.send_message.call_args.args[1].startswith(
        "1:2"
    )  # Later event revision never enters frozen live context.
    followup = candidate(engine.history)
    assert followup["reason"] == "new_timeframe" and followup["delivery_id"] != first["delivery_id"]
    assert followup["event_revisions"] == dict.fromkeys(followup["event_ids"], 1)
    linked = {
        engine.history.get(f"event:{event_id}:0000000001")["timeframe"]: event_id
        for event_id in followup["event_ids"]
    }
    assert set(linked) == set(timeframes)
    clock[0] = NOW + 6000
    bot.send_message.side_effect = None
    bot.send_message.return_value = SimpleNamespace(message_id=2)
    await transport.send_due(bot, clock[0], clock=lambda: clock[0])
    assert not engine.history.items("pending:") and bot.send_message.await_count == 2
    for tf, event_id in linked.items():
        decision = engine.history.get("decision:telegram:" + event_id)
        assert decision["revision"] >= 2
        assert decision["reason"] == ("new_timeframe" if tf == timeframes[-1] else "coalesced")
        assert decision["delivery_id"] == followup["delivery_id"]


async def test_bounded_retry_batch_does_not_starve_later_ready_delivery(state):
    engine = EventEngine(state, selected("composite"))
    for i in range(25):
        engine.observe(f"spot/TOKEN{i}USDT/1m", window(), 1e6, 0.01, NOW, live=True)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=RetryAfter(20)))
    transport = delivery(state)
    await transport.send_due(bot, NOW + 2000)
    assert bot.send_message.await_count == 20
    bot.send_message.side_effect = None
    bot.send_message.return_value = SimpleNamespace(message_id=1)
    await transport.send_due(bot, NOW + 3000)
    assert bot.send_message.await_count == 25
    assert len(engine.history.items("pending:")) == 20


async def test_priority_arrival_during_ordinary_timeout_gets_the_next_send(state):
    engine = EventEngine(state, selected("composite"), watchlist_priority=lambda now: ("spot/PRIORITYUSDT",))
    for offset, symbol in enumerate(("FIRSTUSDT", "SECONDUSDT")):
        engine.observe(f"spot/{symbol}/1m", window(), 1e6, 0.01, NOW + offset, live=True)
    clock = [NOW + 5000]
    sends = []

    async def send(owner, symbol, **options):
        assert not state.db.in_transaction
        sends.append(symbol)
        if symbol == "FIRSTUSDT":
            engine.observe("spot/PRIORITYUSDT/1m", window(), 1e6, 0.01, NOW + 6000, live=True)
            clock[0] = NOW + 14_208
            raise TimedOut()
        clock[0] += 100 if symbol == "PRIORITYUSDT" else 46_000
        return SimpleNamespace(message_id=len(sends))

    transport = TelegramDelivery(
        state, state.owner_id, lambda event, item, now: event["symbol"], lambda e: None
    )
    await transport.send_due(SimpleNamespace(send_message=send), clock[0], clock=lambda: clock[0])
    assert sends == ["FIRSTUSDT", "PRIORITYUSDT", "SECONDUSDT"]
    (sent,) = (item for _, item in engine.history.items("outbox:telegram:") if item["priority"])
    assert sent["state"] == "DELIVERED" and sent["completed_ms"] - NOW == 14_308
    assert sent["attempts"][-1]["result"] == "ACKNOWLEDGED"
    retry = candidate(engine.history)
    assert retry["state"] == "RETRY" and retry["attempts"][0]["acknowledgement"] == "UNKNOWN"


@pytest.mark.parametrize("interrupted", [False, True])
async def test_same_episode_priority_update_bypasses_frozen_ordinary_attempt(state, interrupted):
    engine = EventEngine(state, selected("composite"))
    observe(engine, tf="5m")
    first = candidate(engine.history)
    send = AsyncMock(side_effect=asyncio.CancelledError() if interrupted else RetryAfter(120))
    bot = SimpleNamespace(send_message=send)
    if interrupted:
        with pytest.raises(asyncio.CancelledError):
            await delivery(state).send_due(bot, NOW + 2_000)
    else:
        await delivery(state).send_due(bot, NOW + 2_000)
    first_key = "outbox:telegram:" + first["delivery_id"]
    frozen = engine.history.get(first_key)
    assert not frozen["priority"] and frozen["state"] == ("IN_FLIGHT" if interrupted else "RETRY")

    with closing(Store(state.path, state.owner_id)) as writer:
        restarted = EventEngine(writer, selected("composite"))
        update_close = NOW + 60_000
        observe(restarted, update_close, tf="1m")
        observe(restarted, update_close, tf="1m")  # Duplicate source cannot create another admission.
        (priority,) = [value for _, value in restarted.history.items("outbox:telegram:") if value["priority"]]
        assert priority["priority_predecessor_id"] == first["delivery_id"]
        assert priority["reason"] == "new_timeframe" and priority["priority_close_ms"] == update_close
        assert restarted.history.get(first_key) == frozen

        send.reset_mock(side_effect=True)
        send.return_value = SimpleNamespace(message_id=2)
        transport = delivery(writer)
        await transport.send_due(bot, update_close + 1_999)
        send.assert_not_called()  # The due restart receipt cannot take the first slot.
        await transport.send_due(bot, update_close + 2_000)
        assert send.await_args_list[0].args[1].endswith(":new_timeframe")
        acknowledged = restarted.history.get("outbox:telegram:" + priority["delivery_id"])
        assert acknowledged["ack_slo"]["state"] == "ON_TIME"
        assert acknowledged["ack_slo"]["lag_ms"] == 2_000
        if not interrupted:
            assert send.await_count == 1
            await transport.send_due(bot, NOW + 122_000)
        assert send.await_count == 2 and send.await_args_list[1].args[1] == frozen["text"]
        receipt = restarted.history.get(first_key)
        assert receipt["state"] == "DELIVERED"
        assert receipt["attempts"][0]["result"] == (
            "AMBIGUOUS_AFTER_RESTART" if interrupted else "RetryAfter"
        )
        episode = restarted.history.get("episode-head:" + first["episode_id"])
        assert episode["last_notified"]["delivery_id"] == priority["delivery_id"]
        assert episode["last_notified"]["timeframes"] == ["1m", "5m"]
        assert episode["pending_notification"] is None
        assert not restarted.history.items("pending:telegram:")
        assert writer.get_runtime("telegram_ack_slo")["admitted_priority_alerts"] == 1


async def test_repeated_confirmation_does_not_promote_pending_ordinary_signal(state):
    followed = set()
    settings = state.snapshot()
    state.update(settings.revision, settings.settings.changed(alert_detectors=("price", "composite")))
    active_families = ["price", "composite"]
    engine = EventEngine(state, lambda *args: selected(*active_families)(*args))
    observe(engine, tf="5m")
    active_families[:] = ["composite"]
    engine.observe("spot/BTCUSDT/1m", window(), 1e6, 0.01, NOW + 1_000, live=True)
    first = candidate(engine.history)
    assert first["notification_state"]["timeframes"] == ["1m", "5m"]
    assert first["notification_state"]["families"] == ["composite", "price"]
    followed.add(first["episode_id"])
    send = AsyncMock(side_effect=RetryAfter(120))
    await delivery(state).send_due(SimpleNamespace(send_message=send), NOW + 2_000)
    active_families[:] = ["price"]
    observe(engine, NOW + 60_000)
    confirmation = engine.history.events(1)[0]
    assert confirmation["episode_id"] == first["episode_id"] and confirmation["detector_id"] == "price"
    assert engine.history.get("decision:telegram:" + confirmation["event_id"])["reason"] == "delivery_pending"
    assert not engine.history.items("pending:telegram:!:")
    assert state.get_runtime("telegram_ack_slo") is None


async def test_failed_priority_successor_leaves_ordinary_retry_serviceable(state):
    followed = set()
    engine = EventEngine(state, selected("composite"))
    observe(engine, tf="5m")
    first = candidate(engine.history)
    followed.add(first["episode_id"])
    send = AsyncMock(side_effect=[RetryAfter(120), RetryAfter(180), SimpleNamespace(message_id=3)])
    bot = SimpleNamespace(send_message=send)
    transport = delivery(state)
    await transport.send_due(bot, NOW + 2_000)
    observe(engine, NOW + 60_000, tf="1m")
    await transport.send_due(bot, NOW + 62_000)
    await transport.send_due(bot, NOW + 122_000)
    assert [call.args[1].split(":")[-1] for call in send.await_args_list] == [
        "first_detection",
        "new_timeframe",
        "first_detection",
    ]
    await transport.send_due(bot, NOW + 242_000)  # Priority renewal has expired.
    ordinary = engine.history.get("outbox:telegram:" + first["delivery_id"])
    assert ordinary["state"] == "DELIVERED"
    assert (
        engine.history.get("episode-head:" + first["episode_id"])["last_notified"]["delivery_id"]
        == first["delivery_id"]
    )
    assert not engine.history.items("pending:telegram:")


async def test_priority_ack_reconciles_next_update_while_ordinary_retry_is_still_pending(state):
    followed = set()
    engine = EventEngine(state, selected("composite"))
    observe(engine, tf="15m")
    ordinary = candidate(engine.history)
    followed.add(ordinary["episode_id"])
    close = NOW + 180_000
    clock = [NOW + 2_000]
    sent = []

    async def send(owner, timeframe, **options):
        sent.append(timeframe)
        if len(sent) == 1:
            raise RetryAfter(250)
        if sent == ["15m", "1m"]:
            clock[0] = close + 3_000
            engine.observe("spot/BTCUSDT/3m", window(close, "3m"), 1e6, 0.01, clock[0], live=True)
            clock[0] = close + 4_000
        return SimpleNamespace(message_id=len(sent))

    transport = TelegramDelivery(
        state,
        state.owner_id,
        lambda event, outbox, now: event["timeframe"],
        lambda event: None,
        engine.reconcile_notifications,
    )
    bot = SimpleNamespace(send_message=send)
    await transport.send_due(bot, clock[0], clock=lambda: clock[0])
    observe(engine, close, tf="1m")
    clock[0] = close + 2_000
    await transport.send_due(bot, clock[0], clock=lambda: clock[0])
    (binding,) = engine.history.items("pending:telegram:!:")
    successor = engine.history.get("outbox:telegram:" + binding[1]["delivery_id"])
    assert successor["priority_predecessor_id"] == ordinary["delivery_id"]
    assert successor["priority_close_ms"] == close
    clock[0] = close + 6_000
    await transport.send_due(bot, clock[0], clock=lambda: clock[0])
    clock[0] = NOW + 252_000
    await transport.send_due(bot, clock[0], clock=lambda: clock[0])
    assert sent == ["15m", "1m", "3m", "15m"]
    episode = engine.history.get("episode-head:" + ordinary["episode_id"])
    assert episode["last_notified"]["delivery_id"] == successor["delivery_id"]
    assert not engine.history.items("pending:telegram:")


@pytest.mark.parametrize("lag", [59_000, 60_000, 61_000])
async def test_ack_deadline_uses_candle_close_and_survives_retry_reopen(state, lag):
    from contextlib import closing

    from cryptowatcher.diagnostics import snapshot
    from cryptowatcher.priority_ack import MINUTE_MS, initialize
    from cryptowatcher.priority_ack import snapshot as ack_snapshot
    from cryptowatcher.priority_ack import window as ack_window
    from cryptowatcher.telegram_views import diagnostic_summary

    start = NOW // MINUTE_MS * MINUTE_MS
    with state.db:
        initialize(state, start)
    engine = EventEngine(state, selected("composite"), watchlist_priority=lambda now: ("spot/BTCUSDT",))
    engine.observe("spot/BTCUSDT/1m", window(), 1e6, 0.01, NOW + 3000, live=True)
    queued = candidate(engine.history)
    assert queued["priority"] is True
    now = NOW + 5000

    async def reject(*args, **kwargs):
        nonlocal now
        now = NOW + 5500
        raise RetryAfter(1)

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=reject))
    await delivery(state).send_due(bot, now, clock=lambda: now)
    assert candidate(engine.history)["state"] == "RETRY"
    expected = "LATE" if lag > 60_000 else "ON_TIME"

    now = NOW + 6500

    async def acknowledge(*args, **kwargs):
        nonlocal now
        now = NOW + lag
        return SimpleNamespace(message_id=2)

    bot.send_message.side_effect = acknowledge
    with closing(Store(state.path, state.owner_id)) as writer:
        await delivery(writer).send_due(bot, now, clock=lambda: now)
        await delivery(writer).send_due(bot, now, clock=lambda: now)
        assert writer.get_runtime("telegram_delivery")["ack_slo"]["state"] == expected
        timing = writer.get_runtime("telegram_delivery")["ack_slo"]
        assert timing["detection_ms"] == NOW + 3000
        assert timing["receipt_ms"] == queued["priority_receipt_ms"]
        assert timing["first_send_ms"] == NOW + 5000
        assert timing["last_send_ms"] == NOW + 6500
        assert timing["attempts"] == 2
        engine = EventEngine(
            writer, selected("composite"), watchlist_priority=lambda at: ("spot/BTCUSDT", "spot/NOREPLYUSDT")
        )
        engine.observe("spot/OTHERUSDT/1m", window(NOW + 60_000), 1e6, 0.01, NOW + 62_000, live=True)
        bot.send_message.side_effect = None
        bot.send_message.return_value = SimpleNamespace(message_id=3)
        await delivery(writer).send_due(bot, NOW + 64_000)
        engine.observe("spot/NOREPLYUSDT/15m", window(tf="15m"), 1e6, 0.01, NOW + 65_000, live=True)
        unsent = candidate(engine.history)
        await delivery(writer).send_due(bot, NOW + 15 * 60_000 + 1)
        terminal = engine.history.get("outbox:telegram:" + unsent["delivery_id"])
        assert terminal["state"] == "EXPIRED_LIVE" and "ack_slo" not in terminal
    assert bot.send_message.await_count == 3
    with closing(Store(state.path, state.owner_id, readonly=True)) as reader:
        saved = reader.get_runtime("radar:v1:outbox:telegram:" + queued["delivery_id"])
        assert saved["state"] == "DELIVERED"
        assert saved["ack_slo"] == {
            "state": expected,
            "close_ms": NOW,
            "deadline_ms": NOW + 60_000,
            "ack_ms": NOW + lag,
            "lag_ms": lag,
            "previous_attempt_result": "RetryAfter",
            "attempts": 2,
            "receipt_ms": NOW,
            "detection_ms": NOW + 3000,
            "first_send_ms": NOW + 5000,
            "failed_request_ms": 500,
            "retry_wait_ms": 1000,
            "last_send_ms": NOW + 6500,
        }
        diagnostics = snapshot(reader)
        assert diagnostics["telegram_delivery"]["priority"] is False
        slo = diagnostics["telegram_ack_slo"]
        assert slo["admitted_priority_alerts"] == 2
        assert slo["measured_acks"] == slo["acked_tracked_alerts"] == 1
        assert slo["max_lag_ms"] == lag
        assert slo["late_acks"] == int(lag > 60_000)
        if lag > 60_000:
            assert slo["last_late_ack"] == {**saved["ack_slo"], "delivery_id": queued["delivery_id"]}
        assert ("срок нарушен" in diagnostic_summary(diagnostics)) == (lag > 60_000)
        end = start + 3 * MINUTE_MS
        evidence = ack_snapshot(reader, end + MINUTE_MS, deep=True)
        measured = ack_window(evidence, start, end)
        assert measured["state"] == "FAIL"  # An expired priority admission remains in the denominator.
        assert measured["admitted"] == 2 and measured["without_ack"] == 1
        assert measured["on_time"] == int(lag <= 60_000)
        assert measured["late"] == int(lag > 60_000)
        assert measured["max_lag_ms"] == lag


async def test_priority_retry_with_missing_legacy_timestamps_reports_unknown_duration(state):
    engine = EventEngine(state, selected("composite"), watchlist_priority=lambda _: ("spot/BTCUSDT",))
    observe(engine)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=RetryAfter(1)))
    await delivery(state).send_due(bot, NOW + 2000)
    pending = candidate(engine.history)
    with state.db:
        previous = pending["attempts"][0]
        del previous["send_ms"], previous["failed_ms"]
        engine.history.put("outbox:telegram:" + pending["delivery_id"], pending)
    bot.send_message.side_effect = None
    bot.send_message.return_value = SimpleNamespace(message_id=3)
    with closing(Store(state.path, state.owner_id)) as writer:
        await delivery(writer).send_due(bot, NOW + 3000)
        ack = writer.get_runtime("telegram_delivery")["ack_slo"]
        assert ack["state"] == "ON_TIME" and ack["lag_ms"] == 3000
        assert ack["first_send_ms"] is None and ack["last_send_ms"] == NOW + 3000
        assert ack["failed_request_ms"] is None and ack["retry_wait_ms"] is None


@pytest.mark.parametrize("legacy", [False, True])
async def test_promoted_coalesced_priority_uses_the_signalling_close(state, legacy):
    watched = []
    engine = EventEngine(state, selected("composite"), watchlist_priority=lambda now: tuple(watched))
    engine.observe("spot/BTCUSDT/1m", window(NOW - 60_000), 1e6, 0.01, NOW, live=True)
    ordinary = candidate(engine.history)
    assert ordinary["priority"] is False
    watched.append("spot/BTCUSDT")
    engine.observe("spot/BTCUSDT/3m", window(tf="3m"), 1e6, 0.01, NOW + 1000, live=True)
    item = candidate(engine.history)
    assert item["delivery_id"] == ordinary["delivery_id"]
    assert item["priority"] is True and item["priority_close_ms"] == NOW
    assert len(item["event_ids"]) == 2
    if legacy:
        item.pop("priority_close_ms")
        with state.db:
            engine.history.put("outbox:telegram:" + item["delivery_id"], item)
    now = NOW + 2000

    async def send(*args, **kwargs):
        nonlocal now
        now = NOW + 60_000
        return SimpleNamespace(message_id=1)

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=send))
    await delivery(state).send_due(bot, now, clock=lambda: now)
    bot.send_message.assert_awaited_once()
    receipt = engine.history.get("outbox:telegram:" + item["delivery_id"])
    assert receipt["ack_slo"]["close_ms"] == NOW
    assert receipt["ack_slo"]["state"] == "ON_TIME"


async def test_new_priority_minute_close_does_not_expire_behind_longer_priority_windows(state):
    engine = EventEngine(
        state,
        selected("composite"),
        watchlist_priority=lambda now: (
            "spot/ENTRYUSDT",
            "spot/OLDERUSDT",
            "spot/FASTUSDT",
        ),
    )
    for symbol, ready in (("ENTRYUSDT", 16_561), ("OLDERUSDT", 29_786)):
        engine.observe(f"spot/{symbol}/15m", window(tf="15m"), 1e6, 0.01, NOW + ready, live=True)
    clock = [NOW + 32_000]
    calls = []

    async def send(owner, symbol, **options):
        calls.append((symbol, clock[0] - NOW))
        if symbol == "ENTRYUSDT":
            engine.observe("spot/FASTUSDT/1m", window(), 1e6, 0.01, NOW + 35_554, live=True)
            clock[0] = NOW + 38_741
            raise TimedOut()
        clock[0] += 520 if symbol == "FASTUSDT" else 22_000
        return SimpleNamespace(message_id=len(calls))

    transport = TelegramDelivery(
        state, state.owner_id, lambda event, item, now: event["symbol"], lambda e: None
    )
    bot = SimpleNamespace(send_message=send)
    await transport.send_due(bot, clock[0], clock=lambda: clock[0])
    await transport.send_due(bot, clock[0], clock=lambda: clock[0])
    assert calls[:3] == [("ENTRYUSDT", 32_000), ("FASTUSDT", 38_741), ("OLDERUSDT", 39_261)]
    (urgent,) = (
        value
        for _, value in engine.history.items("outbox:telegram:")
        if engine.history.get("event-head:" + value["event_ids"][0])["symbol"] == "FASTUSDT"
    )
    assert urgent["completed_ms"] == NOW + 39_261


async def test_priority_first_retry_does_not_wait_behind_a_new_ordinary_send(state):
    engine = EventEngine(state, selected("composite"), watchlist_priority=lambda now: ("spot/PRIORITYUSDT",))
    clock = [NOW + 29_194]
    engine.observe("spot/PRIORITYUSDT/1m", window(), 1e6, 0.01, NOW + 18_560, live=True)
    engine.observe("spot/ORDINARYUSDT/1m", window(), 1e6, 0.01, NOW + 23_121, live=True)
    sends = []

    async def send(owner, symbol, **options):
        assert not state.db.in_transaction
        sends.append((symbol, clock[0] - NOW))
        if len(sends) == 1:
            clock[0] = NOW + 42_699
            raise TimedOut()
        clock[0] += 7_420 if symbol == "PRIORITYUSDT" else 24_000
        return SimpleNamespace(message_id=len(sends))

    transport = TelegramDelivery(
        state, state.owner_id, lambda event, item, now: event["symbol"], lambda e: None
    )
    bot = SimpleNamespace(send_message=send)
    await transport.send_due(bot, clock[0], clock=lambda: clock[0])
    assert sends == [("PRIORITYUSDT", 29_194)]
    clock[0] = NOW + 43_000
    await transport.send_due(bot, clock[0], clock=lambda: clock[0])
    assert len(sends) == 1
    clock[0] = NOW + 45_000
    await transport.send_due(bot, clock[0], clock=lambda: clock[0])
    assert sends == [("PRIORITYUSDT", 29_194), ("PRIORITYUSDT", 45_000), ("ORDINARYUSDT", 52_420)]
    (sent,) = (record for _, record in engine.history.items("outbox:telegram:") if record["priority"])
    assert sent["state"] == "DELIVERED" and sent["completed_ms"] - NOW == 52_420
    assert [attempt["result"] for attempt in sent["attempts"]] == ["TimedOut", "ACKNOWLEDGED"]
    assert sent["attempts"][0]["acknowledgement"] == "UNKNOWN"


async def test_second_priority_timeout_reserves_the_last_attempt_before_the_minute(state):
    engine = EventEngine(state, selected("composite"), watchlist_priority=lambda now: ("spot/PRIORITYUSDT",))
    engine.observe("spot/PRIORITYUSDT/1m", window(), 1e6, 0.01, NOW + 20_198, live=True)
    engine.observe("spot/ORDINARYUSDT/1m", window(), 1e6, 0.01, NOW + 23_000, live=True)
    clock = [NOW + 26_224]
    sends = []

    async def send(owner, symbol, **options):
        assert not state.db.in_transaction
        sends.append((symbol, clock[0] - NOW))
        if len(sends) <= 2 and symbol == "PRIORITYUSDT":
            clock[0] = NOW + (44_000 if len(sends) == 1 else 54_950)
            raise TimedOut()
        clock[0] += 1_306 if symbol == "PRIORITYUSDT" else 10_000
        return SimpleNamespace(message_id=len(sends))

    transport = TelegramDelivery(
        state, state.owner_id, lambda event, item, now: event["symbol"], lambda e: None
    )
    bot = SimpleNamespace(send_message=send)
    await transport.send_due(bot, clock[0], clock=lambda: clock[0])
    clock[0] = NOW + 46_129
    await transport.send_due(bot, clock[0], clock=lambda: clock[0])
    assert sends == [("PRIORITYUSDT", 26_224), ("PRIORITYUSDT", 46_129)]
    clock[0] = NOW + 57_000
    await transport.send_due(bot, clock[0], clock=lambda: clock[0])
    assert sends == [
        ("PRIORITYUSDT", 26_224),
        ("PRIORITYUSDT", 46_129),
        ("PRIORITYUSDT", 57_000),
        ("ORDINARYUSDT", 58_306),
    ]
    (sent,) = (record for _, record in engine.history.items("outbox:telegram:") if record["priority"])
    assert sent["completed_ms"] == NOW + 58_306
    assert [attempt["result"] for attempt in sent["attempts"]] == ["TimedOut", "TimedOut", "ACKNOWLEDGED"]
    assert [attempt["acknowledgement"] for attempt in sent["attempts"][:2]] == ["UNKNOWN", "UNKNOWN"]


async def test_third_priority_timeout_reserves_a_fourth_attempt_while_the_minute_is_open(state):
    engine = EventEngine(state, selected("composite"), watchlist_priority=lambda now: ("spot/PRIORITYUSDT",))
    engine.observe("spot/PRIORITYUSDT/15m", window(tf="15m"), 1e6, 0.01, NOW + 20_063, live=True)
    engine.observe("spot/ORDINARYUSDT/1m", window(), 1e6, 0.01, NOW + 21_000, live=True)
    current = [NOW + 24_129]
    calls = []

    async def send(owner, symbol, **options):
        calls.append((symbol, current[0] - NOW))
        if symbol != "PRIORITYUSDT":
            current[0] += 12_000
        elif len(calls) <= 3:
            current[0] = NOW + (34_002, 44_284, 52_660)[len(calls) - 1]
            raise TimedOut()
        else:
            current[0] += 1_163
        return SimpleNamespace(message_id=len(calls))

    transport = TelegramDelivery(
        state, state.owner_id, lambda event, item, now: event["symbol"], lambda e: None
    )
    bot = SimpleNamespace(send_message=send)
    for offset in (24_129, 36_002, 46_284, 55_000):
        current[0] = NOW + offset
        await transport.send_due(bot, current[0], clock=lambda: current[0])

    assert calls == [("PRIORITYUSDT", offset) for offset in (24_129, 36_002, 46_284, 55_000)] + [
        ("ORDINARYUSDT", 56_163)
    ]
    (sent,) = (v for _, v in engine.history.items("outbox:telegram:") if v["priority"])
    assert sent["completed_ms"] == NOW + 56_163
    assert [a.get("acknowledgement") for a in sent["attempts"][:3]] == ["UNKNOWN"] * 3


def test_setting_change_cannot_coalesce_old_payload_or_strength_into_new_decision(state):
    engine = EventEngine(state, selected("price", "composite"))
    snapshot = state.snapshot()
    state.update(snapshot.revision, snapshot.settings.changed(alert_detectors=("price", "composite")))
    observe(engine, close=120)
    old = candidate(engine.history)
    snapshot = state.snapshot()
    state.update(snapshot.revision, snapshot.settings.changed(price_move_min=4))
    engine.observe("spot/BTCUSDT/3m", window(tf="3m", close=108), 1e6, 0.01, NOW + 1000, live=True)
    current = candidate(engine.history)
    assert current["delivery_id"] != old["delivery_id"]
    assert engine.history.get("outbox:telegram:" + old["delivery_id"])["state"] == "OBSOLETE_CONFIGURATION"
    assert current["settings_revision"] == state.snapshot().revision
    assert current["notification_state"]["strength"] == pytest.approx(2)
    assert current["notification_state"]["timeframes"] == ["3m"]
    for key, revision in current["event_revisions"].items():
        assert (
            engine.history.get(f"event:{key}:{revision:010d}")["settings_revision"]
            == current["settings_revision"]
        )


def test_frozen_formula_replay_and_all_namespaces_backup(state, tmp_path, monkeypatch):
    engine = EventEngine(state, source_revision="a" * 40)
    observe(engine, close=108)
    for event in engine.history.events():
        replay = evaluate(
            event["detector_id"],
            window(close=108),
            state.snapshot().settings,
            event["market_type"] + "/" + event["symbol"],
            event["metrics"].get("liquidity_24h", 1e6),
        )
        assert replay.signal and replay.direction == event["direction"]
        assert replay.metrics == event["metrics"] and replay.strength == event["strength"]
        assert event["producer_source_revision"] == "a" * 40
    rows = [tuple(row) for row in state.db.execute("SELECT * FROM runtime ORDER BY key")]
    backup = tmp_path / "history-backup.sqlite3"
    state.backup(backup)
    restored = Store(backup, state.owner_id, readonly=True)
    try:
        assert rows == [tuple(row) for row in restored.db.execute("SELECT * FROM runtime ORDER BY key")]
        assert restored.snapshot() == state.snapshot() and restored.enabled() == state.enabled()
    finally:
        restored.close()
    monkeypatch.setitem(FORMULAS, "price", "changed formula without version increment")
    with pytest.raises(StateError, match="without a new version"):
        EventEngine(state)
    assert rows == [tuple(row) for row in state.db.execute("SELECT * FROM runtime ORDER BY key")]


async def test_compact_notification_full_confirmation_set_and_controls(state):
    from cryptowatcher.render import live_alert_keyboard

    engine = EventEngine(state)
    for tf in ("1m", "3m", "5m", "15m"):
        observe(engine, tf=tf, close=108)
    item = candidate(engine.history)
    event = max(
        (engine.history.get("event-head:" + key) for key in item["event_ids"]),
        key=lambda e: (e["market_observation_ms"], e["strength"]),
    )
    text = notification_text(event, item, NOW + 2000)
    assert len(text.encode("utf-16-le")) // 2 < 4096
    assert all(value in text for value in ("Spot ·", "Интенсивность", "UTC · 2 с назад", "Подтверждение"))
    assert event["event_id"] not in text and "Episode ID" not in text
    markup = live_alert_keyboard(event)
    assert markup.inline_keyboard[0][0].url.endswith("/BTC/USDT")
    assert [[button.text for button in row] for row in markup.inline_keyboard] == [
        ["📈 Открыть на Bybit ↗"],
        ["📌 Закрепить", "🔕 Заглушить"],
        ["📋 Подробнее"],
    ]
    assert {button.callback_data for row in markup.inline_keyboard[1:] for button in row} == {
        "al:" + action + ":" + event["event_id"] for action in ("pin", "mute", "more")
    }
    assert all(
        len(button.callback_data.encode()) <= 64
        for row in markup.inline_keyboard
        for button in row
        if button.callback_data
    )
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)))
    transport = TelegramDelivery(state, state.owner_id, notification_text, live_alert_keyboard)
    await transport.send_due(bot, NOW + 2000)
    assert bot.send_message.await_count == 1 and bot.send_message.call_args.args[1] == text


def test_joined_observation_requires_transaction_and_does_not_commit_its_producer(state):
    engine = EventEngine(state)
    args = ("spot/BTCUSDT/1m", window(), 1e6, 0.01, NOW)
    with pytest.raises(StateError, match="producer transaction"):
        engine.observe(*args, live=True, commit=False)
    assert not engine.history.events()
    with pytest.raises(RuntimeError, match="producer rollback"), state.db:
        state.db.execute("BEGIN")
        engine.observe(*args, live=True, commit=False)
        assert state.db.in_transaction and engine.history.events()
        raise RuntimeError("producer rollback")
    assert not engine.history.events() and not engine.history.items("condition:")


async def test_audit_copy_uses_primary_payload_and_its_error_does_not_block_primary(state):
    import asyncio

    engine = EventEngine(state, selected("composite"))
    observe(engine)
    first = candidate(engine.history)
    entered = asyncio.Event()
    unblock = asyncio.Event()
    audit_id = state.owner_id + 1
    keyboard = object()
    transport = TelegramDelivery(
        state,
        state.owner_id,
        lambda *args: "same rendered alert",
        lambda event: keyboard,
        audit_chat_id=audit_id,
        emphasis=lambda text: [MessageEntity(MessageEntity.BOLD, 0, 4)],
    )

    async def send(chat_id, text, **options):
        if chat_id == audit_id:
            entered.set()
            await unblock.wait()
            raise Forbidden("audit chat blocked")
        return SimpleNamespace(message_id=1)

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=send))
    try:
        await transport.send_due(bot, NOW + 2000)
        await asyncio.wait_for(entered.wait(), timeout=1)
        assert engine.history.get("outbox:telegram:" + first["delivery_id"])["state"] == "DELIVERED"
        primary_call, audit_call = bot.send_message.await_args_list
        assert primary_call.args == (state.owner_id, "same rendered alert")
        assert audit_call.args == (audit_id, "same rendered alert")
        assert primary_call.kwargs == audit_call.kwargs
        assert audit_call.kwargs["reply_markup"] is keyboard
        assert audit_call.kwargs["entities"][0].type == MessageEntity.BOLD
        unblock.set()
        await asyncio.sleep(0)
        assert engine.history.get("target:telegram") is None
    finally:
        await transport.close_audit()


def test_first_telegram_for_an_existing_followed_episode_gets_priority(state):
    admitted = set()
    engine = EventEngine(state, selected("composite"))
    state.set_enabled(False)
    observe(engine, NOW - 60_000)
    admitted.add(engine.history.events()[0]["episode_id"])
    state.set_enabled(True)
    observe(engine, NOW, tf="5m", close=106)
    pending = candidate(engine.history)
    assert pending["episode_id"] in admitted
    assert pending["reason"] == "first_detection"
    assert pending["priority"] is True


def test_finite_source_overflow_does_not_abort_other_detector_events(store):
    engine = EventEngine(store)
    candles = [
        Candle.parse(
            [NOW - (24 - i) * 60_000, 100, 1e308, 99, 102 if i == 23 else 100, 1, 1200 if i == 23 else 400],
            "1m",
            "websocket",
            NOW,
            NOW,
        )
        for i in range(24)
    ]
    engine.observe("spot/BTCUSDT/1m", candles, 1e6, 0.01, NOW, live=True)
    assert any(e["detector_id"] == "price" for e in engine.history.events())
    assert engine.history.diagnostics()["detector_errors"]
    assert all(json.loads(encode(e)) for e in engine.history.events())


async def test_ack_after_clock_regression_preserves_delivery_without_counting_it_on_time(store):
    from cryptowatcher.telegram_views import diagnostic_summary

    engine = EventEngine(store, selected("composite"), watchlist_priority=lambda at: ("spot/BTCUSDT",))
    observe(engine)
    pending = candidate(engine.history)
    now = NOW + 5000

    async def acknowledge(*args, **kwargs):
        nonlocal now
        now = NOW - 1
        return SimpleNamespace(message_id=7)

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=acknowledge))
    await delivery(store).send_due(bot, now, clock=lambda: now)
    receipt = engine.history.get("outbox:telegram:" + pending["delivery_id"])
    assert receipt["state"] == "DELIVERED"
    assert receipt["ack_slo"]["state"] == "INVALID_CLOCK"
    assert receipt["ack_slo"]["lag_ms"] is None
    totals = store.get_runtime("telegram_ack_slo")
    assert totals["measured_acks"] == totals["late_acks"] == 0
    assert totals["invalid_clock_acks"] == 1
    assert "срок неизвестен" in diagnostic_summary({"telegram_ack_slo": totals})
    await delivery(store).send_due(bot, NOW + 2000)
    bot.send_message.assert_awaited_once()
