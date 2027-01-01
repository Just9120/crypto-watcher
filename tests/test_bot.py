import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import CallbackQuery, Message, Update, User
from telegram.error import BadRequest, TelegramError

from cryptowatcher.bot import COMMANDS, Controller, application
from cryptowatcher.ingestion import BybitRadar
from cryptowatcher.market import RadarResult
from cryptowatcher.storage import Store
from cryptowatcher.universe import classify

from .conftest import update
from .test_universe import metadata


def result():
    return RadarResult(
        {
            "BTCUSDT": {
                "price": 100,
                "sma_tf_turnover": 250,
                "signal_timeframe": "5m",
                "price_change_tf": -3,
                "current_tf_turnover": 1000,
                "turnover_spike_ratio": 4,
                "turnover24h": 2000000,
                "candle_end_ms": 1800000000000,
                "meets_signal": True,
            }
        },
        {},
        1,
    )


@pytest.fixture
def controller(infrastructure, store):
    return Controller(
        infrastructure, store, SimpleNamespace(snapshot=AsyncMock(return_value=result()), close=AsyncMock())
    )


@pytest.mark.parametrize("command", list(COMMANDS))
async def test_every_command_rejects_stranger_without_state_access(controller, command):
    before = controller.store.db.total_changes
    message = update(f"/{command}", owner=False)
    await controller.handle(message, None)
    assert controller.store.db.total_changes == before
    message.effective_message.reply_text.assert_not_awaited()
    controller.market.snapshot.assert_not_awaited()


@pytest.mark.parametrize("callback", ["st:pm:1.0", "st:help", "al:mute:BYBIT:BTCUSDT:3600", "rb:all"])
async def test_callbacks_and_groups_cannot_mutate(controller, callback):
    before = controller.store.db.total_changes
    message = update(group=True, callback=callback)
    await controller.handle(message, None)
    assert controller.store.db.total_changes == before
    message.callback_query.answer.assert_awaited_once()
    controller.market.snapshot.assert_not_awaited()


async def test_owner_control_deck_list_mutations_and_restart(controller):
    for command in ("/start", "/settings", "/terms", "/help", "/watchlist"):
        message = update(command)
        await controller.handle(message, None)
        assert message.effective_message.reply_text.await_count > 0
    for command in ("/addcoin", "BTC,ETH,BTC", "/removecoin", "ETH"):
        await controller.handle(update(command), None)
    assert controller.store.snapshot().settings.custom_pairs == ("BTCUSDT",)
    request = update("/clearlist")
    await controller.handle(request, None)
    assert controller.store.snapshot().settings.custom_pairs == ("BTCUSDT",)
    confirm = request.effective_message.reply_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0]
    await controller.handle(update(callback=confirm.callback_data), None)
    reopened = Store(controller.store.path, controller.store.owner_id)
    try:
        assert reopened.snapshot().settings.custom_pairs == ()
    finally:
        reopened.close()


async def test_profiles_manual_detectors_history_and_callbacks_remain_owner_scoped(controller):
    before = controller.store.snapshot()
    await controller.handle(update("/profiles"), None)
    assert controller.store.snapshot() == before
    await controller.handle(update(callback="profile:normal"), None)
    assert controller.store.snapshot() == before
    await controller.handle(update(callback=f"ui:apply:normal:{before.revision}"), None)
    assert controller.store.snapshot().settings.profile == "normal"
    await controller.handle(update("/set breakout_lookback 28"), None)
    current = controller.store.snapshot()
    assert (
        current.settings.profile == "custom"
        and dict(current.settings.detector_parameters)["breakout_lookback"] == 28
    )
    await controller.handle(update("/set volatility_ratio nan"), None)
    assert controller.store.snapshot() == current
    await controller.handle(update(callback="detector:price:on"), None)
    assert controller.store.snapshot() == current
    await controller.handle(update(callback=f"detector:price:on:{current.revision}"), None)
    assert "price" in controller.store.snapshot().settings.alert_detectors
    state = controller.store.snapshot()
    for callback in (
        "deck:detectors",
        "profile:sensitive",
        "detector:composite:off",
        "event:00000000-0000-0000-0000-000000000000",
    ):
        await controller.handle(update(owner=False, callback=callback), None)
        assert controller.store.snapshot() == state
    message = update("/history")
    await controller.handle(message, None)
    assert "Сохранённых сигналов пока нет" in message.effective_message.reply_text.call_args.args[0]


