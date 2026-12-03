from __future__ import annotations

import json
from pathlib import Path

from memory_protocol.cli import main

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "memory_protocol" / "assets" / "specification" / "2026-12-25"
STANDARD = ROOT / "docs" / "standard"


def test_cli_verify_package_and_conformance_run_core(tmp_path, capsys) -> None:
    assert main(["spec", "verify-package", "--package", str(PACKAGE), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert (
        main(
            [
                "conformance",
                "run-core",
                "--output",
                str(tmp_path / "core"),
                "--run-id",
                "cli-test",
                "--json",
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "pass"
    assert result["report_status"] == "unverified"
    assert (tmp_path / "core" / "core-scenario-report.json").is_file()


def test_cli_stable_build_requires_release_evidence(tmp_path, capsys) -> None:
    assert (
        main(
            [
                "spec",
                "build",
                "--source",
                str(STANDARD),
                "--output",
                str(tmp_path / "stable"),
                "--status",
                "stable",
            ]
        )
        == 3
    )
    assert "未验证" in capsys.readouterr().err


def test_cli_sync_and_inspector_replay_and_export(tmp_path, capsys) -> None:
    assert (
        main(
            [
                "conformance",
                "run-sync",
                "--output",
                str(tmp_path / "sync"),
                "--json",
            ]
        )
        == 0
    )
    sync = json.loads(capsys.readouterr().out)
    assert sync["case_id"] == "T-BH-11-1"
    assert sync["status"] == "pass"
    assert (
        main(
            [
                "inspector",
                "replay",
                "--output",
                str(tmp_path / "inspector"),
                "--json",
            ]
        )
        == 0
    )
    replay = json.loads(capsys.readouterr().out)
    assert replay["status"] == "pass"
    assert (tmp_path / "inspector" / "inspector-bundle.json").is_file()
    assert (
        main(
            [
                "inspector",
                "export",
                "--output",
                str(tmp_path / "core.json"),
                "--json",
            ]
        )
        == 0
    )
    vector = json.loads((tmp_path / "core.json").read_text(encoding="utf-8"))
    assert vector["id"] == "core-shared-2026-12-25"


def test_cli_ecosystem_precheck_and_unverified_validation(tmp_path, capsys) -> None:
    profile = PACKAGE / "examples" / "valid" / "platform-profile-valid.json"
    declaration = (
        PACKAGE / "examples" / "valid" / "implementation-declaration-valid.json"
    )
    assert (
        main(
            [
                "ecosystem",
                "precheck",
                "--profile",
                str(profile),
                "--implementation",
                str(declaration),
                "--json",
            ]
        )
        == 0
    )
    precheck = json.loads(capsys.readouterr().out)
    assert precheck["status"] == "pass"
    assert precheck["precheck_only"] is True
    assert (
        main(
            [
                "ecosystem",
                "validate",
                "--profile",
                str(profile),
                "--implementation",
                str(declaration),
                "--package",
                str(PACKAGE),
                "--output",
                str(tmp_path / "ecosystem"),
                "--json",
            ]
        )
        == 3
    )
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "unverified"
    assert result["report"]["kind"] == "ecosystem"
    assert (tmp_path / "ecosystem" / "ecosystem-report.json").is_file()
