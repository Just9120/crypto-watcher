import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cryptowatcher.bot import Controller
from cryptowatcher.enrichment_runtime import Enrichment
from cryptowatcher.events import EventEngine, History, identity
from cryptowatcher.ingestion import BybitRadar
from cryptowatcher.market import MarketError
from cryptowatcher.render import event_text
from cryptowatcher.source_context import at, save
from cryptowatcher.storage import Store

from .conftest import update
from .test_enrichment import NOW, instruments, ticker
from .test_events import window as history


@pytest.fixture
async def enriched(store):
    market = BybitRadar(store)
    market.observe_clock(NOW)
    spot, perp = instruments()
    market.instruments = {s.key: s for s in (spot, perp)}
    market.streams = {s.key + "/1m" for s in (spot, perp)}
    market.server_now = lambda: NOW
    market.refresh_tickers = AsyncMock()
    market._get = AsyncMock(
        return_value={
            "time": NOW,
            "result": {
                "category": "linear",
                "symbol": perp.symbol,
                "list": [
                    {"timestamp": str(NOW), "openInterest": "120"},
                    {"timestamp": str(NOW - 300_000), "openInterest": "100"},
                ],
            },
        }
    )
    with store.db:
        for item in (spot, perp):
            save(store, "ticker", item.key, ticker())
    instance = Enrichment(store, market)
    yield instance
    await market.close()


async def test_off_zero_requests_enable_shared_cadence_restart_and_causal_cutoff(enriched, store):
    await enriched.work(NOW)
    enriched.market.refresh_tickers.assert_not_called()
    enriched.market._get.assert_not_called()
    assert enriched.context("spot/BTCUSDT", NOW)["state"] == "DISABLED"
    store.update(store.snapshot().revision, store.snapshot().settings.changed(enrichment_enabled=True))
    await enriched.work(NOW)
    assert enriched.market.refresh_tickers.call_count == 2
    assert all(c.kwargs == {"max_age": 60} for c in enriched.market.refresh_tickers.call_args_list)
    assert enriched.market._get.call_count == 1
    snapshot = enriched.context("spot/BTCUSDT", NOW)
    assert snapshot["state"] == "COMPLETE"
    assert snapshot["metrics"]["oi_change_pct_5min"]["value"] == pytest.approx(20)
    assert enriched.context("spot/BTCUSDT", NOW - 1)["state"] == "MISSING"
    assert enriched.context("linear/BTCUSDT", NOW)["mapping"] == "DIRECT_PERPETUAL"
    restarted = Enrichment(store, enriched.market)
    await restarted.work(NOW + 299_999)
    assert enriched.market._get.call_count == 1
    assert (
        restarted.context("spot/BTCUSDT", NOW + 60_001)["metrics"]["open_interest_base"]["state"] == "STALE"
    )


async def test_optional_failure_recovery_priority_and_owner_revision_cancel(enriched, store):
    store.update(store.snapshot().revision, store.snapshot().settings.changed(enrichment_enabled=True))
    enriched.market._pending["spot/BTCUSDT/1m"] = (0, 1)
    await enriched.work(NOW)
    enriched.market._get.assert_not_called()
    assert enriched.diagnostics()["worker"]["state"] == "WAITING_FOR_CORE_RECOVERY"
    enriched.market._pending.clear()
    enriched.market._get.side_effect = MarketError("test_only")
    await enriched.work(NOW)
    context = enriched.context("spot/BTCUSDT", NOW)
    assert context["state"] == "PARTIAL" and context["metrics"]["funding_rate_pct"]["state"] == "FRESH"
    assert context["metrics"]["oi_change_base_5min"]["state"] == "MISSING"
    assert at(store, "oi", "linear/BTCUSDT", NOW) is None
    assert enriched.diagnostics()["worker"]["errors"] == {"linear/BTCUSDT/oi": "MarketError"}

    async def disable(*_):
        store.update(store.snapshot().revision, store.snapshot().settings.changed(enrichment_enabled=False))
        return enriched.market._get.return_value

    enriched.market._get.side_effect = disable
    enriched.market.server_now = lambda: NOW + 300_000
    await enriched.work(NOW + 300_000)
    assert at(store, "oi", "linear/BTCUSDT", NOW + 300_000) is None
    assert enriched.context("spot/BTCUSDT", NOW)["state"] == "DISABLED"


@pytest.mark.parametrize(
    "result",
    [
        {"category": "spot", "symbol": "BTCUSDT", "list": []},
        {"category": "linear", "symbol": "ETHUSDT", "list": []},
        {
            "category": "linear",
            "symbol": "BTCUSDT",
            "list": [{"timestamp": str(NOW + 1), "openInterest": "1"}],
        },
        {"category": "linear", "symbol": "BTCUSDT", "list": [{"timestamp": str(NOW), "openInterest": "nan"}]},
        {
            "category": "linear",
            "symbol": "BTCUSDT",
            "list": [{"timestamp": str(NOW), "openInterest": "1"}] * 2,
        },
    ],
)
async def test_invalid_optional_pages_do_not_publish_oi_or_hide_other_metrics(enriched, store, result):
    store.update(store.snapshot().revision, store.snapshot().settings.changed(enrichment_enabled=True))
    enriched.market._get.return_value = {"time": NOW, "result": result}
    await enriched.work(NOW)
    assert at(store, "oi", "linear/BTCUSDT", NOW) is None
    assert enriched.context("spot/BTCUSDT", NOW)["metrics"]["funding_rate_pct"]["value"] == pytest.approx(
        0.01
    )


