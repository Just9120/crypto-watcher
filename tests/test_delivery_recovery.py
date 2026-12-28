import json
import sqlite3
import threading
import time
from contextlib import closing
from unittest.mock import Mock

import pytest

from cryptowatcher.config import OwnerSettings
from cryptowatcher.storage import IntegrityError, StateError, Store, check_integrity
from scripts import deploy_receiver as receiver


def test_integrity_rejects_orphan_even_when_btree_is_valid(tmp_path):
    database = sqlite3.connect(tmp_path / "orphan.sqlite")
    try:
        database.executescript(
            "CREATE TABLE parent(id INTEGER PRIMARY KEY);"
            "CREATE TABLE child(parent_id REFERENCES parent(id));"
            "INSERT INTO parent VALUES (1); INSERT INTO child VALUES (1);"
        )
        check_integrity(database, deadline=time.monotonic() + 5)
        database.execute("DELETE FROM parent")
        assert database.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        with pytest.raises(IntegrityError) as error:
            check_integrity(database, deadline=time.monotonic() + 5)
        assert error.value.code == "DATABASE_CORRUPT"
    finally:
        database.close()


@pytest.mark.parametrize("mode", ["small-disk", "apsw-disk", "tmpfs", "compressed-ram", "archive"])
@pytest.mark.parametrize("orphan", [False, True])
def test_backup_profiles_require_foreign_key_integrity_and_restore_valid_copies(
    store, tmp_path, monkeypatch, mode, orphan
):
    from cryptowatcher import disk_validation, validation

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(validation, "scratch_space", lambda *args: None)
    if mode == "apsw-disk":
        monkeypatch.setattr(disk_validation, "LARGE_DISK_BYTES", 0)
    archive = mode == "archive"
    destination = tmp_path / ("proof.sqlite3.zst" if archive else "proof.sqlite3")
    options = (
        {}
        if mode.endswith("disk")
        else {
            "validation_directory": scratch,
            "compressed_validation": mode in ("compressed-ram", "archive"),
            "archive": archive,
        }
    )
    with closing(sqlite3.connect(store.path)) as writer, writer:
        writer.executescript(
            "CREATE TABLE parent_proof(id INTEGER PRIMARY KEY);"
            "CREATE TABLE child_proof(value REFERENCES parent_proof(id));"
            "INSERT INTO parent_proof VALUES (1);"
        )
        writer.execute("INSERT INTO child_proof VALUES (?)", (7 if orphan else 1,))
    assert store.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    original = list(store.db.iterdump())
    if orphan:
        with pytest.raises(IntegrityError) as failure:
            store.backup(destination, **options)
        assert failure.value.code == "DATABASE_CORRUPT"
        assert failure.value.backup_metrics["phase"] != "COMPLETE"
        assert list(store.db.iterdump()) == original
    else:
        proof = store.backup(destination, **options)
        assert proof["phase"] == "COMPLETE"
        restored = destination
        if archive:
            import zstandard

            restored = tmp_path / "restored.sqlite3"
            with destination.open("rb") as source, restored.open("xb") as output:
                zstandard.ZstdDecompressor().copy_stream(source, output)
        with closing(Store(restored, store.owner_id, readonly=True)) as readback:
            assert readback.snapshot() == store.snapshot()
            assert readback.db.execute("SELECT value FROM child_proof").fetchone()[0] == 1
            assert not readback.db.execute("PRAGMA foreign_key_check").fetchall()
    assert not list(scratch.iterdir())


def test_backup_pins_snapshot_while_wal_writer_advances(tmp_path, monkeypatch):
    store = Store(tmp_path / "source.sqlite", 233382575)
    store.initialize(OwnerSettings())
    with store.db:
        store.db.executemany(
            "INSERT INTO runtime VALUES (?,?)", ((str(i), '"' + "x" * 16000 + '"') for i in range(200))
        )
    original_connect = sqlite3.connect
    changed = []

    class Source(sqlite3.Connection):
        def backup(self, destination, **kwargs):
            original_progress = kwargs["progress"]

            def progress(status, remaining, total):
                if not changed:

                    def write():
                        writer = original_connect(store.path)
                        with writer:
                            writer.execute("UPDATE owner_settings SET revision=revision+1")
                        writer.close()
                        changed.append(True)

                    thread = threading.Thread(target=write)
                    thread.start()
                    thread.join(2)
                    assert not thread.is_alive()
                original_progress(status, remaining, total)

            return super().backup(destination, **{**kwargs, "progress": progress})

    def connect(path, **kwargs):
        return (
            original_connect(path, **{**kwargs, "factory": Source})
            if "mode=ro" in str(path)
            else original_connect(path, **kwargs)
        )

    monkeypatch.setattr(sqlite3, "connect", connect)

    def validate(backup, **kwargs):
        # The completed copy owns its snapshot; long validation must not keep live WAL pinned.
        assert store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        check_integrity(backup, **kwargs)

    monkeypatch.setattr("cryptowatcher.storage.check_integrity", validate)
    destination = tmp_path / "backup.sqlite"
    store.backup(destination)
    restored = Store(destination, 233382575, readonly=True)
    assert changed and store.snapshot().revision == 2 and restored.snapshot().revision == 1
    assert restored.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert (
        restored.db.execute("SELECT key,payload_json FROM runtime ORDER BY key").fetchall()
        == store.db.execute("SELECT key,payload_json FROM runtime ORDER BY key").fetchall()
    )
    restored.close()
    store.close()


