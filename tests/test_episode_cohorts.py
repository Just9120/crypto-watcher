"""Descriptive groups share an immutable episode result without inflating N."""

from contextlib import closing

import pytest

from cryptowatcher.analytics import cohort_rows, cohorts
from cryptowatcher.events import EventEngine, identity
from cryptowatcher.market_storage import enable
from cryptowatcher.outcomes import MINUTE, OutcomeWorker
from cryptowatcher.sources import Candle, Sources
from cryptowatcher.storage import Store

from .test_events import NOW, observe, selected


@pytest.mark.parametrize("bounded", [False, True])
def test_episode_groups_count_confirmations_once_and_respect_causal_membership(store, bounded):
    if bounded:
        enable(store.db)
        store.bounded = True
    store.clock_ms = lambda: NOW
    worker = OutcomeWorker(store)
    engine = EventEngine(store, selected("price", "composite"), on_event=worker.admit)
    for market in ("spot", "linear"):
        observe(engine, market=market)
        observe(engine, NOW + MINUTE, market=market)
        observe(engine, NOW + 2 * MINUTE, market=market)
        observe(engine, NOW + 3 * MINUTE, tf="3m", market=market)
        observe(engine, NOW + 4 * MINUTE, close=104, market=market)
    events = engine.history.events()
    assert len({e["episode_id"] for e in events}) == 2
    assert len(events) > 4
    assert len(engine.history.items("outcome-job:")) == 8
    end = NOW + 60 * MINUTE
    for market in ("spot", "linear"):
        stream = f"{market}/BTCUSDT/1m"
        sources = Sources(store)
        sources.load(stream)
        sources.put(
            stream,
            [
                sources.windows[stream].get(t)
                or Candle.parse([t, 102, 104, 101, 103, 1, 400], "1m", "rest", end, end)
                for t in range(NOW, end, MINUTE)
            ],
        )
    worker.work(end)
    assert all(o["state"] == "COMPLETE" for _, o in engine.history.items("outcome-head:"))
    # A late-available confirmation must not leak into a historical cutoff.
    origin = next(e for e in events if e["market_type"] == "spot")
    with store.db:
        engine.history.version(
            "event",
            {
                **origin,
                "event_id": identity("late-available-confirmation"),
                "revision": 1,
                "detector_id": "volatility",
                "available_at_ms": end + 30 * MINUTE,
            },
        )
    with closing(Store(store.path, store.owner_id, readonly=True)) as reader:
        total = cohorts(reader, ("instrument",))
        assert total["sample_units_by_method"]["2"] == "UNIQUE_EPISODES"
        assert total["groups_overlap"] is True
        assert len(total["cohorts"]) == 4
        assert {r["sample_size"] for r in total["cohorts"]} == {2}
        grouped = cohorts(reader, ("detector", "timeframe", "market"), limit=100)["cohorts"]
        assert {r["sample_size"] for r in grouped} == {1}
        assert {r["group"]["detector"] for r in grouped} == {"price", "composite", "volatility"}
        assert {r["group"]["timeframe"] for r in grouped} == {"1m", "3m"}
        causal = cohorts(reader, ("detector",), cutoff_ms=end + MINUTE)["cohorts"]
        assert {r["group"]["detector"] for r in causal} == {"price", "composite"}
        assert {r["sample_size"] for r in causal} == {2}
        assert list(cohort_rows(reader, ("market",), start_ms=NOW + MINUTE, end_ms=NOW + 5 * MINUTE)) == []
        assert reader.db.total_changes == 0


def test_prospective_cohort_report_preserves_frozen_origins_across_hot_and_cold(store, monkeypatch):
    from cryptowatcher.capacity import prospective_cohorts
    from cryptowatcher.events import PREFIX
    from cryptowatcher.storage import encode

    from .catalogue_fixture import move_events

    enable(store.db)
    store.bounded = True
    store.clock_ms = lambda: NOW
    worker = OutcomeWorker(store)
    engine = EventEngine(store, selected("price", "composite"), on_event=worker.admit)
    observe(engine)
    history = engine.history
    episode = history.items("episode-head:")[0][1]
    origin = history.metadata(f"event:{episode['origin_event_id']}:0000000001")
    member = {
        **origin,
        "event_id": identity("cohort-same-group-different-strength"),
        "strength": origin["strength"] + 0.1,
        "market_observation_ms": origin["market_observation_ms"] + 86_400_000,
        "settings_snapshot": {**origin["settings_snapshot"], "outcome_horizons": [5]},
    }
    with store.db:
        history.version("event", member)
        history.version("event", {**member, "revision": 2})
    with closing(Store(store.path, store.owner_id, readonly=True)) as reader:
        expected = prospective_cohorts(reader)
        assert expected["state"] == "MEASURED_PROSPECTIVE"
        assert expected["episode_records"] == 1
        assert expected["facts_if_archived"] == len(origin["settings_snapshot"]["outcome_horizons"])
        assert expected["membership_facts_if_archived"] < (
            expected["event_records"] * expected["facts_if_archived"]
        )
        assert expected["dimension_cardinality"]["day"] == 1

    move_events(store, ("event", "episode"))
    # Identical mixed revisions are still one member. A hot confirmation in the
    # same group may belong to an origin now retained in a cold packet.
    member_key = f"event:{member['event_id']}:0000000001"
    with store.db:
        store.db.execute("INSERT INTO runtime VALUES(?,?)", (PREFIX + member_key, encode(member)))
        history.version("event", {**member, "event_id": identity("hot-cohort-member")})
    with closing(Store(store.path, store.owner_id, readonly=True)) as reader:
        actual = prospective_cohorts(reader)
        assert actual.pop("limitations")[-1].startswith(
            "Explicit metadata diagnostic bounded by time and 150000 memberships"
        )
        expected.pop("limitations")
        assert actual == {
            **expected,
            "event_records": expected["event_records"] + 1,
            "event_revisions": {1: expected["event_records"] + 1},
        }
        assert prospective_cohorts(reader, seconds=0)["state"] == "PARTIAL_BUDGET"
        monkeypatch.setattr("cryptowatcher.capacity.CATALOGUE_MEMBERSHIPS", 1)
        capped = prospective_cohorts(reader)
        assert capped["state"] == "PARTIAL_BUDGET"
        assert capped["reason"] == "TIME_OR_POPULATION_BUDGET"
        assert not reader.db.in_transaction
        assert reader.db.total_changes == 0
