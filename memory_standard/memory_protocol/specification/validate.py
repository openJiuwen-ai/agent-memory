from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

from ..common import Diagnostic, sort_diagnostics
from .models import Fence, SpecIndex

KNOWN_PREFIXES = ("AR", "DM", "PR", "BH", "AZ", "BD", "CF", "CV")
_CLAUSE_REFERENCE = re.compile(r"(?<![A-Za-z0-9-])([A-Z]{2}-\d{2})(?!\d)")
_CASE_ID = re.compile(r"^(T-[A-Z]{2}-\d{2})-\d+$")


def lint_spec(index: SpecIndex) -> list[Diagnostic]:
    diagnostics: list[Diagnostic] = []
    seen_clauses: dict[str, tuple[str, int]] = {}
    seen_cases: dict[str, tuple[str, int]] = {}
    defined_codes = {clause.code for clause in index.clauses}
    anchors = index.anchors_by_path()
    docs_by_path = {document.path: document for document in index.documents}

    for clause in index.clauses:
        previous = seen_clauses.get(clause.code)
        if previous:
            diagnostics.append(
                Diagnostic(
                    code="duplicate-clause",
                    severity="error",
                    path=clause.path,
                    line=clause.line,
                    column=clause.column,
                    message=(
                        f"条款 {clause.code} 重复定义，首次位于 "
                        f"{previous[0]}:{previous[1]}"
                    ),
                    clause=clause.code,
                )
            )
        else:
            seen_clauses[clause.code] = (clause.path, clause.line)

    for case in index.cases:
        previous = seen_cases.get(case.case_id)
        if previous:
            diagnostics.append(
                Diagnostic(
                    code="duplicate-case",
                    severity="error",
                    path=case.path,
                    line=case.line,
                    column=1,
                    message=(
                        f"用例 {case.case_id} 重复定义，首次位于 "
                        f"{previous[0]}:{previous[1]}"
                    ),
                )
            )
        else:
            seen_cases[case.case_id] = (case.path, case.line)
        if case.clause not in defined_codes:
            diagnostics.append(
                Diagnostic(
                    code="case-missing-clause",
                    severity="error",
                    path=case.path,
                    line=case.line,
                    column=1,
                    message=f"用例 {case.case_id} 指向缺失条款 {case.clause}",
                    clause=case.clause,
                )
            )

    for document in index.documents:
        for fence in document.fences:
            if fence.end_line == 0:
                diagnostics.append(
                    Diagnostic(
                        code="unclosed-fence",
                        severity="error",
                        path=fence.path,
                        line=fence.line,
                        column=1,
                        message=f"未关闭的代码围栏（语言 {fence.language or '未标注'}）",
                    )
                )

        for link in document.links:
            target = link.target.strip("<>")
            if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", target):
                continue
            file_part, _, fragment = target.partition("#")
            target_path = (
                Path(document.path).parent / file_part if file_part else Path(document.path)
            )
            normalized = Path(target_path).as_posix()
            resolved = (index.root / target_path).resolve()
            if not resolved.exists():
                diagnostics.append(
                    Diagnostic(
                        code="broken-local-link",
                        severity="error",
                        path=link.path,
                        line=link.line,
                        column=link.column,
                        message=f"本地链接目标不存在: {link.target}",
                        details={"target": link.target, "resolved": str(normalized)},
                    )
                )
                continue
            if fragment:
                document_path = normalized
                if document_path not in docs_by_path:
                    diagnostics.append(
                        Diagnostic(
                            code="anchor-non-markdown",
                            severity="error",
                            path=link.path,
                            line=link.line,
                            column=link.column,
                            message=f"非 Markdown 目标不能核验锚点: {link.target}",
                            details={"target": link.target},
                        )
                    )
                    continue
                anchor = unquote(fragment).lower()
                if anchor not in anchors.get(document_path, set()):
                    diagnostics.append(
                        Diagnostic(
                            code="broken-anchor",
                            severity="error",
                            path=link.path,
                            line=link.line,
                            column=link.column,
                            message=(
                                f"本地锚点不存在: {link.target} "
                                f"(文件 {document_path})"
                            ),
                            details={"target": link.target, "anchor": anchor},
                        )
                    )

        for number, line in _unfenced_lines(document, index.root):
            for match in _CLAUSE_REFERENCE.finditer(line):
                code = match.group(1)
                if code.split("-", 1)[0] not in KNOWN_PREFIXES:
                    continue
                if code not in defined_codes:
                    diagnostics.append(
                        Diagnostic(
                            code="dangling-clause-reference",
                            severity="error",
                            path=document.path,
                            line=number,
                            column=match.start() + 1,
                            message=f"引用了未定义条款 {code}",
                            clause=code,
                        )
                    )

    if index.protocol_version is None:
        diagnostics.append(
            Diagnostic(
                code="missing-protocol-version",
                severity="error",
                path="README.md",
                line=1,
                column=1,
                message="README.md 元信息缺少非空协议版本",
            )
        )

    return sort_diagnostics(diagnostics)


