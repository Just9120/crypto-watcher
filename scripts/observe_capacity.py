"""Finite host-side readonly observation; no workflow waits and no production writes.

Run only against the identified CryptoWatcher unit. Metadata files are private.
Deep ledger/index/cohort scans happen once at each24h boundary, never every poll.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import stat
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

if __package__:
    from . import storage_inventory
else:
    import storage_inventory

DOCKER = ["docker", "--host", "unix:///var/run/docker.sock"]
SCHEMA = "cryptowatcher.capacity-observation.v2"
CADENCE_SECONDS = 300
MAX_SAMPLE_GAP_MS = 600_000
MINUTE_MS = 60_000
DAY_MS = 86_400_000
PROBE_ERRORS = (ValueError, OSError, subprocess.SubprocessError, json.JSONDecodeError)


def atomic(path: Path, value: dict[str, Any]) -> None:
    candidate = path.with_suffix(".tmp")
    if path.is_symlink() or candidate.is_symlink():
        raise ValueError("Symlink observation file")
    with candidate.open("w", encoding="utf-8") as output:
        json.dump(value, output, ensure_ascii=False, sort_keys=True)
        output.flush()
        os.fsync(output.fileno())
    candidate.chmod(0o600)
    os.replace(candidate, path)


def host_resources(proc: Path = Path("/proc")) -> dict[str, Any]:
    try:
        mem = next(
            line for line in (proc / "meminfo").read_text().splitlines() if line.startswith("MemAvailable:")
        )
        pressure = {}
        for name, series in (("cpu", "some"), ("memory", "full"), ("io", "full")):
            fields = next(
                line.split()[1:]
                for line in (proc / "pressure" / name).read_text().splitlines()
                if line.startswith(series + " ")
            )
            pressure[name] = float(dict(field.split("=", 1) for field in fields)["avg10"])
        return {
            "state": "MEASURED",
            "available_memory_bytes": int(mem.split()[1]) * 1024,
            "pressure_avg10": pressure,
        }
    except (OSError, ValueError, KeyError, StopIteration, IndexError):
        return {"state": "UNMEASURED", "reason": "HOST_PRESSURE_OR_MEMORY_UNAVAILABLE"}


def resource_extrema(previous: dict[str, Any], sample: dict[str, Any]) -> dict[str, Any]:
    host = sample.get("host_resources", {})
    runtime = sample.get("runtime_resources", {})
    project = sample.get("host_storage", {})
    readings = {
        **{
            f"min_sampled_volume_{key}_available_bytes": (min, value["available_bytes"])
            for key, value in project.get("volumes", {}).items()
        },
        **{
            f"max_sampled_neighbor_{key}_memory_bytes": (max, value["memory_current_bytes"])
            for key, value in project.get("neighbors", {}).items()
        },
        "max_sampled_working_bytes": (max, sample.get("storage", {}).get("working_bytes")),
        "max_sampled_cgroup_memory_bytes": (max, runtime.get("memory_current_bytes")),
        "min_sampled_host_available_memory_bytes": (min, host.get("available_memory_bytes")),
        "min_sampled_backup_volume_available_bytes": (
            min,
            sample.get("backup_space", {}).get("backup_volume_available_bytes"),
        ),
        **{
            f"max_sampled_host_{k}_pressure_avg10": (max, number)
            for k, number in host.get("pressure_avg10", {}).items()
        },
    }
    return {
        **previous,
        **{
            key: compare(previous.get(key, number), number)
            for key, (compare, number) in readings.items()
            if type(number) in (float, int) and number >= 0
        },
    }


def probe(expected: str, *, deep: bool = False) -> dict[str, Any]:
    command = """import os,resource,signal,sys
