"""Pure Telegram views for owner settings, versioned events and episode decisions."""

from __future__ import annotations

import re
from math import isfinite
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, ReplyKeyboardMarkup

from .config import TIMEFRAMES, OwnerSettings
from .detector_config import FAMILIES, effective_parameters
from .detectors import freshness
from .enrichment import freshness as metric_freshness
from .market import RadarResult
from .storage import Snapshot
from .telegram_views import (
    FAMILY,
    METRIC,
    PROFILE,
    amount,
    event_summary,
    keyboard,
    local_amount,
    settings_summary,
    short_market,
    utc_clock,
    when,
)

SAMPLE_SYMBOL = "SOLUSDT"


def market_label(settings: OwnerSettings) -> str:
    return "Spot USDT" if settings.bybit_category == "spot" else "USDT Perpetual"


def settings_text(snapshot: Snapshot) -> str:
    return settings_summary(snapshot)


def menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            ["📊 Статус", "📡 Радар"],
            ["🗂 История", "📋 Дайджест"],
            ["⚙️ Настройки", "❔ Помощь"],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def settings_keyboard(snapshot: Snapshot) -> InlineKeyboardMarkup:
    return keyboard(
        [
            [("🔔 Уведомления", "ui:alerts"), ("🎚 Профили", "ui:profiles")],
            [("Пороги", "ui:parameters"), ("Детекторы", "ui:detector_activity")],
            [("Монеты", "ui:instruments"), ("Рынки и фильтры", "ui:radarfilters:settings")],
            [("Фьючерсы", "ui:enrichment"), ("Карточка и ввод", "ui:card")],
        ]
    )


def detectors_keyboard(snapshot: Snapshot) -> InlineKeyboardMarkup:
    return keyboard(
        [
            [
                (
                    ("Включены: " if family in snapshot.settings.alert_detectors else "Выключены: ")
                    + FAMILY[family],
                    f"detector:{family}:{'off' if family in snapshot.settings.alert_detectors else 'on'}:{snapshot.revision}",
                )
            ]
            for family in FAMILIES
        ],
        back="settings",
    )


def detector_activity_keyboard(snapshot: Snapshot) -> InlineKeyboardMarkup:
    return keyboard(
        [
            [
                (
                    ("✓ " if family in snapshot.settings.active_detectors else "○ ") + FAMILY[family],
                    f"ui:active:{family}:{'off' if family in snapshot.settings.active_detectors else 'on'}:{snapshot.revision}",
                )
            ]
            for family in FAMILIES
        ]
        + [[("Уведомления по семействам", "ui:detectors")]],
        back="settings",
    )


def profiles_keyboard() -> InlineKeyboardMarkup:
    return keyboard(
        [[(PROFILE[name], "ui:profile:" + name)] for name in ("normal", "conservative", "sensitive")],
        back="settings",
    )


def history_keyboard(events: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    return keyboard(
        [
            [
                (
                    f"{when(e['market_observation_ms'])} · {e['symbol']} · {e['timeframe']}",
                    "event:" + e["event_id"],
                )
            ]
            for e in events[:6]
        ]
    )


def event_keyboard(event: dict[str, Any], *, history_token: str | None = None) -> InlineKeyboardMarkup:
    rows = alert_keyboard(event["symbol"], event["market_type"]).inline_keyboard
    eid = event["event_id"]
    suffix = ":" + history_token if history_token else ""
    return InlineKeyboardMarkup(
        [
            rows[0],
            [
                InlineKeyboardButton(
                    "Подробности", callback_data=("ui:open:" if history_token else "event:") + eid + suffix
                ),
            ],
            [
                InlineKeyboardButton("Заглушить", callback_data="ui:eventmute:" + eid + suffix),
                InlineKeyboardButton("Ещё", callback_data="ui:eventmore:" + eid + suffix),
            ],
            [
                InlineKeyboardButton(
                    "← История",
                    callback_data="ui:returnhistory:" + history_token if history_token else "ui:history",
                )
            ],
        ]
    )


def independent_movement(event: dict[str, Any], reason: str) -> bool:
    return reason == "first_detection" and bool(event.get("rearm_from_complete_sources"))


def live_alert_keyboard(event: dict[str, Any]) -> InlineKeyboardMarkup:
    identity = event["event_id"]
    independent = independent_movement(event, event.get("notification_reason", "first_detection"))
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Открыть Bybit ↗" if independent else "📈 Открыть на Bybit ↗",
                    url=trade_url(event["symbol"], event["market_type"]),
                )
            ],
            [
                InlineKeyboardButton("📌 Закрепить", callback_data="al:pin:" + identity),
                InlineKeyboardButton("🔕 Заглушить", callback_data="al:mute:" + identity),
            ],
            [
                InlineKeyboardButton(
                    "Подробнее" if independent else "📋 Подробнее",
                    callback_data="ui:freshnessterms" if independent else "al:more:" + identity,
                )
            ],
        ]
    )


