from __future__ import annotations

from collections import defaultdict
from typing import Any

from .models import SpecIndex


def clause_case_crosswalk(index: SpecIndex) -> dict[str, Any]:
    """List naming matches without presenting them as verified coverage."""
    cases_by_clause: dict[str, list[dict[str, object]]] = defaultdict(list)
    for case in index.cases:
        cases_by_clause[case.clause].append(
            {
                "case_id": case.case_id,
                "path": case.path,
                "line": case.line,
                "text": case.text,
            }
        )
    for values in cases_by_clause.values():
        values.sort(key=lambda value: str(value["case_id"]))

    clauses: list[dict[str, object]] = []
    defined = {clause.code for clause in index.clauses}
    for clause in index.clauses:
        matching = cases_by_clause.get(clause.code, [])
        review_items = [
            "同编号用例仅作发现线索，未据此推断实际覆盖",
            "须核对实际适用角色、条件、断言、正反例和证据",
        ]
        if not matching:
            review_items.append("未发现同编号用例；这不等于没有覆盖")
        clauses.append(
            {
                "code": clause.code,
                "path": clause.path,
                "line": clause.line,
                "column": clause.column,
                "title": clause.title,
                "section": clause.section,
                "same_id_cases": [item["case_id"] for item in matching],
                "same_id_case_details": matching,
                "review_items": review_items,
            }
        )

    unmatched_cases = [
        {"case_id": case.case_id, "path": case.path, "line": case.line}
        for case in index.cases
        if case.clause not in defined
    ]
    unmatched_cases.sort(key=lambda item: str(item["case_id"]))
    return {
        "protocol_version": index.protocol_version,
        "source": str(index.root),
        "counts": {
            "clauses": len(index.clauses),
            "unique_clause_codes": len(defined),
            "cases": len(index.cases),
            "unique_case_ids": len({case.case_id for case in index.cases}),
            "json_fences": len(index.json_fences),
            "clauses_with_same_id_case": sum(bool(item["same_id_cases"]) for item in clauses),
            "clauses_without_same_id_case": sum(
                not item["same_id_cases"] for item in clauses
            ),
        },
        "disclaimer": (
            "编号匹配不是实际覆盖率。本报告只逐条款列出位置、同编号用例和待核对项；"
            "缺少同编号用例不等于没有覆盖，须用强制义务覆盖表、可执行向量和证据另行判定。"
        ),
        "clauses": clauses,
        "unmatched_cases": unmatched_cases,
    }


def format_clause_case_crosswalk(report: dict[str, Any]) -> str:
    counts = report["counts"]
    lines = [
        f"标准 {report.get('protocol_version') or '未知'}："
        f"{counts['clauses']} 个条款定义、{counts['cases']} 个用例、"
        f"{counts['json_fences']} 个 json 围栏。",
        report["disclaimer"],
        "",
    ]
    for clause in report["clauses"]:
        cases = ", ".join(clause["same_id_cases"]) or "（无同编号用例；可能由其它用例覆盖）"
        lines.append(
            f"{clause['code']} {clause['path']}:{clause['line']} "
            f"[{clause['section']}] 同编号用例: {cases}"
        )
    if report["unmatched_cases"]:
        lines.append("")
        lines.append("指向缺失条款的用例：")
        lines.extend(
            f"- {item['case_id']} {item['path']}:{item['line']}"
            for item in report["unmatched_cases"]
        )
    return "\n".join(lines) + "\n"
