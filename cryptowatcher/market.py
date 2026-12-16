"""Bounded Bybit REST adapter and the preserved closed-candle composite."""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from typing import Any

import httpx

from .config import OwnerSettings

REST_REQUEST_INTERVAL_MS = 200
REST_RATE_LIMIT_FALLBACK_MS = 60_000


class MarketError(RuntimeError):
    pass


def finite(value: Any, *, positive: bool = False) -> float:
    try:
        number = float(value)
        if isinstance(value, bool) or not math.isfinite(number) or (positive and number <= 0):
            raise ValueError
        return number
    except (ValueError, TypeError, OverflowError) as exc:
        raise MarketError("invalid_market_number") from exc


def _bybit_reset_delay_ms(headers: httpx.Headers, server_ms: Any) -> int | None:
    reset = headers.get("X-Bapi-Limit-Reset-Timestamp", "")
    if (
        type(server_ms) is not int
        or not 1_000_000_000_000 <= server_ms <= 9_999_999_999_999
        or len(reset) != 13
        or not reset.isascii()
        or not reset.isdecimal()
    ):
        return None
    delay_ms = int(reset) - server_ms
    return max(REST_REQUEST_INTERVAL_MS, delay_ms) if delay_ms > 0 else None


def evaluate_composite(
    rows: list[list[Any]], ticker: dict[str, Any], settings: OwnerSettings, now_ms: int
) -> dict[str, Any] | None:
    """History excludes the current bar; thresholds retain inclusive equality."""
    step = int(settings.signal_timeframe[:-1]) * 60_000
    closed: dict[int, list[Any]] = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < 7:
            raise MarketError("invalid_candle")
        start = int(finite(row[0]))
        if start + step <= now_ms:
            if start in closed and row != closed[start]:
                raise MarketError("conflicting_candle")
            closed[start] = row
    candles = [closed[key] for key in sorted(closed, reverse=True)]
    window = candles[: settings.sma_periods + 2]
    if any(int(window[i][0]) - int(window[i + 1][0]) != step for i in range(len(window) - 1)):
        raise MarketError("candle_gap")
    if len(candles) < settings.sma_periods + 2:
        return None
    latest, previous = window[:2]
    latest_close = finite(latest[4], positive=True)
    previous_close = finite(previous[4], positive=True)
    current_turnover = finite(latest[6])
    historical_turnover = [finite(row[6]) for row in window[1 : settings.sma_periods + 1]]
    if current_turnover < 0 or any(value < 0 for value in historical_turnover):
        raise MarketError("negative_turnover")
    sma = sum(historical_turnover) / settings.sma_periods
    if sma <= 0:
        return None
    change = (latest_close / previous_close - 1) * 100
    spike = current_turnover / sma
    liquidity = finite(ticker.get("turnover24h"))
    start = int(latest[0])
    return {
        "price": finite(ticker.get("lastPrice", latest_close), positive=True),
        "reference_price": latest_close,
        "signal_timeframe": settings.signal_timeframe,
        "price_change_tf": change,
        "current_tf_turnover": current_turnover,
        "sma_tf_turnover": sma,
        "turnover_spike_ratio": spike,
        "turnover24h": liquidity,
        "candle_start_ms": start,
        "candle_end_ms": start + step,
        "meets_signal": (
            abs(change) >= settings.price_move_min
            and spike >= settings.turnover_spike_min
            and liquidity >= settings.liquidity_floor_24h
        ),
    }


@dataclass(frozen=True)
class RadarResult:
    quotes: dict[str, dict[str, Any]]
    errors: dict[str, str]
    requested: int