def alert_details_keyboard(
    event: dict[str, Any], back: str = "", *, legacy: bool = False
) -> InlineKeyboardMarkup:
    eid = event["event_id"]
    prefix = "ui:alertcard:"
    if event["detector_id"] == "breakout" and event["direction"] == "UP":
        header = [
            [
                InlineKeyboardButton("Подтверждения", callback_data=prefix + "confirm:" + eid),
                InlineKeyboardButton("Фьючерсы", callback_data=prefix + "futures:" + eid),
            ],
            [
                InlineKeyboardButton("Доставка", callback_data=prefix + "delivery:" + eid),
                InlineKeyboardButton("JSON", callback_data="ui:eventfile:" + eid),
            ],
        ]
        footer = []
    else:
        header = [
            [InlineKeyboardButton("Открыть Bybit ↗", url=trade_url(event["symbol"], event["market_type"]))]
        ]
        actions = [InlineKeyboardButton("Как читать", callback_data="ui:terms:" + eid)]
        context = event.get("enrichment") or {}
        if event["market_type"] == "spot" and (
            context.get("metrics") or spot_without_perpetual("spot", context)
        ):
            actions.append(InlineKeyboardButton("Фьючерсы", callback_data=prefix + "futures:" + eid))
        footer = [actions]
    if legacy:
        footer.extend(
            [
                [
                    InlineKeyboardButton(
                        "Монета", callback_data=f"al:coin:BYBIT:{event['market_type']}:{event['symbol']}"
                    )
                ],
                [InlineKeyboardButton("Карточка сигнала (JSON)", callback_data="ui:eventfile:" + eid)],
            ]
        )
    return InlineKeyboardMarkup(
        header
        + [
            [
                InlineKeyboardButton("📌 Закрепить", callback_data=prefix + "pin:" + eid),
                InlineKeyboardButton("🔕 Заглушить", callback_data=prefix + "mute:" + eid),
            ]
        ]
        + footer
        + [[InlineKeyboardButton("← Назад", callback_data=back or "ui:alertback:" + eid)]]
    )


def enrichment_keyboard(snapshot: Snapshot) -> InlineKeyboardMarkup:
    enabled = snapshot.settings.enrichment_enabled
    keys = [key for key in snapshot.settings.instruments() if key.startswith("spot/")][:5] or [
        "spot/BTCUSDT",
        "spot/ETHUSDT",
        "spot/SOLUSDT",
    ]
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Выключить контекст" if enabled else "Включить контекст",
                    callback_data="enrichment:" + ("off" if enabled else "on"),
                ),
                InlineKeyboardButton("Обновить", callback_data="enrichment:status"),
            ],
            *[[InlineKeyboardButton(key, callback_data="derivatives:" + key)] for key in keys],
            [InlineKeyboardButton("← Настройки", callback_data="ui:settings")],
        ]
    )


