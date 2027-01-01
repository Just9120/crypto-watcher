"""Owner-only Telegram entrypoints, revision-safe polling and diagnostic views."""

from __future__ import annotations

import logging
import sqlite3
import time
import uuid
import zlib
from datetime import datetime
from math import isfinite
from typing import Any

from telegram import BotCommand, BotCommandScopeChat, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .config import (
    ConfigError,
    Infrastructure,
    authorized,
    instrument_key,
    normalize_pair,
    number,
)
from .detector_config import FAMILIES, PARAMETERS, effective_parameters
from .detectors import DetectorUnavailable, baseline
from .digest import Digest
from .enrichment_runtime import Enrichment
from .events import EventEngine, History
from .ingestion import BybitRadar
from .market import BybitREST, MarketError
from .render import (
    SAMPLE_SYMBOL,
    alert_keyboard,
    enrichment_keyboard,
    enrichment_text,
    live_alert_keyboard,
    menu,
    notification_entities,
    notification_text,
    profiles_keyboard,
    quote_text,
    sample_alert_text,
    settings_keyboard,
    settings_text,
)
from .source_context import context as public_context
from .sources import Candle
from .storage import RevisionConflict, Store
from .telegram_delivery import TelegramDelivery
from .telegram_ui import ControlDeck
from .telegram_views import keyboard, panel_entities, split_message

logger = logging.getLogger(__name__)
COMMANDS = {
    "start": "Открыть главное меню",
    "help": "Помощь",
    "status": "Рынок и состояние данных",
    "settings": "Активные настройки",
    "terms": "Метрики и объяснения",
    "watchlist": "Мой список",
    "setlist": "Заменить список",
    "addcoin": "Добавить монету",
    "removecoin": "Удалить монету",
    "clearlist": "Очистить список",
    "radar_top": "Весь подходящий рынок",
    "radar_custom": "Мой список",
    "sample_alert": "Пример уведомления",
    "mute": "Заглушить уведомления монеты",
    "unmute": "Снять заглушение монеты",
    "alerts": "Управление уведомлениями",
    "set": "Ручная настройка",
    "diagnostics": "Диагностика",
    "profiles": "Профили чувствительности",
    "profile": "Применить профиль",
    "detectors": "Уведомления по детекторам",
    "history": "История событий",
    "event": "Сохранённое событие",
    "enrichment": "Дополнительный контекст деривативов",
    "derivatives": "Контекст деривативов Spot-монеты",
    "digest": "Управление дайджестом",
    "cancel": "Отменить ввод",
    "resetbase": "Устаревшее действие",
    "resetallbase": "Устаревшее действие",
}
MENU_ACTIONS = {
    "📊 Статус": "status",
    "⚙️ Настройки": "settings",
    "Радар: Top 100": "radar_top",
    "Радар: Universe": "radar_top",
    "Радар: Мой список": "radar_custom",
    "Список": "watchlist",
    "Добавить монету": "addcoin",
    "Удалить монету": "removecoin",
    "Очистить список": "clearlist",
    "Термины": "terms",
    "🔔 Alerts": "alerts",
    "🔕 Mutes": "mutes",
    "Диагностика": "diagnostics",
    "Detectors": "detectors",
    "Profiles": "profiles",
    "История": "history",
    "Digest": "digest",
    "Derivatives": "derivatives",
    "📡 Радар": "radar",
    "🗂 История": "history",
    "📋 Дайджест": "digest",
    "❔ Помощь": "help",
}
PANEL_NAVIGATION = frozenset(
    (
        "home",
        "start",
        "help",
        "status",
        "settings",
        "radar",
        "watchlist",
        "history",
        "digest",
        "diagnostics",
        "alerts",
        "profiles",
        "detectors",
        "parameters",
        "parameter_group",
        "instruments",
        "enrichment",
        "digestschedule",
        "terms",
        "mutes",
        "card",
        "radarfilters",
        "detector_activity",
        "commands",
    )
)
PUBLISHED_COMMANDS = (
    "start",
    "status",
    "watchlist",
    "history",
    "digest",
    "settings",
    "alerts",
    "help",
    "diagnostics",
)
MANUAL_FIELDS = {
    "watchlist_multiplier",
    "signal_timeframe",
    "radar_poll_sec",
    "price_move_min",
    "turnover_spike_min",
    "liquidity_floor_24h",
    "sma_periods",
    "digest_interval_min",
}
MANUAL_FIELDS.update(PARAMETERS)


