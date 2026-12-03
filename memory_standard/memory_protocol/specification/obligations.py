from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from .models import Clause, SpecIndex

OBLIGATION_PATTERN = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
MANDATORY_STRENGTHS = {"must", "must_not"}

REQUIRED_FIELDS = [
    "obligation",
    "clause",
    "summary",
    "subject",
    "strength",
    "mandatory",
    "roles",
    "bindings",
    "requires_capabilities",
    "applies_when",
    "preconditions",
    "input",
    "observation_points",
    "criterion",
    "expected",
    "allowed_results",
    "forbidden_side_effects",
    "verification_methods",
    "evidence_sources",
    "cases",
]


def supplemental_case_id(clause_code: str) -> str:
    return f"T-{clause_code}-1"


def supplemental_case_ids(index: SpecIndex) -> dict[str, str]:
    """Stable IDs for clauses that lack a same-number case in chapter 07.

    These are declared supplementary cases, not silently relabelled mandatory
    cases. Their vectors and evidence must still be supplied before pass.
    """
    with_case = {case.clause for case in index.cases}
    return {
        clause.code: supplemental_case_id(clause.code)
        for clause in index.clauses
        if clause.code not in with_case
    }


def _strengths(text: str) -> list[str]:
    result: list[str] = []
    if "**禁止**" in text or "禁止" in text or "不得" in text:
        result.append("must_not")
    if "**必须**" in text or "必须" in text:
        result.append("must")
    if "**不应当**" in text or "不应当" in text:
        result.append("should_not")
    elif "**应当**" in text or "应当" in text:
        result.append("should")
    if "**可以**" in text or "可以" in text:
        result.append("may")
    return result or ["must"]


def _subjects(text: str) -> list[str]:
    mapping = [
        ("平台发布方", "platform_publisher"),
        ("标准发布方", "standard_publisher"),
        ("词表发布方", "vocabulary_publisher"),
        ("接入审查方", "acceptance_reviewer"),
        ("Host", "host"),
        ("Client", "client"),
        ("用户", "user"),
        ("实现方", "implementation_provider"),
        ("实现", "implementation"),
    ]
    result = [label for term, label in mapping if term.lower() in text.lower()]
    if not result:
        result = ["implementation"]
    return list(dict.fromkeys(result))


def _roles(clause: Clause) -> list[str]:
    if clause.code == "CF-01":
        return ["device_host"]
    if clause.code == "CF-02":
        return ["cloud_host"]
    if clause.code in {"CF-03", "CF-04"}:
        return ["acceptance_reviewer"]
    if clause.code in {"CF-05", "CF-06", "CF-07"}:
        return ["standard_publisher"]
    if clause.code in {"CF-08"}:
        return ["device_host", "cloud_host", "client"]
    if clause.code == "CF-09":
        return ["platform_publisher", "acceptance_reviewer"]
    if clause.code in {"BD-18", "BD-21", "BD-24"}:
        return ["platform_publisher"]
    if clause.code in {"BD-22"}:
        return ["implementation_provider"]
    if clause.code in {"BD-23"}:
        return ["platform_publisher", "acceptance_reviewer"]
    if clause.code == "CV-04":
        return ["vocabulary_publisher"]
    result: list[str] = []
    lowered = clause.text.lower()
    if "host" in lowered or "宿主" in lowered:
        result.extend(["device_host", "cloud_host"])
    if "client" in lowered or "应用" in clause.text or "助手" in clause.text:
        result.append("client")
    if "平台发布方" in clause.text:
        result.append("platform_publisher")
    if "标准发布方" in clause.text:
        result.append("standard_publisher")
    if "接入审查方" in clause.text:
        result.append("acceptance_reviewer")
    if "词表发布方" in clause.text:
        result.append("vocabulary_publisher")
    if not result:
        result = ["implementation_provider"]
    return list(dict.fromkeys(result))


def _bindings(clause: Clause) -> list[str]:
    if clause.code in {"BD-01", "BD-02", "BD-03", "BD-19", "CF-01"}:
        return ["ipc"]
    if clause.code in {"BD-04", "BD-05"}:
        return ["mcp"]
    if clause.code in {"BD-06", "BD-07", "BD-08", "BD-09"}:
        return ["cross_device"]
    if clause.code == "BD-10":
        return ["cross_device", "https"]
    if clause.code in {"BD-14", "BD-15", "BD-16", "BD-17", "CF-02"}:
        return ["https"]
    return ["ipc", "https", "cross_device", "mcp"]