class BybitREST:
    """G1 preserves Top100/custom scan; broad metadata/WS comes in G2A."""

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self.client = client if client is not None else self._open_client()
        self._owned = client is None
        self._concurrency = asyncio.Semaphore(4)
        self._rate_lock = asyncio.Lock()
        self._next_request = 0.0
        self._pool_idle = asyncio.Event()
        self._pool_idle.set()
        self._requests_active = 0
        self._transport_errors = 0
        self._replace_pool = False
        self._next_pool_replacement = 0.0
        self._pool_replacements = 0
        self._pool_cleanup: asyncio.Task[None] | None = None
        self._last_rest_error: dict[str, bool | int | str] = {}
        self._last_rest_success_ms: int | None = None

    @staticmethod
    def _open_client() -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=12, limits=httpx.Limits(max_connections=4))

    async def close(self) -> None:
        if self._owned:
            try:
                await self._finish_pool_cleanup()
            finally:
                await self.client.aclose()

    async def _finish_pool_cleanup(self) -> None:
        cleanup = self._pool_cleanup
        if cleanup is None:
            return
        try:
            await asyncio.shield(cleanup)
        except (httpx.HTTPError, OSError) as exc:
            self._last_rest_error = {"kind": type(exc).__name__, "at_ms": int(time.time() * 1000)}
        finally:
            if cleanup.done():
                self._pool_cleanup = None

    def rest_diagnostics(self) -> dict[str, Any]:
        return {
            "pool_replacements": self._pool_replacements,
            "requests_active": self._requests_active,
            "limiter_remaining_ms": max(0, int((self._next_request - time.monotonic()) * 1000)),
            "last_error": self._last_rest_error,
            "last_success_ms": self._last_rest_success_ms,
        }

    async def _get(self, endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
        async with self._concurrency:
            async with self._rate_lock:
                if self._pool_cleanup is not None:
                    await self._finish_pool_cleanup()
                if self._replace_pool and time.monotonic() >= self._next_pool_replacement:
                    # Only this caller can start more HTTP requests while existing ones finish.
                    # The new pool uses the same Bybit rate and backoff deadline.
                    await self._pool_idle.wait()
                    previous = self.client
                    self.client = self._open_client()
                    self._replace_pool = False
                    self._transport_errors = 0
                    self._next_pool_replacement = time.monotonic() + 30
                    self._pool_replacements += 1
                    self._pool_cleanup = asyncio.create_task(previous.aclose())
                    await self._finish_pool_cleanup()
                while (delay := self._next_request - time.monotonic()) > 0:
                    await asyncio.sleep(delay)
                self._next_request = time.monotonic() + REST_REQUEST_INTERVAL_MS / 1000
                self._requests_active += 1
                self._pool_idle.clear()
            try:
                return await self._request(endpoint, params)
            finally:
                self._requests_active -= 1
                if not self._requests_active:
                    self._pool_idle.set()

    async def _request(self, endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
        try:
            response = await self.client.get(f"https://api.bybit.com{endpoint}", params=params)
            self._transport_errors = 0
            if response.status_code in (403, 429):
                self._next_request = max(
                    self._next_request, time.monotonic() + (600 if response.status_code == 403 else 60)
                )
                self._last_rest_error = {
                    "kind": "rate_limited",
                    "http_status": response.status_code,
                    "at_ms": int(time.time() * 1000),
                }
                raise MarketError("rate_limited")
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            self._last_rest_error = {"kind": type(exc).__name__, "at_ms": int(time.time() * 1000)}
            if isinstance(exc, httpx.HTTPStatusError):
                self._last_rest_error["http_status"] = exc.response.status_code
            if self._owned and isinstance(exc, httpx.TransportError):
                self._transport_errors += 1
                if isinstance(exc, httpx.PoolTimeout) or self._transport_errors >= 3:
                    self._replace_pool = True
            raise MarketError("market_request_failed") from exc
        if not isinstance(data, dict) or data.get("retCode") != 0:
            if isinstance(data, dict) and data.get("retCode") == 10006:
                reset_delay = _bybit_reset_delay_ms(response.headers, data.get("time"))
                backoff_ms = reset_delay if reset_delay is not None else REST_RATE_LIMIT_FALLBACK_MS
                self._next_request = max(self._next_request, time.monotonic() + backoff_ms / 1000)
                self._last_rest_error = {
                    "kind": "rate_limited",
                    "bybit_code": 10006,
                    "endpoint": response.request.url.path,
                    "backoff_ms": backoff_ms,
                    "reset_from_header": reset_delay is not None,
                    "at_ms": int(time.time() * 1000),
                }
                raise MarketError("rate_limited")
            raise MarketError("market_response_rejected")
        self._last_rest_success_ms = int(time.time() * 1000)
        return data

    async def snapshot(self, settings: OwnerSettings) -> RadarResult:
        data = await self._get("/v5/market/tickers", {"category": settings.bybit_category})
        try:
            now_ms = int(finite(data["time"], positive=True))
            items = data["result"]["list"]
            tickers = {
                str(row["symbol"]): row for row in items if str(row.get("symbol", "")).endswith("USDT")
            }
            symbols = (
                sorted(tickers, key=lambda symbol: finite(tickers[symbol]["turnover24h"]), reverse=True)[:100]
                if settings.alert_universe_mode == "top"
                else list(settings.custom_pairs)
            )
        except (KeyError, TypeError) as exc:
            raise MarketError("invalid_ticker_snapshot") from exc
        quotes: dict[str, dict[str, Any]] = {}
        errors: dict[str, str] = {}

        async def fetch(symbol: str) -> None:
            if symbol not in tickers:
                errors[symbol] = "instrument_not_in_ticker_snapshot"
                return
            try:
                klines = await self._get(
                    "/v5/market/kline",
                    {
                        "category": settings.bybit_category,
                        "symbol": symbol,
                        "interval": settings.signal_timeframe[:-1],
                        "limit": settings.sma_periods + 4,
                    },
                )
                # Use the response's Bybit clock at candle closure, never the host clock.
                observed_now = int(finite(klines.get("time", now_ms), positive=True))
                payload = evaluate_composite(
                    klines["result"]["list"], tickers[symbol], settings, observed_now
                )
                if payload is None:
                    errors[symbol] = "insufficient_history_or_zero_baseline"
                else:
                    quotes[symbol] = payload
            except MarketError as exc:
                errors[symbol] = str(exc)
            except (KeyError, TypeError, ValueError):
                errors[symbol] = "invalid_candle_snapshot"

        await asyncio.gather(*(fetch(symbol) for symbol in symbols))
        return RadarResult(quotes, errors, len(symbols))