def _unfenced_lines(document, root: Path) -> list[tuple[int, str]]:
    path = root / document.path
    lines = path.read_text(encoding="utf-8").splitlines()
    ranges = [(fence.line, fence.end_line) for fence in document.fences]
    result = []
    for number, line in enumerate(lines, start=1):
        if any(start <= number <= end for start, end in ranges):
            continue
        result.append((number, line))
    return result


@dataclass
class ExampleValidation:
    diagnostics: list[Diagnostic]
    checked_json_fences: int
    skipped: list[dict[str, object]]

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": not self.diagnostics,
            "checked_json_fences": self.checked_json_fences,
            "skipped": self.skipped,
            "diagnostics": [item.to_dict() for item in self.diagnostics],
            "counts": {
                "errors": sum(item.severity == "error" for item in self.diagnostics),
                "warnings": sum(item.severity == "warning" for item in self.diagnostics),
            },
        }


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"DUPLICATE_KEY:{key}")
        result[key] = value
    return result


def strict_json_loads(text: str) -> tuple[object | None, str | None]:
    try:
        value = json.loads(
            text,
            object_pairs_hook=_strict_object,
            parse_constant=lambda value: (_ for _ in ()).throw(
                ValueError(f"非法 JSON 常量 {value}")
            ),
        )
    except json.JSONDecodeError as error:
        return None, f"JSON 语法错误: {error.msg}（第 {error.lineno} 行第 {error.colno} 列）"
    except ValueError as error:
        message = str(error)
        if message.startswith("DUPLICATE_KEY:"):
            return None, f"JSON 对象存在重复键: {message.split(':', 1)[1]}"
        return None, message
    return value, None


def _line_for_duplicate_key(fence: Fence, message: str) -> int:
    key = message.split(": ", 1)[1].strip()
    positions = []
    for offset, line in enumerate(fence.content.splitlines()):
        if re.search(r'"' + re.escape(key) + r'"\s*:', line):
            positions.append(fence.line + 1 + offset)
    return positions[1] if len(positions) > 1 else fence.line


def _json_fence_values(
    index: SpecIndex,
) -> tuple[list[tuple[Fence, object | None]], list[Diagnostic], list[dict[str, object]]]:
    values: list[tuple[Fence, object | None]] = []
    diagnostics: list[Diagnostic] = []
    skipped: list[dict[str, object]] = []
    for fence in index.fences:
        if fence.language == "json":
            value, error = strict_json_loads(fence.content)
            if error:
                duplicate = error.startswith("JSON 对象存在重复键")
                diagnostics.append(
                    Diagnostic(
                        code="duplicate-json-key" if duplicate else "invalid-json",
                        severity="error",
                        path=fence.path,
                        line=_line_for_duplicate_key(fence, error) if duplicate else fence.line,
                        column=1,
                        message=error,
                        details={"fence_line": fence.line},
                    )
                )
            values.append((fence, value))
        elif fence.language in {"jsonc", "yaml", "yml"}:
            skipped.append(
                {
                    "path": fence.path,
                    "line": fence.line,
                    "language": fence.language,
                    "reason": "本批只做 JSON 结构预检，未支持该格式",
                }
            )
    return values, diagnostics, skipped


