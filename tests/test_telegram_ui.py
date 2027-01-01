import json
import re
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cryptowatcher.bot import MENU_ACTIONS, PUBLISHED_COMMANDS, Controller
from cryptowatcher.config import OwnerSettings
from cryptowatcher.market import RadarResult
from cryptowatcher.render import menu, settings_keyboard
from cryptowatcher.storage import Store
from cryptowatcher.telegram_ui import CUSTOM, INPUT
from cryptowatcher.telegram_views import (
    amount,
    diagnostic_section,
    diagnostic_summary,
    source_summary,
    split_message,
)

from .conftest import update


def callback_button(request, prefix):
    shown = (
        request.callback_query.edit_message_text
        if request.callback_query
        else request.effective_message.reply_text
    )
    markup = shown.call_args.kwargs["reply_markup"]
    return next(
        item.callback_data
        for row in markup.inline_keyboard
        for item in row
        if (item.callback_data or "").startswith(prefix)
    )


@pytest.fixture
def deck(infrastructure, store):
    return Controller(
        infrastructure, store, SimpleNamespace(snapshot=AsyncMock(return_value=RadarResult({}, {}, 0)))
    )


@pytest.mark.parametrize(
    "label",
    [
        "🔔 Alerts",
        "Outcomes",
        "Статистика",
        "Сравнение",
        "Digest",
        "/start",
        "⚙️ Настройки",
        "Profiles",
        "Detectors",
        "История",
        "Диагностика",
        "Derivatives",
        "📊 Статус",
        "📡 Радар",
        "🗂 История",
        "📋 Дайджест",
        "❔ Помощь",
    ],
)
async def test_menu_views_preserve_off_preferences_and_owner_values(deck, label):
    deck.store.set_enabled(False)
    before = (deck.store.snapshot(), deck.store.enabled(), deck.digest.preference())
    request = update(label)
    await deck.handle(request, None)
    messages = [call.args[0] for call in request.effective_message.reply_text.call_args_list]
    assert messages and not any("Действие не выполнено" in text for text in messages)
    assert (deck.store.snapshot(), deck.store.enabled(), deck.digest.preference()) == before


async def test_explicit_alert_action_is_independent_and_restart_preserves_it(deck):
    deck.store.set_enabled(False)
    before = deck.store.snapshot()
    await deck.handle(update(callback="ui:alerts:on"), None)
    assert deck.store.enabled() and deck.store.snapshot() == before
    assert deck.digest.preference()["enabled"] is False
    await deck.handle(update(callback="ui:alerts:off"), None)
    assert not deck.store.enabled()
    reopened = Store(deck.store.path, deck.store.owner_id, readonly=True)
    try:
        assert not reopened.enabled() and reopened.snapshot() == before
    finally:
        reopened.close()


@pytest.mark.parametrize("legacy", [False, True])
async def test_status_resume_retries_only_fresh_alert_once_without_changing_preferences(deck, legacy):
    from cryptowatcher.events import EventEngine
    from cryptowatcher.telegram_views import keyboard

    from .test_events import NOW, selected, window

    deck.store.set_enabled(True)
    deck.change(watchlist=("spot/FRESHUSDT",), alert_detectors=("composite",))
    deck.digest.configure(True, NOW)
    engine = EventEngine(deck.store, selected("composite"))
    for symbol, clock in (("OLDUSDT", NOW - 120_000), ("FRESHUSDT", NOW)):
        engine.observe(f"spot/{symbol}/1m", window(clock), 10_000_000, 0.01, clock, live=True)
    receipts = {
        event["symbol"]: engine.history.get("decision:telegram:" + event["event_id"])["delivery_id"]
        for event in engine.history.events()
    }
    assert len(engine.history.items("pending:telegram:")) == 2
    engine.history.put("target:telegram", {"state": "BLOCKED", "reason": "Forbidden"})
    preferences = (deck.store.snapshot(), deck.store.enabled(), deck.digest.preference())

    status = update("📊 Статус")
    await deck.handle(status, None)
    panel = status.effective_message.reply_text.await_args
    assert panel.args[0].startswith("⚠️ Алерты приостановлены")
    markup = panel.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].callback_data == "ui:alerts:resume"
    if legacy:
        markup = keyboard(
            [[("Возобновить", "ui:alerts:on:settings"), ("Статус", "ui:diagnostics:status")]], back=None
        )
    button = markup.inline_keyboard[0][0]
    assert button.text == "Возобновить"

    async def press():
        request = update(callback=button.callback_data)
        request.effective_message.reply_markup = markup
        await deck.handle(request, None)
        assert request.callback_query.edit_message_text.await_args.args[0].startswith(
            "🔔 Мгновенные алерты включены"
        )

    await press()
    assert engine.history.get("target:telegram") == {"state": "READY"}
    assert (deck.store.snapshot(), deck.store.enabled(), deck.digest.preference()) == preferences

    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=24)))
    await deck.delivery.send_due(bot, NOW + 2000)
    fresh = engine.history.get("outbox:telegram:" + receipts["FRESHUSDT"])
    expired = engine.history.get("outbox:telegram:" + receipts["OLDUSDT"])
    assert fresh["state"] == "DELIVERED" and len(fresh["attempts"]) == 1
    assert fresh["attempts"][0]["message_id"] == 24 and fresh["ack_slo"]["state"] == "ON_TIME"
    assert expired["state"] == "EXPIRED_LIVE" and expired["attempts"] == []
    bot.send_message.assert_awaited_once()
    assert "FRESHUSDT" in bot.send_message.await_args.args[1]

    before_repeat = deck.store.db.total_changes
    await press()
    await deck.delivery.send_due(bot, NOW + 3000)
    bot.send_message.assert_awaited_once()
    assert deck.store.db.total_changes == before_repeat
    assert (deck.store.snapshot(), deck.store.enabled(), deck.digest.preference()) == preferences


@pytest.mark.parametrize("source", ["new_status", "legacy_status", "missing_message"])
async def test_stale_resume_button_does_not_enable_owner_alerts(deck, source):
    from cryptowatcher.telegram_views import keyboard

    deck.store.set_enabled(True)
    blocked = {"state": "BLOCKED", "reason": "Forbidden"}
    deck.history.put("target:telegram", blocked)
    status = update("📊 Статус")
    await deck.handle(status, None)
    panel = status.effective_message.reply_text.await_args.kwargs["reply_markup"]
    callback, markup = {
        "new_status": (panel.inline_keyboard[0][0].callback_data, panel),
        "legacy_status": (
            "ui:alerts:on:settings",
            keyboard([[("Возобновить", "ui:alerts:on:settings")]], back=None),
        ),
        "missing_message": ("ui:alerts:on:settings", None),
    }[source]
    deck.store.set_enabled(False)
    before = deck.store.snapshot()
    request = update(callback=callback)
    request.effective_message.reply_markup = markup
    await deck.handle(request, None)
    assert not deck.store.enabled() and deck.history.get("target:telegram") == blocked
    assert deck.store.snapshot() == before

    # A deliberate enable on the notification panel still works, including its old callback.
    controls = request.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    enable = controls.inline_keyboard[0][0]
    assert enable.text == "Включить алерты"
    pressed = update(callback=enable.callback_data)
    pressed.effective_message.reply_markup = controls
    await deck.handle(pressed, None)
    assert deck.store.enabled() and deck.history.get("target:telegram") == {"state": "READY"}
    assert deck.store.snapshot() == before