class Controller:
    def __init__(self, infrastructure: Infrastructure, store: Store, market: BybitREST) -> None:
        self.infrastructure = infrastructure
        self.store = store
        runtime_id = uuid.uuid4().hex
        store.put_runtime("runtime_instance", {"id": runtime_id, "started_ms": int(time.time() * 1000)})
        self.market = market
        self.history = History(store)
        self.ui = ControlDeck(self)
        self.digest = Digest(store, infrastructure.delivery_chat_id)
        self.first_ready_poll = False
        self.enrichment = Enrichment(store, market) if isinstance(market, BybitRadar) else None
        self.engine = (
            EventEngine(
                store,
                source_revision=infrastructure.source_revision,
                watchlist_priority=market.watchlist_instruments,
                on_watch_candidate=market.watchlist.offer,
            )
            if isinstance(market, BybitRadar)
            else None
        )
        self.delivery = TelegramDelivery(
            store,
            infrastructure.delivery_chat_id,
            notification_text,
            live_alert_keyboard,
            self.engine.reconcile_notifications if self.engine else None,
            emphasis=notification_entities,
            audit_chat_id=infrastructure.additional_owner_id,
        )
        if isinstance(market, BybitRadar) and self.engine is not None:
            engine = self.engine

            def observe(
                stream: str,
                candles: list[Candle],
                liquidity: float,
                tick: float,
                now: int,
                live: bool,
                *,
                commit: bool = True,
            ) -> None:
                engine.observe(
                    stream,
                    candles,
                    liquidity,
                    tick,
                    now,
                    live=live,
                    context_provider=lambda: self.observation_context(
                        stream, now, candles, liquidity=liquidity
                    ),
                    condition_independent_callbacks=True,
                    commit=commit,
                )

            market.bind_observation(
                observe,
                lambda stream, candles, liquidity, tick, now, live: observe(
                    stream, candles, liquidity, tick, now, live, commit=False
                ),
            )

    def observation_context(
        self, stream: str, available_ms: int, candles: list[Candle], *, liquidity: float | None = None
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        instrument = stream.rsplit("/", 1)[0]
        errors: dict[str, str] = {}

        def failed(kind: str, exc: Exception) -> None:
            errors[kind] = type(exc).__name__

        public = public_context(self.store, instrument, available_ms, on_error=failed)
        if isinstance(self.market, BybitRadar):
            public["higher_timeframes"] = self.market.sources.higher_timeframes(stream, candles)
        parameters = effective_parameters(self.store.snapshot().settings, instrument)
        metrics: dict[str, float] = {}
        if liquidity is not None and liquidity >= 0:
            metrics["liquidity_24h"] = liquidity
        try:
            previous, closed = baseline(candles, 2)
            metrics["price_return"] = 100 * (closed.close / previous.close - 1)
            window = baseline(candles, int(parameters["turnover_lookback"]) + 1)
            average = sum(candle.turnover for candle in window[:-1]) / (len(window) - 1)
            if average > 0:
                metrics["turnover_ratio"] = closed.turnover / average
        except DetectorUnavailable:
            pass
        public["alert_candle"] = {key: value for key, value in metrics.items() if isfinite(value)}
        derivatives = self.enrichment_context(instrument, candles[-1].end)
        if derivatives.get("state") == "INVALID":
            reason = derivatives.get("reason")
            errors["derivatives"] = reason if isinstance(reason, str) else "INVALID_CONTEXT_PAYLOAD"
        key = "context-diagnostic:" + stream
        if errors:
            self.history.put(key, {"state": "DEGRADED", "components": errors, "at_ms": available_ms})
        elif self.history.get(key) is not None:
            self.history.delete(key)
        return public, derivatives

    def enrichment_context(self, key: str, cutoff: int) -> dict[str, Any]:
        if self.enrichment is None:
            return {"state": "N/A", "reason": "REALTIME_RADAR_REQUIRED", "detector_input": False}
        try:
            return self.enrichment.context(key, cutoff)
        except (ValueError, TypeError, KeyError, zlib.error) as exc:
            return {"state": "INVALID", "reason": type(exc).__name__, "detector_input": False}

    async def send(self, update: Update, text: str, markup: Any = None) -> None:
        message = update.effective_message
        if message is None:
            return
        chunks = split_message(text)
        query = update.callback_query
        callback = str(query.data or "") if query is not None else ""
        original_markup = getattr(message, "reply_markup", None)
        from_alert = isinstance(original_markup, InlineKeyboardMarkup) and any(
            data.startswith(("al:pin:", "al:more:"))
            or (data.startswith("ui:eventmore:") and data.count(":") == 2)
            for row in original_markup.inline_keyboard
            for button in row
            if isinstance(data := button.callback_data, str)
        )
        if (
            query is not None
            and not from_alert
            and callback.startswith("ui:")
            and not callback.startswith(("ui:eventfile:", "ui:diag:file"))
            and not (callback.startswith(("ui:eventmore:", "ui:eventmute:")) and callback.count(":") == 2)
            and isinstance(markup, InlineKeyboardMarkup)
            and len(chunks) == 1
        ):
            try:
                await query.edit_message_text(
                    chunks[0], reply_markup=markup, entities=panel_entities(chunks[0], title=True)
                )
                return
            except BadRequest as exc:
                reason = str(exc).lower()
                if "message is not modified" in reason:
                    return
                if "message to edit not found" not in reason and "message can't be edited" not in reason:
                    raise
        for index, chunk in enumerate(chunks):
            await message.reply_text(
                chunk,
                reply_markup=markup if index == len(chunks) - 1 else None,
                entities=panel_entities(chunk, title=index == 0),
            )

    def change(self, **values: Any) -> None:
        snapshot = self.store.snapshot()
        self.store.update(snapshot.revision, snapshot.settings.changed(**values))
        self.store.put_runtime("last_poll_ts", 0)

    def diagnostics(self) -> dict[str, Any]:
        return {
            "storage": self.store.get_runtime("storage_report", {"state": "PENDING"}),
            "source_revision": self.infrastructure.source_revision,
            "configuration_revision": self.store.snapshot().revision,
            "telegram_alerts_enabled": self.store.enabled(),
            "active_detectors": list(self.store.snapshot().settings.active_detectors),
            "telegram_detector_families": list(self.store.snapshot().settings.alert_detectors),
            "last_poll": self.store.get_runtime("last_poll_status", {"state": "PENDING"}),
            "telegram_delivery": self.store.get_runtime("telegram_delivery", {"state": "PENDING"}),
            "telegram_ack_slo": self.store.get_runtime("telegram_ack_slo", {}),
            "ingestion": self.store.get_runtime("ingestion", {"state": "PENDING"}),
            "radar": self.history.diagnostics(),
            "digest": self.digest.diagnostics(),
            "enrichment": self.enrichment.diagnostics() if self.enrichment else {"state": "N/A"},
            "capabilities": {
                "composite": True,
                "websocket": isinstance(self.market, BybitRadar),
                "detectors": list(FAMILIES) if self.engine else ["composite"],
                "episodes": self.engine is not None,
                "derivatives_enrichment": self.enrichment is not None,
            },
        }

    async def handle(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not authorized(update, self.infrastructure):
            if update.callback_query:
                await update.callback_query.answer(
                    "🔒 Радар доступен только владельцу\n\nОткройте личный чат с ботом из подключённого аккаунта.",
                    show_alert=True,
                )
            return
        began = time.monotonic()
        action = "callback" if update.callback_query else "input"
        outcome = "OK"
        received = getattr(update.effective_message, "date", None)
        queued = max(0.0, time.time() - received.timestamp()) if isinstance(received, datetime) else None
        try:
            if update.callback_query:
                parts = str(update.callback_query.data or "").split(":", 2)
                if (
                    len(parts) >= 2
                    and parts[0] == "ui"
                    and parts[1] in PANEL_NAVIGATION
                    and (len(parts) == 2 or parts[1] in ("parameter_group", "radarfilters", "diagnostics"))
                    and self.ui.threshold_input_open(update)
                ):
                    await update.callback_query.answer()
                    await self.ui.close_threshold_input(update)
                    return
                if parts[:2] not in (
                    ["ui", "cancel"],
                    ["ui", "input"],
                    ["ui", "digestinput"],
                    ["ui", "excludeinput"],
                    ["ui", "watchinput"],
                    ["ui", "panelinput"],
                    ["ui", "retryinput"],
                    ["ui", "setlistapply"],
                    ["ui", "muteapply"],
                ):
                    self.ui.cancel(update)
                await self.callback(update, context)
            elif update.effective_message and update.effective_message.text:
                text = update.effective_message.text.strip()
                if text.startswith("/"):
                    parts = text.split(maxsplit=1)
                    command = parts[0][1:].split("@", 1)[0].lower()
                    raw = parts[1] if len(parts) > 1 else ""
                    if (
                        command in PANEL_NAVIGATION
                        and (not raw or command == "digest" and raw == "now")
                        and self.ui.threshold_input_open(update)
                    ):
                        await self.ui.close_threshold_input(update)
                        return
                    if command not in ("input", "cancel"):
                        self.ui.cancel(update)
                elif text in MENU_ACTIONS:
                    command, raw = MENU_ACTIONS[text], ""
                    if command in PANEL_NAVIGATION and self.ui.threshold_input_open(update):
                        await self.ui.close_threshold_input(update)
                        return
                    self.ui.cancel(update)
                else:
                    if await self.ui.input(update, text):
                        return
                    command, raw = "input", text
                action = command if command in COMMANDS or command in MENU_ACTIONS.values() else "input"
                logger.info("Telegram UI request command=%s queued_seconds=%s", action, queued)
                await self.command(update, command, raw)
        except (ConfigError, RevisionConflict, MarketError, sqlite3.Error) as exc:
            outcome = type(exc).__name__
            await self.reply_ui_error(update, exc)
        except TelegramError as exc:
            # A timeout may have delivered the original reply. A second send
            # creates misleading late errors and extra traffic behind that ACK.
            outcome = type(exc).__name__
            logger.warning("Telegram UI reply failed command=%s error_class=%s", action, outcome)
        finally:
            if isinstance(self.market, BybitRadar):
                self.market.request_scope_refresh()
            logger.info(
                "Telegram UI finished command=%s outcome=%s elapsed_seconds=%.3f",
                action,
                outcome,
                time.monotonic() - began,
            )

    async def reply_ui_error(self, update: Update, exc: Exception) -> None:
        if isinstance(exc, sqlite3.Error):
            await self.send(
                update,
                "⚠️ Не удалось сохранить изменения\n\nОткройте текущие значения перед повторной попыткой.",
                keyboard([[("Проверить значения", "ui:settings")]], back=None),
            )
        elif not await self.ui.show_error(update, exc):
            if isinstance(exc, MarketError):
                await self.send(update, "Данные временно недоступны. Подробности в диагностике.")
            else:
                await self.send(update, f"Действие не выполнено: {exc}. Активные значения сохранены.")

    async def command(self, update: Update, command: str, raw: str = "") -> None:
        if await self.ui.command(update, command, raw):
            return
        snapshot = self.store.snapshot()
        if command == "input":
            if not await self.ui.input(update, raw):
                await self.send(update, "Откройте действие в меню или /help", menu())
        elif command == "set":
            parts = raw.split()
            if len(parts) != 2 or parts[0] not in MANUAL_FIELDS:
                await self.send(
                    update, "Формат: /set price_move_min 2.5. Поля: " + ", ".join(sorted(MANUAL_FIELDS))
                )
                return
            if parts[0] in PARAMETERS:
                self.store.update(snapshot.revision, snapshot.settings.with_parameter(parts[0], parts[1]))
                self.store.put_runtime("last_poll_ts", 0)
            else:
                self.change(**{parts[0]: parts[1]})
            await self.send(update, settings_text(self.store.snapshot()))
        elif command in ("mute", "unmute"):
            parts = raw.split()
            if not parts or len(parts) > 2:
                raise ConfigError("Invalid mute command")
            if command == "unmute" and parts == ["all"]:
                with self.store.db:
                    self.store.db.execute("DELETE FROM mutes")
                await self.send(update, "Все заглушения сняты.")
                return
            symbol = instrument_key(parts[0], snapshot.settings.bybit_category)
            duration = number(parts[1], "mute minutes") * 60 if len(parts) == 2 else 3600
            self.store.mute(symbol, 0 if command == "unmute" else time.time() + duration)
            await self.send(update, "Заглушение сохранено." if command == "mute" else "Заглушение снято.")
        elif command == "alerts":
            if raw and raw.lower() not in ("on", "off"):
                raise ConfigError("Invalid alerts preference")
            enabled = raw.lower() == "on" if raw else not self.store.enabled()
            self.store.set_enabled(enabled)
            if enabled:
                self.delivery.resume()
            await self.send(
                update,
                f"Мгновенные уведомления {('включены' if enabled else 'выключены')}. Расчёт рынка продолжается.",
            )
            await self.ui.command(update, "alerts", "")
        elif command in ("resetbase", "resetallbase"):
            await self.send(
                update,
                "Reset baseline больше не используется. Composite считает движение закрытой свечи; настройки доступны в меню.",
            )
        elif command in ("profiles", "profile"):
            if command == "profile" and raw:
                selected = snapshot.settings.with_profile(raw.strip().lower())
                self.ui.remember_custom()
                self.store.update(snapshot.revision, selected)
                self.store.put_runtime("last_poll_ts", 0)
            await self.send(update, settings_text(self.store.snapshot()), profiles_keyboard())
        elif command == "enrichment":
            if raw:
                if raw.lower() not in ("on", "off"):
                    raise ConfigError("Формат /enrichment on или /enrichment off")
                self.change(enrichment_enabled=raw.lower() == "on")
            await self.ui.command(update, "enrichment", "")
        elif command == "derivatives":
            key = instrument_key(raw or "spot/BTC")
            now = self.market.server_now() if isinstance(self.market, BybitRadar) else int(time.time() * 1000)
            await self.send(
                update,
                enrichment_text(self.enrichment_context(key, now), now)
                + "\nЭто текущий снимок, отдельно от контекста сохранённого события.",
                enrichment_keyboard(self.store.snapshot()),
            )
        elif command == "digest":
            now = (
                self.market.server_now() or int(time.time() * 1000)
                if isinstance(self.market, BybitRadar)
                else int(time.time() * 1000)
            )
            parts = raw.lower().split()
            if parts:
                if parts[0] not in ("on", "off") or len(parts) > 2:
                    raise ConfigError("Формат /digest on [interval_min] или /digest off")
                if len(parts) == 2:
                    self.change(digest_interval_min=parts[1])
                self.digest.configure(parts[0] == "on", now)
            await self.ui.digest_schedule(update, mode="settings" if parts else "")
        elif command == "sample_alert":
            await self.send(
                update,
                sample_alert_text(snapshot),
                alert_keyboard(SAMPLE_SYMBOL, snapshot.settings.bybit_category),
            )
        else:
            await self.send(
                update,
                "Команда не найдена\n\nОткройте меню или выберите команду из справки.",
                keyboard([[("Команды", "ui:commands")]]),
            )

    async def callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None:
            return
        await query.answer()
        parts = str(query.data or "").split(":")
        if parts[0] == "ui":
            await self.ui.callback(update, parts[1:])
        elif parts[0] == "deck" and len(parts) == 2 and parts[1] in ("profiles", "detectors"):
            await self.command(update, parts[1])
        elif parts[0] == "profile" and len(parts) == 2:
            await self.ui.callback(update, ["profile", parts[1]])
        elif parts[0] in ("event", "derivatives") and len(parts) == 2:
            await self.command(update, parts[0], parts[1])
        elif parts[0] == "enrichment" and len(parts) == 2 and parts[1] in ("on", "off", "status"):
            await self.command(update, "enrichment", "" if parts[1] == "status" else parts[1])
        elif parts[0] == "digest" and len(parts) == 2 and parts[1] in ("on", "off", "status"):
            if parts[1] == "status":
                await self.ui.digest_schedule(update)
            else:
                await self.command(update, "digest", parts[1])
        elif parts[0] == "detector":
            snapshot = self.store.snapshot()
            if len(parts) not in (4, 5) or parts[3] != str(snapshot.revision):
                raise RevisionConflict("Кнопка уведомлений устарела. Откройте семейства уведомлений заново")
            if parts[1] not in FAMILIES or parts[2] not in ("on", "off"):
                raise ConfigError("Invalid detector selection")
            selected = set(snapshot.settings.alert_detectors)
            selected.add(parts[1]) if parts[2] == "on" else selected.discard(parts[1])
            after = self.store.update(
                snapshot.revision,
                snapshot.settings.changed(alert_detectors=tuple(f for f in FAMILIES if f in selected)),
            )
            back = parts[4] if parts[4:] in (["alerts"], ["detector_activity"]) else "settings"
            await self.ui.detector_result(update, after, parts[1], parts[2] == "on", delivery=True, back=back)
        elif parts[0] == "st":
            action = parts[1] if len(parts) > 1 else ""
            if action == "noop":
                return
            if action in ("src", "core", "cmctop", "tf", "thr", "top"):
                await self.command(update, "resetbase")
                return
            if action == "help":
                await self.command(update, "terms")
                return
            if action == "manual":
                await self.ui.callback(update, ["parameters"])
                return
            if action == "status":
                await self.command(update, "status")
                return
            fields = {
                "rdr": "radar_poll_sec",
                "sgtf": "signal_timeframe",
                "pm": "price_move_min",
                "sp": "turnover_spike_min",
                "lq": "liquidity_floor_24h",
            }
            if action in fields and len(parts) == 3:
                raise RevisionConflict("Кнопка настройки устарела. Откройте текущие настройки заново")
            if action != "refresh":
                raise ConfigError("Unknown settings action")
            snapshot = self.store.snapshot()
            try:
                await query.edit_message_text(
                    settings_text(snapshot), reply_markup=settings_keyboard(snapshot)
                )
            except BadRequest as exc:
                if "message is not modified" not in str(exc).lower():
                    raise
        elif parts[0] == "al" and len(parts) == 3 and parts[1] in ("more", "pin", "mute"):
            await self.ui.alert_action(update, parts[1], parts[2])
        elif parts[0] == "al" and len(parts) >= 4:
            if parts[2] != "BYBIT":
                await self.command(update, "resetbase")
                return
            snapshot = self.store.snapshot()
            if parts[3] in ("spot", "linear") and len(parts) >= 5:
                category, symbol = parts[3], normalize_pair(parts[4])
                duration_index = 5
            else:
                # Preserve old callbacks: their original rendered market is the identity.
                text = str(getattr(getattr(query, "message", None), "text", ""))
                category = "linear" if "USDT Perpetual" in text else "spot" if "Spot USDT" in text else ""
                if not category:
                    await self.send(
                        update, "У этого старого сообщения не указан рынок. Откройте новый пример/карточку."
                    )
                    return
                symbol, duration_index = normalize_pair(parts[3]), 4
            identity = instrument_key(f"{category}/{symbol}")
            if parts[1] == "mute" and len(parts) == duration_index + 1:
                duration = number(parts[duration_index], "mute seconds")
                self.store.mute(identity, time.time() + duration)
                await self.send(update, "Заглушение сохранено.")
            elif parts[1] == "coin":
                card_settings = (
                    snapshot.settings.changed(bybit_category=category)
                    if isinstance(self.market, BybitRadar)
                    else snapshot.settings.changed(
                        alert_universe_mode="custom",
                        custom_pairs=(),
                        watchlist=(identity,),
                        bybit_category=category,
                    )
                )
                result = await self.market.snapshot(card_settings)
                quote = result.quotes.get(
                    f"{identity}/{snapshot.settings.signal_timeframe}", result.quotes.get(symbol)
                )
                if self.store.snapshot().revision != snapshot.revision:
                    await self.send(update, "Настройки изменились; повторите запрос.")
                elif quote:
                    await self.send(
                        update,
                        quote_text(symbol, quote, snapshot.settings.changed(bybit_category=category)),
                        alert_keyboard(symbol, category),
                    )
                else:
                    await self.send(update, "Данные инструмента неполны/недоступны.")
        elif parts[0] == "rb":
            await self.command(update, "resetbase")

    async def warmup_poll(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        if isinstance(self.market, BybitRadar) and not self.first_ready_poll:
            await self.poll(context, warmup=True)

    async def poll(self, context: ContextTypes.DEFAULT_TYPE, *, warmup: bool = False) -> None:
        now = time.time()
        snapshot = self.store.snapshot()
        last_poll = self.store.get_runtime("last_poll_ts", 0)
        interval = min(5, snapshot.settings.radar_poll_sec) if warmup else snapshot.settings.radar_poll_sec
        if now - last_poll < interval:
            return
        self.store.put_runtime("last_poll_ts", now)
        try:
            result = await self.market.snapshot(snapshot.settings)
        except MarketError as exc:
            self.store.put_runtime("last_poll_status", {"state": "DEGRADED", "reason": str(exc), "at": now})
            return
        if self.store.snapshot().revision != snapshot.revision:
            self.store.put_runtime(
                "last_poll_status", {"state": "DISCARDED", "reason": "configuration_changed", "at": now}
            )
            return
        self.store.put_runtime(
            "last_poll_status",
            {
                "state": "WARMING"
                if isinstance(self.market, BybitRadar) and not self.market.delivery_ready(result)
                else "DEGRADED"
                if result.errors
                else "OK",
                "at": now,
                "available": len(result.quotes),
                "requested": result.requested,
                "errors": result.errors,
                "configuration_revision": snapshot.revision,
            },
        )
        if isinstance(self.market, BybitRadar) and self.store.get_runtime("last_poll_status")["state"] in (
            "OK",
            "DEGRADED",
        ):
            self.first_ready_poll = True
        if self.engine is not None:
            return  # Persisted observation producer and durable episode queue own live delivery.
        if (
            "composite" not in snapshot.settings.active_detectors
            or "composite" not in snapshot.settings.alert_detectors
        ):
            return
        for item, quote in result.quotes.items():
            if self.store.snapshot().revision != snapshot.revision:
                break
            symbol = quote.get("symbol", item)
            category = quote.get("market", snapshot.settings.bybit_category)
            tf = quote["signal_timeframe"]
            identity = instrument_key(f"{category}/{symbol}")
            if (
                not quote["meets_signal"]
                or not self.store.enabled()
                or self.store.muted(identity, now)
                or (category == snapshot.settings.bybit_category and self.store.muted(symbol, now))
                or quote.get("live") is False
                or quote.get("freshness", "FRESH") != "FRESH"
                or (
                    isinstance(self.market, BybitRadar)
                    and not 0 <= self.market.server_now() - quote["candle_end_ms"] <= int(tf[:-1]) * 60_000
                )
            ):
                continue
            key = f"last_alert:{category}:{symbol}:{tf}"
            sent = self.store.get_runtime(key, {})
            legacy = (
                self.store.get_runtime("legacy_baselines", {}).get(f"BYBIT:{symbol}", {})
                if category == snapshot.settings.bybit_category
                else {}
            )
            last_alert = sent.get("at", legacy.get("last_alert", 0))
            if (
                now - last_alert < snapshot.settings.cooldown_min * 60
                or sent.get("candle_end_ms") == quote["candle_end_ms"]
            ):
                continue
            try:
                await context.bot.send_message(
                    self.infrastructure.delivery_chat_id,
                    quote_text(
                        symbol, quote, snapshot.settings.changed(bybit_category=category, signal_timeframe=tf)
                    )
                    + f"\nSettings revision: {snapshot.revision}",
                    reply_markup=alert_keyboard(symbol, category),
                )
            except TelegramError as exc:
                self.store.put_runtime(
                    "telegram_delivery",
                    {"state": "FAILED", "error_class": type(exc).__name__, "at": time.time()},
                )
                continue
            self.store.put_runtime(
                key,
                {
                    "at": time.time(),
                    "candle_end_ms": quote["candle_end_ms"],
                    "settings_revision": snapshot.revision,
                },
            )
            self.store.put_runtime("telegram_delivery", {"state": "DELIVERED", "at": time.time()})

    async def deliver(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        if self.engine is None or not isinstance(self.market, BybitRadar):
            return
        now_ms = self.market.server_now()
        if now_ms <= 0:
            return  # Establish exchange clock after restart before deciding pending expiry.
        self.engine.tick(now_ms)
        await self.delivery.send_due(context.bot, now_ms, clock=self.market.server_now)
        self.digest.schedule(self.market.server_now())
        await self.digest.send_due(context.bot, self.market.server_now())
        now_ms = self.market.server_now()
        self.market.expire_retired_sources(now_ms)
        settings = self.store.snapshot().settings
        self.engine.expire_retired_state(
            {key for key in self.market.instruments if settings.scans(key)},
            self.market.metadata_at.keys() - self.market.market_errors.keys(),
            now_ms,
        )

    async def enrichment_job(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        if self.enrichment is None or not isinstance(self.market, BybitRadar):
            return
        try:
            await self.enrichment.work(
                self.market.server_now(),
            )
        except Exception as exc:
            self.store.put_runtime("enrichment", {"state": "FAILED", "error_class": type(exc).__name__})
            logger.error("Optional enrichment failure: %s", type(exc).__name__)

    async def heartbeat(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        self.store.put_runtime(
            "heartbeat",
            {
                "at": time.time(),
                "revision": self.infrastructure.source_revision,
                "components_healthy": (
                    not isinstance(self.market, BybitRadar) or self.market.components_healthy()
                ),
            },
        )


def application(controller: Controller) -> Application[Any, Any, Any, Any, Any, Any]:
    async def initialize(app: Application[Any, Any, Any, Any, Any, Any]) -> None:
        identity = await app.bot.get_me()
        if identity.id != controller.infrastructure.expected_bot_id:
            raise ConfigError("Telegram bot identity mismatch")
        commands = [
            BotCommand(command, label) for command, label in COMMANDS.items() if command in PUBLISHED_COMMANDS
        ]
        for chat_id in controller.infrastructure.owner_chat_ids:
            try:
                await app.bot.set_my_commands(commands, scope=BotCommandScopeChat(chat_id))
            except TelegramError as exc:
                if chat_id == controller.infrastructure.owner_id:
                    raise
                logger.warning("Telegram audit menu registration failed: %s", type(exc).__name__)
        controller.store.put_runtime(
            "heartbeat", {"at": time.time(), "revision": controller.infrastructure.source_revision}
        )
        if isinstance(controller.market, BybitRadar):
            from .priority_ack import initialize as initialize_priority_ack

            with controller.store.db:
                initialize_priority_ack(controller.store, int(time.time() * 1000))
            await controller.market.start()

    async def stop(app: Application[Any, Any, Any, Any, Any, Any]) -> None:
        await controller.ui.close_watch_validation()
        await controller.delivery.close_audit()

    async def shutdown(app: Application[Any, Any, Any, Any, Any, Any]) -> None:
        await controller.market.close()

    async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        logger.error("Telegram handler failure: %s", type(context.error).__name__)

    async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        if message is None or not message.text:
            return
        command = message.text.split(maxsplit=1)[0]
        _, _, target = command.partition("@")
        if target and target.casefold() != context.bot.username.casefold():
            return
        await controller.handle(update, context)

    app = (
        Application.builder()
        .token(controller.infrastructure.bot_token)
        .post_init(initialize)
        .post_stop(stop)
        .post_shutdown(shutdown)
        .build()
    )
    app.add_handler(CommandHandler(list(COMMANDS), controller.handle))
    app.add_handler(CallbackQueryHandler(controller.handle))
    app.add_handler(MessageHandler(filters.COMMAND, unknown_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, controller.handle))
    app.add_error_handler(error_handler)
    if app.job_queue is None:
        raise ConfigError("Telegram job-queue dependency missing")
    # A brief closed-candle burst must not drop heartbeat/delivery under the
    # scheduler's1s default. Coalesce to one current invocation, never a replay
    # of every missed interval. Callbacks still check current source/intent age.
    for callback, interval, first in (
        (controller.poll, controller.infrastructure.engine_interval, 1),
        (controller.warmup_poll, 5, 2),
        (controller.heartbeat, 20, 1),
        (controller.deliver, 2, 2),
        (controller.enrichment_job, 2, 6),
    ):
        app.job_queue.run_repeating(
            callback,
            interval=interval,
            first=first,
            job_kwargs={"max_instances": 1, "coalesce": True, "misfire_grace_time": 30},
        )
    return app
