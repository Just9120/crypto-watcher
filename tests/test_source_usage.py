import pytest

from cryptowatcher.storage_meter import report
from tests.legacy_market import NOW
from tests.test_bounded_storage import bounded


@pytest.mark.parametrize("mode", ["hot", "tile", "fallback"])
def test_source_usage_is_unique_transactional_and_unchanged_by_transfer_renewal_or_retry(
    store, monkeypatch, mode
):
    from contextlib import closing
    from dataclasses import asdict

    from cryptowatcher import candle_blocks as blocks
    from cryptowatcher import context_tiles
    from cryptowatcher.market_storage import admit, save_context
    from cryptowatcher.sources import Candle
    from cryptowatcher.storage import Store
    from tests.test_candle_access import writer

    bounded(store)
    value = asdict(Candle.parse([NOW - 60000, 100, 101, 99, 100, 1, 100], "1m", "fixture", NOW, NOW))
    points = []
    with store.db:
        sid, start, _ = admit(store.db, "spot/BTCUSDT/1m", value)
        for i in range(8):
            context = {
                "available_at_ms": NOW + i * 60000,
                "market_observation_ms": NOW + i * 60000,
                "values": {"price": str(100 + i)},
            }
            points.append((context, save_context(store.db, "ticker", "spot/BTCUSDT", context)))
    initial = report(store, NOW)["source_usage"]
    if mode != "hot":
        writer(store)
        context_tiles.install(store.db, store.cached_bytes)
        with store.db:
            blocks.import_tile(store.db, sid, start)
            context_tiles.publish(store.db, [point for _, point in points])
        assert report(store, NOW)["source_usage"] == initial
    if mode == "fallback":

        def unavailable(*args, **kwargs):
            raise blocks.codec.Capacity("fixture fallback")

        monkeypatch.setattr(blocks, "_admit_groups", unavailable)
    context = points[0][0]
    with store.db:
        admit(store.db, "spot/BTCUSDT/1m", value, needed_until=NOW)
        save_context(store.db, "ticker", "spot/BTCUSDT", context, anchor=NOW)
    first = report(store, NOW)["source_usage"]
    assert first["candles"]["arrived_bytes"] == initial["candles"]["arrived_bytes"]
    assert first["candles"]["first_used_bytes"] == first["candles"]["arrived_bytes"]
    assert 0 < first["context"]["first_used_bytes"] < first["context"]["arrived_bytes"]
    with store.db:
        for _ in range(2):
            admit(store.db, "spot/BTCUSDT/1m", value, needed_until=NOW + 60000)
            save_context(store.db, "ticker", "spot/BTCUSDT", context, anchor=NOW + 60000)
    assert report(store, NOW)["source_usage"] == first
    with pytest.raises(RuntimeError), store.db:
        admit(store.db, "spot/BTCUSDT/1m", {**value, "close": 100.5}, needed_until=NOW)
        save_context(store.db, "ticker", "spot/BTCUSDT", points[1][0], anchor=NOW)
        raise RuntimeError("rollback whole source transaction")
    assert report(store, NOW)["source_usage"] == first
    with closing(Store(store.path, store.owner_id, readonly=True)) as reader:
        before = reader.db.total_changes
        assert report(reader, NOW)["source_usage"] == first
        assert reader.db.total_changes == before