async def test_ticker_refresh_coalesces_concurrent_clients_and_respects_age(enriched, monkeypatch):
    market = enriched.market
    del market.refresh_tickers
    elapsed = 1.0
    monkeypatch.setattr("cryptowatcher.ingestion.time.monotonic", lambda: elapsed)
    market._get = AsyncMock(
        return_value={"time": NOW, "result": {"list": [{"symbol": "BTCUSDT", **ticker()["values"]}]}}
    )
    market.server_now = lambda: NOW + 1
    await asyncio.gather(market.refresh_tickers("linear", 60), market.refresh_tickers("linear", 300))
    assert market._get.call_count == 1
    elapsed += 59.9
    await market.refresh_tickers("linear", 60)
    assert market._get.call_count == 1
    elapsed += 0.1
    market.server_now = lambda: NOW + 60_000
    await market.refresh_tickers("linear", 60)
    assert market._get.call_count == 2


async def test_owner_controls_frozen_event_independent_perpetual_and_no_threshold_changes(
    enriched, store, infrastructure
):
    controller = Controller(infrastructure, store, enriched.market)
    baseline = store.snapshot().settings
    for command in ("/enrichment on", "/derivatives spot/BTC", "/compare", "/recompare bad"):
        before = store.db.total_changes
        await controller.handle(update(command, owner=False), None)
        await controller.handle(update(command, group=True), None)
        assert store.db.total_changes == before
    for callback in (
        "enrichment:on",
        "enrichment:off",
        "enrichment:status",
        "derivatives:spot/BTC",
        "recompare:" + identity("missing"),
    ):
        before = store.db.total_changes
        await controller.handle(update(callback=callback, owner=False), None)
        await controller.handle(update(callback=callback, group=True), None)
        assert store.db.total_changes == before
    await controller.handle(update("/enrichment on"), None)
    assert store.snapshot().settings.changed(enrichment_enabled=False) == baseline
    await controller.enrichment_job(None)
    assert store.db.execute("SELECT 1 FROM runtime WHERE key GLOB 'source-context:v1:mapping:*'").fetchone()
    engine = EventEngine(store)
    direct = controller.enrichment_context("linear/BTCUSDT", NOW)
    assert direct["mapping"] == "DIRECT_PERPETUAL"
    assert direct["metrics"]["funding_rate_pct"]["value"] == pytest.approx(0.01)
    value = controller.enrichment_context("spot/BTCUSDT", NOW)
    for market in ("spot", "linear"):
        engine.observe(
            market + "/BTCUSDT/3m",
            history(tf="3m"),
            1e6,
            0.01,
            NOW,
            live=True,
            enrichment=controller.enrichment_context(market + "/BTCUSDT", NOW),
        )
    events = History(store).events(20)
    assert {e["market_type"] for e in events} == {"spot", "linear"}
    spot = next(e for e in events if e["market_type"] == "spot" and e.get("enrichment") == value)
    assert spot["enrichment"] == value
    old = spot["enrichment"]["metrics"]["funding_rate_pct"]["value"]
    with store.db:
        save(store, "ticker", "linear/BTCUSDT", {**ticker(fundingRate="0.9"), "available_at_ms": NOW + 1})
    shown = event_text(History(store).get("event-head:" + spot["event_id"]), NOW + 60_001)
    assert "Funding: 0.01 % · устарел" in shown and "BYBIT_REST_TICKERS" in shown
    assert (
        History(store).get("event-head:" + spot["event_id"])["enrichment"]["metrics"]["funding_rate_pct"][
            "value"
        ]
        == old
    )
    before = store.snapshot()
    await controller.handle(update(callback="enrichment:status"), None)
    await controller.handle(update(callback="derivatives:spot/BTC"), None)
    await controller.handle(update("/compare"), None)
    assert store.snapshot() == before


async def test_reopened_cards_contain_frozen_enrichment_and_no_future_replacement(enriched, store):
    store.update(store.snapshot().revision, store.snapshot().settings.changed(enrichment_enabled=True))
    await enriched.work(NOW)
    frozen = enriched.context("spot/BTCUSDT", NOW)
    EventEngine(store).observe("spot/BTCUSDT/1m", history(), 1e6, 0.01, NOW, live=True, enrichment=frozen)
    with store.db:
        save(store, "ticker", "linear/BTCUSDT", {**ticker(fundingRate="0.5"), "available_at_ms": NOW + 1})
    assert enriched.context("spot/BTCUSDT", NOW)["metrics"]["funding_rate_pct"]["value"] == pytest.approx(
        0.01
    )
    assert enriched.context("spot/BTCUSDT", NOW + 1)["metrics"]["funding_rate_pct"]["value"] == 50
    reader = Store(store.path, store.owner_id, readonly=True)
    try:
        events = History(reader).events()
        assert events and all(e["enrichment"] == frozen for e in events)
    finally:
        reader.close()