async def test_unacknowledged_delivery_shows_recorded_attempt_clock_and_returns_to_menu(deck):
    from datetime import datetime, timezone

    from telegram.error import Forbidden

    from cryptowatcher.events import EventEngine

    from .test_events import selected, window

    closed = int(datetime(2027, 1, 15, 15, tzinfo=timezone.utc).timestamp() * 1000)
    sent = closed + 10_000
    deck.change(active_detectors=("breakout",), alert_detectors=("breakout",))
    deck.store.set_enabled(True)
    engine = EventEngine(deck.store, selected("breakout"))
    engine.observe("linear/SOLUSDT/5m", window(closed, "5m", 106), 10_000_000, 0.01, closed, live=True)
    (event,) = engine.history.events()
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=Forbidden("private transport detail")))
    await deck.delivery.send_due(bot, sent)
    bot.send_message.assert_awaited_once()
    _, receipt = deck.ui.delivery_record(event["event_id"])
    assert receipt["state"] == "RETRY" and receipt["attempts"][0]["send_ms"] == sent
    assert engine.history.get("target:telegram")["state"] == "BLOCKED"

    def button(panel, label):
        return next(
            item.callback_data
            for row in panel.kwargs["reply_markup"].inline_keyboard
            for item in row
            if item.text == label
        )

    async def open_button(panel, label):
        request = update(callback=button(panel, label))
        request.effective_message.reply_markup = panel.kwargs["reply_markup"]
        await deck.handle(request, None)
        return (
            request.callback_query.edit_message_text.await_args
            or request.effective_message.reply_text.await_args
        )

    request = update("/event " + event["event_id"])
    await deck.handle(request, None)
    details = await open_button(request.effective_message.reply_text.await_args, "Ещё")
    panel = await open_button(details, "Доставка")
    assert panel.args[0] == (
        "⚠️ Приём не подтверждён\nSOLUSDT · Perpetual · 5m\n\n"
        "• Закрытие — 15:00 UTC\n• Первая попытка — 15:00:10\n• Подтверждения пока нет\n\n"
        "Перед повторной отправкой радар проверит актуальность сигнала."
    )
    assert [[item.text for item in row] for row in panel.kwargs["reply_markup"].inline_keyboard] == [
        ["Очередь", "История"],
        ["← В меню"],
    ]
    assert button(panel, "← В меню") == "ui:home"
    menu = await open_button(panel, "← В меню")
    assert menu.args[0].startswith("📡 CryptoWatcher")
    assert deck.ui.delivery_record(event["event_id"])[1] == receipt
    assert engine.history.get("target:telegram")["state"] == "BLOCKED"
    bot.send_message.assert_awaited_once()


async def test_digest_refresh_back_and_period_prompt_preserve_preferences(deck):
    from cryptowatcher.events import EventEngine

    from .test_events import NOW, observe

    clock = [NOW + 10_000]
    deck.market.server_now = lambda: clock[0]
    observe(EventEngine(deck.store))
    await deck.handle(update("/digest on 240"), None)
    original = deck.store.snapshot()
    prefs = deck.digest.preference()
    request = update("📋 Дайджест")
    await deck.handle(request, None)
    original_text = request.effective_message.reply_text.call_args.args[0]
    initial = [
        b.text
        for b in request.effective_message.reply_text.call_args.kwargs["reply_markup"].inline_keyboard[0]
    ]
    assert initial == ["Подробности", "Обновить"]

    clock[0] += 300_000
    refreshed = update(callback=callback_button(request, "ui:digestrefresh:"))
    await deck.handle(refreshed, None)
    updated = refreshed.callback_query.edit_message_text.call_args
    assert updated.args[0] != original_text
    assert [[b.text for b in r] for r in updated.kwargs["reply_markup"].inline_keyboard] == [
        ["Расписание"],
        ["← Назад"],
    ]

    returned = update(callback=callback_button(refreshed, "ui:digestview:"))
    await deck.handle(returned, None)
    assert returned.callback_query.edit_message_text.call_args.args[0] == original_text
    schedule = update(callback=callback_button(returned, "ui:digestschedule:"))
    await deck.handle(schedule, None)
    period = update(callback=callback_button(schedule, "ui:digestinterval:"))
    await deck.handle(period, None)
    rows = period.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard
    assert [[b.text for b in row] for row in rows] == [["Ввести 120", "Отмена"]]
    assert deck.store.snapshot() == original and deck.digest.preference() == prefs
    cancel = update(callback=callback_button(period, "ui:cancel:"))
    await deck.handle(cancel, None)
    assert not deck.ui.dialog(cancel)
    assert "240" not in cancel.callback_query.edit_message_text.call_args.args[0]
    assert "4 часа" in cancel.callback_query.edit_message_text.call_args.args[0]


async def test_legacy_manual_button_opens_parameter_groups_and_cancel_is_available(deck):
    request = update(callback="st:manual")
    await deck.handle(request, None)
    markup = request.effective_message.reply_text.call_args.kwargs["reply_markup"]
    assert any(b.callback_data == "ui:parameter_group:price" for row in markup.inline_keyboard for b in row)
    prompt = update(callback="ui:field:price_1m")
    await deck.handle(prompt, None)
    assert deck.store.get_runtime(INPUT)
    await deck.handle(update(callback=callback_button(prompt, "ui:cancel:")), None)
    assert not deck.store.get_runtime(INPUT)


@pytest.mark.parametrize("mode", ["unknown", "empty", "auto", "manual", "mixed"])
async def test_watchlist_status_and_list_share_the_known_composition(infrastructure, store, mode):
    from cryptowatcher.ingestion import BybitRadar
    from cryptowatcher.watchlist import Candidate

    from .test_events import NOW
    from .test_watchlist import populate

    radar = BybitRadar(store)
    pins = ("spot/BTCUSDT", "linear/BTCUSDT") if mode in ("manual", "mixed") else ()
    auto = "spot/LINKUSDT" if mode in ("auto", "mixed") else None
    radar.instruments = populate([*pins, *([auto] if auto else [])])
    radar.server_now = lambda: 0 if mode == "unknown" else NOW + 20_000
    radar.snapshot = AsyncMock(return_value=RadarResult({}, {}, 0))
    if auto:
        radar.watchlist.selected = (Candidate(auto, "fixture", NOW, NOW + 300_000, NOW + 600_000, 2, 5, 4),)
    owner = store.snapshot()
    store.update(owner.revision, owner.settings.changed(watchlist=pins, custom_pairs=()))
    try:
        controller = Controller(infrastructure, store, radar)
        count = int(bool(auto)) + int(bool(pins))
        for command in ("📡 Радар", "/watchlist"):
            request = update(command)
            await controller.handle(request, None)
            shown = request.effective_message.reply_text.call_args.args[0]
            if mode == "unknown":
                assert (
                    "состав готовится" if command == "📡 Радар" else "Данные автоотбора недоступны"
                ) in shown
            else:
                separator = "—" if command == "📡 Радар" else "·"
                assert f"Мой список {separator} {count} из 10" in shown
                assert ("Закрепите монету или дождитесь автоотбора" in shown) == (
                    mode == "empty" and command == "/watchlist"
                )
            if command == "/watchlist" and auto:
                assert "⚡ Автоотбор\n• LINK · Spot" in shown
            if command == "/watchlist" and pins:
                assert "📌 Закреплены вручную\n• BTC · Spot и Perpetual" in shown
            if command == "/watchlist":
                back = request.effective_message.reply_text.call_args.kwargs["reply_markup"].inline_keyboard[
                    -1
                ][0]
                assert back.callback_data == "ui:radar"
                assert back.text == ("← Назад" if mode in ("unknown", "empty") else "← Радар")
    finally:
        await radar.close()


