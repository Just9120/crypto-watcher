"""Synthetic candles and observation helpers for archived layout fixtures."""

from cryptowatcher.events import EventEngine
from cryptowatcher.sources import Candle

MINUTE = 60_000
DAY = 86_400_000
NOW = 1_800_000_000_000


def future(start=NOW):
    return [
        Candle.parse(
            [start + i * MINUTE, 100, 104 + i, 96 + i, 101 + i, 1, 100],
            "1m",
            "rest",
            NOW + 10 * MINUTE,
            NOW + 10 * MINUTE,
        )
        for i in range(5)
    ]


def observe(store, worker, now=NOW):
    engine = EventEngine(store, on_event=worker.admit)
    candles = [
        Candle.parse(
            [
                now - (24 - i) * MINUTE,
                100,
                104 if i == 23 else 101,
                99,
                102 if i == 23 else 100,
                1,
                1200 if i == 23 else 400,
            ],
            "1m",
            "websocket",
            now,
            now,
        )
        for i in range(24)
    ]
    engine.observe("spot/BTCUSDT/1m", candles, 1e6, 0.01, now, live=True)
    return engine