def event_text(event: dict[str, Any], now_ms: int) -> str:
    metrics = "\n".join(
        f"{METRIC.get(key, key)}: {amount(value)} {'×' if event['units'][key] == 'ratio' else event['units'][key]}"
        for key, value in event["metrics"].items()
    )
    context = event.get("enrichment", {"state": "UNAVAILABLE"})
    optional = "\n" + enrichment_text(context, now_ms) if context.get("metrics") else ""
    return (
        event_summary(event, now_ms)
        + "\n\n🔎 Подробности исходного наблюдения\n"
        + metrics
        + f"\nЦена отсчёта: {amount(event['reference_price'])} USDT"
        + f"\nПрофиль: {PROFILE.get(event['profile'], event['profile'])}; версия настроек {event['settings_revision']}"
        + f"\nВерсия детектора: {event['detector_version']}; версия события {event['revision']}"
        + f"\n\nEvent ID: {event['event_id']}\nEpisode ID: {event['episode_id']}"
        + "\nПоказатели сигнала и сведения об источнике доступны файлом."
        + optional
    )


def enrichment_text(value: dict[str, Any], now_ms: int) -> str:
    states = {
        "DISABLED": "выключен",
        "UNAVAILABLE": "недоступен",
        "N/A": "не применяется",
        "FRESH": "свежий",
        "STALE": "устарел",
        "PARTIAL": "неполный",
        "MISSING": "нет данных",
        "COMPLETE": "полный",
    }
    names = {
        "open_interest_base": "Открытый интерес",
        "funding_rate_pct": "Funding",
        "next_funding_ms": "Следующий funding",
        "snapshot_basis_pct": "Разница Spot/Perpetual",
        "oi_change_pct_5min": "Изменение OI за 5 мин",
        "oi_change_base_5min": "Изменение OI в монетах за 5 мин",
    }
    lines = ["🧩 Дополнительный контекст деривативов: " + states.get(value["state"], value["state"])]
    if value.get("metrics"):
        lines.append(f"{value['spot_instrument']} ↔ {value['perpetual_instrument']}")
        for name, metric in value["metrics"].items():
            state = metric_freshness(metric, now_ms)
            if (
                metric.get("unit") == "UTC_MS"
                and metric.get("value") is not None
                and metric["value"] <= now_ms
            ):
                state = "STALE"
            text = when(metric["value"]) if metric.get("unit") == "UTC_MS" else amount(metric.get("value"))
            unit = (
                metric.get("base_asset", "")
                if metric.get("unit") == "BASE"
                else ""
                if metric.get("unit") == "UTC_MS"
                else metric.get("unit", "")
            )
            lines.append(f"\n• {names.get(name, name)}: {text} {unit} · {states.get(state, state)}")
            lines.append(
                f"Источник {metric['source']}, рынок {when(metric.get('market_observation_ms'))}, доступно {when(metric.get('available_at_ms'))}"
            )
        lines.append(
            "Basis — разница двух снимков цен, не одновременные сделки. Контекст не участвует в срабатывании детекторов."
        )
    return "\n".join(lines)


def signed_pct(value: float, places: int = 2) -> str:
    sign = "+" if value >= 0 else "−"
    return sign + local_amount(abs(round(value, places))) + "%"


def alert_family(event: dict[str, Any]) -> str:
    family, direction = event["detector_id"], event["direction"]
    if family == "price":
        return {"UP": "Рост цены", "DOWN": "Снижение цены"}.get(direction, FAMILY[family])
    if family == "breakout":
        return {
            "UP": "Пробой локального максимума",
            "DOWN": "Пробой локального минимума",
        }.get(direction, FAMILY[family])
    if family == "composite":
        return {"UP": "Рост со всплеском оборота", "DOWN": "Падение со всплеском оборота"}.get(
            direction, FAMILY[family]
        )
    return FAMILY.get(family, family)


def alert_liquidity(event: dict[str, Any]) -> float | None:
    source = event.get("source_context") or {}
    value = event["metrics"].get("liquidity_24h", source.get("alert_candle", {}).get("liquidity_24h"))
    if value is None:
        ticker = source.get("ticker") or {}
        value = ticker.get("values", {}).get("turnover24h")
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) and number >= 0 else None


