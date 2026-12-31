from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from .. import __version__

REPORT_STATUSES = {"pass", "fail", "unverified", "not_applicable"}


def aggregate_status(
    results: list[dict[str, Any]],
    *,
    selection: str,
    expected_case_ids: set[str] | None = None,
    present_case_ids: set[str] | None = None,
) -> tuple[str, str]:
    if selection not in {"full", "partial"}:
        return "unverified", "selection 非法"
    if not results:
        return "unverified", "空报告不能通过"
    statuses = [result.get("status") for result in results]
    if any(status not in REPORT_STATUSES for status in statuses):
        return "unverified", "结果存在非法状态"
    if "fail" in statuses:
        return "fail", "至少一个适用项存在反例"
    if selection != "full":
        return "unverified", "部分运行不能给出整体通过"
    if not expected_case_ids:
        return "unverified", "selection=full 但缺少完整必测用例集合"
    present = present_case_ids or {result.get("case_id") for result in results}
    if expected_case_ids is not None and not expected_case_ids <= present:
        missing = sorted(str(item) for item in expected_case_ids - present)
        return "unverified", f"缺少必测用例: {', '.join(missing[:20])}"
    if "unverified" in statuses:
        return "unverified", "存在未验证的适用项"
    if all(status == "not_applicable" for status in statuses):
        return "not_applicable", "全部适用项均不适用，且已记录依据"
    if all(status in {"pass", "not_applicable"} for status in statuses):
        return "pass", "完整覆盖且全部适用强制项通过"
    return "unverified", "存在未判定的结果"


