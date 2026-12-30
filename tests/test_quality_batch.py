import time

import pytest

from cryptowatcher import numeric_pool, quality_frames, quality_packets
from cryptowatcher.market_storage import enable
from cryptowatcher.quality_layout import put
from cryptowatcher.storage import encode
from tests.test_quality_packets import fact, metric, save


@pytest.mark.parametrize("framed", [False, True])
@pytest.mark.parametrize("count,extra", [(1, 8), (7, 9), (64, 32), (120, 8)])
def test_bulk_append_preserves_order_prefix_ids_leases_and_frame_gc(store, count, extra, framed):
    enable(store.db)
    values = [fact(i) for i in range(count)]
    added = [fact(10000 + i, [metric(100000 + i * 20 + j) for j in range(20)]) for i in range(extra)]
    expected = encode([*values, *added])
    with store.db:
        raw = save(store, values)
    if framed:
        quality_frames.install(store.db)
        source = store.db.execute("SELECT day,cohort,chunk,facts FROM market_quality_blocks").fetchone()
        prepared = quality_frames.prepare(store.db, source)
        assert prepared is not None
        with store.db:
            store.db.execute("BEGIN IMMEDIATE")
            quality_frames.publish(store.db, [prepared])
        raw = bytes(store.db.execute("SELECT facts FROM market_quality").fetchone()[0])
    prefix = quality_packets._append_rows(store.db, raw)
    owners = set(quality_packets.ownership(store.db, raw)["numeric"])
    numbers = numeric_pool.raw_many(store.db, owners)
    with store.db:
        result = quality_packets.append_many(store.db, raw, added, "cohort", expected_count=count)
        assert quality_packets._append_rows(store.db, result)[:count] == prefix
        put(
            store.db,
            (20000, "cohort", 0, 20366, encode({"detector": "price"}), "{}", result, count + extra),
        )
    assert encode([*values, *added]) == expected
    assert encode(quality_packets.unpack(store.db, result)) == expected
    assert numeric_pool.raw_many(store.db, owners) == numbers
    if framed:
        with store.db:
            store.db.execute("BEGIN IMMEDIATE")
            quality_frames.collect(store.db, time.monotonic() + 5)
        assert numeric_pool.raw_many(store.db, owners) == numbers
        assert encode(quality_packets.unpack(store.db, result)) == expected
    assert not store.db.execute("PRAGMA foreign_key_check").fetchall()


def test_bulk_append_keeps_unknown_metric_types_and_incomplete_method_metadata(store):
    enable(store.db)
    values = [fact(i) for i in range(8)]
    added = [fact(30, []), fact(31, [{"future_metric": -0.0, "integer": 2**300}])]
    added[0].update(state="EXPIRED_RETENTION_INCOMPLETE", previous_state="PENDING")
    added[0]["comparator_sets"] = [
        {"methodology_version": "old", "offset": 0, "count": 0, "limitations": ["MISSING_WINDOW"]}
    ]
    with store.db:
        raw = save(store, values)
        result = quality_packets.append_many(store.db, raw, added, "cohort", expected_count=8)
    assert encode(quality_packets.unpack(store.db, result)) == encode([*values, *added])


@pytest.mark.parametrize("extra,expected", [([], 8), ([fact(20)] * 121, 8), ([fact(20)], 7)])
def test_bulk_append_rejects_empty_oversized_or_stale_count_before_interning(store, extra, expected):
    enable(store.db)
    with store.db:
        raw = save(store, [fact(i) for i in range(8)])
    before = list(store.db.iterdump())
    with pytest.raises(ValueError):
        quality_packets.append_many(store.db, raw, extra, "cohort", expected_count=expected)
    assert list(store.db.iterdump()) == before
