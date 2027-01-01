"""Human-readable Telegram panels. Stored values and machine contracts stay unchanged."""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity

from .config import TIMEFRAMES
from .detector_config import effective_parameters, preset
from .detectors import freshness
from .storage import Snapshot

FAMILY = {
    "price": "Движение цены",
    "turnover": "Всплеск оборота",
    "breakout": "Пробой диапазона",
    "volatility": "Расширение диапазона",
    "composite": "Совпадение цены и оборота",
}
PROFILE = {
    "custom": "Свои настройки",
    "normal": "Обычный",
    "conservative": "Строгий",
    "sensitive": "Чувствительный",
}
DETECTOR_BUTTONS = {
    "price": "Цена",
    "turnover": "Оборот",
    "breakout": "Пробой",
    "volatility": "Диапазон",
    "composite": "Цена и оборот",
}
PARAMETER_GROUPS = {
    "price": ("Изменение цены", (*("price_" + tf for tf in TIMEFRAMES), "price_move_min")),
    "turnover": ("Всплеск оборота", ("turnover_ratio", "turnover_lookback")),
    "breakout": ("Пробой", ("breakout_lookback", "breakout_buffer")),
    "volatility": ("Расширение диапазона", ("volatility_ratio", "volatility_lookback")),
    "common": ("Общие параметры", ("liquidity_floor_24h", "watchlist_multiplier", "radar_poll_sec")),
}
PARAMETER_EDITOR = {
    **{
        f"price_{tf}": (tf, "", "%", example)
        for tf, example in zip(TIMEFRAMES, ("1,5", "2,5", "3,5", "4,5"), strict=True)
    },
    "price_move_min": ("Все интервалы", "", "%", "2"),
    "turnover_ratio": ("К обычному", "×", "", "4"),
    "turnover_lookback": ("Среднее за", "", " свечей", "16"),
    "breakout_lookback": ("Границы за", "", " свечей", "24"),
    "breakout_buffer": ("Отступ", "", " ATR14", "0,2"),
    "volatility_ratio": ("К обычному", "×", "", "2,5"),
    "volatility_lookback": ("Среднее за", "", " свечей", "24"),
    "liquidity_floor_24h": ("Оборот за 24ч", "", " USDT", "6000000"),
    "watchlist_multiplier": ("Множитель списка", "×", "", "0,75"),
    "radar_poll_sec": ("Служебная сводка", "", " с", "120"),
}
DIRECTION = {"UP": "вверх", "DOWN": "вниз", "NEUTRAL": "без направления"}
FIELDS = {
    **{f"price_{tf}": f"Движение цены {tf}, %" for tf in TIMEFRAMES},
    "price_move_min": "Цена: применить ко всем TF, %",
    "turnover_ratio": "Всплеск оборота, ×",
    "turnover_lookback": "Окно среднего оборота, свечей",
    "breakout_lookback": "Окно пробоя, свечей",
    "breakout_buffer": "Отступ пробоя, ×ATR14",
    "volatility_ratio": "Расширение диапазона, ×",
    "volatility_lookback": "Окно диапазона, свечей",
    "liquidity_floor_24h": "Минимальный оборот 24ч, USDT",
    "watchlist_multiplier": "Множитель порогов моего списка",
    "radar_poll_sec": "Обновление служебной сводки, секунд",
    "digest_interval_min": "Интервал дайджеста, минут",
}
METRIC = {
    "price_return": "Изменение цены",
    "price_threshold": "Порог цены",
    "turnover": "Оборот свечи",
    "turnover_mean": "Обычный оборот",
    "turnover_ratio": "К обычному обороту",
    "turnover_threshold": "Порог оборота",
    "liquidity_24h": "Оборот 24ч",
    "liquidity_floor": "Минимум 24ч",
    "atr14": "Средний истинный диапазон ATR14",
    "range_high": "Верх диапазона",
    "range_low": "Низ диапазона",
    "true_range": "Истинный диапазон",
    "range_mean": "Обычный диапазон",
    "true_range_mean": "Обычный истинный диапазон",
    "breakout_buffer": "Отступ пробоя",
    "breakout_distance": "Расстояние пробоя",
    "volatility_threshold": "Порог расширения диапазона",
    "volatility_ratio": "К обычному диапазону",
    "return_pct": "Изменение цены",
    "price_return_pct": "Изменение цены",
    "directed_return_pct": "Движение по направлению",
    "max_rise_pct": "Максимальный рост",
    "max_fall_pct": "Максимальное падение",
    "range_pct": "Общий диапазон",
    "directional_return_pct": "Движение по направлению",
}
FRESHNESS = {
    "FRESH": "свежее",
    "STALE": "устаревает",
    "EXPIRED": "срок истёк",
    "FUTURE": "время источника впереди текущего",
}
STATE = {
    "OK": "работает",
    "FAILED": "сбой",
    "FRESH": "сводка свежая",
    "STALE": "сводка устарела",
    "PENDING": "ожидается результат",
    "DEGRADED": "работает с ограничениями",
    "WARMING": "готовит данные",
    "COMPLETE": "завершено",
}