os.nice(15)
signal.alarm(130 if sys.argv[1]=='deep' else 13)
resource.setrlimit(resource.RLIMIT_AS,(256*1024**2,256*1024**2))
resource.setrlimit(resource.RLIMIT_CPU,(90,90))
from cryptowatcher.__main__ import main
sys.argv=['cryptowatcher','capacity'] + (['--capacity-ledger','--capacity-cohorts'] if sys.argv[1]=='deep' else [])
raise SystemExit(main())
"""
    docker_exec = DOCKER + ["exec"]
    if deep:
        # Set this before Python loads SQLite so spill files use the mounted data volume.
        docker_exec += ["--env", "SQLITE_TMPDIR=/data/sqlite"]
    result = subprocess.run(
        docker_exec + ["crypto-watcher", "python", "-B", "-c", command, "deep" if deep else "quick"],
        capture_output=True,
        text=True,
        check=True,
        timeout=145 if deep else 15,
    )
    value = json.loads(result.stdout)
    if value.get("source_revision") != expected:
        raise ValueError("Runtime revision changed; observation invalidated")
    value["host_resources"] = host_resources()
    for field in ("host_resources", "runtime_resources", "backup_space"):
        if value.get(field, {}).get("state") != "MEASURED":
            value["stability_blockers"].append(field.upper() + "_UNMEASURED")
    return value


def sample_for_state(
    expected: str, state: str, read: Callable[[str], dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Avoid aliasing a brief current-candle queue with the five-minute cadence.

    All original blockers still apply. Only before the baseline may a sole
    analytics queue get three additional quick probes; no deep scan is retried.
    Keep failed observations visible, and never hide interruptions once observing.
    The main loop still sleeps300s between accepted samples.
    """
    read = read or probe
    value = read(expected)
    attempts = []
    if state == "WAITING_STABLE":
        for _ in range(3):
            if value["stability_blockers"] != ["ANALYTICS_RECOVERY_PENDING"]:
                break
            attempts.append({"at_ms": value["at_ms"], "blockers": value["stability_blockers"]})
            time.sleep(10)
            value = read(expected)
    return {**value, "baseline_settling_attempts": attempts} if attempts else value


def observe_host(value: dict[str, Any], manifest: dict[str, Any], *, deep: bool) -> None:
    try:
        host = storage_inventory.quick(manifest)
        value["host_storage"] = host
        value["stability_blockers"] = [*value["stability_blockers"], *host["blockers"]]
        if deep:
            inventory = storage_inventory.collect(manifest)
            value["storage_inventory"] = inventory
            value["storage_peak"] = storage_inventory.peak(manifest, inventory, value)
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        value["host_storage_error"] = type(exc).__name__
        value["stability_blockers"] = [*value["stability_blockers"], "HOST_STORAGE_EVIDENCE_UNAVAILABLE"]