async def test_live_alert_actions_use_separate_card_and_pin_the_signal_market(infrastructure, store):
    from cryptowatcher.ingestion import BybitRadar
    from cryptowatcher.watchlist import SELECTION_DELAY_MS

    from .test_watchlist import CLOSE, candles, populate

    radar = BybitRadar(store)
    original, second = "linear/LINKUSDT", "spot/LINKUSDT"
    manual = tuple(f"spot/COIN{i}USDT" for i in range(9))
    spare = "spot/SPAREUSDT"
    radar.instruments = populate((*manual, original, second, spare))
    radar.metadata_at = {category: CLOSE for category in ("linear", "spot")}
    radar.tickers = {key: {"turnover24h": "10000000"} for key in radar.instruments}
    radar.server_now = lambda: CLOSE + SELECTION_DELAY_MS
    before = store.snapshot()
    store.update(before.revision, before.settings.changed(watchlist=manual, custom_pairs=()))
    try:
        controller = Controller(infrastructure, store, radar)
        engine = controller.engine
        closed = candles(CLOSE)
        for instrument in (original, spare):
            stream = instrument + "/5m"
            engine.observe(
                stream,
                closed,
                10_000_000,
                0.01,
                CLOSE,
                live=True,
                context_provider=lambda: controller.observation_context(stream, CLOSE, closed),
            )
        radar.watchlist.refresh(
            store.snapshot().settings, radar.instruments, radar.instruments, radar.server_now()
        )
        assert len(radar.watchlist_instruments(radar.server_now())) == 10
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=43)))
        await controller.delivery.send_due(bot, radar.server_now())
        sent = next(call for call in bot.send_message.call_args_list if "LINKUSDT" in call.args[1])
        markup = sent.kwargs["reply_markup"]
        assert markup.inline_keyboard[0][0].url.endswith("/trade/usdt/LINKUSDT")
        pin, mute = (button.callback_data for button in markup.inline_keyboard[1])
        more = markup.inline_keyboard[2][0].callback_data
        for owner in (False, True):
            request = update(callback=more, owner=owner)
            request.effective_message.reply_markup = markup
            await controller.handle(request, None)
            request.callback_query.edit_message_text.assert_not_awaited()
            if owner:
                assert "📋 LINKUSDT · Perpetual" in request.effective_message.reply_text.call_args.args[0]
            else:
                request.effective_message.reply_text.assert_not_awaited()
        card_markup = request.effective_message.reply_text.call_args.kwargs["reply_markup"]
        back = card_markup.inline_keyboard[-1][0].callback_data
        for source in (markup, card_markup):
            close_card = update(callback=back)
            close_card.effective_message.reply_markup = source
            close_card.effective_message.from_user = SimpleNamespace(id=infrastructure.expected_bot_id)
            close_card.callback_query.delete_message = AsyncMock()
            await controller.handle(close_card, None)
            close_card.callback_query.edit_message_text.assert_not_awaited()
            assert close_card.callback_query.delete_message.await_count == int(source == card_markup)
        request = update(callback=pin)
        await controller.handle(request, None)
        request.callback_query.edit_message_text.assert_not_awaited()
        reply = request.effective_message.reply_text.call_args
        assert "Автоотбор заменён ручным приоритетом" in reply.args[0]
        pinned = store.snapshot()
        assert pinned.settings.instruments() == (*manual, original)
        repeat = update(callback=pin)
        await controller.handle(repeat, None)
        assert "уже закреплён" in repeat.effective_message.reply_text.call_args.args[0]
        assert store.snapshot() == pinned

        spare_markup = next(
            call.kwargs["reply_markup"]
            for call in bot.send_message.call_args_list
            if "SPAREUSDT" in call.args[1]
        )
        rejected = update(callback=spare_markup.inline_keyboard[1][0].callback_data)
        await controller.handle(rejected, None)
        assert "Все 10 мест закреплены" in rejected.effective_message.reply_text.call_args.args[0]
        assert store.snapshot() == pinned

        add = reply.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        request = update(callback=add)
        await controller.handle(request, None)
        pair = store.snapshot()
        assert pair.settings.instruments() == (*manual, original, second)
        assert "на двух рынках" in request.callback_query.edit_message_text.call_args.args[0]
        settings_button = callback_button(request, "ui:instrument:spot/LINKUSDT")
        settings = update(callback=settings_button)
        await controller.handle(settings, None)
        price = callback_button(settings, "ui:instedit:spot/LINKUSDT:price:")
        await controller.handle(update(callback=price), None)
        await controller.handle(update("1,5"), None)
        assert store.snapshot().settings.instrument_profile(second).price_move_min == 1.5
        assert store.snapshot().settings.instrument_profile(original) is None

        request = update(callback=mute)
        await controller.handle(request, None)
        request.callback_query.edit_message_text.assert_not_awaited()
        duration = request.effective_message.reply_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0]
        choice = update(callback=duration.callback_data)
        await controller.handle(choice, None)
        until = store.mute_until(original)
        assert until and store.mute_until(second) == 0
        await controller.handle(update(callback=duration.callback_data), None)
        assert store.mute_until(original) == until
        with store.db:
            store.db.execute("DELETE FROM radar_signal_card WHERE event_id=?", (more.split(":")[-1],))
        await controller.handle(update(callback=callback_button(choice, "ui:amu:")), None)
        assert store.mute_until(original) == 0
        assert store.enabled() and not controller.digest.preference()["enabled"]
    finally:
        await radar.close()