async def test_preset_status_and_sample_show_effective_values_not_legacy_fields(controller):
    controller.change(price_move_min=7, turnover_spike_min=6, sma_periods=20, signal_timeframe="15m")
    await controller.handle(update("/profile normal"), None)
    snapshot = controller.store.snapshot()
    assert snapshot.settings.price_move_min == 7 and snapshot.settings.sma_periods == 20
    message = update(callback="ui:parameter_group:all")
    await controller.handle(message, None)
    text = message.callback_query.edit_message_text.call_args.args[0]
    assert "15m — 4%" in text and "Оборот — ×3 за 12 свечей" in text
    message = update("/sample_alert")
    await controller.handle(message, None)
    assert "SOLUSDT +4,60% · 15m" in message.effective_message.reply_text.call_args.args[0]
    assert "Оборот ×3,6" in message.effective_message.reply_text.call_args.args[0]
    assert controller.store.snapshot() == snapshot


@pytest.mark.parametrize(("category", "timeframe"), [("spot", "1m"), ("linear", "15m")])
async def test_sample_uses_active_settings_and_exposes_only_help(controller, category, timeframe):
    controller.change(
        bybit_category=category,
        signal_timeframe=timeframe,
        price_move_min=7,
        turnover_spike_min=6,
        liquidity_floor_24h=300_000_000,
    )
    before = controller.store.snapshot()
    changes = controller.store.db.total_changes
    message = update("/sample_alert")
    await controller.handle(message, None)
    reply = message.effective_message.reply_text.call_args
    text = reply.args[0]
    assert text.startswith("🧪 Пример · данные условные")
    assert f"🟢 SOLUSDT +7,60% · {timeframe}" in text
    assert "Оборот ×6,6 от обычного" in text and "За 24ч — 300 млн USDT" in text
    assert ("Spot" if category == "spot" else "Perpetual") in text
    buttons = [button for row in reply.kwargs["reply_markup"].inline_keyboard for button in row]
    assert not any(button.url for button in buttons)
    assert {button.callback_data for button in buttons} == {"ui:terms:sample", "ui:help"}
    assert controller.store.snapshot() == before
    assert controller.store.db.total_changes == changes
    controller.market.snapshot.assert_not_awaited()


async def test_sample_accepts_finite_extremes_without_overflow(controller):
    from cryptowatcher.render import sample_alert_text

    controller.change(
        price_move_min=sys.float_info.max,
        turnover_spike_min=sys.float_info.max,
        liquidity_floor_24h=sys.float_info.max,
    )
    # The old sample's liquidity multiplier overflowed valid finite settings.
    text = sample_alert_text(controller.store.snapshot())
    assert "inf" not in text.lower() and "nan" not in text.lower()
    message = update("/sample_alert")
    await controller.handle(message, None)
    assert message.effective_message.reply_text.call_args.kwargs["reply_markup"] is not None


async def test_noop_and_message_not_modified_are_quiet(controller):
    revision = controller.store.snapshot().revision
    legacy = update(callback="st:pm:7.0")
    await controller.handle(legacy, None)
    assert controller.store.snapshot().revision == revision
    assert "Настройки уже изменились" in legacy.effective_message.reply_text.call_args.args[0]
    message = update(callback="st:refresh")
    message.callback_query.edit_message_text.side_effect = BadRequest("Message is not modified")
    await controller.handle(message, None)
    message.effective_message.reply_text.assert_not_awaited()
    await controller.handle(update(callback="st:noop"), None)
    assert controller.store.snapshot().revision == revision


