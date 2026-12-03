from __future__ import annotations

import ast
from pathlib import Path

from memory_protocol.conformance.case_evidence import CASE_TEST_EVIDENCE
from memory_protocol.specification.parser import parse_standard

ROOT = Path(__file__).resolve().parents[1]
STANDARD = ROOT / "docs" / "standard"


def test_case_test_evidence_nodeids_exist_and_case_ids_are_standard() -> None:
    standard_ids = {case.case_id for case in parse_standard(STANDARD).cases}
    assert set(CASE_TEST_EVIDENCE) <= standard_ids
    for nodeid in [
        item for values in CASE_TEST_EVIDENCE.values() for item in values
    ]:
        relative, _, function_name = nodeid.partition("::")
        path = ROOT / relative
        assert path.is_file(), nodeid
        tree = ast.parse(path.read_text(encoding="utf-8"))
        functions = {
            node.name for node in tree.body if isinstance(node, ast.FunctionDef)
        }
        assert function_name in functions, nodeid