async def test_context_plus_all_timeframes_confirmation_fits_telegram_limit(enriched, store, infrastructure):
    owner = store.snapshot()
    store.update(
        owner.revision,
        owner.settings.changed(
            enrichment_enabled=True, active_detectors=("price",), alert_detectors=("price",)
        ),
    )
    await enriched.work(NOW)
    context = enriched.context("spot/BTCUSDT", NOW)
    controller = Controller(infrastructure, store, enriched.market)
    for tf in ("1m", "3m", "5m", "15m"):
        controller.engine.observe(
            "spot/BTCUSDT/" + tf, history(tf=tf, close=108), 1e6, 0.01, NOW, live=True, enrichment=context
        )
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=3)))
    await controller.delivery.send_due(bot, NOW + 2000)
    sent = bot.send_message.call_args
    text = sent.args[1]
    assert "Есть дополнительный контекст деривативов — в подробностях." in text
    assert "✓ Подтверждение · 1m и 3m и 5m и 15m" in text
    assert len(text.encode("utf-16-le")) // 2 < 4096

    more = sent.kwargs["reply_markup"].inline_keyboard[-1][0].callback_data
    request = update(callback=more)
    await controller.handle(request, None)
    request.callback_query.edit_message_text.assert_not_awaited()
    card = request.effective_message.reply_text.call_args
    event_id = more.split(":")[-1]
    event = controller.history.get("event-head:" + event_id)
    assert "Свеча закрыта" in card.args[0] and f"Цена +8% за {event['timeframe']}" in card.args[0]
    futures = next(
        button.callback_data
        for row in card.kwargs["reply_markup"].inline_keyboard
        for button in row
        if button.text == "Фьючерсы"
    )
    assert futures.endswith(event_id)
    with store.db:
        save(store, "ticker", "linear/BTCUSDT", {**ticker(fundingRate="0.5"), "available_at_ms": NOW + 1})
    enriched.market.server_now = lambda: NOW + 1
    before = store.db.total_changes
    request = update(callback=futures)
    await controller.handle(request, None)
    details = request.callback_query.edit_message_text.call_args
    assert "Funding: 0.01 % · свежий" in details.args[0] and "Разница Spot/Perpetual:" in details.args[0]
    assert "BYBIT_REST_TICKERS" in details.args[0]
    assert len(details.args[0].encode("utf-16-le")) // 2 < 4096
    current = details.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    request = update(callback=current)
    await controller.handle(request, None)
    assert "Funding: 50 %" in request.callback_query.edit_message_text.call_args.args[0]
    assert controller.history.get("event-head:" + event_id)["enrichment"] == context
    assert store.db.total_changes == before


async def test_spot_details_explain_missing_contract_without_showing_a_futures_quote(
    enriched, store, infrastructure
):
    owner = store.snapshot()
    store.update(owner.revision, owner.settings.changed(enrichment_enabled=True))
    enriched.market.instruments.pop("linear/BTCUSDT")
    await enriched.work(NOW)
    context = enriched.context("spot/BTCUSDT", NOW)
    assert context["reason"] == "PERPETUAL_MISSING"
    controller = Controller(infrastructure, store, enriched.market)
    controller.engine.observe("spot/BTCUSDT/1m", history(), 1e6, 0.01, NOW, live=True, enrichment=context)
    event = next(event for event in controller.history.events() if event["detector_id"] == "price")
    request = update(callback="al:more:" + event["event_id"])
    await controller.handle(request, None)
    markup = request.effective_message.reply_text.call_args.kwargs["reply_markup"]
    futures = next(
        button.callback_data for row in markup.inline_keyboard for button in row if button.text == "Фьючерсы"
    )
    request = update(callback=futures)
    await controller.handle(request, None)
    reply = request.callback_query.edit_message_text.call_args
    assert "Не удалось однозначно определить контракт" in reply.args[0] and "Funding:" not in reply.args[0]
    assert reply.kwargs["reply_markup"].inline_keyboard[0][0].text == "Как это работает"


def test_g3_settings_default_off_readback_backup_and_method_change_fail_closed(store, tmp_path):
    settings = store.snapshot().settings.payload()
    settings.pop("enrichment_enabled")
    from cryptowatcher.config import OwnerSettings

    assert OwnerSettings.from_payload(settings).enrichment_enabled is False
    store.update(store.snapshot().revision, store.snapshot().settings.changed(enrichment_enabled=True))
    path = tmp_path / "backup.sqlite"
    store.backup(path)
    restored = Store(path, store.owner_id)
    assert restored.snapshot() == store.snapshot()
    restored.close()
    from cryptowatcher.storage import StateError

    market = SimpleNamespace()
    with store.db:
        History(store).put("enrichment-method:1", {"version": "1", "mapping": "changed"})
    with pytest.raises(StateError, match="without a new version"):
        Enrichment(store, market)