def alert_detail_text(event: dict[str, Any], receipt: dict[str, Any] | None = None) -> str:
    market = short_market(event["market_type"])
    metrics = event["metrics"]
    if event["detector_id"] != "breakout" or event["direction"] != "UP":
        return compact_alert_detail(event, market, receipt or {})
    rows = [
        f"📋 {event['symbol']} · {market}",
        f"{alert_family(event)} · {event['timeframe']}",
        "",
    ]
    if (price := event.get("candle_close")) is not None:
        rows.append(f"• Цена закрытия — {local_amount(price)} USDT")
    for key, value in metrics.items():
        unit = event.get("units", {}).get(key, "")
        shown = local_amount(value, compact=unit == "USDT")
        shown = "×" + shown if unit == "ratio" else f"{shown} {unit}".rstrip()
        rows.append(f"• {METRIC.get(key, key)} — {shown}")
    context = (event.get("source_context") or {}).get("higher_timeframes") or {}
    if context:
        rendered = " · ".join(f"за {tf} {signed_pct(bar['change_pct'])}" for tf, bar in context.items())
        rows.extend(["", "📊 Контекст", f"• {rendered.capitalize()}"])
    initial = utc_clock(event["reference_time_ms"])
    observed = utc_clock(event["market_observation_ms"])
    rows += [
        "",
        f"🕒 Начало и сигнал · {observed}"
        if initial == observed
        else f"🕒 Начало · {initial} · сигнал · {observed}",
    ]
    return "\n".join(rows)


def compact_alert_detail(event: dict[str, Any], market: str, receipt: dict[str, Any]) -> str:
    metrics = event["metrics"]
    timeframe, family = event["timeframe"], event["detector_id"]
    context = receipt.get("card_context") or {}
    candle = (event.get("source_context") or {}).get("alert_candle") or {}
    change = metrics.get("price_return", candle.get("price_return"))
    price = event.get("candle_close")
    ratio = metrics.get("turnover_ratio", candle.get("turnover_ratio"))
    limit = metrics.get("price_threshold")
    label = "Рост" if event["direction"] == "UP" else "Снижение"
    rows = [
        f"📋 {event['symbol']} · {market}",
        f"Свеча закрыта в {utc_clock(event['market_observation_ms'])}",
        "",
    ]
    strength = f"• Интенсивность ×{local_amount(round(event['strength'], 2))}"
    reason = (
        receipt.get("reason") if receipt.get("event_id", event["event_id"]) == event["event_id"] else None
    )
    if reason == "new_timeframe" and change is not None:
        frames = [tf for tf in TIMEFRAMES if tf in context.get("timeframes", ())]
        rows.append(f"• {label} {signed_pct(change)} за {timeframe}")
        if frames:
            rows.append("• Подтверждения " + " и ".join(frames))
    elif reason == "new_detector" and ratio is not None:
        rows.append(f"• Добавился детектор: {alert_family(event).lower()} · оборот ×{local_amount(ratio)}")
        if change is not None:
            rows.append(f"• {label} {signed_pct(change)} за {timeframe}")
    elif reason == "strengthening":
        previous = context.get("previous_strength")
        if isinstance(previous, (int, float)):
            strength = f"• Интенсивность ×{local_amount(round(previous, 2))} → ×{local_amount(round(event['strength'], 2))}"
        rows.append(strength)
        if change is not None:
            rows.append(f"• {label} {signed_pct(change)} за {timeframe}")
    elif family == "breakout" and price is not None and "range_low" in metrics:
        rows.extend(
            [f"• Закрытие {local_amount(price)} USDT ниже {local_amount(metrics['range_low'])}", strength]
        )
    elif (
        family == "turnover"
        and {"turnover", "turnover_mean", "turnover_threshold"} <= metrics.keys()
        and ratio is not None
    ):
        rows.extend(
            [
                f"• {local_amount(metrics['turnover'], compact=True)} против {local_amount(metrics['turnover_mean'], compact=True)} USDT",
                f"• Оборот ×{local_amount(ratio)} · порог ×{local_amount(metrics['turnover_threshold'])}",
            ]
        )
    elif (
        family == "volatility"
        and {"true_range", "true_range_mean", "volatility_ratio", "volatility_threshold"} <= metrics.keys()
    ):
        rows.extend(
            [
                f"• Размах {local_amount(metrics['true_range'])} против {local_amount(metrics['true_range_mean'])} USDT",
                f"• Диапазон ×{local_amount(metrics['volatility_ratio'])} · порог ×{local_amount(metrics['volatility_threshold'])}",
            ]
        )
    elif family == "composite" and change is not None and limit is not None and ratio is not None:
        rows.append(f"• {label} {local_amount(abs(change))}% при пороге {local_amount(limit)}%")
        if "turnover_threshold" in metrics:
            rows.append(
                f"• Оборот ×{local_amount(ratio)} при пороге ×{local_amount(metrics['turnover_threshold'])}"
            )
    else:
        if change is not None:
            rows.append(
                f"• Цена {signed_pct(change)} за {timeframe}"
                + (f" · порог {local_amount(limit)}%" if limit is not None else "")
            )
        interest = (event.get("enrichment") or {}).get("metrics", {}).get("open_interest_base", {})
        if interest and metric_freshness(interest, event["available_at_ms"]) != "FRESH":
            rows.append("• OI не обновился к закрытию")
        else:
            rows.append(strength)
        if price is not None and price < 0.1:
            rows.append(f"• Цена {local_amount(price)} USDT")
    return "\n".join([*rows, "", "Снимок на момент сигнала."])


