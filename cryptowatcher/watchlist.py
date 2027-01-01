"""Bounded automatic watchlist, independent of saved owner settings and episode admission."""

from __future__ import annotations

import math
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from .config import BASE_TIMEFRAMES, ConfigError, OwnerSettings
from .detector_config import effective_parameters
from .detectors import DetectorUnavailable, baseline, freshness
from .events import History
from .sources import Candle
from .storage import Store
from .universe import Instrument

WATCHLIST_LIMIT = 10
CANDIDATE_LIMIT = 128
SELECTION_DELAY_MS = 20_000
HOLD_MS = 15 * 60_000
RUNTIME_KEY = "watchlist:automatic:v1"
# Verified against the listed Bybit Spot and USDT Perpetual units. Other
# numeric prefixes may be part of an unrelated asset's ticker.
LINEAR_BASE_ASSETS = {
    "1000000BABYDOGE": "BABYDOGE",
    "1000000MOG": "MOG",
    "10000SATS": "SATS",
    "1000BONK": "BONK",
    "1000BTT": "BTT",
    "1000CAT": "CAT",
    "1000FLOKI": "FLOKI",
    "1000LUNC": "LUNC",
    "1000NEIROCTO": "NEIROCTO",
    "1000PEPE": "PEPE",
    "1000RATS": "RATS",
    "1000TOSHI": "TOSHI",
}


@dataclass(frozen=True)
class Candidate:
    instrument: str
    event_id: str
    closed_ms: int
    fresh_until_ms: int
    expires_ms: int
    score: float
    price_move: float
    turnover_ratio: float

    @property
    def active_until_ms(self) -> int:
        # Legacy selections persisted the hard hold cap only. The v1 event
        # policy expires at twice its fresh window, with an inclusive endpoint.
        return min(self.expires_ms, 2 * self.fresh_until_ms - self.closed_ms + 1)

    def rank(self) -> tuple[float, int, str, str]:
        market, symbol = self.instrument.split("/", 1)
        return -self.score, -self.closed_ms, symbol, market