def amount(value: Any, *, compact: bool = False) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return "неизвестно"
    if compact:
        for scale, label in ((1e9, "млрд"), (1e6, "млн"), (1e3, "тыс.")):
            if abs(value) >= scale:
                return f"{value / scale:,.2f}".rstrip("0").rstrip(".").replace(",", " ") + " " + label
    text = f"{value:,.8f}".rstrip("0").rstrip(".")
    if value and text in ("0", "-0"):
        text = format(Decimal(str(value)), "f")
    return text.replace(",", " ")


def when(milliseconds: Any) -> str:
    if (
        isinstance(milliseconds, bool)
        or not isinstance(milliseconds, (int, float))
        or not math.isfinite(milliseconds)
        or milliseconds <= 0
    ):
        return "время неизвестно"
    try:
        return datetime.fromtimestamp(milliseconds / 1000, timezone(timedelta(hours=3))).strftime(
            "%d.%m.%Y %H:%M:%S МСК"
        )
    except (ValueError, OverflowError, OSError):
        return "время вне диапазона"


def market(value: str) -> str:
    return {"spot": "Spot USDT", "linear": "USDT Perpetual"}.get(value, value)


def short_market(value: str) -> str:
    return {"spot": "Spot", "linear": "Perpetual"}.get(value, value)


def quantified(value: int, forms: tuple[str, str, str]) -> str:
    index = 2 if 11 <= value % 100 <= 14 else 0 if value % 10 == 1 else 1 if 2 <= value % 10 <= 4 else 2
    return f"{value} {forms[index]}"


def local_amount(value: Any, *, grouped: bool = False, compact: bool = False) -> str:
    result = re.sub(r"(?<=\d)\.(?=\d)", ",", amount(value, compact=compact))
    if grouped and type(value) in (int, float) and math.isfinite(value) and int(value) == value:
        return f"{int(value):,}".replace(",", " ")
    return result


def parameter_value(snapshot: Snapshot, field: str, *, saved: bool = False) -> str:
    values = effective_parameters(snapshot.settings)
    _, prefix, suffix, _ = PARAMETER_EDITOR[field]
    if field == "price_move_min":
        thresholds = [local_amount(values["price_" + tf]) for tf in TIMEFRAMES]
        return (thresholds[0] if saved and len(set(thresholds)) == 1 else " / ".join(thresholds)) + suffix
    value = values.get(field, getattr(snapshot.settings, field, None))
    return prefix + local_amount(value, grouped=field == "liquidity_floor_24h" and not saved) + suffix


def profile_prices(values: dict[str, float]) -> str:
    return " / ".join(local_amount(values["price_" + tf]) for tf in TIMEFRAMES)


def utc_clock(milliseconds: int) -> str:
    return datetime.fromtimestamp(milliseconds / 1000, timezone.utc).strftime("%H:%M UTC")