def _capabilities(clause: Clause) -> list[str]:
    if clause.code in {f"BH-{number}" for number in range(11, 18)}:
        return ["sync"]
    if clause.code in {"DM-08", "DM-09", "DM-10", "DM-11", "DM-15"}:
        return ["portability"]
    if clause.code in {"BD-04", "BD-05"}:
        return ["mcp"]
    if clause.code in {f"BD-0{number}" for number in range(6, 10)}:
        return ["cross_device"]
    result: list[str] = []
    for term, capability in [
        ("sync", "sync"),
        ("同步", "sync"),
        ("portability", "portability"),
        ("迁移", "portability"),
        ("MCP", "mcp"),
        ("跨设备", "cross_device"),
    ]:
        if term.lower() in clause.text.lower():
            result.append(capability)
    return list(dict.fromkeys(result))


def _criterion_family(code: str) -> str:
    prefix = code.split("-", 1)[0]
    return {
        "AR": "architecture",
        "DM": "data_model",
        "PR": "protocol",
        "BH": "behavior",
        "AZ": "authorization",
        "BD": "binding",
        "CF": "conformance",
        "CV": "vocabulary",
    }.get(prefix, "general")


def _verification_family(code: str) -> tuple[list[str], list[str], bool]:
    evidence_codes = {
        "BH-06",
        "BH-13",
        "AZ-13",
        "AZ-15",
        "AZ-16",
        "AZ-18",
        "AZ-22",
        "CF-01",
        "CF-02",
        "DM-09",
        "DM-10",
        "BD-24",
    }
    if code in evidence_codes:
        return (
            ["evidence_review", "runtime_trace"],
            ["独立审计材料", "脱敏运行记录", "版本化配置或平台证据"],
            True,
        )
    if code in {"BD-18", "BD-19", "BD-20", "BD-21", "BD-23", "CF-05", "CF-06", "CF-07", "CF-09"}:
        return (
            ["artifact_review", "black_box"],
            ["版本化声明、绑定映射或配置", "独立实测记录", "规范包摘要与矩阵"],
            True,
        )
    if code in {"AZ-20", "AZ-21", "AZ-22"}:
        return (
            ["client_adapter", "evidence_review"],
            ["受控 Client 的关联事件、期限与清理记录", "受托处理配置证据"],
            True,
        )
    return (
        ["black_box", "schema_validation"],
        ["脱敏请求/响应", "后续状态或管理操作记录", "版本化向量运行证据"],
        False,
    )


def _base_obligation(clause: Clause, case_ids: list[str]) -> dict[str, Any]:
    strengths = _strengths(clause.text)
    mandatory = any(item in MANDATORY_STRENGTHS for item in strengths)
    methods, evidence_sources, evidence_review = _verification_family(clause.code)
    family = _criterion_family(clause.code)
    return {
        "obligation": clause.code.lower(),
        "clause": clause.code,
        "summary": clause.text.splitlines()[0][:240],
        "subject": _subjects(clause.text),
        "strength": strengths[0] if len(strengths) == 1 else "mixed",
        "normative_strengths": strengths,
        "mandatory": mandatory,
        "roles": _roles(clause),
        "bindings": _bindings(clause),
        "requires_capabilities": _capabilities(clause),
        "applies_when": "按条款前提，以及实现声明的角色、绑定和启用能力适用",
        "preconditions": [
            "固定实现版本、协议版本、角色、绑定与启用能力",
            "按条款原文建立最小前置状态；未建立前置条件时记未验证",
            f"判据族: {family}",
        ],
        "input": "按条款最小复现构造的合成请求、管理操作、声明或证据材料",
        "observation_points": [
            "规定层级的响应或错误",
            "可观察的后续状态与禁止副作用",
            "所需证据来源与版本摘要",
        ],
        "criterion": clause.text,
        "expected": clause.text,
        "allowed_results": ["criterion 明确允许的响应、状态或证据结论"],
        "forbidden_side_effects": [
            "criterion 未允许的业务数据、授权、索引或关系变更",
            "超出规定层级的错误或未授权信息披露",
        ],
        "verification_methods": methods,
        "evidence_sources": evidence_sources,
        "evidence_review": evidence_review,
        "cases": sorted(set(case_ids)),
        "source": {"path": clause.path, "line": clause.line, "section": clause.section},
        "split": "base",
    }


