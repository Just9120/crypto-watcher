"""Full no-CD entrypoint safety and actual result accounting, without heavy runs."""

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from scripts import full_validation as full
from scripts.impact import code_required, deploy_required

SHA = "a" * 40


def test_regression_profile_changes_require_ci_and_preserve_production_gates():
    profile = [
        "README.md",
        ".github/workflows/ci.yml",
        ".github/workflows/tiered-radar-validation.yml",
        "tests/test_delivery.py",
        ".github/workflows/full-regression.yml",
        "tests/test_full_validation.py",
        "scripts/impact.py",
    ]
    assert code_required(profile)
    assert not deploy_required(profile)
    assert deploy_required([])
    for path in (
        "cryptowatcher/bot.py",
        ".github/workflows/release.yml",
        "scripts/deploy_receiver.py",
        "unknown",
    ):
        assert deploy_required([*profile, path])


def ready(tmp_path, monkeypatch):
    monkeypatch.setattr(full, "ROOT", tmp_path)
    monkeypatch.setattr(full.sys, "platform", "linux")
    monkeypatch.setattr(full.sys, "version_info", (3, 11))
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(full.shutil, "which", lambda tool: "/local/" + tool)
    monkeypatch.setattr(full, "git", lambda *args: "" if args[0] == "status" else SHA)
    monkeypatch.setattr(
        full.subprocess, "check_output", Mock(side_effect=["unix:///var/run/docker.sock", "linux"])
    )
    return tmp_path / ".cache-g1/full-proof"


@pytest.mark.parametrize("failure", ["sha", "head", "main", "dirty", "platform", "remote", "remote_context"])
def test_full_profile_rejects_unqualified_source_platform_and_remote_docker_without_writes(
    tmp_path, monkeypatch, failure
):
    directory = ready(tmp_path, monkeypatch)
    revision = SHA
    if failure == "sha":
        revision = "main"
    if failure == "head":
        monkeypatch.setattr(full, "git", lambda *a: "b" * 40)
    if failure == "main":
        monkeypatch.setattr(full, "git", lambda *a: "b" * 40 if a[-1] == "refs/remotes/origin/main" else SHA)
    if failure == "dirty":
        monkeypatch.setattr(full, "git", lambda *a: " M tracked.py" if a[0] == "status" else SHA)
    if failure == "platform":
        monkeypatch.setattr(full.sys, "platform", "win32")
    if failure == "remote":
        monkeypatch.setenv("DOCKER_HOST", "ssh://shared-vps")
    if failure == "remote_context":
        monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
        monkeypatch.setenv("DOCKER_CONTEXT", "remote")
        monkeypatch.setattr(full.subprocess, "check_output", Mock(return_value="ssh://shared-vps"))
    with pytest.raises(ValueError):
        full.preflight(revision, directory)
    assert not directory.exists()


@pytest.mark.parametrize("existing", [False, True])
def test_full_profile_never_reuses_reports_or_writes_outside_owned_cache(tmp_path, monkeypatch, existing):
    ready(tmp_path, monkeypatch)
    directory = tmp_path / (".cache-g1/existing" if existing else "outside")
    if existing:
        directory.mkdir(parents=True)
        (directory / "preserved").write_text("unknown user data")
    with pytest.raises(ValueError, match="New report"):
        full.preflight(SHA, directory)
    if existing:
        assert (directory / "preserved").read_text() == "unknown user data"
    else:
        assert not directory.exists()


LOCAL_COMMANDS = {
    "native": [sys.executable, "scripts/build_native.py"],
    "quality": [sys.executable, "scripts/checks.py", "quality"],
    "tests": [sys.executable, "scripts/checks.py", "test"],
    "image_build": ["docker", "build"],
    "image_checks": [sys.executable, "scripts/image_checks.py"],
    "package_round_trip": [sys.executable, "scripts/package_release.py"],
    "storage_boundary": [sys.executable, "-m", "scripts.tiered_radar_probe", "--source-revision", SHA],
}


def assert_local_command(stage, command):
    expected = LOCAL_COMMANDS[stage]
    assert command[: len(expected)] == expected


def test_manual_workflow_has_no_delivery_schedule_or_credentials():
    root = Path(__file__).resolve().parents[1]
    text = (root / ".github/workflows/full-regression.yml").read_text()
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    assert workflow["name"] == "Full regression"
    assert set(workflow["on"]) == {"workflow_dispatch"}
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"expected_sha"}
    assert inputs["expected_sha"]["required"] == "true"
    assert workflow["jobs"]["full"]["env"]["EXPECTED_REVISION"] == "${{ inputs.expected_sha }}"
    assert set(workflow["jobs"]) == {"full"}
    assert "github.ref == 'refs/heads/main'" in workflow["jobs"]["full"]["if"]
    assert workflow["permissions"] == {"contents": "read"}
    assert "secrets." not in text and "environment:" not in text
    assert "schedule:" not in text and "release.yml" not in text
    assert 'assert revision == os.environ["GITHUB_SHA"]' in text
    assert "scripts/checks.py full" in text and '"$EXPECTED_REVISION"' in text


