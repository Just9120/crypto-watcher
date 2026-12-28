"""Immutable full-window outcomes and restartable, bounded analytics admission."""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import asdict
from typing import Any, Callable

from .config import CLOSED_CANDLE_GRACE_MS, OwnerSettings
from .events import PREFIX, History, identity
from .queue_health import SLO_MS
from .sources import Candle, Sources
from .storage import StateError, Store, encode, json_payload

MINUTE = 60_000
DAY = 86_400_000
TAIL_RECHECK_MS = 5000
METHOD = "2"
DEFINITION = {
    "version": METHOD,
    "reference": "immutable first episode observation time and reference close",
    "window": "complete subsequent closed 1m candles; exact horizon end",
    "return": "100*(target_close/reference_price-1)",
    "directed_return": "return*direction_sign; neutral has no directed labels",
    "excursion": "MFE>=0/MAE<=0 from full-window high/low; neutral max_rise/max_fall/range",
    "classification": "directed return beyond frozen event noise threshold; missing threshold UNCLASSIFIED",
}


LEGACY_DEFINITION = {
    **DEFINITION,
    "version": "1",
    "reference": "immutable event observation time and reference close",
}


def read_candles(store: Store, stream: str, start: int, end: int) -> list[Candle]:
    frozen = store.bounded and store.readonly and store.db.in_transaction
    key = (stream, start, end, store.db.execute("PRAGMA data_version").fetchone()[0]) if frozen else None
    if key is not None and key in store.analytics_ranges:
        cached = store.analytics_ranges.pop(key)
        store.analytics_ranges[key] = cached
        return list(cached[0])
    if store.bounded:
        from .market_storage import read

        result = [Candle(**v) for v in read(store.db, stream, start, end, cache=store.cached_bytes)]
        if key is not None and len(result) <= 4096:
            import sys

            size = (
                len(stream.encode())
                + 256
                + sys.getsizeof(tuple(result))
                + sum(
                    sys.getsizeof(c)
                    + sys.getsizeof(vars(c))
                    + sum(sys.getsizeof(v) for v in vars(c).values())
                    for c in result
                )
            )
            if size <= 4 * 1024 * 1024:
                while store.analytics_ranges and store.analytics_range_bytes + size > 4 * 1024 * 1024:
                    removed = store.analytics_ranges.pop(next(iter(store.analytics_ranges)))
                    store.analytics_range_bytes -= removed[1]
                store.analytics_ranges[key] = (tuple(result), size)
                store.analytics_range_bytes += size
        return result
    prefix = Sources.prefix(stream)
    rows = store.db.execute(
        "SELECT payload_json FROM runtime WHERE key>=? AND key<? ORDER BY key",
        (prefix + f"{start:016d}", prefix + f"{end:016d}"),
    )
    result = []
    for row in rows:
        candle = Candle(**json_payload(row[0]))
        if candle != Candle.parse(
            candle.row(), stream.rsplit("/", 1)[1], candle.source, candle.received_ms, candle.server_ms
        ):
            raise StateError("Invalid analytics source")
        result.append(candle)
    return result


def missing_ranges(candles: list[Candle], start: int, end: int) -> list[tuple[int, int]]:
    gaps = []
    cursor = start
    for candle in sorted(candles, key=lambda c: c.start):
        if candle.step != MINUTE or candle.start < cursor or candle.end > end:
            raise ValueError("Invalid outcome window")
        if candle.start > cursor:
            gaps.append((cursor, candle.start))
        cursor = candle.end
    if cursor < end:
        gaps.append((cursor, end))
    return gaps


