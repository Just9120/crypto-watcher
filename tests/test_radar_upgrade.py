import hashlib
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cryptowatcher import priority_ack
from cryptowatcher.config import OwnerSettings
from cryptowatcher.digest import Digest
from cryptowatcher.events import EventEngine, History
from cryptowatcher.radar_upgrade import upgrade
from cryptowatcher.storage import StateError, Store, legacy_source_sha256

from .test_events import NOW, candidate, delivery, observe, selected


def test_upgrade_discards_settled_research_results_and_keeps_live_cards(legacy_settled_database, tmp_path):
    with closing(Store(legacy_settled_database, 100001, readonly=True)) as source:
        history = History(source)
        results = history.items("outcome-head:")
        assert len(results) == 8
        assert any(result["state"] == "COMPLETE" and result["metrics"] for _, result in results)
        source_cards = {event["event_id"] for _, event in history.items("event-head:") if event["live"]}
        assert source_cards
        destination = tmp_path / "personal.sqlite"
        upgrade(source.path, destination, source.owner_id, now_ms=NOW)
        with closing(Store(destination, source.owner_id, personal_radar=True)) as radar:
            imported = History(radar)
            assert {card["event_id"] for card in imported.events()} == source_cards
            for prefix in ("outcome:", "outcome-head:", "outcome-job:", "outcome-pending:"):
                assert imported.count(prefix) == 0
            assert not radar.db.execute("SELECT 1 FROM sqlite_schema WHERE name GLOB 'market_*'").fetchone()
        assert history.items("outcome-head:") == results


async def test_clean_radar_delivers_without_installing_archive_sql(tmp_path, monkeypatch):
    from cryptowatcher.config import OwnerSettings

    def archive_codec(*args, **kwargs):
        pytest.fail("Live radar accessed the historical record codec")

    monkeypatch.setattr("cryptowatcher.events.Codec", archive_codec)
    path = tmp_path / "personal.sqlite"
    with closing(Store(path, 100001, personal_radar=True)) as radar:
        radar.initialize(OwnerSettings())
        assert not radar.db.execute("SELECT name FROM pragma_function_list WHERE name GLOB 'cw_*'").fetchall()
        engine = EventEngine(radar, selected("composite"))
        observe(engine)
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=3)))
        await delivery(radar).send_due(bot, NOW + 2000)
        bot.send_message.assert_awaited_once()
    with closing(Store(path, 100001, readonly=True)) as reader:
        assert not reader.db.execute(
            "SELECT name FROM pragma_function_list WHERE name GLOB 'cw_*'"
        ).fetchall()
        assert History(reader).count("pending:telegram:") == 0


async def test_installed_schema2_fixture_keeps_live_alert_and_drops_replayed_market_history(
    tmp_path, legacy_radar_database
):
    # Captured using the baseline bfc4c7a application and its public candle fixture.
    # It contains one watched spot movement, one REST-only perpetual movement,
    # eight legacy outcome jobs, a mute and scheduled digest preferences.
    source = legacy_radar_database
    original = hashlib.sha256(source.read_bytes()).digest()
    path = tmp_path / "radar.sqlite"
    with closing(Store(source, 100001, readonly=True)) as old:
        assert old.bounded and not old.has_radar_cards
        assert History(old).count("outcome-job:") == 8
        assert History(old).count("historical-active:") == 1
        delivery_id = candidate(History(old))["delivery_id"]
    upgrade(source, path, 100001, now_ms=NOW)
    with closing(Store(path, 100001, personal_radar=True)) as radar:
        history = History(radar)
        assert radar.snapshot().settings.watchlist == ("spot/BTCUSDT",)
        assert radar.muted("spot/ETHUSDT", NOW / 1000)
        assert Digest(radar, radar.owner_id).preference()["enabled"]
        assert candidate(history)["delivery_id"] == delivery_id
        assert history.count("outcome-job:") == history.count("historical-active:") == 0
        assert [row[0] for row in radar.db.execute("SELECT instrument FROM radar_digest_signal")] == [
            "spot/BTCUSDT"
        ]
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=72)))
        await delivery(radar).send_due(bot, NOW + 2000)
    with closing(Store(path, 100001, personal_radar=True)) as restarted:
        await delivery(restarted).send_due(bot, NOW + 3000)
        bot.send_message.assert_awaited_once()
        assert History(restarted).get("outbox:telegram:" + delivery_id)["ack_slo"]["lag_ms"] == 2000
    assert hashlib.sha256(source.read_bytes()).digest() == original


