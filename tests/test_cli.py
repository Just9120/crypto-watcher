import json
import sys
import time

import pytest

from cryptowatcher.__main__ import main
from cryptowatcher.storage import IntegrityError


def cli(monkeypatch, infrastructure, *args):
    monkeypatch.setenv("OWNER_USER_ID", str(infrastructure.owner_id))
    monkeypatch.setenv("DATABASE_FILE", str(infrastructure.database))
    monkeypatch.setattr(sys, "argv", ["cryptowatcher", *args])
    return main()


def test_health_requires_recent_heartbeat_and_state_readback(monkeypatch, infrastructure, store, capsys):
    assert cli(monkeypatch, infrastructure, "health") == 1
    store.put_runtime("heartbeat", {"at": time.time(), "revision": "a" * 40})
    assert cli(monkeypatch, infrastructure, "health") == 0
    store.put_runtime("heartbeat", {"at": time.time() + 300})
    assert cli(monkeypatch, infrastructure, "health") == 1
    assert cli(monkeypatch, infrastructure, "state-check") == 0
    state = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert state["owner_id"] == infrastructure.owner_id
    assert state["configuration_revision"] == 1
    assert state["legacy_sha256"] is None
    assert len(state["settings_sha256"]) == 64


@pytest.mark.parametrize("revision", ["never-show-this-secret", "a" * 40])
def test_version_redacts_invalid_environment(monkeypatch, infrastructure, capsys, revision):
    monkeypatch.setenv("SOURCE_REVISION", revision)
    assert cli(monkeypatch, infrastructure, "--version") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["source_revision"] == (revision if len(revision) == 40 else "UNSET")


def test_missing_configuration_fail_closed_without_token_output(monkeypatch, infrastructure, capsys):
    monkeypatch.delenv("EXPECTED_BOT_ID", raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "never-show-this-secret")
    assert cli(monkeypatch, infrastructure, "check-config") == 2
    output = capsys.readouterr().err
    assert "never-show" not in output
    assert "Invalid TELEGRAM_BOT_TOKEN" in output


def test_personal_radar_diagnostics_and_storage(monkeypatch, infrastructure, store, capsys):
    store.put_runtime("analytics", {"state": "FAILED"})
    store.put_runtime("heartbeat", {"at": time.time(), "components_healthy": True})
    assert cli(monkeypatch, infrastructure, "health") == 0
    assert json.loads(capsys.readouterr().out)["live"]
    assert cli(monkeypatch, infrastructure, "diagnostics") == 0
    diagnostic = json.loads(capsys.readouterr().out)
    assert diagnostic["database"]["layout"] == "personal_radar"
    assert "analytics" not in diagnostic and "outcomes" not in diagnostic
    assert diagnostic["radar"]["telegram_pending"] == diagnostic["digest"]["pending"] == 0
    assert diagnostic["ingestion"]["diagnostic_age_seconds"] is None
    assert cli(monkeypatch, infrastructure, "storage") == 0
    storage = json.loads(capsys.readouterr().out)
    assert storage["working_bytes"] == sum(storage["files"].values())
    pages = storage["page_breakdown"]
    assert pages["state"] == "PASS"
    assert pages["tables"]["radar_signal_card"] > 0
    assert pages["total_index_bytes"] == sum(pages["indexes"].values()) > 0
    assert pages["total_table_bytes"] == sum(pages["tables"].values())
    assert pages["other_page_bytes"] >= 0
    assert pages["logical_database_bytes"] == sum(
        pages[field]
        for field in ("total_table_bytes", "total_index_bytes", "free_page_bytes", "other_page_bytes")
    )
    assert storage["files"]["database"] > 0 and "budget_bytes" not in storage
    store.put_runtime("heartbeat", {"at": time.time(), "components_healthy": False})
    assert cli(monkeypatch, infrastructure, "health") == 1


