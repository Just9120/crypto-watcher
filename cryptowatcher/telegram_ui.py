"""Owner control deck: navigation is read-only, mutations are explicit and revision-safe."""

from __future__ import annotations

import asyncio
import io
import json
import re
import time
import uuid
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from telegram import InlineKeyboardMarkup, Update
from telegram.error import BadRequest

from .config import MAJOR_INSTRUMENTS, TIMEFRAMES, ConfigError, InstrumentProfile, instrument_key
from .detector_config import FAMILIES, PARAMETERS, effective_parameters
from .diagnostics import snapshot as diagnostic_snapshot
from .ingestion import BybitRadar
from .storage import RevisionConflict, Snapshot, read_snapshot
from .telegram_views import (
    DIRECTION,
    FAMILY,
    FIELDS,
    HELP,
    PROFILE,
    TERMS_SHORT,
    amount,
    diagnostic_section,
    diagnostic_summary,
    keyboard,
    market,
    observation_kind,
    parameters_text,
    profile_text,
    short_market,
    source_summary,
    utc_clock,
    when,
)
from .watchlist import WATCHLIST_LIMIT

if TYPE_CHECKING:
    from .bot import Controller

INPUT = "ui:v2:input_by_chat"
CUSTOM = "ui:v1:custom_parameters"
PAGE_SIZE = 4
INSTRUMENT_FIELDS = {
    "price": ("price_move_min", "Порог цены"),
    "turnover": ("turnover_spike_min", "Порог оборота"),
}


