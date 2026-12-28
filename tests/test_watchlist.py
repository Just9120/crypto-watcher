from dataclasses import replace

import pytest

from cryptowatcher.config import ConfigError
from cryptowatcher.events import EventEngine, telegram_pending_key
from cryptowatcher.sources import Candle
from cryptowatcher.telegram_delivery import TelegramDelivery
from cryptowatcher.universe import classify
from cryptowatcher.watchlist import HOLD_MS, RUNTIME_KEY, SELECTION_DELAY_MS, Watchlist

from .test_universe import metadata

CLOSE = 1_800_000_000_000
STEP = 300_000


def candles(end, *, price=110, ratio=5):
    return [
        Candle.parse(
            [close - STEP, 100, max(value, 100) + 1, 99, value, 10, 100 * volume],
            "5m",
            "websocket",
            close,
            close,
        )
        for close in range(end - 23 * STEP, end + 1, STEP)
        for value, volume in ([(price, ratio)] if close == end else [(100, 1)])
    ]


def populate(keys):
    instruments = {}
    for key in keys:
        market, symbol = key.split("/")
        inst, reason = classify(market, metadata(symbol=symbol, market=market))
        assert inst is not None, reason
        instruments[key] = inst
    return instruments


def test_autofill_ranks_fresh_liquid_pairs_and_persists_ten_tokens(store):
    before = store.snapshot()
    manual = ("spot/PINUSDT", "linear/PINUSDT")
    store.update(before.revision, before.settings.changed(watchlist=manual))
    snapshot = store.snapshot()
    weak = tuple(f"spot/COIN{i}USDT" for i in range(12))
    strong = ("spot/STRONGUSDT", "linear/STRONGUSDT")
    illiquid = "spot/LOWUSDT"
    historic = "spot/HISTORYUSDT"
    rolled_back = "spot/ROLLBACKUSDT"
    instruments = populate((*manual, *weak, *strong, illiquid, historic, rolled_back))
    watch = Watchlist(store)
    engine = EventEngine(store, on_watch_candidate=watch.offer)
    for i, key in enumerate(weak):
        engine.observe(key + "/5m", candles(CLOSE, price=105 + i), 2_000_000, 0.01, CLOSE, live=True)
    for key in strong:
        engine.observe(key + "/5m", candles(CLOSE, ratio=50), 2_000_000, 0.01, CLOSE, live=True)
    engine.observe(illiquid + "/5m", candles(CLOSE, ratio=100), 10, 0.01, CLOSE, live=True)
    engine.observe(historic + "/5m", candles(CLOSE, ratio=100), 2_000_000, 0.01, CLOSE, live=False)
    store.db.execute("BEGIN")
    try:
        engine.observe(
            rolled_back + "/5m", candles(CLOSE, ratio=100), 2_000_000, 0.01, CLOSE, live=True, commit=False
        )
    finally:
        store.db.rollback()
    now = CLOSE + SELECTION_DELAY_MS
    watch.refresh(snapshot.settings, instruments, instruments.keys(), now)
    automatic = watch.automatic(snapshot.settings, instruments, now)
    assert len(watch.grouped((*manual, *(row.instrument for row in automatic)), instruments)) == 10
    assert {row.instrument for row in automatic} == {*strong, *weak[4:]}
    assert watch.manual(snapshot.settings, instruments) == manual
    assert Watchlist(store).automatic(snapshot.settings, instruments, now) == automatic
    assert store.snapshot() == snapshot
    assert Watchlist(store).automatic(snapshot.settings, instruments, CLOSE + HOLD_MS) == ()