@pytest.mark.parametrize("entry", ["alert", "manual"])
@pytest.mark.parametrize("category", ["spot", "linear"])
async def test_second_market_pin_opens_the_focused_watchlist_in_either_market_order(
    infrastructure, store, entry, category
):
    from cryptowatcher.ingestion import BybitRadar

    from .test_events import NOW, window
    from .test_watchlist import populate

    radar = BybitRadar(store)
    initial = ("spot/BTCUSDT", "linear/BTCUSDT", "linear/ETHUSDT", "spot/LINKUSDT")
    original, other = (
        ("spot/SOLUSDT", "linear/SOLUSDT") if category == "spot" else ("linear/SOLUSDT", "spot/SOLUSDT")
    )
    market_label, other_label = ("Spot", "Perpetual") if category == "spot" else ("Perpetual", "Spot")
    radar.instruments = populate((*initial, original, other))
    radar.metadata_at = dict.fromkeys(("spot", "linear"), NOW)
    radar.tickers = {key: {"turnover24h": "10000000", "lastPrice": "100"} for key in radar.instruments}
    radar.server_now = lambda: NOW + 2000
    controller = Controller(infrastructure, store, radar)
    controller.change(watchlist=initial, active_detectors=("breakout",), alert_detectors=("breakout",))

    async def tap(markup, label):
        button = next(button for row in markup.inline_keyboard for button in row if button.text == label)
        request = update(callback=button.callback_data)
        request.effective_message.reply_markup = markup
        await controller.handle(request, None)
        response = (
            request.callback_query.edit_message_text.await_args
            or request.effective_message.reply_text.await_args
        )
        return request, response.args[0], response.kwargs["reply_markup"]

    def labels(markup):
        return [[button.text for button in row] for row in markup.inline_keyboard]

    async def check_focus(card, instruments):
        _, text, focus = await tap(card, "Мой список")
        assert f"• SOL · {instruments}" in text
        assert "• ETH · Perpetual\n• LINK · Spot\n• SOL · " in text
        assert labels(focus) == [
            ["Настроить SOL"],
            ["📌 Закрепить", "Снять"],
            ["Настройки монет", "Заглушения"],
            ["Снять все закрепления"],
            ["← Радар"],
        ]
        _, settings, _ = await tap(focus, "Настроить SOL")
        assert settings.startswith(f"🎚 SOL · {market_label}")
        _, radar_view, _ = await tap(focus, "← Радар")
        assert radar_view.startswith("📡 Радар Bybit")

    try:
        if entry == "alert":
            controller.engine.observe(
                original + "/5m", window(NOW, "5m", 106), 10_000_000, 0.01, NOW, live=True
            )
            bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=10)))
            await controller.delivery.send_due(bot, radar.server_now())
            bot.send_message.assert_awaited_once()
            alert = bot.send_message.await_args.kwargs["reply_markup"]
            alert_before = alert.to_dict()
            original_event = controller.history.events(1)[0]
            opened, _, details = await tap(alert, "📋 Подробнее")
            opened.callback_query.edit_message_text.assert_not_awaited()
            _, first_body, first = await tap(details, "📌 Закрепить")
            assert f"Можно добавить {other_label} на то же место." in first_body
            add = "＋ Добавить " + other_label
            assert labels(first) == [[add], ["Настроить SOL", "Мой список"], ["← Назад"]]
            pinned = store.snapshot()
            repeated, response, repeat = await tap(alert, "📌 Закрепить")
            repeated.callback_query.edit_message_text.assert_not_awaited()
            assert response == f"📌 SOL уже закреплён\n{market_label} · 4 из 10\n\nСписок не изменился."
            assert labels(repeat) == [["Настроить SOL", "Мой список"], ["← Назад"]]
            for card in (first, repeat):
                _, back, _ = await tap(card, "← Назад")
                assert back.startswith(f"📋 SOLUSDT · {market_label}")
            assert store.snapshot() == pinned
            await check_focus(repeat, market_label)
            assert alert.to_dict() == alert_before
        else:
            await controller.handle(update(callback="ui:watchpin:" + category), None)
            response = update("SOL")
            await controller.handle(response, None)
            first = response.effective_message.reply_text.await_args.kwargs["reply_markup"]
            add = "＋ Добавить Perpetual" if category == "spot" else "Добавить Spot"
            assert labels(first) == (
                [[add], ["Настроить SOL"], ["← В меню"]]
                if category == "spot"
                else [[add, "Мой список"], ["← В меню"]]
            )

        assert store.snapshot().settings.instruments() == (*initial, original)
        if entry == "alert" or category == "linear":
            await check_focus(first, market_label)
        _, body, both = await tap(first, add)
        assert "📌 SOL закреплён на двух рынках" in body and "Мой список — 4 из 10" in body
        assert labels(both) == [["SOL · Spot", "SOL · Perpetual"], ["Мой список"], ["← В меню"]]
        assert store.snapshot().settings.instruments() == (*initial, original, other)
        await check_focus(both, "Spot и Perpetual")
        for name in ("Spot", "Perpetual"):
            _, settings, _ = await tap(both, f"SOL · {name}")
            assert settings.startswith(f"🎚 SOL · {name}")
        _, home, _ = await tap(both, "← В меню")
        assert home.startswith("📡 CryptoWatcher")
        if entry == "alert":
            assert alert.to_dict() == alert_before
            assert controller.history.events(1)[0] == original_event
            bot.send_message.assert_awaited_once()
    finally:
        await radar.close()


async def test_legacy_alert_history_and_mute_leave_original_message_intact(deck):
    from cryptowatcher.events import EventEngine
    from cryptowatcher.render import event_keyboard

    from .test_events import observe

    engine = EventEngine(deck.store)
    observe(engine)
    event = engine.history.events()[0]
    markup = event_keyboard(event)
    for callback in ("ui:history", "ui:eventmute:" + event["event_id"]):
        request = update(callback=callback)
        request.effective_message.reply_markup = markup
        await deck.handle(request, None)
        request.callback_query.edit_message_text.assert_not_awaited()
        request.effective_message.reply_text.assert_awaited_once()


async def test_pending_input_cancel_navigation_and_revision_conflict(deck):
    await deck.handle(update(callback="ui:field:price_1m"), None)
    before = deck.store.snapshot()
    await deck.handle(update("nan"), None)
    assert deck.store.snapshot() == before and deck.store.get_runtime(INPUT)
    await deck.handle(update("📡 Радар"), None)
    assert not deck.store.get_runtime(INPUT)
    await deck.handle(update("BTC"), None)
    assert deck.store.snapshot() == before
    for callback in ("ui:parameters", "ui:parameter_group:price", "ui:profile:normal", "st:terms"):
        await deck.handle(update(callback="ui:field:price_1m"), None)
        await deck.handle(update(callback=callback), None)
        assert not deck.store.get_runtime(INPUT)
        await deck.handle(update("7"), None)
        assert deck.store.snapshot() == before
    await deck.handle(update(callback="ui:field:price_1m"), None)
    deck.change(liquidity_floor_24h=2e6)
    current = deck.store.snapshot()
    request = update("7")
    await deck.handle(request, None)
    assert deck.store.snapshot() == current and not deck.store.get_runtime(INPUT)
    assert "изменились" in request.effective_message.reply_text.call_args.args[0]


async def test_two_private_dialogs_survive_reopen_and_stale_cancels_cannot_touch_new_input(deck):
    primary = deck.store.owner_id
    extra = primary + 1
    infrastructure = replace(deck.infrastructure, additional_owner_id=extra)
    deck.infrastructure = infrastructure

    def message(text="", *, callback=None, chat=primary):
        request = update(text, callback=callback)
        request.effective_user.id = request.effective_chat.id = chat
        return request

    before = deck.store.snapshot()
    deck.store.put_runtime("ui:v1:input", {"kind": "field", "field": "price_1m", "revision": before.revision})
    deck.store.put_runtime("pending_action", "set")
    await deck.handle(message("4", chat=extra), None)
    assert deck.store.snapshot() == before
    original = message(callback="ui:field:price_1m")
    await deck.handle(original, None)
    old_cancel = callback_button(original, "ui:cancel:")
    other = message(callback="ui:field:price_3m", chat=extra)
    await deck.handle(other, None)
    foreign_cancel = message(callback=old_cancel, chat=extra)
    await deck.handle(foreign_cancel, None)
    assert "Настройки уже изменились" in foreign_cancel.callback_query.edit_message_text.call_args.args[0]
    await deck.handle(message(callback="ui:field:price_5m"), None)

    with closing(Store(deck.store.path, primary)) as reopened:
        same = Controller(infrastructure, reopened, deck.market)
        assert same.store.snapshot() == before
        await same.handle(message(callback=old_cancel), None)
        await same.handle(message(callback="ui:cancel"), None)
        assert same.ui.dialog(message())["field"] == "price_5m"
        button = message(callback=callback_button(other, "ui:cancel:"), chat=extra)
        await same.handle(button, None)
        text_cancel = message("назад")
        await same.handle(text_cancel, None)
        assert (
            button.callback_query.edit_message_text.call_args.args[0]
            == text_cancel.effective_message.reply_text.call_args.args[0]
        )
        assert not same.store.get_runtime(INPUT)
        await same.handle(message(callback="ui:field:price_1m"), None)
        await same.handle(message(callback="ui:field:price_3m", chat=extra), None)
        await same.handle(message("3.25", chat=extra), None)
        changed = same.store.snapshot()
        await same.handle(message("6.25"), None)
        assert same.store.snapshot() == changed
        assert dict(changed.settings.detector_parameters)["price_3m"] == 3.25
        assert not same.store.get_runtime(INPUT)


