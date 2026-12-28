"""Read-only host inventory for a reviewed list of project paths and procedure inputs."""

from __future__ import annotations

import argparse
import json
import os
import stat
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

MAX_NODES = 25_000
MAX_SECONDS = 10
CATEGORIES = (
    "backups",
    "private_settings",
    "application_logs",
    "temporary",
    "experiments",
    "release_artifacts",
)
WORKING_FILES = {
    "": "database",
    "-wal": "wal",
    "-shm": "shm",
    "-journal": "rollback_journal",
}
PHASES = {
    "maintenance": ("raw_copy", "archive_copy", "temp_files", "writer_growth"),
    "deploy_before_switch": (
        "artifact_zip",
        "bundle_tar",
        "image_archive",
        "loaded_image",
        "raw_copy",
        "archive_copy",
        "temp_files",
        "writer_growth",
    ),
    "rollback_after_failed_switch": ("staged_database", "temp_files", "journals"),
    "restore": ("loaded_image", "restored_database", "temp_files", "journals"),
}


def _mapping(value: Any, names: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(value, dict) or value.keys() != set(names):
        raise ValueError("Storage inventory needs each required category, phase and component")
    return value


def _bytes(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("Storage plan bytes must be nonnegative integers")
    return value


def _path(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or path == Path(path.anchor) or ".." in path.parts:
        raise ValueError("Inventory paths must be explicit absolute paths")
    if path.resolve(strict=True) != path:
        raise ValueError("Inventory roots must use their actual paths, without symlinks")
    return path


def load(payload: bytes) -> dict[str, Any]:
    if not payload or len(payload) > 128 * 1024:
        raise ValueError("Invalid size of storage inventory manifest")
    manifest = json.loads(payload)
    _mapping(manifest, ("database", "volumes", "paths", "phases", "neighbors"))
    if not isinstance(manifest["volumes"], dict) or not (1 <= len(manifest["volumes"]) <= 8):
        raise ValueError("Storage inventory requires one to eight explicitly named filesystems")
    for item in manifest["volumes"].values():
        _mapping(item, ("path", "neighbor_reserve_bytes"))
        if _bytes(item["neighbor_reserve_bytes"]) == 0:
            raise ValueError("Neighbor reserve must be explicit and positive on every filesystem")
    folders = _mapping(manifest["paths"], CATEGORIES)
    if not all(isinstance(paths, list) and len(paths) <= 128 for paths in folders.values()):
        raise ValueError("Each inventory category needs a bounded list of paths")
    for phase, components in _mapping(manifest["phases"], tuple(PHASES)).items():
        for item in _mapping(components, PHASES[phase]).values():
            _mapping(item, ("volume", "bytes"))
            if item["volume"] not in manifest["volumes"]:
                raise ValueError("Storage plan names an unlisted volume")
            _bytes(item["bytes"])
        required = {
            "deploy_before_switch": ("artifact_zip", "bundle_tar", "image_archive", "loaded_image"),
            "restore": ("restored_database",),
        }.get(phase, ())
        if any(components[key]["bytes"] == 0 for key in required):
            raise ValueError("Image, transport and restore allocations require nonzero evidence")
    peers = manifest["neighbors"]
    if not isinstance(peers, dict) or not 1 <= len(peers) <= 8:
        raise ValueError("Neighbor service cgroups must be explicitly identified")
    return manifest


def volumes(manifest: dict[str, Any]) -> tuple[dict[int, str], dict[str, Any]]:
    devices = {}
    volumes_by_name = {}
    for name, entry in manifest["volumes"].items():
        location = _path(entry["path"])
        device = location.stat().st_dev
        fs = os.statvfs(location)
        if device in devices:
            raise ValueError("Declare one row per filesystem, including shared mounts")
        devices[device] = name
        volumes_by_name[name] = {
            "device": device,
            "capacity_bytes": fs.f_blocks * fs.f_frsize,
            "used_bytes": (fs.f_blocks - fs.f_bfree) * fs.f_frsize,
            "available_bytes": fs.f_bavail * fs.f_frsize,
            "neighbor_reserve_bytes": entry["neighbor_reserve_bytes"],
        }
    return devices, volumes_by_name


def neighbors(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    result = {}
    for name, location in manifest["neighbors"].items():
        root = _path(location)
        if not root.is_relative_to("/sys/fs/cgroup") or root == Path("/sys/fs/cgroup"):
            raise ValueError("Neighbor cgroup must be an identified child of the unified cgroup tree")
        cpu = dict(line.split() for line in (root / "cpu.stat").read_text().splitlines())
        memory = dict(line.split() for line in (root / "memory.events").read_text().splitlines())
        lifecycle = dict(line.split() for line in (root / "cgroup.events").read_text().splitlines())
        result[name] = {
            "instance": root.stat().st_ino,
            "populated": lifecycle["populated"] == "1",
            "cpu_usage_usec": int(cpu["usage_usec"]),
            "memory_current_bytes": int((root / "memory.current").read_text()),
            "memory_oom_kills": int(memory["oom_kill"]),
            "io": dict(line.split(maxsplit=1) for line in (root / "io.stat").read_text().splitlines()),
        }
    return result


def quick(manifest: dict[str, Any]) -> dict[str, Any]:
    _, current = volumes(manifest)
    peers = neighbors(manifest)
    return {
        "volumes": current,
        "neighbors": peers,
        "blockers": [
            *(
                f"VOLUME_RESERVE_BREACHED:{name}"
                for name, v in current.items()
                if v["available_bytes"] < v["neighbor_reserve_bytes"]
            ),
            *(f"NEIGHBOR_CGROUP_INACTIVE:{name}" for name, row in peers.items() if not row["populated"]),
        ],
    }


def collect(manifest: dict[str, Any], *, max_nodes: int = MAX_NODES) -> dict[str, Any]:
    """Attribute allocated blocks once per inode. Preserve each filesystem's residual."""
    deadline = time.monotonic() + MAX_SECONDS
    devices, initial = volumes(manifest)
    seen: set[tuple[int, int]] = set()
    paths_seen: set[Path] = set()
    measured: dict[str, dict[str, int]] = defaultdict(dict)
    apparent: dict[str, dict[str, int]] = defaultdict(dict)
    aliases: dict[str, dict[str, int]] = defaultdict(dict)
    database = _path(manifest["database"])
    if not database.is_file():
        raise ValueError("Working database must be a file")
    root_volume = devices[database.stat().st_dev]
    backup_root = database.parent / "backups"
    if backup_root.is_symlink() or not backup_root.is_dir():
        raise ValueError("Canonical backup directory unavailable")
    backup_volume = devices[backup_root.stat().st_dev]

    def walk(path: Path, category: str, *, required: bool, recurse: bool) -> None:
        if len(paths_seen) >= max_nodes or time.monotonic() >= deadline:
            raise ValueError("Storage inventory traversal budget exceeded")
        try:
            file = path.lstat()
        except FileNotFoundError:
            if required:
                raise
            return  # Optional journal absent at measurement time.
        if file.st_dev not in devices:
            raise ValueError("Inventory path is on an undeclared filesystem")
        if path in paths_seen:
            raise ValueError("An inventory path was reached twice; review overlapping roots")
        paths_seen.add(path)
        key = (file.st_dev, file.st_ino)
        volume = devices[file.st_dev]
        if not recurse and not stat.S_ISREG(file.st_mode):
            raise ValueError("Working database and sidecars must be regular files")
        apparent[volume][category] = apparent[volume].get(category, 0) + file.st_size
        if key in seen:
            if not stat.S_ISREG(file.st_mode):
                raise ValueError("Non-file inventory identity was reached twice")
            aliases[volume][category] = aliases[volume].get(category, 0) + 1
            return
        seen.add(key)
        measured[volume][category] = measured[volume].get(category, 0) + file.st_blocks * 512
        if recurse and stat.S_ISDIR(file.st_mode):
            with os.scandir(path) as entries:
                for entry in entries:
                    walk(Path(entry.path), category, required=True, recurse=True)

    for suffix, category in WORKING_FILES.items():
        walk(Path(str(database) + suffix), category, required=not suffix, recurse=False)
    for category in CATEGORIES:
        for path in sorted(manifest["paths"][category]):
            walk(_path(path), category, required=True, recurse=True)
    end_devices, end = volumes(manifest)
    if devices != end_devices:
        raise ValueError("Filesystem identities changed during inventory")
    for name, volume in end.items():
        keys = (*WORKING_FILES.values(), *CATEGORIES)
        allocated = {k: measured[name].get(k, 0) for k in keys}
        counted = sum(allocated.values())
        volume.update(
            allocated_by_category=allocated,
            apparent_reference_bytes_by_category={k: apparent[name].get(k, 0) for k in keys},
            alias_paths_by_category={k: aliases[name].get(k, 0) for k in keys},
            project_allocated_bytes=counted,
            unattributed_used_bytes=volume["used_bytes"] - counted,
            available_bytes=min(initial[name]["available_bytes"], volume["available_bytes"]),
        )
    return {
        "state": "MEASURED"
        if all(v["unattributed_used_bytes"] >= 0 for v in end.values())
        else "INCONSISTENT",
        "database_volume": root_volume,
        "backup_volume": backup_volume,
        "volumes": end,
        "unique_inodes": len(seen),
        "paths_seen": len(paths_seen),
        "basis": "ALLOCATED_BLOCKS_ONCE_PER_DEVICE_INODE; working files and backups have priority for aliases",
        "limitations": "Concurrent allocations and shared reflink extents require operator reconciliation",
    }


def peak(manifest: dict[str, Any], inventory: dict[str, Any], capacity: dict[str, Any]) -> dict[str, Any]:
    """Check simultaneous incremental allocations over space already consumed on each filesystem."""
    backup = capacity.get("backup_space", {}).get("current_snapshot", {})
    storage = capacity.get("storage", {})
    database_size = storage.get("allocated_database_bytes")
    if inventory.get("state") != "MEASURED" or not backup or type(database_size) is not int:
        return {"state": "UNMEASURED"}
    preflight = manifest["phases"]["deploy_before_switch"]
    maintenance = manifest["phases"]["maintenance"]
    restore = manifest["phases"]["restore"]
    if (
        any(
            phase["raw_copy"]["bytes"] < backup["raw_copy_bytes"]
            or phase["archive_copy"]["bytes"] < backup["uncompressed_archive_bytes"]
            for phase in (preflight, maintenance)
        )
        or restore["restored_database"]["bytes"] < database_size
    ):
        return {"state": "UNMEASURED", "reason": "PLAN_UNDERSIZED_FOR_CURRENT_BACKUP_OR_RESTORE"}
    if any(
        phase["raw_copy"]["volume"] != inventory["backup_volume"]
        or (phase["archive_copy"]["bytes"] and phase["archive_copy"]["volume"] != inventory["backup_volume"])
        for phase in (preflight, maintenance)
    ):
        return {"state": "UNMEASURED", "reason": "RAW_AND_ARCHIVE_MUST_SHARE_BACKUP_VOLUME"}
    if any(
        preflight[field]["volume"] != preflight["artifact_zip"]["volume"]
        for field in ("bundle_tar", "image_archive")
    ):
        return {"state": "UNMEASURED", "reason": "RELEASE_EXTRACTION_MUST_SHARE_RECEIVER_VOLUME"}
    phases = {}
    scenarios = dict(manifest["phases"])
    scenarios["restore_after_failed_switch"] = restore
    for phase, components in scenarios.items():
        combined = phase in ("rollback_after_failed_switch", "restore_after_failed_switch")
        actual_components = (
            {**preflight, **{f"recovery_{key}": item for key, item in components.items()}}
            if combined
            else components
        )
        by_volume = {}
        for name, volume in inventory["volumes"].items():
            items = {key: item["bytes"] for key, item in actual_components.items() if item["volume"] == name}
            reserve = volume["neighbor_reserve_bytes"]
            additional = sum(items.values())
            if "raw_copy" in items:
                additional += backup["concurrent_headroom_bytes"]
                reserve = max(reserve, backup["disk_reserve_bytes"])
            if "artifact_zip" in items:
                actual_known = sum(
                    items.get(key, 0) for key in ("artifact_zip", "bundle_tar", "image_archive")
                )
                additional += max(0, 3 * items["artifact_zip"] + 512 * 1024**2 + 1 - actual_known)
            margin = volume["available_bytes"] - additional - reserve
            by_volume[name] = {
                "components": items,
                "existing_project_allocated_bytes": volume["project_allocated_bytes"],
                "additional_bytes": additional,
                "required_reserve_bytes": reserve,
                "peak_filesystem_used_bytes": volume["used_bytes"] + additional,
                "margin_bytes": margin,
            }
        phases[phase] = by_volume
    return {
        "state": "FITS"
        if all(v["margin_bytes"] >= 0 for phase in phases.values() for v in phase.values())
        else "INSUFFICIENT_SPACE",
        "phases": phases,
        "tightest_phase_by_volume": {
            name: min(phases, key=lambda phase: phases[phase][name]["margin_bytes"])
            for name in inventory["volumes"]
        },
        "basis": "REVIEWED_INCREMENTAL_CONCURRENT_ALLOCATIONS_PLUS_EXISTING_USAGE_AND_NEIGHBOR_RESERVE",
    }


def neighbor_interval(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    if not before or before.keys() != after.keys():
        return {"state": "UNMEASURED"}
    rows = {}
    for name, old in before.items():
        new = after[name]
        if old["instance"] != new["instance"] or not old["populated"] or not new["populated"]:
            return {"state": "UNMEASURED", "reason": "NEIGHBOR_IDENTITY_OR_LIFECYCLE_CHANGED"}
        cpu = new["cpu_usage_usec"] - old["cpu_usage_usec"]
        oom = new["memory_oom_kills"] - old["memory_oom_kills"]
        if min(cpu, oom) < 0:
            return {"state": "UNMEASURED", "reason": "NEIGHBOR_COUNTER_RESET"}
        rows[name] = {
            "cpu_usage_usec": cpu,
            "oom_kills": oom,
            "before_memory_current_bytes": old["memory_current_bytes"],
            "after_memory_current_bytes": new["memory_current_bytes"],
            "before_io": old["io"],
            "after_io": new["io"],
        }
    return {
        "state": "OOM_DETECTED" if any(value["oom_kills"] for value in rows.values()) else "MEASURED",
        "neighbors": rows,
        "impact_verdict": "REVIEW_SERVICE_HEALTH_AND_BASELINE; host pressure and cgroup counters are not service SLO",
    }


def interval(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    old = before["volumes"]
    new = after["volumes"]
    if old.keys() != new.keys() or any(old[name]["device"] != new[name]["device"] for name in new):
        return {"state": "UNMEASURED"}
    return {
        "state": "MEASURED",
        "volume_deltas": {
            name: {
                "project_allocated_bytes": volume["project_allocated_bytes"]
                - old[name]["project_allocated_bytes"],
                "unattributed_used_bytes": volume["unattributed_used_bytes"]
                - old[name]["unattributed_used_bytes"],
                "allocated_by_category": {
                    key: amount - old[name]["allocated_by_category"][key]
                    for key, amount in volume["allocated_by_category"].items()
                },
            }
            for name, volume in new.items()
        },
    }


def inventory(app: Path, seconds: float = 2, limit: int = 10000) -> dict:
    deadline = time.monotonic() + seconds
    seen: set[tuple[int, int]] = set()
    count = 0
    result = {}
    for category, root in (
        ("backups", app / "data/sqlite/backups"),
        ("reset_private_and_staging", app / "data/sqlite"),
        ("experiments", app / "rehearsals"),
        ("release_artifacts", app / "releases"),
    ):
        value = {"logical_bytes": 0, "unique_allocated_bytes": 0, "files": 0, "state": "COMPLETE"}
        pending = [root]
        while pending:
            path = pending.pop()
            if count >= limit or time.monotonic() >= deadline:
                value["state"] = "PARTIAL_BOUND_REACHED"
                break
            if path.is_symlink() or not path.exists():
                continue
            if path.is_dir():
                try:
                    for child in path.iterdir():
                        # The live DB/sidecars/backups are separate categories.
                        if (
                            category == "reset_private_and_staging"
                            and path == root
                            and not child.name.startswith("history-reset-")
                        ):
                            continue
                        pending.append(child)
                        count += 1
                        if count >= limit:
                            value["state"] = "PARTIAL_BOUND_REACHED"
                            break
                except PermissionError:
                    value["state"] = "PARTIAL_ACCESS"
            elif path.is_file():
                meta = path.stat()
                value["files"] += 1
                value["logical_bytes"] += meta.st_size
                key = (meta.st_dev, meta.st_ino)
                if key not in seen:
                    value["unique_allocated_bytes"] += (
                        getattr(meta, "st_blocks", (meta.st_size + 511) // 512) * 512
                    )
                    seen.add(key)
        result[category] = value
    return {
        "schema": "cryptowatcher.external-storage-inventory.v1",
        "at_ms": int(time.time() * 1000),
        "root": str(app),
        "included_in_working_budget": False,
        "files_changed": False,
        "categories": result,
        "elapsed_seconds": round(time.monotonic() - deadline + seconds, 3),
        "limitations": [
            "Metadata only; hardlinks counted physically once across categories",
            "Partial categories are lower bounds; no deletions",
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    profile = parser.add_mutually_exclusive_group(required=True)
    profile.add_argument("--app", type=Path)
    profile.add_argument("--manifest", type=Path)
    parser.add_argument("--capacity-json", type=Path)
    args = parser.parse_args()
    if args.app is not None:
        if args.capacity_json is not None or args.app.resolve() != args.app or args.app.is_symlink():
            parser.error("Use an absolute real app path for the legacy inventory")
        print(json.dumps(inventory(args.app), sort_keys=True))
        return 0
    if args.capacity_json is None:
        parser.error("--manifest requires --capacity-json")
    manifest = load(args.manifest.read_bytes())
    capacity = json.loads(args.capacity_json.read_bytes())
    measured = collect(manifest)
    plan = peak(manifest, measured, capacity)
    print(json.dumps({"inventory": measured, "peak": plan}, sort_keys=True))
    return 0 if plan["state"] == "FITS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