def alert_derivatives(event: dict[str, Any], now_ms: int) -> list[str]:
    metrics = (event.get("enrichment") or {}).get("metrics") or {}
    if not metrics:
        return []
    if event["market_type"] == "spot":
        return ["", "Есть дополнительный контекст деривативов — в подробностях."]
    interest = metrics.get("open_interest_base", {})
    funding = metrics.get("funding_rate_pct", {})
    basis = metrics.get("snapshot_basis_pct", {})
    change = metrics.get("oi_change_pct_5min", {})
    current = [
        item for item in (interest, funding, basis, change) if metric_freshness(item, now_ms) == "FRESH"
    ]
    if not current:
        return []
    clock = utc_clock(max(item["market_observation_ms"] for item in current))
    rows = ["", f"📊 Фьючерсы · {clock}"]
    if metric_freshness(interest, now_ms) == "FRESH":
        suffix = f" ({signed_pct(change['value'])} за 5m)" if change in current else ""
        rows.append(
            f"• OI — {local_amount(interest['value'], compact=True)} {interest.get('base_asset', '')}{suffix}"
        )
    elif interest or funding:
        rows.append("• OI — нет свежих данных")
    if funding in current:
        rows.append(f"• Funding — {signed_pct(funding['value'], places=8)}")
    if basis in current:
        rows.append(f"• Базис — {signed_pct(basis['value'])}")
    return rows


def spot_without_perpetual(category: str, context: dict[str, Any]) -> bool:
    return category == "spot" and (
        context.get("state") == "N/A"
        or context.get("reason") in ("PERPETUAL_MISSING", "AMBIGUOUS_ASSET_IDENTITY")
    )