async def test_per_tf_edit_and_explicit_all_tf_scope(deck):
    before = deck.store.snapshot()
    deck.store.update(before.revision, before.settings.with_profile("normal"))
    await deck.handle(update(callback="ui:field:price_1m"), None)
    await deck.handle(update("1.75"), None)
    p = dict(deck.store.snapshot().settings.detector_parameters)
    assert [p["price_" + tf] for tf in ("1m", "3m", "5m", "15m")] == [1.75, 2, 2.5, 4]
    await deck.handle(update(callback="ui:field:price_move_min"), None)
    await deck.handle(update("3"), None)
    p = dict(deck.store.snapshot().settings.detector_parameters)
    assert {p["price_" + tf] for tf in ("1m", "3m", "5m", "15m")} == {3}


@pytest.mark.parametrize("destination", ["ui:settings", "/settings", "⚙️ Настройки"])
async def test_navigation_during_threshold_input_shows_confirmation(deck, destination):
    snapshot = deck.store.snapshot()
    await deck.handle(update(callback="ui:field:price_5m"), None)
    assert deck.store.get_runtime(INPUT)
    request = update(callback=destination) if destination.startswith("ui:") else update(destination)
    await deck.handle(request, None)
    shown = (
        request.callback_query.edit_message_text
        if request.callback_query
        else request.effective_message.reply_text
    ).await_args
    assert (
        shown.args[0] == "Предыдущий ввод закрыт\n\nПорог не изменился. Можно продолжить в выбранном разделе."
    )
    (button,) = shown.kwargs["reply_markup"].inline_keyboard[0]
    assert (button.text, button.callback_data) == ("Открыть настройки", "ui:settings")
    assert not deck.store.get_runtime(INPUT)
    await deck.handle(update("99"), None)
    assert deck.store.snapshot() == snapshot
    request = update(callback=button.callback_data)
    await deck.handle(request, None)
    assert request.callback_query.edit_message_text.await_args.args[0].startswith("⚙️ Настройки радара")


async def test_profile_preview_restore_and_stale_apply_do_not_lose_custom(deck):
    deck.change(price_move_min=7)
    original = deck.store.snapshot()
    await deck.handle(update(callback="ui:profile:normal"), None)
    assert deck.store.snapshot() == original
    await deck.handle(update(callback=f"ui:apply:normal:{original.revision}"), None)
    assert deck.store.snapshot().settings.profile == "normal"
    assert deck.store.get_runtime(CUSTOM)["price_1m"] == 7
    reopened = Store(deck.store.path, deck.store.owner_id, readonly=True)
    try:
        assert reopened.get_runtime(CUSTOM) == deck.store.get_runtime(CUSTOM)
    finally:
        reopened.close()
    current = deck.store.snapshot()
    await deck.handle(update(callback=f"ui:apply:sensitive:{original.revision}"), None)
    assert deck.store.snapshot() == current
    await deck.handle(update(callback=f"ui:restore:{current.revision}"), None)
    assert deck.store.snapshot().settings.profile == "custom"
    assert dict(deck.store.snapshot().settings.detector_parameters)["price_1m"] == 7


async def test_typed_list_dialog_does_not_change_market_or_resurrect_after_cancel(deck):
    before = deck.store.snapshot()
    prompt = update("/addcoin")
    await deck.handle(prompt, None)
    await deck.handle(update(callback=callback_button(prompt, "ui:input:add:linear:")), None)
    await deck.handle(update("BTC,spot/ETH"), None)
    assert deck.store.snapshot().settings.instruments() == ("linear/BTCUSDT", "spot/ETHUSDT")
    assert deck.store.snapshot().settings.bybit_category == before.settings.bybit_category
    prompt = update("/removecoin")
    await deck.handle(prompt, None)
    await deck.handle(update(callback=callback_button(prompt, "ui:input:remove:linear:")), None)
    await deck.handle(update("отмена"), None)
    await deck.handle(update("BTC"), None)
    assert len(deck.store.snapshot().settings.instruments()) == 2


async def test_raw_diagnostic_file_and_summary_are_separate_readonly_paths(deck):
    request = update("Диагностика")
    await deck.handle(request, None)
    shown = request.effective_message.reply_text.call_args.args[0]
    assert "🛠 Диагностика" in shown and "Очереди разгружены" in shown
    assert len(request.effective_message.reply_text.call_args_list) == 1
    request = update(callback="ui:diag:file")
    request.effective_message.reply_document = AsyncMock()
    await deck.handle(request, None)
    args = request.effective_message.reply_document.call_args.kwargs
    assert args["filename"].endswith(".json")
    value = json.loads(args["document"].getvalue())
    assert value["configuration_revision"] == deck.store.snapshot().revision and "storage" in value


@pytest.mark.parametrize(
    "callback", ["ui:field:price_1m", "ui:apply:normal:1", "ui:clear:1", "ui:diag:file", "ui:alerts:on"]
)
async def test_new_callbacks_reject_foreign_and_group_before_any_state_read(deck, callback):
    before = deck.store.db.total_changes
    for request in (update(owner=False, callback=callback), update(group=True, callback=callback)):
        await deck.handle(request, None)
        request.effective_message.reply_text.assert_not_awaited()
    assert deck.store.db.total_changes == before


