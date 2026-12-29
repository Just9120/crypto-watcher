import hashlib
import math
import random

import pytest

from cryptowatcher import (
    compact_json,
)
from cryptowatcher.events import History
from cryptowatcher.market_storage import decoded, enable
from cryptowatcher.quality_summary import encode_facts
from cryptowatcher.record_codec import binary_payload, pack_binary, pack_binary_v2
from cryptowatcher.storage import encode
from tests.legacy_market import DAY, MINUTE, NOW

from .test_bounded_storage import legacy_method  # noqa: F401


def test_typed_records_keep_exact_numeric_types_unicode_and_legacy_bytes():
    rng = random.Random(1729)
    for _ in range(100):
        value = {
            "numbers": [rng.getrandbits(90), rng.random(), -0.0, 2.0, 2, None, True],
            "unknown": {"unicode": "РџСЂРёРјРµСЂ рџЊђ", "id": "12345678-1234-1234-1234-123456789abc"},
            "sha256": hashlib.sha256(b"source").hexdigest(),
        }
        raw = encode(value)
        assert binary_payload(pack_binary(raw)) == raw
        assert binary_payload(pack_binary_v2(raw)) == raw
    huge = encode({"exact_integer": 1 << 9000})
    assert binary_payload(pack_binary(huge)) == huge
    noncanonical = '{ "x": 0.0175454454105349, "x2": -0.0 }'
    assert binary_payload(pack_binary(noncanonical)) == noncanonical


@pytest.mark.parametrize("raw", [b"\xff", b"\x06\xff\xff\xff\x7f", b"\x08\xff\x7f", b"\x04", b"\x00extra"])
def test_typed_decoder_rejects_invalid_tags_bounds_and_truncation(raw):
    with pytest.raises(ValueError):
        compact_json.unpack(raw, 1000)


def test_quality_columns_preserve_all_facts_and_reduce_dense_comparator_payloads():
    from cryptowatcher.market_storage import encoded

    rng = random.Random(41)
    facts = [
        {
            "metrics": {"price_return_pct": rng.random(), "mfe_pct": rng.random(), "mae_pct": -rng.random()},
            "strength": 1 + rng.random(),
            "state": "COMPLETE",
            "previous_state": "COMPLETE",
            "noise": 0.1,
            "classification": "CONTINUATION",
            "completeness": {"expected_candles": 15, "observed_candles": 15},
            "comparator_metrics": [{"price_return_pct": rng.random()} for _ in range(20)],
            "comparator_sets": [{"methodology_version": "1", "count": 20, "offset": 0, "sample_size": 20}],
            "limitations": [],
        }
        for _ in range(128)
    ]
    packed = encode_facts(facts)
    assert encode(decoded(packed, 1024 * 1024)) == encode(facts)
    assert len(packed) < len(encoded(facts)) * 0.8
    assert math.copysign(1, decoded(encode_facts([{"v": -0.0}]), 1000)[0]["v"]) == -1


def test_forecast_does_not_turn_balanced_queue_churn_into_thirty_day_growth(store):
    from cryptowatcher.storage_meter import report, sample

    enable(store.db)
    store.bounded = True
    store.clock_ms = lambda: NOW
    h = History(store)
    sample(store, NOW)
    with store.db:
        for i in range(100):
            key = f"hold:spot/BTCUSDT/1m:{i}"
            h.put(key, {"start": NOW, "end": NOW + MINUTE})
            h.delete(key)
    value = report(store, NOW + MINUTE)
    for category in ("pending_holds", "service_indexes"):
        row = next(r for r in value["forecast"] if r["category"] == category)
        assert row["gross_bytes_per_day"] > 0
        assert row["projected_logical_bytes"] == 0
        assert row["net_bytes_per_day_excluding_repack"] == 0


def test_due_service_lookup_skips_large_expired_detail_population(store):
    enable(store.db)
    store.bounded = True
    store.clock_ms = lambda: NOW
    h = History(store)
    with store.db:
        for i in range(1000):
            h.put(f"event-head:{i}", {"event_id": str(i)})
        h.put("outbox:telegram:one", {"state": "DELIVERED", "event_id": "1", "completed_ms": NOW})
    from cryptowatcher.expiry_index import due_services

    steps = 0

    def budget():
        nonlocal steps
        steps += 1
        return int(steps > 10)

    store.db.set_progress_handler(budget, 100)
    try:
        rows = due_services(store.db, NOW + 31 * DAY, 20)
    finally:
        store.db.set_progress_handler(None, 0)
    assert len(rows) == 1 and rows[0][0] == "radar:v1:outbox:telegram:one"


def test_pre_extension_index_snapshot_is_explicitly_stale_without_losing_evidence(store):
    from cryptowatcher.storage_meter import report

    enable(store.db)
    store.bounded = True
    old = {"state": "PASS", "at_ms": NOW, "tables": {"runtime": 4096}, "total_index_bytes": 4096}
    with store.db:
        store.put_runtime("storage_index_measurement", old)
    value = report(store, NOW + MINUTE)
    assert value["indexes"]["state"] == "STALE"
    assert value["indexes"]["at_ms"] == NOW
    assert store.get_runtime("storage_index_measurement") == old
