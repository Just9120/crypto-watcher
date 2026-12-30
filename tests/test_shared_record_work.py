import sqlite3
import time
from contextlib import closing

import pytest

from cryptowatcher import domain_packets, packet_bundles, packet_store
from cryptowatcher import shared_record_work as work
from cryptowatcher import shared_records as shared
from cryptowatcher.storage import Store
from tests.test_shared_records import equal, prepare, setup

NOW = 1_800_000_000_000


def ready(store):
    originals = setup(store)
    packet_bundles.install(store.db)
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        for identity, _ in originals:
            packet_bundles.checked(store.db, identity)
    store.clock_ms = lambda: NOW
    store.bounded = True
    work.install(store.db, NOW, store.cached_bytes)
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        work.scan(store.db, NOW)
    return originals


def test_staged_group_keeps_old_packets_and_resumes_one_atomic_transition_after_reopen(store):
    originals = ready(store)
    selected = prepare(store, originals)
    with closing(Store(store.path, store.owner_id, readonly=True)) as reader:
        reader.db.execute("BEGIN")
        assert packet_store.read(reader.db, originals[0][0]) == originals[0][1]
        with store.db:
            store.db.execute("BEGIN IMMEDIATE")
            group = work.stage(store.db, selected)
            assert group is not None
            assert shared.collect(store.db) == 0
        for identity, old in originals:
            assert packet_store.read(store.db, identity) == old
        assert work.header(store.db)["pending"] == 2 and not work.header(store.db)["initial_complete"]
        with store.db:
            store.db.execute("BEGIN IMMEDIATE")
            assert work.advance(store.db, store.cached_bytes) == originals[0][0]
        equal(originals[0][1], domain_packets.read(store.db, originals[0][0], store.cached_bytes))
        assert packet_store.read(store.db, originals[1][0]) == originals[1][1]
        assert packet_store.read(reader.db, originals[0][0]) == originals[0][1]
    with closing(Store(store.path, store.owner_id)) as reopened:
        shared.validate(reopened.db)
        work.install(reopened.db, NOW, reopened.cached_bytes)
        with reopened.db:
            reopened.db.execute("BEGIN IMMEDIATE")
            assert work.advance(reopened.db, reopened.cached_bytes) == originals[1][0]
        state = work.header(reopened.db)
        assert state["initial_complete"] and state["pending"] == state["queued"] == 0
        assert not reopened.db.execute("SELECT 1 FROM market_shared_staging").fetchone()
        for identity, old in originals:
            equal(old, domain_packets.read(reopened.db, identity))
        assert not reopened.db.execute("PRAGMA foreign_key_check").fetchall()
        assert reopened.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


@pytest.mark.parametrize(
    "target", ["AFTER INSERT ON market_shared_pending", "AFTER UPDATE OF arena ON market_packets"]
)
def test_staged_failure_rolls_back_only_this_step_and_preserves_resume_state(store, target):
    originals = ready(store)
    selected = prepare(store, originals)
    if "UPDATE" in target:
        with store.db:
            store.db.execute("BEGIN IMMEDIATE")
            work.stage(store.db, selected)
    with store.db:
        store.db.execute(f"CREATE TRIGGER fail_step {target} BEGIN SELECT RAISE(ABORT,'step failed'); END")
    before = list(store.db.iterdump())
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.IntegrityError, match="step failed"):
            if "UPDATE" in target:
                work.advance(store.db)
            else:
                work.stage(store.db, selected)
        assert list(store.db.iterdump()) == before


def test_pending_gc_and_stale_capture_keep_live_sources_and_current_counters(store):
    originals = ready(store)
    selected = prepare(store, originals)
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        packet_store.retain(store.db, originals[0][0])
        before = list(store.db.iterdump())
        assert work.stage(store.db, selected) is None
        assert list(store.db.iterdump()) == before
    selected = prepare(store, originals)
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        work.stage(store.db, selected)
        packet_store.release(store.db, originals[1][0])
        packet_store.collect(store.db)
        assert work.header(store.db)["pending"] == 1
        assert shared.collect(store.db) == 0
        work.advance(store.db)
        assert work.header(store.db)["pending"] == 0
        equal(originals[0][1], domain_packets.read(store.db, originals[0][0]))


