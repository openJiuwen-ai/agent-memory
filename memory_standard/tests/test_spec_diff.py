from __future__ import annotations

import json
from pathlib import Path

from memory_protocol.specification.diff import diff_packages
from memory_protocol.specification.package import (
    build_package,
    canonical_json,
    sha256_bytes,
    sha256_file,
    verify_package,
)

ROOT = Path(__file__).resolve().parents[1]
STANDARD = ROOT / "docs" / "standard"


def _update_manifest(package: Path, relative: str) -> None:
    manifest_path = package / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for entry in manifest["files"]:
        if entry["path"] == relative:
            entry["sha256"] = sha256_file(package / relative)
            entry["bytes"] = (package / relative).stat().st_size
    manifest_bytes = canonical_json(manifest)
    manifest_path.write_bytes(manifest_bytes)
    (package / "manifest.sha256").write_text(
        f"{sha256_bytes(manifest_bytes)}  manifest.json\n", encoding="utf-8"
    )


def _changed_common_schema(package: Path) -> None:
    path = package / "schemas" / "common.schema.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    schema["$defs"]["sensitivity"]["enum"].append("restricted")
    path.write_text(json.dumps(schema), encoding="utf-8")
    _update_manifest(package, "schemas/common.schema.json")


def test_identical_packages_have_no_directional_compatibility_delta(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    build_package(STANDARD, first)
    build_package(STANDARD, second)
    result = diff_packages(first, second)
    assert result["identical"] is True
    assert result["change_count"] == 0
    assert result["directions"]["old_client_new_host"]["status"] == "no_difference"
    assert result["directions"]["new_client_old_host"]["status"] == "no_difference"


def test_schema_enum_change_is_detected_and_requires_new_version(tmp_path: Path) -> None:
    old = tmp_path / "old"
    new = tmp_path / "new"
    build_package(STANDARD, old)
    build_package(STANDARD, new)
    _changed_common_schema(new)
    assert verify_package(new)["ok"] is True
    result = diff_packages(old, new)
    assert result["identical"] is False
    assert result["same_version_mutation"] is True
    assert result["requires_new_protocol_version"] is True
    assert any(item["kind"] == "enum_changed" for item in result["changes"])
    assert all(
        detail["blocking"] and detail["status"] == "requires_retest"
        for detail in result["directions"].values()
    )


def test_obligation_change_is_classified(tmp_path: Path) -> None:
    old = tmp_path / "old"
    new = tmp_path / "new"
    build_package(STANDARD, old)
    build_package(STANDARD, new)
    path = new / "obligations" / "obligations-2026-12-25.json"
    table = json.loads(path.read_text(encoding="utf-8"))
    table["obligations"][0]["criterion"] = "changed criterion"
    path.write_text(json.dumps(table), encoding="utf-8")
    _update_manifest(new, "obligations/obligations-2026-12-25.json")
    result = diff_packages(old, new)
    assert any(item["file"].startswith("obligations/") for item in result["changes"])
