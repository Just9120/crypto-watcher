from unittest.mock import patch

import pytest

from cryptowatcher import catalogue_repack
from cryptowatcher.capacity import stable_reason
from cryptowatcher.storage import StateError, encode
from cryptowatcher.storage_repack import VERSION, async_work, work
from tests.legacy_market import NOW
from tests.test_bounded_storage import bounded


def complete(store, now=NOW):
    for _ in range(500):
        state = work(store, now, batch=7, seconds=0.04)
        if state["state"] == "COMPLETE" and not catalogue_repack.busy(state):
            return state
    pytest.fail("Finite initial catalogue work did not settle")


def test_upgrade13_revisits_only_quality_and_preserves_initial_catalogue_geometry(store):
    import copy

    from cryptowatcher import quality_packets
    from tests.test_quality_packets import fact, save_v4

    bounded(store)
    initial = complete(store)
    previous = copy.deepcopy(initial)
    previous.update(version=13, operator_note="preserve extension")
    with store.db:
        old = save_v4(store, [fact(7)])
        store.put_runtime("storage_repack", previous)
    original_numeric = quality_packets.ownership(store.db, old)["numeric"]
    first = work(store, NOW, batch=1, seconds=0.001)
    assert first["version"] == VERSION and first["previous_version"] == 13
    assert first["catalogue_transfer"] == initial["catalogue_transfer"]
    final = complete(store)
    assert final["operator_note"] == previous["operator_note"]
    assert final["catalogue_transfer"] == initial["catalogue_transfer"]
    assert final["catalogue_queue_upper"] == initial["catalogue_queue_upper"]
    assert final["quality_rows_scanned"] == 1
    upgraded = bytes(store.db.execute("SELECT facts FROM market_quality").fetchone()[0])
    assert upgraded.startswith(quality_packets.FRAME_MAGIC)
    assert encode(quality_packets.unpack(store.db, upgraded)) == encode([fact(7)])
    assert quality_packets.ownership(store.db, upgraded)["numeric"] == original_numeric
    assert work(store, NOW) == final


@pytest.mark.parametrize("marker", ["numeric_frames", "numeric_frame_queue"])
def test_current_repack_cannot_reinstall_missing_numeric_frame_marker(store, marker):
    bounded(store)
    complete(store)
    with store.db:
        store.db.execute("DELETE FROM market_meta WHERE key=?", (marker,))
    before = list(store.db.iterdump())
    with pytest.raises(ValueError):
        work(store, NOW)
    assert list(store.db.iterdump()) == before
    with patch("cryptowatcher.capacity.time.time", return_value=NOW / 1000):
        assert "NUMERIC_FRAME_CHECKPOINT_UNKNOWN" in stable_reason(store)


@pytest.mark.parametrize("fault", ["writer", "boundary"])
def test_previous20_preserves_quality_frame_guards_before_installing_new_extensions(store, fault):
    bounded(store)
    previous = complete(store)
    previous = {**previous, "version": 20, "next_phase": 0}
    if fault == "writer":
        with store.db:
            store.db.execute("DELETE FROM market_meta WHERE key='quality_frames'")
    else:
        previous = {**previous, "quality_frames": {}}
    store.put_runtime("storage_repack", previous)
    before = list(store.db.iterdump())
    with pytest.raises(ValueError, match="quality frame"):
        work(store, NOW)
    assert list(store.db.iterdump()) == before


def test_current_repack_cannot_reinstall_missing_lease_marker_or_unknown_boundary(store):
    bounded(store)
    initial = complete(store)
    with store.db:
        store.db.execute("DELETE FROM market_meta WHERE key='numeric_refs_compression'")
    before = list(store.db.iterdump())
    with pytest.raises(ValueError, match="Missing numeric lease writer checkpoint"):
        work(store, NOW)
    assert list(store.db.iterdump()) == before
    with patch("cryptowatcher.capacity.time.time", return_value=NOW / 1000):
        assert "NUMERIC_LEASE_INITIAL_INCOMPLETE" in stable_reason(store)
    store.put_runtime("storage_repack", {**initial, "numeric_refs": {"cursor": True, "upper": 9}})
    before = list(store.db.iterdump())
    with pytest.raises(ValueError, match="numeric lease boundary"):
        work(store, NOW)
    assert list(store.db.iterdump()) == before


@pytest.mark.parametrize(
    "checkpoint",
    [
        {"catalogue_transfer": {"version": 2}},
        {"catalogue_queue": {"version": True}},
        {"catalogue_queue_upper": -1},
        {"catalogue_complete": True},
    ],
)
def test_unknown_nested_repack_checkpoint_rejects_before_any_ddl(store, checkpoint):
    bounded(store)
    store.put_runtime("storage_repack", checkpoint)
    before = list(store.db.iterdump())
    with pytest.raises(StateError):
        work(store, NOW)
    assert list(store.db.iterdump()) == before


@pytest.mark.asyncio
async def test_async_repack_continues_live_work_after_finite_initial_complete(store):
    pending = {"state": "COMPLETE", "catalogue_maintenance": {"pending_work": True}}
    idle = {"state": "COMPLETE", "catalogue_maintenance": {"pending_work": False}}
    with patch("cryptowatcher.storage_repack.work", side_effect=[pending, pending, idle]) as tick:
        result = await async_work(store, NOW, slices=8)
    assert tick.call_count == 3 and result == idle


def test_completed_repack_still_reclaims_free_pages_without_reopening_initial_scan(store):
    bounded(store)
    initial = complete(store)
    assert initial["initial_reclaim_complete"]
    store.db.execute("CREATE TABLE disposable_reclaim_fixture(value BLOB)")
    with store.db:
        store.db.executemany("INSERT INTO disposable_reclaim_fixture VALUES(?)", [(b"x" * 4000,)] * 700)
        store.db.execute("DELETE FROM disposable_reclaim_fixture")
    before = store.db.execute("PRAGMA freelist_count").fetchone()[0]
    assert before > 256
    next_state = work(store, NOW + 1)
    assert next_state["state"] == "COMPLETE" and catalogue_repack.busy(next_state)
    assert next_state["catalogue_maintenance"]["free_pages"] < before
    settled = complete(store, NOW + 2)
    assert settled["catalogue_transfer"] == initial["catalogue_transfer"]
    assert settled["catalogue_maintenance"]["free_pages"] <= 256


def test_idle_return_refreshes_a_pre_checkpoint_reclaim_gauge_without_writing_another_checkpoint(store):
    from cryptowatcher.catalogue_repack import busy, status

    bounded(store)
    settled = complete(store)
    assert not status(store, NOW)["pending_work"]
    # A real 38-day causal fixture reached free_pages278 before saving its
    # checkpoint; the save consumed22 pages. The persisted gauge must not keep
    # the ordinary worker busy forever once actual reclaim is complete.
    stale = {
        **settled["catalogue_maintenance"],
        "free_pages": 278,
        "vacuum_pending": True,
        "pending_work": True,
    }
    store.put_runtime("storage_repack", {**settled, "catalogue_maintenance": stale})
    actual = status(store, NOW)
    assert not actual["pending_work"]
    before = store.db.total_changes
    result = work(store, NOW)
    assert not busy(result)
    assert result["catalogue_maintenance"]["free_pages"] == actual["free_pages"]
    assert result["catalogue_transfer"] == settled["catalogue_transfer"]
    assert store.db.total_changes == before