def validate_examples(index: SpecIndex) -> ExampleValidation:
    values, diagnostics, skipped = _json_fence_values(index)
    json_fences = {(fence.path, fence.line): value for fence, value in values}
    readme_version = index.protocol_version

    protocol_doc = next(
        (document for document in index.documents if document.path == "03-protocol.md"), None
    )
    if protocol_doc is not None:
        pending: tuple[Fence, dict[str, object]] | None = None
        for fence in protocol_doc.fences:
            if fence.language != "json":
                continue
            value = json_fences.get((fence.path, fence.line))
            if value is None:
                continue
            if not isinstance(value, dict):
                diagnostics.append(
                    Diagnostic(
                        code="invalid-rpc-example",
                        severity="error",
                        path=fence.path,
                        line=fence.line,
                        column=1,
                        message="第 03 章的请求和响应示例必须是 JSON 对象",
                    )
                )
                continue
            is_request = "method" in value
            is_response = "result" in value or "error" in value
            if not is_request and not is_response:
                diagnostics.append(
                    Diagnostic(
                        code="invalid-rpc-example",
                        severity="error",
                        path=fence.path,
                        line=fence.line,
                        column=1,
                        message="JSON-RPC 报文缺少 method、result 或 error",
                    )
                )
                continue
            if value.get("jsonrpc") != "2.0":
                diagnostics.append(
                    Diagnostic(
                        code="invalid-jsonrpc-version",
                        severity="error",
                        path=fence.path,
                        line=fence.line,
                        column=1,
                        message="请求或响应 jsonrpc 必须等于 2.0",
                    )
                )
            if "id" not in value:
                diagnostics.append(
                    Diagnostic(
                        code="missing-rpc-id",
                        severity="error",
                        path=fence.path,
                        line=fence.line,
                        column=1,
                        message="请求和响应必须包含 JSON-RPC id",
                    )
                )

            if is_request:
                if pending is not None:
                    diagnostics.append(
                        Diagnostic(
                            code="missing-rpc-response",
                            severity="error",
                            path=pending[0].path,
                            line=pending[0].line,
                            column=1,
                            message="请求示例后缺少对应响应示例",
                        )
                    )
                pending = (fence, value)
                if value.get("method") == "memory/initialize":
                    params = value.get("params")
                    requested = params.get("protocol_version") if isinstance(params, dict) else None
                    if requested != readme_version:
                        diagnostics.append(
                            Diagnostic(
                                code="readme-version-mismatch",
                                severity="error",
                                path=fence.path,
                                line=fence.line,
                                column=1,
                                message=(
                                    f"initialize 示例版本 {requested!r} "
                                    f"与 README 协议版本 {readme_version!r} 不一致"
                                ),
                            )
                        )
                continue

            has_result = "result" in value
            has_error = "error" in value
            if has_result == has_error:
                diagnostics.append(
                    Diagnostic(
                        code="result-error-exclusivity",
                        severity="error",
                        path=fence.path,
                        line=fence.line,
                        column=1,
                        message="响应必须且只能包含 result 或 error 之一",
                    )
                )
            if pending is None:
                diagnostics.append(
                    Diagnostic(
                        code="missing-rpc-request",
                        severity="error",
                        path=fence.path,
                        line=fence.line,
                        column=1,
                        message="响应示例前缺少对应请求示例",
                    )
                )
                continue
            _request_fence, request = pending
            pending = None
            request_id = request.get("id")
            response_id = value.get("id")
            if "id" in request and "id" in value and request_id != response_id:
                diagnostics.append(
                    Diagnostic(
                        code="rpc-id-mismatch",
                        severity="error",
                        path=fence.path,
                        line=fence.line,
                        column=1,
                        message=f"响应 id {response_id!r} 与请求 id {request_id!r} 不一致",
                    )
                )
            if request.get("method") == "memory/initialize":
                params = request.get("params")
                requested = params.get("protocol_version") if isinstance(params, dict) else None
                if has_result and isinstance(value.get("result"), dict):
                    announced = value["result"].get("protocol_version")
                    if requested != announced:
                        diagnostics.append(
                            Diagnostic(
                                code="initialize-version-mismatch",
                                severity="error",
                                path=fence.path,
                                line=fence.line,
                                column=1,
                                message=(
                                    f"initialize 响应版本 {announced!r} "
                                    f"与请求版本 {requested!r} 不一致"
                                ),
                            )
                        )
                    if announced != readme_version:
                        diagnostics.append(
                            Diagnostic(
                                code="readme-version-mismatch",
                                severity="error",
                                path=fence.path,
                                line=fence.line,
                                column=1,
                                message=(
                                    f"initialize 响应版本 {announced!r} "
                                    f"与 README 协议版本 {readme_version!r} 不一致"
                                ),
                            )
                        )
        if pending is not None:
            diagnostics.append(
                Diagnostic(
                    code="missing-rpc-response",
                    severity="error",
                    path=pending[0].path,
                    line=pending[0].line,
                    column=1,
                    message="最后一个请求示例缺少对应响应示例",
                )
            )

    return ExampleValidation(
        diagnostics=sort_diagnostics(diagnostics),
        checked_json_fences=len(values),
        skipped=skipped,
    )