@pytest.mark.parametrize("bounded", [False, True])
async def test_legacy_queue_and_owner_state_survive_offline_transition(store, tmp_path, bounded, monkeypatch):
    if bounded:
        from .test_bounded_storage import bounded as enable_bounded

        enable_bounded(store)
    store.mute("spot/ETHUSDT", NOW / 1000 + 120)
    store.put_runtime("ui:v1:custom_parameters", {"price_1m": 3})
    Digest(store, store.owner_id).configure(True, NOW)

    engine = EventEngine(
        store, selected("composite"), watchlist_priority=lambda _: ("spot/BTCUSDT", "linear/BTCUSDT")
    )
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=109)))

    def legacy_signal(history, card):
        card = {**card, "schema": "cryptowatcher.event.v1"}
        history.version("event", card)
        history.put(
            f"history:{card['market_observation_ms']:016d}:{card['event_id']}", {"event_id": card["event_id"]}
        )

    with monkeypatch.context() as patch:
        patch.setattr(History, "save_signal", legacy_signal)
        patch.setattr(History, "save_movement", lambda h, m: h.version("episode", m))
        observe(engine)
        delivered = candidate(engine.history)
        await delivery(store).send_due(bot, NOW + 2000)
        bot.send_message.assert_awaited_once()
        observe(engine, market="linear")
    original = candidate(engine.history)
    with store.db:
        store.db.execute("INSERT INTO legacy_import VALUES (?,?,?)", ("9" * 64, "{}", "original.json"))
        for table in ("radar_movement", "radar_signal_card", "radar_digest_signal"):
            store.db.execute(f"DROP TABLE {table}")
    path = tmp_path / "new.sqlite"
    with pytest.raises(StateError, match="Legacy database"):
        Store(store.path, store.owner_id, personal_radar=True)
    upgrade(store.path, path, store.owner_id, now_ms=NOW)
    assert not store.db.execute("SELECT 1 FROM sqlite_master WHERE name='radar_signal_card'").fetchone()
    with closing(Store(path, store.owner_id)) as target:
        from cryptowatcher.config import ARCHIVE_SETTINGS, OwnerSettings

        assert target.snapshot().settings == OwnerSettings.from_stored(store.snapshot().settings.payload())
        assert legacy_source_sha256(target.db) == "9" * 64
        assert target.db.execute("SELECT count(*) FROM legacy_import").fetchone()[0] == 0
        assert target.snapshot().revision == store.snapshot().revision
        assert not (ARCHIVE_SETTINGS & target.snapshot().settings.payload().keys())
        assert target.muted("spot/ETHUSDT", NOW / 1000)
        assert target.get_runtime("ui:v1:custom_parameters") == {"price_1m": 3}
        assert Digest(target, target.owner_id).preference()["enabled"]
        assert candidate(History(target)) == original
        receipt = History(target).get("outbox:telegram:" + delivered["delivery_id"])
        assert receipt["state"] == "DELIVERED"
        assert receipt["ack_slo"]["lag_ms"] == 2000
        evidence = priority_ack.snapshot(target, NOW + 2000, deep=True)
        assert evidence["buckets"] == priority_ack.snapshot(store, NOW + 2000, deep=True)["buckets"]
        assert evidence["started_ms"] == NOW
        bot.send_message.reset_mock()
        await delivery(target).send_due(bot, NOW + 2000)
        bot.send_message.assert_awaited_once()
    with closing(Store(path, store.owner_id)) as reopened:
        await delivery(reopened).send_due(bot, NOW + 4000)
        bot.send_message.assert_awaited_once()
        assert not History(reopened).items("pending:telegram:")
        (bucket,) = priority_ack.snapshot(reopened, NOW + 4000, deep=True)["buckets"]
        assert bucket["admitted"] == bucket["on_time"] == 2
    with pytest.raises(FileExistsError):
        upgrade(store.path, path, store.owner_id)