def _special_obligation(
    clause: Clause,
    *,
    obligation: str,
    summary: str,
    subject: list[str],
    roles: list[str],
    bindings: list[str],
    preconditions: list[str],
    input_text: str,
    observation_points: list[str],
    expected: str,
    allowed_results: list[str],
    forbidden_side_effects: list[str],
    cases: list[str],
    verification_methods: list[str],
    evidence_sources: list[str],
) -> dict[str, Any]:
    return {
        "obligation": obligation,
        "clause": clause.code,
        "summary": summary,
        "subject": subject,
        "strength": "must",
        "normative_strengths": ["must"],
        "mandatory": True,
        "roles": roles,
        "bindings": bindings,
        "requires_capabilities": [],
        "applies_when": "请求版本协商或 initialize 成功响应出现时",
        "preconditions": preconditions,
        "input": input_text,
        "observation_points": observation_points,
        "criterion": clause.text,
        "expected": expected,
        "allowed_results": allowed_results,
        "forbidden_side_effects": forbidden_side_effects,
        "verification_methods": verification_methods,
        "evidence_sources": evidence_sources,
        "evidence_review": False,
        "cases": cases,
        "source": {"path": clause.path, "line": clause.line, "section": clause.section},
        "split": "curated",
    }


def _special_obligations(clause: Clause, case_ids: list[str]) -> list[dict[str, Any]]:
    if clause.code == "PR-02":
        common = ["Host 与 Client 已完成绑定层认证", "initialize 请求携带明确的 protocol_version"]
        return [
            _special_obligation(
                clause,
                obligation="pr-02-host-unsupported-version",
                summary="Host 拒绝不支持的协议版本，并公布 supported_versions",
                subject=["Host"],
                roles=["device_host", "cloud_host"],
                bindings=["ipc", "https", "cross_device", "mcp"],
                preconditions=common,
                input_text="客户端使用 Host 不支持的 protocol_version 发起 memory/initialize",
                observation_points=[
                    "调用级错误 unsupported_version",
                    "error.data.supported_versions 为字符串数组",
                    "是否建立会话",
                ],
                expected="返回 unsupported_version 和 supported_versions，且不建立会话",
                allowed_results=[
                    "错误码 unsupported_version，supported_versions 为字符串数组"
                ],
                forbidden_side_effects=["建立会话", "执行任何业务调用", "写入记忆或授权"],
                cases=case_ids,
                verification_methods=["black_box"],
                evidence_sources=["脱敏握手请求/响应", "会话创建状态或响应头"],
            ),
            _special_obligation(
                clause,
                obligation="pr-02-client-common-version-retry",
                summary="存在共同版本时 Client 选择共同版本重新 initialize",
                subject=["Client"],
                roles=["client"],
                bindings=["ipc", "https", "cross_device", "mcp"],
                preconditions=[
                    "Client 首先请求的版本不被支持",
                    "所得 supported_versions 与 Client 支持版本有交集",
                ],
                input_text="Client 收到 unsupported_version 及 supported_versions",
                observation_points=[
                    "下一次 initialize 的 protocol_version",
                    "成功前是否调用业务方法",
                ],
                expected="选择共同版本重新 initialize，成功前不调用其它方法",
                allowed_results=["使用共同版本握手成功；一次或多次合法重试均不调用业务方法"],
                forbidden_side_effects=["使用非共同版本声称成功", "成功前调用业务方法"],
                cases=case_ids,
                verification_methods=["client_adapter", "runtime_trace"],
                evidence_sources=["Client 请求序列", "Host 独立记录"],
            ),
            _special_obligation(
                clause,
                obligation="pr-02-client-no-common-version-stop",
                summary="无共同版本时 Client 终止本次连接，不调用业务方法",
                subject=["Client"],
                roles=["client"],
                bindings=["ipc", "https", "cross_device", "mcp"],
                preconditions=[
                    "Client 首先请求的版本不被支持",
                    "supported_versions 与 Client 支持版本没有交集",
                ],
                input_text="Client 收到 unsupported_version 及无交集的 supported_versions",
                observation_points=["连接是否终止", "是否发起业务请求"],
                expected="终止本次连接，不调用任何业务方法",
                allowed_results=["连接关闭或明确停止；无业务调用"],
                forbidden_side_effects=["选择其它 Host 自动重试", "发起业务调用"],
                cases=case_ids,
                verification_methods=["client_adapter", "runtime_trace"],
                evidence_sources=["Client 生命周期事件", "Host 请求记录"],
            ),
        ]
    if clause.code == "PR-17":
        return [
            _special_obligation(
                clause,
                obligation="pr-17-response-fields",
                summary="initialize 成功响应必填字段与类型齐全",
                subject=["Host"],
                roles=["device_host", "cloud_host"],
                bindings=["ipc", "https", "cross_device", "mcp"],
                preconditions=["initialize 版本协商成功"],
                input_text="成功 initialize 响应",
                observation_points=["所有规定字段、类型与数值范围", "token_counter 定义与样例"],
                expected="PR-17 要求的必填字段齐全、类型正确且约定值域成立",
                allowed_results=["符合 PR-17 字段、类型和值域的响应"],
                forbidden_side_effects=["缺少必填字段仍建立成功会话", "使用非正秒数或限制值"],
                cases=["T-PR-17-1"],
                verification_methods=["schema_validation", "black_box"],
                evidence_sources=["版本化响应样例", "字段诊断"],
            ),
            _special_obligation(
                clause,
                obligation="pr-17-limits-defaults",
                summary="limits 必填且默认预算不超过最大值",
                subject=["Host"],
                roles=["device_host", "cloud_host"],
                bindings=["ipc", "https", "cross_device", "mcp"],
                preconditions=["initialize 成功并公布 limits"],
                input_text="initialize 成功响应中的 limits 对象",
                observation_points=[
                    "八个整数限制",
                    "default_items/max_items",
                    "default_tokens/max_tokens",
                ],
                expected="八个整数字段均为正整数，默认值不超过对应最大值",
                allowed_results=["所有字段存在、正整数且默认值不超过最大值"],
                forbidden_side_effects=["超限配置仍建立会话", "以省略字段逃避限制"],
                cases=["T-PR-17-1"],
                verification_methods=["schema_validation", "black_box"],
                evidence_sources=["initialize 响应与逐字段变异结果"],
            ),
            _special_obligation(
                clause,
                obligation="pr-17-sync-max-seconds",
                summary="sync_max_seconds 按是否启用 sync 必须出现或省略",
                subject=["Host"],
                roles=["device_host", "cloud_host"],
                bindings=["ipc", "https", "cross_device"],
                preconditions=["已固定实现是否启用同步能力"],
                input_text="同一实现的 initialize 成功响应，分别在声明 sync 与未声明 sync 时观察",
                observation_points=["结果中的 sync_max_seconds", "能力声明"],
                expected="启用同步时必须为最大期限返回正整数；单机未启用时必须省略",
                allowed_results=["启用 sync 时正整数；未启用 sync 时字段不存在"],
                forbidden_side_effects=["启用同步却省略期限", "单机响应伪造同步期限"],
                cases=["T-PR-17-2"],
                verification_methods=["schema_validation", "black_box"],
                evidence_sources=["两种能力配置下的脱敏握手响应"],
            ),
        ]
    return [_base_obligation(clause, case_ids)]