def calculate(
    event: dict[str, Any], horizon: int, candles: list[Candle], *, include_source_inputs: bool = True
) -> dict[str, Any]:
    if type(horizon) is not int or horizon <= 0:
        raise ValueError("Invalid outcome horizon")
    start = event["reference_time_ms"]
    reference = event["reference_price"]
    if (
        type(start) is not int
        or start < 0
        or not isinstance(reference, (int, float))
        or isinstance(reference, bool)
        or not math.isfinite(reference)
        or reference <= 0
        or event["direction"] not in ("UP", "DOWN", "NEUTRAL")
    ):
        raise ValueError("Invalid immutable outcome reference")
    end = start + horizon * MINUTE
    candles = sorted(candles, key=lambda c: c.start)
    gaps = missing_ranges(candles, start, end)
    base: dict[str, Any] = {
        "state": "INCOMPLETE" if gaps else "COMPLETE",
        "expected_candles": horizon,
        "observed_candles": len(candles),
        "missing_ranges": gaps,
        "window_start_ms": start,
        "window_end_ms": end,
        "reference_price": event["reference_price"],
        "reference_time_ms": start,
        "metrics": {},
        "units": {},
        "classification": "UNCLASSIFIED",
        "classification_reason": "INCOMPLETE_WINDOW" if gaps else "NEUTRAL_EVENT",
        "noise_threshold_pct": event.get("continuation_threshold_pct"),
        "source_inputs": [],
    }
    if gaps:
        return base
    price_return = 100 * (candles[-1].close / reference - 1)
    rise = 100 * (max(c.high for c in candles) / reference - 1)
    fall = 100 * (min(c.low for c in candles) / reference - 1)
    metrics = {"price_return_pct": price_return}
    if event["direction"] == "NEUTRAL":
        metrics.update(max_rise_pct=max(0, rise), max_fall_pct=min(0, fall), range_pct=rise - fall)
    else:
        sign = 1 if event["direction"] == "UP" else -1
        directed = price_return * sign
        metrics.update(
            directed_return_pct=directed,
            mfe_pct=max(0, rise if sign == 1 else -fall),
            mae_pct=min(0, fall if sign == 1 else -rise),
        )
        noise = event.get("continuation_threshold_pct")
        if isinstance(noise, (int, float)) and math.isfinite(noise) and noise >= 0:
            base["classification"] = (
                "CONTINUATION"
                if directed > noise
                else "REVERSAL"
                if directed < -noise
                else "NEUTRAL_MOVEMENT"
            )
            base["classification_reason"] = "FROZEN_EVENT_THRESHOLD"
        else:
            base["classification_reason"] = "MISSING_REFERENCE_CONTEXT"
    if not all(math.isfinite(v) for v in metrics.values()):
        raise ValueError("Non-finite outcome metric")
    base.update(
        metrics=metrics,
        units={key: "%" for key in metrics},
        source_inputs=[asdict(c) for c in candles] if include_source_inputs else [],
    )
    return base


def protect(history: History, stream: str, candles: list[dict[str, Any]]) -> None:
    if history.store.bounded:
        # Normalized windows lease only the exact used revisions; no per-candle
        # permanent runtime markers are written by the bounded layout.
        return
    for candle in candles:
        history.store.db.execute(
            "INSERT OR IGNORE INTO runtime VALUES (?,?)",
            (
                PREFIX + "protected:" + Sources.prefix(stream) + f"{candle['start']:016d}",
                encode({"retained": True}),
            ),
        )


def pending_key(due: int, outcome_id: str) -> str:
    # Numeric ordering also holds for a valid, exceptionally long owner horizon.
    value = str(due)
    return f"outcome-pending:{len(value):04d}:{value}:{outcome_id}"


def episode_origin(history: History, event: dict[str, Any]) -> dict[str, Any] | None:
    """Only an explicit new unit can share an immutable episode origin."""
    if event.get("outcome_unit") not in (None, "EVENT_REFERENCE", "EPISODE"):
        raise StateError("Unsupported frozen outcome unit")
    if event.get("outcome_unit") != "EPISODE":
        return event  # Untagged frozen v1 data remain event-reference records.
    episode = history.get("episode-head:" + event["episode_id"])
    if not episode or not episode.get("origin_event_id"):
        return None
    return history.get(f"event:{episode['origin_event_id']}:0000000001")


