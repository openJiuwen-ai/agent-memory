from __future__ import annotations

import copy
import json
from pathlib import Path

from memory_protocol.conformance.report import build_report
from memory_protocol.ecosystem.validator import (
    precheck,
    sha256_json,
    validate_access,
    write_ecosystem_report,
)
from memory_protocol.specification.examples_library import example_specs
from memory_protocol.specification.schema_validation import validate_document


def _examples() -> tuple[dict, dict]:
    by_id = {item["id"]: item["document"] for item in example_specs()}
    return (
        copy.deepcopy(by_id["platform-profile-valid"]),
        copy.deepcopy(by_id["implementation-declaration-valid"]),
    )


PACKAGE_DIGEST = "a" * 64


def _report(declaration: dict) -> dict:
    target = {
        "implementation_id": declaration["implementation_id"],
        "implementation_version": declaration["implementation_version"],
        "role": declaration["role"],
        "binding": declaration["binding"],
        "operations": declaration["operations"],
        "capabilities": declaration["capabilities"],
    }
    rows = [
        {
            "case_id": "T-PR-01-1",
            "clause": "PR-01",
            "obligation": "pr-01",
            "status": "pass",
            "expected": "all",
            "actual": "all",
            "evidence": ["host.json"],
            "reason": "示例合规报告；仅用于验证生态接入比较器。",
        }
    ]
    return build_report(
        kind="implementation",
        protocol_version="2026-12-25",
        run_id="impl-example",
        digests={
            "spec": PACKAGE_DIGEST,
            "vectors": "b" * 64,
            "implementation": sha256_json(declaration),
        },
        target=target,
        environment={"id": "example", "config_ref": "config.json"},
        selection="full",
        results=rows,
        expected_case_ids={"T-PR-01-1"},
        extra={
            "profile_id": declaration["profile_id"],
            "profile_version": declaration["profile_version"],
        },
    )


def _peer() -> dict:
    return {
        "profile_id": "example-reader",
        "profile_version": "1",
        "implementation_id": "example-app",
        "implementation_version": "1.0",
        "binding": "https",
        "protocol_version": "2026-12-25",
        "peer": {
            "id": "platform-baseline-peer",
            "version": "1",
            "independent": True,
            "independence_basis": "独立平台对端，不复用被测实现的 SDK 或判定逻辑",
        },
        "environment": {
            "isolated_test_account": True,
            "test_account": "synthetic-account",
        },
        "checks": [
            {"id": check_id, "status": "pass", "evidence": f"evidence/{check_id}.json"}
            for check_id in [
                "registration",
                "addressing",
                "identity",
                "handshake",
                "invalid_session_recovery",
                "read-before-authorization",
                "read-after-authorization",
                "read-after-revocation",
            ]
        ],
    }


def test_example_pair_passes_precheck_but_needs_peer_and_report() -> None:
    profile, declaration = _examples()
    result = precheck(profile, declaration)
    assert result["status"] == "pass"
    assert result["precheck_only"] is True
    assert result["selected_protocol_version"] == "2026-12-25"
    access = validate_access(profile, declaration)
    assert access["status"] == "unverified"
    assert access["precheck"]["status"] == "pass"
    assert "implementation_report" in access["missing_evidence"]
    assert "platform_peer_evidence" in access["missing_evidence"]


def test_additional_write_requirement_fails_access_not_implementation(tmp_path: Path) -> None:
    profile, declaration = _examples()
    profile["required_operations"].append("memory/write")
    result = validate_access(profile, declaration)
    assert result["status"] == "fail"
    assert result["precheck"]["status"] == "fail"
    assert result["report"]["implementation_violation"] is False
    assert "memory/write" in result["reason"]
    # A read-only implementation's own compliance conclusion is not rewritten.
    assert declaration["operations"] == ["memory/initialize", "memory/recall"]


def test_complete_report_and_independent_peer_evidence_can_pass(tmp_path: Path) -> None:
    profile, declaration = _examples()
    report = _report(declaration)
    peer = _peer()
    result = validate_access(
        profile,
        declaration,
        report=report,
        peer_evidence=peer,
        package_digest=PACKAGE_DIGEST,
    )
    assert result["status"] == "pass", json.dumps(result["report"]["blockers"], ensure_ascii=False)
    assert result["precheck"]["status"] == "pass"
    assert result["report"]["kind"] == "ecosystem"
    assert result["report"]["profile_id"] == "example-reader"
    assert result["report"]["input_reports"][0]["sha256"]
    assert validate_document("report", result["report"]).valid
    paths = write_ecosystem_report(result, tmp_path)
    assert set(paths) == {"json", "markdown", "junit"}
    assert (tmp_path / "ecosystem-evidence.json").is_file()

    # No peer evidence must not inherit a pass from a passing implementation report.
    without_peer = validate_access(
        profile, declaration, report=report, package_digest=PACKAGE_DIGEST
    )
    assert without_peer["status"] == "unverified"
    assert "platform_peer_evidence" in without_peer["missing_evidence"]


def test_report_for_stale_target_is_unverified_not_failed() -> None:
    profile, declaration = _examples()
    report = _report(declaration)
    report["target"]["implementation_version"] = "0.9"
    result = validate_access(
        profile,
        declaration,
        report=report,
        peer_evidence=_peer(),
        package_digest=PACKAGE_DIGEST,
    )
    assert result["status"] == "unverified"
    assert "report_matches_target" in result["missing_evidence"]
    assert result["report"]["implementation_violation"] is False


def test_exchange_config_version_mismatch_fails_only_access() -> None:
    profile, declaration = _examples()
    profile["required_capabilities"] = ["sync"]
    profile["exchange_configs"] = {
        "sync": {"id": "example-sync", "version": "1", "url": "https://example.org/v1/sync"}
    }
    declaration["capabilities"] = ["sync"]
    declaration["exchange_configs"] = {
        "sync": {"id": "example-sync", "version": "2", "url": "https://example.org/v1/sync"}
    }
    result = precheck(profile, declaration)
    assert result["status"] == "fail"
    assert any(
        item["id"] == "exchange-config:sync" and item["status"] == "fail"
        for item in result["checks"]
    )
    assert result["attribution"] == "ecosystem_access"


def test_missing_platform_mapping_is_platform_problem_not_implementation_violation() -> None:
    profile, declaration = _examples()
    del profile["binding_spec"]
    result = validate_access(
        profile,
        declaration,
        report=_report(declaration),
        peer_evidence=_peer(),
        package_digest=PACKAGE_DIGEST,
    )
    assert result["status"] == "fail"
    assert any(
        item["domain"] == "platform_profile" for item in result["blockers"]
    )
    assert result["report"]["implementation_violation"] is False


def test_exchange_config_without_declared_capability_is_rejected() -> None:
    profile, declaration = _examples()
    sync_config = copy.deepcopy(
        next(
            item["document"]
            for item in example_specs()
            if item["id"] == "sync-exchange-config-valid"
        )
    )
    declaration["capabilities"] = []
    declaration["exchange_configs"] = {"sync": sync_config}
    result = precheck(profile, declaration)
    assert result["status"] == "fail"
    assert any(
        item["status"] == "fail"
        for item in result["checks"]
    )
