from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..specification.obligations import supplemental_case_id
from .case_evidence import (
    CASE_PARTIAL_EVIDENCE,
    CASE_TEST_EVIDENCE,
    CASE_VECTOR_EVIDENCE,
)

PROTOCOL_VERSION = "2026-12-25"


def core_shared_vector() -> dict[str, Any]:
    return {
        "id": "core-shared-2026-12-25",
        "protocol_version": PROTOCOL_VERSION,
        "title": "两个应用身份共享饮食偏好、授权、撤权与遗忘",
        "target": "cloud_host",
        "fixture": "two-app-shared",
        "requires": ["reset", "grant", "revoke", "inspect"],
        "clauses": [
            "AR-01",
            "AR-03",
            "PR-01",
            "PR-03",
            "PR-04",
            "PR-10",
            "PR-13",
            "PR-20",
            "AZ-01",
            "AZ-03",
            "AZ-06",
            "BH-06",
            "BH-14",
            "DM-02",
            "DM-07",
            "CF-04",
        ],
        "obligations": [
            "ar-01",
            "ar-03",
            "pr-01",
            "pr-03",
            "pr-04",
            "pr-10",
            "pr-13",
            "pr-20",
            "az-01",
            "az-03",
            "az-06",
            "bh-06",
            "bh-14",
            "dm-02",
            "dm-07",
            "cf-04",
        ],
        "expected": "16 个步骤全部满足：身份隔离、跨应用授权前后、同会话撤权、遗忘与墓碑",
        "steps": [
            {
                "id": "reset",
                "kind": "control",
                "action": "reset",
                "params": {"fixture": "two-app-shared"},
            },
            {
                "id": "init-a",
                "kind": "protocol",
                "action": "initialize",
                "client": "A",
                "expect": {"grants_count": 2},
            },
            {
                "id": "init-b",
                "kind": "protocol",
                "action": "initialize",
                "client": "B",
                "expect": {"grants_count": 0},
            },
            {
                "id": "write-a",
                "kind": "protocol",
                "action": "write",
                "client": "A",
                "idempotency_key": "core-a-1",
                "items": [
                    {
                        "category": "pref.food.diet",
                        "content": "不吃辣",
                        "provenance": {"origin": "stated"},
                    }
                ],
                "capture": {"X": 0},
                "expect": {"item_count": 1, "items_successful": [0]},
            },
            {
                "id": "b-read-before-grant",
                "kind": "protocol",
                "action": "recall",
                "client": "B",
                "params": {"ids": ["{X}", "mem_unknown_core"]},
                "expect": {"empty": True},
            },
            {
                "id": "b-read-unknown",
                "kind": "protocol",
                "action": "recall",
                "client": "B",
                "params": {"ids": ["mem_unknown_core"]},
                "expect": {"empty": True, "same_result_as": "b-read-before-grant"},
            },
            {
                "id": "grant-b-read",
                "kind": "control",
                "action": "grant",
                "params": {
                    "device": "A",
                    "client": "B",
                    "action": "read",
                    "category": "pref.food.*",
                    "sensitive": False,
                    "purpose": "core shared scenario",
                },
                "expect": {
                    "grants": [
                        {
                            "action": "read",
                            "category": "pref.food.*",
                            "sensitive": False,
                        }
                    ]
                },
            },
            {
                "id": "b-read-after-grant",
                "kind": "protocol",
                "action": "recall",
                "client": "B",
                "params": {"ids": ["{X}"]},
                "expect": {"ids": ["{X}"], "contents": ["不吃辣"]},
            },
            {
                "id": "b-write-denied",
                "kind": "protocol",
                "action": "write",
                "client": "B",
                "idempotency_key": "core-b-1",
                "items": [
                    {
                        "category": "pref.food.diet",
                        "content": "喜欢甜",
                        "provenance": {"origin": "stated"},
                    }
                ],
                "expect": {"item_errors": {"0": "denied"}},
            },
            {
                "id": "revoke-b-read",
                "kind": "control",
                "action": "revoke",
                "params": {
                    "device": "A",
                    "client": "B",
                    "action": "read",
                    "category": "pref.food.*",
                    "sensitive": False,
                },
                "expect": {"grants": []},
            },
            {
                "id": "b-read-after-revoke",
                "kind": "protocol",
                "action": "recall",
                "client": "B",
                "params": {"ids": ["{X}"]},
                "expect": {"empty": True},
            },
            {
                "id": "forget-a",
                "kind": "protocol",
                "action": "forget",
                "client": "A",
                "ids": ["{X}"],
                "expect": {"forgotten": 1},
            },
            {
                "id": "forget-a-repeat",
                "kind": "protocol",
                "action": "forget",
                "client": "A",
                "ids": ["{X}"],
                "expect": {"forgotten": 0},
            },
            {
                "id": "regrant-b-read",
                "kind": "control",
                "action": "grant",
                "params": {
                    "device": "A",
                    "client": "B",
                    "action": "read",
                    "category": "pref.food.*",
                    "sensitive": False,
                    "purpose": "core shared scenario re-grant",
                },
            },
            {
                "id": "b-read-after-forget",
                "kind": "protocol",
                "action": "recall",
                "client": "B",
                "params": {"ids": ["{X}"]},
                "expect": {"empty": True},
            },
            {
                "id": "inspect-tombstone",
                "kind": "control",
                "action": "inspect",
                "params": {
                    "device": "A",
                    "ids": ["{X}"],
                    "fields": ["tombstones", "history_ids", "relations"],
                },
                "expect": {"tombstones_include": ["{X}"]},
            },
        ],
        "report_obligations": ["cf-04"],
    }