def build_report(
    *,
    kind: str,
    protocol_version: str,
    run_id: str,
    digests: dict[str, str],
    target: dict[str, Any],
    environment: dict[str, Any],
    selection: str,
    results: list[dict[str, Any]],
    expected_case_ids: set[str] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    present = {result.get("case_id") for result in results}
    status, reason = aggregate_status(
        results,
        selection=selection,
        expected_case_ids=expected_case_ids,
        present_case_ids=present,
    )
    report: dict[str, Any] = {
        "report_version": "1",
        "kind": kind,
        "run_id": run_id,
        "protocol_version": protocol_version,
        "tool_version": __version__,
        "digests": digests,
        "target": target,
        "environment": environment,
        "selection": selection,
        "results": results,
        "status": status,
        "reason": reason,
    }
    if expected_case_ids is not None:
        report["expected_case_ids"] = sorted(expected_case_ids)
    if extra:
        report.update(extra)
    return report


def result_row(
    *,
    case_id: str,
    clause: str,
    obligation: str,
    status: str,
    expected: Any,
    actual: Any,
    evidence: list[str],
    reason: str,
    input_ref: str | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "case_id": case_id,
        "clause": clause,
        "obligation": obligation,
        "status": status,
        "expected": expected,
        "actual": actual,
        "evidence": evidence,
        "reason": reason,
    }
    if input_ref:
        row["input_ref"] = input_ref
    return row


def validate_report(
    report: dict[str, Any],
    *,
    expected_case_ids: set[str] | None = None,
) -> list[str]:
    errors: list[str] = []
    for field in (
        "report_version",
        "kind",
        "run_id",
        "protocol_version",
        "tool_version",
        "digests",
        "target",
        "environment",
        "selection",
        "results",
        "status",
        "reason",
    ):
        if field not in report:
            errors.append(f"缺少报告字段 {field}")
    if errors:
        return errors
    results = report["results"]
    if not isinstance(results, list):
        return ["results 必须是数组"]
    if report["status"] == "pass":
        expected = expected_case_ids or set(report.get("expected_case_ids", []))
        recomputed, reason = aggregate_status(
            results,
            selection=report["selection"],
            expected_case_ids=expected,
            present_case_ids={row.get("case_id") for row in results},
        )
        if recomputed != "pass":
            errors.append(f"通过结论不成立: {reason}")
    if any(row.get("status") == "fail" for row in results) and report["status"] != "fail":
        errors.append("存在反例时整体状态必须为 fail")
    if any(row.get("status") == "unverified" for row in results) and report["status"] == "pass":
        errors.append("存在未验证项时不能通过")
    for index, row in enumerate(results):
        if not isinstance(row, dict):
            errors.append(f"results[{index}] 不是对象")
            continue
        for field in (
            "case_id",
            "clause",
            "obligation",
            "status",
            "expected",
            "actual",
            "evidence",
            "reason",
        ):
            if field not in row:
                errors.append(f"results[{index}] 缺少 {field}")
        if row.get("status") not in REPORT_STATUSES:
            errors.append(f"results[{index}] 状态非法: {row.get('status')}")
        if row.get("status") == "not_applicable" and not row.get("reason"):
            errors.append(f"results[{index}] 不适用缺少依据")
    return errors


def markdown_summary(report: dict[str, Any]) -> str:
    counts = Counter(row.get("status") for row in report.get("results", []))
    lines = [
        f"# 一致性报告 {report.get('run_id')}",
        "",
        f"- 类型：`{report.get('kind')}`",
        f"- 协议版本：`{report.get('protocol_version')}`",
        f"- 工具版本：`{report.get('tool_version')}`",
        f"- 选择：`{report.get('selection')}`",
        f"- 总体状态：`{report.get('status')}`",
        f"- 原因：{report.get('reason')}",
        f"- 结果计数：pass={counts['pass']} fail={counts['fail']} "
        f"unverified={counts['unverified']} not_applicable={counts['not_applicable']}",
        "",
        "| 用例 | 条款 | 义务 | 状态 | 原因 |",
        "|---|---|---|---|---|",
    ]
    for row in report.get("results", []):
        reason = str(row.get("reason", "")).replace("|", "\\|").replace("\n", " ")
        lines.append(
            f"| `{row.get('case_id')}` | `{row.get('clause')}` | "
            f"`{row.get('obligation')}` | {row.get('status')} | {reason} |"
        )
    return "\n".join(lines) + "\n"


def _xml_attr(value: Any) -> str:
    return escape(str(value), {'"': "&quot;"})


def junit_summary(report: dict[str, Any]) -> str:
    suite = report.get("run_id", "run")
    counts = Counter(row.get("status") for row in report.get("results", []))
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<testsuite name="{_xml_attr(suite)}" tests="{len(report.get("results", []))}" '
        f'failures="{counts["fail"]}" skipped="{counts["not_applicable"] + counts["unverified"]}">',
    ]
    for row in report.get("results", []):
        case_id = _xml_attr(row.get("case_id"))
        lines.append(f'  <testcase classname="{_xml_attr(row.get("clause"))}" name="{case_id}">')
        status = row.get("status")
        if status == "fail":
            lines.append(
                f'    <failure message="{_xml_attr(row.get("reason"))}">'
                f'{escape(str(row.get("actual")))}</failure>'
            )
        elif status in {"unverified", "not_applicable"}:
            lines.append(
                f'    <skipped message="{_xml_attr(status)}: {_xml_attr(row.get("reason"))}" />'
            )
        lines.append("  </testcase>")
    lines.append("</testsuite>")
    return "\n".join(lines) + "\n"


def write_report_files(
    report: dict[str, Any],
    output: Path,
    *,
    stem: str = "report",
) -> dict[str, str]:
    output.mkdir(parents=True, exist_ok=True)
    json_path = output / f"{stem}.json"
    markdown_path = output / f"{stem}.md"
    junit_path = output / f"{stem}-junit.xml"
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    markdown_path.write_text(markdown_summary(report), encoding="utf-8")
    junit_path.write_text(junit_summary(report), encoding="utf-8")
    return {
        "json": str(json_path),
        "markdown": str(markdown_path),
        "junit": str(junit_path),
    }


def normalize_case_id(case_id: str) -> str:
    if not re.fullmatch(r"T-[A-Z]{2}-\d{2}-\d+", case_id):
        raise ValueError(f"非法用例编号: {case_id}")
    return case_id