def test_compact_navigation_and_utf16_split_preserve_identifiers():
    root = menu()
    assert len(root.keyboard) == 3 and sum(map(len, root.keyboard)) == 6
    assert all(b.text in MENU_ACTIONS for row in root.keyboard for b in row)
    assert len(PUBLISHED_COMMANDS) < 12
    assert len(settings_keyboard(SimpleNamespace(settings=OwnerSettings())).inline_keyboard) <= 6
    text = "слово " * 600 + "linear/BTCUSDT/1m " + "😀" * 4000
    chunks = split_message(text)
    assert all(len(chunk.encode("utf-16-le")) // 2 <= 3500 for chunk in chunks)
    assert any("linear/BTCUSDT/1m" in chunk for chunk in chunks)
    assert "".join(chunks).replace(" ", "") == text.replace(" ", "")
    assert amount(1e6, compact=True) == "1 млн" and amount(0.0000000001) != "0"


async def test_history_keyset_pages_keep_distinct_events_and_show_observation_time(deck):
    from cryptowatcher.events import EventEngine

    from .test_events import NOW, observe

    engine = EventEngine(deck.store)
    for step in range(3):
        observe(engine, NOW + step * 900_000, tf=("1m", "3m", "5m")[step])
    await history_pages(deck)


async def test_cold_history_keeps_the_same_keyset_navigation_open_and_return(infrastructure, store):
    from cryptowatcher.events import EventEngine
    from tests.catalogue_fixture import move_events
    from tests.test_bounded_storage import bounded
    from tests.test_events import NOW, observe

    bounded(store)
    controller = Controller(
        infrastructure, store, SimpleNamespace(snapshot=AsyncMock(return_value=RadarResult({}, {}, 0)))
    )
    engine = EventEngine(store)
    for step in range(3):
        observe(engine, NOW + step * 900_000, tf=("1m", "3m", "5m")[step])
    expected = engine.history.events(100)
    move_events(store)
    assert engine.history.events(100) == expected
    await history_pages(controller)


async def history_pages(deck):
    request = update("История")
    await deck.handle(request, None)
    reply = request.effective_message.reply_text.call_args
    assert reply.args[0].startswith("🗂 История сигналов") and "Без уведомления" in reply.args[0]
    assert set(re.findall(r"№\d", reply.args[0])) == {"№1", "№2", "№3"}
    markup = reply.kwargs["reply_markup"]
    assert len({button.text for button in markup.inline_keyboard[0]}) == len(markup.inline_keyboard[0])
    first = {
        b.callback_data.split(":")[2]
        for row in markup.inline_keyboard
        for b in row
        if b.callback_data.startswith("ui:open:")
    }
    cursor = next(
        b.callback_data
        for row in markup.inline_keyboard
        for b in row
        if b.callback_data.startswith("ui:history:")
    )
    assert len(cursor.encode()) <= 64
    request = update(callback=cursor)
    await deck.handle(request, None)
    markup = request.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
    second = {
        b.callback_data.split(":")[2]
        for row in markup.inline_keyboard
        for b in row
        if b.callback_data.startswith("ui:open:")
    }
    assert first and second and first.isdisjoint(second)
    opened = next(
        b.callback_data
        for row in markup.inline_keyboard
        for b in row
        if b.callback_data.startswith("ui:open:")
    )
    request = update(callback=opened)
    await deck.handle(request, None)
    markup = request.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
    returned = next(
        b.callback_data
        for row in markup.inline_keyboard
        for b in row
        if (b.callback_data or "").startswith("ui:returnhistory:")
    )
    request = update(callback=returned)
    await deck.handle(request, None)
    markup = request.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
    actual = {
        b.callback_data.split(":")[2]
        for row in markup.inline_keyboard
        for b in row
        if b.callback_data.startswith("ui:open:")
    }
    assert actual == second


async def test_event_details_distinguish_muted_observation_and_preserve_original_json(deck):
    from cryptowatcher.events import EventEngine

    from .test_events import NOW, observe

    deck.store.mute("spot/BTCUSDT", (NOW + 3_600_000) / 1000)
    engine = EventEngine(deck.store)
    observe(engine)
    event = next(e for e in engine.history.events(20) if e["detector_id"] == "composite")
    original = json.dumps(event, sort_keys=True)
    request = update(callback="event:" + event["event_id"])
    await deck.handle(request, None)
    text = "\n".join(call.args[0] for call in request.effective_message.reply_text.call_args_list)
    assert "монета была заглушена" in text and "Event ID" in text and "Цена отсчёта" in text
    more = update(callback="ui:eventmore:" + event["event_id"])
    await deck.handle(more, None)
    more.callback_query.edit_message_text.assert_not_awaited()
    markup = more.effective_message.reply_text.call_args.kwargs["reply_markup"]
    assert any(
        b.text == "Карточка сигнала (JSON)" and b.callback_data == "ui:eventfile:" + event["event_id"]
        for row in markup.inline_keyboard
        for b in row
    )
    request = update(callback="ui:eventfile:" + event["event_id"])
    request.effective_message.reply_document = AsyncMock()
    await deck.handle(request, None)
    value = json.loads(request.effective_message.reply_document.call_args.kwargs["document"].getvalue())
    assert json.dumps(value, sort_keys=True) == original
    assert json.dumps(engine.history.get("event-head:" + event["event_id"]), sort_keys=True) == original


def test_diagnostics_show_working_files_and_active_queues(deck):
    data = {
        "storage": {"working_bytes": 2_900_000, "files": {"database": 2_500_000, "wal": 400_000, "shm": 0}},
        "radar": {"telegram_pending": 3},
        "digest": {"pending": 0},
        "ingestion": {"recovery_pending": 2},
    }
    assert "2.9 МБ" in diagnostic_summary(data)
    assert "Журнал WAL: 0.4 МБ" in diagnostic_section(data, "storage")
    queues = diagnostic_section(data, "queues")
    assert "Алертов к отправке: 3" in queues and "Дайджестов к отправке: 0" in queues
    assert "Потоков в очереди восстановления: 2" in queues
    assert "Контекст деривативов (необязательно): неизвестно" in diagnostic_summary({})
    assert "Дайджест: неизвестно" in diagnostic_summary({})
    snapshot = deck.store.snapshot()
    empty = snapshot.settings.changed(alert_universe_mode="custom")
    text = source_summary(
        SimpleNamespace(revision=4, settings=empty), {"active_streams": 1104, "at": 1000}, 1002
    )
    assert "Ручных закреплений нет" in text and "1 104" in text and "не подтверждено" in text


async def test_inline_panel_edits_are_quiet_and_missing_old_message_falls_back(deck):
    from telegram.error import BadRequest

    request = update(callback="ui:settings")
    request.callback_query.edit_message_text.side_effect = BadRequest("Message is not modified")
    before = deck.store.snapshot()
    await deck.handle(request, None)
    request.effective_message.reply_text.assert_not_awaited()
    assert deck.store.snapshot() == before
    request = update(callback="ui:settings")
    request.callback_query.edit_message_text.side_effect = BadRequest("Message can't be edited")
    await deck.handle(request, None)
    request.effective_message.reply_text.assert_awaited_once()


async def test_all_visible_readonly_panels_have_working_callbacks_and_bounded_data(deck):
    roots = ["⚙️ Настройки", "📡 Радар", "📋 Дайджест", "❔ Помощь"]
    pending = []
    seen = set()
    mutating = (
        "ui:apply:",
        "ui:scanmarket:",
        "ui:excludeinput:",
        "ui:watchinput:",
        "ui:panelinput:",
        "ui:enrichset:",
        "ui:active:",
        "ui:restore:",
        "ui:clear",
        "ui:radar_",
        "ui:alerts:on",
        "ui:alerts:off",
        "ui:cardset:",
        "ui:instedit:",
        "ui:digestswitch:",
        "ui:digestinput:",
        "digest:on",
        "digest:off",
        "enrichment:on",
        "enrichment:off",
        "detector:",
        "al:mute:",
    )
    before = (deck.store.snapshot(), deck.store.enabled(), deck.digest.preference())
    for root in roots:
        request = update(root)
        await deck.handle(request, None)
        pending.append(request)
    while pending:
        previous = pending.pop(0)
        calls = previous.effective_message.reply_text.call_args_list
        if previous.callback_query:
            calls += previous.callback_query.edit_message_text.call_args_list
        for call in calls:
            markup = call.kwargs.get("reply_markup")
            if not hasattr(markup, "inline_keyboard"):
                continue
            for row in markup.inline_keyboard:
                for button in row:
                    data = button.callback_data
                    key = re.sub(r"(?<=:)[0-9a-f]{12}(?=:|$)", "token", data or "")
                    if (
                        not data
                        or key in seen
                        or data.startswith(mutating)
                        or data.startswith(("ui:input:", "ui:cancel:"))
                    ):
                        continue
                    assert len(data.encode()) <= 64
                    seen.add(key)
                    request = update(callback=data)
                    request.effective_message.reply_document = AsyncMock()
                    await deck.handle(request, None)
                    texts = [c.args[0] for c in request.effective_message.reply_text.call_args_list]
                    texts += [c.args[0] for c in request.callback_query.edit_message_text.call_args_list]
                    assert not any("Действие не выполнено" in text for text in texts), (data, texts)
                    assert (deck.store.snapshot(), deck.store.enabled(), deck.digest.preference()) == before
                    pending.append(request)
    assert {
        "ui:card",
        "ui:instruments",
        "ui:coin:0:1:settings",
        "ui:parameter_group:price",
        "ui:field:breakout_lookback",
        "ui:diag:storage:help",
        "ui:diag:file:help",
        "ui:commands",
        "ui:digestinterval",
    } <= seen


async def test_owner_configures_major_instrument_markets_independently(deck):
    before = deck.store.snapshot()
    opened = update(callback="ui:instruments")
    await deck.handle(opened, None)
    buttons = {
        item.callback_data
        for row in opened.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard
        for item in row
    }
    assert {f"ui:coin:0:{before.revision}:settings", f"ui:coin:4:{before.revision}:settings"} <= buttons
    assert all(len(value.encode()) <= 64 for value in buttons if value)

    toggle = f"ui:instedit:spot/BTCUSDT:1m:{before.revision}"
    request = update(callback=toggle)
    await deck.handle(request, None)
    toggled = deck.store.snapshot()
    assert "Остались 3m, 5m, 15m" in request.callback_query.edit_message_text.call_args.args[0]
    assert toggled.settings.instrument_timeframes("linear/BTCUSDT") == ("1m", "3m", "5m", "15m")
    await deck.handle(update(callback=toggle), None)
    assert deck.store.snapshot() == toggled

    await deck.handle(update(callback=f"ui:instedit:spot/BTCUSDT:price:{toggled.revision}"), None)
    await deck.handle(update("1,25"), None)
    spot = deck.store.snapshot()
    assert spot.settings.instrument_profile("spot/BTCUSDT").price_move_min == 1.25
    await deck.handle(update(callback=f"ui:instedit:linear/BTCUSDT:turnover:{spot.revision}"), None)
    await deck.handle(update("1"), None)
    assert deck.store.snapshot() == spot and deck.store.get_runtime(INPUT)
    await deck.handle(update("4,5"), None)
    both = deck.store.snapshot()
    assert both.settings.instrument_profile("linear/BTCUSDT").turnover_spike_min == 4.5
    request = update(callback=f"ui:instedit:spot/BTCUSDT:reset:{both.revision}")
    await deck.handle(request, None)
    assert deck.store.snapshot() == both
    confirm = callback_button(request, "ui:instedit:spot/BTCUSDT:confirm:")
    await deck.handle(update(callback=confirm), None)
    reset = deck.store.snapshot().settings
    assert reset.instrument_profile("spot/BTCUSDT") is None
    assert reset.instrument_profile("linear/BTCUSDT") == both.settings.instrument_profile("linear/BTCUSDT")
    assert reset.instruments() == before.settings.instruments()


async def test_watchlist_pages_keep_all_instruments_without_message_flood(deck):
    before = deck.store.snapshot()
    names = tuple(f"spot/COIN{i}USDT" for i in range(24))
    deck.store.update(before.revision, before.settings.changed(watchlist=names))
    request = update("Список")
    await deck.handle(request, None)
    shown = request.effective_message.reply_text.call_args.args[0]
    assert "COIN9 · Spot" in shown and "COIN23" not in shown
    request = update(callback="ui:listpage:20")
    await deck.handle(request, None)
    shown = request.callback_query.edit_message_text.call_args.args[0]
    assert "COIN23 · Spot" in shown and "COIN0" not in shown
    assert deck.store.snapshot().settings.instruments() == names


async def test_mutes_pages_expose_all_saved_instruments_and_explicit_unmute(deck):
    import time

    for i in range(14):
        deck.store.mute(f"spot/COIN{i:02}USDT", time.time() + 3600)
    before = deck.store.snapshot()
    first = update("🔕 Mutes")
    await deck.handle(first, None)
    assert "COIN13USDT" not in first.effective_message.reply_text.call_args.args[0]
    second = update(callback=callback_button(first, "ui:mutespage:6:"))
    await deck.handle(second, None)
    third = update(callback=callback_button(second, "ui:mutespage:12:"))
    await deck.handle(third, None)
    shown = third.callback_query.edit_message_text.call_args
    assert "COIN13" in shown.args[0]
    target = next(
        b.callback_data
        for row in shown.kwargs["reply_markup"].inline_keyboard
        for b in row
        if b.text == "COIN13"
    )
    await deck.handle(update(callback=target), None)
    assert not deck.store.muted("spot/COIN13USDT", time.time())
    assert deck.store.muted("spot/COIN12USDT", time.time()) and deck.store.snapshot() == before


@pytest.mark.parametrize(("symbol", "label"), [("spot/ETHUSDT", "ETH"), ("linear/XRPUSDT", "Снять для XRP")])
async def test_mixed_market_mutes_follow_figma_order_and_keep_market_identity(
    deck, monkeypatch, symbol, label
):
    now = 1_800_000_000 // 86_400 * 86_400 + 15 * 3600
    monkeypatch.setattr("cryptowatcher.telegram_ui.time.time", lambda: now)
    entries = {
        "spot/ADAUSDT": now + 3600,
        "spot/BTCUSDT": now + 3600,
        "spot/ETHUSDT": now + 7200,
        "spot/LINKUSDT": now + 7200,
        "linear/SOLUSDT": now + 10_800,
        "linear/SUIUSDT": now + 10_800,
        "linear/XRPUSDT": now + 3600,
    }
    for key, expiry in reversed(tuple(entries.items())):
        deck.store.mute(key, expiry)
    first = update(callback="ui:mutes")
    await deck.handle(first, None)
    shown = first.callback_query.edit_message_text.await_args
    assert shown.args[0].splitlines()[2:5] == [
        "• ADA и BTC · Spot до 16:00 UTC",
        "• ETH и LINK · Spot до 17:00 UTC",
        "• SOL и SUI · Perpetual до 18:00 UTC",
    ]
    assert [[button.text for button in row] for row in shown.kwargs["reply_markup"].inline_keyboard] == [
        ["ADA", "BTC"],
        ["ETH", "LINK"],
        ["SOL", "SUI"],
        ["Следующие →"],
        ["← Уведомления"],
    ]
    second = update(callback=callback_button(first, "ui:mutespage:6:"))
    await deck.handle(second, None)
    page_two = second.callback_query.edit_message_text.await_args
    assert "• XRP · Perpetual до 16:00 UTC" in page_two.args[0]
    assert [[button.text for button in row] for row in page_two.kwargs["reply_markup"].inline_keyboard] == [
        ["Снять для XRP"],
        ["← Предыдущие"],
        ["← Уведомления"],
    ]
    returned = update(callback=callback_button(second, "ui:mutespage:0:"))
    await deck.handle(returned, None)
    assert returned.callback_query.edit_message_text.await_args.args[0] == shown.args[0]

    source = returned.callback_query.edit_message_text.await_args if symbol.startswith("spot/") else page_two
    target = next(
        button.callback_data
        for row in source.kwargs["reply_markup"].inline_keyboard
        for button in row
        if button.text == label
    )
    request = update(callback=target)
    await deck.handle(request, None)
    removed = request.callback_query.edit_message_text.await_args.args[0]
    assert (
        removed
        == f"🔔 Заглушение снято\n\n{symbol.split('/')[1]} · {'Spot' if symbol.startswith('spot/') else 'Perpetual'}\n\nНастройки остальных пар сохранены."
    )
    assert {key: deck.store.mute_until(key) for key in entries} == {**entries, symbol: 0}


@pytest.mark.parametrize("with_context", [True, False])
async def test_delivered_breakout_history_shows_stored_candle_and_confirmation_details(deck, with_context):
    from cryptowatcher.events import EventEngine
    from cryptowatcher.telegram_views import utc_clock

    from .test_events import NOW, window

    deck.change(active_detectors=("breakout",), alert_detectors=("breakout",), watchlist=("linear/SOLUSDT",))
    engine = EventEngine(deck.store)
    key = "linear/SOLUSDT"
    for tf, close in (("15m", 102), ("5m", 104.82)):
        candles = window(NOW, tf, close, turnover=1480)
        source, enrichment = deck.observation_context(key + "/" + tf, NOW, candles)
        engine.observe(
            key + "/" + tf,
            candles,
            1e6,
            0.01,
            NOW,
            live=True,
            source_context=source if with_context else None,
            enrichment=enrichment,
        )
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=10)))
    await deck.delivery.send_due(bot, NOW + 12_000)
    bot.send_message.assert_awaited_once()
    event = next(item for item in deck.history.events() if item["timeframe"] == "5m")
    decision, receipt = deck.ui.delivery_record(event["event_id"])
    assert receipt["event_id"] == event["event_id"]
    assert set(receipt["card_context"]["timeframes"]) == {"5m", "15m"}
    if not with_context:
        # Deliveries made before the card metadata existed remain readable.
        receipt.pop("card_context")
        deck.history.put("outbox:telegram:" + decision["delivery_id"], receipt)

    history = update("🗂 История")
    await deck.handle(history, None)
    button = callback_button(history, "ui:open:" + event["event_id"] + ":")
    opened = update(callback=button)
    await deck.handle(opened, None)
    shown = opened.callback_query.edit_message_text.await_args
    assert f"Пробой максимума · 5m · {utc_clock(NOW)}" in shown.args[0]
    assert "• Закрытие — 104,82 USDT" in shown.args[0]
    assert "Telegram подтвердил приём за 12 с" in shown.args[0]
    assert ("• Цена +4,82% · оборот ×3,7" in shown.args[0]) is with_context
    assert ("• Подтверждение на 5m и 15m" in shown.args[0]) is with_context
    assert [[button.text for button in row] for row in shown.kwargs["reply_markup"].inline_keyboard] == [
        ["Показатели", "Доставка"],
        ["📌 Закрепить", "🔕 Заглушить"],
        ["← История"],
    ]