def notification_text(event: dict[str, Any], candidate: dict[str, Any], now_ms: int) -> str:
    episode = candidate["episode_snapshot"]
    reason = candidate["reason"]
    family, direction = event["detector_id"], event["direction"]
    change = (
        "🔄"
        if reason != "first_detection"
        else {"UP": "🟢", "DOWN": "🔴", "NEUTRAL": "🟡"}.get(direction, "🟡")
    )
    source = event.get("source_context") or {}
    candle = source.get("alert_candle") or {}
    metrics = event["metrics"]
    price_return = metrics.get("price_return", candle.get("price_return"))
    turnover = metrics.get("turnover_ratio", candle.get("turnover_ratio"))
    headline = (
        f"×{local_amount(round(turnover, 2))}"
        if family == "turnover" and turnover is not None
        else signed_pct(price_return)
        if price_return is not None
        else ""
    )
    timeframe = event["timeframe"]
    first = f"{change} {event['symbol']}" + (f"   {headline}" if headline else "") + f" · {timeframe}"
    price = event.get("candle_close")
    price_line = short_market(event["market_type"]) + (
        f" · {local_amount(price)} USDT" if price is not None else " · цена закрытия неизвестна"
    )
    confirmed = {"UP": "Рост подтвердился", "DOWN": "Снижение подтвердилось"}.get(
        direction, "Движение подтвердилось"
    )
    titles = {
        "new_timeframe": f"{confirmed} на {timeframe}",
        "new_detector": "Рост подтвердился оборотом"
        if direction == "UP" and family == "turnover"
        else "Подтверждение другим детектором",
        "strengthening": {"UP": "Рост усилился", "DOWN": "Снижение усилилось"}.get(
            direction, "Движение усилилось"
        ),
    }
    independent = independent_movement(event, reason)
    title = (
        "Новое движение цены"
        if independent and family == "price"
        else titles.get(reason, alert_family(event))
    )
    lines = [first, price_line, "", "⚡ " + title]
    previous = episode.get("last_notified")
    if independent:
        lines.append("• Предыдущее движение завершено")
    elif reason == "strengthening" and previous:
        lines.append(
            f"• Было ×{local_amount(round(previous['strength'], 2))} · начало в {utc_clock(episode['started_ms'])}"
        )
    elif reason in ("new_timeframe", "new_detector"):
        context = candidate.get("card_context", {})
        origin = context.get("origin_family") if reason == "new_detector" else None
        origin_label = (
            alert_family({"detector_id": origin, "direction": context.get("origin_direction")}).lower()
            if origin
            else ""
        )
        lines.append(
            f"• Начало — {utc_clock(episode['started_ms'])}" + (f" · {origin_label}" if origin_label else "")
        )
    if (threshold := metrics.get("price_threshold")) is not None:
        turnover_floor = metrics.get("turnover_threshold")
        suffix = (
            f" · оборота — ×{local_amount(turnover_floor)}"
            if family == "composite" and turnover_floor is not None
            else ""
        )
        lines.append(f"• Порог цены — {local_amount(threshold)}%{suffix}")
    if family == "breakout":
        boundary = metrics.get("range_high" if direction == "UP" else "range_low")
        if boundary is not None:
            label = "Верхняя" if direction == "UP" else "Нижняя"
            lines.append(f"• {label} граница — {local_amount(boundary)} USDT")
    if family == "turnover" and "turnover" in metrics:
        lines.append(f"• Оборот свечи — {local_amount(metrics['turnover'], compact=True)} USDT")
        lines.append(f"• Обычно — {local_amount(metrics['turnover_mean'], compact=True)} USDT")
    if family == "volatility" and "true_range" in metrics:
        lines.append(
            f"• Диапазон — {local_amount(metrics['true_range'])} USDT при норме {local_amount(metrics['true_range_mean'])}"
        )
    if direction == "NEUTRAL":
        lines.append("• Направление не определено")
        if family == "turnover" and price_return is not None:
            lines.append(f"• Цена {signed_pct(price_return)} за {timeframe}")
    lines.append(f"• Интенсивность — ×{local_amount(round(event['strength'], 2))} от порога")
    if turnover is not None:
        lines.append(f"• Оборот — ×{local_amount(round(turnover, 2))} от обычного")
    if (liquidity := alert_liquidity(event)) is not None:
        lines.append(f"• За 24ч — {local_amount(liquidity, compact=True)} USDT")
    lines += alert_derivatives(event, now_ms)
    valid = {
        value["timeframe"]
        for value in episode["confirmations"].values()
        if freshness(value, now_ms) == "FRESH" and value["settings_revision"] == event["settings_revision"]
    }
    timeframes = [tf for tf in TIMEFRAMES if tf in valid]
    if timeframes:
        prefix = "✓ Подтверждено на " if len(timeframes) == 2 else "✓ Подтверждение · "
        lines.extend(["", prefix + " и ".join(timeframes)])
    observed = event["market_observation_ms"]
    age = max(0, (now_ms - observed) // 1000)
    elapsed = f"{age} с" if age < 60 else f"{age // 60} мин {age % 60} с"
    lines.append(f"🕒 {utc_clock(observed)} · {elapsed} назад")
    return "\n".join(lines)


def notification_entities(text: str) -> list[MessageEntity]:
    """Emphasize signal values without rewriting or interpreting the plain text."""
    labels = {
        METRIC[key] for key in ("price_return", "turnover_ratio", "breakout_distance", "volatility_ratio")
    }
    entities = []
    offset = 0
    for line in text.splitlines(keepends=True):
        raw = line.rstrip("\r\n")
        if offset == 0 and raw.startswith(("🟢 ", "🔴 ", "🟡 ", "🔄 ")):
            entities.append(
                MessageEntity(
                    MessageEntity.BOLD,
                    len(raw[:2].encode("utf-16-le")) // 2,
                    len(raw[2:].encode("utf-16-le")) // 2,
                )
            )
        prefix, separator, value = raw.partition(" — " if " — " in raw else ": ")
        metric = prefix.startswith("• ") and prefix[2:] in (labels | {"Оборот", "За 24ч", "Порог цены"})
        if separator and (metric or prefix.removeprefix("• ") == "Интенсивность"):
            number = re.split(r" от | · ", value, maxsplit=1)[0]
            if re.fullmatch(r"[×+−\-]?\d[\d., eE+\-]*(?:(?:тыс[.,]|млн|млрд) )?(?:%|×|USDT)?", number):
                entities.append(
                    MessageEntity(
                        MessageEntity.BOLD,
                        offset + len((prefix + separator).encode("utf-16-le")) // 2,
                        len(number.encode("utf-16-le")) // 2,
                    )
                )
        offset += len(line.encode("utf-16-le")) // 2
    return entities


def trade_url(symbol: str, category: str) -> str:
    if category == "linear":
        return f"https://www.bybit.com/trade/usdt/{symbol}"
    return f"https://www.bybit.com/trade/spot/{symbol[:-4]}/USDT"


def alert_keyboard(symbol: str, category: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"Bybit {symbol}", url=trade_url(symbol, category))],
            [
                InlineKeyboardButton("🔕 1h", callback_data=f"al:mute:BYBIT:{category}:{symbol}:3600"),
                InlineKeyboardButton("🔕 24h", callback_data=f"al:mute:BYBIT:{category}:{symbol}:86400"),
            ],
            [InlineKeyboardButton("Монета", callback_data=f"al:coin:BYBIT:{category}:{symbol}")],
        ]
    )