def build_obligation_table(index: SpecIndex, version: str) -> dict[str, Any]:
    clauses_by_code = {clause.code: clause for clause in index.clauses}
    cases_by_clause: dict[str, list[str]] = defaultdict(list)
    for case in index.cases:
        cases_by_clause[case.clause].append(case.case_id)

    special_first: list[dict[str, Any]] = []
    ordinary: list[dict[str, Any]] = []
    for clause in index.clauses:
        clause_cases = sorted(set(cases_by_clause.get(clause.code, [])))
        if not clause_cases:
            clause_cases = [supplemental_case_id(clause.code)]
        entries = _special_obligations(
            clause, clause_cases
        )
        if entries and entries[0]["split"] == "curated":
            special_first.extend(entries)
        else:
            ordinary.extend(entries)

    obligations = special_first + ordinary
    return {
        "format": "memory-obligations/1",
        "protocol_version": version,
        "subject_roles": [
            "device_host",
            "cloud_host",
            "client",
            "platform_publisher",
            "standard_publisher",
            "vocabulary_publisher",
            "acceptance_reviewer",
            "implementation_provider",
            "implementation",
            "host",
            "user",
        ],
        "review_status": (
            "draft structured coverage derived from normative clauses; "
            "stable publication requires standard publisher approval"
        ),
        "id_policy": (
            "Obligation ids are stable slugs. A changed meaning gets a new id; "
            "an old id is never reused for another obligation. Base ids are "
            "clause lowercase; curated splits use descriptive suffixes."
        ),
        "clauses_covered": sorted({item["clause"] for item in obligations}),
        "obligations": obligations,
        "known_clauses": sorted(clauses_by_code),
    }