def test_notification_separates_old_settings_from_expired_confirmations(deck):
    from copy import deepcopy

    from cryptowatcher.events import EventEngine
    from cryptowatcher.render import notification_text

    from .test_events import NOW, candidate, observe

    engine = EventEngine(deck.store)
    observe(engine)
    delivery = deepcopy(candidate(engine.history))
    event = engine.history.get("event-head:" + delivery["event_ids"][0])
    confirmation = next(iter(delivery["episode_snapshot"]["confirmations"].values()))
    fresh = {**confirmation, "settings_revision": event["settings_revision"]}
    stale = {**fresh, "fresh_until_ms": NOW - 1}
    different = {**fresh, "settings_revision": event["settings_revision"] - 1}
    delivery["episode_snapshot"]["confirmations"] = {
        "price/1m": fresh,
        "turnover/3m": {**stale, "timeframe": "3m"},
        "composite/5m": {**different, "timeframe": "5m"},
    }
    original = json.dumps(delivery, sort_keys=True)
    shown = notification_text(event, delivery, NOW)
    assert "✓ Подтверждение · 1m" in shown
    assert "3m" not in shown and "5m" not in shown
    assert json.dumps(delivery, sort_keys=True) == original


def test_notification_full_confirmation_grid_fits_without_mutating_event(deck):
    from copy import deepcopy

    from cryptowatcher.events import EventEngine
    from cryptowatcher.render import notification_text
    from cryptowatcher.telegram_views import FAMILY

    from .test_events import NOW, candidate, observe

    engine = EventEngine(deck.store)
    observe(engine)
    delivery = deepcopy(candidate(engine.history))
    event = deepcopy(engine.history.get("event-head:" + delivery["event_ids"][0]))
    confirmation = next(iter(delivery["episode_snapshot"]["confirmations"].values()))
    delivery["episode_snapshot"]["confirmations"] = {
        family + "/" + tf: {**confirmation, "settings_revision": event["settings_revision"], "timeframe": tf}
        for family in FAMILY
        for tf in ("1m", "3m", "5m", "15m")
    }
    original = json.dumps([event, delivery], sort_keys=True)
    shown = notification_text(event, delivery, NOW)
    assert shown.startswith("🟢 BTCUSDT") and "UTC · 0 с назад" in shown
    assert "✓ Подтверждение · 1m и 3m и 5m и 15m" in shown
    assert len(shown.encode("utf-16-le")) // 2 < 4096
    assert "<b>" not in shown and "**" not in shown
    assert json.dumps([event, delivery], sort_keys=True) == original