def quote_text(symbol: str, quote: dict[str, Any], settings: OwnerSettings) -> str:
    periods = quote.get("effective_settings", {}).get(
        "sma_periods", effective_parameters(settings)["turnover_lookback"]
    )
    return (
        f"{symbol} · {market_label(settings)}\nЦена: {amount(quote['price'])} USDT"
        + f"\nTF {quote['signal_timeframe']} · {quote['price_change_tf']:+.1f}%"
        + f"\nОборот свечи: {amount(quote['current_tf_turnover'], compact=True)} USDT"
        + f"\nСредний оборот ({int(periods)} свечей): {amount(quote['sma_tf_turnover'], compact=True)} USDT"
        + f"\nВсплеск оборота: ×{amount(quote['turnover_spike_ratio'])}"
        + f"\nОборот 24ч: {amount(quote['turnover24h'], compact=True)} USDT"
        + "\nСовпадение цены и оборота: "
        + ("условия выполнены" if quote["meets_signal"] else "не все пороги достигнуты")
    )


def sample_alert_text(snapshot: Snapshot) -> str:
    s = snapshot.settings
    values = effective_parameters(s)
    timeframe = s.signal_timeframe
    price_floor = values[f"price_{timeframe}"]
    turnover_floor = values["turnover_ratio"]
    price = max(3.60, price_floor + min(0.6, price_floor * 0.2))
    spike = max(3.6, turnover_floor + min(0.6, turnover_floor * 0.2))
    threshold = min(price / values[f"price_{timeframe}"], spike / values["turnover_ratio"])
    liquidity = max(s.liquidity_floor_24h, 284_600_000.0)
    return (
        f"🧪 Пример · данные условные\n\n🟢 {SAMPLE_SYMBOL} +{price:.2f}% · {timeframe}\n".replace(".", ",")
        + f"{short_market(s.bybit_category)} · 148,32 USDT\n\n⚡ Рост со всплеском оборота\n"
        f"• Интенсивность ×{local_amount(round(threshold, 2))} от порога\n"
        f"• Оборот ×{local_amount(round(spike, 2))} от обычного\n• За 24ч — {local_amount(liquidity, compact=True)} USDT\n\n"
        f"✓ Подтверждение на {timeframe}\n🕒 15:00 UTC · 10 с назад\n\nПример не меняет ваши настройки."
    )