def test_expired_backup_preserves_source_and_rejects_reuse(tmp_path):
    store = Store(tmp_path / "source.sqlite", 233382575)
    store.initialize(OwnerSettings())
    destination = tmp_path / "partial.sqlite"
    with pytest.raises(IntegrityError, match="time budget") as error:
        store.backup(destination, timeout_seconds=0)
    assert error.value.code == "TIME_BUDGET_EXCEEDED"
    assert error.value.backup_metrics["phase"] == "COPY"
    assert destination.exists() and store.snapshot().revision == 1
    with pytest.raises(StateError, match="must be new"):
        store.backup(destination)
    store.close()


def test_full_integrity_rejects_constraint_violation_without_disclosing_contents(tmp_path):
    with sqlite3.connect(tmp_path / "invalid.sqlite") as database:
        database.execute("CREATE TABLE checked(value TEXT CHECK(value = 'valid'))")
        database.execute("PRAGMA ignore_check_constraints=ON")
        database.execute("INSERT INTO checked VALUES ('secret-never-print')")
        database.execute("PRAGMA ignore_check_constraints=OFF")
        cache_before = database.execute("PRAGMA cache_size").fetchone()
        mmap_before = database.execute("PRAGMA mmap_size").fetchone()
        with pytest.raises(IntegrityError) as error:
            check_integrity(database, deadline=time.monotonic() + 5)
        assert error.value.code == "DATABASE_CORRUPT"
        assert "secret" not in str(error.value)
        assert database.execute("SELECT count(*) FROM checked").fetchone() == (1,)
        assert database.execute("PRAGMA cache_size").fetchone() == cache_before
        assert database.execute("PRAGMA mmap_size").fetchone() == mmap_before


def test_integrity_timeout_is_not_corruption_and_clears_progress_handler(tmp_path, monkeypatch):
    with sqlite3.connect(tmp_path / "large.sqlite") as database:
        database.execute("CREATE TABLE sample(value TEXT UNIQUE)")
        database.executemany("INSERT INTO sample VALUES (?)", ((str(i),) for i in range(2000)))
        ticks = iter((0.0, 2.0))
        monkeypatch.setattr("cryptowatcher.storage.time.monotonic", lambda: next(ticks))
        with pytest.raises(IntegrityError) as error:
            check_integrity(database, deadline=1.0)
        assert error.value.code == "TIME_BUDGET_EXCEEDED"
        assert database.execute("SELECT count(*) FROM sample").fetchone() == (2000,)


