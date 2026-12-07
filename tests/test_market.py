import asyncio
import time
from dataclasses import replace

import httpx
import pytest

from cryptowatcher.config import OwnerSettings
from cryptowatcher.market import BybitREST, MarketError, evaluate_composite

NOW = 1800000000000
STEP = 300000


def rows():
    return [
        [
            NOW - (i + 1) * STEP,
            "100",
            "103",
            "97",
            "102" if i == 0 else "100",
            "1",
            "1200" if i == 0 else "400",
        ]
        for i in range(14)
    ]


def ticker():
    return {"lastPrice": "102", "turnover24h": "1000000"}


def test_composite_equality_closed_inputs_and_direction():
    s = OwnerSettings()
    result = evaluate_composite(rows(), ticker(), s, NOW)
    assert result and result["meets_signal"]
    assert result["turnover_spike_ratio"] == 3
    assert result["sma_tf_turnover"] == 400
    assert result["candle_end_ms"] == NOW
    open_row = [NOW, "100", "999", "1", "999", "1", "99999999"]
    assert evaluate_composite([open_row, *rows()], ticker(), s, NOW) == result
    down = rows()
    down[0][4] = "98"
    result = evaluate_composite(down, ticker(), s, NOW)
    assert result and result["meets_signal"] and result["price_change_tf"] < 0


@pytest.mark.parametrize(
    "changes", [{"price_move_min": 3}, {"turnover_spike_min": 4}, {"liquidity_floor_24h": 2000000}]
)
def test_each_composite_filter_blocks(changes):
    result = evaluate_composite(rows(), ticker(), OwnerSettings().changed(**changes), NOW)
    assert result and not result["meets_signal"]


def test_zero_incomplete_gap_and_invalid_windows():
    assert evaluate_composite(rows()[:3], ticker(), OwnerSettings(), NOW) is None
    zero = rows()
    for row in zero[1:]:
        row[6] = "0"
    assert evaluate_composite(zero, ticker(), OwnerSettings(), NOW) is None
    bad = rows()
    bad[3][0] -= STEP
    with pytest.raises(MarketError):
        evaluate_composite(bad, ticker(), OwnerSettings(), NOW)
    bad = rows()
    bad[0][4] = "nan"
    with pytest.raises(MarketError):
        evaluate_composite(bad, ticker(), OwnerSettings(), NOW)


async def test_rest_adapter_uses_bybit_clock_and_reports_missing_symbol():
    requests = []

    def respond(request):
        requests.append(request)
        payload = {
            "retCode": 0,
            "time": NOW,
            "result": {
                "list": [dict(ticker(), symbol="BTCUSDT"), dict(ticker(), symbol="ETHBTC")]
                if request.url.path.endswith("tickers")
                else rows()
            },
        }
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        adapter = BybitREST(client)
        result = await adapter.snapshot(
            replace(OwnerSettings(), alert_universe_mode="custom", custom_pairs=("BTCUSDT", "SOLUSDT"))
        )
        assert result.quotes["BTCUSDT"]["candle_end_ms"] == NOW
        assert result.errors == {"SOLUSDT": "instrument_not_in_ticker_snapshot"}
        assert all(request.url.host == "api.bybit.com" for request in requests)


async def test_owned_pool_reopens_after_timeout_and_waits_for_active_requests(monkeypatch):
    held_started = asyncio.Event()
    release_held = asyncio.Event()
    clients = []
    recovered_at = []
    closing_started = asyncio.Event()
    release_close = asyncio.Event()

    async def exhausted(request):
        if request.url.params.get("mode") == "held":
            held_started.set()
            await release_held.wait()
            return httpx.Response(200, json={"retCode": 0})
        raise httpx.PoolTimeout("fixture pool exhausted", request=request)

    async def recovered(_request):
        recovered_at.append(time.monotonic())
        return httpx.Response(200, json={"retCode": 0})

    def open_client(*_args, **_kwargs):
        handler = recovered if clients else exhausted
        client = original(transport=httpx.MockTransport(handler))
        if not clients:
            close = client.aclose

            async def held_close():
                closing_started.set()
                await release_close.wait()
                await close()

            client.aclose = held_close
        clients.append(client)
        return client

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", open_client)
    adapter = BybitREST()
    first = asyncio.create_task(adapter._get("/v5/market/time", {"mode": "held"}))
    waiting = None
    try:
        await asyncio.wait_for(held_started.wait(), 1)
        with pytest.raises(MarketError, match="market_request_failed"):
            await adapter._get("/v5/market/time", {})
        allowed_at = time.monotonic() + 0.25
        adapter._next_request = allowed_at
        waiting = asyncio.create_task(adapter._get("/v5/market/time", {}))
        await asyncio.sleep(0)
        assert len(clients) == 1 and not clients[0].is_closed and not waiting.done()
        release_held.set()
        assert await first == {"retCode": 0}
        await asyncio.wait_for(closing_started.wait(), 1)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert not clients[0].is_closed
        release_close.set()
        waiting = asyncio.create_task(adapter._get("/v5/market/time", {}))
        assert await asyncio.wait_for(waiting, 1) == {"retCode": 0}
        assert len(clients) == 2 and clients[0].is_closed and not clients[1].is_closed
        assert len(recovered_at) == 1
        assert recovered_at[0] >= allowed_at
        diagnostics = adapter.rest_diagnostics()
        assert diagnostics["pool_replacements"] == 1 and diagnostics["requests_active"] == 0
        assert diagnostics["last_error"]["kind"] == "PoolTimeout"
    finally:
        release_held.set()
        release_close.set()
        if waiting is not None and not waiting.done():
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
        await asyncio.gather(first, return_exceptions=True)
        await adapter.close()


async def test_external_pool_timeout_keeps_caller_owned_client():
    async def exhausted(request):
        raise httpx.PoolTimeout("fixture pool exhausted", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(exhausted)) as client:
        adapter = BybitREST(client)
        for _ in range(2):
            with pytest.raises(MarketError, match="market_request_failed"):
                await adapter._get("/v5/market/time", {})
        await adapter.close()
        assert adapter.client is client and not client.is_closed


async def test_pending_rest_request_respects_a_later_throttle_deadline():
    received = []

    async def handler(_request):
        received.append(time.monotonic())
        return httpx.Response(200, json={"retCode": 0})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        api = BybitREST(client)
        api._next_request = time.monotonic() + 0.15
        waiting = asyncio.create_task(api._get("/v5/market/time", {}))
        await asyncio.sleep(0)
        assert api._rate_lock.locked()
        later = time.monotonic() + 0.25
        api._next_request = later
        assert await asyncio.wait_for(waiting, 1) == {"retCode": 0}
        assert len(received) == 1 and received[0] >= later