@pytest.mark.parametrize("report_name", ["fixture", "cw-audit-delivery", "push", "ssh"])
def test_full_inventory_has_only_local_commands(tmp_path, report_name):
    directory = tmp_path / report_name / ".cache-g1" / "reports"
    commands = full.commands(SHA, directory, f"cryptowatcher:{SHA}", "123")
    assert [name for name, _ in commands] == list(LOCAL_COMMANDS)
    assert [name for name, _ in commands] == [name for name, _ in full.INVENTORY]
    for name, command in commands:
        assert_local_command(name, command)


@pytest.mark.parametrize(
    ("stage", "command"),
    [
        ("package_round_trip", [sys.executable, "scripts/deliver_release.py"]),
        ("image_build", ["docker", "push", "example"]),
        ("tests", [sys.executable, "scripts/checks.py", "full"]),
        ("tests", ["git", "push"]),
        ("image_checks", ["ssh", "example"]),
    ],
)
def test_full_inventory_rejects_other_entrypoints(stage, command):
    with pytest.raises(AssertionError):
        assert_local_command(stage, command)


def test_specialized_radar_workflow_is_manual_and_isolated_from_delivery():
    root = Path(__file__).resolve().parents[1]
    text = (root / ".github/workflows/tiered-radar-validation.yml").read_text()
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    assert set(workflow["on"]) == {"workflow_dispatch"}
    assert set(workflow["on"]["workflow_dispatch"]["inputs"]) == {"revision"}
    assert workflow["permissions"] == {"contents": "read"}
    assert set(workflow["jobs"]) == {"tiered-radar"}
    assert "secrets." not in text and "environment:" not in text
    assert "Verify exact candidate before setup" in text
    assert "--network none" in text and "/probe.py" in text


@pytest.mark.parametrize("mode", ["native_failure", "missing_junit", "success_with_skip"])
def test_full_result_stops_on_failure_records_skips_and_only_removes_created_package_files(
    tmp_path, monkeypatch, mode
):
    directory = tmp_path / ".cache-g1/full-proof"
    monkeypatch.setattr(full, "ROOT", tmp_path)
    monkeypatch.setattr(full, "preflight", lambda *a: {"revision": SHA})
    monkeypatch.setattr(full, "git", lambda *a: "" if a[0] == "status" else SHA)
    monkeypatch.setattr(full.subprocess, "check_output", Mock(return_value=""))
    observed = []

    def run(command, **kwargs):
        observed.append(command)
        if "test" in command and mode == "success_with_skip":
            (directory / "pytest.xml").write_text(
                '<testsuites><testsuite><testcase name="works"/><testcase name="platform"><skipped message="explicit platform limitation"/></testcase></testsuite></testsuites>'
            )
        if "scripts/package_release.py" in command:
            package = directory / "package"
            package.mkdir()
            for name in ("image.tar.gz", "bundle.tar", "manifest.json"):
                (package / name).write_text("owned fixture")
        return subprocess.CompletedProcess(command, 7 if mode == "native_failure" else 0)

    monkeypatch.setattr(full.subprocess, "run", run)
    result = full.execute(SHA, directory)
    record = json.loads((directory / "result.json").read_text())
    if mode == "success_with_skip":
        assert result == 0 and record["state"] == "PASS"
        assert record["pytest"]["tests"] == 2 and len(record["pytest"]["skipped"]) == 1
        assert (directory / "package/manifest.json").exists()
        assert not (directory / "package/bundle.tar").exists()
        assert len(observed) == len(full.INVENTORY)
        commands = dict(zip((name for name, _ in full.INVENTORY), observed, strict=True))
        image = f"cryptowatcher:{SHA}"
        assert commands["image_build"][commands["image_build"].index("-t") + 1] == image
        assert commands["image_checks"][-2] == image
        assert commands["package_round_trip"][-2] == image
    else:
        assert result != 0 and record["state"] == "FAIL"
        assert len(observed) == (1 if mode == "native_failure" else 3)
        assert not (directory / "package").exists()


def test_full_profile_preserves_existing_release_tag(tmp_path, monkeypatch):
    directory = tmp_path / ".cache-g1/full-proof"
    monkeypatch.setattr(full, "preflight", lambda *a: {"revision": SHA})
    check_output = Mock(return_value="existing-image-id\n")
    monkeypatch.setattr(full.subprocess, "check_output", check_output)

    with pytest.raises(ValueError, match="image tag already exists"):
        full.execute(SHA, directory)

    check_output.assert_called_once_with(
        ["docker", "image", "ls", "--filter", f"reference=cryptowatcher:{SHA}", "--quiet"], text=True
    )
    assert not directory.exists()