class ControlDeck:
    def __init__(self, controller: Controller) -> None:
        self.c = controller
        self.history_contexts: dict[str, dict[str, Any]] = {}
        self.digest_contexts: dict[str, dict[str, Any]] = {}

    @staticmethod
    def input_back(value: dict[str, Any]) -> str:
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
        from .render import event_keyboard, event_text

        try:
            event_id = str(uuid.UUID(event_id))
        except ValueError as exc:
            raise ConfigError("Некорректная ссылка на событие") from exc
        context = self.history_contexts.get(token, {})
        valid = event_id in context.get("event_ids", []) and time.time() - context.get("at", 0) < 900
        nav = token if valid else None
        event = self.c.history.get("event-head:" + event_id)
        if event is None:
            await self.c.send(
                update,
                "Подробности события уже недоступны в текущем сроке хранения.",
                keyboard([], back="returnhistory:" + token if valid else "history"),
            )
            return
        body = (
            event_text(event, int(time.time() * 1000))
            + "\nТип: "
            + observation_kind(event)
            + "\nTelegram: "
            + self.delivery_note(event_id)
        )
        await self.c.send(update, body, event_keyboard(event, history_token=nav))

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
            await self.c.send(update, "Подробности события уже недоступны.", keyboard([], back="history"))
            return

        category, symbol = event["market_type"], event["symbol"]
        instrument = instrument_key(f"{category}/{symbol}")

        def callback(name: str) -> str:
            return f"ui:alertcard:{name}:{event_id}"

        back = f"alertcard:more:{event_id}"
        now = int(time.time())
        label = f"{symbol} · {short_market(category)}"
        if action == "more":
            await self.c.send(
                update,
                alert_detail_text(event),
                alert_details_keyboard(
                    event,
                    "ui:returnhistory:" + history_token if history_token else "",
                    legacy=legacy,
                ),
            )
        elif action in ("pin", "second"):
            await self.pin_alert(update, event_id, instrument, second=action == "second")
        elif action == "mute":
            await self.c.send(
                update,
                f"🔕 {label}\n\nВыберите срок заглушения. Другие инструменты и дайджест останутся без изменений.",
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
            days = until // 86400 - now // 86400
            day = "сегодня" if days == 0 else "завтра"
            deadline = f"{utc_clock(until * 1000)} {day}" if days <= 1 else when(until * 1000)
            unmute = f"ui:amu:{instrument}:{until}"
            control = (
                ("Снять заглушение", unmute)
                if len(unmute.encode()) <= 64
                else ("Заглушённые монеты", "ui:mutes")
            )
            await self.c.send(
                update,
                f"🔕 {label}\n\nАлерты выключены до {deadline}.",
                keyboard(
                    [[control], [("← В меню", "ui:home")]],
                    back=None,
                ),
            )
        elif action == "delivery":
            await self.c.send(update, "Доставка · " + self.delivery_note(event_id), keyboard([], back=back))
        elif action in ("futures", "futuresnow"):
            context = event.get("enrichment") or {"state": "UNAVAILABLE"}
            clock = event["available_at_ms"]
            title = "Данные на момент сигнала"
            rows = [[("Текущие данные", callback("futuresnow")), ("Термины", "ui:terms")]]
            if action == "futuresnow":
                radar = self.c.market
                clock = radar.server_now() if isinstance(radar, BybitRadar) else 0
                context = (
                    self.c.enrichment_context(instrument, clock) if clock > 0 else {"state": "UNAVAILABLE"}
                )
                title = f"Последние данные · {utc_clock(clock)}" if clock > 0 else "Ожидаем время биржи"
                rows = [[("Данные сигнала", callback("futures"))]]
            if spot_without_perpetual(category, context):
                text = "Не удалось однозначно определить контракт для этой пары. Расчёты Spot продолжаются."
                rows = [[("Как это работает", "ui:terms")]]
            else:
                text = enrichment_text(context, clock)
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
                + "\n\n30m и 1h дают контекст без отдельных алертов.",
                keyboard([], back=back),
            )

    async def clear_alert_mute(self, update: Update, instrument: str, stamp: int) -> None:
        if instrument_key(instrument) != instrument:
            raise ConfigError("Некорректная ссылка на инструмент")
        deadline = self.c.store.mute_until(instrument)
        if deadline > time.time():
            if int(deadline) != stamp:
                raise RevisionConflict("Срок заглушения изменился. Откройте действующее заглушение")
            self.c.store.mute(instrument, 0)
        category, symbol = instrument.split("/", 1)
        await self.c.send(
            update,
            f"🔔 {symbol} · {short_market(category)}\n\nЗаглушение снято. Действуют общие правила алертов.",
            keyboard([[("← В меню", "ui:home")]], back=None),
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

    async def pin_alert(self, update: Update, event_id: str, original: str, *, second: bool) -> None:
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
            snapshot = self.c.store.update(
                snapshot.revision,
                snapshot.settings.changed(
                    watchlist=selected,
                    custom_pairs=tuple(
                        key.split("/")[1]
                        for key in selected
                        if key.startswith(snapshot.settings.bybit_category + "/")
                    ),
                ),
            )
            self.c.store.put_runtime("last_poll_ts", 0)
        _, groups = self.watchlist_groups(snapshot)
        size = f"{len(groups)} из {WATCHLIST_LIMIT}"
        rows = []
        if counterpart in snapshot.settings.instruments():
            text = (
                f"📌 {token} закреплён на двух рынках\n\n• Spot и Perpetual\n• Мой список — {size}"
                "\n\nДля каждого рынка действуют свои настройки."
            )
            if repeated:
                text += "\nСписок не изменился."
            spot, linear = (original, counterpart) if category == "spot" else (counterpart, original)
            rows.append(
                [
                    (f"{token} · Spot", "ui:instrument:" + spot),
                    (f"{token} · Perpetual", "ui:instrument:" + linear),
                ]
            )
            rows.append([("Мой список", "ui:watchlist")])
        else:
            label = "Spot" if category == "spot" else "Perpetual"
            other_label = "Spot" if other == "spot" else "Perpetual"
            text = (
                f"📌 {token} уже закреплён\n{label} · {size}\n\nСписок не изменился."
                if repeated
                else f"✅ {token} закреплён\n\n• Рынок — {label}\n• Мой список — {size}"
            )
            if was_automatic:
                text += "\n\nАвтоотбор заменён ручным приоритетом."
            if counterpart is not None:
                if not repeated:
                    text += f"\n\nМожно добавить {other_label} на то же место."
                rows.append([(f"＋ Добавить {other_label}", f"ui:alertcard:second:{event_id}")])
            rows.append(
                [(f"Настроить {token}", "ui:instrument:" + instrument), ("Мой список", "ui:watchlist")]
            )
        await self.c.send(update, text, keyboard(rows, back=f"alertcard:more:{event_id}"))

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

    async def cancel_input(self, update: Update, value: dict[str, Any]) -> None:
        self.cancel(update)
        if value:
            await self.c.send(
                update, "Ввод отменён. Настройки сохранены.", keyboard([], back=self.input_back(value))
            )
        else:
            await self.c.send(update, "Нет открытого ввода.", keyboard([]))

    def remember_custom(self) -> None:
        s = self.c.store.snapshot().settings
        if s.profile == "custom":
            self.c.store.put_runtime(CUSTOM, effective_parameters(s))

    def delivery_note(self, event_id: str) -> str:
        decision = self.c.history.get("decision:telegram:" + event_id, {})
        receipt = (
            self.c.history.get("outbox:telegram:" + decision["delivery_id"], {})
            if decision.get("delivery_id")
            else {}
        )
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

    async def digest_overview(self, update: Update) -> None:
        from .digest import overview

        now = self.c.market.server_now() if hasattr(self.c.market, "server_now") else int(time.time() * 1000)
        if now > 0:
            snapshot = self.c.digest.current_snapshot(now)
            token = uuid.uuid4().hex[:12]
            if len(self.digest_contexts) >= 16:
                self.digest_contexts.pop(next(iter(self.digest_contexts)))
            self.digest_contexts[token] = snapshot
            rows = [[("Подробности", "ui:digeststats:" + token), ("Обновить", "ui:digestnow")]]
            body = overview(snapshot)
        else:
            rows = [[("Обновить", "ui:digestnow")]]
            body = "📋 Дайджест\nОжидаем время биржи."
        await self.c.send(
            update,
            body,
            keyboard(rows + [[("⚙️ Расписание", "ui:digestschedule")], [("← В меню", "ui:home")]], back=None),
        )

    async def digest_schedule(self, update: Update) -> None:
        from .digest import duration, period_label

        enabled = self.c.digest.preference()["enabled"]
        interval = self.c.store.snapshot().settings.digest_interval_min
        unknown = self.c.digest.history.get("digest-ack:last-unknown")
        if enabled:
            body = (
                f"🔔 Дайджест включён\n\n• Интервал — {duration(interval)}\n"
                "• Отправка по границам интервалов UTC\n\nЗаглушения и мгновенные алерты не меняют расписание."
            )
            toggle = ("Отключить подписку", "ui:digestswitch:off")
        else:
            body = "🔕 Дайджест выключен\n\nСводка доступна по запросу. Мгновенные алерты не изменились."
            toggle = ("Включить подписку", "ui:digestswitch:on")
        if unknown:
            period = (
                period_label(unknown) if {"start_ms", "end_ms"} <= unknown.keys() else when(unknown["at_ms"])
            )
            body += f"\n\n⚠️ Доставка не подтверждена · {period}. Повтор за этот интервал не запланирован."
        rows = [[("Изменить интервал", "ui:field:digest_interval_min")], [toggle]]
        if not enabled:
            rows.reverse()
            rows.append([("Открыть сводку", "ui:digest")])
        await self.c.send(update, body, keyboard(rows, back="digest"))

    async def digest_details(self, update: Update, token: str) -> None:
        from .digest import period_label

        if token in self.digest_contexts:
            snapshot = self.digest_contexts[token]
            back = "digestview:" + token
        elif re.fullmatch(r"[0-9a-f-]{36}", token):
            receipt = self.c.digest.history.get("digest-outbox:" + token, {})
            snapshot = receipt.get("card") or receipt.get("snapshot")
            back = "digestview:" + token
        else:
            snapshot = None
            back = "digest"
        if snapshot is None:
            await self.c.send(update, "Подробности этой сводки уже недоступны.", keyboard([], back="digest"))
            return
        lines = [f"📊 Активность · {period_label(snapshot)}", "", "🔥 Чаще всего в сводке"]
        lines.extend(
            f"• {row['instrument'].split('/')[1].removesuffix('USDT')} · "
            f"{'Spot' if row['instrument'].startswith('spot/') else 'Perpetual'} — {row['events']}"
            for row in snapshot.get("most_active_instruments", [])
        )
        totals = {row["market"]: row["movements"] for row in snapshot.get("market_totals", [])}
        for category in ("spot", "linear"):
            count = f" · движений: {totals.get(category, 0)}" if "market_totals" in snapshot else ""
            lines.extend(["", market(category) + count])
            lines.extend(
                f"• {FAMILY[row['detector']]} — {row['events']}"
                for row in snapshot["groups"]
                if row["market"] == category
            )
        lines.extend(
            ["", "В одном движении могут сработать несколько детекторов. В общем итоге оно учтено один раз."]
        )
        await self.c.send(
            update, "\n".join(lines), keyboard([[("⭐ Мой список", "ui:watchlist")]], back=back)
        )

    async def instrument(self, update: Update, snapshot: Snapshot, instrument: str) -> None:
        if not snapshot.settings.can_configure_instrument(instrument):
            raise ConfigError("Выберите основной или закреплённый инструмент")
        category, symbol = instrument.split("/")
        parameters = effective_parameters(snapshot.settings, instrument)
        alerts = snapshot.settings.instrument_timeframes(instrument)
        subscriptions = "ожидают данных"
        if isinstance(self.c.market, BybitRadar) and self.c.market.streams:
            active = [tf for tf in TIMEFRAMES if f"{instrument}/{tf}" in self.c.market.streams]
            subscriptions = ", ".join(active) or "нет активных"
        prices = " · ".join(f"{tf} {amount(parameters['price_' + tf])}%" for tf in TIMEFRAMES)
        text = (
            f"{symbol} · {market(category)}\n"
            f"Алерты · {', '.join(alerts) or 'выключены'}\n"
            f"Запрошенные WS-потоки · {subscriptions}\n"
            f"Пороги цены · {prices}\n"
            f"Порог оборота · ×{amount(parameters['turnover_ratio'])}"
        )
        controls = [
            [
                (("✓ " if tf in alerts else "") + tf, f"ui:instedit:{instrument}:{tf}:{snapshot.revision}")
                for tf in TIMEFRAMES
            ],
            [
                (label, f"ui:instedit:{instrument}:{field}:{snapshot.revision}")
                for field, (_, label) in INSTRUMENT_FIELDS.items()
            ],
        ]
        if snapshot.settings.instrument_profile(instrument) is not None:
            controls.append(
                [("Сбросить настройки монеты", f"ui:instedit:{instrument}:reset:{snapshot.revision}")]
            )
        await self.c.send(update, text, keyboard(controls, back="instruments"))

    async def prompt(self, update: Update, kind: str, field: str = "", selected: str = "") -> None:
        snapshot = self.c.store.snapshot()
        token = uuid.uuid4().hex[:12]
        pending = {
            "kind": kind,
            "field": field,
            "revision": snapshot.revision,
            "at": time.time(),
            "token": token,
        }
        if kind == "instrument_parameter":
            pending["instrument"] = selected
        else:
            pending["market"] = selected or snapshot.settings.bybit_category
        self.save_dialog(update, pending)
        if kind == "instrument_parameter":
            _, label = INSTRUMENT_FIELDS[field]
            category, symbol = selected.split("/")
            constraint = "процент больше нуля" if field == "price" else "множитель больше 1"
            text = (
                f"{label} · {symbol} · {market(category)}\n"
                f"Введите {constraint} или «по умолчанию», чтобы наследовать общий профиль."
            )
            rows = []
        elif field == "digest_interval_min":
            text = (
                f"⏱ Интервал дайджеста\n\nСейчас {snapshot.settings.digest_interval_min} минут. "
                "Введите интервал в минутах. Например, 120 для двух часов."
            )
            rows = [[("Ввести 120", f"ui:digestinput:{token}")]]
        elif kind in ("add", "remove"):
            text = ("Добавление" if kind == "add" else "Удаление") + " монет\n"
            text += f"Рынок ввода: {market(selected or snapshot.settings.bybit_category)}.\n"
            text += "Отправьте BTC,ETH или явный рынок: spot/BTC,linear/ETH."
            rows = [
                [
                    ("Spot USDT", f"ui:input:{kind}:spot:{token}"),
                    ("USDT Perpetual", f"ui:input:{kind}:linear:{token}"),
                ]
            ]
        else:
            p = effective_parameters(snapshot.settings)
            current = p.get(field, getattr(snapshot.settings, field, None))
            text = f"{FIELDS[field]}\nСейчас: " + (
                ", ".join(map(str, current)) if isinstance(current, tuple) else amount(current)
            )
            text += (
                "\nОтправьте новое значение. Пороги положительные; окна — целые свечи; отношения — больше 1."
            )
            if field == "price_move_min":
                text = (
                    FIELDS[field]
                    + "\nСейчас: "
                    + "; ".join(f"{tf}: {amount(p['price_' + tf])}%" for tf in TIMEFRAMES)
                )
                text += "\nЗаменятся пороги цены всех четырёх TF. Для отдельного TF выберите его параметр."
            rows = []
        await self.c.send(
            update, text, keyboard(rows + [[("Отменить ввод", f"ui:cancel:{token}")]], back=None)
        )

    async def input(self, update: Update, text: str) -> bool:
        value = self.dialog(update)
        if not value:
            return False
        if text.casefold() in ("отмена", "назад", "/cancel"):
            await self.cancel_input(update, value)
            return True
        snapshot = self.c.store.snapshot()
        if snapshot.revision != value["revision"] or time.time() - value.get("at", 0) > 900:
            self.cancel(update)
            raise RevisionConflict("Настройки изменились или время ввода истекло. Откройте параметр заново")
        if value["kind"] in ("add", "remove"):
            pairs = tuple(
                dict.fromkeys(
                    instrument_key(p, value["market"]) for p in re.split(r"[,\s]+", text.strip()) if p
                )
            )
            if not pairs:
                raise ConfigError("Нужна хотя бы одна монета")
            if value["kind"] == "add" and isinstance(self.c.market, BybitRadar):
                await self.c.market.validate_instruments(pairs)
            # The same chat may cancel or replace its prompt while validation awaits.
            if self.dialog(update).get("token") != value["token"]:
                raise RevisionConflict("Ввод уже закрыт или заменён. Используйте текущую панель")
            if self.c.store.snapshot().revision != snapshot.revision:
                self.cancel(update)
                raise RevisionConflict("Список изменился во время проверки. Откройте действие заново")
            current = snapshot.settings.instruments()
            selected = (
                tuple(dict.fromkeys((*current, *pairs)))
                if value["kind"] == "add"
                else tuple(p for p in current if p not in pairs)
            )
            if isinstance(self.c.market, BybitRadar):
                self.c.market.watchlist.validate_change(current, selected, self.c.market.instruments)
            settings = snapshot.settings.changed(
                watchlist=selected,
                custom_pairs=tuple(
                    p.split("/")[1] for p in selected if p.startswith(snapshot.settings.bybit_category + "/")
                ),
            )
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
        if value["field"] == "digest_interval_min" and after != snapshot:
            await self.c.send(update, "✅ Интервал изменён.", keyboard([], back="digestschedule"))
            return True
        await self.c.send(
            update,
            "Значение сохранено." if after != snapshot else "Значение уже установлено.",
            keyboard([], back=self.input_back(value)),
        )
        return True

    def watchlist_groups(self, snapshot: Snapshot) -> tuple[tuple[str, ...], dict[str, list[str]]]:
        radar = self.c.market
        assert isinstance(radar, BybitRadar)
        watchlist = radar.watchlist
        pinned = watchlist.manual(snapshot.settings, radar.instruments)
        now = radar.server_now()
        selected = watchlist.automatic(snapshot.settings, radar.instruments, now) if now > 0 else ()
        return pinned, watchlist.grouped((*pinned, *(row.instrument for row in selected)), radar.instruments)

    async def history(self, update: Update, cursor: str = "") -> None:
        if cursor and not re.fullmatch(r"\d{16}:[0-9a-f-]{36}", cursor):
            raise ConfigError("Некорректная страница истории")
        stamp, _, identifier = cursor.partition(":")
        before = (int(stamp), identifier) if cursor else None
        rows = self.c.history.events(PAGE_SIZE + 1, before=before)
        entries = rows[:PAGE_SIZE]
        lines = [
            "🗂 История · последние наблюдения" if not cursor else "🗂 История · более ранние наблюдения",
        ]
        token = uuid.uuid4().hex[:8]
        self.history_contexts = {
            k: v for k, v in self.history_contexts.items() if time.time() - v["at"] < 900
        }
        while len(self.history_contexts) >= 64:
            self.history_contexts.pop(next(iter(self.history_contexts)))
        self.history_contexts[token] = {
            "cursor": cursor,
            "at": time.time(),
            "event_ids": [e["event_id"] for e in entries],
        }
        controls: list[list[tuple[str, str]]] = []
        previous_date = ""
        for index, event in enumerate(entries, 1):
            stamp = when(event["market_observation_ms"])
            date, clock, zone = stamp.split()
            if date != previous_date:
                lines.append(date + " · " + zone)
                previous_date = date
            lines.append(
                f"\n{index}. {clock} · {event['symbol']} · {market(event['market_type'])}\n"
                f"{FAMILY[event['detector_id']]} · {event['timeframe']} · {DIRECTION.get(event['direction'], event['direction'])} · ×{amount(round(event['strength'], 2))}\n"
                + observation_kind(event)
                + "; Telegram: "
                + self.delivery_note(event["event_id"])
            )
            controls.append(
                [
                    (
                        f"{index}. {event['symbol']} · {event['timeframe']}",
                        "ui:open:" + event["event_id"] + ":" + token,
                    )
                ]
            )
        if not entries:
            lines.append("История пока пуста в этом доступном периоде.")
        lines.append("Наблюдение не означает отправленное уведомление.")
        controls.append([("Период и доступные данные", "ui:historyinfo")])
        if len(rows) > PAGE_SIZE:
            controls.append(
                [
                    (
                        "Ранее →",
                        "ui:history:"
                        + f"{entries[-1]['market_observation_ms']:016d}:{entries[-1]['event_id']}",
                    )
                ]
            )
        if cursor:
            controls.append([("К последним", "ui:history")])
        await self.c.send(update, "\n".join(filter(None, lines)), keyboard(controls))

    async def command(self, update: Update, command: str, raw: str) -> bool:
        from .render import (
            detectors_keyboard,
            event_keyboard,
            event_text,
            menu,
            settings_keyboard,
            settings_text,
            status_text,
        )

        snapshot = self.c.store.snapshot()
        s = snapshot.settings
        if command == "cancel":
            await self.cancel_input(update, self.dialog(update))
        elif command in ("start", "home"):
            await self.c.send(
                update, "📡 Радар Bybit\n\nВыберите раздел. Открытие меню не меняет уведомления.", menu()
            )
        elif command in ("help", "help_home"):
            await self.c.send(
                update,
                HELP,
                keyboard(
                    [
                        [("Как читать сигналы", "ui:terms"), ("Пример", "ui:sample_alert")],
                        [("Диагностика", "ui:diagnostics"), ("Все команды", "ui:commands")],
                    ]
                ),
            )
        elif command == "terms":
            await self.c.send(
                update, TERMS_SHORT, keyboard([[("Формулы и правила", "ui:formulas")]], back="help")
            )
        elif command == "settings":
            await self.c.send(update, settings_text(snapshot), settings_keyboard(snapshot))
        elif command == "set" and not raw:
            await self.callback(update, ["parameters"])
        elif command == "profile" and not raw:
            await self.command(update, "profiles", "")
        elif command == "status":
            result = await self.c.market.snapshot(s)
            if self.c.store.snapshot().revision != snapshot.revision:
                await self.c.send(
                    update,
                    "Настройки изменились во время запроса; прежняя сводка не применена. Откройте статус заново.",
                )
                return True
            report = source_summary(snapshot, self.c.store.get_runtime("ingestion", {}), time.time())
            if isinstance(self.c.market, BybitRadar):
                pinned, tokens = self.watchlist_groups(snapshot)
                if self.c.market.server_now() > 0:
                    automatic_count = sum(keys[0] not in pinned for keys in tokens.values())
                    report += f"\nМой список · {len(tokens)}/10 токенов, авто: {automatic_count}."
                else:
                    report += (
                        f"\nМой список · закреплено {len(tokens)}/10 токенов. Автосостав пока неизвестен."
                    )
            await self.c.send(
                update,
                status_text(snapshot, result, self.c.store.enabled()) + "\n\n" + report,
                keyboard(
                    [
                        [("Обновить", "ui:status"), ("Разбор совпадений", "ui:composite")],
                        [("Охват и список", "ui:radar"), ("Диагностика", "ui:diagnostics")],
                    ]
                ),
            )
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
        elif command in ("radar", "watchlist"):
            current = s.instruments()
            offset = int(raw) if command == "watchlist" and raw.isdecimal() else 0
            if offset >= max(len(current), 1):
                offset = 0
            text = source_summary(snapshot, self.c.store.get_runtime("ingestion", {}), time.time())
            if isinstance(self.c.market, BybitRadar):
                pinned, tokens = self.watchlist_groups(snapshot)
                known = self.c.market.server_now() > 0
                text += (
                    f"\n\nМой список · {len(tokens)}/10 токенов"
                    if known
                    else f"\n\nМой список · закреплено {len(tokens)}/10 токенов. Автосостав пока неизвестен."
                )
                for token, keys in tokens.items():
                    origin = "закреплён" if keys[0] in pinned else "авто"
                    pairs = ", ".join(f"{market(key.split('/')[0])} {key.split('/')[1]}" for key in keys)
                    text += f"\n• {token} · {origin} · {pairs}"
                if known and not tokens:
                    text += "\nСписок пуст. Свободные места заполняются по свежим сигналам."
                overflow = tuple(key for key in current if key not in pinned)
                if overflow:
                    text += "\nСохранённые закрепления сверх лимита: " + ", ".join(
                        overflow[offset : offset + 10]
                    )
                current = overflow
            else:
                text += "\n\nМой список:\n" + (
                    "\n".join(
                        f"• {market(key.split('/')[0])}: {key.split('/')[1]}"
                        for key in current[offset : offset + 10]
                    )
                    or "Список пуст"
                )
            text += f"\n\nПороги ручных закреплений умножаются на {amount(s.watchlist_multiplier)}."
            if len(current) > 10:
                text += f"\nПоказаны {offset + 1}–{min(offset + 10, len(current))} из {len(current)}."
            pages = []
            if offset:
                pages.append(("← Предыдущие", f"ui:listpage:{max(offset - 10, 0)}"))
            if offset + 10 < len(current):
                pages.append(("Следующие →", f"ui:listpage:{offset + 10}"))
            await self.c.send(
                update,
                text,
                keyboard(
                    [
                        [("Закрепить", "ui:addcoin"), ("Снять закрепление", "ui:removecoin")],
                        [("Снять все закрепления", "ui:clear"), ("Уведомления", "ui:alerts")],
                        [("Заглушённые монеты", "ui:mutes")],
                        *([pages] if pages else []),
                    ]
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
            if not s.instruments():
                text = "Список уже пуст. Настройки не изменены."
            else:
                self.c.change(watchlist=(), custom_pairs=())
                text = "Ручные закрепления сняты. Свободные места заполняются по свежим сигналам."
            self.cancel(update)
            await self.c.send(update, text, keyboard([[("Охват и список", "ui:radar")]]))
        elif command == "profiles":
            await self.c.send(
                update,
                profile_text(snapshot),
                keyboard(
                    [
                        [(PROFILE[name], "ui:profile:" + name)]
                        for name in ("normal", "conservative", "sensitive")
                    ]
                    + (
                        [[("Вернуть свои пороги", "ui:restore:" + str(snapshot.revision))]]
                        if self.c.store.get_runtime(CUSTOM)
                        else []
                    ),
                    back="settings",
                ),
            )
        elif command == "detectors":
            selected = ", ".join(FAMILY[f] for f in s.alert_detectors) or "выключены"
            await self.c.send(
                update,
                "Уведомления по детекторам\n"
                f"Активные расчёты: {', '.join(FAMILY[f] for f in s.active_detectors) or 'выключены'}.\n"
                f"В Telegram разрешены: {selected}.\n"
                "Кнопки меняют только доставку. Выбор не включает отключённые расчёты; "
                "дайджест включается отдельно.",
                detectors_keyboard(snapshot),
            )
        elif command == "alerts" and not raw:
            enabled = self.c.store.enabled()
            await self.c.send(
                update,
                f"Мгновенные уведомления: {'включены' if enabled else 'выключены'}\n"
                "Переключение не меняет расчёты и дайджест.",
                keyboard(
                    [
                        [
                            (
                                "Выключить" if enabled else "Включить",
                                "ui:alerts:" + ("off" if enabled else "on"),
                            )
                        ],
                        [("По детекторам", "ui:detectors"), ("Заглушённые монеты", "ui:mutes")],
                    ],
                    back="settings",
                ),
            )
        elif command == "history":
            await self.history(update)
        elif command == "event" and not raw:
            await self.history(update)
        elif command == "digest" and raw in ("", "now"):
            await self.digest_overview(update)
        elif command == "diagnostics":
            data = await self.data()
            await self.c.send(
                update,
                diagnostic_summary(data),
                keyboard(
                    [
                        [("Источники", "ui:diag:ingestion"), ("Очереди", "ui:diag:queues")],
                        [("Хранение", "ui:diag:storage"), ("Полный JSON файлом", "ui:diag:file")],
                    ],
                    back="help",
                ),
            )
        elif command == "mutes":
            offset = int(raw) if raw.isdecimal() else 0
            rows = self.c.store.db.execute(
                "SELECT symbol,mute_until FROM mutes WHERE mute_until>? ORDER BY symbol LIMIT 11 OFFSET ?",
                (time.time(), offset),
            ).fetchall()
            controls = [[("Снять: " + row[0], "ui:unmute:" + row[0])] for row in rows[:10]]
            text = "🔕 Заглушённые монеты\n\n" + (
                "\n".join(f"• {row[0]} до {when(row[1] * 1000)}" for row in rows[:10])
                or "Нет активных заглушений на этой странице."
            )
            text += "\n\nЗаглушение влияет только на Telegram. Расчёт и история продолжаются."
            pages = []
            if offset:
                pages.append(("← Предыдущие", f"ui:mutespage:{max(offset - 10, 0)}"))
            if len(rows) > 10:
                pages.append(("Следующие →", f"ui:mutespage:{offset + 10}"))
            if pages:
                controls.append(pages)
            await self.c.send(update, text, keyboard(controls, back="alerts"))
        elif command in ("enrichment", "derivatives") and not raw:
            from .render import enrichment_keyboard

            await self.c.send(
                update,
                f"🧩 Дополнительный контекст деривативов: {'включён' if s.enrichment_enabled else 'выключен'}\n\n"
                "Добавляет доступные OI (открытый интерес), funding и basis для соответствующей Spot-монеты. "
                "Это не переключатель основного Perpetual радара. Отсутствие контекста не блокирует детекторы.",
                enrichment_keyboard(snapshot),
            )
        else:
            return False
        return True

    async def callback(self, update: Update, parts: list[str]) -> None:
        from .render import TERMS

        action = parts[0] if parts else ""
        snapshot = self.c.store.snapshot()
        if action == "cancel":
            value = self.dialog(update)
            if len(parts) != 2 or parts[1] != value.get("token"):
                raise RevisionConflict("Кнопка ввода устарела. Откройте текущую панель заново")
            await self.cancel_input(update, value)
        elif action in ("digest", "digestnow") and len(parts) == 1:
            await self.digest_overview(update)
        elif action == "digestschedule" and len(parts) == 1:
            await self.digest_schedule(update)
        elif action == "digestswitch" and len(parts) == 2 and parts[1] in ("on", "off"):
            await self.c.command(update, "digest", parts[1])
        elif action == "digeststats" and len(parts) == 2:
            await self.digest_details(update, parts[1])
        elif action == "digestview" and len(parts) == 2:
            from .digest import overview

            token = parts[1]
            saved = self.digest_contexts.get(token)
            if saved is None and re.fullmatch(r"[0-9a-f-]{36}", token):
                receipt = self.c.digest.history.get("digest-outbox:" + token, {})
                saved = receipt.get("card") or receipt.get("snapshot")
            if saved is None:
                await self.digest_overview(update)
            else:
                await self.c.send(
                    update,
                    overview(saved, scheduled=len(token) == 36),
                    keyboard(
                        [
                            [("Подробности", "ui:digeststats:" + token), ("Обновить", "ui:digestnow")],
                            [("⚙️ Расписание", "ui:digestschedule")],
                            [("← В меню", "ui:home")],
                        ],
                        back=None,
                    ),
                )
        elif action == "digestinput" and len(parts) == 2:
            value = self.dialog(update)
            if value.get("field") != "digest_interval_min" or value.get("token") != parts[1]:
                raise RevisionConflict("Кнопка ввода устарела. Откройте текущую панель заново")
            await self.input(update, "120")
        elif action == "home":
            self.cancel(update)
            await self.c.command(update, "home")
        elif action == "instruments" and len(parts) == 1:
            controls = []
            for category in ("spot", "linear"):
                row = []
                for instrument in MAJOR_INSTRUMENTS:
                    kind, symbol = instrument.split("/")
                    if kind == category:
                        row.append(
                            (f"{symbol.removesuffix('USDT')} · {market(kind)}", f"ui:instrument:{instrument}")
                        )
                controls.append(row[:2])
                controls.append(row[2:])
            await self.c.send(update, "Выберите монету и рынок.", keyboard(controls, back="settings"))
        elif action == "instrument" and len(parts) == 2:
            await self.instrument(update, snapshot, parts[1])
        elif action == "instedit" and len(parts) == 4:
            instrument, field, revision = parts[1:]
            if not snapshot.settings.can_configure_instrument(instrument):
                raise ConfigError("Выберите основной или закреплённый инструмент")
            if revision != str(snapshot.revision):
                raise RevisionConflict("Настройки монеты изменились. Откройте панель заново")
            if field in INSTRUMENT_FIELDS:
                await self.prompt(update, "instrument_parameter", field, selected=instrument)
                return
            profile = snapshot.settings.instrument_profile(instrument) or InstrumentProfile()
            if field == "reset":
                profile = InstrumentProfile()
            elif field in TIMEFRAMES:
                tfs = set(snapshot.settings.instrument_timeframes(instrument)) ^ {field}
                ordered = tuple(tf for tf in TIMEFRAMES if tf in tfs)
                profile = replace(profile, timeframes=None if ordered == TIMEFRAMES else ordered)
            else:
                raise ConfigError("Неизвестная настройка монеты")
            changed = snapshot.settings.with_instrument_profile(instrument, profile)
            after = self.c.store.update(snapshot.revision, changed)
            await self.instrument(update, after, instrument)
        elif action == "parameters":
            await self.c.send(
                update,
                "Пороги детекторов\nВыберите группу. Значения каждого TF настраиваются отдельно; применение ко всем — отдельное действие.",
                keyboard(
                    [
                        [
                            ("Цена по TF", "ui:parameter_group:price"),
                            ("Оборот", "ui:parameter_group:turnover"),
                        ],
                        [
                            ("Пробой", "ui:parameter_group:breakout"),
                            ("Диапазон", "ui:parameter_group:volatility"),
                        ],
                        [
                            ("Общие параметры", "ui:parameter_group:common"),
                            ("Все значения", "ui:parameter_group:all"),
                        ],
                    ],
                    back="settings",
                ),
            )
        elif action == "detector_activity" and len(parts) == 1:
            from .render import detector_activity_keyboard

            enabled = ", ".join(FAMILY[f] for f in snapshot.settings.active_detectors) or "выключены"
            await self.c.send(
                update,
                "Расчёты детекторов\n"
                f"Активны: {enabled}.\n"
                "Отключённое семейство не создаёт новых наблюдений и расчётов. "
                "Уже сохранённая история и её результаты остаются доступны.\n"
                "Выбор уведомлений Telegram задаётся отдельно.",
                detector_activity_keyboard(snapshot),
            )
        elif action == "active" and len(parts) == 4:
            if parts[1] not in FAMILIES or parts[2] not in ("on", "off"):
                raise ConfigError("Некорректный выбор детектора")
            if not parts[3].isdecimal() or int(parts[3]) != snapshot.revision:
                raise RevisionConflict("Панель устарела. Откройте расчёты детекторов заново")
            selected = set(snapshot.settings.active_detectors)
            selected.add(parts[1]) if parts[2] == "on" else selected.discard(parts[1])
            settings = snapshot.settings.changed(active_detectors=tuple(f for f in FAMILIES if f in selected))
            self.c.store.update(snapshot.revision, settings)
            await self.callback(update, ["detector_activity"])
        elif action == "composite":
            result = await self.c.market.snapshot(snapshot.settings)
            if self.c.store.snapshot().revision != snapshot.revision:
                raise RevisionConflict("Настройки изменились во время расчёта")
            lines = [
                "Разбор composite — не общий статус пяти детекторов",
                "До 6 оценок с наибольшим всплеском оборота; недостижение порога не является ошибкой источника.",
            ]
            for key, q in sorted(
                result.quotes.items(), key=lambda item: item[1]["turnover_spike_ratio"], reverse=True
            )[:6]:
                lines.append(
                    f"{key}\nЦена: {amount(q['price_change_tf'])}% · оборот ×{amount(q['turnover_spike_ratio'])}\n"
                    f"Оборот 24ч: {amount(q['turnover24h'], compact=True)} USDT · "
                    + ("условия выполнены" if q["meets_signal"] else "не все пороги достигнуты")
                    + " · "
                    + q.get("freshness", "свежесть неизвестна")
                )
            if not result.quotes:
                lines.append("Для выбранного охвата готовых оценок нет.")
            await self.c.send(update, "\n\n".join(lines), keyboard([], back="status"))
        elif action == "parameter_group" and len(parts) == 2:
            groups = {
                "price": [*("price_" + tf for tf in TIMEFRAMES), "price_move_min"],
                "turnover": ["turnover_ratio", "turnover_lookback"],
                "breakout": ["breakout_lookback", "breakout_buffer"],
                "volatility": ["volatility_ratio", "volatility_lookback"],
                "common": ["liquidity_floor_24h", "watchlist_multiplier", "radar_poll_sec"],
                "all": [],
            }
            if parts[1] not in groups:
                raise ConfigError("Неизвестная группа параметров")
            values = effective_parameters(snapshot.settings)
            fields = groups[parts[1]]
            lines = ["Текущие значения"]
            for key in fields:
                if key == "price_move_min":
                    continue
                current = values.get(key, getattr(snapshot.settings, key, None))
                lines.append(f"{FIELDS[key]}: {amount(current)}")
            if parts[1] == "all":
                lines = [parameters_text(snapshot)]
            await self.c.send(
                update,
                "\n".join(lines),
                keyboard([[(FIELDS[key], "ui:field:" + key)] for key in fields], back="parameters"),
            )
        elif action == "card":
            s = snapshot.settings
            await self.c.send(
                update,
                f"Карточка и ввод\nСейчас: {market(s.bybit_category)}, {s.signal_timeframe}.\n"
                "Это пример/карточка и рынок ввода монет без префикса. Оба рынка сканируются на 5m/15m. Быстрые 1m/3m доступны для ограниченной группы.",
                keyboard(
                    [
                        [
                            (
                                ("✓ " if s.bybit_category == value else "") + market(value),
                                f"ui:cardset:bybit_category:{value}:{snapshot.revision}",
                            )
                            for value in ("spot", "linear")
                        ],
                        [
                            (
                                ("✓ " if s.signal_timeframe == value else "") + value,
                                f"ui:cardset:signal_timeframe:{value}:{snapshot.revision}",
                            )
                            for value in TIMEFRAMES
                        ],
                    ],
                    back="settings",
                ),
            )
        elif action == "cardset" and len(parts) == 4:
            if parts[1] not in ("bybit_category", "signal_timeframe") or parts[3] != str(snapshot.revision):
                raise RevisionConflict("Карточка настроек устарела")
            self.c.store.update(snapshot.revision, snapshot.settings.changed(**{parts[1]: parts[2]}))
            await self.callback(update, ["card"])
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
            await self.c.send(
                update,
                profile_text(snapshot, parts[1]),
                keyboard(
                    [
                        [("Применить профиль", f"ui:apply:{parts[1]}:{snapshot.revision}")],
                    ],
                    back="profiles",
                ),
            )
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
            self.c.store.update(snapshot.revision, settings)
            self.c.store.put_runtime("last_poll_ts", 0)
            await self.c.send(
                update, "Профиль применён. " + PROFILE[settings.profile], keyboard([], back="settings")
            )
        elif action == "history":
            await self.history(update, ":".join(parts[1:]))
        elif action == "historyinfo":
            await self.c.send(
                update,
                "Здесь показаны недавние наблюдения радара. Статус Telegram указан в карточке.",
                keyboard([], back="history"),
            )
        elif action == "returnhistory" and len(parts) == 2:
            context = self.history_contexts.get(parts[1], {})
            await self.history(
                update, context.get("cursor", "") if time.time() - context.get("at", 0) < 900 else ""
            )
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
        elif action == "amu" and len(parts) == 3 and parts[2].isascii() and parts[2].isdecimal():
            await self.clear_alert_mute(update, parts[1], int(parts[2]))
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
        elif action == "mutespage" and len(parts) == 2 and parts[1].isdecimal():
            await self.command(update, "mutes", parts[1])
        elif action == "clear":
            if len(parts) == 1 and snapshot.settings.instruments():
                await self.c.send(
                    update,
                    f"Снять все ручные закрепления ({len(snapshot.settings.instruments())} пар)?",
                    keyboard(
                        [
                            [("Очистить", f"ui:clear:{snapshot.revision}")],
                        ],
                        back="radar",
                    ),
                )
            elif len(parts) == 1 or (len(parts) == 2 and parts[1] == str(snapshot.revision)):
                await self.c.command(update, "clearlist")
            else:
                raise RevisionConflict("Список изменился. Откройте очистку заново")
        elif action == "alerts" and len(parts) == 2 and parts[1] in ("on", "off"):
            await self.c.command(update, "alerts", parts[1])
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
        elif action == "diag" and len(parts) == 2:
            data = await self.data()
            if parts[1] == "file":
                await self.document(update, data, "cryptowatcher-diagnostics.json")
            elif parts[1] == "queues":
                await self.c.send(
                    update,
                    diagnostic_section(data, "queues"),
                    keyboard([], back="diagnostics"),
                )
            elif parts[1] in ("ingestion", "storage"):
                await self.c.send(
                    update,
                    diagnostic_section(data, parts[1]),
                    keyboard([[("Полный JSON файлом", "ui:diag:file")]], back="diagnostics"),
                )
            else:
                raise ConfigError("Неизвестный раздел диагностики")
        elif action == "active":
            raise ConfigError("Некорректная кнопка расчётов детектора")
        elif action == "commands":
            from .bot import COMMANDS, MANUAL_FIELDS

            usage = {
                "setlist": "spot/BTC,linear/ETH",
                "profile": "normal|conservative|sensitive",
                "set": "price_1m 2.5",
                "mute": "spot/BTC 60",
                "unmute": "spot/BTC (или all)",
                "event": "EVENT_ID",
                "digest": "on [минуты] | off",
                "enrichment": "on|off",
                "derivatives": "spot/BTC",
                "alerts": "on|off",
                "cancel": "",
            }

            await self.c.send(
                update,
                "Дополнительные команды\n"
                + "\n".join(
                    f"/{name} {usage.get(name, '')} — {label}"
                    for name, label in COMMANDS.items()
                    if not name.startswith("reset")
                )
                + "\nПоля /set: "
                + ", ".join(sorted(MANUAL_FIELDS))
                + "\nEVENT_ID берётся из подробностей события. В обычном меню внутренние ID вводить не нужно. Команды изменения требуют аргументов; обычные действия доступны кнопками.",
                keyboard([], back="help"),
            )
        elif action == "formulas":
            await self.c.send(update, TERMS, keyboard([], back="terms"))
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
