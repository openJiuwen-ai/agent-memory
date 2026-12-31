from __future__ import annotations

import json

from memory_protocol.independent.matrix import run_matrix


def test_cf_07_six_combinations_pass_on_loopback() -> None:
    result = run_matrix()
    assert result["status"] == "pass"
    assert result["report_status"] == "unverified", result["report"].get("reason")
    assert {(row["initiator"], row["host"]) for row in result["matrix"]} == {
        (client, host)
        for client in ("C1", "C2", "D")
        for host in ("H1", "H2")
    }
    assert all(row["status"] == "pass" for row in result["matrix"])
    report = result["report"]
    assert report["kind"] == "release"
    assert report["selection"] == "partial"
    assert report["matrix_status"] == "pass"
    assert report["scope_status"] == "pass"
    assert report["independence"]["D_uses_sdk"] is False
    assert report["independence"]["H2_uses_sdk_or_reference"] is False
    assert report["scope_note"]
    assert "external_review_unverified" in report["standard_release_verdict"]
    json.dumps(report, ensure_ascii=False)
