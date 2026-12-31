from __future__ import annotations

import copy
from pathlib import Path

import pytest

from memory_protocol.common import UnverifiedError
from memory_protocol.specification.obligations import (
    build_obligation_table,
    coverage_report,
    load_obligation_table,
    supplemental_case_ids,
    validate_obligation_table,
)
from memory_protocol.specification.package import build_package, verify_package
from memory_protocol.specification.parser import parse_standard

ROOT = Path(__file__).resolve().parents[1]
STANDARD = ROOT / "docs" / "standard"
PACKAGE = ROOT / "memory_protocol" / "assets" / "specification" / "2026-12-25"


def test_obligation_table_covers_all_clauses_and_curated_splits() -> None:
    index = parse_standard(STANDARD)
    table = build_obligation_table(index, "2026-12-25")
    obligations = table["obligations"]
    by_id = {item["obligation"]: item for item in obligations}
    assert len(obligations) == len(by_id)
    assert len({item["clause"] for item in obligations}) == 125
    assert [item["obligation"] for item in obligations[:3]] == [
        "pr-02-host-unsupported-version",
        "pr-02-client-common-version-retry",
        "pr-02-client-no-common-version-stop",
    ]
    assert all(
        by_id[name]["clause"] == "PR-02" and "T-PR-02-1" in by_id[name]["cases"]
        for name in [
            "pr-02-host-unsupported-version",
            "pr-02-client-common-version-retry",
            "pr-02-client-no-common-version-stop",
        ]
    )
    assert len([item for item in obligations if item["clause"] == "PR-17"]) == 3
    assert validate_obligation_table(
        table,
        clause_codes={clause.code for clause in index.clauses},
        case_ids={case.case_id for case in index.cases}
        | set(supplemental_case_ids(index).values()),
    ) == []

    report = coverage_report(PACKAGE, index)
    assert report["counts"]["clauses_with_obligations"] == 125
    assert report["counts"]["orphan_case_ids"] == 0
    assert "T-PR-02-1" in report["many_to_many_cases"]
    assert len(report["many_to_many_cases"]["T-PR-02-1"]) == 3
    assert report["counts"]["mandatory_obligations"] >= 125


def test_obligation_id_validation_rejects_duplicate_and_bad_slug() -> None:
    index = parse_standard(STANDARD)
    table = build_obligation_table(index, "2026-12-25")
    duplicate = copy.deepcopy(table)
    duplicate["obligations"].append(copy.deepcopy(duplicate["obligations"][0]))
    errors = validate_obligation_table(duplicate)
    assert {item["code"] for item in errors} >= {
        "duplicate-obligation-id",
    }
    bad = copy.deepcopy(table)
    bad["obligations"][0]["obligation"] = "Bad ID"
    errors = validate_obligation_table(bad)
    assert any(item["code"] == "invalid-obligation-id" for item in errors)


def test_obligation_validation_reports_missing_fields_and_clause(tmp_path: Path) -> None:
    index = parse_standard(STANDARD)
    table = copy.deepcopy(build_obligation_table(index, "2026-12-25"))
    del table["obligations"][0]["criterion"]
    table["obligations"][1]["clause"] = "ZZ-99"
    errors = validate_obligation_table(table, clause_codes={"PR-01", "ZZ-98"})
    assert any(item["code"] == "missing-obligation-field" for item in errors)
    assert any(item["code"] == "obligation-unknown-clause" for item in errors)
    assert any(item["code"] == "uncovered-clauses" for item in errors)


def test_build_includes_deterministic_obligations_and_rejects_premature_stable(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    one = build_package(STANDARD, first)
    two = build_package(STANDARD, second)
    assert one["manifest_sha256"] == two["manifest_sha256"]
    table = load_obligation_table(first, "2026-12-25")
    assert len(table["obligations"]) > 125
    assert verify_package(first)["ok"] is True
    with pytest.raises(UnverifiedError, match="stable"):
        build_package(STANDARD, tmp_path / "stable", status="stable")
