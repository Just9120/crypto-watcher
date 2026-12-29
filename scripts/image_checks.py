"""Offline image checks on disposable fixtures; no Telegram/Bybit calls."""

import argparse
import hashlib
import json
import subprocess
import tempfile
from pathlib import Path

OWNER = "233382575"


PACKET_INDEX_FIXTURE = """
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import sqlite3

from cryptowatcher.record_catalog import install_packet_index

directory = Path('/data/sqlite')
assert os.environ.get('SQLITE_TMPDIR') == str(directory)
directory.mkdir(exist_ok=True)
with TemporaryDirectory(dir=directory) as workspace:
    with closing(sqlite3.connect(Path(workspace) / 'catalogue.db')) as db:
        db.execute('PRAGMA temp_store=FILE')
        db.execute('PRAGMA cache_size=-256')
        db.execute('''CREATE TABLE market_records (
            kind INTEGER NOT NULL, public_uuid BLOB NOT NULL, revision INTEGER NOT NULL,
            packet INTEGER NOT NULL, PRIMARY KEY (kind, public_uuid, revision)
        ) WITHOUT ROWID''')
        db.execute('''WITH RECURSIVE numbers(n) AS (
            SELECT 1 UNION ALL SELECT n + 1 FROM numbers WHERE n < 200000
        ) INSERT INTO market_records
        SELECT 1, CAST(printf('%032x', n) AS BLOB), 1, n * 65537 % 199999 FROM numbers''')
        db.commit()
        install_packet_index(db)
        index = db.execute("SELECT name FROM pragma_index_info('market_record_packet')").fetchall()
        assert index == [('packet',)]
"""