async def test_manual_invalid_value_and_legacy_callbacks_preserve_values(controller):
    before = controller.store.snapshot()
    await controller.handle(update("/set price_move_min nan"), None)
    assert controller.store.snapshot() == before
    await controller.handle(update(callback="st:src:CMC"), None)
    await controller.handle(update(callback="al:coin:CMC:BTC"), None)
    assert controller.store.snapshot() == before
    controller.market.snapshot.assert_not_awaited()
    await controller.handle(update("/set price_move_min 7"), None)
    assert controller.store.snapshot().settings.price_move_min == 7


async def test_settings_changed_during_fetch_discards_poll_and_status(controller):
    async def fetch(settings):
        snapshot = controller.store.snapshot()
        controller.store.update(
            snapshot.revision, snapshot.settings.changed(price_move_min=settings.price_move_min + 1)
        )
        return result()

    controller.market.snapshot.side_effect = fetch
    context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await controller.poll(context)
    context.bot.send_message.assert_not_awaited()
    assert controller.store.get_runtime("last_poll_status")["state"] == "DISCARDED"
    message = update("/status")
    await controller.handle(message, None)
    assert "Настройки уже изменились" in message.effective_message.reply_text.call_args.args[0]


async def test_failed_send_does_not_consume_cooldown_and_same_candle_is_not_repeated(controller):
    context = SimpleNamespace(
        bot=SimpleNamespace(send_message=AsyncMock(side_effect=TelegramError("never-echo-this-secret")))
    )
    await controller.poll(context)
    assert controller.store.get_runtime("last_alert:spot:BTCUSDT:5m") is None
    assert "never-echo" not in str(controller.diagnostics())
    controller.store.put_runtime("last_poll_ts", 0)
    context.bot.send_message.side_effect = None
    await controller.poll(context)
    sent = controller.store.get_runtime("last_alert:spot:BTCUSDT:5m")
    assert sent["candle_end_ms"] == 1800000000000
    controller.store.put_runtime("last_poll_ts", 0)
    controller.store.put_runtime("last_alert:spot:BTCUSDT:5m", {**sent, "at": 0})
    await controller.poll(context)
    assert context.bot.send_message.await_count == 2


async def test_mute_and_delivery_off_keep_market_calculation(controller):
    context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await controller.handle(update("/alerts off"), None)
    await controller.poll(context)
    controller.market.snapshot.assert_awaited_once()
    context.bot.send_message.assert_not_awaited()
    await controller.handle(update("/alerts on"), None)
    legacy = update(callback="al:mute:BYBIT:BTCUSDT:3600")
    legacy.callback_query.message = SimpleNamespace(text="BTCUSDT · Spot USDT")
    await controller.handle(legacy, None)
    controller.store.put_runtime("last_poll_ts", 0)
    await controller.poll(context)
    context.bot.send_message.assert_not_awaited()


async def test_unmute_all_preserves_owner_config(controller):
    snapshot = controller.store.snapshot()
    controller.store.mute("BTCUSDT", 2000000000)
    controller.store.mute("ETHUSDT", 2000000000)
    await controller.handle(update("/unmute all"), None)
    assert not controller.store.muted("BTCUSDT", 100)
    assert not controller.store.muted("ETHUSDT", 100)
    assert controller.store.snapshot() == snapshot


async def test_application_identity_guard_before_command_registration(controller):
    app = application(controller)
    wrong_bot = SimpleNamespace(
        get_me=AsyncMock(return_value=SimpleNamespace(id=1)), set_my_commands=AsyncMock()
    )
    from cryptowatcher.config import ConfigError

    with pytest.raises(ConfigError, match="identity mismatch"):
        await app.post_init(SimpleNamespace(bot=wrong_bot))
    wrong_bot.set_my_commands.assert_not_awaited()


async def test_legacy_warmup_does_not_fetch_or_send(controller):
    before = controller.store.db.total_changes
    await controller.warmup_poll(SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock())))
    controller.market.snapshot.assert_not_awaited()
    assert controller.store.db.total_changes == before


@pytest.mark.parametrize("field", ["active_detectors", "alert_detectors"])
async def test_legacy_poll_respects_domain_activation_and_notification_selection(controller, field):
    saved = controller.store.snapshot()
    controller.store.update(saved.revision, saved.settings.changed(**{field: ()}))
    context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await controller.poll(context)
    context.bot.send_message.assert_not_awaited()


