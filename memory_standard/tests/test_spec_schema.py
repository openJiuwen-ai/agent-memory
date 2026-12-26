from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

from memory_protocol.specification.examples_library import example_specs
from memory_protocol.specification.package import build_package, verify_package
from memory_protocol.specification.schema_library import all_schemas
from memory_protocol.specification.schema_validation import (
    SchemaBundle,
    validate_document,
)

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "memory_protocol" / "assets" / "specification" / "2026-12-25"
STANDARD = ROOT / "docs" / "standard"


def _example(identifier: str) -> dict:
    return next(item for item in example_specs() if item["id"] == identifier)


def test_schema_bundle_is_draft_2020_12_and_valid() -> None:
    schemas = all_schemas()
    assert {
        "memory-object",
        "tombstone",
        "initialize-request",
        "initialize-response",
        "write-request",
        "write-response",
        "recall-request",
        "recall-response",
        "forget-request",
        "forget-response",
        "rpc-error",
        "platform-profile",
        "implementation-declaration",
        "report",
        "export-manifest",
        "sync-record",
    } <= set(schemas)
    assert all(
        schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        for schema in schemas.values()
    )
    bundle = SchemaBundle(schemas)
    assert bundle.check_schemas() == []


def test_mixed_write_batch_remains_valid_and_reports_item_pointers() -> None:
    example = _example("write-request-mixed-batch")
    result = validate_document("write-request", example["document"])
    assert result.valid is True
    assert result.errors == []
    assert {item.details["pointer"] for item in result.item_errors} == {
        "/params/items/1/content",
        "/params/items/1/bogus",
    }


def test_initialize_sync_max_seconds_uses_capability_context() -> None:
    response = _example("initialize-response-valid")["document"]
    assert validate_document("initialize-response", response).valid
    without_sync = validate_document(
        "initialize-response", response, capabilities=["sync"]
    )
    assert not without_sync.valid
    assert [item.details["pointer"] for item in without_sync.errors] == [
        "/result/sync_max_seconds"
    ]

    with_sync = copy.deepcopy(response)
    with_sync["result"]["sync_max_seconds"] = 300
    assert validate_document(
        "initialize-response", with_sync, capabilities=["sync"]
    ).valid
    unexpected = validate_document("initialize-response", with_sync)
    assert not unexpected.valid
    assert unexpected.errors[0].details["pointer"] == "/result/sync_max_seconds"


def test_invalid_schema_diagnostic_points_at_field() -> None:
    document = _example("memory-object-unknown-field")["document"]
    result = validate_document("memory-object", document)
    assert not result.valid
    assert result.errors[0].details["pointer"] == "/bogus"
    missing = _example("memory-object-missing-content")["document"]
    missing_result = validate_document("memory-object", missing)
    assert missing_result.errors[0].details["pointer"] == "/content"


def test_report_failure_and_partial_report_cannot_pass() -> None:
    for identifier, pointer in [
        ("report-partial-cannot-pass", "/status"),
        ("report-failure-cannot-pass", "/status"),
        ("report-valid-partial", None),
    ]:
        result = validate_document("report", _example(identifier)["document"])
        assert result.valid == (pointer is None)
        if pointer:
            assert pointer in {item.details["pointer"] for item in result.errors}


def test_package_examples_and_manifest_are_verifiable_and_tamper_detected(tmp_path: Path) -> None:
    copied = tmp_path / "package"
    shutil.copytree(PACKAGE, copied)
    result = verify_package(copied)
    assert result["ok"] is True, result["errors"]
    assert result["examples"]["checked"] == len(example_specs())

    target = copied / "schemas" / "memory-object.schema.json"
    target.write_text(target.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    tampered = verify_package(copied)
    assert tampered["ok"] is False
    assert any("SHA-256" in item["reason"] for item in tampered["errors"])


def test_package_build_is_deterministic(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first_result = build_package(STANDARD, first)
    second_result = build_package(STANDARD, second)
    assert first_result["manifest_sha256"] == second_result["manifest_sha256"]
    assert (first / "manifest.json").read_bytes() == (second / "manifest.json").read_bytes()
    assert first_result["protocol_version"] == "2026-12-25"
    assert verify_package(first)["ok"] is True


def test_invalid_example_manifest_requires_declared_pointer(tmp_path: Path) -> None:
    copied = tmp_path / "package"
    shutil.copytree(PACKAGE, copied)
    manifest_path = copied / "examples" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    invalid = next(
        item for item in manifest["examples"] if item["id"] == "memory-object-unknown-field"
    )
    invalid["expected_pointers"] = ["/not-the-error"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    result = verify_package(copied, check_examples=True)
    assert result["ok"] is False
    assert any("JSON Pointer" in item["reason"] for item in result["errors"])
