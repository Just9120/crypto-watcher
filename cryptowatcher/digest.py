"""UTC-period digest from shared history with independent durable Telegram delivery."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

from .events import History, identity
from .storage import Store, read_transaction

MINUTE = 60_000
CARD_FIELDS = (
    "start_ms",
    "end_ms",
    "event_count",
    "active_instruments",
    "market_totals",
    "groups",
    "most_active_instruments",
    "strongest_by_direction",
    "turnover",
    "ongoing_episodes",
    "watchlist",
)


def aggregate(store: Store, start: int, end: int, now: int) -> dict[str, Any]:
    with read_transaction(store):
        return _aggregate(store, start, end, now)


def _aggregate(store: Store, start: int, end: int, now: int) -> dict[str, Any]:
    period = " FROM radar_digest_signal WHERE observed_ms>=? AND observed_ms<?"

    def rows(query: str) -> list[dict[str, Any]]:
        return [dict(row) for row in store.db.execute(query, (start, end))]

    groups = rows(
        "SELECT market, detector, count(DISTINCT episode_id) AS events, "
        "count(DISTINCT instrument) AS instruments"
        + period
        + " GROUP BY market, detector ORDER BY market, detector"
    )
    count = store.db.execute(
        "SELECT count(DISTINCT episode_id), count(DISTINCT instrument)" + period, (start, end)
    ).fetchone()
    ranked = (
        "SELECT episode_id, instrument, direction, max(strength) AS strength, count(*) AS events" + period
    )
    order = " GROUP BY episode_id,instrument,direction ORDER BY strength DESC, episode_id LIMIT 5"
    strongest = rows(ranked + order)
    directions = {
        direction: rows(ranked + f" AND direction='{direction}'" + order) for direction in ("UP", "DOWN")
    }
    turnover = rows(
        "SELECT instrument, max(turnover_ratio) AS ratio"
        + period
        + " AND turnover_ratio IS NOT NULL GROUP BY instrument ORDER BY ratio DESC, instrument LIMIT 5"
    )
    activity = rows(
        "SELECT instrument, count(DISTINCT episode_id) AS events"
        + period
        + " GROUP BY instrument ORDER BY events DESC, instrument LIMIT 5"
    )
    ongoing = [
        dict(row)
        for row in store.db.execute(
            "SELECT episode_id, json_extract(payload,'$.instrument') AS instrument, "
            "json_extract(payload,'$.direction') AS direction, strength FROM radar_movement "
            "WHERE state='ACTIVE' AND available_ms<=? ORDER BY strength DESC,episode_id LIMIT 5",
            (now,),
        )
    ]
    from .watchlist import Watchlist

    watchlist = Watchlist(store)
    settings = store.snapshot().settings
    manual = watchlist.grouped(watchlist.manual(settings, {}), {})
    automatic = watchlist.grouped(tuple(row.instrument for row in watchlist.automatic(settings, {}, now)), {})
    markets = rows(
        "SELECT market, count(DISTINCT episode_id) AS movements" + period + " GROUP BY market ORDER BY market"
    )
    return {
        "schema": "cryptowatcher.digest.v1",
        "start_ms": start,
        "end_ms": end,
        "snapshot_ms": now,
        "event_count": count[0],
        "episode_count": count[0],
        "population": "EPISODES_WITH_MEANINGFUL_UPDATES_IN_PERIOD",
        "groups_overlap": True,
        "active_instruments": count[1],
        "groups": groups,
        "strongest_episodes": strongest,
        "most_active_instruments": activity,
        "activity_metric": "UNIQUE_EPISODES",
        "ongoing_episodes": ongoing[:5],
        "strongest_by_direction": directions,
        "market_totals": markets,
        "watchlist": {"manual": list(manual), "automatic": list(automatic)},
        "turnover": turnover,
        "period": "[start,end)",
        "ongoing_at": "snapshot_ms",
    }


def text(snapshot: dict[str, Any]) -> str:
    from .telegram_views import DIRECTION, FAMILY, amount, market, when

    episode_mode = snapshot.get("activity_metric") == "UNIQUE_EPISODES"
    unit = "Эпизодов" if episode_mode else "Событий"
    lines = [
        f"📋 Дайджест · {when(snapshot['start_ms'])} — {when(snapshot['end_ms'])}",
        f"{unit}: {snapshot['event_count']} · инструментов: {snapshot['active_instruments']}",
        "Оба рынка; уникальные эпизоды со значимыми обновлениями за период."
        if episode_mode
        else "Оба рынка; сохранённые наблюдения включают исторические и без уведомлений.",
    ]
    if "market_totals" in snapshot:
        totals = {r["market"]: r["movements"] for r in snapshot["market_totals"]}
        lines.append(
            f"Движения по рынкам: Spot {totals.get('spot', 0)}, Perpetual {totals.get('linear', 0)}."
        )
    if listing := snapshot.get("watchlist"):
        lines.append(
            "Watchlist · закреплены: "
            + (", ".join(listing["manual"]) or "нет")
            + " · авто: "
            + (", ".join(listing["automatic"]) or "нет")
        )
    lines += [
        f"• {market(r['market'])} · {FAMILY.get(r['detector'], r['detector'])}: {r['events']} {'эпизодов' if episode_mode else 'событий'} / {r['instruments']} инструментов"
        for r in snapshot["groups"]
    ]
    if episode_mode:
        lines.append("Группы пересекаются: эпизод с несколькими детекторами входит в каждую группу один раз.")
    lines.append(
        "\n📊 Самые активные инструменты · число уникальных эпизодов:"
        if episode_mode
        else "\n📊 Самые активные инструменты · число сохранённых наблюдений:"
    )
    lines += [
        f"• {v['instrument']} · {v['events']}" for v in snapshot.get("most_active_instruments", [])
    ] or ["Нет наблюдений за период."]
    lines.append("\n📈 Самые сильные эпизоды периода:")
    lines += [
        f"• {e['instrument']} · {DIRECTION.get(e['direction'], e['direction'])} · интенсивность ×{amount(round(e['strength'], 2))} · значимых наблюдений {e['events']}"
        for e in snapshot["strongest_episodes"]
    ] or ["Нет эпизодов за период."]
    for direction, movements in snapshot.get("strongest_by_direction", {}).items():
        if movements:
            lines.append(
                ("Рост" if direction == "UP" else "Снижение")
                + ": "
                + ", ".join(f"{m['instrument']} ×{amount(round(m['strength'], 2))}" for m in movements)
            )
    if snapshot.get("turnover"):
        lines.append(
            "Всплески оборота: "
            + ", ".join(f"{m['instrument']} ×{amount(round(m['ratio'], 2))}" for m in snapshot["turnover"])
        )
    lines.append("\n⏳ Продолжающиеся эпизоды на момент сборки:")
    lines += [
        f"• {e['instrument']} · {DIRECTION.get(e['direction'], e['direction'])} · интенсивность ×{amount(round(e['strength'], 2))}"
        for e in snapshot["ongoing_episodes"]
    ] or ["Нет продолжающихся эпизодов."]
    return "\n".join(lines)


def duration(minutes: int) -> str:
    value, forms = (
        (minutes // 60, ("час", "часа", "часов"))
        if minutes % 60 == 0
        else (minutes, ("минута", "минуты", "минут"))
    )
    index = 2 if 11 <= value % 100 <= 14 else 0 if value % 10 == 1 else 1 if 2 <= value % 10 <= 4 else 2
    return f"{value} {forms[index]}"


def period_label(snapshot: dict[str, Any]) -> str:
    start, end = (
        datetime.fromtimestamp(snapshot[key] / 1000, timezone.utc) for key in ("start_ms", "end_ms")
    )
    fmt = "%H:%M" if start.date() == end.date() else "%d.%m %H:%M"
    return f"{start:{fmt}}–{end:{fmt}} UTC"


def overview(snapshot: dict[str, Any], *, scheduled: bool = False) -> str:
    from .telegram_views import amount, quantified

    def label(key: str) -> str:
        market, symbol = key.split("/", 1)
        return f"{symbol.removesuffix('USDT')} · {'Spot' if market == 'spot' else 'Perpetual'}"

    interval = duration(round((snapshot["end_ms"] - snapshot["start_ms"]) / MINUTE))
    count, active = snapshot["event_count"], snapshot["active_instruments"]
    totals = {row["market"]: row["movements"] for row in snapshot.get("market_totals", [])}
    title = "📋 Дайджест" if scheduled else "📋 Обзор рынка"
    lines = [
        f"{title} · {interval}" if count or scheduled else f"📋 Обзор за {interval}",
        period_label(snapshot) + (" · по расписанию" if scheduled else ""),
        "",
        (
            quantified(count, ("движение", "движения", "движений"))
            + " · "
            + quantified(active, ("инструмент", "инструмента", "инструментов"))
        )
        if count
        else "Значимых движений не обнаружено.",
        f"• Spot — {totals.get('spot', 0)} · Perpetual — {totals.get('linear', 0)}",
    ]
    for heading, values in (
        ("🟢 Рост по интенсивности", snapshot.get("strongest_by_direction", {}).get("UP", [])),
        ("🔴 Снижение", snapshot.get("strongest_by_direction", {}).get("DOWN", [])),
    ):
        if values:
            lines.extend(["", heading])
            lines.extend(
                f"• {label(row['instrument'])} — ×{amount(round(row['strength'], 2)).replace('.', ',')}"
                + (" от порога" if index == 0 else "")
                for index, row in enumerate(values[:3])
            )
    if turnover := snapshot.get("turnover"):
        lines.extend(["", "⚡ Оборот к обычному"])
        lines.extend(
            f"• {label(row['instrument'])} — ×{amount(round(row['ratio'], 2)).replace('.', ',')}"
            for row in turnover[:3]
        )
    if ongoing := snapshot.get("ongoing_episodes"):
        tokens = dict.fromkeys(row["instrument"].split("/", 1)[1].removesuffix("USDT") for row in ongoing)
        lines.extend(["", "🔄 Продолжаются " + " и ".join(tokens)])
    if watchlist := snapshot.get("watchlist"):
        size = len(watchlist["manual"]) + len(watchlist["automatic"])
        lines.append(
            f"⭐ Мой список · {size} из 10" if count or scheduled else f"• Мой список — {size} из 10"
        )
    return "\n".join(lines)


class Digest:
    def __init__(self, store: Store, chat_id: int) -> None:
        if chat_id != store.owner_id:
            raise ValueError("Digest target must be owner's private chat")
        self.store, self.chat_id, self.history = store, chat_id, History(store)
        self.lock = asyncio.Lock()

    def preference(self) -> dict[str, Any]:
        return self.history.get("digest-preferences", {"enabled": False})

    def configure(self, enabled: bool, now: int) -> None:
        step = self.store.snapshot().settings.digest_interval_min * MINUTE
        with self.store.db:
            self.cancel_pending("DIGEST_PREFERENCE_CHANGED" if enabled else "DIGEST_DISABLED", now)
            self.history.put(
                "digest-preferences",
                {
                    "enabled": enabled,
                    "interval_min": step // MINUTE,
                    "next_end_ms": (now // step + 1) * step,
                    "changed_ms": now,
                },
            )
            if enabled:
                self.history.put("target:telegram", {"state": "READY"})
            else:
                self.cancel_pending("DIGEST_DISABLED", now)

    @staticmethod
    def acknowledgement_unknown(candidate: dict[str, Any]) -> bool:
        return candidate["state"] == "IN_FLIGHT" or any(
            attempt.get("acknowledgement") == "UNKNOWN" for attempt in candidate["attempts"]
        )

    def finish_unknown(self, key: str, candidate: dict[str, Any], now: int, reason: str) -> None:
        snapshot = candidate.get("snapshot", {})
        candidate.update(
            state="UNKNOWN",
            completed_ms=now,
            reason=reason,
            card={field: snapshot[field] for field in CARD_FIELDS if field in snapshot},
        )
        candidate["attempts"][-1]["acknowledgement"] = "UNKNOWN"
        self.history.put("digest-outbox:" + candidate["delivery_id"], candidate)
        self.history.put(
            "digest-ack:last-unknown",
            {
                "state": "UNKNOWN",
                "delivery_id": candidate["delivery_id"],
                "at_ms": now,
                "reason": reason,
                **{field: snapshot[field] for field in ("start_ms", "end_ms") if field in snapshot},
            },
        )
        self.history.delete(key)

    def cancel_pending(self, reason: str, now: int) -> None:
        for key, binding in self.history.items("digest-pending:", 1):
            candidate = self.history.get("digest-outbox:" + binding["delivery_id"])
            if candidate is None:
                self.history.delete(key)
                continue
            if self.acknowledgement_unknown(candidate) and not self.lock.locked():
                self.finish_unknown(key, candidate, now, "PREVIOUS_ACK_UNKNOWN")
                continue
            candidate.update(state=reason, completed_ms=now)
            self.history.put("digest-outbox:" + candidate["delivery_id"], candidate)
            self.history.delete(key)

    def current(self, now: int) -> str:
        return text(self.current_snapshot(now))

    def current_snapshot(self, now: int) -> dict[str, Any]:
        interval = self.store.snapshot().settings.digest_interval_min * MINUTE
        return aggregate(self.store, now - interval, now + 1, now)

    def schedule(self, now: int) -> None:
        interval = self.store.snapshot().settings.digest_interval_min * MINUTE
        # Keep the current rolling window and the latest complete UTC period for restart.
        cutoff = now // interval * interval - interval
        with self.store.db:
            self.store.db.execute(
                "DELETE FROM radar_digest_signal WHERE event_id IN "
                "(SELECT event_id FROM radar_digest_signal WHERE observed_ms<? ORDER BY observed_ms LIMIT 256)",
                (cutoff,),
            )
            # Active movements have a one-hour maximum lifetime. Keep their signal cards
            # for at least that long even when the digest interval is shorter.
            card_cutoff = min(cutoff, now - 3_600_000)
            self.store.db.execute(
                "DELETE FROM runtime WHERE key IN (SELECT key FROM radar_service_expiry "
                "WHERE finished_ms<? ORDER BY finished_ms LIMIT 256)",
                (card_cutoff,),
            )
            self.store.db.execute(
                "DELETE FROM radar_signal_card WHERE event_id IN "
                "(SELECT event_id FROM radar_signal_card WHERE observed_ms<? ORDER BY observed_ms LIMIT 256)",
                (card_cutoff,),
            )
            self.store.db.execute(
                "DELETE FROM radar_movement WHERE episode_id IN (SELECT episode_id FROM radar_movement "
                "WHERE state='CLOSED' AND pending_id IS NULL AND available_ms<? ORDER BY available_ms LIMIT 256)",
                (card_cutoff,),
            )
        pref = self.preference()
        if not pref["enabled"]:
            return
        step = self.store.snapshot().settings.digest_interval_min * MINUTE
        if pref.get("interval_min") != step // MINUTE:
            self.configure(True, now)
            return
        if now < pref["next_end_ms"]:
            return
        end = now // step * step
        delivery_id = identity(f"digest/{step}/{end - step}/{end}")
        with self.store.db:
            self.cancel_pending("SUPERSEDED_PERIOD", now)
            snapshot = aggregate(self.store, end - step, end, now)
            if self.history.get("digest-outbox:" + delivery_id) is None:
                self.history.put(
                    "digest-outbox:" + delivery_id,
                    {
                        "delivery_id": delivery_id,
                        "state": "PENDING",
                        "snapshot": snapshot,
                        "text": overview(snapshot, scheduled=True),
                        "attempts": [],
                        "next_attempt_ms": now,
                        "preference_changed_ms": pref["changed_ms"],
                    },
                )
                self.history.put("digest-pending:" + delivery_id, {"delivery_id": delivery_id})
            missed = (end - pref["next_end_ms"]) // step
            if missed:
                self.history.put(
                    "digest-skipped:" + delivery_id,
                    {
                        "from_end_ms": pref["next_end_ms"],
                        "through_end_ms": end - step,
                        "periods": missed,
                        "reason": "LATEST_PERIOD_AFTER_RESTART",
                    },
                )
            pref["next_end_ms"] = end + step
            self.history.put("digest-preferences", pref)

    async def send_due(self, bot: Any, now: int) -> None:
        from .telegram_views import keyboard

        async with self.lock:
            if not self.preference()["enabled"]:
                return
            for key, binding in self.history.items("digest-pending:", 1):
                candidate = self.history.get("digest-outbox:" + binding["delivery_id"])
                if candidate is None:
                    with self.store.db:
                        self.history.delete(key)
                    continue
                if self.acknowledgement_unknown(candidate):
                    with self.store.db:
                        self.finish_unknown(key, candidate, now, "PREVIOUS_ACK_UNKNOWN")
                    continue
                if (
                    candidate["next_attempt_ms"] > now
                    or self.history.get("target:telegram", {}).get("state") == "BLOCKED"
                ):
                    return
                with self.store.db:
                    candidate["state"] = "IN_FLIGHT"
                    candidate["attempts"].append({"at_ms": now, "result": "IN_FLIGHT"})
                    self.history.put("digest-outbox:" + candidate["delivery_id"], candidate)
                try:
                    message = await bot.send_message(
                        self.chat_id,
                        candidate["text"],
                        reply_markup=keyboard(
                            [
                                [
                                    ("Статистика", "ui:digeststats:" + candidate["delivery_id"]),
                                    ("Расписание", "ui:digestschedule:" + candidate["delivery_id"]),
                                ],
                                [("⭐ Мой список", "ui:watchlist")],
                            ],
                            back=None,
                        ),
                    )
                except TelegramError as exc:
                    candidate["attempts"][-1]["result"] = type(exc).__name__
                    with self.store.db:
                        if not isinstance(exc, (Forbidden, BadRequest, RetryAfter)):
                            self.finish_unknown(key, candidate, now, type(exc).__name__)
                            continue
                        candidate["state"] = "RETRY"
                        if isinstance(exc, (Forbidden, BadRequest)):
                            self.history.put(
                                "target:telegram",
                                {"state": "BLOCKED", "reason": type(exc).__name__, "at_ms": now},
                            )
                        else:
                            candidate["next_attempt_ms"] = now + int(float(exc.retry_after) * 1000)
                            candidate["attempts"][-1]["acknowledgement"] = "REJECTED_RATE_LIMIT"
                        current = self.preference()
                        if (
                            not current["enabled"]
                            or current["changed_ms"] != candidate["preference_changed_ms"]
                        ):
                            candidate.update(state="CANCELED_AFTER_FAILED_ATTEMPT", completed_ms=now)
                            self.history.delete(key)
                        self.history.put("digest-outbox:" + candidate["delivery_id"], candidate)
                    continue
                with self.store.db:
                    candidate["attempts"][-1].update(result="ACKNOWLEDGED", message_id=message.message_id)
                    current = self.preference()
                    snapshot = candidate.get("snapshot", {})
                    candidate["card"] = {field: snapshot[field] for field in CARD_FIELDS if field in snapshot}
                    candidate.update(
                        state="DELIVERED"
                        if current["enabled"] and current["changed_ms"] == candidate["preference_changed_ms"]
                        else "DELIVERED_PRIOR_PREFERENCE",
                        completed_ms=now,
                    )
                    self.history.put("digest-outbox:" + candidate["delivery_id"], candidate)
                    self.history.delete(key)

    def diagnostics(self) -> dict[str, Any]:
        return {
            "preferences": self.preference(),
            "pending": self.history.count("digest-pending:"),
            "last_unknown": self.history.get("digest-ack:last-unknown"),
            "target": self.history.get("target:telegram", {"state": "READY"}),
        }