def test_storage_change_survives_restart_and_clock_reset(store, monkeypatch):
    from contextlib import closing

    from cryptowatcher import diagnostics
    from cryptowatcher.storage import Store

    stamp = [1_800_000_000_000]
    monkeypatch.setattr(diagnostics.time, "time_ns", lambda: stamp[0] * 1_000_000)
    assert diagnostics.storage_report(store)["change"] is None
    diagnostics.sample_storage(store)
    baseline = store.get_runtime(diagnostics.STORAGE_SAMPLES)[0]["occupied_page_bytes"]
    store.put_runtime("test-load", "x" * 120_000)
    stamp[0] += diagnostics.STORAGE_SAMPLE_MS
    diagnostics.sample_storage(store)
    with closing(Store(store.path, store.owner_id, readonly=True)) as reader:
        delta = diagnostics.storage_report(reader)["change"]
        assert delta["elapsed_ms"] == diagnostics.STORAGE_SAMPLE_MS
        assert delta["occupied_page_bytes"] > 0
        assert (
            delta["occupied_page_bytes"]
            == diagnostics.working_storage(reader)["occupied_page_bytes"] - baseline
        )
        assert delta["working_bytes"] == sum(delta["files"].values())
    stamp[0] -= 2 * diagnostics.STORAGE_SAMPLE_MS
    diagnostics.sample_storage(store)
    assert diagnostics.storage_report(store)["change"] is None
    assert len(store.get_runtime(diagnostics.STORAGE_SAMPLES)) == 1


def test_named_storage_inputs_count_rotation_and_hard_links_once(
    monkeypatch, infrastructure, store, tmp_path, capsys
):
    log = tmp_path / "bot.log"
    log.write_bytes(b"test logging")
    rotated = tmp_path / "also.log"
    try:
        rotated.hardlink_to(log)
    except PermissionError:
        # Restricted Windows sandboxes can still exercise repeated path inputs.
        rotated = log
    temporary = tmp_path / "restore.tmp"
    temporary.write_bytes(b"scratch")
    assert (
        cli(
            monkeypatch,
            infrastructure,
            "storage",
            "--log-file",
            str(log),
            "--temp-file",
            str(temporary),
            "--temp-file",
            str(rotated),
            "--temp-file",
            str(tmp_path / "expired.tmp"),
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)["file_inventory"]
    groups = report["groups"]
    assert groups["application_logs"]["bytes"] == len(b"test logging")
    assert groups["temporary"] == {"bytes": len(b"scratch"), "duplicates": 1, "missing": 1}
    assert report["observed_bytes"] == groups["sqlite"]["bytes"] + len(b"test loggingscratch")


@pytest.mark.parametrize(
    "name",
    [
        "export",
        "analytics",
        "context",
        "capacity",
        "enable-shared-storage",
        "shared-storage-status",
        "storage-indexes",
    ],
)
def test_research_commands_retired(monkeypatch, infrastructure, name):
    with pytest.raises(SystemExit) as rejected:
        cli(monkeypatch, infrastructure, name)
    assert rejected.value.code == 2


@pytest.mark.parametrize(
    ("code", "exit_status"),
    [
        ("TIME_BUDGET_EXCEEDED", 3),
        ("DATABASE_CORRUPT", 4),
        ("INTERRUPTED", 5),
        ("IO_ERROR", 6),
        ("DATABASE_ERROR", 7),
    ],
)
def test_integrity_failure_cli_has_safe_distinct_code(
    monkeypatch, infrastructure, store, capsys, code, exit_status
):
    def fail(*args, **kwargs):
        raise IntegrityError(code, "Safe integrity failure")

    monkeypatch.setattr("cryptowatcher.disk_validation.validated_disk", fail)
    assert cli(monkeypatch, infrastructure, "state-check") == exit_status
    assert json.loads(capsys.readouterr().err) == {
        "status": "blocked",
        "reason": "Safe integrity failure",
        "failure_code": code,
    }
