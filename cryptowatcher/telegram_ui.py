"""Owner control deck: navigation is read-only, mutations are explicit and revision-safe."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import sqlite3
import time
import uuid
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError

from .config import (
    MAJOR_INSTRUMENTS,
    SCAN_MARKETS,
    TIMEFRAMES,
    ConfigError,
    InstrumentProfile,
    instrument_key,
)
from .detector_config import FAMILIES, PARAMETERS, effective_parameters
from .diagnostics import snapshot as diagnostic_snapshot
from .ingestion import BybitRadar
from .market import MarketError
from .storage import RevisionConflict, Snapshot, read_snapshot
from .telegram_views import (
    COMMAND_HELP,
    DELIVERY_TERMS,
    DETECTOR_BUTTONS,
    FAMILY,
    FIELDS,
    FORMULA_TERMS,
    FRESHNESS_TERMS,
    FUTURES_TERMS,
    HELP,
    PARAMETER_EDITOR,
    PARAMETER_GROUPS,
    PROFILE,
    TERMS_SHORT,
    amount,
    diagnostic_summary,
    keyboard,
    local_amount,
    market,
    observation_kind,
    parameter_value,
    profile_prices,
    short_market,
    utc_clock,
    when,
)
from .universe import active_instruments
from .watchlist import WATCHLIST_LIMIT, Watchlist

if TYPE_CHECKING:
    from .bot import Controller

INPUT = "ui:v2:input_by_chat"
logger = logging.getLogger(__name__)
CUSTOM = "ui:v1:custom_parameters"
WELCOME_SEEN = "ui:welcome_seen"
MARKET_CHOICES = {"both": SCAN_MARKETS, "spot": ("spot",), "linear": ("linear",)}
EXCLUSION_PAGE_SIZE = 10
PAGE_SIZE = 3
WATCH_DISCOVERY_WAIT_SECONDS = 15.0
WATCH_DISCOVERY_POLL_SECONDS = 0.25
INSTRUMENT_FIELDS = {
    "price": ("price_move_min", "Порог цены"),
    "turnover": ("turnover_spike_min", "Порог оборота"),
}


class ControlDeck:
    def __init__(self, controller: Controller) -> None:
        self.c = controller
        self.history_contexts: dict[str, dict[str, Any]] = {}
        self.digest_contexts: dict[str, dict[str, Any]] = {}
        self.promotions: dict[str, tuple[int, str]] = {}
        self.mute_controls: dict[str, tuple[str, float]] = {}
        self.watch_validation: dict[int, asyncio.Task[None]] = {}
        self.watch_tasks: set[asyncio.Task[None]] = set()

    @staticmethod
    def input_back(value: dict[str, Any]) -> str:
        if value.get("back"):
            return str(value["back"])
        field = value.get("field", "")
        if field == "digest_interval_min":
            return "digestschedule"
        if value.get("kind") in ("add", "remove"):
            return "radar"
        if value.get("kind") == "instrument_parameter":
            return "instrument:" + value["instrument"]
        for group, fields in {
            "price": ["price_move_min", *["price_" + tf for tf in TIMEFRAMES]],
            "turnover": ["turnover_ratio", "turnover_lookback"],
            "breakout": ["breakout_lookback", "breakout_buffer"],
            "volatility": ["volatility_ratio", "volatility_lookback"],
            "common": ["watchlist_multiplier", "liquidity_floor_24h", "radar_poll_sec"],
        }.items():
            if field in fields:
                return "parameter_group:" + group
        return "settings"

    async def show_event(self, update: Update, event_id: str, token: str = "") -> None:
        from .render import trade_url

        try:
            event_id = str(uuid.UUID(event_id))
        except ValueError as exc:
            raise ConfigError("Некорректная ссылка на событие") from exc
        context = self.history_contexts.get(token, {})
        valid = event_id in context.get("event_ids", []) and time.time() - context.get("at", 0) < 900
        if token and not valid:
            await self.history_expired(update)
            return
        event = self.c.history.get("event-head:" + event_id)
        if event is None:
            await self.history_expired(update)
            return
        decision, receipt = self.delivery_record(event_id)
        sent = str(receipt.get("state", "")).startswith("DELIVERED")
        category = event["market_type"]
        symbol = event["symbol"]
        stamp = utc_clock(event["market_observation_ms"])
        title = f"{symbol} · {short_market(category)}"
        detail = self.history_metric(event)
        summary = self.history_delivery(event_id)
        if sent:
            metrics = event["metrics"]
            candle = (event.get("source_context") or {}).get("alert_candle") or {}
            change = metrics.get("price_return", candle.get("price_return"))
            turnover = metrics.get("turnover_ratio", candle.get("turnover_ratio"))
            figures = []
            if type(change) in (int, float):
                figures.append(f"Цена {self.signed(change)}%")
            if type(turnover) in (int, float):
                figures.append(f"{'оборот' if figures else 'Оборот'} ×{local_amount(turnover)}")
            lines = [
                f"{self.event_marker(event)} {title}",
                f"{self.history_title(event)} · {event['timeframe']} · {stamp}",
                "",
            ]
            close = event.get("candle_close")
            if type(close) in (int, float):
                lines.append(f"• Закрытие — {local_amount(close)} USDT")
            if figures:
                lines.append("• " + " · ".join(figures))
            if receipt.get("event_id", event_id) == event_id:
                context = receipt.get("card_context") or {}
                timeframes = context.get("timeframes") or ()
                confirmed = [tf for tf in TIMEFRAMES if tf in timeframes]
                if confirmed:
                    lines.append("• Подтверждение на " + " и ".join(confirmed))
            if lines[-1]:
                lines.append("")
            lines.extend(["✓ Отправка разрешена", "✓ " + summary])
            body = "\n".join(lines)
            extra = ":" + token if token else ""
            rows = [
                [
                    InlineKeyboardButton("Показатели", callback_data=f"ui:eventmore:{event_id}{extra}"),
                    InlineKeyboardButton("Доставка", callback_data=f"ui:alertcard:delivery:{event_id}"),
                ],
                [
                    InlineKeyboardButton("📌 Закрепить", callback_data=f"ui:alertcard:pin:{event_id}"),
                    InlineKeyboardButton("🔕 Заглушить", callback_data=f"ui:eventmute:{event_id}{extra}"),
                ],
            ]
        else:
            body = f"🗂 {title}\n{stamp} · наблюдение из истории\n\n{detail}\n\n{summary}."
            if decision.get("reason") == "detector_silent":
                body = f"🗂 {title}\n{stamp} · наблюдение из истории\n\n{detail}\n\nУведомления для детектора отключены. Отправки не было."
            rows = [[InlineKeyboardButton("Открыть Bybit ↗", url=trade_url(symbol, category))]]
        rows.append(
            [
                InlineKeyboardButton(
                    "← История", callback_data="ui:returnhistory:" + token if valid else "ui:history"
                )
            ]
        )
        await self.c.send(update, body, InlineKeyboardMarkup(rows))

    async def alert_action(
        self,
        update: Update,
        action: str,
        event_id: str,
        stamp: int = 0,
        *,
        history_token: str = "",
        legacy: bool = False,
    ) -> None:
        from .render import alert_detail_text, alert_details_keyboard, enrichment_text, spot_without_perpetual

        try:
            event_id = str(uuid.UUID(event_id))
        except ValueError as exc:
            raise ConfigError("Некорректная ссылка на событие") from exc
        event = self.c.history.get("event-head:" + event_id)
        if event is None:
            await self.c.send(
                update,
                "Сигнал больше не доступен\n\nЗапись не найдена в недавней истории.",
                keyboard([[("К последним сигналам", "ui:history")]], back=None),
            )
            return

        category, symbol = event["market_type"], event["symbol"]
        instrument = instrument_key(f"{category}/{symbol}")

        def callback(name: str) -> str:
            return f"ui:alertcard:{name}:{event_id}"

        back = f"alertcard:more:{event_id}"
        now = int(time.time())
        label = f"{symbol} · {short_market(category)}"
        rich = event["detector_id"] == "breakout" and event["direction"] == "UP"
        if action == "more":
            _, receipt = self.delivery_record(event_id)
            await self.c.send(
                update,
                alert_detail_text(event, receipt),
                alert_details_keyboard(
                    event,
                    "ui:returnhistory:" + history_token if history_token else "",
                    legacy=legacy,
                ),
            )
        elif action in ("pin", "second"):
            await self.pin_alert(
                update, event_id, instrument, second=action == "second", compact=not rich and not legacy
            )
        elif action == "mute":
            prompt = (
                f"🔕 На сколько заглушить {symbol}?\n{short_market(category)} · только этот рынок\n\n"
                f"Алерты {'Spot' if category == 'linear' else 'Perpetual'} и дайджест останутся без изменений."
                if rich
                else f"🔕 {label}\n\nВыберите срок заглушения. Другие инструменты и дайджест останутся без изменений."
            )
            await self.c.send(
                update,
                prompt,
                keyboard(
                    [
                        [
                            ("На 1 час", f"ui:am:1:{event_id}:{now}"),
                            ("На 24 часа", f"ui:am:24:{event_id}:{now}"),
                        ],
                        [("Отмена", callback("more"))],
                    ],
                    back=None,
                ),
            )
        elif action in ("mute1h", "mute24h"):
            if not 0 <= now - stamp < 900:
                raise RevisionConflict("Кнопка заглушения устарела. Откройте действие заново")
            duration = 3600 if action == "mute1h" else 86400
            existing = self.c.store.mute_until(instrument)
            if existing < stamp + duration:
                until = now + duration
                self.c.store.mute(instrument, until)
            else:
                until = int(existing)
            deadline = self.mute_deadline(until, now)
            if not rich and until // 86400 == now // 86400:
                deadline += " сегодня"
            unmute = f"ui:amu:{instrument}:{until}" if rich else f"ui:amu:{instrument}:{until}:short"
            control_label = "Вернуть уведомления" if rich else "Снять заглушение"
            control = (
                (control_label, unmute)
                if len(unmute.encode()) <= 64
                else (control_label, self.remember_mute(instrument, until))
            )
            body = (
                f"🔕 {label}\n\nУведомления выключены до {deadline}. Затем они возобновятся автоматически."
                if rich
                else f"🔕 {label}\n\nАлерты выключены до {deadline}."
            )
            await self.c.send(
                update,
                body,
                keyboard(
                    [
                        [control],
                        *([[("Все заглушения", "ui:mutes")]] if rich else []),
                        [("← В меню", "ui:home")],
                    ],
                    back=None,
                ),
            )
        elif action == "delivery":
            await self.delivery_panel(update, event, back=back)
        elif action in ("futures", "futuresnow"):
            context = event.get("enrichment") or {"state": "UNAVAILABLE"}
            clock = event["available_at_ms"]
            title = "Данные на момент сигнала"
            rows = [[("Текущие данные", callback("futuresnow")), ("Термины", "ui:futureterms:" + event_id)]]
            if action == "futuresnow":
                radar = self.c.market
                clock = radar.server_now() if isinstance(radar, BybitRadar) else 0
                context = (
                    self.c.enrichment_context(instrument, clock) if clock > 0 else {"state": "UNAVAILABLE"}
                )
                title = f"Последние данные · {utc_clock(clock)}" if clock > 0 else "Ожидаем время биржи"
                rows = [[("Другой инструмент", "ui:derivativeinput")]]
            if spot_without_perpetual(category, context):
                text = "Не удалось однозначно определить контракт для этой пары. Расчёты Spot продолжаются."
                rows = [[("Как это работает", "ui:futureterms:" + event_id)]]
            else:
                text = enrichment_text(context, clock)
                if action == "futuresnow":
                    text += f"\n\nВ алерте остаются значения на {utc_clock(event['market_observation_ms'])}."
            await self.c.send(
                update,
                f"📊 {label}\n{title}\n\n" + text,
                keyboard(rows, back=f"alertcard:futures:{event_id}" if action == "futuresnow" else back),
            )
        elif action == "confirm":
            episode = self.c.history.get("episode-head:" + event["episode_id"], {})
            confirmations = episode.get("confirmations", {})
            lines = [
                f"• {key.split('/')[-1]} — {FAMILY[key.split('/')[0]]}"
                for key, confirmation in confirmations.items()
                if confirmation["settings_revision"] == event["settings_revision"]
                and confirmation["market_observation_ms"] <= event["market_observation_ms"]
                and confirmation["fresh_until_ms"] >= event["market_observation_ms"]
            ]
            await self.c.send(
                update,
                f"✓ {symbol} · {market(category)}\n\n"
                + "\n".join(lines or [f"• {event['timeframe']} — {FAMILY[event['detector_id']]}"])
                + "\n\n"
                + (
                    f"Подтверждения актуальны на {utc_clock(event['market_observation_ms'])}. Это одно движение.\n\n"
                    if len(lines) > 1
                    else ""
                )
                + "30m и 1h дают контекст. Отдельных алертов по ним нет.",
                keyboard([], back=back),
            )

    async def clear_alert_mute(
        self, update: Update, instrument: str, stamp: int, *, compact: bool = False
    ) -> None:
        if instrument_key(instrument) != instrument:
            raise ConfigError("Некорректная ссылка на инструмент")
        deadline = self.c.store.mute_until(instrument)
        active = deadline > time.time()
        if active:
            if int(deadline) != stamp:
                raise RevisionConflict("Срок заглушения изменился. Откройте действующее заглушение")
            self.c.store.mute(instrument, 0)
        category, symbol = instrument.split("/", 1)
        label = f"{symbol} · {short_market(category)}"
        if active:
            rule = "алертов" if compact else "уведомлений"
            await self.c.send(
                update,
                f"🔔 {label}\n\nЗаглушение снято. Действуют общие правила {rule}.",
                keyboard([] if compact else [[("Уведомления", "ui:alerts")]]),
            )
        else:
            await self.c.send(
                update,
                f"🔔 Заглушение уже истекло\n\n{label} снова получает алерты по общим правилам.",
                keyboard([[("Текущие заглушения", "ui:mutes")]]),
            )

    async def close_alert_card(self, update: Update) -> None:
        query = update.callback_query
        message = update.effective_message
        markup = getattr(message, "reply_markup", None)
        sender = getattr(message, "from_user", None)
        if (
            query is None
            or not isinstance(markup, InlineKeyboardMarkup)
            or getattr(sender, "id", None) != self.c.infrastructure.expected_bot_id
        ):
            return
        callbacks = {button.callback_data for row in markup.inline_keyboard for button in row}
        if query.data not in callbacks or not any(
            isinstance(data, str) and data.startswith("ui:alertcard:pin:") for data in callbacks
        ):
            return
        try:
            await query.delete_message()
        except BadRequest as exc:
            reason = str(exc).lower()
            if "message to delete not found" in reason:
                return
            if "message can't be deleted" not in reason:
                raise
            await self.c.send(update, "Карточка закрыта.", keyboard([], back="history"))

    async def pin_alert(
        self, update: Update, event_id: str, original: str, *, second: bool, compact: bool = False
    ) -> None:
        radar = self.c.market
        if not isinstance(radar, BybitRadar):
            raise ConfigError("Закрепление доступно после получения списка инструментов Bybit")
        snapshot = self.c.store.snapshot()
        current = snapshot.settings.instruments()
        watchlist = radar.watchlist
        token = watchlist.token(original, radar.instruments)
        category = original.split("/", 1)[0]
        other = "linear" if category == "spot" else "spot"
        candidates = [
            key
            for key in radar.instruments
            if key.startswith(other + "/") and watchlist.token(key, radar.instruments) == token
        ]
        counterpart = candidates[0] if len(candidates) == 1 else None
        if second and (counterpart is None or original not in current):
            raise ConfigError("Второй рынок недоступен или снято исходное закрепление")
        instrument = counterpart if second and counterpart is not None else original
        repeated = instrument in current
        was_automatic = False
        if not repeated:
            await radar.validate_instruments((instrument,))
            selected = (*current, instrument)
            try:
                watchlist.validate_change(current, selected, radar.instruments)
            except ConfigError:
                await self.c.send(
                    update,
                    f"⭐ Все {WATCHLIST_LIMIT} мест закреплены\n\nЧтобы добавить {token}, сначала снимите закрепление с другого токена. "
                    "Второй рынок уже закреплённой монеты места не занимает.",
                    keyboard([[("Снять закрепление", "ui:removecoin")]], back=f"alertcard:more:{event_id}"),
                )
                return
            was_automatic = radar.server_now() > 0 and any(
                watchlist.token(row.instrument, radar.instruments) == token
                for row in watchlist.automatic(snapshot.settings, radar.instruments, radar.server_now())
            )
            snapshot = self.replace_pins(snapshot, selected)
        _, groups = self.watchlist_groups(snapshot)
        size = f"{len(groups)} из {WATCHLIST_LIMIT}"
        if compact and not second and (repeated or counterpart is None):
            label = short_market(instrument.split("/", 1)[0])
            action = "уже закреплён" if repeated else "закреплён"
            if repeated:
                note = "Список не изменился."
            elif was_automatic:
                note = "Автоотбор заменён ручным приоритетом."
            else:
                note = "Место сохранится после завершения движения."
            await self.c.send(
                update,
                f"📌 {token} {action}\n\n• Рынок — {label}\n• В списке — {size}\n\n{note}",
                keyboard([[("← Назад", f"ui:alertcard:more:{event_id}"), ("Меню", "ui:home")]], back=None),
            )
            return
        label = short_market(category)
        back = f"alertcard:more:{event_id}"
        navigate = [
            (f"Настроить {token}", "ui:instrument:" + original),
            self.focused_watchlist(snapshot, original),
        ]
        if repeated and not second:
            await self.c.send(
                update,
                f"📌 {token} уже закреплён\n{label} · {size}\n\nСписок не изменился.",
                keyboard([navigate], back=back),
            )
        elif counterpart is not None and counterpart in snapshot.settings.instruments():
            await self.show_two_market_pin(
                update, snapshot, original, (original, counterpart), size, repeated=repeated
            )
        else:
            other_label = short_market(other)
            text = f"✅ {token} закреплён\n\n• Рынок — {label}\n• Мой список — {size}"
            rows = []
            if was_automatic:
                text += "\n\nАвтоотбор заменён ручным приоритетом."
            if counterpart is not None:
                text += f"\n\nМожно добавить {other_label} на то же место."
                rows.append([(f"＋ Добавить {other_label}", f"ui:alertcard:second:{event_id}")])
            await self.c.send(update, text, keyboard([*rows, navigate], back=back))

    def dialog(self, update: Update) -> dict[str, Any]:
        chat = update.effective_chat
        assert chat is not None
        value = self.c.store.get_runtime(INPUT, {}).get(str(chat.id), {})
        return dict(value)

    def save_dialog(self, update: Update, value: dict[str, Any] | None) -> None:
        chat = update.effective_chat
        assert chat is not None
        old = self.c.store.get_runtime(INPUT, {})
        allowed = set(map(str, self.c.infrastructure.owner_chat_ids))
        active = {key: entry for key, entry in old.items() if key in allowed}
        if value is None:
            active.pop(str(chat.id), None)
        else:
            active[str(chat.id)] = value
        if active != old:
            self.c.store.put_runtime(INPUT, active)

    def cancel(self, update: Update) -> None:
        self.save_dialog(update, None)
        chat = update.effective_chat
        assert chat is not None
        task = self.watch_validation.pop(chat.id, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def cancel_input(self, update: Update, value: dict[str, Any]) -> None:
        chat = update.effective_chat
        assert chat is not None
        waiting = chat.id in self.watch_validation
        self.cancel(update)
        if waiting and value.get("kind") == "watchadd":
            await self.c.send(
                update,
                "Ввод отменён\n\nИзменений нет.",
                keyboard([[("Открыть список", "ui:watchlist")]], back=None),
            )
        elif value.get("kind") == "exclude":
            await self.radar_filters(update, self.c.store.snapshot(), self.input_back(value))
        elif value.get("kind") in ("watchadd", "setlist"):
            await self.watchlist(update, self.c.store.snapshot())
        elif value.get("kind") == "muteall":
            await self.mutes(update, source=value.get("source", "alerts"))
        elif value.get("field") == "digest_interval_min":
            await self.digest_schedule(update, *self.input_back(value).split(":")[1:])
        elif value.get("kind") == "instrument_parameter" and value.get("back", "").startswith("instedit:"):
            await self.instrument_edit(update, self.c.store.snapshot(), value["back"].split(":")[1:])
        elif value.get("field") in PARAMETER_EDITOR:
            await self.callback(update, self.input_back(value).split(":"))
        elif value.get("kind") == "derivatives":
            await self.callback(update, ["enrichment"])
        elif value:
            await self.c.send(
                update, "Ввод отменён. Настройки сохранены.", keyboard([], back=self.input_back(value))
            )
        else:
            await self.c.send(update, "Нет открытого ввода.", keyboard([]))

    def threshold_input_open(self, update: Update) -> bool:
        value = self.dialog(update)
        return value.get("field") in PARAMETER_EDITOR or value.get("kind") == "instrument_parameter"

    async def close_threshold_input(self, update: Update) -> None:
        self.cancel(update)
        await self.c.send(
            update,
            "Предыдущий ввод закрыт\n\nПорог не изменился. Можно продолжить в выбранном разделе.",
            keyboard([[("Открыть настройки", "ui:settings")]], back=None),
        )

    def remember_custom(self) -> None:
        s = self.c.store.snapshot().settings
        if s.profile == "custom":
            self.c.store.put_runtime(CUSTOM, effective_parameters(s))

    def delivery_record(self, event_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        decision = self.c.history.get("decision:telegram:" + event_id, {})
        receipt = (
            self.c.history.get("outbox:telegram:" + decision["delivery_id"], {})
            if decision.get("delivery_id")
            else {}
        )
        return decision, receipt

    def delivery_note(self, event_id: str) -> str:
        decision, receipt = self.delivery_record(event_id)
        reasons = {
            "alerts_disabled": "уведомления были выключены",
            "muted": "монета была заглушена",
            "detector_silent": "семейство не выбрано для уведомлений",
            "timeframe_silent": "таймфрейм выключен для уведомлений этого инструмента",
            "not_fresh": "наблюдение уже не было свежим",
            "historical_observation": "историческое наблюдение",
            "awaiting_rearm": "ожидалось новое независимое движение",
        }
        if receipt.get("ack_slo", {}).get("state") == "LATE":
            return "доставлено с нарушением срока приоритетного ACK"
        return {
            "DELIVERED": "доставлено по сохранённой квитанции",
            "DELIVERED_PRIOR_SETTINGS": "доставлено по предыдущим настройкам",
            "RETRY": "ожидает повторной попытки",
            "PENDING": "ожидает отправки",
            "EXPIRED": "истёк срок отправки",
            "EXPIRED_LIVE": "срок отправки истёк без ACK",
            "BLOCKED": "доставка заблокирована",
        }.get(
            str(receipt.get("state")),
            reasons.get(str(decision.get("reason")), "сохранённого статуса доставки нет"),
        )

    async def data(self) -> dict[str, Any]:
        return await asyncio.to_thread(
            read_snapshot,
            self.c.store.path,
            self.c.store.owner_id,
            diagnostic_snapshot,
            personal_radar=self.c.store.personal_radar,
        )

    async def document(self, update: Update, value: Any, name: str) -> None:
        if update.effective_message:
            content = io.BytesIO(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False).encode())
            await update.effective_message.reply_document(document=content, filename=name)

    async def digest_overview(self, update: Update, mode: str = "", previous: str = "") -> None:
        now = self.c.market.server_now() if hasattr(self.c.market, "server_now") else int(time.time() * 1000)
        if now <= 0:
            await self.c.send(
                update,
                "🕒 Ожидаю время биржи\n\nСводка будет доступна после синхронизации с Bybit.",
                keyboard([[("Повторить", "ui:digest"), ("Статус", "ui:status")]], back=None),
            )
            return
        snapshot = self.c.digest.current_snapshot(now)
        ingestion = self.c.store.get_runtime("ingestion", {})
        if (
            not snapshot["event_count"]
            and ingestion
            and not ingestion.get("scope_synced")
            and isinstance(self.c.market, BybitRadar)
        ):
            from .digest import period_label

            await self.c.send(
                update,
                f"📋 Обзор рынка · {period_label(snapshot)}\n\nДанных недостаточно для полной сводки. По недоступным потокам число движений неизвестно.",
                keyboard([[("Что произошло", "ui:status"), ("Обновить", "ui:digest")]], back=None),
            )
            return
        token = uuid.uuid4().hex[:12]
        if len(self.digest_contexts) >= 16:
            self.digest_contexts.pop(next(iter(self.digest_contexts)))
        self.digest_contexts[token] = snapshot
        await self.digest_card(update, snapshot, token, mode, previous)

    async def digest_card(
        self, update: Update, snapshot: dict[str, Any], token: str, mode: str = "", previous: str = ""
    ) -> None:
        from .digest import overview

        schedule = f"ui:digestschedule:{token}"
        stats = f"ui:digeststats:{token}"
        back: str | None = "home"
        if len(token) == 36:
            rows = [[("Статистика", stats), ("Расписание", schedule)], [("⭐ Мой список", "ui:watchlist")]]
            back = None
        elif mode == "refresh":
            rows = [[("Расписание", f"{schedule}:refresh")]]
            back = "digestview:" + previous if previous else "digest"
        elif mode == "off":
            rows = [[("Статистика", stats + ":off"), ("Включить подписку", "ui:digestswitch:on")]]
        elif not snapshot["event_count"]:
            rows = [[("Статус", "ui:status"), ("Расписание", schedule)]]
        else:
            rows = [
                [("Подробности", stats), ("Обновить", f"ui:digestrefresh:{token}")],
                [("⚙️ Расписание", schedule)],
            ]
        await self.c.send(update, overview(snapshot, scheduled=len(token) == 36), keyboard(rows, back=back))

    def saved_digest(self, token: str) -> dict[str, Any] | None:
        if len(token) == 12:
            return self.digest_contexts.get(token)
        if re.fullmatch(r"[0-9a-f-]{36}", token):
            receipt = self.c.digest.history.get("digest-outbox:" + token, {})
            return receipt.get("card") or receipt.get("snapshot")
        return None

    async def digest_schedule(self, update: Update, source: str = "", mode: str = "") -> None:
        from .digest import duration, period_label

        enabled = self.c.digest.preference()["enabled"]
        interval = self.c.store.snapshot().settings.digest_interval_min
        unknown = self.c.digest.history.get("digest-ack:last-unknown")
        suffix = f":{source}" + (":" + mode if mode else "") if source else ""
        if unknown and mode != "settings":
            period = (
                period_label(unknown) if {"start_ms", "end_ms"} <= unknown.keys() else when(unknown["at_ms"])
            )
            await self.c.send(
                update,
                f"⚠️ Доставка не подтверждена\n\nTelegram не подтвердил приём сводки за {period}. Повтор за этот интервал не запланирован.",
                keyboard([[("Сводка сейчас", "ui:digest"), ("Расписание", "ui:digestschedule:settings")]]),
            )
            return
        if enabled:
            body = (
                f"🔔 Дайджест включён\n\n• Интервал — {duration(interval)}\n"
                "• Отправка по границам интервалов UTC\n\nЗаглушения и мгновенные алерты не меняют расписание."
            )
            rows = [
                [("Изменить интервал", f"ui:digestinterval{suffix}")],
                [("Отключить подписку", "ui:digestswitch:off")],
            ]
            back = "digestview" + suffix if source else "digest"
        else:
            body = "🔕 Дайджест выключен\n\nСводка доступна по запросу. Мгновенные алерты не изменились."
            rows = [[("Включить подписку", "ui:digestswitch:on")], [("Открыть сводку", "ui:digestoff")]]
            back = "home"
        await self.c.send(update, body, keyboard(rows, back=back))

    async def digest_details(self, update: Update, token: str, mode: str = "") -> None:
        from .digest import period_label
        from .telegram_views import quantified

        snapshot = self.saved_digest(token)
        back = "digestview:" + token + (":" + mode if mode else "")
        if snapshot is None:
            await self.c.send(update, "Подробности этой сводки уже недоступны.", keyboard([], back="digest"))
            return
        lines = [f"📊 Активность · {period_label(snapshot)}", "", "🔥 Чаще всего в сводке"]
        movement = ("движение", "движения", "движений")
        lines.extend(
            f"• {row['instrument'].split('/')[1].removesuffix('USDT')} · "
            f"{short_market(row['instrument'].split('/')[0])} — {quantified(row['events'], movement)}"
            for row in snapshot.get("most_active_instruments", [])
        )
        totals = {row["market"]: row["movements"] for row in snapshot.get("market_totals", [])}
        names = {
            "price": "Цена",
            "turnover": "оборот",
            "breakout": "пробой",
            "volatility": "Диапазон",
            "composite": "совпадение",
        }
        for category in SCAN_MARKETS:
            count = (
                f" · {quantified(totals.get(category, 0), movement)}" if "market_totals" in snapshot else ""
            )
            lines.extend(["", short_market(category) + count])
            groups = {
                row["detector"]: row["events"] for row in snapshot["groups"] if row["market"] == category
            }
            for row in (("price", "turnover", "breakout"), ("volatility", "composite")):
                values = [f"{names[kind]} {groups[kind]}" for kind in row if kind in groups]
                if values:
                    lines.append("• " + " · ".join(values))
        lines.extend(
            ["", "В одном движении могут сработать несколько детекторов. В общем итоге оно учтено один раз."]
        )
        if len("\n".join(lines).encode("utf-16-le")) > 7000:
            await self.digest_market_page(update, token, 1, mode)
            return
        await self.c.send(
            update, "\n".join(lines), keyboard([[("⭐ Мой список", "ui:watchlist")]], back=back)
        )

    async def digest_market_page(self, update: Update, token: str, page: int, mode: str = "") -> None:
        from .telegram_views import quantified

        snapshot = self.saved_digest(token)
        if snapshot is None:
            await self.c.send(update, "Подробности этой сводки уже недоступны.", keyboard([], back="digest"))
            return
        category = SCAN_MARKETS[page - 1]
        counts = {row["market"]: row["movements"] for row in snapshot.get("market_totals", [])}
        count = quantified(counts.get(category, 0), ("движение", "движения", "движений"))
        lines = [f"📋 Статистика · {page} из 2", "", f"{short_market(category)} · {count}"]
        lines.extend(
            f"• {FAMILY[row['detector']]} — {row['events']}"
            for row in snapshot["groups"]
            if row["market"] == category
        )
        suffix = ":" + mode if mode else ""
        if page == 1:
            lines.extend(["", "Одно движение может быть в нескольких группах."])
            markup = keyboard([[("Продолжить →", f"ui:digestmarket:{token}:2{suffix}")]])
        else:
            markup = keyboard(
                [
                    [("← Предыдущие", f"ui:digestmarket:{token}:1{suffix}")],
                    [("К сводке", f"ui:digestview:{token}{suffix}")],
                ],
                back=None,
            )
        await self.c.send(update, "\n".join(lines), markup)

    def configurable_instruments(self, snapshot: Snapshot) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*MAJOR_INSTRUMENTS, *snapshot.settings.instruments())))

    def instrument_control(self, snapshot: Snapshot, key: str, action: str, back: str = "") -> str:
        suffix = {"watchlist": ":w", "watchsettings": ":ws"}.get(back, "")
        callback = f"ui:instedit:{key}:{action}:{snapshot.revision}{suffix}"
        if len(callback.encode()) > 64:
            index = self.configurable_instruments(snapshot).index(key)
            callback = f"ui:instedit:{index}:{action}:{snapshot.revision}{suffix}"
        return callback

    async def instruments(self, update: Update, snapshot: Snapshot, source: str = "settings") -> None:
        keys = self.configurable_instruments(snapshot)
        rows: list[list[tuple[str, str]]] = []
        for kind in SCAN_MARKETS:
            controls = [
                (f"{self.token(key)} · {short_market(kind)}", f"ui:coin:{index}:{snapshot.revision}:{source}")
                for index, key in enumerate(keys)
                if key.startswith(kind + "/")
            ]
            rows.extend(controls[i : i + 2] for i in range(0, len(controls), 2))
        await self.c.send(
            update,
            "⭐ Настройки монет\n\nСначала выберите инструмент и рынок. Для Spot и Perpetual действуют отдельные пороги.",
            keyboard(rows, back=source),
        )

    async def instrument(
        self, update: Update, snapshot: Snapshot, instrument: str, back: str = "instruments"
    ) -> None:
        if not snapshot.settings.can_configure_instrument(instrument):
            raise ConfigError("Выберите основной или закреплённый инструмент")
        name = self.token(instrument)
        category = short_market(instrument.split("/", 1)[0])
        settings = snapshot.settings
        values = effective_parameters(settings)
        profile = settings.instrument_profile(instrument)
        prices = {
            tf: local_amount(
                profile.price_move_min
                if profile and profile.price_move_min is not None
                else values["price_" + tf]
            )
            for tf in TIMEFRAMES
        }
        turnover = (
            profile.turnover_spike_min
            if profile and profile.turnover_spike_min is not None
            else values["turnover_ratio"]
        )
        timeframes = list(settings.instrument_timeframes(instrument))
        intervals = (
            ", ".join(timeframes[:-1]) + " и " + timeframes[-1]
            if len(timeframes) > 1
            else next(iter(timeframes), "выключены")
        )
        title = f"🎚 {name} · {category}"
        controls = [
            [("Интервалы", self.instrument_control(snapshot, instrument, "intervals", back))],
            [
                (label, self.instrument_control(snapshot, instrument, key, back))
                for key, (_, label) in INSTRUMENT_FIELDS.items()
            ],
            [("Сбросить настройки", self.instrument_control(snapshot, instrument, "reset", back))],
        ]
        await self.c.send(
            update,
            f"{title}\n\n⏱ Алерты по свечам\n• {intervals}\n\nПороги цены\n"
            f"• 1m — {prices['1m']}% · 3m — {prices['3m']}%\n• 5m — {prices['5m']}% · 15m — {prices['15m']}%\n"
            f"• Оборот — ×{local_amount(turnover)} от обычного\n\nИзменения касаются только этой пары.",
            keyboard(controls, back=back),
        )

    async def instrument_edit(self, update: Update, snapshot: Snapshot, parts: list[str]) -> None:
        instrument, field, revision = parts[:3]
        if revision != str(snapshot.revision):
            raise RevisionConflict("Настройки монеты изменились. Откройте панель заново")
        if instrument.isascii() and instrument.isdecimal():
            entries = self.configurable_instruments(snapshot)
            index = int(instrument)
            if index >= len(entries):
                raise ConfigError("Инструмент не найден")
            instrument = entries[index]
        if not snapshot.settings.can_configure_instrument(instrument):
            raise ConfigError("Выберите основной или закреплённый инструмент")
        origin = {"w": "watchlist", "ws": "watchsettings"}.get(
            parts[3] if len(parts) == 4 else "", "instruments"
        )
        name = self.token(instrument)
        title = f"{name} · {short_market(instrument.split('/')[0])}"
        current = snapshot.settings.instrument_timeframes(instrument)

        def callback(key: str, *, target: Snapshot = snapshot) -> str:
            return self.instrument_control(target, instrument, key, origin)

        instrument_back = callback("panel").removeprefix("ui:")
        if field == "panel":
            await self.instrument(update, snapshot, instrument, back=origin)
        elif field == "intervals":
            description = (
                "Все четыре интервала включены. Нажмите на интервал, чтобы отключить алерты по нему."
                if current == TIMEFRAMES
                else "Выберите интервалы для уведомлений."
            )
            rows = [[(("✓ " if tf in current else "○ ") + tf, callback(tf)) for tf in TIMEFRAMES]]
            await self.c.send(
                update,
                f"⏱ {title}\n\n{description} Базовое сканирование продолжится.",
                keyboard(rows, back=instrument_back),
            )
        elif field in INSTRUMENT_FIELDS:
            await self.prompt(
                update, "instrument_parameter", field, selected=instrument, back=instrument_back
            )
        elif field == "reset":
            await self.c.send(
                update,
                f"Сбросить настройки {title}?\n\nПороги и интервалы этой пары вернутся к общим значениям. Закрепление не изменится.",
                keyboard(
                    [[("Сбросить", callback("confirm")), ("Отмена", "ui:" + instrument_back)]], back=None
                ),
            )
        elif field in TIMEFRAMES or field == "confirm":
            profile = InstrumentProfile()
            if field != "confirm":
                profile = snapshot.settings.instrument_profile(instrument) or profile
                selected = set(current) ^ {field}
                ordered = tuple(tf for tf in TIMEFRAMES if tf in selected)
                profile = replace(profile, timeframes=None if ordered == TIMEFRAMES else ordered)
            after = self.c.store.update(
                snapshot.revision, snapshot.settings.with_instrument_profile(instrument, profile)
            )
            self.c.store.put_runtime("last_poll_ts", 0)
            if field == "confirm":
                body = f"✅ {title}\n\nДля этой пары действуют общие пороги и интервалы."
                rows = [[("К монете", callback("panel", target=after))]]
            elif field in current:
                remaining = (
                    ", ".join(after.settings.instrument_timeframes(instrument)) or "ни одного интервала"
                )
                body = f"✅ {title}\n\n• Алерты {field} отключены\n• Остались {remaining}"
                rows = [[(f"Вернуть {field}", callback(field, target=after))]]
            else:
                body = f"✅ {title}\n\nАлерты {field} включены."
                rows = [[("Интервалы", callback("intervals", target=after))]]
            await self.c.send(update, body, keyboard(rows))
        else:
            raise ConfigError("Неизвестная настройка монеты")

    async def prompt(
        self, update: Update, kind: str, field: str = "", selected: str = "", *, back: str = ""
    ) -> None:
        snapshot = self.c.store.snapshot()
        category = selected or snapshot.settings.bybit_category
        pending = (
            {"field": field, "back": back, "instrument": selected}
            if kind == "instrument_parameter"
            else {"field": field, "back": back, "market": category}
        )
        token = self.remember_action(update, kind, snapshot, **pending)
        cancel = "Отмена", f"ui:cancel:{token}"
        if kind == "instrument_parameter":
            key, _ = INSTRUMENT_FIELDS[field]
            profile = snapshot.settings.instrument_profile(selected)
            value = getattr(profile, key, None)
            if field == "price":
                current_price = f"{local_amount(value)}%." if value is not None else "зависит от интервала."
                change = f"Порог цены сейчас {current_price} Введите процент для всех интервалов этой пары."
            else:
                ratio = local_amount(
                    value if value is not None else effective_parameters(snapshot.settings)["turnover_ratio"]
                )
                change = f"Порог оборота сейчас ×{ratio}. Введите множитель больше 1."
            category = selected.split("/")[0]
            text = f"🎚 {self.token(selected)} · {short_market(category)}\n\n{change}\n\nДля сброса отправьте «по умолчанию»."
            example = "2,5" if field == "price" else "4"
            rows = [
                [(f"Ввести {example}", f"ui:panelinput:{token}")],
                [("По умолчанию", f"ui:panelinput:{token}:default")],
                [cancel],
            ]
        elif kind == "exclude":
            text = "Какую пару исключить?\n\nУкажите рынок и тикер. Например, spot/DAI."
            rows = [[("Ввести spot/DAI", f"ui:excludeinput:{token}"), cancel]]
        elif kind == "watchadd":
            text = (
                f"📌 {short_market(category)} · Введите тикер\n\n"
                "Например, SOL. Можно перечислить несколько тикеров через запятую.\n\n"
                "Перед добавлением проверю доступность и оборот."
            )
            rows = [[("Ввести SOL", f"ui:watchinput:{token}")], [cancel]]
        elif kind == "derivatives":
            text = "Введите тикер для проверки\n\nНапример, spot/SOL. Покажу последние доступные данные связанного контракта."
            rows = [[("Ввести spot/SOL", f"ui:panelinput:{token}")], [cancel]]
        elif field == "digest_interval_min":
            text = (
                f"⏱ Интервал дайджеста\n\nСейчас {snapshot.settings.digest_interval_min} минут. "
                "Введите интервал в минутах. Например, 120 для двух часов."
            )
            rows = [[("Ввести 120", f"ui:digestinput:{token}"), cancel]]
        elif kind in ("add", "remove"):
            text = ("Добавление" if kind == "add" else "Удаление") + " монет\n"
            text += f"Рынок ввода: {market(category)}.\n"
            text += "Отправьте BTC,ETH или явный рынок: spot/BTC,linear/ETH."
            rows = [
                [
                    ("Spot USDT", f"ui:input:{kind}:spot:{token}"),
                    ("USDT Perpetual", f"ui:input:{kind}:linear:{token}"),
                ],
                [cancel],
            ]
        elif field in PARAMETER_EDITOR:
            group = next(title for title, fields in PARAMETER_GROUPS.values() if field in fields)
            label, _, _, example = PARAMETER_EDITOR[field]
            text = f"🎚 {group}\n{label}\n\nСейчас {parameter_value(snapshot, field)}. Отправьте новое значение числом без единицы измерения."
            if field == "price_move_min":
                text += "\n\nИзменятся пороги 1m, 3m, 5m и 15m."
            elif field in ("turnover_ratio", "volatility_ratio"):
                text += "\n\nЗначение должно быть больше 1."
            rows = [[(f"Ввести {example}", f"ui:panelinput:{token}"), cancel]]
        else:
            raise ConfigError("Неизвестный параметр")
        await self.c.send(update, text, keyboard(rows, back=None))

    async def input(self, update: Update, text: str) -> bool:
        value = self.dialog(update)
        if not value:
            return False
        if text.casefold() in ("отмена", "назад", "/cancel"):
            await self.cancel_input(update, value)
            return True
        chat = update.effective_chat
        assert chat is not None
        if chat.id in self.watch_validation:
            return True
        snapshot = self.c.store.snapshot()
        if snapshot.revision != value["revision"] or time.time() - value.get("at", 0) > 900:
            self.cancel(update)
            raise RevisionConflict("Настройки изменились или время ввода истекло. Откройте параметр заново")
        if value["kind"] == "derivatives":
            pair = instrument_key(text, value["market"])
            self.cancel(update)
            await self.derivatives(update, pair)
            return True
        if value["kind"] == "exclude":
            category, separator, symbol = text.strip().partition("/")
            if (
                not separator
                or category.lower() not in SCAN_MARKETS
                or not re.fullmatch(r"[A-Za-z0-9]+(?:/[Uu][Ss][Dd][Tt])?", symbol)
            ):
                raise ConfigError("Укажите рынок и тикер: spot/DAI или linear/DAI")
            key = instrument_key(symbol, category.lower())
            keys = snapshot.settings.excluded_instruments
            settings = snapshot.settings.changed(excluded_instruments=tuple(dict.fromkeys((*keys, key))))
        elif value["kind"] in ("setlist", "muteall"):
            return False
        elif value["kind"] in ("add", "remove", "watchadd"):
            pairs = tuple(
                dict.fromkeys(
                    instrument_key(p, value["market"]) for p in re.split(r"[,\s]+", text.strip()) if p
                )
            )
            if not pairs:
                raise ConfigError("Нужна хотя бы одна монета")
            radar = self.c.market
            if value["kind"] != "remove" and isinstance(radar, BybitRadar):
                markets = frozenset(key.split("/", 1)[0] for key in pairs)
                if (
                    value["kind"] == "watchadd"
                    and all(snapshot.settings.scans(key) for key in pairs)
                    and radar.instrument_discovery_pending(markets)
                ):
                    await self.begin_watch_validation(update, radar, pairs, value["token"], snapshot, markets)
                    return True
                await radar.validate_instruments(pairs)
            await self.apply_watch_input(update, snapshot, pairs, value["token"], value["kind"])
            return True
        elif value["kind"] == "instrument_parameter":
            field, _ = INSTRUMENT_FIELDS[value["field"]]
            instrument = value["instrument"]
            profile = snapshot.settings.instrument_profile(instrument) or InstrumentProfile()
            raw = text.strip().casefold()
            entered = None if raw == "по умолчанию" else raw.replace(",", ".")
            profile = InstrumentProfile.from_payload(
                {
                    "timeframes": profile.timeframes,
                    "price_move_min": profile.price_move_min,
                    "turnover_spike_min": profile.turnover_spike_min,
                    field: entered,
                }
            )
            settings = snapshot.settings.with_instrument_profile(instrument, profile)
        else:
            field = value["field"]
            if field in PARAMETERS:
                settings = snapshot.settings.with_parameter(field, text.replace(",", "."))
            else:
                settings = snapshot.settings.changed(**{field: text.replace(",", ".")})
        after = self.c.store.update(snapshot.revision, settings)
        self.c.store.put_runtime("last_poll_ts", 0)
        self.cancel(update)
        if value["kind"] == "exclude":
            await self.c.send(
                update,
                f"✅ {key.split('/', 1)[1]} · {short_market(category.lower())} исключена\n\nПара больше не участвует в отборе.",
                keyboard([]),
            )
            return True
        if value["kind"] == "instrument_parameter":
            name = self.token(instrument)
            category = short_market(instrument.split("/")[0])
            _, label = INSTRUMENT_FIELDS[value["field"]]
            if entered is None:
                body = f"{label} снова определяется общими настройками."
            else:
                new = local_amount(float(entered))
                new = new + "%" if value["field"] == "price" else "×" + new
                body = f"{label} — {new}. Настройки второго рынка не изменились."
            await self.c.send(update, f"✅ {name} · {category}\n\n{body}", keyboard([]))
            return True
        if value["field"] in PARAMETER_EDITOR:
            field = value["field"]
            label = PARAMETER_EDITOR[field][0]
            group = next(title for title, fields in PARAMETER_GROUPS.values() if field in fields)
            if after == snapshot:
                await self.c.send(
                    update,
                    "✓ Уже выбрано\n\nДействующие настройки остались прежними.",
                    keyboard([], back=self.input_back(value)),
                )
            else:
                detail = (
                    "Все четыре порога теперь одинаковы."
                    if field == "price_move_min"
                    else "Остальные параметры не изменились."
                )
                await self.c.send(
                    update,
                    f"✅ Изменение сохранено\n\n• {group}\n• {label} — {parameter_value(after, field, saved=True)}\n\n{detail}",
                    keyboard([]),
                )
            return True
        if value["field"] == "digest_interval_min" and after != snapshot:
            from .digest import duration

            interval = duration(after.settings.digest_interval_min)
            cadence = (
                "каждый "
                if after.settings.digest_interval_min == 60
                else "каждую "
                if after.settings.digest_interval_min == 1
                else "каждые "
            )
            state = (
                f"Дайджест включён. Сводка будет приходить {cadence}{interval} по UTC."
                if self.c.digest.preference()["enabled"]
                else f"Период сводки — {interval}. Дайджест по расписанию выключен."
            )
            await self.c.send(update, "✅ Интервал изменён\n\n" + state, keyboard([]))
            return True
        await self.c.send(
            update,
            "Значение сохранено." if after != snapshot else "Значение уже установлено.",
            keyboard([], back=self.input_back(value)),
        )
        return True

    async def apply_watch_input(
        self, update: Update, snapshot: Snapshot, pairs: tuple[str, ...], token: str, kind: str
    ) -> None:
        if self.dialog(update).get("token") != token:
            raise RevisionConflict("Ввод уже закрыт или заменён. Используйте текущую панель")
        if self.c.store.snapshot().revision != snapshot.revision:
            raise RevisionConflict("Список изменился во время проверки. Откройте действие заново")
        current = snapshot.settings.instruments()
        selected = (
            tuple(key for key in current if key not in pairs)
            if kind == "remove"
            else tuple(dict.fromkeys((*current, *pairs)))
        )
        radar = self.c.market
        if isinstance(radar, BybitRadar):
            try:
                radar.watchlist.validate_change(current, selected, radar.instruments)
            except ConfigError:
                if kind != "watchadd":
                    raise
                name = self.token(next((key for key in pairs if key not in current), pairs[0]))
                await self.c.send(
                    update,
                    f"⭐ Все {WATCHLIST_LIMIT} мест закреплены\n\nЧтобы добавить {name}, сначала снимите закрепление с другого токена. "
                    "Второй рынок уже закреплённой монеты места не занимает.",
                    keyboard([[("Снять закрепление", "ui:watchremove")]], back="watchlist"),
                )
                return
        after = self.replace_pins(snapshot, selected)
        self.cancel(update)
        if isinstance(radar, BybitRadar):
            radar.request_scope_refresh()
        if kind == "watchadd":
            if len(pairs) == 1:
                await self.watch_added(update, snapshot, after, pairs[0])
            else:
                await self.watchlist(update, after, result="replace")
        else:
            await self.c.send(
                update,
                "Значение сохранено." if after != snapshot else "Значение уже установлено.",
                keyboard([], back="radar"),
            )

    async def begin_watch_validation(
        self,
        update: Update,
        radar: BybitRadar,
        pairs: tuple[str, ...],
        token: str,
        snapshot: Snapshot,
        markets: frozenset[str],
    ) -> None:
        chat = update.effective_chat
        assert chat is not None
        if chat.id in self.watch_validation:
            return
        subject = "инструменты"
        if len(pairs) == 1:
            kind, symbol = pairs[0].split("/", 1)
            subject = f"{symbol} · {short_market(kind)}"
        await self.c.send(
            update,
            f"⏳ Проверяю {subject}\n\nСверяю доступность и суточный оборот.",
            keyboard([[("Отмена", f"ui:cancel:{token}")]], back=None),
        )
        if self.dialog(update).get("token") != token:
            return
        task = asyncio.create_task(
            self.finish_watch_validation(update, radar, pairs, token, snapshot, markets, chat.id),
            name="telegram:watch-validation",
        )
        self.watch_validation[chat.id] = task
        self.watch_tasks.add(task)
        task.add_done_callback(self.watch_tasks.discard)

    async def finish_watch_validation(
        self,
        update: Update,
        radar: BybitRadar,
        pairs: tuple[str, ...],
        token: str,
        snapshot: Snapshot,
        markets: frozenset[str],
        chat_id: int,
    ) -> None:
        deadline = asyncio.get_running_loop().time() + WATCH_DISCOVERY_WAIT_SECONDS
        try:
            try:
                while radar.instrument_discovery_pending(markets):
                    if asyncio.get_running_loop().time() >= deadline:
                        raise MarketError("instrument_discovery_timeout")
                    await asyncio.sleep(WATCH_DISCOVERY_POLL_SECONDS)
                    if self.dialog(update).get("token") != token:
                        return
                    if self.c.store.snapshot().revision != snapshot.revision:
                        raise RevisionConflict("Список изменился во время проверки")
                if not markets <= radar.metadata_at.keys() & radar.tickers_at.keys():
                    raise MarketError("instrument_discovery_timeout")
                await radar.validate_instruments(pairs)
                await self.apply_watch_input(update, snapshot, pairs, token, "watchadd")
            except (ConfigError, MarketError, RevisionConflict, sqlite3.Error) as exc:
                if self.dialog(update).get("token") == token:
                    await self.c.reply_ui_error(update, exc)
        except TelegramError as exc:
            logger.warning("Watchlist validation reply failed: %s", type(exc).__name__)
        finally:
            if self.watch_validation.get(chat_id) is asyncio.current_task():
                self.watch_validation.pop(chat_id)

    async def close_watch_validation(self) -> None:
        tasks = tuple(self.watch_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def watchlist_groups(self, snapshot: Snapshot) -> tuple[tuple[str, ...], dict[str, list[str]]]:
        radar = self.c.market
        assert isinstance(radar, BybitRadar)
        watchlist = radar.watchlist
        pinned = watchlist.manual(snapshot.settings, radar.instruments)
        now = radar.server_now()
        selected = watchlist.automatic(snapshot.settings, radar.instruments, now) if now > 0 else ()
        return pinned, watchlist.grouped((*pinned, *(row.instrument for row in selected)), radar.instruments)

    def market_scope(self, snapshot: Snapshot) -> tuple[list[str], int | None]:
        settings = snapshot.settings
        radar = self.c.market
        counts: dict[str, int] = {}
        if isinstance(radar, BybitRadar):
            active, _ = active_instruments(radar.instruments, radar.tickers, settings)
            counts = {
                kind: sum(item.market == kind for item in active)
                for kind in settings.scan_markets
                if kind in radar.metadata_at and kind in radar.tickers_at
            }
            _, tokens = self.watchlist_groups(snapshot)
            size = len(tokens) if radar.server_now() > 0 else None
        else:
            data = self.c.store.get_runtime("ingestion", {})
            if data.get("configuration_revision") == snapshot.revision:
                counts = data.get("eligible_scope", {})
            size = len({key.split("/")[1] for key in settings.instruments()})
        lines = []
        for kind in SCAN_MARKETS:
            if kind not in settings.scan_markets:
                value = "выключен"
            elif kind not in counts:
                value = "данные готовятся"
            else:
                value = f"{counts[kind]} {'пар' if kind == 'spot' else 'контрактов'}"
            lines.append(f"• {short_market(kind)} — {value}")
        return lines, size

    async def home(self, update: Update, snapshot: Snapshot, *, starting: bool) -> None:
        from .digest import duration
        from .render import menu

        if starting and not self.c.store.get_runtime(WELCOME_SEEN, False):
            await self.c.send(
                update,
                "📡 CryptoWatcher\nЯ отслеживаю необычные движения на Bybit и сообщаю о них после закрытия свечи.\n\n"
                "• Доступ есть только у владельца.\n• Балансы и ордера мне недоступны.\n"
                "• Сигналы описывают рынок без торговых рекомендаций.\n\nПосмотрите пример или откройте меню.",
                keyboard(
                    [[("Пример сигнала", "ui:sample_alert")], [("📡 Открыть меню", "ui:home")]], back=None
                ),
            )
            self.c.store.put_runtime(WELCOME_SEEN, True)
            return
        markets, size = self.market_scope(snapshot)
        readiness = self.c.store.get_runtime("ingestion", {})
        preparing = isinstance(self.c.market, BybitRadar) and not readiness.get("scope_synced")
        alerts = self.c.store.enabled()
        interval = snapshot.settings.digest_interval_min
        digest = (
            "Дайджест "
            + ("каждый " if interval == 60 else "каждую " if interval == 1 else "каждые ")
            + duration(interval)
            if self.c.digest.preference()["enabled"]
            else "Дайджест выключен"
        )
        count = f"{size} из {WATCHLIST_LIMIT}" if size is not None else "состав готовится"
        markup: InlineKeyboardMarkup | ReplyKeyboardMarkup
        if starting and preparing:
            connected = self.c.market.server_now() > 0 if isinstance(self.c.market, BybitRadar) else False
            body = (
                "📡 Радар запускается\n\n"
                + ("• Подключение к Bybit установлено\n" if connected else "• Ожидаю подключение к Bybit\n")
                + "• Собираю историю для расчётов\n\nСигналы появятся по мере готовности инструментов. "
                "Пропущенные свечи не вызовут старых алертов."
            )
            markup = keyboard([[("📊 Статус", "ui:status")]])
        elif starting and not alerts:
            body = (
                f"📡 Радар работает\n\n• Алерты выключены\n• {digest}\n• В списке — {count}\n\n"
                "Настройки сохранены. Чтобы вернуть алерты, откройте «Уведомления»."
            )
            markup = keyboard([[("🔔 Уведомления", "ui:alerts")]])
        else:
            status = "🟡 Радар запускается" if preparing else "🟢 Радар работает"
            body = "\n".join(
                [
                    "📡 CryptoWatcher",
                    "Персональный радар Bybit",
                    "",
                    status,
                    *markets,
                    f"• В моём списке — {count}",
                    "",
                    "🔔 Уведомления",
                    f"• {'Алерты включены' if alerts else 'Алерты выключены'}",
                    f"• {digest}",
                    "",
                    "Выберите раздел на клавиатуре.",
                ]
            )
            markup = menu()
        await self.c.send(update, body, markup)

    async def radar(self, update: Update, snapshot: Snapshot) -> None:
        markets, size = self.market_scope(snapshot)
        listed = f"{size} из {WATCHLIST_LIMIT}" if size is not None else "состав готовится"
        await self.c.send(
            update,
            "\n".join(
                [
                    "📡 Радар Bybit",
                    "",
                    *markets,
                    f"• Мой список — {listed}",
                    "",
                    "⏱ Закрытые свечи",
                    "• 5m и 15m — весь доступный рынок",
                    "• 1m и 3m — приоритетные пары",
                    "• 30m и 1h — контекст",
                    "",
                    "Список даёт приоритет. Остальные инструменты остаются в сканировании.",
                ]
            ),
            keyboard(
                [
                    [("⭐ Мой список", "ui:watchlist"), ("Как работает", "ui:radarhow")],
                    [("Фильтры", "ui:radarfilters"), ("Уведомления", "ui:alerts:radar")],
                ]
            ),
        )

    async def radar_filters(self, update: Update, snapshot: Snapshot, action: str, page: int = 0) -> None:
        action, _, origin = action.partition(":")
        suffix = ":" + origin if origin else ""
        settings = snapshot.settings
        selected = settings.scan_markets
        if action == "radarhow":
            body = (
                "📡 Отбор инструментов\n\nРадар проверяет ликвидные пары к USDT. "
                "Токенизированные акции, RWA и специальные контракты исключены.\n\n⚡ Приоритет\n"
                "• Сначала ручные закрепления\n• Затем автоотбор по движению цены и всплеску оборота\n"
                "• После истечения сигналов место освобождается"
            )
            rows = [[("Мой список", "ui:watchlist"), ("Фильтры", "ui:radarfilters:radarhow")]]
            back = "radar"
        elif action == "scanmarkets":
            name = "оба рынка" if selected == SCAN_MARKETS else short_market(selected[0])
            body = (
                f"📡 Рынки наблюдения\n\nСейчас {'выбраны' if selected == SCAN_MARKETS else 'выбран'} {name}. "
                "Выберите охват. Настройки примера и ввода монет задаются отдельно."
            )
            labels = {"spot": "Только Spot", "linear": "Только Perpetual", "both": "Оба рынка"}
            choices = {
                kind: (
                    ("✓ " if selected == values else "") + labels[kind],
                    f"ui:scanmarket:{kind}{suffix}:{snapshot.revision}",
                )
                for kind, values in MARKET_CHOICES.items()
            }
            rows = [[choices["spot"], choices["linear"]], [choices["both"]]]
            back = "radarfilters" + suffix
        elif action == "exclusions":
            keys = settings.excluded_instruments
            page = min(page, max(0, (len(keys) - 1) // EXCLUSION_PAGE_SIZE))
            start = page * EXCLUSION_PAGE_SIZE
            displayed = keys[start : start + EXCLUSION_PAGE_SIZE]
            listed = [
                f"• {symbol} · {short_market(kind)}"
                for kind, symbol in (key.split("/", 1) for key in displayed)
            ]
            body = "🔍 Исключения\n\n" + ("\n".join(listed) or "Дополнительных исключений нет.")
            if displayed:
                body += "\n\nЭти пары пропускаются при отборе."
            rows = [[("Добавить исключение", "ui:exclude" + suffix)]]
            for index, key in enumerate(displayed, start):
                kind, symbol = key.split("/", 1)
                label = f"Вернуть {symbol}"
                if sum(other.endswith("/" + symbol) for other in keys) > 1:
                    label += f" · {short_market(kind)}"
                rows.append([(label, f"ui:unexclude:{index}:{snapshot.revision}")])
            arrows = []
            if start:
                arrows.append(("← Предыдущие", f"ui:exclusions:{page - 1}{suffix}"))
            if start + EXCLUSION_PAGE_SIZE < len(keys):
                arrows.append(("Следующие →", f"ui:exclusions:{page + 1}{suffix}"))
            if arrows:
                rows.append(arrows)
            back = "radarfilters" + suffix
        else:
            names = " и ".join("Spot" if kind == "spot" else "USDT Perpetual" for kind in selected)
            floor = amount(settings.liquidity_floor_24h, compact=True).replace(".", ",")
            body = (
                f"🔍 Рынки и фильтры\n\n• {names}\n• Минимум за 24ч — {floor} USDT\n"
                f"• Дополнительные исключения — {len(settings.excluded_instruments)}\n\n"
                "Порог ликвидности действует и для закреплённых пар."
            )
            rows = [
                [("Минимальный оборот", f"ui:radarfloor{suffix}:{snapshot.revision}")],
                [("Рынки", "ui:scanmarkets" + suffix), ("Исключения", "ui:exclusions" + suffix)],
            ]
            back = origin or "radar"
        await self.c.send(update, body, keyboard(rows, back=back))

    def token(self, key: str) -> str:
        radar = self.c.market
        return Watchlist.token(key, radar.instruments if isinstance(radar, BybitRadar) else {})

    def watchlist_parts(self, snapshot: Snapshot) -> tuple[dict[str, list[str]], dict[str, list[str]], bool]:
        manual: dict[str, list[str]] = {}
        for key in snapshot.settings.instruments():
            manual.setdefault(self.token(key), []).append(key)
        automatic: dict[str, list[str]] = {}
        radar = self.c.market
        known = not isinstance(radar, BybitRadar) or radar.server_now() > 0
        if isinstance(radar, BybitRadar) and known:
            _, groups = self.watchlist_groups(snapshot)
            automatic = {token: keys for token, keys in groups.items() if token not in manual}
        return manual, automatic, known

    @staticmethod
    def watchlist_lines(groups: dict[str, list[str]], *, separate: bool = False) -> list[str]:
        by_market: dict[tuple[str, ...], list[str]] = {}
        lines = []
        for token, keys in groups.items():
            markets = tuple(kind for kind in SCAN_MARKETS if any(key.startswith(kind + "/") for key in keys))
            if separate:
                lines.append(f"• {token} · " + " и ".join(short_market(kind) for kind in markets))
            else:
                by_market.setdefault(markets, []).append(token)
        for markets, tokens in by_market.items():
            names = " и ".join(tokens) if len(tokens) <= 2 else ", ".join(tokens)
            lines.append(f"• {names} · " + " и ".join(short_market(kind) for kind in markets))
        return lines

    async def watchlist(
        self,
        update: Update,
        snapshot: Snapshot,
        *,
        page: int = 0,
        focus: str = "",
        result: str = "",
        offer: bool = False,
    ) -> None:
        manual, auto, known = self.watchlist_parts(snapshot)
        used = min(len(manual) + len(auto), WATCHLIST_LIMIT)
        pinned = dict(list(manual.items())[page * WATCHLIST_LIMIT : (page + 1) * WATCHLIST_LIMIT])
        title = "⭐ Мой список" + (f" · {used} из {WATCHLIST_LIMIT}" if known else "")
        if result == "replace":
            title = "✅ Список обновлён"
        lines = [title]
        if pinned:
            lines.extend(["", "📌 Закреплены вручную", *self.watchlist_lines(pinned, separate=bool(focus))])
        elif result == "clear":
            lines.extend(["", "Ручных закреплений нет."])
        if auto:
            lines.extend(["", "⚡ Автоотбор", *self.watchlist_lines(auto)])
        if result == "replace" and known:
            lines.extend(["", f"Всего {used} из {WATCHLIST_LIMIT} монет."])
        elif not known:
            lines.extend(["", "Данные автоотбора недоступны. Точное число занятых мест пока неизвестно."])
        elif not used:
            lines.extend(["", "Закрепите монету или дождитесь автоотбора. Сканирование рынка уже идёт."])
        elif not result and used < WATCHLIST_LIMIT:
            free = WATCHLIST_LIMIT - used
            places = "место" if free == 1 else "места" if free <= 4 else "мест"
            lines.extend(["", f"Свободно {free} {places}."])
        pin = ("📌 Закрепить", "ui:watchpin")
        back = "radar"
        if result == "replace":
            rows = []
            back = "home"
        elif result == "clear":
            rows = [[pin]]
            back = "home"
        elif not known:
            rows = [[("Обновить", "ui:watchlist"), ("Статус", "ui:status")]]
        elif not used:
            rows = [[pin]]
        elif used == WATCHLIST_LIMIT and auto and offer:
            candidate = next(iter(auto.values()))[0]
            lines.extend(
                [
                    "",
                    f"Можно закрепить {self.token(candidate)}. Монета останется в списке и после завершения движения.",
                ]
            )
            if len(self.promotions) >= 16:
                self.promotions.pop(next(iter(self.promotions)))
            token = uuid.uuid4().hex[:12]
            self.promotions[token] = snapshot.revision, candidate
            rows = [[(f"Закрепить {self.token(candidate)}", f"ui:watchpromote:{token}")]]
            back = "home"
        else:
            rows = []
            if focus in snapshot.settings.instruments():
                rows.append([(f"Настроить {self.token(focus)}", f"ui:instrument:{focus}")])
            removal = (
                f"ui:watchremove:{snapshot.settings.instruments().index(focus)}:{snapshot.revision}"
                if focus in snapshot.settings.instruments()
                else "ui:watchremove"
            )
            rows.extend(
                [
                    [pin, ("Снять", removal)],
                    [("Настройки монет", "ui:watchsettings"), ("Заглушения", "ui:mutes:watchlist")],
                    [("Снять все закрепления", "ui:clear")],
                ]
            )
        if len(manual) > WATCHLIST_LIMIT and not result:
            arrows = []
            if page:
                arrows.append(("← Предыдущие", f"ui:listpage:{(page - 1) * WATCHLIST_LIMIT}"))
            if len(manual) > (page + 1) * WATCHLIST_LIMIT:
                arrows.append(("Следующие →", f"ui:listpage:{(page + 1) * WATCHLIST_LIMIT}"))
            if arrows:
                rows.append(arrows)
        if back == "radar":
            rows.append([("← Радар" if known and used else "← Назад", "ui:radar")])
        else:
            rows.append([("← В меню", "ui:home")])
        await self.c.send(update, "\n".join(lines), keyboard(rows, back=None))

    def replace_pins(self, snapshot: Snapshot, keys: tuple[str, ...]) -> Snapshot:
        settings = snapshot.settings
        updated = self.c.store.update(
            snapshot.revision,
            settings.changed(
                watchlist=keys,
                custom_pairs=tuple(
                    key.split("/")[1] for key in keys if key.startswith(settings.bybit_category + "/")
                ),
            ),
        )
        self.c.store.put_runtime("last_poll_ts", 0)
        return updated

    def remember_action(self, update: Update, kind: str, snapshot: Snapshot, **data: Any) -> str:
        token = uuid.uuid4().hex[:12]
        self.save_dialog(
            update, {"kind": kind, "token": token, "at": time.time(), "revision": snapshot.revision, **data}
        )
        return token

    async def watch_remove(self, update: Update, snapshot: Snapshot, focus: str = "") -> None:
        keys = snapshot.settings.instruments()

        def control(index: int, key: str) -> tuple[str, str]:
            return (
                f"{self.token(key)} · {short_market(key.split('/')[0])}",
                f"ui:watchdrop:{index}:{snapshot.revision}",
            )

        highlighted = [key for key in keys if focus and self.token(focus) == self.token(key)]
        highlighted = ([focus] + [key for key in highlighted if key != focus]) if highlighted else []
        controls = [control(index, key) for index, key in enumerate(keys) if key not in highlighted]
        rows = [[control(keys.index(key), key)] for key in highlighted]
        rows += [controls[i : i + 2] for i in range(0, len(controls), 2)]
        body = (
            (
                "📌 Снять закрепление\n\nВыберите инструмент и рынок. "
                "Снятие ручного приоритета не исключает монету из сканирования."
                if highlighted or len(keys) >= WATCHLIST_LIMIT
                else "Какое закрепление снять?\n\nНа втором рынке закрепление останется. Автоотбор продолжит работать."
            )
            if keys
            else "Ручных закреплений нет."
        )
        cancel = f"ui:watchview:{keys.index(focus)}:{snapshot.revision}" if highlighted else "ui:watchlist"
        await self.c.send(update, body, keyboard(rows + [[("Отмена", cancel)]], back=None))

    def other_market(self, snapshot: Snapshot, key: str) -> str | None:
        radar = self.c.market
        if not isinstance(radar, BybitRadar):
            return None
        market, _ = key.split("/", 1)
        active, _ = active_instruments(radar.instruments, radar.tickers, snapshot.settings)
        matches = [
            item.key for item in active if item.market != market and self.token(item.key) == self.token(key)
        ]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def focused_watchlist(snapshot: Snapshot, key: str) -> tuple[str, str]:
        index = snapshot.settings.instruments().index(key)
        return "Мой список", f"ui:watchview:{index}:{snapshot.revision}"

    async def show_two_market_pin(
        self,
        update: Update,
        snapshot: Snapshot,
        focus: str,
        keys: tuple[str, ...],
        size: str,
        *,
        repeated: bool = False,
    ) -> None:
        name = self.token(focus)
        body = (
            f"📌 {name} закреплён на двух рынках\n\n• Spot и Perpetual\n• Мой список — {size}"
            "\n\nДля каждого рынка действуют свои настройки."
        )
        if repeated:
            body += "\nСписок не изменился."
        markets = [
            (f"{name} · {short_market(kind)}", "ui:instrument:" + key)
            for kind in SCAN_MARKETS
            for key in keys
            if key.startswith(kind + "/")
        ]
        await self.c.send(update, body, keyboard([markets, [self.focused_watchlist(snapshot, focus)]]))

    async def watch_added(
        self, update: Update, before: Snapshot, after: Snapshot, key: str, *, origin: str = ""
    ) -> None:
        manual, auto, known = self.watchlist_parts(after)
        _, prior_auto, _ = self.watchlist_parts(before)
        name = self.token(key)
        category = short_market(key.split("/")[0])
        size = f"{len(manual) + len(auto)} из {WATCHLIST_LIMIT}" if known else "автосостав пока неизвестен"
        index = after.settings.instruments().index(key)
        counterpart = self.other_market(after, key)
        if before == after:
            body = f"📌 {name} уже закреплён\n{category} · {size}\n\nСписок не изменился."
            rows = [
                [
                    (f"Настроить {name}", f"ui:watchfocus:{index}:{after.revision}"),
                    self.focused_watchlist(after, key),
                ]
            ]
        elif name in prior_auto:
            body = (
                f"📌 {name} закреплён вручную\n\n• {category} · место уже было занято\n"
                f"• В списке по-прежнему {size}\n\n{name} останется после завершения движения."
            )
            rows = []
        elif len({item.split("/", 1)[0] for item in manual[name]}) > 1:
            await self.show_two_market_pin(update, after, origin or key, tuple(manual[name]), size)
            return
        else:
            body = f"✅ {name} закреплён\n{category} · {size}"
            add = (
                "＋ Добавить Perpetual" if category == "Spot" else "Добавить Spot",
                f"ui:watchsecond:{index}:{after.revision}",
            )
            if category == "Spot":
                rows = ([[add]] if counterpart else []) + [
                    [(f"Настроить {name}", f"ui:watchfocus:{index}:{after.revision}")]
                ]
            else:
                rows = [
                    [
                        *([add] if counterpart else []),
                        self.focused_watchlist(after, key),
                    ]
                ]
        await self.c.send(update, body, keyboard(rows))

    @staticmethod
    def signed(value: float) -> str:
        return (("+" if value > 0 else "") + amount(value)).replace(".", ",").replace("-", "−")

    @staticmethod
    def event_marker(event: dict[str, Any]) -> str:
        return {"UP": "🟢", "DOWN": "🔴"}.get(event.get("direction", ""), "🟡")

    @staticmethod
    def history_title(event: dict[str, Any]) -> str:
        detector = event["detector_id"]
        names = {
            ("breakout", "UP"): "Пробой максимума",
            ("breakout", "DOWN"): "Пробой минимума",
            ("price", "UP"): "Рост цены",
            ("price", "DOWN"): "Снижение цены",
        }
        return names.get((detector, event.get("direction", "")), FAMILY[detector])

    def history_metric(self, event: dict[str, Any]) -> str:
        detector = event["detector_id"]
        metrics = event["metrics"]
        title = self.history_title(event)
        if detector == "turnover" and "turnover_ratio" in metrics:
            return f"{title} · ×{amount(metrics['turnover_ratio']).replace('.', ',')}"
        if "price_return" in metrics:
            return f"{title} · {self.signed(metrics['price_return'])}%"
        return title

    def history_delivery(self, event_id: str) -> str:
        decision, receipt = self.delivery_record(event_id)
        state = str(receipt.get("state", ""))
        if state.startswith("DELIVERED"):
            lag = receipt.get("ack_slo", {}).get("lag_ms")
            return "Telegram подтвердил приём" + (
                f" за {round(lag / 1000)} с" if isinstance(lag, (int, float)) else ""
            )
        if state in ("EXPIRED", "EXPIRED_LIVE"):
            return "Срок сигнала истёк"
        if state in ("IN_FLIGHT", "UNKNOWN"):
            return "Доставка не подтверждена"
        if state in ("PENDING", "RETRY", "BLOCKED"):
            return self.delivery_note(event_id).capitalize()
        if decision and decision.get("reason") == "not_fresh":
            return "Срок сигнала истёк"
        return "Без уведомления"

    def history_context(self, token: str) -> dict[str, Any]:
        context = self.history_contexts.get(token, {})
        return context if time.time() - context.get("at", 0) < 900 else {}

    async def history_expired(self, update: Update) -> None:
        await self.c.send(
            update,
            "🗂 Страница истории устарела\n\nОткройте последние сигналы, чтобы увидеть доступные записи.",
            keyboard([[("К последним", "ui:history")]]),
        )

    @staticmethod
    def mute_deadline(until: float, now: float) -> str:
        days = int(until // 86400 - now // 86400)
        if days > 1:
            from datetime import datetime, timezone

            return datetime.fromtimestamp(until, timezone.utc).strftime("%d.%m %H:%M UTC")
        return utc_clock(int(until * 1000)) + (" завтра" if days == 1 else "")

    def active_mutes(self, now: float) -> list[tuple[str, float]]:
        return [
            (str(row[0]), float(row[1]))
            for row in self.c.store.db.execute(
                "SELECT symbol,mute_until FROM mutes WHERE mute_until>? ORDER BY symbol", (now,)
            )
        ]

    def remember_mute(self, key: str, deadline: float) -> str:
        if len(self.mute_controls) >= 64:
            self.mute_controls.pop(next(iter(self.mute_controls)))
        token = uuid.uuid4().hex[:12]
        self.mute_controls[token] = (key, deadline)
        return "ui:mutedrop:" + token

    async def mutes(self, update: Update, offset: int = 0, *, source: str = "alerts") -> None:
        now = time.time()
        entries = self.active_mutes(now)
        back = "watchlist" if source == "watchlist" else "alerts"
        if offset and offset >= len(entries):
            await self.c.send(
                update,
                "🔔 На этой странице больше нет заглушений\n\nЗа время просмотра список изменился.",
                keyboard([[("К началу списка", "ui:mutes:" + back)]]),
            )
            return
        if not entries:
            await self.c.send(
                update, "🔔 Заглушений нет\n\nДля всех пар действуют общие правила алертов.", keyboard([])
            )
            return
        page_size = 6
        paginated = len(entries) > page_size or offset > 0
        if paginated:
            entries.sort(key=lambda entry: (not entry[0].startswith("spot/"), entry[0]))
        title = (
            f"🔕 Заглушения · {offset // page_size + 1} из {(len(entries) + page_size - 1) // page_size}"
            if paginated
            else "🔕 Заглушённые инструменты"
        )
        page = entries[offset : offset + page_size]
        lines = [title, ""]
        rows = []
        grouped: dict[tuple[str, str], list[str]] = {}
        buttons = []
        for key, deadline in page:
            category = short_market(key.split("/")[0])
            name = self.token(key)
            until = self.mute_deadline(deadline, now)
            grouped.setdefault((category, until), []).append(name)
            label = name if paginated and len(page) > 1 else "Снять для " + name
            if sum(self.token(item[0]) == name for item in page) > 1:
                label += " · " + category
            buttons.append((label, self.remember_mute(key, deadline)))
        if paginated:
            lines.extend(
                f"• {' и '.join(names)} · {category} до {until}"
                for (category, until), names in grouped.items()
            )
            lines.extend(
                [
                    "",
                    "Выберите пару, чтобы вернуть алерты. Расчёты и история продолжаются."
                    if not offset
                    else "Время указано по UTC.",
                ]
            )
            rows = [buttons[index : index + 2] for index in range(0, len(buttons), 2)]
        else:
            lines.extend(
                f"• {self.token(key)} · {short_market(key.split('/')[0])} — до {self.mute_deadline(deadline, now)}"
                for key, deadline in page
            )
            lines.extend(["", "Выберите инструмент, чтобы вернуть уведомления."])
            rows = [[control] for control in buttons]
            rows.append([("Снять все", f"ui:muteall:{back}")])
        if offset:
            rows.append([("← Предыдущие", f"ui:mutespage:{max(0, offset - page_size)}:{back}")])
        if offset + page_size < len(entries):
            rows.append([("Следующие →", f"ui:mutespage:{offset + page_size}:{back}")])
        if paginated and back == "alerts":
            rows.append([("← Уведомления", "ui:alerts")])
            markup = keyboard(rows, back=None)
        else:
            markup = keyboard(rows, back=back)
        await self.c.send(update, "\n".join(lines), markup)

    async def alerts(self, update: Update, snapshot: Snapshot, back: str = "settings") -> None:
        from .digest import duration
        from .telegram_views import quantified

        if not self.c.store.enabled():
            await self.c.send(
                update,
                "🔕 Мгновенные алерты выключены\n\nСканирование продолжается. Новые движения попадут в историю и дайджест.",
                keyboard([[("Включить алерты", f"ui:alerts:on:{back}")]]),
            )
            return
        count = len(self.active_mutes(time.time()))
        interval = snapshot.settings.digest_interval_min
        muted = (
            "Заглушённых инструментов нет"
            if count == 0
            else "Заглушён один инструмент"
            if count == 1
            else "Заглушено " + quantified(count, ("инструмент", "инструмента", "инструментов"))
        )
        digest = (
            "Дайджест "
            + ("каждый " if interval == 60 else "каждую " if interval == 1 else "каждые ")
            + duration(interval)
            if self.c.digest.preference()["enabled"]
            else "Дайджест выключен"
        )
        await self.c.send(
            update,
            f"🔔 Мгновенные алерты включены\n\n• Уведомления — {len(snapshot.settings.alert_detectors)} из {len(FAMILIES)} детекторов\n"
            f"• {muted}\n• {digest}\n\nОтключение алертов не остановит расчёты и не изменит расписание.",
            keyboard(
                [
                    [("Отключить алерты", f"ui:alerts:off:{back}")],
                    [("По детекторам", "ui:detectors:alerts"), ("Заглушения", "ui:mutes")],
                    [("Дайджест", "ui:digestschedule")],
                ],
                back=back,
            ),
        )

    @staticmethod
    def is_legacy_alert_enable(update: Update) -> bool:
        # The old Status action shared this callback with the notifications toggle.
        markup = getattr(update.effective_message, "reply_markup", None)
        return isinstance(markup, InlineKeyboardMarkup) and any(
            button.callback_data == "ui:alerts:on:settings" and button.text == "Включить алерты"
            for row in markup.inline_keyboard
            for button in row
        )

    async def history(self, update: Update, cursor: str = "", *, choose: bool = False) -> None:
        if cursor and not re.fullmatch(r"[0-9]{16}:[0-9a-f-]{36}", cursor):
            raise ConfigError("Некорректная страница истории")
        stamp, _, identifier = cursor.partition(":")
        before = (int(stamp), identifier) if cursor else None
        limit = 2 if choose else PAGE_SIZE
        rows = self.c.history.events(limit + 1, before=before)
        entries = rows[:limit]
        if not entries:
            if cursor:
                await self.history_expired(update)
            else:
                await self.c.send(
                    update,
                    "🗂 Сохранённых сигналов пока нет\n\nПроверьте состояние источников или посмотрите демонстрационный пример.",
                    keyboard([[("Статус", "ui:status"), ("Пример", "ui:sample_alert")]]),
                )
            return
        title = (
            "🗂 Выберите недавний сигнал"
            if choose
            else "🗂 Более ранние сигналы"
            if cursor
            else "🗂 История сигналов"
        )
        lines = [title, ""]
        token = uuid.uuid4().hex[:8]
        self.history_contexts = {
            k: v for k, v in self.history_contexts.items() if time.time() - v["at"] < 900
        }
        if len(self.history_contexts) >= 64:
            self.history_contexts.pop(next(iter(self.history_contexts)))
        self.history_contexts[token] = {
            "cursor": cursor,
            "choose": choose,
            "at": time.time(),
            "event_ids": [e["event_id"] for e in entries],
        }
        choices = []
        for position, event in enumerate(entries, 1):
            stamp = utc_clock(event["market_observation_ms"]).removesuffix(" UTC")
            symbol = event["symbol"]
            category = short_market(event["market_type"])
            duplicate = (
                sum(
                    item["symbol"] == symbol and utc_clock(item["market_observation_ms"]).startswith(stamp)
                    for item in entries
                )
                > 1
            )
            marker = f" · №{position}" if duplicate else ""
            if choose:
                lines.append(f"• {symbol} · {category} · {stamp}{marker}")
            else:
                lines.extend(
                    [
                        f"{self.event_marker(event)} {symbol} · {category}{marker}",
                        f"{stamp} · {self.history_metric(event)}",
                        self.history_delivery(event["event_id"]),
                        "",
                    ]
                )
            label = symbol.removesuffix("USDT")
            if cursor or sum(item["symbol"] == symbol for item in entries) > 1:
                label += " · " + stamp
            choices.append((label + marker, "ui:open:" + event["event_id"] + ":" + token))
        controls = [choices]
        if choose:
            lines.extend(["", "Вводить номер события не нужно."])
            controls.append([("Все сигналы", "ui:history")])
        else:
            pages = []
            if cursor:
                pages.append(("← К последним", "ui:history"))
            if len(rows) > limit:
                last = entries[-1]
                pages.append(
                    ("Раньше →", f"ui:history:{last['market_observation_ms']:016d}:{last['event_id']}")
                )
            if pages:
                controls.append(pages)
            controls.append([("Что сохраняется", "ui:historyinfo:" + token)])
        await self.c.send(
            update, "\n".join(lines).rstrip(), keyboard(controls, back=None if choose else "home")
        )

    async def settings_panel(self, update: Update, snapshot: Snapshot) -> None:
        from .digest import duration
        from .render import settings_keyboard

        settings = snapshot.settings
        scope = " и ".join(short_market(kind) for kind in settings.scan_markets)
        alert = "Алерты включены" if self.c.store.enabled() else "Алерты выключены"
        interval = settings.digest_interval_min
        cadence = "каждый " if interval == 60 else "каждую " if interval == 1 else "каждые "
        digest = (
            f"Дайджест {cadence}{duration(interval)}"
            if self.c.digest.preference()["enabled"]
            else "Дайджест выключен"
        )
        enrichment = "включены" if settings.enrichment_enabled else "выключены"
        await self.c.send(
            update,
            f"⚙️ Настройки радара\n\n🔔 Уведомления\n• {alert} · {len(settings.alert_detectors)} детекторов\n• {digest}\n\n"
            f"📡 Наблюдение\n• {scope} · 5m и 15m\n• Профиль — {PROFILE[settings.profile].lower()}\n"
            f"• Дополнительные данные {enrichment}",
            settings_keyboard(snapshot),
        )

    async def detector_panel(
        self, update: Update, snapshot: Snapshot, *, delivery: bool, back: str = "settings"
    ) -> None:
        choices = snapshot.settings.alert_detectors if delivery else snapshot.settings.active_detectors
        if delivery:
            title = "🔔 Уведомления"
            description = "Выберите, какие сигналы отправлять. Отключение сообщений не меняет расчёты."
            prefix = "detector:"
            switch = ("Расчёты", "ui:detector_activity:detectors")
        else:
            title = "📊 Активные детекторы"
            description = "Отключённый детектор не участвует в расчётах. Чтобы убрать только сообщения, откройте «Уведомления»."
            prefix = "ui:active:"
            switch = ("🔔 Уведомления", "ui:detectors:detector_activity")
        suffix = ":" + back if back != "settings" else ""
        labels = [
            (
                ("✓ " if key in choices else "○ ") + DETECTOR_BUTTONS[key],
                f"{prefix}{key}:{'off' if key in choices else 'on'}:{snapshot.revision}{suffix}",
            )
            for key in FAMILIES
        ]
        rows = [labels[:2], labels[2:4], labels[4:], [switch]]
        await self.c.send(
            update, f"{title} · {len(choices)} из {len(FAMILIES)}\n\n{description}", keyboard(rows, back=back)
        )

    async def detector_result(
        self,
        update: Update,
        snapshot: Snapshot,
        key: str,
        enabled: bool,
        *,
        delivery: bool,
        back: str = "settings",
    ) -> None:
        if enabled:
            await self.detector_panel(update, snapshot, delivery=delivery, back=back)
            return
        title = "○ " + DETECTOR_BUTTONS[key]
        if delivery:
            message = (
                "Уведомления этого детектора отключены. Расчёт продолжается."
                if key in snapshot.settings.active_detectors
                else "Уведомления и расчёт этого детектора отключены."
            )
        else:
            message = f"Расчёт отключён. Активны {len(snapshot.settings.active_detectors)} из {len(FAMILIES)} детекторов."
        prefix = "detector:" if delivery else "ui:active:"
        suffix = ":" + back if back != "settings" else ""
        await self.c.send(
            update,
            f"{title}\n\n{message}",
            keyboard([[("Включить снова", f"{prefix}{key}:on:{snapshot.revision}{suffix}")]]),
        )

    async def enrichment(self, update: Update, snapshot: Snapshot) -> None:
        enabled = snapshot.settings.enrichment_enabled
        if enabled:
            body = (
                "📊 Данные фьючерсов включены\n\n• Открытый интерес и его изменение\n• Ставка финансирования\n"
                "• Разница цен Perpetual и Spot\n\nДля Spot нужен однозначно связанный контракт. При задержке показателей алерт уйдёт без них."
            )
            rows = [
                [
                    ("Отключить", f"ui:enrichset:off:{snapshot.revision}"),
                    ("Выбрать пару", "ui:derivativeinput"),
                ]
            ]
            radar = self.c.market
            if isinstance(radar, BybitRadar):
                suggested = next(
                    (
                        key
                        for key in snapshot.settings.instruments()
                        if key.startswith("linear/") and key in radar.instruments
                    ),
                    None,
                )
                if suggested:
                    index = snapshot.settings.instruments().index(suggested)
                    rows.append(
                        [
                            (
                                f"{self.token(suggested)} · Perpetual",
                                f"ui:derivativepin:{index}:{snapshot.revision}",
                            )
                        ]
                    )
            markup = keyboard(rows, back="settings")
        else:
            body = "📊 Дополнительные данные выключены\n\nДетекторы Perpetual продолжают работать."
            markup = keyboard([[("Включить", f"ui:enrichset:on:{snapshot.revision}")]])
        await self.c.send(update, body, markup)

    async def derivatives(self, update: Update, key: str) -> None:
        from .render import enrichment_text, spot_without_perpetual

        kind, symbol = key.split("/", 1)
        now = self.c.market.server_now() if isinstance(self.c.market, BybitRadar) else int(time.time() * 1000)
        context = self.c.enrichment_context(key, now) if now > 0 else {"state": "UNAVAILABLE"}
        if spot_without_perpetual(kind, context):
            body = "📊 Фьючерсы для Spot\n\nНе удалось однозначно определить контракт для этой пары. Расчёты Spot продолжаются."
            rows = [[("Как это работает", "ui:futureterms:enrichment")]]
        else:
            stamp = f"Последние данные · {utc_clock(now)}" if now else "Ожидаем время биржи"
            body = f"📊 {symbol} · {short_market(kind)}\n{stamp}\n\n" + enrichment_text(context, now)
            rows = [[("Другой инструмент", "ui:derivativeinput")]]
        await self.c.send(update, body, keyboard(rows, back="enrichment"))

    async def parameter_panel(self, update: Update, snapshot: Snapshot, name: str) -> None:
        if name == "all":
            settings = snapshot.settings
            p = effective_parameters(settings)
            body = (
                f"🎚 {PROFILE[settings.profile]}\n\n"
                f"• Цена за 1m — {local_amount(p['price_1m'])}% · 3m — {local_amount(p['price_3m'])}%\n"
                f"• Цена за 5m — {local_amount(p['price_5m'])}% · 15m — {local_amount(p['price_15m'])}%\n"
                f"• Оборот — ×{local_amount(p['turnover_ratio'])} за {local_amount(p['turnover_lookback'])} свечей\n"
                f"• Пробой — {local_amount(p['breakout_lookback'])} свечей · {local_amount(p['breakout_buffer'])} ATR14\n"
                f"• Диапазон — ×{local_amount(p['volatility_ratio'])} за {local_amount(p['volatility_lookback'])} свечей\n\n"
                f"• Минимум за сутки — {local_amount(settings.liquidity_floor_24h, compact=True)} USDT\n"
                f"• Множитель закреплений — ×{local_amount(settings.watchlist_multiplier)}\n"
                f"• Служебная сводка — каждые {settings.radar_poll_sec} с\n• Дайджест — каждые {settings.digest_interval_min} мин"
            )
            await self.c.send(update, body, keyboard([[("Изменить", "ui:parameters")]], back="parameters"))
            return
        if name not in PARAMETER_GROUPS:
            raise ConfigError("Неизвестная группа параметров")
        title, fields = PARAMETER_GROUPS[name]
        lines = [f"🎚 {title}", ""]
        rows = []
        for field in fields:
            label = PARAMETER_EDITOR[field][0]
            lines.append(f"• {label} — {parameter_value(snapshot, field)}")
            rows.append([(label, f"ui:field:{field}")])
        if name == "common":
            rows.append([("Интервал дайджеста", "ui:digestinterval")])
        lines.extend(["", "Выберите параметр для изменения."])
        rows.append([("← Пороги", "ui:parameters")])
        await self.c.send(update, "\n".join(lines), keyboard(rows, back=None))

    async def profiles(self, update: Update, snapshot: Snapshot) -> None:
        name = PROFILE[snapshot.settings.profile].lower()
        custom = snapshot.settings.profile == "custom" or not self.c.store.get_runtime(CUSTOM)
        await self.c.send(
            update,
            "🎚 Чувствительность\n\n• Строгий — пороги выше обычных\n• Обычный — базовые значения\n"
            f"• Чувствительный — пороги ниже\n\nСейчас действуют {name}. Перед применением вы увидите все изменения.",
            keyboard(
                [
                    [
                        (PROFILE["conservative"], "ui:profile:conservative"),
                        (PROFILE["normal"], "ui:profile:normal"),
                    ],
                    [(PROFILE["sensitive"], "ui:profile:sensitive")],
                    [
                        (
                            "Свои настройки",
                            "ui:parameter_group:all" if custom else f"ui:restore:{snapshot.revision}",
                        )
                    ],
                    [("← Настройки", "ui:settings")],
                ],
                back=None,
            ),
        )

    async def profile_preview(self, update: Update, snapshot: Snapshot, name: str) -> None:
        current = effective_parameters(snapshot.settings)
        future = effective_parameters(snapshot.settings.with_profile(name))

        def show(key: str, prefix: str = "") -> str:
            return prefix + local_amount(current[key]) + " → " + prefix + local_amount(future[key])

        await self.c.send(
            update,
            f"🎚 {PROFILE[name]} профиль\n\nЦена · 1m / 3m / 5m / 15m\n"
            f"• Сейчас {profile_prices(current)} %\n• Станет {profile_prices(future)} %\n\nДетекторы\n"
            f"• Оборот {show('turnover_ratio', '×')} · {local_amount(future['turnover_lookback'])} свечей\n"
            f"• Отступ {show('breakout_buffer')} ATR14\n"
            f"• Окно пробоя — {local_amount(future['breakout_lookback'])} свечей\n"
            f"• Диапазон {show('volatility_ratio', '×')} · {local_amount(future['volatility_lookback'])} свечей\n\n"
            "После применения можно вернуть свои пороги.",
            keyboard(
                [
                    [("Применить профиль", f"ui:apply:{name}:{snapshot.revision}")],
                    [("Отмена", "ui:profiles")],
                ],
                back=None,
            ),
        )

    async def profile_result(self, update: Update, snapshot: Snapshot, restore: bool) -> None:
        values = effective_parameters(snapshot.settings)
        turnover = local_amount(values["turnover_ratio"])
        volatility = local_amount(values["volatility_ratio"])
        if restore:
            body = (
                f"✅ Свои пороги восстановлены\n\n• Цена за 5m — {local_amount(values['price_5m'])}%"
                f"\n• Оборот — ×{turnover}\n• Диапазон — ×{volatility}"
            )
            rows = [[("Все значения", "ui:parameter_group:all")], [("← Настройки", "ui:settings")]]
        else:
            name = PROFILE[snapshot.settings.profile]
            body = (
                f"✅ Профиль «{name}» применён\n\n• Цена по интервалам — {profile_prices(values)} %"
                f"\n• Оборот — ×{turnover}\n• Пробой — {local_amount(values['breakout_buffer'])} ATR14"
                f"\n• Диапазон — ×{volatility}"
            )
            rows = []
            if self.c.store.get_runtime(CUSTOM):
                body += "\n\nСвои пороги сохранены."
                rows.append([("Вернуть свои пороги", f"ui:restore:{snapshot.revision}")])
            rows.append([("← В меню", "ui:home")])
        await self.c.send(update, body, keyboard(rows, back=None))

    async def status(
        self, update: Update, snapshot: Snapshot, *, refresh: bool = False, recovery: bool = False
    ) -> None:
        result = await self.c.market.snapshot(snapshot.settings)
        if snapshot.revision != self.c.store.snapshot().revision:
            raise RevisionConflict("Настройки изменились во время обновления")
        ingestion = self.c.store.get_runtime("ingestion", {})
        expected = ingestion.get("eligible_scope", {})
        pending = self.c.history.count("pending:telegram:")
        stamp = ingestion.get("server_ms", 0)
        kinds = snapshot.settings.scan_markets
        counts = {}
        for kind in kinds:
            ready: dict[str, set[str]] = {}
            for key, quote in result.quotes.items():
                timeframe = quote.get("signal_timeframe")
                if (
                    key.startswith(kind + "/")
                    and quote.get("freshness") == "FRESH"
                    and timeframe in ("5m", "15m")
                ):
                    ready.setdefault(key.rsplit("/", 1)[0], set()).add(timeframe)
            counts[kind] = sum(len(timeframes) == 2 for timeframes in ready.values())
        recovery_count = ingestion.get("recovery_pending", 0) + ingestion.get("recovery_working", 0)
        coverage_current = ingestion.get("configuration_revision") == snapshot.revision
        constrained = coverage_current and any(counts[key] < expected.get(key, 0) for key in kinds)
        refresh_action = "ui:statusrefresh:recovery" if constrained or recovery_count else "ui:statusrefresh"
        latest = self.c.store.get_runtime("telegram_ack_slo", {}).get("last_ack", {})
        lag = latest.get("lag_ms")
        ack = (
            f"Последний приоритетный алерт принят за {local_amount(lag / 1000)} с"
            if isinstance(lag, (int, float))
            else "Замера последнего приоритетного ACK пока нет"
        )
        clock = utc_clock(stamp) if stamp > 0 else "Время Bybit пока неизвестно"
        count = len(snapshot.settings.active_detectors)
        scope = []
        for kind in kinds:
            if not coverage_current or kind not in expected:
                reported = "готовится"
            else:
                reported = f"{counts[kind]} из {expected[kind]}" + (
                    " пар" if kind == "spot" else " контрактов"
                )
            scope.append(f"• {short_market(kind)} — {reported}")
        diagnostics = "Диагностика", "ui:diagnostics:status"
        stale = next(
            (
                row
                for row in ingestion.get("confirmed_sources", {}).get("samples", [])
                if row.get("stream", "").split("/")[0] in kinds
            ),
            None,
        )
        target = self.c.history.get("target:telegram", {})
        if self.c.store.enabled() and target.get("state") == "BLOCKED":
            body = "⚠️ Алерты приостановлены\n\nРадар работает. Проверьте доступность чата и включите уведомления снова."
            rows = [[("Возобновить", "ui:alerts:resume"), ("Статус", "ui:diagnostics:status")]]
            back = None
        elif constrained or recovery_count:
            body = "\n".join(
                [
                    "⚠️ Охват временно ограничен",
                    "",
                    *scope,
                    f"• Потоков в восстановлении — {recovery_count}",
                    "",
                    "Остальные расчёты продолжаются. Пропуски не считаются нулевыми значениями.",
                ]
            )
            rows = [[("Обновить", refresh_action), diagnostics]]
            back = "home"
        elif stale:
            kind, symbol, _ = stale["stream"].split("/")
            body = (
                f"⚠️ Котировки устарели\n\n• {symbol} · {short_market(kind)}\n"
                f"• Последняя полная свеча — {utc_clock(stale['latest_closed_ms'])}\n\n"
                "Расчёты этой пары возобновятся после получения актуальных данных."
            )
            rows = [[("Обновить", refresh_action), ("Потоки", "ui:diag:ingestion")]]
            back = "home"
        elif refresh and recovery and coverage_current:
            body = (
                f"✅ Потоки восстановлены\n\nДоступно инструментов — {sum(counts.values())}. "
                "Свечи за время перерыва дополнили расчёты. Алерты о прошлых движениях не отправляются."
            )
            rows = [[("Статус", "ui:status")]]
            back = "home"
        elif refresh:
            detectors = (
                "Все детекторы работают"
                if count == len(FAMILIES)
                else f"Активны {count} из {len(FAMILIES)} детекторов"
            )
            available = (
                f"Доступно инструментов — {sum(counts.values())}" if coverage_current else "Охват уточняется"
            )
            body = f"✅ Сводка обновлена · {clock}\n\n• {available}\n• {detectors}\n• " + (
                f"В очереди — {pending}" if pending else "Очередь доставки пуста"
            )
            rows = [[diagnostics]]
            back = "status"
        else:
            fresh = bool(stamp and ingestion.get("scope_synced") and coverage_current)
            title = "📊 Радар работает" if fresh else "📊 Радар готовит данные"
            body = "\n".join(
                [
                    title,
                    clock + (" · данные актуальны" if fresh else ""),
                    "",
                    "📡 Bybit",
                    *scope,
                    f"• Работают {count} из {len(FAMILIES)} детекторов",
                    "",
                    "🔔 Telegram",
                    "• " + ack,
                    f"• В очереди — {pending}" if pending else "• В очереди нет сообщений",
                ]
            )
            rows = [
                [("Обновить", refresh_action), ("Охват", "ui:radar")],
                [("Совпадения", "ui:composite")],
                [diagnostics],
            ]
            back = "home"
        await self.c.send(update, body, keyboard(rows, back=back))

    async def diagnostic_panel(self, update: Update, snapshot: Snapshot, source: str = "help") -> None:
        data = await self.data()
        ingestion = data.get("ingestion", {})
        radar = data.get("radar", {})
        latest = data.get("telegram_ack_slo", {}).get("last_ack", {})
        failures = radar.get("detector_errors", {})
        count = len(snapshot.settings.active_detectors)
        timestamp = utc_clock(data["at_ms"])
        if failures:
            row = next(iter(failures.values()))
            stream = row.get("stream", "") if isinstance(row, dict) else ""
            subject = (
                "Часть потоков"
                if "/" not in stream
                else f"{stream.split('/')[1]} · {short_market(stream.split('/')[0])}"
            )
            body = f"⚠️ Часть расчётов недоступна\n\n{subject}: в диагностике есть ошибки детекторов. Остальные проверки продолжаются."
            rows = [[("Источники", f"ui:diag:ingestion:{source}"), ("Полный JSON", f"ui:diag:file:{source}")]]
            back = "home"
        else:
            connected = (
                "Потоки Bybit подключены"
                if ingestion.get("scope_synced")
                else "Состояние потоков Bybit уточняется"
            )
            gaps = ingestion.get("historical_gaps_pending")
            pending = radar.get("telegram_pending")
            body = "\n".join(
                [
                    "🛠 Диагностика",
                    timestamp,
                    "",
                    f"• {connected}",
                    "• Пропусков нет" if gaps == 0 else f"• Пропуски — {amount(gaps)}",
                    f"• {count} детекторов работают",
                    "• Очереди разгружены" if pending == 0 else f"• В очереди алертов — {amount(pending)}",
                    "• Последний приоритетный алерт принят Telegram"
                    if latest
                    else "• Подтверждение приоритетного алерта пока неизвестно",
                ]
            )
            rows = [
                [("Источники", f"ui:diag:ingestion:{source}"), ("Очереди", f"ui:diag:queues:{source}")],
                [("Хранение", f"ui:diag:storage:{source}"), ("Доставка", f"ui:diag:delivery:{source}")],
                [("Скачать JSON", f"ui:diag:file:{source}")],
            ]
            back = source
        await self.c.send(update, body, keyboard(rows, back=back))

    async def composite_panel(self, update: Update, snapshot: Snapshot) -> None:
        settings = snapshot.settings
        result = await self.c.market.snapshot(settings)
        if snapshot.revision != self.c.store.snapshot().revision:
            raise RevisionConflict("Настройки изменились во время расчёта")
        picked = max(
            result.quotes.items(),
            key=lambda item: (
                item[1].get("freshness") == "FRESH",
                item[1]["meets_signal"],
                item[1].get("candle_end_ms", 0),
                item[1]["turnover_spike_ratio"],
            ),
            default=None,
        )
        if picked is None:
            await self.c.send(
                update, "Совпадения\n\nДля выбранного охвата готовых оценок нет.", keyboard([], back="status")
            )
            return
        quote_key, quote = picked
        symbol = quote.get("symbol", quote_key.split("/")[-1])
        category = quote.get("market", settings.bybit_category)
        timeframe = quote["signal_timeframe"]
        candle = quote["candle_end_ms"]
        values = quote.get("effective_settings") or settings.payload()
        change, ratio, liquidity = (
            quote[key] for key in ("price_change_tf", "turnover_spike_ratio", "turnover24h")
        )
        price_floor, turnover_floor, liquidity_floor = (
            values[key] for key in ("price_move_min", "turnover_spike_min", "liquidity_floor_24h")
        )
        price = f"{'Рост' if change > 0 else 'Падение'} {local_amount(abs(change))}% при пороге {local_amount(price_floor)}%"
        checks = [
            (abs(change) >= price_floor, price),
            (
                ratio >= turnover_floor,
                f"Оборот ×{local_amount(ratio)} при пороге ×{local_amount(turnover_floor)}",
            ),
            (
                liquidity >= liquidity_floor,
                f"{local_amount(liquidity, compact=True)} USDT за 24ч при минимуме {local_amount(liquidity_floor, compact=True)}",
            ),
        ]
        matched = all(passed for passed, _ in checks)
        title = f"⚡ Цена и оборот · {symbol}" if matched else f"Совпадения нет\n{symbol}"
        lines = [title, f"{short_market(category)} · {timeframe} · {utc_clock(candle)}", ""]
        lines.extend(("✓ " if passed else "○ ") + label for passed, label in checks)
        rows = []
        if matched:
            lines.extend(["", "Все три условия выполнены."])
            event = next(
                (
                    event
                    for event in self.c.history.events(20)
                    if event["symbol"] == symbol
                    and event["market_type"] == category
                    and event["detector_id"] == "composite"
                    and event["timeframe"] == timeframe
                    and event["market_observation_ms"] == candle
                ),
                None,
            )
            if event:
                rows = [[("Открыть сигнал", "ui:alertcard:more:" + event["event_id"])]]
        else:
            if checks[0][0]:
                lines.extend(["", "Сигнал цены учитывается отдельно."])
            rows = [[("Пороги", "ui:parameters")]]
        await self.c.send(update, "\n".join(lines), keyboard(rows, back="status"))

    async def diagnostic_detail(self, update: Update, section: str, source: str) -> None:
        from .diagnostics import measure_indexes

        data = await self.data()
        timestamp = utc_clock(data["at_ms"])
        panel = "diagnostics:" + source
        if section == "file":
            await self.document(update, data, "cryptowatcher-diagnostics.json")
            await self.c.send(
                update,
                f"📎 Диагностика · JSON\n\nСостояние источников, очередей, расчётов и хранения на {timestamp}. Секреты и данные доступа исключены.",
                keyboard([], back=panel),
            )
            return
        if section == "queues":
            radar = data.get("radar", {})
            priority = radar.get("telegram_priority_pending")
            regular = radar.get("telegram_regular_pending")
            retry = radar.get("telegram_retry_pending")
            digest = data.get("digest", {}).get("pending")
            if isinstance(retry, int) and retry:
                body = (
                    f"⏳ Очередь доставки\n\n• Приоритетные — {amount(priority)}\n• Общий поток — {amount(regular)}\n"
                    f"• Из них ожидают повтора — {retry}\n\nСканирование продолжается. Сигналы с истёкшим сроком будут пропущены."
                )
                rows = [
                    [("Обновить", f"ui:diag:queues:{source}"), ("Задержка", f"ui:diag:delivery:{source}")]
                ]
                back = "home"
            else:
                body = (
                    f"📨 Очереди доставки\n\n• Приоритетные алерты — {amount(priority)}\n• Общий поток — {amount(regular)}\n"
                    f"• Ожидают повтора — {amount(retry)}\n• Дайджесты — {amount(digest)}\n\nСводка на {timestamp}."
                )
                rows = [[("Разбор доставки", f"ui:diag:delivery:{source}")]]
                back = panel
        elif section == "ingestion":
            ingestion = data.get("ingestion", {})
            names = " и ".join(short_market(key) for key in self.c.store.snapshot().settings.scan_markets)
            readiness = "активны" if ingestion.get("scope_synced") else "подтверждаются"
            restoring = ingestion.get("recovery_pending")
            historical_gaps = ingestion.get("historical_gaps_pending")
            blocked = ingestion.get("blocked_streams")
            gaps = (
                historical_gaps + blocked if type(historical_gaps) is int and type(blocked) is int else None
            )
            body = (
                f"📡 Источники Bybit\n\n• Потоки {names} {readiness}\n• Базовые свечи — 5m и 15m\n"
                "• Быстрые — 1m и 3m по приоритету\n"
                f"• Восстановление истории — {amount(restoring)}\n"
                f"• Пропуски и блокировки — {amount(gaps)}\n\n"
                "Свежесть каждого потока указана в диагностическом файле."
            )
            rows = [[("Полный JSON", f"ui:diag:file:{source}")]]
            back = panel
        elif section == "storage":
            storage = data.get("storage", {})
            try:
                pages = await asyncio.to_thread(
                    read_snapshot,
                    self.c.store.path,
                    self.c.store.owner_id,
                    measure_indexes,
                    personal_radar=self.c.store.personal_radar,
                )
            except (OSError, ValueError):
                pages = {}
            files = storage.get("files", {})

            def size(value: Any) -> str:
                return (
                    local_amount(round(value / 1_000_000, 2)) + " МБ"
                    if isinstance(value, (int, float))
                    else "не измерено"
                )

            journals = [files.get(key) for key in ("wal", "shm", "rollback_journal")]
            journal_size = (
                size(sum(journals)) if all(type(value) is int for value in journals) else size(None)
            )
            change = storage.get("change") or {}
            elapsed = round(change.get("elapsed_ms", 0) / 60_000)
            delta = f"\nИзменение за {elapsed} мин — {size(change.get('working_bytes'))}" if elapsed else ""
            body = (
                f"💾 Рабочая база · {size(files.get('database'))}{delta}\n\n"
                f"• Данные — {size(pages.get('total_table_bytes'))}\n• Индексы — {size(pages.get('total_index_bytes'))}\n"
                f"• Свободные страницы — {size(storage.get('free_page_bytes'))}\n\nПрочие файлы\n"
                f"• Журналы базы — {journal_size}\n• Журналы бота — не измерены\n• Временные файлы — не измерены\n\n"
                f"Измерено на диске: {size(storage.get('working_bytes'))}."
            )
            rows = [[("Диагностика в JSON", f"ui:diag:file:{source}")]]
            back = panel
        elif section == "delivery":
            latest = data.get("telegram_ack_slo", {}).get("last_ack", {})
            identity = latest.get("delivery_id")
            receipt = self.c.history.get(f"outbox:telegram:{identity}", {}) if identity else {}
            related = receipt.get("event_ids", [])
            event = self.c.history.get("event-head:" + related[0]) if related else None
            if event:
                await self.delivery_panel(update, event, back=panel)
                return
            body = diagnostic_summary(data)
            rows = [[("Подробнее о сроках", f"ui:deliveryterms:{source}")]]
            back = panel
        else:
            raise ConfigError("Неизвестный раздел диагностики")
        await self.c.send(update, body, keyboard(rows, back=back))

    async def delivery_panel(self, update: Update, event: dict[str, Any], *, back: str | None) -> None:
        event_id = event["event_id"]
        decision, receipt = self.delivery_record(event_id)
        label = f"{event['symbol']} · {short_market(event['market_type'])}"
        observed = event["market_observation_ms"]
        slo = receipt.get("ack_slo") or {}
        lag = slo.get("lag_ms")
        if isinstance(lag, (int, float)) and slo.get("state") in ("ON_TIME", "LATE"):
            late = slo.get("state") == "LATE"
            title = ("⚠️" if late else "✅") + f" Доставлено за {local_amount(lag / 1000)} с"
            stamps = []
            for name, key in (
                ("Закрытие", "close_ms"),
                ("Получение", "receipt_ms"),
                ("Обнаружение", "detection_ms"),
                ("Первая отправка", "first_send_ms"),
                ("Подтверждение", "ack_ms"),
            ):
                value = slo.get(key)
                if type(value) is int:
                    from datetime import datetime, timezone

                    clock = datetime.fromtimestamp(value / 1000, timezone.utc).strftime("%H:%M:%S")
                    stamps.append(f"• {name} — {clock}" + (" UTC" if key == "close_ms" else ""))

            def elapsed(left: str, right: str) -> str:
                start, end = slo.get(left), slo.get(right)
                return (
                    local_amount((end - start) / 1000) + " с"
                    if type(start) is int and type(end) is int and end >= start
                    else "не измерено"
                )

            failed_ms = slo.get("failed_request_ms")
            wait_ms = slo.get("retry_wait_ms")
            retries = (
                local_amount((failed_ms + wait_ms) / 1000) + " с"
                if type(failed_ms) is int and type(wait_ms) is int
                else "не измерены"
            )
            outcome = (
                f"Целевой срок 60 с превышен на {local_amount(lag / 1000 - 60)} с."
                if late
                else "Целевой срок 60 с соблюдён."
            )
            body = "\n".join(
                [
                    title,
                    label + " · приоритет",
                    "",
                    *stamps,
                    "",
                    "Задержки",
                    f"• Данные {elapsed('close_ms', 'receipt_ms')} · расчёт {elapsed('receipt_ms', 'detection_ms')}",
                    f"• Очередь {elapsed('detection_ms', 'first_send_ms')} · повторы {retries}",
                    f"• Ответ Telegram — {elapsed('last_send_ms', 'ack_ms')}",
                    "",
                    outcome,
                ]
            )
            rows = [[("Подробнее о сроках", f"ui:deliveryterms:{event_id}")]]
        elif receipt.get("state") in ("EXPIRED", "EXPIRED_LIVE") or decision.get("reason") == "not_fresh":
            body = (
                f"🕒 Сигнал больше не активен\n\nДанные относятся к закрытию {event['timeframe']} в {utc_clock(observed)}. "
                "Прошедшее движение не будет отправлено повторно."
            )
            rows = [[("Открыть историю", "ui:history")]]
            back = None
        elif receipt.get("attempts") and not str(receipt.get("state", "")).startswith("DELIVERED"):
            from datetime import datetime, timezone

            closed = datetime.fromtimestamp(observed / 1000, timezone.utc)
            close_clock = closed.strftime("%H:%M:%S UTC" if closed.second else "%H:%M UTC")
            first = receipt["attempts"][0].get("send_ms") or receipt["attempts"][0].get("at_ms")
            first_line = ""
            if type(first) is int:
                attempted = datetime.fromtimestamp(first / 1000, timezone.utc).strftime("%H:%M:%S")
                first_line = f"\n• Первая попытка — {attempted}"
            body = f"⚠️ Приём не подтверждён\n{label} · {event['timeframe']}\n\n• Закрытие — {close_clock}{first_line}\n• Подтверждения пока нет"
            if receipt.get("state") in ("PENDING", "RETRY", "IN_FLIGHT"):
                body += "\n\nПеред повторной отправкой радар проверит актуальность сигнала."
            rows = [[("Очередь", "ui:diag:queues"), ("История", "ui:history")]]
            back = "home"
        else:
            body = f"📨 Доставка\n{label}\n\n{self.history_delivery(event_id)}"
            if decision.get("reason") and not receipt:
                body += f" · {self.delivery_note(event_id)}"
            rows = [[("Подробнее о сроках", f"ui:deliveryterms:{event_id}")]]
        await self.c.send(update, body, keyboard(rows, back=back))

    async def terms(self, update: Update, back: str = "help") -> None:
        await self.c.send(
            update,
            TERMS_SHORT,
            keyboard(
                [
                    [("Формулы", "ui:formulas"), ("Фьючерсы", "ui:futureterms")],
                    [("Актуальность", "ui:freshnessterms"), ("Доставка", "ui:deliveryterms")],
                ],
                back=back,
            ),
        )

    async def show_error(self, update: Update, exc: Exception) -> bool:
        value = self.dialog(update)
        reason = str(exc)
        if isinstance(exc, RevisionConflict):
            await self.c.send(
                update,
                "Настройки уже изменились\n\nЭтот ввод не применён. Откройте действующие значения и повторите изменение.",
                keyboard([[("Настройки", "ui:settings")]], back=None),
            )
            return True
        if reason == "Панель устарела. Откройте главное меню":
            await self.c.send(
                update, "Эта кнопка устарела\n\nАктуальные действия доступны в главном меню.", keyboard([])
            )
            return True
        if value.get("kind") in ("watchadd", "add"):
            back = "ui:watchpin:" + value["market"]
            if isinstance(exc, MarketError):
                body = "Данные Bybit пока недоступны\n\nНе удалось проверить инструмент и суточный оборот. Список не изменился."
                rows = [[("Повторить", back), ("Мой список", "ui:watchlist")]]
            elif "below liquidity floor" in reason:
                floor = local_amount(self.c.store.snapshot().settings.liquidity_floor_24h, compact=True)
                entered = getattr(update.effective_message, "text", "")
                radar = self.c.market
                measured = None
                if isinstance(entered, str) and isinstance(radar, BybitRadar):
                    try:
                        key = instrument_key(entered, value["market"])
                        turnover = radar.tickers.get(key, {}).get("turnover24h")
                        if turnover is not None:
                            measured = float(turnover)
                    except (ConfigError, TypeError, ValueError):
                        pass
                observed = (
                    f"• За сутки — {local_amount(measured, compact=True)} USDT\n"
                    if measured is not None
                    else ""
                )
                body = (
                    f"Оборот ниже минимума\n\n{observed}• Минимум — {floor} USDT\n\nИнструмент не добавлен."
                )
                rows = [[("Другой тикер", back), ("Фильтры", "ui:radarfilters")]]
            else:
                body = "Не удалось добавить пару\n\nПроверьте тикер и рынок. Список не изменился."
                rows = [[("Повторить", back), ("Мой список", "ui:watchlist")]]
            await self.c.send(update, body, keyboard(rows, back=None))
            return True
        field = value.get("field")
        if field in PARAMETER_EDITOR or value.get("kind") == "instrument_parameter":
            token = value["token"]
            required = re.search(r"требуется (\d+) свечей; доступное окно — (\d+)", reason)
            if required:
                body = f"⚠️ Недостаточно свечей\n\nДля расчёта нужно {required[1]} свечей. Доступно {required[2]}. Уменьшите окно."
                action = "Изменить"
            elif field in ("turnover_ratio", "volatility_ratio", "turnover") and (
                "больше 1" in reason or "exceed one" in reason or "Invalid turnover" in reason
            ):
                snapshot = self.c.store.snapshot()
                if field == "turnover":
                    ratio = effective_parameters(snapshot.settings, value["instrument"])["turnover_ratio"]
                    shown = "×" + local_amount(ratio)
                else:
                    shown = parameter_value(snapshot, field)
                body = f"Введите число больше 1\n\nСохранил прежний порог {shown}."
                action = "Повторить"
            else:
                body = "Проверьте значение\n\nОтправьте число без единицы измерения. Действующее значение сохранено."
                action = "Повторить"
            await self.c.send(
                update,
                body,
                keyboard([[(action, f"ui:retryinput:{token}"), ("Отмена", f"ui:cancel:{token}")]], back=None),
            )
            return True
        return False

    async def command(self, update: Update, command: str, raw: str) -> bool:
        from .render import event_keyboard, event_text

        snapshot = self.c.store.snapshot()
        s = snapshot.settings
        if command == "cancel":
            await self.cancel_input(update, self.dialog(update))
        elif command in ("start", "home"):
            await self.home(update, snapshot, starting=command == "start")
        elif command in ("help", "help_home"):
            await self.c.send(
                update,
                HELP,
                keyboard(
                    [
                        [("Как читать сигнал", "ui:terms"), ("Пример", "ui:sample_alert")],
                        [("Все команды", "ui:commands"), ("Диагностика", "ui:diagnostics:help")],
                    ]
                ),
            )
        elif command == "terms":
            await self.terms(update)
        elif command == "sample_alert":
            from .render import sample_alert_text

            await self.c.send(
                update,
                sample_alert_text(snapshot),
                keyboard([[("Как читать сигнал", "ui:terms:sample")], [("← Помощь", "ui:help")]], back=None),
            )
        elif command == "settings":
            await self.settings_panel(update, snapshot)
        elif command == "set" and not raw:
            await self.callback(update, ["parameters"])
        elif command == "profile" and not raw:
            await self.command(update, "profiles", "")
        elif command == "status":
            await self.status(update, snapshot)
        elif command == "event" and raw:
            try:
                event_id = str(uuid.UUID(raw.strip()))
            except ValueError as exc:
                raise ConfigError("Событие не найдено: некорректная ссылка") from exc
            event = self.c.history.get("event-head:" + event_id)
            if event is None:
                await self.c.send(
                    update, "Событие недоступно в текущем сроке хранения.", keyboard([], back="history")
                )
                return True
            now = (
                self.c.market.server_now()
                if isinstance(self.c.market, BybitRadar)
                else int(time.time() * 1000)
            )
            state = self.delivery_note(event_id)
            await self.c.send(
                update,
                event_text(event, now) + "\nТип: " + observation_kind(event) + "\nTelegram: " + state,
                event_keyboard(event),
            )
        elif command == "radar":
            await self.radar(update, snapshot)
        elif command == "watchlist":
            page = int(raw) // WATCHLIST_LIMIT if raw.isdecimal() else 0
            await self.watchlist(update, snapshot, page=page, offer=not raw)
        elif command == "setlist":
            keys = tuple(
                dict.fromkeys(
                    instrument_key(part, s.bybit_category) for part in re.split(r"[,\s]+", raw) if part
                )
            )
            if not keys:
                raise ConfigError("Укажите хотя бы один инструмент: /setlist spot/BTC,linear/ETH")
            if isinstance(self.c.market, BybitRadar):
                await self.c.market.validate_instruments(keys)
                self.c.market.watchlist.validate_change(s.instruments(), keys, self.c.market.instruments)
            if self.c.store.snapshot().revision != snapshot.revision:
                raise RevisionConflict("Список изменился. Повторите команду")
            token = self.remember_action(update, "setlist", snapshot, keys=keys)
            selected = " и ".join(f"{self.token(key)} · {short_market(key.split('/')[0])}" for key in keys)
            await self.c.send(
                update,
                f"Заменить ручной список?\n\nОстанутся только {selected}. Остальные ручные закрепления будут сняты. Автоотбор продолжится.",
                keyboard(
                    [[("Заменить", f"ui:setlistapply:{token}"), ("Отмена", f"ui:cancel:{token}")]], back=None
                ),
            )
        elif command in ("radar_top", "radar_custom"):
            await self.c.send(
                update,
                "Радар охватывает весь подходящий рынок. Инструменты из списка получают приоритет.",
                keyboard([[("Охват и список", "ui:radar")]]),
            )
        elif command in ("addcoin", "removecoin"):
            if command == "removecoin" and not s.instruments():
                await self.c.send(
                    update,
                    "Список пуст — удалять нечего.",
                    keyboard([[("Добавить монету", "ui:addcoin")]], back="radar"),
                )
            else:
                await self.prompt(update, "add" if command == "addcoin" else "remove")
        elif command == "clearlist":
            await self.callback(update, ["clear"])
        elif command == "profiles":
            await self.profiles(update, snapshot)
        elif command == "detectors":
            await self.detector_panel(update, snapshot, delivery=True, back=raw or "settings")
        elif command == "alerts" and raw in ("", "radar", "settings"):
            await self.alerts(update, snapshot, back=raw or "settings")
        elif command == "history":
            await self.history(update)
        elif command == "event" and not raw:
            await self.history(update, choose=True)
        elif command == "digest" and raw in ("", "now"):
            await self.digest_overview(update)
        elif command == "diagnostics":
            await self.diagnostic_panel(update, snapshot)
        elif command == "mutes":
            await self.mutes(
                update, int(raw) if raw.isdecimal() else 0, source=raw if raw == "watchlist" else "alerts"
            )
        elif command == "enrichment" and not raw:
            await self.enrichment(update, snapshot)
        elif command == "derivatives":
            if raw:
                await self.derivatives(update, instrument_key(raw, snapshot.settings.bybit_category))
            else:
                await self.prompt(update, "derivatives")
        else:
            return False
        return True

    async def callback(self, update: Update, parts: list[str]) -> None:
        action = parts[0] if parts else ""
        snapshot = self.c.store.snapshot()
        if action == "cancel":
            value = self.dialog(update)
            if len(parts) != 2 or parts[1] != value.get("token"):
                raise RevisionConflict("Кнопка ввода устарела. Откройте текущую панель заново")
            await self.cancel_input(update, value)
        elif action in ("radarhow", "scanmarkets", "radarfilters", "exclusions") and len(parts) == 1:
            await self.radar_filters(update, snapshot, action)
        elif (
            action in ("radarfilters", "scanmarkets", "exclusions")
            and len(parts) == 2
            and parts[1] in ("radarhow", "settings")
        ):
            await self.radar_filters(update, snapshot, ":".join(parts))
        elif action == "exclusions" and len(parts) in (2, 3) and parts[1].isascii() and parts[1].isdecimal():
            await self.radar_filters(update, snapshot, ":".join((action, *parts[2:])), int(parts[1]))
        elif action in ("scanmarket", "unexclude", "radarfloor"):
            if parts[-1] != str(snapshot.revision):
                raise RevisionConflict("Фильтры изменились. Откройте их заново")
            location = parts[-2] if parts[-2] in ("radarhow", "settings") else ""
            suffix = ":" + location if location else ""
            if action == "radarfloor" and len(parts) in (2, 3):
                await self.prompt(update, "setting", "liquidity_floor_24h", back="radarfilters" + suffix)
            elif action == "scanmarket" and len(parts) in (3, 4) and parts[1] in MARKET_CHOICES:
                markets = MARKET_CHOICES[parts[1]]
                self.c.change(scan_markets=markets)
                if markets == SCAN_MARKETS:
                    await self.radar_filters(update, self.c.store.snapshot(), "radarfilters" + suffix)
                else:
                    await self.c.send(
                        update,
                        f"✅ Выбран {short_market(markets[0])}\n\nРадар проверяет допущенные инструменты этого рынка.",
                        keyboard(
                            [
                                [
                                    (
                                        "Вернуть оба рынка",
                                        f"ui:scanmarket:both{suffix}:{self.c.store.snapshot().revision}",
                                    )
                                ]
                            ]
                        ),
                    )
            elif action == "unexclude" and len(parts) == 3 and parts[1].isascii() and parts[1].isdecimal():
                index = int(parts[1])
                keys = snapshot.settings.excluded_instruments
                if index >= len(keys):
                    raise ConfigError("Исключение больше не действует")
                category, symbol = keys[index].split("/", 1)
                self.c.change(excluded_instruments=keys[:index] + keys[index + 1 :])
                await self.c.send(
                    update,
                    f"✅ {symbol} · {short_market(category)}\n\nИсключение снято. Обычные фильтры продолжают действовать.",
                    keyboard([]),
                )
            else:
                raise ConfigError("Некорректная кнопка фильтров")
        elif action == "exclude" and (len(parts) == 1 or parts[1:] in (["radarhow"], ["settings"])):
            await self.prompt(update, "exclude", back=":".join(("exclusions", *parts[1:])))
        elif action == "excludeinput" and len(parts) == 2:
            value = self.dialog(update)
            if value.get("kind") != "exclude" or value.get("token") != parts[1]:
                raise RevisionConflict("Кнопка ввода устарела. Откройте исключения заново")
            await self.input(update, "spot/DAI")
        elif action == "watchlist" and len(parts) == 1:
            await self.watchlist(update, snapshot)
        elif action == "watchpin" and len(parts) == 1:
            await self.c.send(
                update,
                "📌 Закрепить монету\n\nВыберите рынок, затем отправьте тикер. Для двух рынков одного токена достаточно одного места.",
                keyboard(
                    [
                        [("Spot", "ui:watchpin:spot"), ("Perpetual", "ui:watchpin:linear")],
                        [("Отмена", "ui:watchlist")],
                    ],
                    back=None,
                ),
            )
        elif action == "watchpin" and len(parts) == 2 and parts[1] in SCAN_MARKETS:
            await self.prompt(update, "watchadd", selected=parts[1], back="watchlist")
        elif action == "watchinput" and len(parts) == 2:
            value = self.dialog(update)
            if value.get("kind") != "watchadd" or value.get("token") != parts[1]:
                raise RevisionConflict("Кнопка ввода устарела. Откройте закрепление заново")
            await self.input(update, "SOL")
        elif action == "watchremove" and len(parts) == 1:
            await self.watch_remove(update, snapshot)
        elif action == "watchsettings" and len(parts) == 1:
            await self.instruments(update, snapshot, source="watchlist")
        elif (
            action in ("watchdrop", "watchsecond", "watchfocus", "watchview", "watchremove")
            and len(parts) == 3
        ):
            keys = snapshot.settings.instruments()
            if (
                parts[2] != str(snapshot.revision)
                or not parts[1].isascii()
                or not parts[1].isdecimal()
                or int(parts[1]) >= len(keys)
            ):
                raise RevisionConflict("Закрепления изменились. Откройте список заново")
            index = int(parts[1])
            key = keys[index]
            if action == "watchfocus":
                await self.instrument(update, snapshot, key, back="watchlist")
            elif action == "watchview":
                await self.watchlist(update, snapshot, focus=key)
            elif action == "watchremove":
                await self.watch_remove(update, snapshot, key)
            elif action == "watchsecond":
                counterpart = self.other_market(snapshot, key)
                radar = self.c.market
                if counterpart is None or not isinstance(radar, BybitRadar):
                    raise ConfigError("Второй рынок недоступен")
                await radar.validate_instruments((counterpart,))
                after = self.replace_pins(snapshot, tuple(dict.fromkeys((*keys, counterpart))))
                await self.watch_added(update, snapshot, after, counterpart, origin=key)
            else:
                manual, _, _ = self.watchlist_parts(snapshot)
                after = self.replace_pins(snapshot, keys[:index] + keys[index + 1 :])
                remaining, _, _ = self.watchlist_parts(after)
                title = "✅ Закрепление снято"
                name = self.token(key)
                rows = []
                if len(manual) >= WATCHLIST_LIMIT > len(remaining):
                    body = title + "\n\nВ списке освободилось место для ручного закрепления."
                    rows.append([("Закрепить монету", "ui:watchpin")])
                else:
                    rest = (
                        f"{name} остаётся на другом рынке."
                        if name in remaining
                        else "Монета может вернуться по автоотбору."
                    )
                    body = f"{title}\n{name} · {short_market(key.split('/')[0])}\n\n{rest}"
                await self.c.send(update, body, keyboard(rows))
        elif action == "watchpromote" and len(parts) == 2:
            wanted = self.promotions.pop(parts[1], None)
            manual, automatic, _ = self.watchlist_parts(snapshot)
            if wanted is None or wanted[0] != snapshot.revision:
                raise RevisionConflict("Состав списка изменился. Откройте его заново")
            key = wanted[1]
            name = self.token(key)
            radar = self.c.market
            if not isinstance(radar, BybitRadar) or key not in automatic.get(name, []):
                raise RevisionConflict("Монета вышла из автоотбора. Обновите список")
            await radar.validate_instruments((key,))
            after = self.replace_pins(snapshot, (*snapshot.settings.instruments(), key))
            manual, automatic, _ = self.watchlist_parts(after)
            await self.c.send(
                update,
                f"📌 {name} · {short_market(key.split('/')[0])} закреплён\n\n• Вручную — {len(manual)}\n"
                f"• Автоматически — {len(automatic)}\n• Всего — {len(manual) + len(automatic)} из {WATCHLIST_LIMIT}\n\n"
                "Места остальных монет сохранены.",
                keyboard([]),
            )
        elif action == "setlistapply" and len(parts) == 2:
            value = self.dialog(update)
            if (
                value.get("kind") != "setlist"
                or value.get("token") != parts[1]
                or value.get("revision") != snapshot.revision
                or time.time() - value.get("at", 0) > 900
            ):
                raise RevisionConflict("Подтверждение устарело. Повторите команду")
            keys = tuple(value["keys"])
            if isinstance(self.c.market, BybitRadar):
                await self.c.market.validate_instruments(keys)
            if self.dialog(update).get("token") != parts[1]:
                raise RevisionConflict("Подтверждение закрыто. Повторите команду")
            after = self.replace_pins(snapshot, keys)
            self.cancel(update)
            await self.watchlist(update, after, result="replace")
        elif action in ("digest", "digestnow", "digestoff") and len(parts) == 1:
            await self.digest_overview(update, "off" if action == "digestoff" else "")
        elif action == "digestrefresh" and len(parts) == 2:
            await self.digest_overview(update, "refresh", parts[1])
        elif action == "digestschedule" and len(parts) <= 3:
            if parts[1:] == ["settings"]:
                await self.digest_schedule(update, mode="settings")
            else:
                await self.digest_schedule(update, *parts[1:])
        elif action == "digestinterval" and len(parts) <= 3:
            await self.prompt(
                update, "field", "digest_interval_min", back=":".join(("digestschedule", *parts[1:]))
            )
        elif action == "digestswitch" and len(parts) == 2 and parts[1] in ("on", "off"):
            await self.c.command(update, "digest", parts[1])
        elif action == "digeststats" and len(parts) in (2, 3):
            await self.digest_details(update, *parts[1:])
        elif action == "digestmarket" and len(parts) in (3, 4) and parts[2] in ("1", "2"):
            await self.digest_market_page(update, parts[1], int(parts[2]), *parts[3:])
        elif action == "digestview" and len(parts) in (2, 3):
            token = parts[1]
            saved = self.saved_digest(token)
            if saved is None:
                await self.digest_overview(update)
            else:
                await self.digest_card(update, saved, *parts[1:])
        elif action == "digestinput" and len(parts) == 2:
            value = self.dialog(update)
            if value.get("field") != "digest_interval_min" or value.get("token") != parts[1]:
                raise RevisionConflict("Кнопка ввода устарела. Откройте текущую панель заново")
            await self.input(update, "120")
        elif action == "home":
            self.cancel(update)
            await self.c.command(update, "home")
        elif action == "instruments" and len(parts) == 1:
            await self.instruments(update, snapshot)
        elif action == "coin" and len(parts) == 4:
            index_text, revision, origin = parts[1:]
            keys = self.configurable_instruments(snapshot)
            if (
                revision != str(snapshot.revision)
                or not index_text.isascii()
                or not index_text.isdecimal()
                or int(index_text) >= len(keys)
            ):
                raise RevisionConflict("Настройки монет изменились. Откройте список заново")
            await self.instrument(
                update,
                snapshot,
                keys[int(index_text)],
                back="watchsettings" if origin == "watchlist" else "instruments",
            )
        elif action == "instrument" and len(parts) == 2:
            await self.instrument(update, snapshot, parts[1])
        elif action == "instedit" and len(parts) in (4, 5):
            await self.instrument_edit(update, snapshot, parts[1:])
        elif action == "parameters":
            await self.c.send(
                update,
                "🎚 Пороги и окна расчёта\n\nВыберите группу параметров. Для цены можно задать порог по каждому интервалу или сразу для всех четырёх.",
                keyboard(
                    [
                        [("Цена", "ui:parameter_group:price"), ("Оборот", "ui:parameter_group:turnover")],
                        [
                            ("Пробой", "ui:parameter_group:breakout"),
                            ("Диапазон", "ui:parameter_group:volatility"),
                        ],
                        [("Общие", "ui:parameter_group:common"), ("Все значения", "ui:parameter_group:all")],
                        [("← Настройки", "ui:settings")],
                    ],
                    back=None,
                ),
            )
        elif action == "detector_activity" and (len(parts) == 1 or parts[1:] == ["detectors"]):
            await self.detector_panel(
                update, snapshot, delivery=False, back=parts[1] if len(parts) == 2 else "settings"
            )
        elif action == "active" and len(parts) in (4, 5):
            detector, selection, revision = parts[1:4]
            if detector not in FAMILIES or selection not in ("on", "off"):
                raise ConfigError("Некорректный выбор детектора")
            if revision != str(snapshot.revision):
                raise RevisionConflict("Панель устарела. Откройте расчёты детекторов заново")
            enabled_set = set(snapshot.settings.active_detectors)
            enabled_set.add(detector) if selection == "on" else enabled_set.discard(detector)
            settings = snapshot.settings.changed(
                active_detectors=tuple(f for f in FAMILIES if f in enabled_set)
            )
            after = self.c.store.update(snapshot.revision, settings)
            await self.detector_result(
                update,
                after,
                detector,
                selection == "on",
                delivery=False,
                back=parts[4] if parts[4:] == ["detectors"] else "settings",
            )
        elif action == "composite":
            await self.composite_panel(update, snapshot)
        elif action == "parameter_group" and len(parts) == 2:
            await self.parameter_panel(update, snapshot, parts[1])
        elif action == "card":
            s = snapshot.settings
            await self.c.send(
                update,
                f"⚙️ Карточка и ввод\n\n• Рынок по умолчанию — {short_market(s.bybit_category)}\n"
                f"• Интервал примера — {s.signal_timeframe}\n\n"
                "Этот рынок используется при вводе без префикса. Охват радара не изменится.",
                keyboard(
                    [
                        [
                            (
                                ("✓ " if s.bybit_category == kind else "") + short_market(kind),
                                f"ui:cardset:bybit_category:{kind}:{snapshot.revision}",
                            )
                            for kind in SCAN_MARKETS
                        ],
                        [
                            (
                                ("✓ " if s.signal_timeframe == tf else "") + tf,
                                f"ui:cardset:signal_timeframe:{tf}:{snapshot.revision}",
                            )
                            for tf in TIMEFRAMES
                        ],
                    ],
                    back="settings",
                ),
            )
        elif action == "cardset" and len(parts) == 4:
            field, item, revision = parts[1:]
            if field not in ("bybit_category", "signal_timeframe") or revision != str(snapshot.revision):
                raise RevisionConflict("Панель устарела. Откройте настройки ввода заново")
            if getattr(snapshot.settings, field) == item:
                await self.c.send(
                    update,
                    "✓ Уже выбрано\n\nДействующие настройки остались прежними.",
                    keyboard([], back="card"),
                )
                return
            if field == "bybit_category":
                pins = snapshot.settings.instruments()
                self.c.change(
                    bybit_category=item,
                    watchlist=pins,
                    custom_pairs=tuple(key.split("/")[1] for key in pins if key.startswith(item + "/")),
                )
            else:
                self.c.change(signal_timeframe=item)
            if field == "signal_timeframe":
                text = f"✅ Интервал примера — {item}\n\nИнтервалы сканирования сохранены."
            else:
                example = (
                    "Для Spot введите spot/SOL." if item == "linear" else "Для Perpetual введите linear/SOL."
                )
                text = f"✅ Для ввода выбран {short_market(item)}\n\nSOL без префикса означает SOLUSDT на {short_market(item)}. {example}"
            await self.c.send(update, text, keyboard([]))
        elif action == "enrichset" and len(parts) == 3 and parts[1] in ("on", "off"):
            if parts[2] != str(snapshot.revision):
                raise RevisionConflict("Настройки фьючерсов изменились. Откройте их заново")
            self.c.change(enrichment_enabled=parts[1] == "on")
            await self.enrichment(update, self.c.store.snapshot())
        elif action == "derivativeinput" and len(parts) == 1:
            await self.prompt(update, "derivatives")
        elif action == "derivativepin" and len(parts) == 3 and parts[1].isascii() and parts[1].isdecimal():
            keys = snapshot.settings.instruments()
            if parts[2] != str(snapshot.revision) or int(parts[1]) >= len(keys):
                raise RevisionConflict("Список изменился. Откройте панель фьючерсов заново")
            await self.derivatives(update, keys[int(parts[1])])
        elif action == "panelinput" and len(parts) in (2, 3):
            value = self.dialog(update)
            if value.get("token") != parts[1]:
                raise RevisionConflict("Кнопка ввода устарела. Откройте параметр заново")
            if value.get("kind") == "instrument_parameter":
                entered = (
                    "по умолчанию"
                    if parts[2:] == ["default"]
                    else "2,5"
                    if value["field"] == "price"
                    else "4"
                )
            elif value.get("kind") == "derivatives":
                entered = "spot/SOL"
            elif value.get("field") in PARAMETER_EDITOR:
                entered = PARAMETER_EDITOR[value["field"]][3]
            else:
                raise ConfigError("Неизвестный параметр ввода")
            await self.input(update, entered)
        elif action == "retryinput" and len(parts) == 2:
            value = self.dialog(update)
            if (
                value.get("token") != parts[1]
                or value.get("revision") != snapshot.revision
                or time.time() - value.get("at", 0) > 900
            ):
                raise RevisionConflict("Открытый ввод уже устарел")
            await self.prompt(
                update,
                value["kind"],
                value.get("field", ""),
                value.get("instrument", value.get("market", "")),
                back=value.get("back", ""),
            )
        elif action == "field" and len(parts) == 2 and parts[1] in FIELDS:
            await self.prompt(update, "field", parts[1])
        elif action == "input":
            value = self.dialog(update)
            if (
                len(parts) != 4
                or parts[1] not in ("add", "remove")
                or parts[2] not in ("spot", "linear")
                or parts[1] != value.get("kind")
                or parts[3] != value.get("token")
                or value.get("revision") != snapshot.revision
            ):
                raise RevisionConflict("Кнопка ввода устарела. Откройте действие заново")
            await self.prompt(update, parts[1], selected=parts[2])
        elif action == "profile" and len(parts) == 2 and parts[1] in ("normal", "conservative", "sensitive"):
            await self.profile_preview(update, snapshot, parts[1])
        elif action in ("apply", "restore"):
            revision = parts[-1] if len(parts) > 1 else ""
            if not revision.isdecimal() or int(revision) != snapshot.revision:
                raise RevisionConflict("Панель устарела. Откройте профили заново")
            if action == "apply" and len(parts) == 3:
                settings = snapshot.settings.with_profile(parts[1])
                self.remember_custom()
            elif action == "restore" and len(parts) == 2:
                saved = self.c.store.get_runtime(CUSTOM)
                if not saved:
                    await self.c.send(
                        update,
                        "Сохранённых своих порогов пока нет. Они сохраняются перед применением профиля.",
                        keyboard([], back="profiles"),
                    )
                    return
                settings = snapshot.settings.changed(
                    profile="custom", detector_parameters=tuple(saved.items())
                )
            else:
                raise ConfigError("Некорректное действие профиля")
            after = self.c.store.update(snapshot.revision, settings)
            self.c.store.put_runtime("last_poll_ts", 0)
            await self.profile_result(update, after, action == "restore")
        elif action == "history":
            await self.history(update, ":".join(parts[1:]))
        elif action == "historyinfo" and len(parts) in (1, 2):
            await self.c.send(
                update,
                "🗂 Что есть в истории\n\nЗдесь видны недавние сигналы, в том числе без уведомлений. "
                "Давность считается от закрытия свечи.\n\nСтарые записи удаляются автоматически. "
                "Доступный период зависит от сохранённых данных.",
                keyboard([], back="returnhistory:" + parts[1] if len(parts) == 2 else "history"),
            )
        elif action == "returnhistory" and len(parts) == 2:
            history_panel = self.history_context(parts[1])
            if history_panel:
                await self.history(update, history_panel["cursor"], choose=history_panel.get("choose", False))
            else:
                await self.history_expired(update)
        elif action == "open" and len(parts) == 3:
            await self.show_event(update, parts[1], parts[2])
        elif action == "alertcard" and len(parts) == 3:
            await self.alert_action(update, parts[1], parts[2])
        elif action == "alertback" and len(parts) == 2:
            await self.close_alert_card(update)
        elif action == "am" and len(parts) == 4 and parts[2] and parts[3].isascii() and parts[3].isdecimal():
            mute_action = {"1": "mute1h", "24": "mute24h"}.get(parts[1])
            if mute_action:
                await self.alert_action(update, mute_action, parts[2], int(parts[3]))
        elif action == "amu" and len(parts) in (3, 4) and parts[2].isascii() and parts[2].isdecimal():
            await self.clear_alert_mute(update, parts[1], int(parts[2]), compact=parts[3:] == ["short"])
        elif action in ("eventmore", "eventmute") and len(parts) in (2, 3):
            await self.alert_action(
                update,
                "more" if action == "eventmore" else "mute",
                parts[1],
                history_token=parts[2] if len(parts) == 3 else "",
                legacy=True,
            )
        elif action == "listpage" and len(parts) == 2 and parts[1].isdecimal():
            await self.command(update, "watchlist", parts[1])
        elif action == "mutespage" and len(parts) in (2, 3) and parts[1].isascii() and parts[1].isdecimal():
            await self.mutes(update, int(parts[1]), source=parts[2] if len(parts) == 3 else "alerts")
        elif action == "clear":
            if len(parts) == 1 and snapshot.settings.instruments():
                names = ", ".join(dict.fromkeys(self.token(key) for key in snapshot.settings.instruments()))
                await self.c.send(
                    update,
                    f"Снять все закрепления?\n\nРучной приоритет будет снят: {names}. Автоотбор продолжит работать.",
                    keyboard(
                        [
                            [("Снять все", f"ui:clear:{snapshot.revision}"), ("Отмена", "ui:watchlist")],
                        ],
                        back=None,
                    ),
                )
            elif len(parts) == 1 or (len(parts) == 2 and parts[1] == str(snapshot.revision)):
                after = self.replace_pins(snapshot, ()) if snapshot.settings.instruments() else snapshot
                await self.watchlist(update, after, result="clear")
            else:
                raise RevisionConflict("Список изменился. Откройте очистку заново")
        elif action == "alerts" and len(parts) == 2 and parts[1] in ("on", "off"):
            await self.c.command(update, "alerts", parts[1])
        elif action == "alerts" and (
            parts[1:] == ["resume"]
            or parts[1:] == ["on", "settings"]
            and not self.is_legacy_alert_enable(update)
        ):
            if self.c.store.enabled() and self.c.history.get("target:telegram", {}).get("state") == "BLOCKED":
                self.c.delivery.resume()
            await self.alerts(update, snapshot)
        elif (
            action == "alerts"
            and len(parts) == 3
            and parts[1] in ("on", "off")
            and parts[2] in ("settings", "radar")
        ):
            alerts_enabled = parts[1] == "on"
            alerts_changed = self.c.store.enabled() != alerts_enabled
            self.c.store.set_enabled(alerts_enabled)
            if alerts_enabled and alerts_changed:
                self.c.delivery.resume()
            await self.alerts(update, snapshot, back=parts[2])
        elif action == "alerts" and parts[1:] == ["radar"]:
            await self.command(update, "alerts", "radar")
        elif action == "mutes" and len(parts) == 2 and parts[1] in ("watchlist", "alerts"):
            await self.mutes(update, source=parts[1])
        elif action == "detectors" and len(parts) == 2 and parts[1] in ("alerts", "detector_activity"):
            await self.detector_panel(update, snapshot, delivery=True, back=parts[1])
        elif action == "mutedrop" and len(parts) == 2:
            target = self.mute_controls.pop(parts[1], None)
            if target is None:
                raise RevisionConflict("Страница заглушений изменилась. Откройте её заново")
            key, stamp = target
            current = self.c.store.mute_until(key)
            if current <= time.time():
                await self.clear_alert_mute(update, key, int(stamp))
                return
            if current != stamp:
                raise RevisionConflict("Срок заглушения изменился. Откройте действующее заглушение")
            now = time.time()
            before = self.active_mutes(now)
            self.c.store.mute(key, 0)
            other_mutes = self.active_mutes(now)
            if not other_mutes:
                await self.mutes(update)
            else:
                name, kind = self.token(key), short_market(key.split("/")[0])
                notes = "Настройки остальных пар сохранены."
                rows = []
                if len(before) == 2 and len(other_mutes) == 1:
                    item, until = other_mutes[0]
                    other = f"{self.token(item)} · {short_market(item.split('/')[0])}"
                    body = f"🔔 {name} · {kind} снова активен\n\nЗаглушение {other} осталось в силе."
                    rows = [[(f"Снять для {self.token(item)}", self.remember_mute(item, until))]]
                else:
                    body = f"🔔 Заглушение снято\n\n{key.split('/')[1]} · {kind}\n\n{notes}"
                await self.c.send(update, body, keyboard(rows))
        elif action == "muteall" and len(parts) == 2 and parts[1] in ("watchlist", "alerts"):
            token = self.remember_action(
                update, "muteall", snapshot, source=parts[1], entries=self.active_mutes(time.time())
            )
            await self.c.send(
                update,
                "Снять все заглушения?\n\nОбщие правила алертов останутся прежними.",
                keyboard(
                    [[("Снять все", f"ui:muteapply:{token}"), ("Отмена", f"ui:cancel:{token}")]], back=None
                ),
            )
        elif action == "muteapply" and len(parts) == 2:
            value = self.dialog(update)
            now = time.time()
            current_mutes = self.active_mutes(now)
            previous = {tuple(pair) for pair in value.get("entries", [])}
            if (
                value.get("kind") != "muteall"
                or value.get("token") != parts[1]
                or now - value.get("at", 0) > 900
                or not set(current_mutes) <= previous
            ):
                raise RevisionConflict("Заглушения изменились. Запросите снятие заново")
            with self.c.store.db:
                self.c.store.db.execute("DELETE FROM mutes WHERE mute_until>?", (now,))
            self.cancel(update)
            await self.mutes(update)
        elif action == "unmute" and len(parts) == 2:
            await self.c.command(update, "unmute", parts[1])
        elif action == "eventfile" and len(parts) == 2:
            try:
                event_id = str(uuid.UUID(parts[1]))
            except ValueError as exc:
                raise ConfigError("Некорректная ссылка на событие") from exc
            event = self.c.history.get("event-head:" + event_id)
            if event is None:
                await self.c.send(
                    update, "Подробности события уже недоступны в текущем сроке хранения.", keyboard([])
                )
            else:
                await self.document(update, event, "event-" + event_id + ".json")
                event_clock = utc_clock(event["market_observation_ms"])
                venue = short_market(event["market_type"])
                await self.c.send(
                    update,
                    f"📎 Сигнал {event['symbol']}\nКарточка сигнала · JSON\n\n• Рынок — {venue}\n"
                    f"• Свеча {event['timeframe']} · {event_clock}\n\nФайл содержит показатели на момент сигнала.",
                    keyboard([[("← К карточке", f"ui:alertcard:more:{event_id}")]], back=None),
                )
        elif action == "statusrefresh" and len(parts) in (1, 2):
            await self.status(update, snapshot, refresh=True, recovery=parts[1:] == ["recovery"])
        elif action == "diagnostics" and len(parts) == 2 and parts[1] in ("help", "status"):
            await self.diagnostic_panel(update, snapshot, source=parts[1])
        elif action == "diag" and len(parts) in (2, 3):
            await self.diagnostic_detail(update, parts[1], parts[2] if len(parts) == 3 else "help")
        elif action == "active":
            raise ConfigError("Некорректная кнопка расчётов детектора")
        elif action == "commands" and len(parts) == 1:
            await self.c.send(
                update,
                "☰ Команды CryptoWatcher\n\n/start — открыть меню\n/help — помощь\n/status — состояние радара\n"
                "/watchlist — мой список\n/history — история\n/digest now — сводка сейчас\n/settings — настройки\n"
                "/cancel — отменить ввод\n\nВыберите раздел для примеров.",
                keyboard(
                    [
                        [("Список", "ui:commands:list"), ("Алерты", "ui:commands:alerts")],
                        [("Настройки", "ui:commands:settings"), ("Данные", "ui:commands:data")],
                    ]
                ),
            )
        elif action == "commands" and len(parts) == 2 and parts[1] in COMMAND_HELP:
            await self.c.send(
                update, COMMAND_HELP[parts[1]], keyboard([[("← Команды", "ui:commands")]], back=None)
            )
        elif action == "terms" and len(parts) == 2:
            origin = parts[1]
            if origin == "sample":
                back = "sample_alert"
            elif re.fullmatch(r"[0-9a-f-]{36}", origin):
                back = "alertcard:more:" + origin
            else:
                back = "help"
            await self.terms(update, back)
        elif action == "futureterms" and len(parts) in (1, 2):
            origin = parts[1] if len(parts) == 2 else "terms"
            back = (
                "alertcard:futures:" + origin
                if re.fullmatch(r"[0-9a-f-]{36}", origin)
                else origin
                if origin == "enrichment"
                else "terms"
            )
            await self.c.send(update, FUTURES_TERMS, keyboard([], back=back))
        elif action == "deliveryterms" and len(parts) in (1, 2):
            origin = parts[1] if len(parts) == 2 else ""
            if re.fullmatch(r"[0-9a-f-]{36}", origin):
                back = "alertcard:delivery:" + origin
            elif origin in ("help", "status"):
                back = f"diag:delivery:{origin}"
            else:
                back = "terms"
            await self.c.send(update, DELIVERY_TERMS, keyboard([], back=back))
        elif action == "freshnessterms" and len(parts) == 1:
            await self.c.send(update, FRESHNESS_TERMS, keyboard([], back="terms"))
        elif action == "formulas":
            await self.c.send(update, FORMULA_TERMS, keyboard([[("Пороги", "ui:parameters")]], back="terms"))
        elif len(parts) == 1 and action in {
            "settings",
            "radar",
            "watchlist",
            "profiles",
            "detectors",
            "alerts",
            "mutes",
            "history",
            "digest",
            "diagnostics",
            "help",
            "terms",
            "sample_alert",
            "addcoin",
            "removecoin",
            "radar_top",
            "radar_custom",
            "enrichment",
            "derivatives",
            "status",
        }:
            self.cancel(update)
            await self.c.command(update, action)
        else:
            raise ConfigError("Панель устарела. Откройте главное меню")
