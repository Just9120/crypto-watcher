import pytest

from cryptowatcher.events import History
from cryptowatcher.market import MarketError
from cryptowatcher.source_context import CONTEXT_PREFIX, CONTEXT_WINDOW_MS, at, expire_retired_context, save
from cryptowatcher.sources import WINDOW_SIZE, Candle, Sources
from cryptowatcher.storage import Store

STEP = 60_000


def test_retired_context_requires_completed_discovery_and_preserves_recent_snapshots(store):
    now = 3 * CONTEXT_WINDOW_MS
    active, retired, undiscovered = "spot/ACTIVE", "spot/OLD", "linear/UNKNOWN"
    with store.db:
        for instrument in (active, retired, undiscovered):
            save(store, "ticker", instrument, {"available_at_ms": 1})
        save(store, "ticker", retired, {"available_at_ms": now})
    cursor = CONTEXT_PREFIX
    for _ in range(4):
        cursor = expire_retired_context(store, cursor, {active}, {"spot"}, now)
    assert at(store, "ticker", retired, now - 1) is None
    assert at(store, "ticker", retired, now) == {"available_at_ms": now}
    for instrument in (active, undiscovered):
        assert at(store, "ticker", instrument, now) == {"available_at_ms": 1}


def test_retired_windows_expire_after_restart_without_disturbing_subscriptions_or_recent_history(store):
    writer = Sources(store)
    stale = "spot/AUSDT/1m"
    active = "spot/BUSDT/1m"
    recent = "spot/CUSDT/1m"
    for stream in (stale, active, recent):
        writer.put(stream, [candle(1), candle(2)])
    now = (WINDOW_SIZE + 5) * STEP
    writer.put(recent, [candle(WINDOW_SIZE + 3)])
    # The new process has no in-memory list of streams retired before the restart.
    reopened = Sources(store)
    for _ in range(4):
        reopened.expire_retired_window({active}, now)
    check = Sources(store)
    for stream in (stale, active, recent):
        check.load(stream)
    assert not check.windows[stale]
    assert check.windows[active] == writer.windows[active]
    assert check.windows[recent] == writer.windows[recent]
    # A new subscription can bootstrap even after its earlier window expired.
    check.put(stale, [candle(WINDOW_SIZE + 5)])
    assert len(check.windows[stale]) == 1


@pytest.mark.parametrize("normalized", [False, True])
def test_source_consumer_failure_keeps_database_and_published_ram_unchanged(store, normalized):
    if normalized:
        from .test_bounded_storage import bounded

        bounded(store)
    sources = Sources(store)
    stream = "spot/BTCUSDT/1m"
    sources.put(stream, [candle(1)], live=True)
    old = sources.windows[stream]
    original = dict(old)
    old_live, old_blocked = dict(sources.live), dict(sources.blocked)

    def fail(candidate, advanced):
        assert store.db.in_transaction and advanced
        assert candidate.windows[stream][2 * STEP] == candle(2)
        assert sources.windows[stream] == original
        History(store).put("owned-source-consumer", {"source": 2})
        raise RuntimeError("source and consumer rollback")

    with pytest.raises(RuntimeError, match="source and consumer rollback"):
        sources.put(stream, [candle(2)], live=True, after_write=fail)
    assert sources.windows[stream] is old and old == original
    assert sources.live == old_live and sources.blocked == old_blocked
    assert History(store).get("owned-source-consumer") is None
    reopened_sources = Sources(store)
    reopened_sources.load(stream)
    assert reopened_sources.windows[stream] == original
    assert not store.db.in_transaction


def test_source_consumer_sees_final_gap_and_recovery_state_before_publication(store):
    sources = Sources(store)
    stream = "spot/BTCUSDT/1m"
    sources.put(stream, [candle(1)], live=True)
    observed = []

    def capture(candidate, advanced):
        observed.append((advanced, dict(candidate.blocked), dict(candidate.live)))
        assert sources.live[stream] == STEP

    sources.put(stream, [candle(3)], live=True, after_write=capture)
    assert observed == [(True, {stream: "candle_gap"}, {})]
    assert sources.blocked[stream] == "candle_gap" and not sources.live

    def recovered(candidate, advanced):
        assert not advanced and not candidate.blocked and not candidate.live
        assert sources.blocked[stream] == "candle_gap"

    sources.put(stream, [candle(2)], recovery=True, after_write=recovered)
    assert not sources.blocked and not sources.live


def candle(index, close=100, tf="1m"):
    step = int(tf[:-1]) * STEP
    return Candle.parse(
        [index * step, 100, max(101, close), 99, close, 10, 1000], tf, "ws", 1, (index + 1) * step
    )


