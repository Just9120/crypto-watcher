import copy
import json
from types import SimpleNamespace

import pytest

from scripts import storage_inventory as inventory


def manifest(tmp_path):
    database = tmp_path / "sqlite" / "working.sqlite3"
    database.parent.mkdir()
    (database.parent / "backups").mkdir()
    database.write_bytes(b"D" * 40)
    paths = {category: [] for category in inventory.CATEGORIES}
    paths["backups"] = [str(database.parent / "backups")]
    return {
        "database": str(database),
        "volumes": {
            "data": {"path": str(tmp_path), "neighbor_reserve_bytes": 300},
            "docker": {"path": str(tmp_path), "neighbor_reserve_bytes": 350},
        },
        "paths": paths,
        "phases": {
            name: {
                key: {"volume": "docker" if key == "loaded_image" else "data", "bytes": 100} for key in phase
            }
            for name, phase in inventory.PHASES.items()
        },
        "neighbors": {"other": "/sys/fs/cgroup/system.slice/other.service"},
    }


def test_host_usage_counts_hardlinks_once_and_keeps_all_volume_residual(tmp_path, monkeypatch):
    config = manifest(tmp_path)
    config["volumes"].pop("docker")
    database = tmp_path / "sqlite" / "working.sqlite3"
    wal = database.with_name(database.name + "-wal")
    wal.write_bytes(b"W" * 10)
    logged = tmp_path / "runtime.log"
    logged.write_bytes(b"L" * 40)
    backup = database.parent / "backups" / "pre-release.sqlite3"
    backup.write_bytes(b"B" * 70)
    alias = tmp_path / "rehearsed.sqlite3"
    alias.write_bytes(backup.read_bytes())
    backup_inode = backup.stat().st_ino
    config["paths"]["application_logs"] = [str(logged)]
    for category in ("private_settings", "temporary", "experiments", "release_artifacts"):
        path = tmp_path / category
        path.write_bytes(b"1" * 15)
        config["paths"][category] = [str(path)]
    config["paths"]["experiments"].append(str(alias))
    device = database.stat().st_dev
    fake_volume = {
        "data": {
            "device": device,
            "capacity_bytes": 80_000,
            "used_bytes": 50_000,
            "available_bytes": 29_000,
            "neighbor_reserve_bytes": 300,
        }
    }
    monkeypatch.setattr(inventory, "volumes", lambda _: ({device: "data"}, copy.deepcopy(fake_volume)))
    original = type(tmp_path).lstat

    def metadata(path):
        value = original(path)
        return SimpleNamespace(
            st_dev=value.st_dev,
            st_ino=backup_inode if path == alias else value.st_ino,
            st_mode=value.st_mode,
            st_size=value.st_size,
            st_blocks=1,
        )

    monkeypatch.setattr(type(tmp_path), "lstat", metadata)
    result = inventory.collect(config)
    counts = result["volumes"]["data"]
    assert result["state"] == "MEASURED"
    assert counts["allocated_by_category"]["wal"] == 512
    assert counts["allocated_by_category"]["database"] == 512
    assert counts["allocated_by_category"]["application_logs"] == 512
    assert counts["allocated_by_category"]["shm"] == 0
    assert counts["apparent_reference_bytes_by_category"]["application_logs"] == 40
    assert counts["alias_paths_by_category"]["experiments"] == 1
    assert counts["apparent_reference_bytes_by_category"]["experiments"] == 85
    assert counts["allocated_by_category"]["experiments"] == 512
    assert counts["allocated_by_category"]["backups"] == 1024
    assert counts["project_allocated_bytes"] == 9 * 512
    assert counts["unattributed_used_bytes"] == 50_000 - counts["project_allocated_bytes"]
    with pytest.raises(ValueError, match="budget"):
        inventory.collect(config, max_nodes=2)
    config["paths"]["experiments"].append(str(backup))
    with pytest.raises(ValueError, match="overlapping roots"):
        inventory.collect(config)