async def test_additional_owner_commands_use_same_owner_state_and_reject_foreign_callbacks(controller):
    from dataclasses import replace

    primary = controller.store.owner_id
    extra = primary + 1
    controller.infrastructure = replace(controller.infrastructure, additional_owner_id=extra)
    before = controller.store.snapshot()
    request = update("/set price_move_min 3")
    request.effective_user.id = request.effective_chat.id = extra
    await controller.handle(request, None)
    after = controller.store.snapshot()
    assert after.revision == before.revision + 1
    assert after.settings.price_move_min == 3
    assert controller.store.owner_id == controller.infrastructure.delivery_chat_id == primary
    request.effective_message.reply_text.assert_awaited()
    foreign = update(callback="ui:home", owner=False)
    await controller.handle(foreign, None)
    assert foreign.callback_query.answer.await_args.args[0].startswith("🔒 Радар доступен только владельцу")
    assert foreign.callback_query.answer.await_args.kwargs == {"show_alert": True}
    foreign.callback_query.edit_message_text.assert_not_awaited()
    assert controller.store.snapshot() == after
    primary_request = update("/settings")
    await controller.handle(primary_request, None)
    primary_request.effective_message.reply_text.assert_awaited()


async def test_application_registers_identical_commands_for_both_owner_private_chats(controller):
    from dataclasses import replace

    primary = controller.infrastructure.owner_id
    controller.infrastructure = replace(controller.infrastructure, additional_owner_id=primary + 1)
    bot = SimpleNamespace(
        get_me=AsyncMock(return_value=SimpleNamespace(id=controller.infrastructure.expected_bot_id)),
        set_my_commands=AsyncMock(),
    )
    app = application(controller)
    await app.post_init(SimpleNamespace(bot=bot))
    calls = bot.set_my_commands.await_args_list
    assert [call.kwargs["scope"].chat_id for call in calls] == [primary, primary + 1]
    assert calls[0].args[0] == calls[1].args[0]


async def test_unknown_command_uses_the_real_ptb_router_and_current_bot(controller, monkeypatch):
    app = application(controller)
    reply = AsyncMock()
    monkeypatch.setattr(Message, "reply_text", reply)
    object.__setattr__(app, "_initialized", True)
    object.__setattr__(
        app.bot,
        "_bot_user",
        User(controller.infrastructure.expected_bot_id, "Radar", True, username="test_radar"),
    )

    def command(message_text, user_id, chat_type="private"):
        return Update.de_json(
            {
                "update_id": 1,
                "message": {
                    "message_id": 1,
                    "date": 1_900_000_000,
                    "from": {"id": user_id, "first_name": "Test", "is_bot": False},
                    "chat": {"id": user_id if chat_type == "private" else -7, "type": chat_type},
                    "text": message_text,
                    "entities": [
                        {"type": "bot_command", "offset": 0, "length": len(message_text.split()[0])}
                    ],
                },
            },
            app.bot,
        )

    owner = controller.store.owner_id
    await app.process_update(command("/unknown@test_radar", owner))
    reply.assert_awaited_once()
    assert reply.await_args.args[0].startswith("Команда не найдена")

    for incoming in (
        command("/unknown@other_bot", owner),
        command("/unknown", owner + 1),
        command("/unknown", owner, "group"),
    ):
        await app.process_update(incoming)
    reply.assert_awaited_once()

    await app.process_update(command("/help@test_radar", owner))
    assert reply.await_count == 2
    assert reply.await_args.args[0].startswith("❔ Помощь")