def test_recovery_correction_updates_existing_source_without_reinserting_row(store):
    sources = Sources(store)
    stream = "spot/BTCUSDT/1m"
    sources.put(stream, [candle(1)], recovery=True)
    key = Sources.prefix(stream) + f"{STEP:016d}"
    rowid = store.db.execute("SELECT rowid FROM runtime WHERE key=?", (key,)).fetchone()[0]
    sources.put(stream, [candle(1, close=101)], recovery=True)
    assert store.db.execute("SELECT rowid FROM runtime WHERE key=?", (key,)).fetchone()[0] == rowid
    assert store.get_runtime(key)["close"] == 101
    assert sources.rows(stream, 1)[0][4] == 101
    assert not sources.live


def test_market_tf_identity_restart_backup_and_no_historical_live(store, tmp_path):
    sources = Sources(store)
    for stream in ("spot/BTCUSDT/1m", "linear/BTCUSDT/1m", "spot/BTCUSDT/3m"):
        sources.put(stream, [candle(1, tf=stream.split("/")[-1])], live=True)
    assert len(sources.windows) == 3
    revision = store.snapshot().revision
    backup = tmp_path / "backup.sqlite3"
    store.backup(backup)
    copy = Store(backup, store.owner_id)
    try:
        restored = Sources(copy)
        assert restored.rows("spot/BTCUSDT/1m", 20) == sources.rows("spot/BTCUSDT/1m", 20)
        assert restored.live == {}
        assert copy.snapshot().revision == revision
    finally:
        copy.close()


def test_duplicate_out_of_order_gap_conflict_and_recovery(store):
    sources = Sources(store)
    stream = "spot/BTCUSDT/1m"
    sources.put(stream, [candle(1), candle(2)], recovery=True)
    sources.put(stream, [candle(3)], live=True)
    changes = store.db.total_changes
    assert not sources.put(stream, [candle(3)], live=True)
    assert store.db.total_changes == changes
    sources.live.clear()
    assert not sources.put(stream, [candle(0)], live=True)
    assert not sources.live
    sources.put(stream, [candle(5)], live=True)
    assert sources.blocked[stream] == "candle_gap" and not sources.live
    sources.put(stream, [candle(4), candle(5)], recovery=True)
    assert not sources.blocked and not sources.live
    with pytest.raises(MarketError, match="conflicting_closed_candle"):
        sources.put(stream, [candle(5, close=101)], live=True)
    assert sources.blocked
    sources.put(stream, [candle(5, close=101)], recovery=True)
    assert not sources.blocked and not sources.live


def test_persisted_candles_match_bounded_calculation_window(store):
    sources = Sources(store)
    stream = "linear/BTCUSDT/1m"
    sources.put(stream, [candle(i) for i in range(WINDOW_SIZE + 30)], recovery=True)
    assert len(sources.windows[stream]) == WINDOW_SIZE
    assert (
        store.db.execute("SELECT COUNT(*) FROM runtime WHERE key LIKE 'source:v1:candle:%'").fetchone()[0]
        == WINDOW_SIZE
    )
    reopened = Sources(store)
    reopened.load(stream)
    assert reopened.windows[stream] == sources.windows[stream]
    with pytest.raises(MarketError, match="lookback_exceeds"):
        sources.rows(stream, WINDOW_SIZE + 1)


@pytest.mark.parametrize(
    "row,now,reason",
    [
        ([1, 100, 101, 99, 100, 1, 100], STEP, "boundary"),
        ([0, 100, 101, 99, 100, 1, 100], STEP - 1, "unclosed"),
        ([0, 100, 99, 99, 100, 1, 100], STEP, "values"),
        ([0, 100, 101, 99, 100, -1, 100], STEP, "values"),
        ([0, 100, 101, 99, "NaN", 1, 100], STEP, "number"),
    ],
)
def test_invalid_sources_rejected(row, now, reason):
    with pytest.raises(MarketError, match=reason):
        Candle.parse(row, "1m", "rest", 0, now)


def test_higher_timeframes_require_complete_aligned_bars_and_exclude_future(store):
    sources = Sources(store)
    step = 15 * STEP

    def bar(i, close):
        return Candle.parse(
            [i * step, 100, 120, 90, close, 1, 100], "15m", "websocket", (i + 1) * step, (i + 1) * step
        )

    bars = [bar(i, 100 + i) for i in range(4)]
    result = sources.higher_timeframes("spot/BTCUSDT/15m", bars)
    assert result["1h"]["change_pct"] == pytest.approx(3)
    assert result["30m"]["end_ms"] == 4 * step
    sources.windows["spot/BTCUSDT/15m"] = {b.start: b for b in [*bars[1:], bar(4, 120)]}
    result = sources.higher_timeframes("spot/BTCUSDT/1m", [candle(63)])
    assert "1h" not in result
    assert result["30m"]["close"] == 103