def sample_probe(
    folder: Path, state: dict[str, Any], expected: str, manifest: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Every failed quick probe has its own durable identity, time and phase."""
    number = state.get("sample_attempts", 0) + 1
    path = folder / f"sample-attempt-{number:04d}.json"
    while path.exists() or path.is_symlink():
        number += 1
        path = folder / f"sample-attempt-{number:04d}.json"
    state.update(sample_attempts=number, active_sample_attempt=path.name)
    attempt = {
        "schema": "cryptowatcher.capacity-sample-attempt.v1",
        "phase": "SAMPLE",
        "started_at": time.time(),
        "decision": "PENDING",
        "expected_source": expected,
        "probes": [],
    }
    atomic(path, attempt)
    atomic(folder / "status.json", state)

    def capture(source: str) -> dict[str, Any]:
        # At most four quick probes before baseline; one while observing.
        # Persist each start and snapshot before a later retry can fail.
        entry = {
            "number": len(attempt["probes"]) + 1,
            "phase": "QUICK_PROBE",
            "started_at": time.time(),
            "decision": "PENDING",
        }
        attempt["probes"].append(entry)
        atomic(path, attempt)
        value = probe(source)
        if manifest is not None:
            observe_host(value, manifest, deep=False)
        entry.update(decision="CAPTURED", finished_at=time.time(), snapshot=value)
        atomic(path, attempt)
        return value

    try:
        value = sample_for_state(expected, state["state"], read=capture)
    except PROBE_ERRORS as exc:
        failure: dict[str, Any] = {
            "decision": "ERROR",
            "finished_at": time.time(),
            "error_class": type(exc).__name__,
        }
        if isinstance(exc, subprocess.CalledProcessError):
            failure["returncode"] = exc.returncode
        if isinstance(exc, subprocess.TimeoutExpired):
            failure["timeout_seconds"] = exc.timeout
        attempt.update(failure)
        if attempt["probes"] and attempt["probes"][-1]["decision"] == "PENDING":
            attempt["probes"][-1].update(failure)
        atomic(path, attempt)
        state["last_sample_error_attempt"] = path.name
        raise
    attempt.update(
        decision="CAPTURED", finished_at=time.time(), snapshot=value, blockers=value["stability_blockers"]
    )
    atomic(path, attempt)
    return value


def recover_sample(folder: Path, state: dict[str, Any]) -> None:
    name = state.get("active_sample_attempt")
    if name and Path(name).name == name and name.startswith("sample-attempt-"):
        path = folder / name
        if path.is_file() and not path.is_symlink():
            attempt = json.loads(path.read_text())
            if attempt.get("decision") == "PENDING":
                attempt.update(decision="INTERRUPTED", error_class="ObserverRestart", finished_at=time.time())
                for entry in attempt.get("probes", []):
                    if entry.get("decision") == "PENDING":
                        entry.update(
                            decision="INTERRUPTED",
                            error_class="ObserverRestart",
                            finished_at=attempt["finished_at"],
                        )
                atomic(path, attempt)
    if state["state"] == "OBSERVING":
        state["interrupted_samples"] = state.get("interrupted_samples", 0) + 1
        state["observer_restarts"] = state.get("observer_restarts", 0) + 1
    elif state["state"] == "WAITING_STABLE":
        state["stable_samples"] = 0
        state.pop("stable_since_ms", None)


def boundary_probe(
    folder: Path, state: dict[str, Any], expected: str, kind: str, manifest: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Retain the actual boundary decision, including rejected snapshots and failures."""
    if kind not in ("baseline", "final"):
        raise ValueError("Unknown boundary phase")
    counter = kind + "_attempts"
    state[counter] = state.get(counter, 0) + 1
    name = f"{kind}-attempt-{state[counter]:04d}.json"
    # The attempt file may have survived a crash before status.json was replaced.
    while (folder / name).exists() or (folder / name).is_symlink():
        state[counter] += 1
        name = f"{kind}-attempt-{state[counter]:04d}.json"
    attempt: dict[str, Any] = {
        "schema": "cryptowatcher.capacity-boundary-attempt.v1",
        "phase": kind.upper(),
        "expected_source": expected,
        "started_at": time.time(),
        "decision": "PENDING",
    }
    state.update(phase=kind.upper(), phase_started_at=attempt["started_at"], active_attempt=name)
    atomic(folder / name, attempt)
    atomic(folder / "status.json", state)
    try:
        value = probe(expected, deep=True)
        if manifest is not None:
            observe_host(value, manifest, deep=True)
    except PROBE_ERRORS as exc:
        attempt.update(decision="ERROR", error_class=type(exc).__name__, finished_at=time.time())
        if isinstance(exc, subprocess.CalledProcessError):
            attempt["returncode"] = exc.returncode
        atomic(folder / name, attempt)
        state.update(last_error_phase=kind.upper(), last_error_attempt=name)
        raise
    blockers = value["stability_blockers"]
    decision = "REJECTED" if kind == "baseline" and blockers else "CAPTURED"
    attempt.update(decision=decision, snapshot=value, blockers=blockers, finished_at=time.time())
    atomic(folder / name, attempt)
    state.update(
        last_blockers=blockers,
        **{
            "last_" + kind + "_attempt": {
                "file": name,
                "decision": decision,
                "at_ms": value["at_ms"],
                "blockers": blockers,
            }
        },
    )
    if decision == "REJECTED":
        state["last_baseline_rejection"] = dict(state["last_baseline_attempt"])
    return value


def recover_boundary(folder: Path, state: dict[str, Any]) -> None:
    """A process restart must not strand a persisted in-flight boundary phase."""
    if state["state"] not in ("READY_FOR_BASELINE", "READY_FOR_FINAL"):
        return
    name = state.get("active_attempt")
    if name and Path(name).name == name and name.startswith(("baseline-attempt-", "final-attempt-")):
        path = folder / name
        if path.is_file() and not path.is_symlink():
            attempt = json.loads(path.read_text())
            if attempt.get("decision") == "PENDING":
                attempt.update(decision="INTERRUPTED", error_class="ObserverRestart", finished_at=time.time())
                atomic(path, attempt)
    if state["state"] == "READY_FOR_BASELINE":
        state.update(state="WAITING_STABLE", stable_samples=0)
        state.pop("stable_since_ms", None)
    else:
        state.update(state="OBSERVING", interrupted_samples=state.get("interrupted_samples", 0) + 1)
    state.update(phase="RESUMED", last_error_phase="BOUNDARY_RESTART")
    atomic(folder / "status.json", state)


def baseline_boundary(
    folder: Path, state: dict[str, Any], expected: str, manifest: dict[str, Any] | None = None
) -> None:
    baseline = boundary_probe(folder, state, expected, "baseline", manifest)
    if baseline["stability_blockers"]:
        state.update(state="WAITING_STABLE", stable_samples=0)
        state.pop("stable_since_ms", None)
    else:
        atomic(folder / "baseline.json", baseline)
        state.update(
            state="OBSERVING",
            baseline_ms=baseline["at_ms"],
            final_not_before_ms=((baseline["at_ms"] + MINUTE_MS - 1) // MINUTE_MS) * MINUTE_MS
            + DAY_MS
            + MINUTE_MS,
            interrupted_samples=0,
            baseline_instance=baseline.get("runtime_instance"),
            baseline_generation=baseline.get("history_generation"),
            baseline_configuration=baseline.get("configuration_revision"),
            baseline_neighbors=baseline.get("host_storage", {}).get("neighbors", {}),
            resource_extrema=resource_extrema({}, baseline),
        )


def advance(state: dict[str, Any], value: dict[str, Any], now: float) -> dict[str, Any]:
    result = dict(state)
    blockers = value["stability_blockers"]
    previous = result.get("last_sample_ms")
    if previous is not None and not 0 < value["at_ms"] - previous <= MAX_SAMPLE_GAP_MS:
        blockers = [*blockers, "OBSERVATION_SAMPLE_GAP_OR_CLOCK"]
    result.update(last_sample_ms=value["at_ms"], last_blockers=blockers)
    if "BOOTSTRAP_PENDING_STREAMS" not in blockers and "INGESTION_STALE" not in blockers:
        result.setdefault("bootstrap_completion_observed_ms", value["at_ms"])
    if "REPACK" not in blockers:
        result.setdefault("repack_completion_observed_ms", value["at_ms"])
    if result["state"] == "WAITING_STABLE":
        if value.get("baseline_settling_attempts"):
            result["stable_samples"] = 0
            result.pop("stable_since_ms", None)
        result["stable_samples"] = 0 if blockers else result.get("stable_samples", 0) + 1
        if blockers:
            result.pop("stable_since_ms", None)
        else:
            result.setdefault("stable_since_ms", value["at_ms"])
            violation = max(
                (p.get("last_slo_violation_ms", 0) for p in value.get("analytics_progress", {}).values()),
                default=0,
            )
            if violation > result["stable_since_ms"]:
                result["stable_samples"] = 1
                result["stable_since_ms"] = value["at_ms"]
        if now - result["created_at"] > 12 * 3600:
            result["state"] = "WAIT_LIMIT_REACHED"
        elif result["stable_samples"] >= 2:
            start = result["stable_since_ms"]
            duration_ms = result.get("settling_seconds", 1800) * 1000
            if "priority_ack_window" in value:
                # Every minute admitted during the settling interval gets the full ACK allowance.
                start = ((start + MINUTE_MS - 1) // MINUTE_MS) * MINUTE_MS
                duration_ms += MINUTE_MS
            if value["at_ms"] >= start + duration_ms:
                result["state"] = "READY_FOR_BASELINE"
    elif result["state"] == "OBSERVING":
        extrema = resource_extrema(result.get("resource_extrema", {}), value)
        if extrema:
            result["resource_extrema"] = extrema
        for field, source in (
            ("baseline_instance", "runtime_instance"),
            ("baseline_generation", "history_generation"),
            ("baseline_configuration", "configuration_revision"),
        ):
            if field in result and result[field] != value.get(source):
                blockers = [*blockers, source.upper() + "_CHANGED"]
        violation = max(
            (p.get("last_slo_violation_ms", 0) for p in value.get("analytics_progress", {}).values()),
            default=0,
        )
        if violation > max(result["baseline_ms"], result.get("last_seen_slo_violation_ms", 0)):
            blockers = [*blockers, "ANALYTICS_SLO_VIOLATION"]
            result["last_seen_slo_violation_ms"] = violation
        peers = result.get("baseline_neighbors", {})
        if peers:
            peer_state = storage_inventory.neighbor_interval(
                peers, value.get("host_storage", {}).get("neighbors", {})
            )
            if peer_state["state"] != "MEASURED":
                blockers = [*blockers, "NEIGHBOR_RESOURCE_EVIDENCE_INVALID_OR_OOM"]
        result["last_blockers"] = blockers
        if blockers:
            result["interrupted_samples"] = result.get("interrupted_samples", 0) + 1
        if now * 1000 >= result.get("final_not_before_ms", result["baseline_ms"] + DAY_MS):
            result["state"] = "READY_FOR_FINAL"
    return result


def comparison(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    command = (
        "import json,sys;from cryptowatcher.capacity import interval;"
        "v=json.load(sys.stdin);print(json.dumps(interval(v['before'],v['after'])))"
    )
    result = subprocess.run(
        DOCKER + ["exec", "-i", "crypto-watcher", "python", "-B", "-c", command],
        input=json.dumps({"before": before, "after": after}),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return json.loads(result.stdout)


def summarize(
    summary: dict[str, Any], before: dict[str, Any], after: dict[str, Any], state: dict[str, Any]
) -> dict[str, Any]:
    """Classify complete evidence without equating report completion to acceptance."""
    summary = dict(summary)
    summary["interrupted_samples"] = state.get("interrupted_samples", 0)
    summary["sampled_resource_extrema"] = resource_extrema(state.get("resource_extrema", {}), after)
    resource_delta = summary.get("runtime_resource_delta", {})
    if resource_delta.get("state") != "MEASURED" or resource_delta.get("memory_oom_kills", 0):
        summary["state"] = "PARTIAL_OR_UNSTABLE"
        summary["daily_extrapolation_bytes"] = None
    if summary["interrupted_samples"]:
        summary["state"] = "OBSERVED_24H_WITH_INTERRUPTION"
        summary["daily_extrapolation_bytes"] = None
    acceptance = []
    if summary.get("priority_ack_window", {}).get("state") != "PASS":
        acceptance.append("PRIORITY_ACK_WINDOW_UNPROVEN_OR_FAILED")
    if summary["state"] != "OBSERVED_24H":
        acceptance.append("CLEAN_24H_OBSERVATION_UNPROVEN")
    inventory = after.get("storage_inventory", {})
    summary["storage_peak"] = after.get("storage_peak", {})
    summary["neighbor_interval"] = storage_inventory.neighbor_interval(
        before.get("host_storage", {}).get("neighbors", {}),
        after.get("host_storage", {}).get("neighbors", {}),
    )
    if inventory.get("state") != "MEASURED" or before.get("storage_inventory", {}).get("state") != "MEASURED":
        acceptance.append("PHYSICAL_INVENTORY_UNPROVEN")
    else:
        summary["host_inventory_delta"] = storage_inventory.interval(before["storage_inventory"], inventory)
        if summary["host_inventory_delta"]["state"] != "MEASURED":
            acceptance.append("HOST_STORAGE_VOLUME_IDENTITY_CHANGED")
    if summary["storage_peak"].get("state") != "FITS":
        acceptance.append("MAINTENANCE_DEPLOY_ROLLBACK_RESTORE_PEAK_UNPROVEN_OR_INSUFFICIENT")
    growth = summary.get("net_growth_after_cleanup", {})
    if summary["state"] != "OBSERVED_24H":
        growth = summary["net_growth_after_cleanup"] = {"state": "UNMEASURED"}
    projected = growth.get("projected_working_bytes_at_configured_retention")
    if growth.get("state") != "MEASURED" or type(projected) not in (float, int):
        acceptance.append("NET_GROWTH_OR_RETENTION_FORECAST_UNPROVEN")
    elif not 0 < projected <= after.get("storage", {}).get("budget_bytes", 0):
        acceptance.append("RETENTION_FORECAST_OUTSIDE_WORKING_BUDGET")
    if summary["neighbor_interval"]["state"] != "MEASURED":
        acceptance.append("NEIGHBOR_RESOURCE_EVIDENCE_INVALID_OR_OOM")
    summary["acceptance"] = {
        "state": "FAIL" if acceptance else "OPERATOR_REVIEW_REQUIRED",
        "reasons": acceptance,
    }
    summary["capacity_verdict"] = (
        "UNPROVEN; review actual service health, procedure rehearsal, and population assumptions"
    )
    return summary


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--expected-source", required=True)
    parser.add_argument("--inventory-manifest", type=Path, required=True)
    parser.add_argument("--inventory-sha256", required=True)
    args = parser.parse_args()
    if os.geteuid() != 0 or socket.gethostname() != "vmi3224957":
        raise ValueError("Wrong host/account")
    expected = args.expected_source
    if len(expected) != 40 or any(c not in "0123456789abcdef" for c in expected):
        raise ValueError("Invalid expected source")
    root = Path("/opt/crypto_watcher/observations")
    folder = args.directory
    if folder.parent != root or not folder.name.startswith("capacity-"):
        raise ValueError("Wrong observation scope")
    if any(p.is_symlink() for p in (folder, *folder.parents)):
        raise ValueError("Symlink observation target")
    manifest_path = args.inventory_manifest
    if manifest_path.resolve(strict=True) != manifest_path:
        raise ValueError("Inventory manifest requires a resolved absolute path")
    metadata = manifest_path.stat()
    if metadata.st_uid != 0 or not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
        raise ValueError("Inventory manifest must be private and root-owned")
    with manifest_path.open("rb") as handle:
        manifest_bytes = handle.read(128 * 1024 + 1)
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    if manifest_sha != args.inventory_sha256:
        raise ValueError("Inventory manifest hash mismatch")
    manifest = storage_inventory.load(manifest_bytes)
    if manifest["database"] != "/opt/crypto_watcher/data/sqlite/cryptowatcher.sqlite3":
        raise ValueError("Wrong inventory database scope")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.chmod(0o700)
    record = folder / "status.json"
    if record.exists():
        state = json.loads(record.read_text(encoding="utf-8"))
        if (
            state.get("schema") != SCHEMA
            or state.get("expected_source") != expected
            or state.get("inventory_sha256") != manifest_sha
        ):
            raise ValueError("Conflicting existing observation")
        recover_sample(folder, state)
    else:
        state = {
            "schema": SCHEMA,
            "expected_source": expected,
            "inventory_sha256": manifest_sha,
            "state": "WAITING_STABLE",
            "created_at": time.time(),
            "samples": 0,
        }
        atomic(record, state)
    recover_boundary(folder, state)
    while state["state"] in ("WAITING_STABLE", "OBSERVING"):
        try:
            state.update(phase="SAMPLE", phase_started_at=time.time())
            atomic(record, state)
            sample = sample_probe(folder, state, expected, manifest)
            state = advance(state, sample, time.time())
            sample["stability_blockers"] = state["last_blockers"]
            state["last_sample_blockers"] = sample["stability_blockers"]
            state["samples"] += 1
            # Each sample keeps counters/files and lifecycle evidence. No raw events or credentials.
            atomic(folder / f"sample-{state['samples']:04d}.json", sample)
            if state["state"] == "READY_FOR_BASELINE":
                baseline_boundary(folder, state, expected, manifest)
            elif state["state"] == "READY_FOR_FINAL":
                after = boundary_probe(folder, state, expected, "final", manifest)
                before = json.loads((folder / "baseline.json").read_text(encoding="utf-8"))
                atomic(folder / "final.json", after)
                summary = summarize(comparison(before, after), before, after, state)
                atomic(folder / "result.json", summary)
                state.update(
                    state="COMPLETE",
                    result_state=summary["state"],
                    acceptance_state=summary["acceptance"]["state"],
                    acceptance_reasons=summary["acceptance"]["reasons"],
                    finished_at=time.time(),
                )
            state["consecutive_probe_failures"] = 0
        except PROBE_ERRORS as exc:
            state["last_error_phase"] = state.get("phase", "SAMPLE")
            if state["state"] == "READY_FOR_BASELINE":
                state["state"] = "WAITING_STABLE"
            elif state["state"] == "READY_FOR_FINAL":
                state["state"] = "OBSERVING"
            state["consecutive_probe_failures"] = state.get("consecutive_probe_failures", 0) + 1
            if state["state"] == "WAITING_STABLE":
                state["stable_samples"] = 0
                state.pop("stable_since_ms", None)
            elif state["state"] == "OBSERVING":
                state["interrupted_samples"] = state.get("interrupted_samples", 0) + 1
            state["last_error_class"] = type(exc).__name__
            if isinstance(exc, ValueError) or state["consecutive_probe_failures"] >= 3:
                state.update(state="FAILED", finished_at=time.time())
        state.update(phase="WAIT" if state["state"] in ("WAITING_STABLE", "OBSERVING") else "TERMINAL")
        atomic(record, state)
        if state["state"] not in ("WAITING_STABLE", "OBSERVING"):
            break
        time.sleep(CADENCE_SECONDS)
    print(json.dumps(state, sort_keys=True))
    return 0 if state.get("acceptance_state") == "OPERATOR_REVIEW_REQUIRED" else 2


if __name__ == "__main__":
    raise SystemExit(main())