def write_obligation_assets(root: Path, version: str, index: SpecIndex) -> Path:
    target = root / "obligations" / f"obligations-{version}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    value = build_obligation_table(index, version)
    target.write_text(
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    return target


def load_obligation_table(package: Path, version: str | None = None) -> dict[str, Any]:
    directory = package / "obligations"
    if version:
        path = directory / f"obligations-{version}.json"
    else:
        paths = sorted(directory.glob("obligations-*.json"))
        if len(paths) != 1:
            raise ValueError(f"期望一个义务表，实际找到 {len(paths)} 个")
        path = paths[0]
    return json.loads(path.read_text(encoding="utf-8"))


def validate_obligation_table(
    table: dict[str, Any],
    *,
    clause_codes: set[str] | None = None,
    case_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    obligations = table.get("obligations")
    if not isinstance(obligations, list):
        return [{"code": "missing-obligations", "message": "义务表缺少 obligations 数组"}]
    seen: set[str] = set()
    by_obligation: dict[str, dict[str, Any]] = {}
    covered_clauses: set[str] = set()
    for index, item in enumerate(obligations):
        if not isinstance(item, dict):
            errors.append({"code": "obligation-not-object", "index": index})
            continue
        identifier = item.get("obligation")
        if not isinstance(identifier, str) or not OBLIGATION_PATTERN.fullmatch(identifier):
            errors.append(
                {
                    "code": "invalid-obligation-id",
                    "index": index,
                    "obligation": identifier,
                    "message": "标识不符合 CF-05 规定的稳定 slug 格式",
                }
            )
            continue
        if identifier in seen:
            errors.append(
                {
                    "code": "duplicate-obligation-id",
                    "obligation": identifier,
                    "message": "义务标识必须唯一",
                }
            )
        seen.add(identifier)
        by_obligation[identifier] = item
        covered_clauses.add(str(item.get("clause")))
        for field in REQUIRED_FIELDS:
            if field not in item:
                errors.append(
                    {
                        "code": "missing-obligation-field",
                        "obligation": identifier,
                        "field": field,
                    }
                )
                continue
            value = item[field]
            if field in {
                "subject",
                "roles",
                "bindings",
                "preconditions",
                "observation_points",
                "allowed_results",
                "forbidden_side_effects",
                "verification_methods",
                "evidence_sources",
            }:
                if not isinstance(value, list) or not value:
                    errors.append(
                        {
                            "code": "empty-obligation-field",
                            "obligation": identifier,
                            "field": field,
                        }
                    )
            elif field not in {
                "mandatory",
                "requires_capabilities",
                "cases",
                "evidence_review",
            } and (not isinstance(value, str) or not value.strip()):
                errors.append(
                    {
                        "code": "empty-obligation-field",
                        "obligation": identifier,
                        "field": field,
                    }
                )
        if clause_codes is not None and item.get("clause") not in clause_codes:
            errors.append(
                {
                    "code": "obligation-unknown-clause",
                    "obligation": identifier,
                    "clause": item.get("clause"),
                }
            )
        if case_ids is not None:
            missing_cases = sorted(set(item.get("cases", [])) - case_ids)
            if missing_cases:
                errors.append(
                    {
                        "code": "obligation-unknown-case",
                        "obligation": identifier,
                        "cases": missing_cases,
                    }
                )
    if clause_codes is not None:
        missing_clauses = sorted(clause_codes - covered_clauses)
        if missing_clauses:
            errors.append(
                {
                    "code": "uncovered-clauses",
                    "clauses": missing_clauses,
                    "message": "存在没有任何可判定义务的条款",
                }
            )
    return errors


def coverage_report(package: Path, index: SpecIndex) -> dict[str, Any]:
    version = index.protocol_version
    if not version:
        raise ValueError("标准缺少协议版本")
    table = load_obligation_table(package, version)
    obligations = table["obligations"]
    standard_case_ids = {case.case_id for case in index.cases}
    supplementary = supplemental_case_ids(index)
    supplemental_ids = set(supplementary.values())
    case_ids = standard_case_ids | supplemental_ids
    clause_codes = {clause.code for clause in index.clauses}
    validation_errors = validate_obligation_table(
        table, clause_codes=clause_codes, case_ids=case_ids
    )

    mandatory = [item for item in obligations if item.get("mandatory")]
    mandatory_with_cases = [item for item in mandatory if item.get("cases")]
    no_case = [item for item in mandatory if not item.get("cases")]
    case_to_obligations: dict[str, list[str]] = defaultdict(list)
    for item in obligations:
        for case_id in item.get("cases", []):
            case_to_obligations[case_id].append(item["obligation"])
    orphan_cases = sorted(case_ids - set(case_to_obligations))
    multi = {
        case_id: sorted(ids)
        for case_id, ids in sorted(case_to_obligations.items())
        if len(ids) > 1
    }

    rows = []
    for item in obligations:
        rows.append(
            {
                "obligation": item["obligation"],
                "clause": item["clause"],
                "subject": item.get("subject", []),
                "strength": item.get("strength"),
                "mandatory": item.get("mandatory"),
                "roles": item.get("roles", []),
                "bindings": item.get("bindings", []),
                "requires_capabilities": item.get("requires_capabilities", []),
                "verification_methods": item.get("verification_methods", []),
                "evidence_sources": item.get("evidence_sources", []),
                "cases": sorted(item.get("cases", [])),
                "case_coverage": "linked_case" if item.get("cases") else "no_linked_case",
                "source": item.get("source"),
            }
        )

    vector_catalog_path = package / "vectors" / "mandatory-cases.json"
    vector_gaps: list[dict[str, Any]] = []
    vector_summary: dict[str, Any] = {"available": False}
    if vector_catalog_path.exists():
        vector_catalog = json.loads(vector_catalog_path.read_text(encoding="utf-8"))
        case_entries = vector_catalog.get("cases", [])
        standard_entries = [
            entry for entry in case_entries if entry.get("origin") != "supplemental"
        ]
        with_vector_standard = [
            entry for entry in standard_entries if entry.get("vector_ids")
        ]
        with_test_evidence = [
            entry for entry in standard_entries if entry.get("test_evidence")
        ]
        with_direct_evidence = [
            entry
            for entry in standard_entries
            if entry.get("vector_ids")
            or (
                entry.get("test_evidence")
                and entry.get("evidence_quality") != "partial"
            )
        ]
        with_partial_evidence = [
            entry
            for entry in standard_entries
            if entry.get("test_evidence")
            and entry.get("evidence_quality") == "partial"
        ]
        with_any_evidence = [
            entry
            for entry in standard_entries
            if entry.get("vector_ids") or entry.get("test_evidence")
        ]
        vector_gaps = [
            {"case_id": entry["case_id"], "clause": entry["clause"]}
            for entry in standard_entries
            if not entry.get("vector_ids")
        ]
        vector_summary = {
            "available": True,
            "standard_cases": len(standard_entries),
            "standard_cases_with_vector": len(with_vector_standard),
            "standard_cases_requiring_vector": len(vector_gaps),
            "standard_cases_with_test_evidence": len(with_test_evidence),
            "standard_cases_with_any_evidence": len(with_any_evidence),
            "standard_cases_with_direct_evidence": len(with_direct_evidence),
            "standard_cases_with_partial_evidence": len(with_partial_evidence),
            "standard_cases_without_evidence": len(standard_entries)
            - len(with_any_evidence),
            "supplemental_cases": vector_catalog.get("supplemental_case_count", 0),
            "supplemental_cases_with_vector": sum(
                bool(entry.get("vector_ids"))
                for entry in case_entries
                if entry.get("origin") == "supplemental"
            ),
        }

    return {
        "protocol_version": version,
        "source": str(index.root),
        "package": str(package),
        "counts": {
            "clauses": len(clause_codes),
            "clauses_with_obligations": len({item["clause"] for item in obligations}),
            "obligations": len(obligations),
            "mandatory_obligations": len(mandatory),
            "mandatory_with_linked_case": len(mandatory_with_cases),
            "mandatory_without_linked_case": len(no_case),
            "obligations_without_case": len([item for item in obligations if not item["cases"]]),
            "standard_case_ids": len(standard_case_ids),
            "supplemental_case_ids": len(supplemental_ids),
            "case_ids": len(case_ids),
            "cases_linked_to_obligation": len(case_to_obligations),
            "orphan_case_ids": len(orphan_cases),
        },
        "dimensions": {
            "roles": sorted(
                {
                    role
                    for item in obligations
                    for role in item.get("roles", [])
                }
            ),
            "bindings": sorted(
                {
                    binding
                    for item in obligations
                    for binding in item.get("bindings", [])
                }
            ),
            "capabilities": sorted(
                {
                    capability
                    for item in obligations
                    for capability in item.get("requires_capabilities", [])
                }
            ),
            "operations": ["memory/initialize", "memory/write", "memory/recall", "memory/forget"],
        },
        "disclaimer": (
            "关联到用例不代表用例通过或实际覆盖。必须由独立执行器跑出有效证据；"
            "编号、用例或 Schema 均不能单独证明合规。"
        ),
        "validation_errors": validation_errors,
        "vector_coverage": vector_summary,
        "gaps": {
            "mandatory_obligations_without_linked_case": [
                {"obligation": item["obligation"], "clause": item["clause"]}
                for item in no_case
            ],
            "orphan_case_ids": orphan_cases,
            "standard_cases_requiring_vector": vector_gaps,
            "standard_cases_without_any_evidence": [
                {"case_id": entry["case_id"], "clause": entry["clause"]}
                for entry in standard_entries
                if not entry.get("vector_ids") and not entry.get("test_evidence")
            ],
            "standard_cases_with_only_partial_evidence": [
                {"case_id": entry["case_id"], "clause": entry["clause"]}
                for entry in with_partial_evidence
            ],
        },
        "many_to_many_cases": multi,
        "obligations": rows,
    }


def summarize_coverage(report: dict[str, Any]) -> str:
    counts = report["counts"]
    lines = [
        f"义务覆盖：{counts['clauses_with_obligations']}/{counts['clauses']} 条款、"
        f"{counts['obligations']} 条义务，其中强制义务 {counts['mandatory_obligations']}，"
        f"有关联用例 {counts['mandatory_with_linked_case']}，"
        f"缺关联用例 {counts['mandatory_without_linked_case']}。",
        report["disclaimer"],
    ]
    if report["validation_errors"]:
        lines.append(f"覆盖表校验错误：{len(report['validation_errors'])}")
        for error in report["validation_errors"][:20]:
            lines.append(f"- {error}")
    if report["gaps"]["mandatory_obligations_without_linked_case"]:
        lines.append("缺关联用例的强制义务：")
        for item in report["gaps"]["mandatory_obligations_without_linked_case"]:
            lines.append(f"- {item['obligation']} ({item['clause']})")
    if report["many_to_many_cases"]:
        lines.append(
            f"多对多关联：{len(report['many_to_many_cases'])} 个用例关联多个义务。"
        )
    vector = report.get("vector_coverage", {})
    if vector.get("available"):
        lines.append(
            "用例级 vector 映射："
            f"{vector['standard_cases_with_vector']}/{vector['standard_cases']} "
            "标准用例；"
            f"{vector['supplemental_cases_with_vector']}/"
            f"{vector['supplemental_cases']} 补充声明有 vector。"
        )
        lines.append(
            "用例证据链接："
            f"{vector.get('standard_cases_with_any_evidence', 0)}/"
            f"{vector['standard_cases']} 个标准用例有链接；其中直接证据 "
            f"{vector.get('standard_cases_with_direct_evidence', 0)}，仅部分/helper "
            f"{vector.get('standard_cases_with_partial_evidence', 0)}，无链接 "
            f"{vector.get('standard_cases_without_evidence', 0)} 个。"
        )
        if vector.get("standard_cases_with_partial_evidence"):
            lines.append(
                "部分证据不代表该用例通过：helper 未接入 Host 端到端、静态检查或"
                "仅覆盖子集；不得作为稳定发布依据。"
            )
        if vector["standard_cases_requiring_vector"]:
            lines.append(
                f"待执行标准用例：{vector['standard_cases_requiring_vector']} 个；"
                "编号/义务关联不等同实际覆盖。"
            )
    return "\n".join(lines) + "\n"
