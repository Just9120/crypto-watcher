from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cryptowatcher.bot import Controller
from cryptowatcher.digest import MINUTE
from cryptowatcher.market import RadarResult
from cryptowatcher.storage import Store

from .conftest import update
from .test_digest import records


async def test_digest_toggle_is_independent_and_status_button_is_readonly(infrastructure, store):
    controller = Controller(
        infrastructure, store, SimpleNamespace(snapshot=AsyncMock(return_value=RadarResult({}, {}, 0)))
    )
    await controller.handle(update("/alerts off"), None)
    await controller.handle(update("/digest on 30"), None)
    assert store.enabled() is False and controller.digest.preference()["enabled"] is True
    assert store.snapshot().settings.digest_interval_min == 30
    before = store.db.total_changes
    await controller.handle(update(callback="digest:status"), None)
    assert store.db.total_changes == before
    await controller.handle(update(callback="digest:off"), None)
    assert controller.digest.preference()["enabled"] is False
    await controller.handle(update("/alerts on"), None)
    assert controller.digest.preference()["enabled"] is False and store.enabled() is True
    for bad in ("/digest on nan", "/digest x", "/horizons nan", "/analytics token"):
        before = store.db.total_changes
        await controller.handle(update(bad), None)
        assert store.db.total_changes == before


async def test_digest_opens_summary_then_independent_schedule_and_period(infrastructure, store):
    clock = [1_800_001_200_000]
    records(store, clock[0] - 2 * MINUTE)
    controller = Controller(infrastructure, store, SimpleNamespace(server_now=lambda: clock[0]))
    before = store.db.total_changes
    request = update("📋 Дайджест")
    await controller.handle(request, None)
    summary = request.effective_message.reply_text.call_args
    assert "📋 Обзор рынка" in summary.args[0] and "Spot — 2 · Perpetual — 1" in summary.args[0]
    keyboard = summary.kwargs["reply_markup"].inline_keyboard
    assert [[button.text for button in row] for row in keyboard] == [
        ["Подробности", "Обновить"],
        ["⚙️ Расписание"],
        ["← В меню"],
    ]
    first_period = summary.args[0].splitlines()[1]
    clock[0] += 2 * MINUTE
    details = update(callback=keyboard[0][0].callback_data)
    await controller.handle(details, None)
    assert first_period in details.callback_query.edit_message_text.call_args.args[0]
    refresh = update(callback=keyboard[0][1].callback_data)
    await controller.handle(refresh, None)
    assert first_period not in refresh.callback_query.edit_message_text.call_args.args[0]
    schedule = update(callback=keyboard[1][0].callback_data)
    await controller.handle(schedule, None)
    assert "Дайджест выключен" in schedule.callback_query.edit_message_text.call_args.args[0]
    assert store.db.total_changes == before

    await controller.handle(update(callback="ui:field:digest_interval_min"), None)
    await controller.handle(update("120"), None)
    assert store.snapshot().settings.digest_interval_min == 120
    assert not controller.digest.preference()["enabled"] and store.enabled()
    await controller.handle(update(callback="ui:digestswitch:on"), None)
    assert controller.digest.preference()["enabled"] and store.enabled()


async def test_scheduled_statistics_and_back_use_original_period_after_ack_and_restart(infrastructure, store):
    start = 1_800_000_000_000
    records(store, start)
    controller = Controller(infrastructure, store, SimpleNamespace())
    controller.digest.configure(True, start + MINUTE)
    end = start + 60 * MINUTE
    controller.digest.schedule(end)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=7)))
    await controller.digest.send_due(bot, end)
    sent = bot.send_message.call_args
    period = sent.args[1].splitlines()[1].removesuffix(" · по расписанию")
    keyboard = sent.kwargs["reply_markup"].inline_keyboard
    with closing(Store(store.path, store.owner_id)) as reopened:
        restored = Controller(infrastructure, reopened, SimpleNamespace(server_now=lambda: end + 20 * MINUTE))
        request = update(callback=keyboard[0][0].callback_data)
        await restored.handle(request, None)
        details = request.callback_query.edit_message_text.call_args
        assert period in details.args[0]
        assert "Spot · 2 движения" in details.args[0] and "Perpetual · 1 движение" in details.args[0]
        back = details.kwargs["reply_markup"].inline_keyboard[-1][0].callback_data
        request = update(callback=back)
        await restored.handle(request, None)
        assert request.callback_query.edit_message_text.call_args.args[0] == sent.args[1]
        schedule = update(callback=keyboard[0][1].callback_data)
        await restored.handle(schedule, None)
        schedule_card = schedule.callback_query.edit_message_text.call_args
        assert "Дайджест включён" in schedule_card.args[0]
        back = schedule_card.kwargs["reply_markup"].inline_keyboard[-1][0].callback_data
        request = update(callback=back)
        await restored.handle(request, None)
        assert request.callback_query.edit_message_text.call_args.args[0] == sent.args[1]
        restored.digest.schedule(start + 3 * 60 * MINUTE)
        stale = update(callback=keyboard[0][0].callback_data)
        await restored.handle(stale, None)
        assert "уже недоступны" in stale.callback_query.edit_message_text.call_args.args[0]
