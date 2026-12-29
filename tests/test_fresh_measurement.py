import hashlib
from contextlib import closing

import pytest

from cryptowatcher.config import OwnerSettings
from cryptowatcher.market_storage import enable
from cryptowatcher.reset_history import prepare, private_state, signature
from cryptowatcher.storage import StateError, Store

OWNER = 233382575
GENERATION = "a" * 32


@pytest.fixture
def archived(tmp_path):
    source = (tmp_path / "archive.sqlite3").resolve()
    with closing(Store(source, OWNER)) as store:
        store.initialize(OwnerSettings(alert_universe_mode="top", profile="custom"))
        enable(store.db)
        store.bounded = True
        store.put_runtime("history_generation", {"id": GENERATION})
        store.put_runtime("market-old", {"exact": 0.1234567890123456})
        store.mute("spot/BTCUSDT", 9999999999)
        store.set_enabled(False)
        preserved = private_state(store)
    raw = source.read_bytes()
    return source, raw, hashlib.sha256(raw).hexdigest(), preserved


def test_fresh_measurement_preserves_archive_and_exact_private_state(tmp_path, archived):
    source, raw, digest, preserved = archived
    fresh = (tmp_path / "fresh.sqlite3").resolve()
    proof = prepare(
        source,
        fresh,
        (tmp_path / "private.json").resolve(),
        OWNER,
        expected_generation=GENERATION,
        preserved_archive_sha256=digest,
    )
    assert source.read_bytes() == raw
    with closing(Store(source, OWNER, readonly=True)) as old:
        assert old.get_runtime("market-old") == {"exact": 0.1234567890123456}
    with closing(Store(fresh, OWNER, readonly=True)) as current:
        assert signature(private_state(current)) == signature(preserved)
        assert current.get_runtime("market-old") is None
        generation = current.get_runtime("history_generation")
        assert generation["id"] != GENERATION
        assert generation["previous_market_history"] == "PRESERVED_IN_ARCHIVE"
        assert generation["reason"] == "OWNER_AUTHORIZED_FRESH_MEASUREMENT_20261017"
        assert current.bounded
    assert proof["private_restore"] == proof["integrity"] == "PASS"
    assert proof["preserved_archive_sha256"] == digest
    assert proof["previous_generation_id"] == GENERATION


@pytest.mark.parametrize("which", ["generation", "hash", "missing-hash", "missing-generation", "automatic"])
def test_fresh_measurement_rejects_unknown_archive_or_automatic_repeat(tmp_path, archived, which):
    source, raw, digest, _ = archived
    options = {"expected_generation": GENERATION, "preserved_archive_sha256": digest}
    if which == "generation":
        options["expected_generation"] = "b" * 32
    elif which == "hash":
        options["preserved_archive_sha256"] = "0" * 64
    elif which.startswith("missing-"):
        options.pop("preserved_archive_sha256" if which == "missing-hash" else "expected_generation")
    else:
        options = {}
    fresh = (tmp_path / "fresh.sqlite3").resolve()
    recovery = (tmp_path / "private.json").resolve()
    with pytest.raises(StateError):
        prepare(source, fresh, recovery, OWNER, **options)
    assert source.read_bytes() == raw and not fresh.exists() and not recovery.exists()


def test_explicit_repeat_discard_keeps_private_state_without_claiming_an_archive(tmp_path, archived):
    source, raw, _, preserved = archived
    fresh, recovery = (tmp_path / "fresh.sqlite3").resolve(), (tmp_path / "private.json").resolve()
    proof = prepare(source, fresh, recovery, OWNER, expected_generation=GENERATION, discard_test_history=True)
    assert source.read_bytes() == raw  # Candidate preparation never deletes its source.
    assert proof["private_source_sha256"] == signature(preserved)
    assert proof["discard_test_history"] is True and "preserved_archive_sha256" not in proof
    with closing(Store(fresh, OWNER, readonly=True)) as current:
        assert private_state(current) == preserved
        assert current.get_runtime("market-old") is None
        assert (
            current.get_runtime("history_generation")["previous_market_history"]
            == "DISCARDED_BY_OWNER_DECISION"
        )
        assert (
            current.get_runtime("history_generation")["reason"]
            == "OWNER_AUTHORIZED_TEST_HISTORY_DISCARD_20261022"
        )
    assert proof["integrity"] == proof["private_restore"] == "PASS"


@pytest.mark.parametrize(
    "generation,digest", [(None, None), ("unknown", None), ("b" * 32, None), (GENERATION, "0" * 64)]
)
def test_discard_requires_exact_existing_generation_and_no_archive_claim(
    tmp_path, archived, generation, digest
):
    source, raw, _, _ = archived
    fresh, recovery = (tmp_path / "fresh.sqlite3").resolve(), (tmp_path / "private.json").resolve()
    with pytest.raises(StateError):
        prepare(
            source,
            fresh,
            recovery,
            OWNER,
            expected_generation=generation,
            preserved_archive_sha256=digest,
            discard_test_history=True,
        )
    assert source.read_bytes() == raw and not fresh.exists() and not recovery.exists()
