"""Durable Telegram attempts; network I/O occurs outside SQLite transactions."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Iterator
from contextlib import suppress
from typing import Any, Callable

from httpx import ConnectTimeout, PoolTimeout, ReadTimeout, WriteTimeout
from telegram import MessageEntity
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError, TimedOut

from .detectors import freshness
from .events import (
    PREFIX,
    TELEGRAM_ACK_SLO_KEY,
    TELEGRAM_OPEN,
    TELEGRAM_PENDING,
    TELEGRAM_PRIORITY,
    History,
    complete_telegram_candidate,
    telegram_pending_binding,
    telegram_pending_key,
)
from .priority_ack import ACK_LIMIT_MS as PRIORITY_ACK_SLO_MS
from .priority_ack import record as record_priority_ack
from .storage import RUNTIME_UPSERT, Store, encode

logger = logging.getLogger(__name__)
AUDIT_QUEUE_SIZE = 20
SEND_BATCH_SIZE = 20
NORMAL_SEND_RESERVE = 4
PRIORITY_RETRY_LOOKAHEAD_MS = 2_000
TIMEOUT_PHASES = (
    (PoolTimeout, "POOL"),
    (ConnectTimeout, "CONNECT"),
    (WriteTimeout, "WRITE"),
    (ReadTimeout, "READ"),
)


class TelegramDelivery:
    def __init__(
        self,
        store: Store,
        chat_id: int,
        renderer: Callable[[dict[str, Any], dict[str, Any], int], str],
        keyboard: Callable[[dict[str, Any]], Any],
        on_success: Callable[[str, int], None] | None = None,
        *,
        emphasis: Callable[[str], list[MessageEntity]] | None = None,
        audit_chat_id: int | None = None,
    ) -> None:
        if chat_id != store.owner_id:
            raise ValueError("Telegram target must be the owner's private chat")
        self.store, self.chat_id = store, chat_id
        self.history = History(store)
        self.renderer, self.keyboard = renderer, keyboard
        self.on_success = on_success
        self.emphasis = emphasis
        self.lock = asyncio.Lock()
        self.audit_chat_id = audit_chat_id if audit_chat_id != chat_id else None
        self.audit_pending: deque[tuple[str, dict[str, Any], int]] = deque()
        self.audit_task: asyncio.Task[None] | None = None

    def queue_audit(
        self, bot: Any, text: str, options: dict[str, Any], fresh_until_ms: int, clock: Callable[[], int]
    ) -> None:
        if self.audit_chat_id is None:
            return
        if len(self.audit_pending) >= AUDIT_QUEUE_SIZE:
            logger.warning("Telegram audit queue full; dropped audit copy")
            return
        self.audit_pending.append((text, options, fresh_until_ms))
        if self.audit_task is None or self.audit_task.done():
            self.audit_task = asyncio.create_task(self.drain_audit(bot, self.audit_chat_id, clock))

    async def drain_audit(self, bot: Any, chat_id: int, clock: Callable[[], int]) -> None:
        while self.audit_pending:
            text, options, fresh_until_ms = self.audit_pending.popleft()
            if clock() > fresh_until_ms:
                continue
            delay = 1.0
            try:
                await bot.send_message(chat_id, text, **options)
            except TelegramError as exc:
                logger.warning("Telegram audit copy failed: %s", type(exc).__name__)
                if isinstance(exc, RetryAfter):
                    delay = max(delay, float(exc.retry_after))
            await asyncio.sleep(delay)

    async def close_audit(self) -> None:
        if self.audit_task is not None:
            self.audit_task.cancel()
            with suppress(asyncio.CancelledError):
                await self.audit_task
        self.audit_pending.clear()

    def _predecessor(self, candidate: dict[str, Any]) -> dict[str, Any] | None:
        identity = candidate.get("priority_predecessor_id")
        record = self.history.get("outbox:telegram:" + identity) if identity else None
        return record if record and record["state"] in TELEGRAM_OPEN else None

    def finish(self, candidate: dict[str, Any], state: str, now_ms: int) -> None:
        complete_telegram_candidate(self.history, candidate, state, now_ms)
        episode = self.history.get("episode-head:" + candidate["episode_id"])
        if episode["pending_notification"] == candidate["delivery_id"]:
            predecessor = self._predecessor(candidate)
            episode["pending_notification"] = predecessor["delivery_id"] if predecessor else None
        if state.startswith("DELIVERED"):
            snapshot = candidate["episode_snapshot"]
            sequence = snapshot["notification_sequence"]
            previous = episode["last_notified"] or {}
            cutoff = previous.get("available_cutoff_ms", 0)
            if sequence > previous.get("notification_sequence", 0) and snapshot["available_at_ms"] >= cutoff:
                episode["last_notified"] = {
                    **candidate["notification_state"],
                    "delivery_id": candidate["delivery_id"],
                    "at_ms": now_ms,
                    "available_cutoff_ms": snapshot["available_at_ms"],
                    "notification_sequence": sequence,
                }
        episode["revision"] += 1
        episode["available_at_ms"] = now_ms
        self.history.save_movement(episode)

    def record_ack(self, candidate: dict[str, Any], state: str, close_ms: int, ack_ms: int) -> None:
        status: dict[str, Any] = {
            "state": state,
            "delivery_id": candidate["delivery_id"],
            "at": ack_ms / 1000,
            "priority": candidate.get("priority") is True,
        }
        if status["priority"]:
            deadline_ms = close_ms + PRIORITY_ACK_SLO_MS
            admitted_ms = candidate.get("priority_admitted_ms", close_ms)
            valid_clock = type(admitted_ms) is int and 0 < close_ms <= admitted_ms <= ack_ms
            late = valid_clock and ack_ms > deadline_ms
            previous_failure = next(
                (attempt["result"] for attempt in reversed(candidate["attempts"][:-1])),
                None,
            )
            slo = {
                "state": ("LATE" if late else "ON_TIME") if valid_clock else "INVALID_CLOCK",
                "close_ms": close_ms,
                "deadline_ms": deadline_ms,
                "ack_ms": ack_ms,
                "lag_ms": ack_ms - close_ms if valid_clock else None,
                "previous_attempt_result": previous_failure,
            }
            attempts = candidate["attempts"]
            first_ms = attempts[0].get("send_ms")
            last_ms = attempts[-1].get("send_ms")
            failed_request_ms = 0
            retry_wait_ms = 0
            retries_measured = True
            for previous, following in zip(attempts, attempts[1:]):
                sent, failed, retried = (
                    previous.get("send_ms"),
                    previous.get("failed_ms"),
                    following.get("send_ms"),
                )
                if not (
                    type(sent) is int
                    and type(failed) is int
                    and type(retried) is int
                    and sent <= failed <= retried
                ):
                    # A crash or a legacy attempt can leave the return time unknown.
                    retries_measured = False
                    break
                failed_request_ms += failed - sent
                retry_wait_ms += retried - failed
            slo.update(
                receipt_ms=candidate.get("priority_receipt_ms"),
                detection_ms=candidate.get("priority_detection_ms"),
                first_send_ms=first_ms,
                last_send_ms=last_ms,
                failed_request_ms=failed_request_ms if retries_measured else None,
                retry_wait_ms=retry_wait_ms if retries_measured else None,
                attempts=len(attempts),
            )
            candidate["ack_slo"] = status["ack_slo"] = slo
            totals = self.store.get_runtime(TELEGRAM_ACK_SLO_KEY, {})
            acknowledgement = {**slo, "delivery_id": candidate["delivery_id"]}
            totals.update(
                measured_acks=totals.get("measured_acks", 0) + int(valid_clock),
                acked_tracked_alerts=totals.get("acked_tracked_alerts", 0)
                + int(candidate.get("priority_admission_tracked") is True),
                late_acks=totals.get("late_acks", 0) + int(late),
                last_ack=acknowledgement,
            )
            if valid_clock:
                totals["max_lag_ms"] = max(totals.get("max_lag_ms", 0), ack_ms - close_ms)
            else:
                totals["invalid_clock_acks"] = totals.get("invalid_clock_acks", 0) + 1
            if late:
                totals["last_late_ack"] = acknowledgement
            self.store.db.execute(RUNTIME_UPSERT, (TELEGRAM_ACK_SLO_KEY, encode(totals)))
            record_priority_ack(self.store, candidate, close_ms, ack_ms)
        self.finish(candidate, state, ack_ms)
        self.store.db.execute(RUNTIME_UPSERT, ("telegram_delivery", encode(status)))

    def _due_priority(self, now_ms: int) -> Iterator[tuple[str, Any]]:
        priority_prefix = PREFIX + TELEGRAM_PRIORITY
        return self.store.scan_runtime(
            priority_prefix, SEND_BATCH_SIZE, before=priority_prefix + f"{now_ms + 1:016d}"
        )

    def due(self, now_ms: int) -> list[tuple[str, Any]]:
        until = f"{now_ms + 1:016d}"
        normal_prefix = PREFIX + TELEGRAM_PENDING
        priority = list(self._due_priority(now_ms))
        normal = list(
            self.store.scan_runtime(
                normal_prefix, SEND_BATCH_SIZE, after=normal_prefix + "/", before=normal_prefix + until
            )
        )
        # Reserve up to four sends for the normal queue whenever both have due work.
        priority_count = min(len(priority), SEND_BATCH_SIZE - min(len(normal), NORMAL_SEND_RESERVE))
        batch = priority[:priority_count] + normal[: SEND_BATCH_SIZE - priority_count]
        return [(key[len(PREFIX) :], value) for key, value in batch]

    def _send_batch(self, clock: Callable[[], int]) -> Iterator[tuple[str, Any]]:
        batch = deque(self.due(clock()))
        normal = sum(not pending.startswith(TELEGRAM_PRIORITY) for pending, _ in batch)
        priority_left = SEND_BATCH_SIZE - min(normal, NORMAL_SEND_RESERVE)
        started: set[str] = set()
        while batch and len(started) < SEND_BATCH_SIZE:
            pending, binding = batch.popleft()
            if binding["delivery_id"] in started:
                continue
            priority = pending.startswith(TELEGRAM_PRIORITY)
            if not priority_left and priority:
                continue  # Dynamically admitted priority work used this slot.
            if priority_left:
                # Recheck after network waits, including between priority sends.
                now_ms = clock()
                due_end = f"{PREFIX}{TELEGRAM_PRIORITY}{now_ms + 1:016d}"
                approaching = list(self._due_priority(now_ms + PRIORITY_RETRY_LOOKAHEAD_MS))

                def rank(item: tuple[str, Any]) -> tuple[int, int, int, str]:
                    key, value = item
                    due_ms = int(key[len(PREFIX + TELEGRAM_PRIORITY) :].split(":", 1)[0])
                    close = value.get("priority_close_ms")
                    until = value.get("priority_fresh_until_ms")
                    close = close if type(close) is int else due_ms
                    until = until if type(until) is int else due_ms + PRIORITY_ACK_SLO_MS
                    return (close + PRIORITY_ACK_SLO_MS < now_ms, close, until, key)

                fresh = min(
                    (
                        (key, value)
                        for key, value in approaching
                        if key < due_end and value["delivery_id"] not in started
                    ),
                    key=rank,
                    default=None,
                )
                if not priority and fresh is None and approaching:
                    return  # Keep the reserved retry time ahead of a new normal send.
                if fresh is not None and fresh[0] != PREFIX + pending:
                    batch.appendleft((pending, binding))
                    key, binding = fresh
                    pending = key[len(PREFIX) :]
                    priority = True
            if priority:
                priority_left -= 1
            started.add(binding["delivery_id"])
            yield pending, binding

    async def send_due(self, bot: Any, now_ms: int, *, clock: Callable[[], int] | None = None) -> None:
        clock = clock or (lambda: now_ms)
        async with self.lock:
            # A bounded batch yields to commands, heartbeat and ingestion even after an outage.
            for pending, binding in self._send_batch(clock):
                candidate = self.history.get("outbox:telegram:" + binding["delivery_id"])
                if candidate is None:
                    with self.store.db:
                        self.history.delete(pending)
                    continue
                if candidate["state"] not in TELEGRAM_OPEN or candidate["pending_key"] != pending:
                    continue
                settings = self.store.snapshot()
                events = [
                    self.history.get(f"event:{key}:{candidate['event_revisions'][key]:010d}")
                    for key in candidate["event_ids"]
                ]
                fresh = [
                    event
                    for event in events
                    if event and event["live"] and freshness(event, clock()) == "FRESH"
                ]
                if not fresh:
                    with self.store.db:
                        self.finish(candidate, "EXPIRED_LIVE", clock())
                    continue
                if candidate["settings_revision"] != settings.revision:
                    with self.store.db:
                        self.finish(candidate, "OBSOLETE_CONFIGURATION", clock())
                    continue
                event = max(fresh, key=lambda e: (e["market_observation_ms"], e["strength"]))
                if "event_id" in candidate:
                    event = self.history.get(
                        f"event:{candidate['event_id']}:{candidate['event_revisions'][candidate['event_id']]:010d}"
                    )
                    if not event or freshness(event, clock()) != "FRESH":
                        with self.store.db:
                            self.finish(candidate, "EXPIRED_LIVE", clock())
                        continue
                instrument = event["market_type"] + "/" + event["symbol"]
                if not settings.settings.scans(instrument):
                    with self.store.db:
                        self.finish(candidate, "OBSOLETE_CONFIGURATION", clock())
                    continue
                muted = self.store.muted(instrument, clock() / 1000) or (
                    event["market_type"] == settings.settings.bybit_category
                    and self.store.muted(event["symbol"], clock() / 1000)
                )
                if not self.store.enabled() or muted:
                    with self.store.db:
                        self.finish(candidate, "MUTED" if muted else "ALERTS_DISABLED", clock())
                    continue
                target = self.history.get("target:telegram", {"state": "READY"})
                if target["state"] == "BLOCKED" or candidate["next_attempt_ms"] > clock():
                    continue
                if not candidate.get("priority"):
                    episode = self.history.get("episode-head:" + candidate["episode_id"])
                    next_id = episode["pending_notification"]
                    if next_id and next_id != candidate["delivery_id"]:
                        successor = self.history.get("outbox:telegram:" + next_id)
                        if (
                            successor
                            and successor.get("priority_predecessor_id") == candidate["delivery_id"]
                            and not successor["attempts"]
                        ):
                            continue
                with self.store.db:
                    if candidate["state"] == "IN_FLIGHT":
                        candidate["attempts"][-1]["result"] = "AMBIGUOUS_AFTER_RESTART"
                    if "text" not in candidate:
                        candidate["event_id"] = event["event_id"]
                        episode = candidate.get("episode_snapshot", {})
                        previous = episode.get("last_notified") or {}
                        origin_id = episode.get("origin_event_id")
                        origin = (
                            self.history.get("event-head:" + origin_id, {})
                            if isinstance(origin_id, str)
                            else {}
                        )
                        candidate["card_context"] = {
                            "previous_strength": previous.get("strength"),
                            "timeframes": candidate.get("notification_state", {}).get("timeframes", []),
                            "origin_family": origin.get("detector_id"),
                            "origin_direction": origin.get("direction"),
                        }
                        render_context = {**candidate, "fresh_events": fresh}
                        candidate["text"] = self.renderer(event, render_context, clock())
                        if self.emphasis is not None:
                            candidate["text_entities"] = [
                                entity.to_dict() for entity in self.emphasis(candidate["text"])
                            ]
                    candidate["state"] = "IN_FLIGHT"
                    candidate["attempts"].append({"at_ms": clock(), "result": "IN_FLIGHT"})
                    self.history.put("outbox:telegram:" + candidate["delivery_id"], candidate)
                # Persist before send. The same frozen text/identity is retained after an ambiguous ack.
                options: dict[str, Any] = {
                    "reply_markup": self.keyboard({**event, "notification_reason": candidate["reason"]})
                }
                if "text_entities" in candidate:
                    options["entities"] = MessageEntity.de_list(candidate["text_entities"], bot)
                attempt = candidate["attempts"][-1]
                attempt["send_ms"] = clock()
                send_started_ns = time.monotonic_ns()
                try:
                    message = await bot.send_message(self.chat_id, candidate["text"], **options)
                except TelegramError as exc:
                    failed_at = clock()
                    attempt.update(result=type(exc).__name__, failed_ms=failed_at)
                    if isinstance(exc, TimedOut):
                        attempt["timeout_elapsed_ms"] = max(
                            0, (time.monotonic_ns() - send_started_ns) // 1_000_000
                        )
                        attempt["timeout_phase"] = next(
                            (phase for kind, phase in TIMEOUT_PHASES if isinstance(exc.__cause__, kind)),
                            "UNKNOWN",
                        )
                    with self.store.db:
                        if isinstance(exc, (Forbidden, BadRequest)):
                            self.history.put(
                                "target:telegram",
                                {"state": "BLOCKED", "reason": type(exc).__name__, "at_ms": clock()},
                            )
                            candidate["state"] = "RETRY"
                        else:
                            age_ms = failed_at - event["market_observation_ms"]
                            attempts = len(candidate["attempts"])
                            retry_ms = (
                                int(float(exc.retry_after) * 1000)
                                if isinstance(exc, RetryAfter)
                                else min(300, 2 ** min(attempts, 8)) * 1000
                            )
                            if (
                                candidate.get("priority") is True
                                and 2 <= attempts <= 3
                                and isinstance(exc, TimedOut)
                                and 0 <= age_ms < PRIORITY_ACK_SLO_MS - PRIORITY_RETRY_LOOKAHEAD_MS
                            ):
                                # Keep the third and fourth attempts inside the same short reservation.
                                retry_ms = PRIORITY_RETRY_LOOKAHEAD_MS
                            candidate.update(state="RETRY", next_attempt_ms=failed_at + retry_ms)
                            if not isinstance(exc, RetryAfter):
                                candidate["attempts"][-1]["acknowledgement"] = "UNKNOWN"
                        self.history.delete(candidate["pending_key"])
                        candidate["pending_key"] = telegram_pending_key(candidate)
                        self.history.put(candidate["pending_key"], telegram_pending_binding(candidate))
                        self.history.put("outbox:telegram:" + candidate["delivery_id"], candidate)
                    self.store.put_runtime(
                        "telegram_delivery",
                        {"state": "FAILED", "error_class": type(exc).__name__, "at": clock() / 1000},
                    )
                    continue
                ack_ms = clock()
                close_ms = candidate.get("priority_close_ms")
                if type(close_ms) is not int:
                    close_ms = event["market_observation_ms"]
                with self.store.db:
                    candidate["attempts"][-1].update(result="ACKNOWLEDGED", message_id=message.message_id)
                    state = (
                        "DELIVERED"
                        if self.store.snapshot().revision == candidate["settings_revision"]
                        else "DELIVERED_PRIOR_SETTINGS"
                    )
                    self.record_ack(candidate, state, close_ms, ack_ms)
                self.queue_audit(bot, candidate["text"], options, event["fresh_until_ms"], clock)
                if self.on_success is not None:
                    self.on_success(candidate["episode_id"], clock())

    def resume(self) -> None:
        with self.store.db:
            self.history.put("target:telegram", {"state": "READY"})