async def test_cutover_keeps_ambiguous_digest_closed_until_next_period(store, tmp_path):
    digest = Digest(store, store.owner_id)
    step = store.snapshot().settings.digest_interval_min * 60_000
    digest.configure(True, NOW)
    end = digest.preference()["next_end_ms"]
    digest.schedule(end)
    (intent,) = digest.history.items("digest-outbox:")
    key, record = intent
    with store.db:
        record.update(state="IN_FLIGHT", attempts=[{"at_ms": end, "result": "IN_FLIGHT"}])
        digest.history.put(key, record)
        for table in ("radar_movement", "radar_signal_card", "radar_digest_signal"):
            store.db.execute(f"DROP TABLE {table}")
    destination = tmp_path / "radar.sqlite"
    upgrade(store.path, destination, store.owner_id, now_ms=end + 1000)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=10)))
    with closing(Store(destination, store.owner_id)) as target:
        resumed = Digest(target, target.owner_id)
        await resumed.send_due(bot, end + 1000)
        bot.send_message.assert_not_awaited()
        assert resumed.history.get(key)["state"] == "UNKNOWN"
        assert resumed.preference()["next_end_ms"] == end + step
        resumed.schedule(end + step)
        await resumed.send_due(bot, end + step)
        bot.send_message.assert_awaited_once()


def test_upgrade_rejects_active_writer_and_partial_intent(store, tmp_path):
    from cryptowatcher.lease import RuntimeLease

    destination = tmp_path / "working.sqlite"
    with RuntimeLease(store.path), pytest.raises(StateError, match="writer is active"):
        upgrade(store.path, destination, store.owner_id)
    with store.db:
        for table in ("radar_movement", "radar_signal_card", "radar_digest_signal"):
            store.db.execute(f"DROP TABLE {table}")
        History(store).put("digest-pending:missing", {"delivery_id": "missing"})
    with pytest.raises(StateError, match="no matching intent"):
        upgrade(store.path, destination, store.owner_id)
    assert not destination.exists()
    assert store.snapshot().revision == 1


def test_working_state_scans_without_archive_reader(tmp_path, monkeypatch):
    from cryptowatcher import catalogue_store

    def archive_access(*args, **kwargs):
        pytest.fail("Working radar reached the legacy catalogue")

    monkeypatch.setattr(catalogue_store, "scan", archive_access)
    monkeypatch.setattr(catalogue_store, "count", archive_access)
    with closing(Store(tmp_path / "radar.sqlite", 100001, personal_radar=True)) as store:
        for key in ("test:a", "test:b", "test:c", "test:d", "unrelated"):
            store.put_runtime(key, {"key": key})
        assert store.count_runtime("test:") == 4
        assert list(store.scan_runtime("test:", 1, reverse=True, after="test:a", before="test:d")) == [
            ("test:c", {"key": "test:c"})
        ]
        assert list(store.scan_runtime("test:", 0)) == []
        with pytest.raises(ValueError):
            list(store.scan_runtime("test:", -1))


def test_retired_detector_state_expires_only_after_market_discovery_and_movement_lifetime(tmp_path):
    with closing(Store(tmp_path / "radar.sqlite", 100001, personal_radar=True)) as store:
        store.initialize(OwnerSettings())
        history = History(store)
        families = {
            "condition:": (":price:UP", "last_ms"),
            "diagnostic:": (":price", "at_ms"),
            "context-diagnostic:": ("", "at_ms"),
        }
        active, absent, recent, unavailable = (
            "spot/OLDUSDT2",
            "spot/OLDUSDT",
            "spot/HOTUSDT",
            "linear/OLDUSDT",
        )
        with store.db:
            for prefix, (suffix, field) in families.items():
                for instrument in (active, absent, recent, unavailable):
                    history.put(
                        f"{prefix}{instrument}/5m{suffix}", {field: NOW if instrument == recent else 10}
                    )
        engine = EventEngine(store)
        for _ in range(30):
            engine.expire_retired_state({active}, {"spot"}, NOW)
        for prefix, (suffix, _) in families.items():
            assert history.get(f"{prefix}{absent}/5m{suffix}") is None
            for kept in (active, recent, unavailable):
                assert history.get(f"{prefix}{kept}/5m{suffix}") is not None