def test_initial_prefix_live_inbox_wait_and_unknown_upgrade_guard(store):
    originals = ready(store)
    with store.db:
        store.db.execute("BEGIN")
        assert work.select(store.db, NOW) == [r[0] for r in originals]
    selected = prepare(store, originals)
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        work.stage(store.db, selected)
        while work.advance(store.db) is not None:
            pass
        identity = packet_store.append(store.db, "detail_packets", 130, originals[0][1])
        packet_store.retain(store.db, identity)
        packet_bundles.checked(store.db, identity)
        assert work.select(store.db, NOW + work.COALESCE_MS - 1) == []
        assert work.select(store.db, NOW + work.COALESCE_MS) == [identity]
    with store.db:
        store.db.execute("DROP TRIGGER market_shared_queue_keep")
    before = list(store.db.iterdump())
    with pytest.raises(ValueError, match="guard"):
        work.install(store.db, NOW)
    assert list(store.db.iterdump()) == before


def test_upgrade_starts_existing_sparse_group_reclaim_clock_and_counter(store):
    originals = setup(store)
    packet_bundles.install(store.db)
    selected = prepare(store, originals)
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        group = shared.publish(store.db, selected, store.cached_bytes)
        packet_store.release(store.db, originals[0][0])
        packet_store.collect(store.db)
    store.clock_ms = lambda: NOW
    work.install(store.db, NOW, store.cached_bytes)
    assert tuple(store.db.execute("SELECT group_id,kind,since FROM market_shared_reclaim").fetchone()) == (
        group,
        "sparse",
        NOW,
    )
    assert tuple(
        store.db.execute(
            "SELECT records,logical_bytes FROM market_counts WHERE category=?", (work.RECLAIM,)
        ).fetchone()
    ) == (1, 24)
    state = work.status(store.db, NOW + work.SERVICE_MS + 1)
    assert state["sparse_pending"] and state["pending_work"]
    assert not state["checkpoint_unknown"]
    equal(originals[1][1], domain_packets.read(store.db, originals[1][0], store.cached_bytes))


def test_sparse_descriptor_evacuation_preserves_exact_ids_bytes_and_dense_tail_pool(store):
    from cryptowatcher.catalogue_compaction import evacuate

    originals = ready(store)
    selected = prepare(store, originals)
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        work.stage(store.db, selected)
        while work.advance(store.db) is not None:
            pass
        tail = store.db.execute("SELECT arena FROM market_shared_tails WHERE bucket=130").fetchone()[0]
        used = store.db.execute("SELECT used FROM market_packet_arenas WHERE id=?", (tail,)).fetchone()[0]
        remaining = 786433 - used
        while remaining:
            size = min(remaining, packet_store.MAXIMUM)
            packet_store.write_segment(store.db, "detail_packets", 130, b"x" * size, target=tail)
            remaining -= size
    before = {identity: packet_store.read(store.db, identity) for identity, _ in originals}
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        assert evacuate(store) == 1
        assert evacuate(store) == 1
        packet_store.collect(store.db)
    current = store.db.execute("SELECT arena FROM market_shared_tails WHERE bucket=130").fetchone()[0]
    assert current != tail
    assert not store.db.execute("SELECT 1 FROM market_packet_arenas WHERE id=?", (tail,)).fetchone()
    for identity, old in originals:
        assert packet_store.read(store.db, identity) == before[identity]
        assert (
            store.db.execute("SELECT arena FROM market_packets WHERE id=?", (identity,)).fetchone()[0]
            == current
        )
        equal(old, domain_packets.read(store.db, identity))


def test_full_shared_boundary_checks_actual_descriptors_and_refuses_partial_budget(store):
    originals = ready(store)
    selected = prepare(store, originals)
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        work.stage(store.db, selected)
        assert work.verify(store.db, time.monotonic() + 5)["state"] == "MEASURED"
        while work.advance(store.db) is not None:
            pass
        assert work.verify(store.db, time.monotonic() + 5)["packets_checked"] == 2
        assert work.verify(store.db, 0)["state"] == "PARTIAL_BUDGET"
        arena, offset = store.db.execute(
            "SELECT arena,offset FROM market_packets WHERE id=?", (originals[0][0],)
        ).fetchone()
        with store.db.blobopen("market_packet_arenas", "payload", arena, readonly=False) as blob:
            blob.seek(offset)
            blob.write(b"x")
        with pytest.raises(ValueError, match="descriptor"):
            work.verify(store.db, time.monotonic() + 5)


def test_shared_deep_boundary_requires_measured_ledger_even_if_other_labels_claim_complete():
    from cryptowatcher.capacity import boundary_blockers

    value = {
        "storage": {"shared_record_layout": {"installed": True}},
        "runtime_ledger": {"state": "MEASURED", "shared_records": {"state": "PARTIAL_BUDGET"}},
    }
    assert "BOUNDARY_SHARED_RECORD_LEDGER_INCOMPLETE" in boundary_blockers(value)
    value["runtime_ledger"]["shared_records"]["state"] = "MEASURED"
    assert "BOUNDARY_SHARED_RECORD_LEDGER_INCOMPLETE" not in boundary_blockers(value)
