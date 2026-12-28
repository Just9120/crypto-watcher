"""Episode summaries survive staggered detail expiry without double counting."""

import json
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cryptowatcher import outcomes
from cryptowatcher.analytics import cohorts
from cryptowatcher.bot import Controller
from cryptowatcher.events import EventEngine, History
from cryptowatcher.expiry_index import owned_hot, renew
from cryptowatcher.export import Selection, ndjson
from cryptowatcher.market_storage import enable, read
from cryptowatcher.outcomes import DAY, MINUTE, OutcomeWorker, Retention
from cryptowatcher.quality_summary import archive_facts, month_boundary, prepare_event_facts
from cryptowatcher.sources import Candle, Sources
from cryptowatcher.storage import StateError, Store
from cryptowatcher.storage_repack import normalized_record

from .conftest import update
from .test_candle_access import writer as enable_candle_tiles
from .test_catalogue_repack import complete
from .test_events import NOW, delivery, observe, selected


def populate(store, *, tiled=False):
    enable(store.db)
    store.bounded = True
    store.clock_ms = lambda: NOW
    if tiled:
        enable_candle_tiles(store)
    worker = OutcomeWorker(store)
    engine = EventEngine(store, selected("price", "composite"), on_event=worker.admit)
    observe(engine)
    observe(engine, NOW + MINUTE)
    observe(engine, NOW + 2 * MINUTE)
    observe(engine, NOW + 3 * MINUTE, tf="3m")
    end = NOW + 60 * MINUTE
    sources = Sources(store)
    stream = "spot/BTCUSDT/1m"
    sources.load(stream)
    sources.put(
        stream,
        [
            sources.windows[stream].get(t)
            or Candle.parse([t, 102, 103, 101, 102, 1, 400], "1m", "rest", end, end)
            for t in range(NOW, end, MINUTE)
        ],
    )
    worker.work(end)
    assert len(engine.history.events()) == 4
    assert all(r["state"] == "COMPLETE" for _, r in engine.history.items("outcome-head:"))
    return engine.history


