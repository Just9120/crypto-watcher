"""Verify native build receipt coverage independently of the local compiler."""

import hashlib
import json
import sys
from pathlib import Path

import pytest

from scripts import build_native

ARTIFACTS = {
    "artifact_sha256": "history.so",
    "compressed_vfs_sha256": "compressed_vfs.so",
    "numeric_frame_sha256": "numeric_frame.so",
    "source_guard_sha256": "source_guard.so",
    "frozen_codec_sha256": "frozen_codec.so",
    "packet_io_sha256": "packet_io.so",
}


def stub_compiler(tmp_path, monkeypatch, missing=None):
    output = tmp_path / "native outputs" / ARTIFACTS["artifact_sha256"]
    monkeypatch.setattr(sys, "argv", ["build_native.py", "--output", str(output), "--compiler", "fake-gcc"])

    def compile_output(argv, *, check):
        assert check
        if argv[0] == "bash":
            path = Path(argv[2])
            assert argv[3] == "fake-gcc"
        else:
            assert argv[0] == "fake-gcc"
            path = Path(argv[argv.index("-o") + 1])
        if path.name != missing:
            path.write_bytes(path.name.encode("utf-8"))

    monkeypatch.setattr(build_native.subprocess, "run", compile_output)
    return output.parent


def test_native_build_receipt_has_exact_sha256_of_each_built_file(tmp_path, monkeypatch, capsys):
    directory = stub_compiler(tmp_path, monkeypatch)

    build_native.main()

    result = json.loads(capsys.readouterr().out)
    assert result.pop("native_build") == "PASS"
    assert result.pop("upstream")
    assert result == {
        field: hashlib.sha256((directory / filename).read_bytes()).hexdigest()
        for field, filename in ARTIFACTS.items()
    }


def test_missing_vfs_output_does_not_issue_pass_receipt(tmp_path, monkeypatch, capsys):
    stub_compiler(tmp_path, monkeypatch, missing="compressed_vfs.so")

    with pytest.raises(FileNotFoundError, match=r"compressed_vfs\.so"):
        build_native.main()

    assert capsys.readouterr().out == ""
