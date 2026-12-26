from __future__ import annotations

import json

from memory_protocol.reference.acceptance import run_core_acceptance
from memory_protocol.specification.schema_validation import validate_document


def test_core_acceptance_generates_a_redacted_partial_report(tmp_path) -> None:
    result = run_core_acceptance(tmp_path / "report", run_id="core-test")
    assert result["status"] == "pass"
    assert result["step_count"] == 16
    # A partial selection can report a passing scope but never overall compliance.
    assert result["report_status"] == "unverified"
    report = json.loads(
        (tmp_path / "report" / "core-scenario-report.json").read_text(encoding="utf-8")
    )
    assert report["status"] == "unverified"
    assert report["scope_status"] == "pass"
    assert len(report["results"]) == 16
    assert {row["status"] for row in report["results"]} == {"pass"}
    assert not validate_document("report", report).errors
    assert "不吃辣" not in json.dumps(report, ensure_ascii=False)
    evidence = (
        tmp_path / "report" / "core-scenario-evidence.json"
    ).read_text(encoding="utf-8")
    assert "不吃辣" not in evidence
    assert "test-token" not in evidence
    assert "喜欢甜" not in evidence
    assert (tmp_path / "report" / "core-scenario-report-junit.xml").is_file()