class Watchlist:
    def __init__(self, store: Store) -> None:
        self.store = store
        self.history = History(store)
        self.candidates: dict[str, Candidate] = {}
        self.selected = tuple(Candidate(**value) for value in store.get_runtime(RUNTIME_KEY, []))
        self.last_refresh_ms = 0

    @staticmethod
    def token(key: str, instruments: Mapping[str, Instrument]) -> str:
        item = instruments.get(key)
        market, symbol = key.split("/", 1)
        base = item.base.upper() if item else symbol.removesuffix("USDT")
        return LINEAR_BASE_ASSETS.get(base, base) if market == "linear" else base

    def grouped(self, keys: Sequence[str], instruments: Mapping[str, Instrument]) -> dict[str, list[str]]:
        tokens: dict[str, list[str]] = {}
        for key in keys:
            tokens.setdefault(self.token(key, instruments), []).append(key)
        return tokens

    def validate_change(
        self, before: Sequence[str], after: Sequence[str], instruments: Mapping[str, Instrument]
    ) -> None:
        old = self.grouped(before, instruments)
        new = self.grouped(after, instruments)
        if len(new) > WATCHLIST_LIMIT and not new.keys() < old.keys():
            raise ConfigError("Можно закрепить до 10 токенов. Снимите лишнее закрепление в /watchlist.")

    def manual(self, settings: OwnerSettings, instruments: Mapping[str, Instrument]) -> tuple[str, ...]:
        pinned = self.grouped(settings.instruments(), instruments)
        names = set(list(pinned)[:WATCHLIST_LIMIT])
        return tuple(key for key in settings.instruments() if self.token(key, instruments) in names)

    def automatic(
        self, settings: OwnerSettings, instruments: Mapping[str, Instrument], now_ms: int
    ) -> tuple[Candidate, ...]:
        manual = self.grouped(settings.instruments(), instruments)
        groups = self.grouped(
            tuple(
                row.instrument
                for row in self.selected
                if settings.scans(row.instrument)
                and row.active_until_ms > now_ms
                and self.token(row.instrument, instruments) not in manual
            ),
            instruments,
        )
        kept = set(list(groups)[: max(0, WATCHLIST_LIMIT - len(manual))])
        keys = {key for token in kept for key in groups[token]}
        return tuple(row for row in self.selected if row.instrument in keys)

    def offer(
        self,
        event: dict[str, Any],
        candles: list[Candle],
        settings: OwnerSettings,
        liquidity: float,
    ) -> None:
        tf = event["timeframe"]
        now = event["detection_ms"]
        if (
            tf not in BASE_TIMEFRAMES
            or not event["live"]
            or freshness(event, now) != "FRESH"
            or not math.isfinite(liquidity)
            or liquidity < settings.liquidity_floor_24h
        ):
            return
        key = f"{event['market_type']}/{event['symbol']}"
        # Use market-wide thresholds for ranking regardless of watchlist sensitivity.
        parameters = effective_parameters(settings)
        count = int(parameters["turnover_lookback"]) + 1
        try:
            window = baseline(candles, count)
        except DetectorUnavailable:
            return
        average = sum(candle.turnover for candle in window[:-1]) / (count - 1)
        if not math.isfinite(average) or average <= 0:
            return
        price = abs(100 * (window[-1].close / window[-2].close - 1))
        ratio = window[-1].turnover / average
        score = math.log1p(price / parameters[f"price_{tf}"]) + math.log1p(ratio)
        if not math.isfinite(score):
            return
        close = event["market_observation_ms"]
        entry = Candidate(
            key,
            event["event_id"],
            close,
            event["fresh_until_ms"],
            min(event["expires_at_ms"] + 1, close + HOLD_MS),
            score,
            price,
            ratio,
        )
        old = self.candidates.get(key)
        if old is not None and old.fresh_until_ms >= now and old.rank() <= entry.rank():
            return
        if old is None and len(self.candidates) >= CANDIDATE_LIMIT:
            weakest = max(self.candidates.values(), key=Candidate.rank)
            if weakest.fresh_until_ms >= now and weakest.rank() <= entry.rank():
                return
            del self.candidates[weakest.instrument]
        self.candidates[key] = entry

    def refresh_due(self, now_ms: int) -> bool:
        return bool(self.candidates and now_ms >= self.last_refresh_ms + 5_000) or any(
            row.active_until_ms <= now_ms for row in self.selected
        )

    def refresh(
        self,
        settings: OwnerSettings,
        instruments: Mapping[str, Instrument],
        eligible: Collection[str],
        now_ms: int,
    ) -> None:
        if now_ms <= 0:
            return
        self.last_refresh_ms = now_ms
        manual = self.grouped(settings.instruments(), instruments)
        groups: dict[str, list[Candidate]] = {}
        for row in self.selected:
            if settings.scans(row.instrument) and row.instrument in eligible and row.active_until_ms > now_ms:
                token = self.token(row.instrument, instruments)
                if token not in manual:
                    groups.setdefault(token, []).append(row)

        capacity = max(0, WATCHLIST_LIMIT - len(manual))
        kept = dict(list(groups.items())[:capacity])
        limit = max(0, capacity - len(kept))
        pending = sorted(self.candidates.values(), key=Candidate.rank)
        added: dict[str, list[Candidate]] = {}
        for row in pending:
            if (
                not settings.scans(row.instrument)
                or row.instrument not in eligible
                or not row.closed_ms + SELECTION_DELAY_MS <= now_ms <= row.fresh_until_ms
            ):
                continue
            token = self.token(row.instrument, instruments)
            if token in manual or (token not in kept and token not in added and len(added) >= limit):
                continue
            # The observation callback can run inside a source transaction. Only committed
            # live events may occupy slots after that transaction has ended.
            event = self.history.get("event-head:" + row.event_id)
            if not event or event.get("live") is not True:
                continue
            selected_pairs = kept[token] if token in kept else added.setdefault(token, [])
            for index, prior in enumerate(selected_pairs):
                if prior.instrument == row.instrument:
                    if row.active_until_ms > prior.active_until_ms:
                        selected_pairs[index] = row
                    break
            else:
                selected_pairs.append(row)
        selected = tuple(row for rows in (*kept.values(), *added.values()) for row in rows)
        if selected != self.selected:
            self.store.put_runtime(RUNTIME_KEY, [asdict(row) for row in selected])
            self.selected = selected
        occupied = manual.keys() | kept.keys() | added.keys()
        self.candidates = {
            key: row
            for key, row in self.candidates.items()
            if settings.scans(key)
            and now_ms <= row.fresh_until_ms
            and (self.token(key, instruments) not in occupied or now_ms < row.closed_ms + SELECTION_DELAY_MS)
        }