def episode_results(
    history: History, event: dict[str, Any]
) -> tuple[dict[str, Any] | None, tuple[int, ...], list[Any]]:
    """Point reads of frozen unit/horizons/method; never infer v2 from defaults."""
    from .catalogue_sql import read_snapshot

    with read_snapshot(history.store):
        origin = episode_origin(history, event)
        if origin is None:
            return None, (), []
        horizons = OwnerSettings.from_payload(origin["settings_snapshot"]).outcome_horizons
        per_episode = origin.get("outcome_unit") == "EPISODE"
        method = origin.get("outcome_methodology_version", "2" if per_episode else "1")
        unit = origin["episode_id"] if per_episode else origin["event_id"]
        results = [
            history.get("outcome-head:" + identity(f"outcome/{unit}/{horizon}/{method}"))
            for horizon in horizons
        ]
        return origin, horizons, results


class OutcomeWorker:
    def __init__(
        self,
        store: Store,
        request_gap: Callable[[str, int, int], str | None] | None = None,
        *,
        on_outcome: Callable[[dict[str, Any]], None] | None = None,
        replay_admission: bool = True,
    ) -> None:
        self.store = store
        self.history = History(store)
        self.request_gap = request_gap
        self.on_outcome = on_outcome
        self.replay_admission = replay_admission
        with store.db:
            previous = self.history.get("outcome-method:" + METHOD)
            if previous is not None and previous != DEFINITION:
                raise StateError("Outcome methodology changed without a new version")
            if previous is None:
                self.history.put("outcome-method:" + METHOD, DEFINITION)

    def admit(self, event: dict[str, Any], *, selected_ms: int | None = None) -> None:
        """Called inside the event producer's or initial-admission transaction."""
        episode = self.history.get("episode-head:" + event["episode_id"])
        if event.get("outcome_unit") not in (None, "EVENT_REFERENCE", "EPISODE"):
            raise StateError("Unsupported frozen outcome unit")
        per_episode = event.get("outcome_unit") == "EPISODE"
        if per_episode:
            if not episode or not episode.get("origin_event_id"):
                raise StateError("Missing frozen episode outcome origin")
            if episode["origin_event_id"] != event["event_id"]:
                return
        settings = OwnerSettings.from_payload(event["settings_snapshot"])
        native = f"{event['market_type']}/{event['symbol']}/{event['timeframe']}"
        stream = native.rsplit("/", 1)[0] + "/1m"
        protect(self.history, native, event["source_inputs"])
        method = event.get("outcome_methodology_version", "2" if per_episode else "1")
        if method == "1":
            previous = self.history.get("outcome-method:1")
            if previous is not None and previous != LEGACY_DEFINITION:
                raise StateError("Unknown frozen legacy outcome definition")
            if previous is None:
                self.history.put("outcome-method:1", LEGACY_DEFINITION)
        unit_id = event["episode_id"] if per_episode else event["event_id"]
        for horizon in settings.outcome_horizons:
            outcome_id = identity(f"outcome/{unit_id}/{horizon}/{method}")
            key = "outcome-job:" + outcome_id
            if self.history.get(key) is not None or (
                self.store.bounded
                and self.history.get("outcome-head:" + outcome_id, {}).get("state") == "COMPLETE"
            ):
                continue
            due = event["reference_time_ms"] + horizon * MINUTE
            eligible = max(due, selected_ms) if selected_ms is not None else due
            pending = pending_key(eligible, outcome_id)
            hold = f"hold:{stream}:{outcome_id}"
            job = {
                "outcome_id": outcome_id,
                "event_id": event["event_id"],
                "event_revision": event["revision"],
                "horizon_min": horizon,
                "methodology_version": method,
                "stream": stream,
                "state": "PENDING",
                "next_attempt_ms": eligible,
                "due_ms": due,
                "pending_key": pending,
                "hold_key": hold,
            }
            if selected_ms is not None:
                job["selected_ms"] = selected_ms
            self.history.put(key, job)
            from .queue_health import arrival

            arrival(self.store, "outcome")
            self.history.put(pending, {"outcome_id": outcome_id})
            self.history.put(hold, {"start": event["reference_time_ms"], "end": due})

    def bootstrap(self, batch: int = 20) -> None:
        if not self.replay_admission:
            return
        admission = self.history.get("outcome-admission", {"cursor": "", "complete": False})
        if admission["complete"]:
            return
        from .packet_store import atomic

        if self.store.db.in_transaction:
            with atomic(self.store.db):
                self._bootstrap(batch)
        else:
            with self.store.db:
                self.store.db.execute("BEGIN IMMEDIATE")
                with atomic(self.store.db):
                    self._bootstrap(batch)

    def _bootstrap(self, batch: int) -> None:
        # Read cursor, frozen revisions and admit jobs in the same writer scope.
        # A caller's transaction is neither committed nor rolled back here.
        admission = self.history.get("outcome-admission", {"cursor": "", "complete": False})
        if admission["complete"]:
            return
        prefix = PREFIX + "history:"
        rows = list(
            self.store.scan_runtime(
                prefix, after=admission["cursor"] or prefix, before=prefix + "~", limit=batch
            )
        )
        for row in rows:
            event_id = row[1]["event_id"]
            event_key = "event:" + event_id + ":0000000001"
            event = self.history.metadata(event_key)
            if event is None:
                raise StateError("Missing frozen outcome admission event")
            if event.get("outcome_unit") not in (None, "EVENT_REFERENCE", "EPISODE"):
                raise StateError("Unsupported frozen outcome unit")
            # Old event-reference history is readable, not a source of newly
            # scheduled per-candle studies after this model transition. Existing
            # frozen jobs still finish against their original v1 definition.
            if event.get("outcome_unit") == "EPISODE":
                episode = self.history.metadata("episode-head:" + event["episode_id"])
                if not episode or not episode.get("origin_event_id"):
                    raise StateError("Missing frozen episode outcome origin")
                if episode["origin_event_id"] == event_id:
                    self.admit(self.history.get(event_key))
            admission["cursor"] = row[0]
        admission["complete"] = len(rows) < batch
        self.history.put("outcome-admission", admission)

    def work(self, now_ms: int, batch: int = 20) -> None:
        self.bootstrap(batch)
        for pending, binding in self.history.items("outcome-pending:", batch):
            job = self.history.get("outcome-job:" + binding["outcome_id"])
            if job is None:
                with self.store.db:
                    self.history.delete(pending)
                continue
            if job["next_attempt_ms"] > now_ms:
                break
            event = self.history.get(f"event:{job['event_id']}:{job['event_revision']:010d}")
            self.apply(job, event, binding, self.calculate(self.store, job, event), now_ms)

    @staticmethod
    def calculate(store: Store, job: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
        method = job.get("methodology_version", "1")
        available = method == METHOD or (
            method == "1" and History(store).get("outcome-method:1") == LEGACY_DEFINITION
        )
        if not available:
            return {
                "state": "INVALID_SOURCE",
                "metrics": {},
                "source_inputs": [],
                "reason": "OUTCOME_METHODOLOGY_UNAVAILABLE",
            }
        start = event["reference_time_ms"]
        end = start + job["horizon_min"] * MINUTE
        try:
            return calculate(event, job["horizon_min"], read_candles(store, job["stream"], start, end))
        except (ValueError, TypeError, KeyError, OverflowError, StateError) as exc:
            return {
                "state": "INVALID_SOURCE",
                "metrics": {},
                "source_inputs": [],
                "reason": type(exc).__name__,
            }

    def completion_timing(
        self, job: dict[str, Any], event: dict[str, Any], completed_ms: int
    ) -> dict[str, Any]:
        due_ms = job.get("due_ms", event["reference_time_ms"] + job["horizon_min"] * MINUTE)
        selected_ms = job.get("selected_ms")
        if selected_ms is None and event.get("outcome_unit") == "EPISODE":
            # Older pending jobs still have the pool's durable selection receipt.
            from .episode_pool import selection

            selected_ms = (selection(self.history, event) or {}).get("selected_ms")
        service_start_ms = max(due_ms, selected_ms) if type(selected_ms) is int else due_ms
        return {
            "lag_ms": max(0, completed_ms - due_ms),
            "due_ms": due_ms,
            "selected_ms": selected_ms,
            "service_start_ms": service_start_ms,
            "service_deadline_ms": service_start_ms + SLO_MS,
            "service_lag_ms": max(0, completed_ms - service_start_ms),
            "completed_ms": completed_ms,
        }

    async def async_work(self, clock: Callable[[], int], batch: int = 256, seconds: float = 2) -> int:
        from .analytics_worker import BatchTiming, prepare, publish, read_snapshot

        self.bootstrap(20)
        now_ms = clock()
        started = time.monotonic()
        timing = BatchTiming()
        prepared = await asyncio.to_thread(
            read_snapshot,
            self.store.path,
            self.store.owner_id,
            lambda store: timing.read(
                lambda: prepare(
                    store,
                    "outcome-pending:",
                    "outcome-job:",
                    "outcome_id",
                    now_ms,
                    batch,
                    seconds,
                    self.calculate,
                )
            ),
        )
        read_seconds = time.monotonic() - started
        applied = 0
        completed_lags = []
        service_lags = []
        slowest: dict[str, Any] | None = None

        def apply_prepared(item: Any) -> None:
            nonlocal applied, slowest
            job, event, binding, result = item
            # Owner operations or a restarted worker cannot be overwritten by an old read.
            if self.history.get("outcome-job:" + job["outcome_id"]) == job:
                previous_state = job["state"]
                with timing.applying():
                    self.apply(job, event, binding, result, clock())
                applied += 1
                if result["state"] == "COMPLETE":
                    completed_ms = clock()
                    completion = {
                        **self.completion_timing(job, event, completed_ms),
                        "outcome_id": job["outcome_id"],
                        "batch_started_ms": now_ms,
                        "state_before_batch": previous_state,
                        "eligible_for_retry_ms": job["next_attempt_ms"],
                    }
                    completed_lags.append(completion["lag_ms"])
                    service_lags.append(completion["service_lag_ms"])
                    if completion["service_lag_ms"] > SLO_MS:
                        with self.store.db:
                            self.history.put(
                                "outcome-slo-miss:" + job["outcome_id"],
                                {
                                    **completion,
                                    "event_id": job["event_id"],
                                    "expires_ms": completed_ms + DAY,
                                },
                            )
                    if slowest is None or completion["service_lag_ms"] > slowest["service_lag_ms"]:
                        slowest = completion

        await publish(prepared, apply_prepared)
        from .queue_health import completed_batch

        completed_batch(
            self.store,
            "outcome",
            clock(),
            completed_lags,
            time.monotonic() - started,
            service_lags=service_lags,
            read_seconds=read_seconds,
            timing=timing,
            slowest=slowest,
        )
        return applied

    def apply(
        self,
        job: dict[str, Any],
        event: dict[str, Any],
        binding: dict[str, Any],
        result: dict[str, Any],
        now_ms: int,
    ) -> None:
        reason = None
        locally_ready = False
        if result["state"] == "INCOMPLETE" and self.request_gap is not None:
            locally_ready = bool(result["missing_ranges"])
            for missing_start, missing_end in result["missing_ranges"]:
                gap_reason = self.request_gap(job["stream"], missing_start, missing_end)
                locally_ready = locally_ready and gap_reason is None
                if gap_reason:
                    reason = gap_reason
        end = result.get("window_end_ms")
        tail_end = (
            end
            if (
                result["state"] == "INCOMPLETE"
                and self.request_gap is not None
                and reason in (None, "REFERENCED_RECOVERY_PENDING")
                and type(end) is int
                and result["missing_ranges"] == [(end - MINUTE, end)]
            )
            else None
        )
        if (
            tail_end is not None
            and job["state"] == "PENDING"
            and 0 <= now_ms - tail_end < CLOSED_CANDLE_GRACE_MS
        ):
            # The source can still arrive within its normal freshness window.
            # Its recovery was queued above. Keep the same admitted job and
            # deadline while waiting briefly for the exact final minute.
            with self.store.db:
                self.history.delete(job["pending_key"])
                job["next_attempt_ms"] = (
                    now_ms
                    if locally_ready
                    else min(now_ms + TAIL_RECHECK_MS, tail_end + CLOSED_CANDLE_GRACE_MS)
                )
                job["pending_key"] = pending_key(job["next_attempt_ms"], job["outcome_id"])
                self.history.put(job["pending_key"], binding)
                self.history.put("outcome-job:" + job["outcome_id"], job)
            return
        if reason:
            result["recovery_reason"] = reason
        result.update(
            schema="cryptowatcher.outcome.v1",
            outcome_id=job["outcome_id"],
            event_id=job["event_id"],
            episode_id=event["episode_id"],
            event_revision=job["event_revision"],
            horizon_min=job["horizon_min"],
            methodology_version=job.get("methodology_version", "1"),
        )
        previous = self.history.get("outcome-head:" + job["outcome_id"])
        changed = previous is None or encode(result) != encode(
            {k: v for k, v in previous.items() if k not in ("revision", "available_at_ms")}
        )
        with self.store.db:
            if changed:
                result.update(
                    revision=1 if previous is None else previous["revision"] + 1, available_at_ms=now_ms
                )
                self.history.version("outcome", result)
                if self.on_outcome is not None:
                    self.on_outcome(result)
            self.history.delete(job["pending_key"])
            if result["state"] == "COMPLETE":
                protect(self.history, job["stream"], result["source_inputs"])
                self.history.delete(job["hold_key"])
                job.update(state="COMPLETE", completed_ms=now_ms)
            else:
                # A readonly calculation can predate a candle already committed
                # before publication. Re-admit on the existing worker cadence;
                # do not spend another synchronous full calculation here.
                retry_ms = now_ms + MINUTE
                # Recovery can still be processing other streams when an already
                # requested final minute arrives inside the outcome deadline.
                if tail_end is not None and 0 <= now_ms - tail_end < SLO_MS:
                    retry_ms = min(now_ms + TAIL_RECHECK_MS, tail_end + SLO_MS)
                job.update(state=result["state"], next_attempt_ms=now_ms if locally_ready else retry_ms)
                job["pending_key"] = pending_key(job["next_attempt_ms"], job["outcome_id"])
                self.history.put(job["pending_key"], binding)
            if self.store.bounded and result["state"] == "COMPLETE":
                self.history.delete("outcome-job:" + job["outcome_id"])
            else:
                self.history.put("outcome-job:" + job["outcome_id"], job)

    def diagnostics(self) -> dict[str, Any]:
        return {
            "methodology_version": METHOD,
            "pending": self.history.count("outcome-pending:"),
            "comparison_pending": self.history.count("comparison-pending:"),
            "admission": self.history.get("outcome-admission", {"complete": False}),
        }


class Retention:
    def __init__(self, store: Store) -> None:
        self.store, self.history = store, History(store)

    def work(self, now_ms: int, batch: int = 500) -> int:
        if self.store.bounded:
            from .storage_lifecycle import BoundedRetention

            return BoundedRetention(self.store).work(now_ms, min(batch, 200))
        if not self.history.get("outcome-admission", {}).get("complete"):
            return 0
        state = self.history.get("retention", {"cursor": ""})
        prefix = "source:v1:candle:"
        rows = self.store.db.execute(
            "SELECT key,payload_json FROM runtime WHERE key>? AND key<? ORDER BY key LIMIT ?",
            (state["cursor"] or prefix, prefix + "~", batch),
        ).fetchall()
        removed = 0
        holds: dict[str, list[dict[str, int]]] = {}
        with self.store.db:
            for row in rows:
                state["cursor"] = row[0]
                candle = Candle(**json_payload(row[1]))
                if candle.end >= now_ms - 90 * DAY or self.history.get("protected:" + row[0]):
                    continue
                stream = row[0][len(prefix) :].rsplit(":", 1)[0]
                if stream not in holds:
                    holds[stream] = [v for _, v in self.history.items("hold:" + stream + ":")]
                if any(candle.start < h["end"] and candle.end > h["start"] for h in holds[stream]):
                    continue
                self.store.db.execute("DELETE FROM runtime WHERE key=?", (row[0],))
                removed += 1
            if len(rows) < batch:
                state["cursor"] = ""
            state.update(last_checked_ms=now_ms, last_removed=removed)
            self.history.put("retention", state)
        return removed