def test_cleanup_revisits_newly_expired_condition_between_market_waves(tmp_path):
    with closing(Store(tmp_path / "radar.sqlite", 100001, personal_radar=True)) as store:
        store.initialize(OwnerSettings())
        engine = EventEngine(store)
        instruments = {f"{market}/SIM{i:03d}USDT" for market in ("spot", "linear") for i in range(206)}
        retired = "condition:linear/000RETIREDUSDT/5m:price:UP"
        with store.db:
            for key in instruments:
                engine.history.put(f"condition:{key}/5m:price:UP", {"last_ms": NOW})
            engine.history.put(retired, {"last_ms": NOW - 3_600_000})
        engine.expire_retired_state(instruments, {"spot", "linear"}, NOW - 1)
        assert engine.history.get(retired) is not None
        for elapsed in range(2, 301, 2):
            engine.expire_retired_state(instruments, {"spot", "linear"}, NOW + elapsed * 1000)
        assert engine.history.get(retired) is None
        assert engine.history.count("condition:") == len(instruments)


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_upgrade_preserves_preexisting_destination_journals(legacy_radar_database, tmp_path, suffix):
    target = tmp_path / "prepared.sqlite"
    leftover = target.with_name(target.name + suffix)
    leftover.write_bytes(b"existing deployment data")
    original = legacy_radar_database.read_bytes()
    with pytest.raises(FileExistsError):
        upgrade(legacy_radar_database, target, 100001, now_ms=NOW)
    assert leftover.read_bytes() == b"existing deployment data"
    assert legacy_radar_database.read_bytes() == original
    assert not target.exists()


async def test_upgraded_pending_signal_expires_during_downtime_without_replay(
    legacy_radar_database, tmp_path
):
    target = tmp_path / "prepared.sqlite"
    resumed_at = NOW + 86_400_000
    upgrade(legacy_radar_database, target, 100001, now_ms=resumed_at)
    bot = SimpleNamespace(send_message=AsyncMock())
    with closing(Store(target, 100001, personal_radar=True)) as store:
        pending = candidate(History(store))
        await delivery(store).send_due(bot, resumed_at)
    with closing(Store(target, 100001, personal_radar=True)) as store:
        history = History(store)
        assert history.get("outbox:telegram:" + pending["delivery_id"])["state"] == "EXPIRED_LIVE"
        assert history.count("pending:telegram:") == 0
        await delivery(store).send_due(bot, resumed_at + 1000)
    bot.send_message.assert_not_awaited()


def test_upgrade_refuses_to_publish_dangling_expiry(legacy_radar_database, tmp_path, monkeypatch):
    from cryptowatcher import radar_upgrade

    transfer = radar_upgrade._transfer

    def damaged(source, target, now_ms):
        target.db.execute("PRAGMA foreign_keys=OFF")
        transfer(source, target, now_ms)
        target.db.execute("INSERT INTO radar_service_expiry VALUES('orphan', 1)")

    monkeypatch.setattr(radar_upgrade, "_transfer", damaged)
    destination = tmp_path / "prepared.sqlite"
    original = legacy_radar_database.read_bytes()
    with pytest.raises(StateError, match="foreign key"):
        upgrade(legacy_radar_database, destination, 100001, now_ms=NOW)
    assert not destination.exists()
    assert legacy_radar_database.read_bytes() == original


def test_first_cutover_preserves_old_database_and_validates_working_path(legacy_settled_database, tmp_path):
    from cryptowatcher.radar_upgrade import activate

    source = legacy_settled_database
    ready = tmp_path / "candidate.sqlite"
    rollback = tmp_path / "rollback.sqlite"
    with closing(Store(source, 100001, readonly=True)) as old:
        revision = old.snapshot().revision
    rollback.touch()
    with pytest.raises(FileExistsError):
        activate(source, ready, rollback, 100001, now_ms=NOW)
    rollback.unlink()
    activate(source, ready, rollback, 100001, now_ms=NOW)
    assert not ready.exists()
    with closing(Store(source, 100001, readonly=True, personal_radar=True)) as current:
        assert current.has_radar_cards and current.snapshot().revision == revision
    with closing(Store(rollback, 100001, readonly=True)) as old:
        assert old.bounded and not old.has_radar_cards and old.snapshot().revision == revision