@pytest.mark.parametrize("outcome", ["cancelled", "discovered", "timed_out", "already_ready"])
async def test_watch_discovery_keeps_the_ptb_update_queue_responsive(
    infrastructure, store, monkeypatch, outcome
):
    radar = BybitRadar(store)
    controller = Controller(infrastructure, store, radar)
    release_discovery = asyncio.Event()

    async def discover_locally():
        await release_discovery.wait()
        instrument, _ = classify("linear", metadata(symbol="SOLUSDT", market="linear"))
        assert instrument is not None
        now = asyncio.get_running_loop().time()
        radar.instruments[instrument.key] = instrument
        radar.tickers[instrument.key] = {"turnover24h": "9000000"}
        radar.metadata_at["linear"] = radar.tickers_at["linear"] = now

    async def hold():
        await asyncio.Future()

    monkeypatch.setattr(radar, "_manager", discover_locally)
    for name in ("_diagnostic_loop", "_configuration_loop", "_worker"):
        monkeypatch.setattr(radar, name, hold)
    monkeypatch.setattr("cryptowatcher.telegram_ui.WATCH_DISCOVERY_POLL_SECONDS", 0.01)
    if outcome == "timed_out":
        monkeypatch.setattr("cryptowatcher.telegram_ui.WATCH_DISCOVERY_WAIT_SECONDS", 0.15)

    app = application(controller)
    assert app.update_processor.max_concurrent_updates == 1
    reply, edit, answer = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(Message, "reply_text", reply)
    monkeypatch.setattr(CallbackQuery, "edit_message_text", edit)
    monkeypatch.setattr(CallbackQuery, "answer", answer)
    object.__setattr__(app, "_initialized", True)
    account = User(infrastructure.expected_bot_id, "Radar", True, username="test_radar")
    object.__setattr__(app.bot, "_bot_user", account)
    for job in app.job_queue.jobs():
        job.schedule_removal()

    owner = {"id": store.owner_id, "first_name": "Owner", "is_bot": False}
    message = {"message_id": 1, "date": 1_900_000_000, "chat": {"id": store.owner_id, "type": "private"}}

    async def send_update(*, text=None, callback=None):
        if callback is None:
            data = {"message": {**message, "from": owner, "text": text}}
        else:
            data = {
                "callback_query": {
                    "id": "1",
                    "from": owner,
                    "chat_instance": "owner",
                    "data": callback,
                    "message": {**message, "from": account.to_dict(), "text": "Открытая панель"},
                }
            }
        await app.update_queue.put(Update.de_json({"update_id": 1, **data}, app.bot))
        await asyncio.wait_for(app.update_queue.join(), timeout=2)

    await radar.start()
    started = store.snapshot()
    await app.start()
    try:
        await send_update(callback="ui:watchpin:linear")
        before = edit.await_args.kwargs["reply_markup"]
        prompt_cancel = before.inline_keyboard[-1][0].callback_data
        await send_update(callback=prompt_cancel)
        assert edit.await_args.args[0].startswith("⭐ Мой список")
        await send_update(callback="ui:watchpin:linear")

        if outcome == "already_ready":
            release_discovery.set()
            await radar._tasks[0]
        await send_update(text="SOL")

        if outcome == "already_ready":
            assert reply.await_args.args[0].startswith("✅ SOL закреплён")
            assert not controller.ui.watch_tasks
        else:
            assert (
                reply.await_args.args[0]
                == "⏳ Проверяю SOLUSDT · Perpetual\n\nСверяю доступность и суточный оборот."
            )
            (pending,) = controller.ui.watch_tasks
            assert store.snapshot() == started and not pending.done()
            if outcome == "cancelled":
                cancel = reply.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
                await send_update(callback=cancel)
                assert edit.await_args.args[0] == "Ввод отменён\n\nИзменений нет."
                assert edit.await_args.kwargs["reply_markup"].inline_keyboard[0][0].text == "Открыть список"
                release_discovery.set()
                await radar._tasks[0]
                await asyncio.gather(pending, return_exceptions=True)
                assert pending.cancelled()
                reply.assert_awaited_once()
            else:
                if outcome == "discovered":
                    release_discovery.set()
                await asyncio.wait_for(pending, timeout=2)
        if outcome in ("already_ready", "discovered"):
            assert store.snapshot().settings.instruments() == ("linear/SOLUSDT",)
            assert reply.await_args.args[0].startswith("✅ SOL закреплён")
        else:
            assert store.snapshot() == started
            if outcome == "timed_out":
                assert reply.await_args.args[0].startswith("Данные Bybit пока недоступны")
        assert not controller.ui.watch_validation
    finally:
        await app.stop()
        await controller.ui.close_watch_validation()
        await radar.close()
