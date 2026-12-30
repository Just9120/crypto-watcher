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


def observe(store, now=NOW):
    engine = EventEngine(store)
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


def load_legacy_records(store):
    """Replay frozen record values into the legacy codec without evaluating signals or outcomes."""
    import gzip
    from contextlib import closing
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from cryptowatcher.events import History
    from cryptowatcher.storage import Store

    fixture = Path(__file__).with_name("fixtures") / "legacy-settled-bfc4c7a.sqlite3.gz"
    with TemporaryDirectory() as temporary:
        path = Path(temporary) / "source.sqlite3"
        path.write_bytes(gzip.decompress(fixture.read_bytes()))
        with closing(Store(path, 100001, readonly=True)) as source, store.db:
            original, target = History(source), History(store)
            for kind in ("event", "episode", "outcome"):
                for _, record in original.items(kind + ":"):
                    target.version(kind, record)
            for key, binding in original.items("history:"):
                target.put(key, binding)