def test_partial_expiry_readonly_export_frozen_method_and_calendar_ttl(store, monkeypatch):
    history = populate(store)
    groups = ("detector", "timeframe", "strength", "settings")
    before = cohorts(store, groups)["cohorts"]
    assert len(before) == 16 and {r["sample_size"] for r in before} == {1}
    origin = history.get("episode-head:" + history.events()[0]["episode_id"])["origin_event_id"]
    monkeypatch.setattr(outcomes, "METHOD", "future-default")
    retention = Retention(store)
    for _ in range(20):
        retention.work(NOW + 30 * DAY + 1, batch=1)
        if history.metadata("event-head:" + origin) is None:
            break
    assert history.metadata("event-head:" + origin) is None
    assert history.events(1)  # Later confirmations have not reached 30 days.
    assert cohorts(store, groups)["cohorts"] == before
    with closing(Store(store.path, store.owner_id, readonly=True)) as reader:
        exported = [json.loads(line) for line in ndjson(reader, Selection(detector="composite"))]
        summaries = [r["record"] for r in exported if r["type"] == "quality_summary"]
        assert {r["dimensions"]["timeframe"] for r in summaries} == {"1m", "3m"}
        assert {r["dimensions"]["methodology_version"] for r in summaries} == {"2"}
        assert all(r["facts"][0]["metrics"] and not r["detail_available"] for r in summaries)
        assert all("source_inputs" not in r["facts"][0] for r in summaries)
        assert reader.db.total_changes == 0
    for _ in range(100):
        retention.work(NOW + 31 * DAY, batch=1)
        if not history.events(1):
            break
    assert not history.events(1)
    assert cohorts(store, groups)["cohorts"] == before
    assert store.db.execute("SELECT count(*) FROM market_episode_results").fetchone()[0] == 4
    assert store.db.execute("SELECT count(*) FROM market_episode_members").fetchone()[0] == 4
    counted = store.db.execute(
        "SELECT records,logical_bytes FROM market_counts WHERE category='quality_episodes'"
    ).fetchone()
    provenance_count = store.db.execute("SELECT count(*) FROM market_episode_provenance").fetchone()[0]
    assert provenance_count == 3  # Origin settings and two detector definitions, not a copy per result.
    assert (
        store.db.execute("SELECT count(DISTINCT provenance) FROM market_episode_results").fetchone()[0] == 1
    )
    assert counted[0] == 8 + provenance_count and counted[1] > 0
    retention.work(NOW + 32 * DAY)
    assert cohorts(store, groups)["cohorts"] == before
    expires = month_boundary(NOW // DAY, 12) * DAY
    retention.work(expires - 1)
    assert cohorts(store, groups)["cohorts"] == before
    retention.work(expires)
    assert cohorts(store, groups)["cohorts"] == []
    assert store.db.execute("SELECT count(*) FROM market_episode_members").fetchone()[0] == 0
    assert tuple(
        store.db.execute(
            "SELECT records,logical_bytes FROM market_counts WHERE category='quality_episodes'"
        ).fetchone()
    ) == (0, 0)


def test_summary_rollback_and_conflicting_numeric_result_preserve_details(store):
    history = populate(store)
    event = history.events()[0]
    prepared = prepare_event_facts(store, event)
    before = list(store.db.iterdump())
    with pytest.raises(RuntimeError), store.db:
        archive_facts(store, prepared)
        raise RuntimeError("interrupted expiry")
    assert list(store.db.iterdump()) == before
    with store.db:
        archive_facts(store, prepared)
    baseline = list(store.db.iterdump())
    changed = [(day, group, provenance, {**fact, "noise": 999}) for day, group, provenance, fact in prepared]
    with pytest.raises(StateError, match="Conflicting immutable"), store.db:
        archive_facts(store, changed)
    assert list(store.db.iterdump()) == baseline
    assert History(store).metadata("event-head:" + event["event_id"]) is not None


def test_archival_uses_saved_numbers_when_raw_source_windows_are_unavailable(store, monkeypatch):
    from cryptowatcher import market_storage

    history = populate(store)
    event = history.metadata("event-head:" + history.events()[0]["event_id"])

    def unavailable(*args, **kwargs):
        raise StateError("Raw source lease expired")

    monkeypatch.setattr(market_storage, "restore_window", unavailable)
    prepared = prepare_event_facts(store, event)
    assert len(prepared) == 4
    assert all(fact["state"] == "COMPLETE" and fact["metrics"] for _, _, _, fact in prepared)
    with store.db:
        archive_facts(store, prepared)
    assert store.db.execute("SELECT count(*) FROM market_episode_results").fetchone()[0] == 4


def test_long_downtime_gc_keeps_episode_origin_until_last_overdue_member_is_archived(store):
    history = populate(store)
    retention = Retention(store)
    now = NOW + 400 * DAY
    # One member per batch guarantees the root is retired before its later
    # confirmations. Annual GC must not remove the only shared frozen result
    # while those other overdue details still await cleanup.
    retention.work(now, batch=1)
    assert history.count("event-head:") == 3
    assert store.db.execute("SELECT count(*) FROM market_episode_results").fetchone()[0] == 4
    for _ in range(40):
        retention.work(now, batch=1)
        if (
            not history.count("event-head:")
            and not store.db.execute("SELECT 1 FROM market_episode_results").fetchone()
        ):
            break
    assert history.count("event-head:") == history.count("outcome-job:") == 0
    assert store.db.execute("SELECT count(*) FROM market_episode_results").fetchone()[0] == 0
    assert store.db.execute("SELECT count(*) FROM market_episode_members").fetchone()[0] == 0
    assert not store.db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize("layout", ["row", "tile", "mixed"])
async def test_history_repack_and_delivery_survive_each_expiry_slice_and_reopen(
    store, infrastructure, layout
):
    history = populate(store, tiled=layout == "tile")
    if layout == "mixed":
        complete(store)
        observe(EventEngine(store, selected("composite")), NOW + 5 * MINUTE, market="linear")
        assert store.db.execute("SELECT 1 FROM market_record_parents WHERE history_published=1").fetchone()
        assert store.db.execute("SELECT 1 FROM runtime WHERE key GLOB 'radar:v1:history:*'").fetchone()
        plan = store.db.execute(
            "EXPLAIN QUERY PLAN SELECT observed FROM market_record_parents "
            "WHERE history_published=1 ORDER BY observed,public_uuid LIMIT 1"
        ).fetchall()
        assert any("market_record_history" in row[3] for row in plan)
    before = {event["event_id"]: event["source_inputs"] for event in history.events()}
    oldest = next(reversed(before))
    bot = SimpleNamespace(send_message=AsyncMock())
    now = NOW + 31 * DAY
    previous = len(before)

    def render(store):
        return Controller(infrastructure, store, SimpleNamespace())

    deck = render(store)
    first_page = update("/history")
    await deck.handle(first_page, None)
    markup = first_page.effective_message.reply_text.call_args.kwargs["reply_markup"]
    if layout == "mixed":
        older = next(
            item.callback_data
            for row in markup.inline_keyboard
            for item in row
            if (item.callback_data or "").startswith("ui:history:")
        )
        older_page = update(callback=older)
        await deck.handle(older_page, None)
        markup = older_page.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
    old_link = next(
        item.callback_data
        for row in markup.inline_keyboard
        for item in row
        if (item.callback_data or "").startswith("ui:open:" + oldest + ":")
    )
    button = update(callback=old_link)
    await deck.handle(button, None)
    assert "BTCUSDT" in button.callback_query.edit_message_text.call_args.args[0]
    store.clock_ms = lambda: now
    Retention(store).work(now, batch=1)
    assert 0 < history.count("event-head:") < previous
    previous = history.count("event-head:")

    with closing(Store(store.path, store.owner_id)) as reopened:
        reopened.clock_ms = lambda: now
        current = History(reopened)
        deck = render(reopened)
        for _ in range(12):
            page = update("/history")
            await deck.handle(page, None)
            if previous:
                assert "BTCUSDT" in page.effective_message.reply_text.call_args.args[0]
            old_button = update(callback=old_link)
            await deck.handle(old_button, None)
            retained = current.metadata("event-head:" + oldest) is not None
            expected = "BTCUSDT" if retained else "недоступны"
            assert expected in old_button.callback_query.edit_message_text.call_args.args[0]
            for event in current.events():
                identity = event["event_id"]
                assert event["source_inputs"] == before[identity]
                key = f"radar:v1:event:{identity}:0000000001"
                with reopened.db:
                    assert reopened.get_runtime(key)
                    normalized_record(reopened, key, reopened.get_runtime(key))
            await delivery(reopened).send_due(bot, now)
            bot.send_message.assert_not_awaited()
            if not previous:
                break
            Retention(reopened).work(now, batch=1)
            remaining = current.count("event-head:")
            assert previous - remaining in (0, 1)
            previous = remaining
        assert not current.events()
        assert (
            reopened.db.execute(
                "SELECT count(*) FROM market_episode_results WHERE json_extract(fact,'$.state')='COMPLETE'"
            ).fetchone()[0]
            == 4
        )
        assert not reopened.db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize("tiled", [False, True])
def test_unrelated_candles_expire_at_72h_while_detail_lease_is_extended(store, tiled):
    history = populate(store, tiled=tiled)
    latest = history.events(1)[0]
    now = NOW + 31 * DAY
    store.clock_ms = lambda: now
    with store.db:
        for key in owned_hot(store.db, latest["event_id"]):
            renew(store.db, key, now + DAY)
    unrelated = "linear/ETHUSDT/1m"
    start = now - 3 * DAY - MINUTE
    Sources(store).put(
        unrelated,
        [
            Candle.parse([stamp, 100, 101, 99, 100, 1, 400], "1m", "rest", now, now)
            for stamp in (start, start + MINUTE)
        ],
    )
    for _ in range(8):
        Retention(store).work(now, batch=16)
    assert [row["start"] for row in read(store.db, unrelated)] == [start + MINUTE]
    event = history.get("event-head:" + latest["event_id"])
    assert event["source_inputs"] == latest["source_inputs"]


def test_many_same_timestamp_members_keep_origins_across_bounded_expiry_batches(tmp_path):
    from scripts.measure_market_storage import measure

    value = measure(tmp_path / "same-stamp.sqlite3", instruments=5)
    assert value["events"] == 200
    assert value["episodes"] == 20
    assert value["outcomes"] == 80 and value["all_outcomes_complete"]
    assert value["automatic_comparison_jobs"] == 0
    assert value["analytics_equality"] == "PASS"