def keyboard(rows: list[list[tuple[str, str]]], *, back: str | None = "home") -> InlineKeyboardMarkup:
    result = [[InlineKeyboardButton(label, callback_data=data) for label, data in row] for row in rows]
    if back:
        result.append(
            [InlineKeyboardButton("← В меню" if back == "home" else "← Назад", callback_data="ui:" + back)]
        )
    return InlineKeyboardMarkup(result)


def panel_entities(text: str, *, title: bool) -> list[MessageEntity]:
    """Use UTF-16 code units for plain-text panel headings and key figures."""
    result = []
    offset = 0
    for line in text.splitlines(keepends=True):
        raw = line.rstrip("\r\n")
        before, separator, value = raw.partition(" — ")
        if (offset == 0 and title and not raw.startswith("• ")) or re.match(
            r"^(?:🟢 Радар|🔔 Уведомления|⏱ Закрытые свечи|⚡ Приоритет|📊 Контекст)\b", raw
        ):
            start, emphasized = 0, raw
        elif before.startswith("• ") and separator and re.match(r"^[×+−\-]?\d", value):
            start, emphasized = len((before + separator).encode("utf-16-le")) // 2, value
        else:
            start, emphasized = 0, ""
        if emphasized:
            result.append(
                MessageEntity(MessageEntity.BOLD, offset + start, len(emphasized.encode("utf-16-le")) // 2)
            )
        offset += len(line.encode("utf-16-le")) // 2
    return result


def split_message(text: str, limit: int = 3500) -> list[str]:
    """Split on paragraphs/lines/words and count Telegram's UTF-16 limit."""
    if limit < 128:
        raise ValueError("Message limit too small")
    chunks: list[str] = []
    current = ""
    size = 0
    for token in re.findall(r"\S+\s*|\s+", text):
        units = len(token.encode("utf-16-le")) // 2
        if size + units <= limit:
            current += token
            size += units
            continue
        if current:
            chunks.append(current.rstrip())
            current, size = "", 0
        if units > limit:
            # Only an individually oversized unbroken token needs a character fallback.
            for char in token:
                char_size = len(char.encode("utf-16-le")) // 2
                if size + char_size > limit:
                    chunks.append(current)
                    current, size = "", 0
                current += char
                size += char_size
        else:
            current, size = token, units
    if current or not chunks:
        chunks.append(current.rstrip())
    return chunks


def settings_summary(snapshot: Snapshot) -> str:
    s = snapshot.settings
    p = effective_parameters(s)
    prices = " · ".join(f"{tf}: {amount(p['price_' + tf])}%" for tf in TIMEFRAMES)
    return (
        "⚙️ Настройки радара\n"
        f"Профиль: {PROFILE[s.profile]}\n"
        f"Активные расчёты: {', '.join(FAMILY[f] for f in s.active_detectors) or 'выключены'}\n\n"
        "🎚 Пороги срабатывания\n"
        f"Цена: {prices}\n"
        f"Оборот: ×{amount(p['turnover_ratio'])}; среднее за {int(p['turnover_lookback'])} свечей\n"
        f"Минимальный оборот 24ч: {amount(s.liquidity_floor_24h, compact=True)} USDT\n"
        f"\nОхват: весь подходящий рынок. В списке наблюдения {len(s.instruments())} инструментов.\n"
        "Возможности: Spot USDT + USDT Perpetual · 1m / 3m / 5m / 15m · 5 детекторов\n"
        "Параметры каждого детектора и технические значения доступны ниже."
    )


def parameters_text(snapshot: Snapshot) -> str:
    s = snapshot.settings
    p = effective_parameters(s)
    return (
        "🎚 Параметры детекторов\n"
        + "\n".join(f"• {FIELDS.get(key, key)}: {amount(value)}" for key, value in p.items())
        + f"\n\nМой список: множитель {amount(s.watchlist_multiplier)} к порогам, окна неизменны."
        + f"\nСлужебная сводка: каждые {s.radar_poll_sec} с; это не частота WebSocket и не TF."
        + f"\nКарточка/рынок ввода без префикса: {market(s.bybit_category)}, {s.signal_timeframe}."
        + "\nРынок сканируется на 5m/15m. Быстрые 1m/3m доступны для ограниченной группы инструментов."
        + f"\n\nВерсия настроек: {snapshot.revision}\nТочные ключи: "
        + ", ".join(f"{key}={value!r}" for key, value in p.items())
    )


def profile_text(snapshot: Snapshot, name: str | None = None) -> str:
    s = snapshot.settings
    if name is None:
        return (
            f"🎛 Профили чувствительности\nАктивен: {PROFILE[s.profile]}\n\n"
            "• Обычный — базовые пороги.\n• Строгий — пороги ×1,5.\n• Чувствительный — пороги ×0,75.\n\n"
            "Выбор сначала показывает значения. Применение заменяет пороги и окна формул всех пяти детекторов. "
            "Если активны свои пороги, перед применением они сохраняются для возврата. "
            "Чувствительность не означает прибыльность."
        )
    p = dict(preset(name))
    return (
        f"{PROFILE[name]}: значения после применения\n"
        + "\n".join(f"{FIELDS.get(key, key)}: {amount(value)}" for key, value in p.items())
        + "\nИзменятся только пороги/окна детекторов; список, доставка и минимальный оборот 24ч сохраняются."
    )


def observation_kind(event: dict[str, Any]) -> str:
    reason = event.get("observation_reason", "")
    return {
        "historical_observation": "историческое наблюдение",
        "awaiting_rearm": "повтор до нового независимого движения",
        "live_observation": "живое наблюдение",
    }.get(reason, "живое наблюдение" if event.get("live") else "историческое/подавленное наблюдение")


def event_summary(event: dict[str, Any], now_ms: int) -> str:
    direction = DIRECTION.get(event["direction"], event["direction"])
    lines = [
        f"{event['symbol']} · {market(event['market_type'])}",
        f"{FAMILY.get(event['detector_id'], event['detector_id'])} · {event['timeframe']} · {direction}",
        "",
    ]
    if event.get("candle_close") is not None:
        lines.append(f"Цена закрытия: {amount(event['candle_close'])} USDT")
    for tf, bar in event.get("source_context", {}).get("higher_timeframes", {}).items():
        lines.append(f"{tf} · изменение закрытой свечи: {amount(round(bar['change_pct'], 2))}%")
    for key, value in event["metrics"].items():
        if key.endswith(("threshold", "floor")) or key in ("atr14", "range_high", "range_low"):
            continue
        unit = event.get("units", {}).get(key, "")
        display_value = round(value, 2) if unit in ("%", "ratio") and abs(value) >= 0.01 else value
        lines.append(
            f"• {METRIC.get(key, key)}: {amount(display_value, compact=unit == 'USDT')} {'×' if unit == 'ratio' else unit}".rstrip()
        )
    lines += [
        f"Интенсивность: ×{amount(round(event['strength'], 2))} от порога",
        "",
        f"Свежесть: {FRESHNESS.get(freshness(event, now_ms), 'свежесть неизвестна')} · "
        + ("данные полные" if event.get("completeness") == "COMPLETE" else "данные неполные"),
        "Время наблюдения: " + when(event.get("market_observation_ms")),
    ]
    context = event.get("enrichment", {})
    if event["market_type"] == "linear" and context.get("metrics"):
        from .enrichment import freshness as metric_freshness

        for key, label in (("open_interest_base", "OI"), ("funding_rate_pct", "Funding")):
            metric = context["metrics"].get(key, {})
            if metric_freshness(metric, now_ms) == "FRESH":
                unit = metric.get("base_asset") if key == "open_interest_base" else "%"
                lines.append(f"{label}: {amount(metric['value'])} {unit or ''}".rstrip())
    if context.get("metrics"):
        lines.append("Есть дополнительный контекст деривативов — в подробностях.")
    return "\n".join(lines)


def source_summary(snapshot: Snapshot, ingestion: dict[str, Any], now: float) -> str:
    age = now - ingestion.get("at", 0)
    fresh = 0 <= age <= 30
    markets = snapshot.settings.scan_markets
    result = ["Базовый охват на 5m/15m: " + " и ".join(market(key) for key in markets) + "."]
    if not snapshot.settings.instruments():
        result.append("Ручных закреплений нет.")
    if not ingestion or "active_streams" not in ingestion:
        result.append("Состояние источников пока неизвестно.")
    else:
        result.append(
            f"Источник: {amount(ingestion['active_streams'])} потоков инструмент/рынок/TF; "
            + (f"сводка {amount(round(max(age, 0), 1))} с назад" if fresh else "сводка устарела")
        )
        profile = ingestion.get("timeframe_profile")
        if isinstance(profile, dict):
            result.append(
                f"5m/15m по выбранному охвату. 1m/3m: {amount(profile.get('fast_instruments'))} инструментов."
            )
            if profile.get("watchlist_without_fast"):
                count = amount(profile["watchlist_without_fast"])
                result.append(f"Лимит 1m/3m: {count} инструментов из списка наблюдаются только на 5m/15m.")
        result.append(
            f"Пробелы: {amount(ingestion.get('historical_gaps_pending'))}; "
            f"заблокировано: {amount(ingestion.get('blocked_streams'))}; "
            f"восстановление — ожидают: {amount(ingestion.get('recovery_pending'))}, "
            f"в работе: {amount(ingestion.get('recovery_working'))}."
        )
    fast = ingestion.get("fast_scope", {})
    if fast.get("pending_topics"):
        result.append(f"Быстрые подписки ещё подтверждаются: {amount(fast['pending_topics'])} тем.")
    if ingestion.get("configuration_revision") != snapshot.revision:
        result.append("Применение текущего охвата к источнику еще не подтверждено этой сводкой.")
    discovery = ingestion.get("discovery")
    if not isinstance(discovery, dict) or not set(markets) <= discovery.keys():
        result.append("Ожидаем сведения о готовности метаданных и цен выбранных рынков.")
    elif any(
        not discovery[key].get("metadata_ready") or not discovery[key].get("tickers_ready") for key in markets
    ):
        result.append("Начальная подготовка: ожидаем метаданные или цены выбранных рынков.")
    if any(key not in ("spot", "linear") or key in markets for key in ingestion.get("market_errors", {})):
        result.append("Есть ограничения источника; причины доступны в диагностике.")
    return "\n".join(result)


def diagnostic_summary(data: dict[str, Any]) -> str:
    ingestion = data.get("ingestion", {})
    storage = data.get("storage", {})
    lines = [
        "🩺 Диагностика — сводка",
        f"Снята: {when(data.get('at_ms'))}",
        "",
        f"Источники: {STATE.get(ingestion.get('diagnostic_state'), 'неизвестно')}, возраст {amount(ingestion.get('diagnostic_age_seconds'))} с",
        f"Потоки: {amount(ingestion.get('active_streams'))}; пробелы: {amount(ingestion.get('historical_gaps_pending'))}",
    ]
    priority_acks = data.get("telegram_ack_slo", {})
    last_ack = priority_acks.get("last_ack", {})
    if last_ack:
        late = priority_acks.get("last_late_ack")
        text = {"LATE": "срок нарушен", "ON_TIME": "в срок"}.get(last_ack.get("state"), "срок неизвестен")
        lag = last_ack.get("lag_ms")
        duration = f", {amount(lag / 1000)} с" if type(lag) is int else ""
        lines.append(
            f"Telegram · последний приоритетный ACK: {text}{duration}. "
            f"Просрочено {amount(priority_acks.get('late_acks'))} из "
            f"{amount(priority_acks.get('measured_acks'))} измеренных ACK."
        )
        if late:
            lines.append(
                f"Последняя просрочка Telegram: ACK {when(late['ack_ms'])}, срок {when(late['deadline_ms'])}."
            )
        for label, start, end in (
            ("Поступление свечи", "close_ms", "receipt_ms"),
            ("Расчёт", "receipt_ms", "detection_ms"),
            ("До первой отправки после расчёта", "detection_ms", "first_send_ms"),
            ("Ответ Telegram на последнюю попытку", "last_send_ms", "ack_ms"),
        ):
            left, right = last_ack.get(start), last_ack.get(end)
            if type(left) is int and type(right) is int and right >= left:
                lines.append(f"{label}: {amount((right - left) / 1000)} с.")
        if last_ack.get("attempts", 0) > 1:
            for label, key in (
                ("Неудачные запросы Telegram", "failed_request_ms"),
                ("Ожидание повторной отправки", "retry_wait_ms"),
            ):
                elapsed = last_ack.get(key)
                duration = f"{amount(elapsed / 1000)} с" if type(elapsed) is int else "нет замера"
                lines.append(f"{label}: {duration}.")
    diagnostic_failures = ingestion.get("diagnostic_failures", {})
    if diagnostic_failures.get("count"):
        lines.append(
            f"Сбои диагностики источников: {amount(diagnostic_failures['count'])}. "
            f"Последний: {diagnostic_failures['last_error_class']}."
        )
    if storage.get("working_bytes") is not None:
        lines.append(f"База и журналы: {amount(storage['working_bytes'] / 1e6)} МБ.")
    if data.get("radar", {}).get("detector_errors"):
        lines.append(
            "Есть сообщения о недоступных расчётах детекторов; это не обязательно сбой подключения. См. полный отчёт."
        )
    if data.get("radar", {}).get("context_errors"):
        lines.append("Часть дополнительного контекста недоступна. Подробности в полном отчёте.")
    lines += [
        "",
        "Контекст деривативов (необязательно): " + toggle_state(data.get("enrichment", {}).get("enabled")),
        "Дайджест: " + toggle_state(data.get("digest", {}).get("preferences", {}).get("enabled")),
    ]
    return "\n".join(lines)


def toggle_state(value: Any) -> str:
    if type(value) is not bool:
        return "неизвестно"
    return "включён" if value else "выключен"


def diagnostic_section(data: dict[str, Any], section: str) -> str:
    if section == "storage":
        value = data.get("storage", {})
        lines = ["Рабочая база · " + when(value.get("at_ms"))]
        for key, label in (
            ("database", "Файл базы, включая индексы"),
            ("wal", "Журнал WAL"),
            ("shm", "Служебный SHM"),
            ("rollback_journal", "Журнал отката"),
        ):
            value_bytes = value.get("files", {}).get(key)
            lines.append(
                f"{label}: "
                + (
                    amount(value_bytes / 1e6) + " МБ"
                    if isinstance(value_bytes, (int, float))
                    else "не измерено"
                )
            )
        if type(value.get("free_page_bytes")) is int:
            lines.append(f"Внутри базы свободно: {amount(value['free_page_bytes'] / 1e6)} МБ")
        return "\n".join(lines)
    if section == "queues":
        radar = data.get("radar", {})
        digest = data.get("digest", {})
        ingestion = data.get("ingestion", {})
        return "\n".join(
            (
                "Очереди · " + when(data.get("at_ms")),
                "Алертов к отправке: " + amount(radar.get("telegram_pending")),
                "Дайджестов к отправке: " + amount(digest.get("pending")),
                "Потоков в очереди восстановления: " + amount(ingestion.get("recovery_pending")),
                "Потоков в восстановлении: " + amount(ingestion.get("recovery_working")),
            )
        )
    value = data.get("ingestion", {})
    return (
        "Источники — снимок "
        + when(data.get("at_ms"))
        + f"\n{STATE.get(value.get('diagnostic_state'), 'состояние неизвестно')}; возраст сводки {amount(value.get('diagnostic_age_seconds'))} с"
        + f"\nПотоков монета/рынок/TF: {amount(value.get('active_streams'))}"
        + f"\nМетаданные Spot: {amount(value.get('eligible_metadata', {}).get('spot'))}; Perpetual: {amount(value.get('eligible_metadata', {}).get('linear'))}"
        + f"\nНе хватает начальной истории: {amount(value.get('bootstrap_pending_streams'))}; пробелы: {amount(value.get('historical_gaps_pending'))}"
        + f"\nЗаблокировано: {amount(value.get('blocked_streams'))}; восстановление: {amount(value.get('recovery_pending'))}"
        + "\nСвежесть сводки не доказывает свежесть каждой свечи. Точные состояния соединений и причины доступны в полном файле."
    )


HELP = (
    "❔ Помощь\n\n• Радар — рынки и мой список\n• Статус — источники и доставка\n"
    "• История — недавние сигналы\n• Дайджест — обзор за период\n• Настройки — пороги и уведомления\n\n"
    "Сигнал описывает закрытую свечу. Радар не выставляет ордера."
)
TERMS_SHORT = (
    "📖 Как читать сигнал\n\n• Цена — изменение к предыдущему закрытию за указанный интервал.\n"
    "• Оборот ×3 — за свечу прошло втрое больше USDT, чем обычно.\n"
    "• Интенсивность ×2 — порог превышен вдвое. Это не вероятность роста.\n"
    "• Нейтральный сигнал не указывает направление.\n\nДавность считают от закрытия свечи."
)
FUTURES_TERMS = (
    "📊 Фьючерсные показатели\n\n• OI — объём открытых контрактов в базовом активе.\n"
    "• Δ OI — изменение за 5 минут.\n• Funding — ставка финансирования бессрочного контракта.\n"
    "• Базис — разница между Perpetual и Spot в процентах к Spot.\n\n"
    "У каждого значения есть собственное время обновления."
)
FORMULA_TERMS = (
    "📐 Пять детекторов\n\n• Цена — изменение между двумя закрытиями в процентах.\n"
    "• Оборот — отношение к среднему предыдущих свечей.\n• Пробой — закрытие за границей с отступом в долях ATR14.\n"
    "• Диапазон — отношение истинного диапазона к обычному.\n"
    "• Совпадение — цена, оборот и ликвидность одновременно.\n\nATR14 измеряет типичный размах цены за 14 свечей."
)
FRESHNESS_TERMS = (
    "🕒 Актуальность движения\n\nПовторное подтверждение той же свечной серии не создаёт отдельный алерт. "
    "Обновление приходит при новом детекторе, интервале или усилении.\n\n"
    "Срок зависит от типа и интервала. После завершения движения следующий независимый сигнал начинает новое движение."
)
DELIVERY_TERMS = (
    "⏱ Срок доставки\n\nДля списка и значимых обновлений цель — 60 секунд от закрытия свечи до подтверждения Telegram.\n\n"
    "Первый сигнал вне списка идёт в общем потоке. Автоотбор влияет только на следующие сигналы. "
    "Подтверждение означает приём Telegram, а не прочтение."
)
COMMAND_HELP = {
    "list": (
        "☰ Список\n\n/watchlist — открыть список\n/addcoin — закрепить\n/removecoin — снять закрепление\n"
        "/setlist spot/BTC,linear/ETH — заменить ручной список\n/clearlist — очистить закрепления\n\n"
        "Старые /radar_top и /radar_custom ведут к актуальному охвату."
    ),
    "alerts": (
        "☰ Алерты\n\n/alerts on или off — алерты\n/mute linear/SOL 60 — пауза на час\n"
        "/unmute linear/SOL — снять паузу\n/unmute all — снять все\n/detectors — выбор уведомлений\n"
        "/digest on или off — подписка\n/sample_alert — пример"
    ),
    "settings": (
        "☰ Настройки\n\n/profiles — список профилей\n/profile normal — обычный профиль\n/set — параметры\n"
        "/set price_3m 2.5 — порог только для 3m\n/set price_move_min 2.5 — сразу для четырёх интервалов\n/cancel — отменить ввод"
    ),
    "data": (
        "☰ Данные\n\n/terms — пояснения\n/diagnostics — состояние системы\n/event — открыть историю\n"
        "/event <ID> — выбранное событие\n/enrichment on или off — контекст\n/derivatives spot/BTC — фьючерсы\n\n"
        "/resetbase и /resetallbase устарели."
    ),
}
