"""Readonly disk planning for the existing schema-2 backup paths."""

from __future__ import annotations

from math import ceil, isfinite
from pathlib import Path
from shutil import disk_usage
from typing import Any

from .native_disk_backup import CONCURRENT_HEADROOM_BYTES, DISK_RESERVE_BYTES, archive_overhead
from .validation_archive import RESERVE_BYTES

SMALL_SNAPSHOT_MAX_BYTES = 3 * 1024**3


def _scenario(raw_bytes: int, available: int, working_growth: int) -> dict[str, int | str]:
    framed = raw_bytes > SMALL_SNAPSHOT_MAX_BYTES
    if framed:
        overhead = archive_overhead(raw_bytes)
        reserve = DISK_RESERVE_BYTES
        concurrent = CONCURRENT_HEADROOM_BYTES
        minimum_archive = overhead + 1
        max_archive = raw_bytes + overhead
    else:
        reserve = RESERVE_BYTES
        concurrent = minimum_archive = max_archive = 0
    available -= working_growth
    minimum = raw_bytes + minimum_archive + reserve + concurrent
    full = raw_bytes + max_archive + reserve + concurrent
    return {
        "state": "INSUFFICIENT_SPACE"
        if available < minimum
        else "FITS_IF_ARCHIVE_COMPRESSES"
        if available < full
        else "FITS_WITHOUT_COMPRESSION",
        "mode": "NATIVE_DISK_FRAMED" if framed else "DISK_STREAMING",
        "snapshot_bytes": raw_bytes,
        "additional_working_bytes_on_backup_volume": working_growth,
        "available_after_working_growth_bytes": available,
        "minimum_headroom_bytes": minimum,
        "uncompressed_headroom_bytes": full,
        "raw_copy_bytes": raw_bytes,
        "uncompressed_archive_bytes": max_archive,
        "disk_reserve_bytes": reserve,
        "concurrent_headroom_bytes": concurrent,
    }


def measure(database: Path, storage: dict[str, Any]) -> dict[str, Any]:
    backups = database.parent / "backups"
    if backups.is_symlink() or not backups.is_dir():
        return {"state": "UNMEASURED", "reason": "REVIEWED_BACKUP_DIRECTORY_UNAVAILABLE"}
    try:
        shared_volume = backups.stat().st_dev == database.stat().st_dev
        available = disk_usage(backups).free
    except OSError:
        return {"state": "UNMEASURED", "reason": "BACKUP_FILESYSTEM_UNAVAILABLE"}

    working = int(storage["working_bytes"])
    point = storage.get("projected_working_bytes")
    budget = int(storage["budget_bytes"])
    projected = ceil(point) if isinstance(point, (int, float)) and isfinite(point) and point > 0 else None
    return {
        "state": "MEASURED",
        "working_and_backup_share_volume": shared_volume,
        "backup_volume_available_bytes": available,
        "working_bytes": working,
        "current_snapshot": _scenario(int(storage["allocated_database_bytes"]), available, 0),
        "projected_working_set": _scenario(
            projected, available, max(0, projected - working) if shared_volume else 0
        )
        if projected is not None
        else None,
        "working_budget": _scenario(budget, available, max(0, budget - working) if shared_volume else 0),
        "forecast_snapshot_basis": "CONSERVATIVE_RAW_SNAPSHOT_EQUALS_ENTIRE_WORKING_SET",
        "qualification": "SPACE_ONLY; compressed size, concurrent use, elapsed time and restore require evidence",
    }