def status_text(snapshot: Snapshot, result: RadarResult, enabled: bool) -> str:
    s = snapshot.settings
    return (
        "📊 Радар Bybit\n"
        f"Мгновенные уведомления: {'включены' if enabled else 'выключены'}\n"
        "Активные расчёты: "
        + (", ".join(FAMILY[f] for f in s.active_detectors) or "выключены")
        + "\nДетекторы для уведомлений: "
        + (", ".join(FAMILY[f] for f in s.alert_detectors) or "нет")
        + (
            f"\nОграничений служебной оценки совпадений: {len(result.errors)}. Подробнее — «Разбор совпадений»."
            if result.errors
            else ""
        )
    )


TERMS = (
    "Совпадение цены и оборота (composite): движение цены + всплеск оборота + ликвидность.\n"
    "Движение цены — изменение close относительно previous close закрытой свечи.\n"
    "Оборот — объём в USDT; объём в базовом asset имеет другую единицу.\n"
    "Спайк — оборот текущей закрытой свечи / средний оборот предыдущих candles.\n"
    "Ликвидность — оборот инструмента за 24 часа.\n"
    "TF определяет размер свечи; 1m/3m/5m/15m поступают одновременно через WebSocket.\n"
    "Служебная сводка обновляется отдельно от сигналов WebSocket; выбранные TF/рынок определяют только карточку.\n"
    "Universe основан на metadata/liquidity; watchlist имеет market identity и отдельный multiplier.\n"
    "Price impulse: abs(close/previous close−1)×100 ≥ threshold TF.\n"
    "Turnover spike: текущий оборот / среднее предыдущего lookback ≥ ratio; NEUTRAL.\n"
    "Range breakout: close выше/ниже предыдущего range с buffer×ATR14; ATR14 — среднее предыдущих14 true ranges.\n"
    "Volatility expansion: текущий true range / среднее предыдущих ranges ≥ ratio; NEUTRAL.\n"
    "Текущая candle исключается из baseline. Strength — отношение интенсивности к threshold; composite берёт минимум price/spike strength.\n"
    "Profiles меняются только кнопкой владельца; custom thresholds сохраняются при обновлении. Telegram selection не выключает history.\n"
    "Episodes объединяют instrument/market/direction; новый detector/TF либо strength×1.5 дают уведомление. Coalesce2s; re-arm после2 полных non-signal bars.\n"
    "Freshness считается от market time: обычно fresh1TF/expire2TF; breakout2TF/4TF. Retry/receipt не освежают event.\n"
    "Положительное/отрицательное движение описывает рынок.\n"
    "Radar не даёт торговых полномочий и не использует trading API credentials."
    "\nDerivatives context optional: OI linear в BASE (обе стороны), funding в %, next funding UTC ms, basis в % по Spot/Perpetual price snapshots."
    "\nMissing/stale context не блокирует detectors; события сохраняют context, доступный до observation cutoff."
)