def test_backup_copy_and_validation_share_budget_without_replacing_destination(tmp_path, monkeypatch):
    store = Store(tmp_path / "source.sqlite", 233382575)
    store.initialize(OwnerSettings())
    connect = sqlite3.connect
    now = [0.0]
    monkeypatch.setattr("cryptowatcher.storage.time.monotonic", lambda: now[0])

    class SlowSource(sqlite3.Connection):
        def backup(self, destination, **kwargs):
            super().backup(destination, **kwargs)
            now[0] = 2.0

    def source_connect(path, **kwargs):
        if "mode=ro" in str(path):
            kwargs["factory"] = SlowSource
        return connect(path, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", source_connect)
    destination = tmp_path / "not-validated.sqlite"
    with pytest.raises(IntegrityError) as error:
        store.backup(destination, timeout_seconds=1)
    assert error.value.code == "TIME_BUDGET_EXCEEDED"
    assert error.value.backup_metrics == {
        "phase": "INTEGRITY",
        "copy_seconds": 2.0,
        "integrity_seconds": 0.0,
        "elapsed_seconds": 2.0,
    }
    assert destination.exists() and store.snapshot().revision == 1
    preserved = destination.read_bytes()
    with pytest.raises(StateError, match="must be new"):
        store.backup(destination)
    assert destination.read_bytes() == preserved
    store.close()


def test_validation_without_mmap_support_still_checks_all_tables_and_preserves_settings(tmp_path):
    class NoMmap(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql == "PRAGMA mmap_size":
                return super().execute("SELECT 0 WHERE 0")
            return super().execute(sql, *args)

    with sqlite3.connect(tmp_path / "no-mmap.sqlite", factory=NoMmap) as database:
        database.execute("CREATE TABLE checked(value INTEGER)")
        database.execute("INSERT INTO checked VALUES (1)")
        before = database.execute("PRAGMA cache_size").fetchone()
        check_integrity(database, deadline=time.monotonic() + 5)
        assert database.execute("PRAGMA cache_size").fetchone() == before
        assert database.execute("SELECT value FROM checked").fetchone() == (1,)


@pytest.mark.parametrize(
    ("sqlite_code", "expected"),
    [
        (sqlite3.SQLITE_INTERRUPT, "INTERRUPTED"),
        (sqlite3.SQLITE_IOERR_READ, "IO_ERROR"),
        (sqlite3.SQLITE_CORRUPT, "DATABASE_CORRUPT"),
        (sqlite3.SQLITE_BUSY, "DATABASE_ERROR"),
    ],
)
def test_integrity_sqlite_errors_are_classified_without_raw_messages(tmp_path, sqlite_code, expected):
    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql != "PRAGMA integrity_check":
                return super().execute(sql, *args)
            error = sqlite3.DatabaseError("secret-never-print")
            error.sqlite_errorcode = sqlite_code
            raise error

    with sqlite3.connect(tmp_path / "error.sqlite", factory=FailingConnection) as database:
        with pytest.raises(IntegrityError) as error:
            check_integrity(database, deadline=time.monotonic() + 5)
        assert error.value.code == expected
        assert "secret" not in str(error.value)


def test_failed_stage_is_atomic_identifiable_and_never_contains_exception_body(tmp_path, monkeypatch):
    path = tmp_path / "deployment.json"
    monkeypatch.setattr(receiver, "ACTIVE_PATH", path)
    monkeypatch.setattr(receiver, "ACTIVE_RECORD", {"state": "PRE_SWITCH", "source_sha": "a" * 40})
    receiver.record_phase("CHECK_STATE_INTEGRITY")
    receiver.record_phase("FAILED", failure="TimeoutExpired")
    value = json.loads(path.read_text())
    assert value["state"] == "FAILED_PRE_SWITCH" and value["failure_phase"] == "CHECK_STATE_INTEGRITY"
    receiver.ACTIVE_RECORD["switch_started"] = True
    receiver.record_phase("POST_CHECKS")
    receiver.record_phase("FAILED", failure="DeploymentError")
    assert json.loads(path.read_text())["state"] == "POST_CHECK_FAILED"


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (0, 180),
        (1, 330),
        (1 << 30, 330),
        ((1 << 30) + 1, 480),
        (3_719_077_888, 780),
        (4_820_512_768, 900),
        (100 * (1 << 30), 900),
    ],
)
def test_database_stage_budget_covers_measured_integrity_and_remains_bounded(size, expected):
    assert receiver.database_timeout(size) == expected
    if size == 4_820_512_768:
        assert expected - 15 > 614.323 + 180


def test_timeout_cleanup_cannot_stop_application_or_other_project(monkeypatch):
    name = "cw-verify-" + "a" * 12 + "-" + "b" * 16
    monkeypatch.setattr(receiver, "ACTIVE_RECORD", {"candidate_name": name, "image_id": "expected"})
    container = {
        "Name": "/" + name,
        "Image": "expected",
        "Id": "candidate",
        "Config": {"Labels": {"com.docker.compose.project": "crypto_watcher"}},
    }
    monkeypatch.setattr(
        receiver.subprocess, "run", Mock(return_value=Mock(returncode=0, stdout=json.dumps([container])))
    )
    stop = Mock()
    monkeypatch.setattr(receiver, "run", stop)
    with pytest.raises(receiver.DeploymentError, match="offline candidate"):
        receiver.stop_candidate()
    stop.assert_not_called()
    container["Config"]["Labels"] = {}
    receiver.subprocess.run.return_value.stdout = json.dumps([container])
    receiver.stop_candidate()
    stop.assert_called_once_with(["docker", "stop", "--time", "5", "candidate"], timeout=15)