def run(
    image: str,
    directory: Path,
    *command: str,
    success: bool = True,
    validation: bool = False,
    temporary_size: str = "16m",
) -> str:
    validation_options = (
        [
            "--tmpfs=/validation:rw,noexec,nosuid,nodev,size=128m,mode=0700,uid=10001,gid=10001",
            "--memory=256m",
            "--memory-swap=256m",
            "--cpus=1",
        ]
        if validation
        else ["--memory=512m", "--memory-swap=512m", "--cpus=1"]
    )
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            f"--tmpfs=/tmp:rw,noexec,nosuid,size={temporary_size}",
            *validation_options,
            "-v",
            f"{directory.resolve()}:/data",
            "-e",
            f"OWNER_USER_ID={OWNER}",
            "--entrypoint=python",
            image,
            *command,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if (result.returncode == 0) != success:
        raise RuntimeError(f"Image fixture failed: exit={result.returncode}, stderr={result.stderr}")
    return result.stdout


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("image")
    parser.add_argument("revision")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="cw-image-") as temporary:
        directory = Path(temporary)
        # These are generated non-secret fixtures, never a real data mount.
        directory.chmod(0o777)
        source = directory / "legacy.json"
        source.write_text(
            json.dumps(
                {
                    "version": 2,
                    "chats": {
                        OWNER: {
                            "enabled": False,
                            "settings": {
                                "custom_pairs": [],
                                "alert_universe_mode": "custom",
                                "price_move_min": 7,
                            },
                            "mutes": {"BYBIT:BTCUSDT": 2000000000},
                        }
                    },
                }
            )
        )
        original = hashlib.sha256(source.read_bytes()).hexdigest()
        version = json.loads(run(args.image, directory, "-m", "cryptowatcher", "--version"))
        assert version["source_revision"] == args.revision
        assert run(args.image, directory, "-c", "import os; print(os.getuid())").strip() == "10001"
        run(args.image, directory, "-c", PACKET_INDEX_FIXTURE, temporary_size="1m")
        expected_installers = {
            line.split("==", 1)[0]: line.split("==", 1)[1].split()[0]
            for line in Path("requirements-bootstrap.txt").read_text().splitlines()
            if line and not line.startswith("#")
        }
        actual_installers = json.loads(
            run(
                args.image,
                directory,
                "-c",
                "import json,importlib.metadata as m; print(json.dumps({k:m.version(k) for k in ('pip','setuptools')}))",
            )
        )
        assert actual_installers == expected_installers
        migration = (
            "-m",
            "cryptowatcher",
            "migrate",
            "--legacy",
            "/data/legacy.json",
            "--database",
            "/data/store.db",
            "--backup-dir",
            "/data",
            "--owner-id",
            OWNER,
        )
        assert json.loads(run(args.image, directory, *migration))["status"] == "imported"
        assert json.loads(run(args.image, directory, *migration))["status"] == "already_imported"
        assert hashlib.sha256(source.read_bytes()).hexdigest() == original
        run(
            args.image,
            directory,
            "-m",
            "cryptowatcher",
            "backup",
            "--database",
            "/data/store.db",
            "--destination",
            "/data/restore.db",
            "--owner-id",
            OWNER,
        )
        run(
            args.image,
            directory,
            "-c",
            "from pathlib import Path; from cryptowatcher.storage import Store; "
            "s=Store(Path('/data/restore.db'),233382575,readonly=True); "
            "assert s.snapshot().settings.price_move_min==7; "
            "assert s.snapshot().settings.custom_pairs==(); assert not s.enabled(); "
            "assert s.muted('BTCUSDT',100); s.close()",
        )
        state = json.loads(
            run(
                args.image,
                directory,
                "-m",
                "cryptowatcher",
                "state-check",
                "--database",
                "/data/store.db",
                "--validation-directory",
                "/validation",
                validation=True,
            )
        )
        assert state["validation_mode"] == "TMPFS" and not state["alerts_enabled"]
        proof = json.loads(
            run(
                args.image,
                directory,
                "-m",
                "cryptowatcher",
                "backup",
                "--database",
                "/data/store.db",
                "--destination",
                "/data/ram-restore.db",
                "--validation-directory",
                "/validation",
                validation=True,
            )
        )["backup"]
        actual_hash = run(
            args.image,
            directory,
            "-c",
            "import hashlib; from pathlib import Path; print(hashlib.sha256(Path('/data/ram-restore.db').read_bytes()).hexdigest())",
        ).strip()
        assert proof["phase"] == "COMPLETE" and proof["validation_mode"] == "TMPFS"
        assert proof["sha256"] == actual_hash
        run(
            args.image,
            directory,
            "-c",
            "from pathlib import Path; from cryptowatcher.native_validation import available; "
            "from cryptowatcher.compressed_validation import Image,frozen_vfs,MAX_COMPRESSED_BYTES; "
            "import time; assert available(); "
            "from cryptowatcher.numeric_frame_native import available as nf_available,transpose; "
            "assert nf_available(); assert transpose(bytes([2,1,3]),b'acdbef')==b'abcdef'; "
            "import sqlite3; from cryptowatcher.packet_io import Connection; "
            "db=sqlite3.connect(':memory:',factory=Connection); db.enable_packet_io(); "
            "assert db.native_packet_io; "
            "db.execute('CREATE TABLE market_packet_arenas(id INTEGER PRIMARY KEY,used,payload BLOB)'); "
            "db.execute('INSERT INTO market_packet_arenas VALUES(1,0,zeroblob(1048576))'); "
            "assert db.execute('SELECT cw_packet_blob_write(?,?,?)',(1,0,b'arena')).fetchone()==(5,); "
            "assert db.execute('SELECT cw_packet_blob_read(?,?,?)',(1,1,3)).fetchone()==(b'ren',); db.close(); "
            "from cryptowatcher import source_guard_native as sg; from itertools import accumulate; "
            "assert sg.available(); "
            "parts=[b'[[0,0,1,[1.0,2.0,0.5,1.5,0.0,1.0,\"image\",0,60000]]]']+[b'[]']*31; "
            "body=(tuple(accumulate(map(len,parts),initial=0)),b''.join(parts)); "
            "assert sg.stats(0,60000,*body)==(1,1); assert sg.preserved(0,60000,body,body); "
            "from cryptowatcher import frozen_codec_native as fc; "
            "assert fc.available(); assert fc.leases(bytes(128))==([0]*64,[0]*64); "
            "assert fc.typed_pack([None,True,-2],{})==b'\\x06\\x03\\x00\\x02\\x03\\x03'; "
            "assert fc.typed_unpack(b'\\x00',()) is None; "
            "assert fc.source_stats(0,60000,*body)==(1,1); "
            "assert fc.source_values(0,60000,*body)[0][0][3][0]==1.0; "
            "from cryptowatcher.compact_json import WORDS,WORD_IDS; "
            "assert fc.typed_unpack(fc.typed_pack({'state':'COMPLETE'},WORD_IDS),WORDS)=={'state':'COMPLETE'}; "
            "i=Image(Path('/data/ram-restore.db'),limit=MAX_COMPRESSED_BYTES,deadline=time.monotonic()+30); "
            "v=frozen_vfs(i,Path('/tmp/native-sentinel.sqlite3')); "
            "assert v.stats()['vfs_backend']=='native'; v.unregister()",
            temporary_size="64m",
        )
        # Exercise the ABI3 SQL/OpenSSL bridge in the actual runtime image,
        # whose Python/OpenSSL/SQLite differ from the CI build environment.
        run(
            args.image,
            directory,
            "-c",
            "import sqlite3,struct; "
            "from cryptowatcher import numeric_frame_proof as p,numeric_frames as f; "
            "from cryptowatcher.numeric_block_codec import counts; "
            "from cryptowatcher.numeric_search import signature; "
            "db=sqlite3.connect(':memory:'); assert p.install(db); "
            "db.execute('CREATE TABLE market_numeric_blocks(id INTEGER PRIMARY KEY,payload BLOB)'); "
            "db.execute('CREATE TABLE market_numeric_block_refs(id INTEGER PRIMARY KEY,counts BLOB,detail_slots INTEGER,search_seal BLOB)'); "
            "entry=struct.pack('>Q',7)+bytes([0,26])+bytes(63+26); "
            "flat=bytes([1])+struct.pack('>II',0,len(entry))+entry; "
            "pointer=f.pointer(1,0); nr=counts(7,[0]*64,[1]+[0]*63); "
            "db.execute('INSERT INTO market_numeric_blocks VALUES(?,?)',(7,pointer)); "
            "db.execute('INSERT INTO market_numeric_block_refs VALUES(?,?,?,?)',"
            "(7,nr,0,signature(7,pointer,nr,binding=entry))); "
            "before=db.total_changes; "
            "assert p.owners(db,1,flat,bytes(7)+bytes([1]),False)==1; "
            "assert p.owners_batch(db,[(1,flat,bytes(7)+bytes([1]))],False)==1; "
            "from cryptowatcher.numeric_frame_native import flatten; "
            "assert flatten(b'BR1\\0'+bytes([1])+entry)==flat; "
            "assert db.total_changes==before; db.close()",
        )
        for command in ("state-check", "backup"):
            extra = ["--destination", "/data/compressed-restore.db"] if command == "backup" else []
            compressed = json.loads(
                run(
                    args.image,
                    directory,
                    "-m",
                    "cryptowatcher",
                    command,
                    "--database",
                    "/data/store.db",
                    "--validation-directory",
                    "/validation",
                    "--compressed-validation",
                    *extra,
                    validation=True,
                )
            )
            if command == "state-check":
                assert compressed["validation_mode"] == "COMPRESSED_RAM"
                assert compressed["configuration_revision"] == state["configuration_revision"]
            else:
                assert compressed["backup"]["validation_mode"] == "COMPRESSED_RAM"
                assert compressed["backup"]["sha256"] == actual_hash
        archive = json.loads(
            run(
                args.image,
                directory,
                "-m",
                "cryptowatcher",
                "backup",
                "--database",
                "/data/store.db",
                "--destination",
                "/data/archived.sqlite3.zst",
                "--validation-directory",
                "/validation",
                "--compressed-validation",
                "--archive-backup",
                validation=True,
            )
        )["backup"]
        assert archive["phase"] == "COMPLETE" and archive["archive_encoding"] == "ZSTD"
        restored_hash = run(
            args.image,
            directory,
            "-c",
            """import hashlib,sqlite3,zstandard
from cryptowatcher.owner_slots import install_functions
from cryptowatcher.catalogue_overlap import install_check
from cryptowatcher.record_catalog import valid_heads
from pathlib import Path
p=Path('/data/archived.sqlite3.zst')
assert hashlib.sha256(p.read_bytes()).hexdigest() == """
            + repr(archive["archive_sha256"])
            + """
with p.open('rb') as source,Path('/data/archive-restored.sqlite3').open('xb') as target:
    zstandard.ZstdDecompressor().copy_stream(source,target)
with sqlite3.connect('/data/archive-restored.sqlite3') as db:
    install_functions(db)
    install_check(db)
    assert db.execute('PRAGMA integrity_check').fetchall()==[('ok',)]
    assert valid_heads(db)
    with sqlite3.connect('/data/ram-restore.db') as reference:
        for name in ('owner_settings','delivery_preferences','mutes','runtime','legacy_import'):
            assert db.execute('SELECT * FROM '+name+' ORDER BY 1').fetchall() == reference.execute('SELECT * FROM '+name+' ORDER BY 1').fetchall()
print(hashlib.sha256(Path('/data/archive-restored.sqlite3').read_bytes()).hexdigest())
""",
        ).strip()
        assert restored_hash == archive["sha256"]
        run(
            args.image,
            directory,
            "-c",
            """from contextlib import closing
import sqlite3, time
from pathlib import Path
from cryptowatcher.validation import validate_backup
from cryptowatcher.storage import IntegrityError
with closing(sqlite3.connect('/data/constraint.db')) as db:
    db.execute('CREATE TABLE checked(value INTEGER CHECK(value>0))')
    db.execute('PRAGMA ignore_check_constraints=ON')
    db.execute('INSERT INTO checked VALUES (-1)')
    db.commit()
try:
    validate_backup(Path('/data/constraint.db'), Path('/validation'), deadline=time.monotonic()+30)
except IntegrityError as error:
    assert error.code == 'DATABASE_CORRUPT'
else:
    raise AssertionError('Constraint violation was accepted')
""",
            validation=True,
        )
        run(
            args.image,
            directory,
            "-c",
            """import time
from pathlib import Path
from cryptowatcher.validation import validate_backup
from cryptowatcher.storage import IntegrityError
try:
    validate_backup(Path('/data/constraint.db'), Path('/validation'), deadline=time.monotonic()+30, compressed=True)
except IntegrityError as error:
    assert error.code == 'DATABASE_CORRUPT'
else:
    raise AssertionError('Compressed validation accepted a constraint violation')
""",
            validation=True,
        )
        run(
            args.image,
            directory,
            "-m",
            "cryptowatcher",
            "health",
            "--database",
            "/data/store.db",
            "--owner-id",
            OWNER,
            success=False,
        )
        run(
            args.image,
            directory,
            "-c",
            "import time; from pathlib import Path; "
            "from cryptowatcher.storage import Store; s=Store(Path('/data/store.db'),233382575); "
            "s.put_runtime('heartbeat',{'at':time.time(),'revision':'" + args.revision + "'}); s.close()",
        )
        assert json.loads(
            run(
                args.image,
                directory,
                "-m",
                "cryptowatcher",
                "health",
                "--database",
                "/data/store.db",
                "--owner-id",
                OWNER,
            )
        )["live"]
        # Recreate the pre-radar layout on a disposable copy of the imported owner state.
        run(
            args.image,
            directory,
            "-c",
            """import sqlite3
from contextlib import closing
with closing(sqlite3.connect('/data/restore.db')) as db, db:
    for table in ('radar_movement', 'radar_signal_card', 'radar_digest_signal'):
        db.execute(f'DROP TABLE {table}')
""",
        )
        hash_source = (
            "import hashlib; from pathlib import Path; "
            "print(hashlib.sha256(Path('/data/restore.db').read_bytes()).hexdigest())"
        )
        original_database = run(args.image, directory, "-c", hash_source).strip()
        run(
            args.image,
            directory,
            "-m",
            "cryptowatcher.radar_upgrade",
            "--source",
            "/data/restore.db",
            "--destination",
            "/data/fresh.db",
            "--owner-id",
            OWNER,
        )
        assert run(args.image, directory, "-c", hash_source).strip() == original_database
        run(
            args.image,
            directory,
            "-c",
            """from contextlib import closing
from pathlib import Path
from cryptowatcher.storage import Store
with closing(Store(Path('/data/fresh.db'), 233382575, personal_radar=True)) as radar:
    assert radar.snapshot().settings.price_move_min == 7
    assert not radar.enabled() and radar.muted('BTCUSDT', 100)
    assert radar.has_radar_cards and radar.snapshot().settings.custom_pairs == ()
""",
        )
        storage = json.loads(
            run(
                args.image,
                directory,
                "-m",
                "cryptowatcher",
                "storage",
                "--database",
                "/data/fresh.db",
            )
        )
        assert storage["files"]["database"] > 0
        assert storage["working_bytes"] == sum(storage["files"].values())
        disk = json.loads(
            run(
                args.image,
                directory,
                "-m",
                "cryptowatcher",
                "backup",
                "--database",
                "/data/fresh.db",
                "--destination",
                "/data/fresh-backup.db",
                "--owner-id",
                OWNER,
            )
        )["backup"]
        assert disk["phase"] == "COMPLETE" and disk["validation_mode"] == "DISK_STREAMING"
        assert disk["bytes"] > 0 and len(disk["sha256"]) == 64
        source.write_text('{"version":99,"chats":{}}')
        run(args.image, directory, *migration, success=False)
        assert source.read_text() == '{"version":99,"chats":{}}'
    print(
        "Image non-root / offline migration / full validation / backup hash / personal radar upgrade / disk backup / restart / liveness: PASS"
    )


if __name__ == "__main__":
    main()
