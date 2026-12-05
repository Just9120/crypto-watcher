"""Bounded observations of the app's Linux cgroup v2."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def _counters(path: Path) -> dict[str, int]:
    return {key: int(value) for key, value in (line.split() for line in path.read_text().splitlines())}


def measure(root: Path | None = None) -> dict[str, Any]:
    try:
        if root is None:
            group = next(
                line[3:]
                for line in Path("/proc/self/cgroup").read_text().splitlines()
                if line.startswith("0::")
            )
            root = Path("/sys/fs/cgroup") / group.lstrip("/")
        cpu = _counters(root / "cpu.stat")
        quota, period = (root / "cpu.max").read_text().split()
        memory = (root / "memory.max").read_text().strip()
        events = _counters(root / "memory.events")
        io = {}
        for line in (root / "io.stat").read_text().splitlines():
            device, *columns = line.split()
            values = dict(column.split("=", 1) for column in columns)
            io[device] = {field: int(values[field]) for field in ("rbytes", "wbytes", "rios", "wios")}
        return {
            "state": "MEASURED",
            "cpu_usage_usec": cpu["usage_usec"],
            "cpu_throttled_usec": cpu.get("throttled_usec", 0),
            "cpu_limit_cores": None if quota == "max" else int(quota) / int(period),
            "memory_current_bytes": int((root / "memory.current").read_text()),
            "memory_limit_bytes": None if memory == "max" else int(memory),
            "memory_oom_kills": events["oom_kill"],
            "io_by_device": io,
        }
    except (OSError, ValueError, KeyError, StopIteration, ZeroDivisionError):
        return {"state": "UNMEASURED", "reason": "CGROUP_V2_COUNTERS_UNAVAILABLE"}


def interval(before: dict[str, Any], after: dict[str, Any], seconds: float) -> dict[str, Any]:
    if before.get("state") != "MEASURED" or after.get("state") != "MEASURED":
        return {"state": "UNMEASURED", "reason": "MISSING_CGROUP_BOUNDARY"}
    cpu = after["cpu_usage_usec"] - before["cpu_usage_usec"]
    throttled = after["cpu_throttled_usec"] - before["cpu_throttled_usec"]
    kills = after["memory_oom_kills"] - before["memory_oom_kills"]
    if min(cpu, throttled, kills) < 0:
        return {"state": "UNMEASURED", "reason": "CGROUP_COUNTER_RESET"}
    io_before = before["io_by_device"]
    io_after = after["io_by_device"]
    changes = {
        device: {field: value - io_before[device][field] for field, value in io_after[device].items()}
        for device in io_before.keys() & io_after.keys()
    }
    if any(delta < 0 for device in changes.values() for delta in device.values()):
        return {"state": "UNMEASURED", "reason": "CGROUP_IO_COUNTER_RESET"}
    return {
        "state": "MEASURED",
        "cpu_average_cores": cpu / seconds / 1_000_000,
        "cpu_throttled_usec": throttled,
        "memory_oom_kills": kills,
        "io_delta_by_device": changes,
        "devices_without_both_boundaries": sorted(io_before.keys() ^ io_after.keys()),
    }