VECTORS = {
    "core-shared": core_shared_vector,
}


def vector_catalog(index: Any) -> dict[str, Any]:
    cases = [
        {
            "case_id": case.case_id,
            "clause": case.clause,
            "path": case.path,
            "line": case.line,
            "description": case.text,
            "vector_ids": CASE_VECTOR_EVIDENCE.get(case.case_id, []),
            "test_evidence": CASE_TEST_EVIDENCE.get(case.case_id, []),
            "evidence_quality": (
                "partial"
                if case.case_id in CASE_PARTIAL_EVIDENCE
                else "direct"
                if CASE_VECTOR_EVIDENCE.get(case.case_id)
                or CASE_TEST_EVIDENCE.get(case.case_id)
                else "none"
            ),
            "status": (
                "has_vector"
                if CASE_VECTOR_EVIDENCE.get(case.case_id)
                else "has_test_evidence"
                if CASE_TEST_EVIDENCE.get(case.case_id)
                else "requires_vector"
            ),
        }
        for case in index.cases
    ]
    standard_count = len(cases)
    with_standard = {case.clause for case in index.cases}
    for clause in index.clauses:
        if clause.code in with_standard:
            continue
        cases.append(
            {
                "case_id": supplemental_case_id(clause.code),
                "clause": clause.code,
                "path": clause.path,
                "line": clause.line,
                "description": f"补充义务覆盖用例（尚无标准正文同编号用例）: {clause.text}",
                "vector_ids": [],
                "test_evidence": CASE_TEST_EVIDENCE.get(
                    supplemental_case_id(clause.code), []
                ),
                "evidence_quality": "none",
                "status": "supplemental_requires_vector",
                "origin": "supplemental",
            }
        )
    return {
        "protocol_version": index.protocol_version,
        "count": len(cases),
        "standard_case_count": standard_count,
        "supplemental_case_count": len(cases) - standard_count,
        "note": (
            "目录覆盖正文列出的全部用例编号；vector_ids/test_evidence 说明可重放证据，"
            "空只表示尚无证据，不能当作不适用或通过。"
        ),
        "cases": cases,
    }


def write_vector_assets(
    root: Path,
    version: str,
    index: Any | None = None,
) -> None:
    directory = root / "vectors"
    directory.mkdir(parents=True, exist_ok=True)
    entries = []
    for name, factory in VECTORS.items():
        vector = factory()
        path = directory / f"{name}.json"
        path.write_text(
            json.dumps(vector, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        entries.append(
            {
                "id": vector["id"],
                "name": name,
                "path": f"vectors/{name}.json",
                "clauses": vector.get("clauses", []),
                "obligations": vector.get("obligations", []),
                "requires": vector.get("requires", []),
            }
        )
    manifest: dict[str, Any] = {
        "protocol_version": version,
        "vectors": entries,
        "catalog": "vectors/mandatory-cases.json",
    }
    if index is not None:
        catalog = vector_catalog(index)
        (directory / "mandatory-cases.json").write_text(
            json.dumps(catalog, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        manifest["mandatory_case_count"] = catalog["count"]
    (directory / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


__all__ = [
    "VECTORS",
    "core_shared_vector",
    "vector_catalog",
    "write_vector_assets",
]