def test_peak_preserves_existing_usage_and_adds_failed_release_to_recovery(tmp_path):
    config = manifest(tmp_path)
    evidence = {
        "state": "MEASURED",
        "database_volume": "data",
        "backup_volume": "data",
        "volumes": {
            "data": {
                "used_bytes": 3_000,
                "available_bytes": 512 * 1024**2 + 1500,
                "neighbor_reserve_bytes": 300,
                "project_allocated_bytes": 2000,
            },
            "docker": {
                "used_bytes": 800,
                "available_bytes": 600,
                "neighbor_reserve_bytes": 350,
                "project_allocated_bytes": 400,
            },
        },
    }
    capacity = {
        "storage": {"allocated_database_bytes": 100},
        "backup_space": {
            "current_snapshot": {
                "raw_copy_bytes": 100,
                "uncompressed_archive_bytes": 100,
                "disk_reserve_bytes": 320,
                "concurrent_headroom_bytes": 25,
            }
        },
    }
    result = inventory.peak(config, evidence, capacity)
    deployment = result["phases"]["deploy_before_switch"]
    restore = result["phases"]["restore_after_failed_switch"]
    assert result["state"] == "FITS"
    assert deployment["data"]["existing_project_allocated_bytes"] == 2000
    assert deployment["data"]["peak_filesystem_used_bytes"] == 3000 + deployment["data"]["additional_bytes"]
    assert deployment["data"]["required_reserve_bytes"] == 320
    assert restore["docker"]["additional_bytes"] == 200
    assert restore["data"]["additional_bytes"] > deployment["data"]["additional_bytes"]
    evidence["volumes"]["docker"]["available_bytes"] = 520
    assert inventory.peak(config, evidence, capacity)["state"] == "INSUFFICIENT_SPACE"
    config["phases"]["deploy_before_switch"]["image_archive"]["volume"] = "docker"
    assert (
        inventory.peak(config, evidence, capacity)["reason"]
        == "RELEASE_EXTRACTION_MUST_SHARE_RECEIVER_VOLUME"
    )
    config["phases"]["deploy_before_switch"]["image_archive"]["volume"] = "data"
    config["phases"]["maintenance"]["raw_copy"]["volume"] = "docker"
    assert inventory.peak(config, evidence, capacity)["reason"] == "RAW_AND_ARCHIVE_MUST_SHARE_BACKUP_VOLUME"
    config["phases"]["maintenance"]["raw_copy"]["volume"] = "data"
    config["phases"]["maintenance"]["raw_copy"]["bytes"] = 10
    assert inventory.peak(config, evidence, capacity)["state"] == "UNMEASURED"


def test_manifest_cannot_silently_omit_category_phase_or_reserve(tmp_path):
    config = manifest(tmp_path)
    assert inventory.load(json.dumps(config).encode()) == config
    config["paths"].pop("experiments")
    with pytest.raises(ValueError, match="required category"):
        inventory.load(json.dumps(config).encode())


def test_neighbor_identity_counter_reset_and_oom_fail_closed():
    sample = {
        "instance": 1,
        "populated": True,
        "cpu_usage_usec": 10,
        "memory_current_bytes": 80,
        "memory_oom_kills": 1,
        "io": {},
    }
    old = {"peer": sample}
    assert inventory.neighbor_interval(old, {"peer": {**sample, "cpu_usage_usec": 20}})["state"] == "MEASURED"
    assert (
        inventory.neighbor_interval(old, {"peer": {**sample, "memory_oom_kills": 2}})["state"]
        == "OOM_DETECTED"
    )
    assert inventory.neighbor_interval(old, {"peer": {**sample, "instance": 2}})["state"] == "UNMEASURED"
    assert (
        inventory.neighbor_interval(old, {"peer": {**sample, "cpu_usage_usec": 9}})["state"] == "UNMEASURED"
    )
