from __future__ import annotations

import ast
import copy
import json
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from memory_protocol.conformance.adapter import CachingControlAdapter
from memory_protocol.conformance.report import (
    aggregate_status,
    build_report,
    validate_report,
    write_report_files,
)
from memory_protocol.conformance.runner import run_vector, vector_run_to_results
from memory_protocol.conformance.vectors import core_shared_vector
from memory_protocol.reference.testbed import ReferenceTestbed

ROOT = Path(__file__).resolve().parents[1]


def test_core_vector_passes_and_evidence_is_redacted() -> None:
    with ReferenceTestbed() as bed:
        run = run_vector(
            core_shared_vector(),
            bed.driver,
            bed.adapter,
            run_id="core-1",
        )
        assert run.status == "pass", run.reason
        assert len(run.steps) == 16
        serialized = json.dumps(run.to_dict(), ensure_ascii=False)
        assert "不吃辣" not in serialized
        assert "test-token-app" not in serialized
        assert "喜欢甜" not in serialized
        assert "authorization" not in serialized.lower()
        assert run.aliases["X"].startswith("mem_")

        rows = vector_run_to_results(
            core_shared_vector(), run, evidence_path="evidence/core.json"
        )
        assert rows
        assert {row["status"] for row in rows} == {"pass"}
        assert {"DM-02", "PR-03", "AZ-06", "BH-14"} <= {
            row["clause"] for row in rows
        }


def test_reset_replays_with_new_ids_and_no_state_crosstalk() -> None:
    with ReferenceTestbed() as bed:
        first = run_vector(
            core_shared_vector(),
            bed.driver,
            bed.adapter,
            run_id="reset-1",
        )
        second = run_vector(
            core_shared_vector(),
            bed.driver,
            bed.adapter,
            run_id="reset-2",
        )
        assert first.status == second.status == "pass"
        assert first.aliases["X"] != second.aliases["X"]
        assert bed.host.records == {}
        assert set(bed.host.tombstones) == {second.aliases["X"]}
        assert {
            session.client_id for session in bed.host.sessions.values()
        } == {"app-a", "app-b"}


def test_wrong_expectation_is_a_failure_not_a_pass() -> None:
    with ReferenceTestbed() as bed:
        vector = copy.deepcopy(core_shared_vector())
        for step in vector["steps"]:
            if step["id"] == "b-read-before-grant":
                step["expect"] = {"empty": False}
        run = run_vector(vector, bed.driver, bed.adapter, run_id="wrong-1")
        assert run.status == "fail"
        assert "b-read-before-grant" in run.reason
        assert all(step["status"] in {"ok", "pass", "fail"} for step in run.steps)


def test_wrong_peer_initial_grant_fails_the_core_vector() -> None:
    with ReferenceTestbed() as bed:
        # A peer that accidentally gives B read before the scenario starts is wrong.
        from memory_protocol.reference.host import Grant

        bed.adapter.initial_grants["app-b"] = [
            Grant("read", "pref.food.*", False)
        ]
        run = run_vector(
            core_shared_vector(), bed.driver, bed.adapter, run_id="wrong-peer"
        )
        assert run.status == "fail"
        assert "init-b" in run.reason


def test_missing_adapter_capability_is_unverified() -> None:
    with ReferenceTestbed() as bed:
        vector = copy.deepcopy(core_shared_vector())
        vector["requires"].append("sync")
        run = run_vector(vector, bed.driver, bed.adapter, run_id="missing-1")
        assert run.status == "unverified"
        assert "sync" in run.reason


class _EchoAdapter(CachingControlAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

        def echo(params):
            self.calls += 1
            time.sleep(float(params.get("delay", 0)))
            return {"echo": params}

        self.actions = {"echo": echo}


def test_adapter_caches_run_step_and_rejects_parameter_reuse() -> None:
    adapter = _EchoAdapter()
    first = adapter.execute("r", "s", "echo", {"x": 1}, 5000)
    second = adapter.execute("r", "s", "echo", {"x": 1}, 5000)
    assert first["status"] == second["status"] == "ok"
    assert adapter.calls == 1
    conflict = adapter.execute("r", "s", "echo", {"x": 2}, 5000)
    assert conflict["status"] == "error"
    assert adapter.calls == 1
    missing = adapter.execute("r", "s2", "other", {}, 5000)
    assert missing["status"] == "unsupported"


def test_four_state_aggregation_and_report_validation(tmp_path: Path) -> None:
    rows = [
        {"case_id": "T-PR-01-1", "clause": "PR-01", "obligation": "pr-01",
         "status": "pass", "expected": "x", "actual": "x", "evidence": ["e"], "reason": "ok"},
    ]
    expected = {"T-PR-01-1"}
    assert aggregate_status(rows, selection="full", expected_case_ids=expected)[0] == "pass"
    assert aggregate_status(rows, selection="full")[0] == "unverified"
    assert aggregate_status(rows, selection="partial")[0] == "unverified"
    assert aggregate_status([], selection="full", expected_case_ids=expected)[0] == "unverified"
    assert aggregate_status(
        rows, selection="full", expected_case_ids={"T-PR-01-1", "T-PR-02-1"}
    )[0] == "unverified"
    failure = [{**rows[0], "status": "fail"}]
    assert aggregate_status(failure, selection="full", expected_case_ids=expected)[0] == "fail"
    unverified = [{**rows[0], "status": "unverified"}]
    assert (
        aggregate_status(unverified, selection="full", expected_case_ids=expected)[0]
        == "unverified"
    )
    not_applicable = [{**rows[0], "status": "not_applicable"}]
    assert (
        aggregate_status(
            not_applicable, selection="full", expected_case_ids=expected
        )[0]
        == "not_applicable"
    )

    report = build_report(
        kind="implementation",
        protocol_version="2026-12-25",
        run_id="r1",
        digests={"spec": "a" * 64, "vectors": "b" * 64},
        target={
            "implementation_id": "i",
            "implementation_version": "1",
            "role": "cloud_host",
            "binding": "https",
            "operations": ["memory/initialize"],
            "capabilities": [],
        },
        environment={"id": "e", "config_ref": "c"},
        selection="full",
        results=rows,
        expected_case_ids=expected,
    )
    assert report["status"] == "pass"
    assert validate_report(report) == []
    bad = copy.deepcopy(report)
    bad["results"][0]["status"] = "fail"
    assert "通过结论不成立" in " ".join(validate_report(bad))
    bad["results"][0]["status"] = "pass"
    bad["selection"] = "partial"
    bad["status"] = "unverified"
    assert validate_report(bad) == []
    paths = write_report_files(report, tmp_path, stem="demo")
    assert set(paths) == {"json", "markdown", "junit"}
    ET.parse(paths["junit"])
    assert "T-PR-01-1" in Path(paths["markdown"]).read_text(encoding="utf-8")


def test_conformance_modules_do_not_import_sdk_or_reference() -> None:
    package = ROOT / "memory_protocol" / "conformance"
    forbidden = {"sdk", "reference"}
    for path in package.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            modules = []
            if isinstance(node, ast.ImportFrom):
                modules.append(node.module or "")
            elif isinstance(node, ast.Import):
                modules.extend(alias.name for alias in node.names)
            for module in modules:
                parts = set(module.split("."))
                assert not (parts & forbidden), f"{path.name} 导入了独立驱动禁止依赖: {module}"