def test_legacy_watchlist_releases_expired_5m_slot_and_fills_after_selection_delay(store):
    from dataclasses import asdict

    keys = tuple(f"spot/COIN{i}USDT" for i in range(11))
    pinned = keys[0]
    alternatives = keys[1:]
    snapshot = store.snapshot()
    settings = store.update(snapshot.revision, snapshot.settings.changed(watchlist=(pinned,))).settings
    instruments = populate(keys)
    watch = Watchlist(store)
    engine = EventEngine(store, on_watch_candidate=watch.offer)
    for key in alternatives[:-1]:
        engine.observe(key + "/5m", candles(CLOSE), 2_000_000, 0.01, CLOSE, live=True)
    watch.refresh(settings, instruments, instruments, CLOSE + SELECTION_DELAY_MS)
    assert len(watch.selected) == 9
    store.put_runtime(
        RUNTIME_KEY,
        [
            {**asdict(row), "expires_ms": CLOSE + HOLD_MS, "fresh_until_ms": CLOSE + STEP}
            for row in watch.selected
        ],
    )
    watch = Watchlist(store)
    engine.on_watch_candidate = watch.offer
    expiry = CLOSE + 2 * STEP
    assert len(watch.automatic(settings, instruments, expiry)) == 9
    assert watch.automatic(settings, instruments, expiry + 1) == ()
    engine.observe(alternatives[-1] + "/5m", candles(expiry), 2_000_000, 0.01, expiry, live=True)
    watch.refresh(settings, instruments, instruments, expiry + 1)
    assert watch.selected == ()
    watch.refresh(settings, instruments, instruments, expiry + SELECTION_DELAY_MS)
    assert [row.instrument for row in watch.selected] == [alternatives[-1]]
    assert watch.manual(settings, instruments) == (pinned,)


def test_new_pin_replaces_an_automatic_slot_without_changing_owner_settings(store):
    snapshot = store.snapshot()
    keys = tuple(f"spot/COIN{i}USDT" for i in range(11))
    instruments = populate(keys)
    watch = Watchlist(store)
    engine = EventEngine(store, on_watch_candidate=watch.offer)
    for key in keys:
        engine.observe(key + "/5m", candles(CLOSE), 2_000_000, 0.01, CLOSE, live=True)
    now = CLOSE + SELECTION_DELAY_MS
    watch.refresh(snapshot.settings, instruments, instruments.keys(), now)
    assert len(watch.automatic(snapshot.settings, instruments, now)) == 10
    settings = replace(snapshot.settings, watchlist=keys[9:])
    watch.validate_change((), settings.watchlist, instruments)
    watch.refresh(settings, instruments, instruments.keys(), now)
    assert len(watch.automatic(settings, instruments, now)) == 8
    assert watch.manual(settings, instruments) == keys[9:]
    assert set(keys[9:]).isdisjoint(row.instrument for row in watch.selected)
    with pytest.raises(ConfigError, match="10 токенов"):
        watch.validate_change((), keys, instruments)
    watch.validate_change(keys, keys[:-1], instruments)
    assert store.snapshot() == snapshot


def test_priority_queue_keeps_normal_capacity_and_ignores_future_retries(store):
    delivery = TelegramDelivery(store, store.owner_id, lambda *_: "", lambda _: None)
    with store.db:
        for i in range(23):
            for priority in (True, False):
                candidate = {
                    "delivery_id": f"{priority}-{i:02d}",
                    "next_attempt_ms": CLOSE + (1 if i == 22 else 0),
                    "priority": priority,
                }
                delivery.history.put(
                    telegram_pending_key(candidate), {"delivery_id": candidate["delivery_id"]}
                )
    batch = [binding["delivery_id"] for _, binding in delivery.due(CLOSE)]
    assert batch == [f"True-{i:02d}" for i in range(16)] + [f"False-{i:02d}" for i in range(4)]
    with store.db:
        for key, binding in delivery.due(CLOSE):
            assert binding["delivery_id"] in batch
            delivery.history.delete(key)
    following = [binding["delivery_id"] for _, binding in delivery.due(CLOSE)]
    assert following == [f"True-{i:02d}" for i in range(16, 22)] + [f"False-{i:02d}" for i in range(4, 18)]


def test_contract_multiplier_does_not_create_a_second_token_slot(store):
    keys = ("spot/PEPEUSDT", "linear/1000PEPEUSDT", "spot/1000PEPEUSDT", "linear/1000UNRELATEDUSDT")
    watch = Watchlist(store)
    assert watch.grouped(keys, populate(keys)) == {
        "PEPE": list(keys[:2]),
        "1000PEPE": [keys[2]],
        "1000UNRELATED": [keys[3]],
    }