async def test_domain_detector_buttons_are_revision_safe_and_independent_from_legacy_notifications(deck):
    original = deck.store.snapshot()
    delivery = (deck.store.enabled(), deck.digest.preference())
    opened = update(callback="ui:detector_activity")
    await deck.handle(opened, None)
    reply = opened.callback_query.edit_message_text.call_args
    assert "Активные детекторы" in reply.args[0]
    choices = [
        b.callback_data
        for row in reply.kwargs["reply_markup"].inline_keyboard
        for b in row
        if (b.callback_data or "").startswith("ui:active:")
    ]
    assert len(choices) == 5 and all(len(c.encode()) <= 64 for c in choices)
    assert deck.store.snapshot() == original
    off = f"ui:active:price:off:{original.revision}"
    await deck.handle(update(callback=off), None)
    saved = deck.store.snapshot()
    assert "price" not in saved.settings.active_detectors
    assert saved.settings.alert_detectors == original.settings.alert_detectors
    assert (deck.store.enabled(), deck.digest.preference()) == delivery
    # The same old button cannot undo or replay a newer owner decision.
    again = update(callback=off)
    await deck.handle(again, None)
    assert deck.store.snapshot() == saved
    assert "Настройки уже изменились" in again.callback_query.edit_message_text.call_args.args[0]
    await deck.handle(update(callback=f"ui:active:price:on:{saved.revision}", owner=False), None)
    assert deck.store.snapshot() == saved
    for bad in (
        f"ui:active:unknown:on:{saved.revision}",
        f"ui:active:price:toggle:{saved.revision}",
        "ui:active:price:on:not-a-revision",
        "ui:active:price",
    ):
        request = update(callback=bad)
        await deck.handle(request, None)
        assert deck.store.snapshot() == saved
        texts = [
            call.args[0]
            for call in (
                *request.effective_message.reply_text.call_args_list,
                *request.callback_query.edit_message_text.call_args_list,
            )
        ]
        assert any("Действие не выполнено" in text or "Настройки уже изменились" in text for text in texts)
    await deck.handle(update(callback=f"detector:composite:off:{saved.revision}"), None)
    notification = deck.store.snapshot()
    assert notification.settings.alert_detectors == ()
    assert notification.settings.active_detectors == saved.settings.active_detectors
    with closing(Store(deck.store.path, deck.store.owner_id, readonly=True)) as reopened:
        assert reopened.snapshot() == notification


@pytest.mark.parametrize("request_data", ["/recompare", "/recompare obsolete-id", "recompare:obsolete-id"])
async def test_legacy_recompare_is_readonly_navigation_without_hidden_research(deck, request_data):
    request = update(callback=request_data) if request_data.startswith("recompare:") else update(request_data)
    before = list(deck.store.db.iterdump())
    await deck.handle(request, None)
    if request.callback_query:
        request.effective_message.reply_text.assert_not_called()
    else:
        assert request.effective_message.reply_text.call_args.args[0].startswith("Команда не найдена")
    assert list(deck.store.db.iterdump()) == before
