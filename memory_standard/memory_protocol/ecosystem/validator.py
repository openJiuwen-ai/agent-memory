from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .. import __version__
from ..conformance.report import build_report, validate_report, write_report_files
from ..specification.schema_validation import validate_document


def sha256_json(value: Any) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _check(
    identifier: str,
    status: str,
    *,
    domain: str,
    expected: Any,
    actual: Any,
    reason: str,
    evidence: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": identifier,
        "status": status,
        "domain": domain,
        "expected": expected,
        "actual": actual,
        "reason": reason,
        "evidence": evidence or [],
    }


def _schema_issue(prefix: str, document: Any, kind: str) -> dict[str, Any]:
    issues = []
    for error in validate_document(kind, document).errors:
        issues.append(
            {
                "pointer": error.details.get("pointer", ""),
                "message": error.message,
            }
        )
    return issues


def _exact(left: Any, right: Any) -> bool:
    return left == right


def precheck(
    profile: dict[str, Any],
    declaration: dict[str, Any],
    *,
    requested_protocol_version: str | None = None,
    exchange_details: dict[str, dict[str, Any]] | None = None,
    package_digest: str | None = None,
) -> dict[str, Any]:
    """Compare a BD-21 profile and a BD-22 implementation declaration.

    This never issues an implementation compliance or ecosystem pass. It only
    establishes whether the declarations can select the same test target.
    """
    checks: list[dict[str, Any]] = []
    blockers: list[dict[str, Any]] = []
    warnings: list[str] = []
    missing_evidence: list[str] = []

    profile_errors = _schema_issue("profile", profile, "platform-profile")
    if profile_errors:
        checks.append(
            _check(
                "profile-schema",
                "fail",
                domain="platform_profile",
                expected="BD-21 必填字段、类型与取值完整",
                actual=profile_errors,
                reason="平台接入规范结构不合格",
            )
        )
        blockers.append(
            {
                "domain": "platform_profile",
                "reason": "平台接入规范缺少字段或无具体映射",
                "issues": profile_errors,
            }
        )
    else:
        checks.append(
            _check(
                "profile-schema",
                "pass",
                domain="platform_profile",
                expected="BD-21 schema",
                actual="valid",
                reason="平台接入规范字段完整",
            )
        )
    declaration_errors = _schema_issue(
        "declaration", declaration, "implementation-declaration"
    )
    if declaration_errors:
        checks.append(
            _check(
                "implementation-schema",
                "fail",
                domain="implementation_declaration",
                expected="BD-22 必填字段、类型与取值完整",
                actual=declaration_errors,
                reason="实现声明结构不合格",
            )
        )
        blockers.append(
            {
                "domain": "implementation_declaration",
                "reason": "实现声明缺少字段或声明了非法值",
                "issues": declaration_errors,
            }
        )
    else:
        checks.append(
            _check(
                "implementation-schema",
                "pass",
                domain="implementation_declaration",
                expected="BD-22 schema",
                actual="valid",
                reason="实现声明字段完整",
            )
        )

    if blockers:
        return {
            "status": "fail",
            "checks": checks,
            "blockers": blockers,
            "warnings": warnings,
            "missing_evidence": missing_evidence,
            "selected_protocol_version": None,
            "profile_digest": sha256_json(profile),
            "implementation_digest": sha256_json(declaration),
            "precheck_only": True,
        }

    def require_equal(
        identifier: str,
        expected: Any,
        actual: Any,
        *,
        domain: str,
        reason: str,
    ) -> None:
        passed = _exact(expected, actual)
        checks.append(
            _check(
                identifier,
                "pass" if passed else "fail",
                domain=domain,
                expected=expected,
                actual=actual,
                reason=reason if not passed else "精确匹配",
            )
        )
        if not passed:
            blockers.append(
                {
                    "domain": domain,
                    "reason": reason,
                    "expected": expected,
                    "actual": actual,
                }
            )

    require_equal(
        "profile-id-version",
        [declaration.get("profile_id"), declaration.get("profile_version")],
        [profile["profile_id"], profile["profile_version"]],
        domain="ecosystem_access",
        reason="声明申请的目标接入规范标识/版本与平台规范不一致",
    )
    require_equal(
        "role",
        declaration["role"],
        profile["role"],
        domain="ecosystem_access",
        reason="角色不匹配",
    )
    require_equal(
        "binding",
        declaration["binding"],
        profile["binding"],
        domain="ecosystem_access",
        reason="绑定不匹配",
    )
    require_equal(
        "binding-spec",
        declaration["binding_spec"],
        profile["binding_spec"],
        domain="ecosystem_access",
        reason="绑定规范标识、版本或地址不匹配",
    )
    common = sorted(
        set(profile["protocol_versions"]) & set(declaration["protocol_versions"])
    )
    selected = None
    if requested_protocol_version is not None:
        if requested_protocol_version in common:
            selected = requested_protocol_version
        else:
            checks.append(
                _check(
                    "protocol-version",
                    "fail",
                    domain="ecosystem_access",
                    expected=f"共同版本包含 {requested_protocol_version}",
                    actual=common,
                    reason="请求的协议版本不在双方共同版本中",
                )
            )
            blockers.append(
                {
                    "domain": "ecosystem_access",
                    "reason": "请求的协议版本不在双方共同版本中",
                    "requested": requested_protocol_version,
                    "common": common,
                }
            )
    elif common:
        selected = common[-1]
    if selected is None:
        if requested_protocol_version is None:
            checks.append(
                _check(
                    "protocol-version",
                    "fail",
                    domain="ecosystem_access",
                    expected="至少一个共同协议版本",
                    actual=common,
                    reason="双方没有共同协议版本",
                )
            )
            blockers.append(
                {
                    "domain": "ecosystem_access",
                    "reason": "双方没有共同协议版本",
                }
            )
    else:
        checks.append(
            _check(
                "protocol-version",
                "pass",
                domain="ecosystem_access",
                expected="共同版本",
                actual=selected,
                reason="已选定并记录一个共同协议版本",
            )
        )

    missing_operations = sorted(
        set(profile["required_operations"]) - set(declaration["operations"])
    )
    checks.append(
        _check(
            "required-operations",
            "pass" if not missing_operations else "fail",
            domain="ecosystem_access",
            expected=sorted(profile["required_operations"]),
            actual=sorted(declaration["operations"]),
            reason=(
                "实现声明缺少目标要求的方法: " + ", ".join(missing_operations)
                if missing_operations
                else "要求的操作均在实现声明中"
            ),
        )
    )
    if missing_operations:
        blockers.append(
            {
                "domain": "ecosystem_access",
                "reason": "实现声明缺少目标要求的方法",
                "missing_operations": missing_operations,
            }
        )
    missing_capabilities = sorted(
        set(profile["required_capabilities"]) - set(declaration["capabilities"])
    )
    checks.append(
        _check(
            "required-capabilities",
            "pass" if not missing_capabilities else "fail",
            domain="ecosystem_access",
            expected=sorted(profile["required_capabilities"]),
            actual=sorted(declaration["capabilities"]),
            reason=(
                "实现声明缺少目标要求的能力: " + ", ".join(missing_capabilities)
                if missing_capabilities
                else "要求的能力均在实现声明中"
            ),
        )
    )
    if missing_capabilities:
        blockers.append(
            {
                "domain": "ecosystem_access",
                "reason": "实现声明缺少目标要求的能力",
                "missing_capabilities": missing_capabilities,
            }
        )

    undeclared_capabilities = sorted(
        set(declaration.get("exchange_configs", {}))
        - set(declaration["capabilities"])
    )
    checks.append(
        _check(
            "declared-capabilities-complete",
            "pass" if not undeclared_capabilities else "fail",
            domain="ecosystem_access",
            expected=sorted(declaration["capabilities"]),
            actual=sorted(declaration.get("exchange_configs", {})),
            reason=(
                "交换配置暗示了未申报的能力: "
                + ", ".join(undeclared_capabilities)
                if undeclared_capabilities
                else "所有交换配置均对应已申报的附加能力"
            ),
        )
    )
    if undeclared_capabilities:
        blockers.append(
            {
                "domain": "ecosystem_access",
                "reason": "实现声明漏报实际启用的能力",
                "undeclared_capabilities": undeclared_capabilities,
            }
        )

    for capability in ("sync", "portability"):
        if capability not in profile["required_capabilities"]:
            continue
        profile_config = profile["exchange_configs"].get(capability)
        declaration_config = declaration["exchange_configs"].get(capability)
        same = (
            isinstance(profile_config, dict)
            and isinstance(declaration_config, dict)
            and profile_config.get("id") == declaration_config.get("id")
            and profile_config.get("version") == declaration_config.get("version")
        )
        checks.append(
            _check(
                f"exchange-config:{capability}",
                "pass" if same else "fail",
                domain="ecosystem_access",
                expected=profile_config,
                actual=declaration_config,
                reason=(
                    f"{capability} 交换配置标识/版本一致"
                    if same
                    else f"{capability} 交换配置缺失或标识/版本不一致"
                ),
            )
        )
        if not same:
            blockers.append(
                {
                    "domain": "ecosystem_access",
                    "reason": f"{capability} 交换配置缺失或不匹配",
                    "profile": profile_config,
                    "implementation": declaration_config,
                }
            )
        detail = (exchange_details or {}).get(capability)
        if detail is None:
            missing_evidence.append(f"exchange_config_detail:{capability}")
        else:
            required_kind = (
                "sync-exchange-config"
                if capability == "sync"
                else "portability-exchange-config"
            )
            detail_issues = _schema_issue(
                f"exchange_details.{capability}", detail, required_kind
            )
            identity_ok = (
                isinstance(declaration_config, dict)
                and detail.get("id") == declaration_config.get("id")
                and detail.get("version") == declaration_config.get("version")
            )
            if detail_issues or not identity_ok:
                checks.append(
                    _check(
                        f"exchange-config-detail:{capability}",
                        "fail",
                        domain="ecosystem_access",
                        expected="BD-23 交换配置字段与所选 id/version",
                        actual={"issues": detail_issues, "id_version_match": identity_ok},
                        reason=f"{capability} 交换配置细节不完整或不匹配",
                    )
                )
                blockers.append(
                    {
                        "domain": "ecosystem_access",
                        "reason": f"{capability} 交换配置细节不完整",
                    }
                )
            else:
                checks.append(
                    _check(
                        f"exchange-config-detail:{capability}",
                        "pass",
                        domain="ecosystem_access",
                        expected="BD-23 交换配置字段",
                        actual="valid",
                        reason=f"{capability} 交换配置字段完整",
                    )
                )

    status = "fail" if blockers else "pass"
    return {
        "status": status,
        "checks": checks,
        "blockers": blockers,
        "warnings": warnings,
        "missing_evidence": sorted(missing_evidence),
        "selected_protocol_version": selected,
        "profile_digest": sha256_json(profile),
        "implementation_digest": sha256_json(declaration),
        "package_digest": package_digest,
        "precheck_only": True,
        "attribution": (
            "platform_profile"
            if blockers and all(
                item["domain"] == "platform_profile" for item in blockers
            )
            else ("ecosystem_access" if blockers else None)
        ),
    }


def _report_checks(
    profile: dict[str, Any],
    declaration: dict[str, Any],
    report: dict[str, Any] | None,
    *,
    selected_version: str,
    package_digest: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    checks: list[dict[str, Any]] = []
    blockers: list[dict[str, Any]] = []
    missing: list[str] = []
    if report is None:
        checks.append(
            _check(
                "implementation-report",
                "unverified",
                domain="evidence",
                expected="同一实现版本、配置、协议包和绑定的完整合规报告",
                actual="missing",
                reason="缺少实现合规报告",
            )
        )
        missing.append("implementation_report")
        return checks, blockers, missing
    schema_errors = _schema_issue("report", report, "report")
    if schema_errors:
        checks.append(
            _check(
                "implementation-report-schema",
                "unverified",
                domain="evidence",
                expected="report schema",
                actual=schema_errors,
                reason="实现合规报告结构无法校验",
            )
        )
        missing.append("valid_implementation_report")
        return checks, blockers, missing
    checks.append(
        _check(
            "implementation-report-schema",
            "pass",
            domain="evidence",
            expected="report schema",
            actual="valid",
            reason="报告结构可读且字段齐全",
        )
    )
    if report["kind"] != "implementation":
        checks.append(
            _check(
                "implementation-report-kind",
                "unverified",
                domain="evidence",
                expected="implementation",
                actual=report["kind"],
                reason="输入不是实现合规报告",
            )
        )
        missing.append("implementation_report")
        return checks, blockers, missing
    report_consistency_errors = validate_report(report)
    if report_consistency_errors:
        checks.append(
            _check(
                "implementation-report-consistency",
                "unverified",
                domain="evidence",
                expected="可复算的完整报告结论",
                actual=report_consistency_errors,
                reason="实现报告声称的 full/pass 无完整必测用例覆盖或结论不自洽",
            )
        )
        missing.append("valid_implementation_report")
        return checks, blockers, missing
    checks.append(
        _check(
            "implementation-report-consistency",
            "pass",
            domain="evidence",
            expected="可复算的完整报告结论",
            actual="valid",
            reason="报告结论可由其结果重算",
        )
    )
    target = report["target"]
    target_match = (
        target.get("implementation_id") == declaration["implementation_id"]
        and target.get("implementation_version") == declaration["implementation_version"]
        and target.get("role") == declaration["role"]
        and target.get("binding") == declaration["binding"]
        and set(target.get("operations", [])) == set(declaration["operations"])
        and set(target.get("capabilities", [])) == set(declaration["capabilities"])
        and report.get("protocol_version") == selected_version
    )
    checks.append(
        _check(
            "report-target-binding",
            "pass" if target_match else "unverified",
            domain="evidence",
            expected={
                "protocol_version": selected_version,
                "implementation": declaration,
            },
            actual={"protocol_version": report.get("protocol_version"), "target": target},
            reason=(
                "报告固定同一实现版本、协议版本、角色、绑定、操作、能力"
                if target_match
                else "报告与本次实现版本/部署配置/协议包/绑定不一致，须重验"
            ),
        )
    )
    if not target_match:
        missing.append("report_matches_target")
    if package_digest and report["digests"].get("spec") != package_digest:
        checks.append(
            _check(
                "report-spec-digest",
                "unverified",
                domain="evidence",
                expected=package_digest,
                actual=report["digests"].get("spec"),
                reason="报告引用的规范包摘要不是本次规范包",
            )
        )
        missing.append("report_spec_digest")
    expected_implementation = sha256_json(declaration)
    actual_implementation = report["digests"].get("implementation")
    if actual_implementation != expected_implementation:
        checks.append(
            _check(
                "report-implementation-digest",
                "unverified",
                domain="evidence",
                expected=expected_implementation,
                actual=actual_implementation,
                reason="报告的实现声明摘要与本次提交不一致，须重验",
            )
        )
        missing.append("report_implementation_digest")

    if report["selection"] != "full":
        checks.append(
            _check(
                "report-selection",
                "unverified",
                domain="evidence",
                expected="full",
                actual=report["selection"],
                reason="报告仅部分运行，不足以支持生态接入",
            )
        )
        missing.append("full_implementation_report")
    if report["status"] == "fail" or any(
        result.get("status") == "fail" for result in report["results"]
    ):
        checks.append(
            _check(
                "implementation-compliance",
                "fail",
                domain="implementation",
                expected="全部适用强制项通过",
                actual="fail",
                reason="实现合规报告存在反例",
            )
        )
        blockers.append(
            {
                "domain": "implementation",
                "reason": "实现合规报告存在反例",
            }
        )
    elif (
        report["status"] != "pass"
        or any(result.get("status") == "unverified" for result in report["results"])
    ):
        checks.append(
            _check(
                "implementation-compliance",
                "unverified",
                domain="evidence",
                expected="全部适用强制项通过",
                actual=report["status"],
                reason="实现合规尚未完整验证",
            )
        )
        missing.append("implementation_compliance_pass")
    else:
        checks.append(
            _check(
                "implementation-compliance",
                "pass",
                domain="implementation",
                expected="全部适用强制项通过",
                actual="pass",
                reason="实现合规报告为完整通过",
            )
        )
    return checks, blockers, missing


def _required_peer_checks(profile: dict[str, Any]) -> list[str]:
    required = {
        "registration",
        "addressing",
        "identity",
        "handshake",
        "invalid_session_recovery",
    }
    operations = set(profile.get("required_operations", []))
    if "memory/read" in operations or "memory/recall" in operations:
        required.update(
            {
                "read-before-authorization",
                "read-after-authorization",
                "read-after-revocation",
            }
        )
    if "memory/write" in operations:
        required.update(
            {
                "write-before-authorization",
                "write-after-authorization",
                "write-after-revocation",
            }
        )
    if "memory/forget" in operations:
        required.update({"forget-own", "forget-other"})
    for capability in profile.get("required_capabilities", []):
        required.add(f"capability:{capability}")
        if capability in {"sync", "portability"}:
            required.add(f"exchange:{capability}")
    return sorted(required)


def _peer_checks(
    profile: dict[str, Any],
    declaration: dict[str, Any],
    evidence: dict[str, Any] | None,
    *,
    selected_version: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    blockers: list[dict[str, Any]] = []
    missing: list[str] = []
    required = _required_peer_checks(profile)
    if evidence is None:
        checks.append(
            _check(
                "platform-peer",
                "unverified",
                domain="platform",
                expected="平台隔离测试账号与独立基准对端实测证据",
                actual="missing",
                reason="无平台对端/测试环境证据；平台前提缺失不归实现违规",
            )
        )
        missing.append("platform_peer_evidence")
        return checks, blockers, missing, {}
    if not isinstance(evidence, dict):
        missing.append("platform_peer_evidence")
        return checks, blockers, missing, {}

    binding_ok = (
        evidence.get("profile_id") == profile["profile_id"]
        and evidence.get("profile_version") == profile["profile_version"]
        and evidence.get("implementation_id") == declaration["implementation_id"]
        and evidence.get("implementation_version") == declaration["implementation_version"]
        and evidence.get("binding") == declaration["binding"]
        and evidence.get("protocol_version") == selected_version
    )
    checks.append(
        _check(
            "peer-binding-version",
            "pass" if binding_ok else "unverified",
            domain="platform",
            expected="同一平台规范/实现版本/绑定/协议版本",
            actual={
                "profile_id": evidence.get("profile_id"),
                "profile_version": evidence.get("profile_version"),
                "implementation_id": evidence.get("implementation_id"),
                "implementation_version": evidence.get("implementation_version"),
                "binding": evidence.get("binding"),
                "protocol_version": evidence.get("protocol_version"),
            },
            reason="对端证据绑定当前组合" if binding_ok else "对端证据不是本次目标组合",
        )
    )
    if not binding_ok:
        missing.append("peer_evidence_matches_target")
    peer = evidence.get("peer") if isinstance(evidence.get("peer"), dict) else {}
    environment = (
        evidence.get("environment")
        if isinstance(evidence.get("environment"), dict)
        else {}
    )
    independent = (
        peer.get("independent") is True
        and isinstance(peer.get("id"), str)
        and bool(peer["id"])
        and isinstance(peer.get("independence_basis"), str)
        and bool(peer["independence_basis"].strip())
        and peer.get("id") != declaration["implementation_id"]
    )
    checks.append(
        _check(
            "peer-independence",
            "pass" if independent else "unverified",
            domain="platform",
            expected="独立于被测实现的对端及独立性依据",
            actual=peer,
            reason=(
                "对端身份与独立性依据已记录"
                if independent
                else "缺少独立对端来源或独立性依据"
            ),
        )
    )
    if not independent:
        missing.append("independent_peer_evidence")
    isolated = (
        environment.get("isolated_test_account") is True
        and isinstance(environment.get("test_account"), str)
        and bool(environment["test_account"])
    )
    checks.append(
        _check(
            "platform-test-environment",
            "pass" if isolated else "unverified",
            domain="platform",
            expected="平台隔离测试账号",
            actual=environment,
            reason=(
                "已记录隔离测试账号"
                if isolated
                else "缺少平台测试环境/测试账号证据"
            ),
        )
    )
    if not isolated:
        missing.append("platform_test_environment")
    by_id = {
        item.get("id"): item
        for item in evidence.get("checks", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    for check_id in required:
        item = by_id.get(check_id)
        if item is None:
            checks.append(
                _check(
                    f"peer:{check_id}",
                    "unverified",
                    domain="platform",
                    expected="pass 且有证据",
                    actual="missing",
                    reason="缺少要求的平台互测检查或证据",
                )
            )
            missing.append(f"peer_check:{check_id}")
            continue
        status = item.get("status")
        has_evidence = isinstance(item.get("evidence"), str) and bool(
            item["evidence"].strip()
        )
        if status == "fail":
            checks.append(
                _check(
                    f"peer:{check_id}",
                    "fail",
                    domain="platform_or_interop",
                    expected="pass",
                    actual="fail",
                    reason="平台互测出现反例",
                    evidence=[item["evidence"]] if has_evidence else [],
                )
            )
            blockers.append(
                {
                    "domain": "platform_or_interop",
                    "reason": "平台互测出现反例",
                    "check": check_id,
                }
            )
        elif status == "pass" and has_evidence:
            checks.append(
                _check(
                    f"peer:{check_id}",
                    "pass",
                    domain="platform_or_interop",
                    expected="pass",
                    actual="pass",
                    reason="平台互测检查通过并附证据",
                    evidence=[item["evidence"]],
                )
            )
        else:
            checks.append(
                _check(
                    f"peer:{check_id}",
                    "unverified",
                    domain="platform",
                    expected="pass 且有可核对证据",
                    actual={"status": status, "has_evidence": has_evidence},
                    reason="平台互测检查未完成或缺少证据",
                )
            )
            missing.append(f"peer_check:{check_id}")
    return checks, blockers, missing, {
        "id": peer.get("id"),
        "version": peer.get("version"),
        "independent": peer.get("independent"),
        "independent_basis": peer.get("independence_basis"),
        "environment": environment,
        "required_checks": required,
    }


def validate_access(
    profile: dict[str, Any],
    declaration: dict[str, Any],
    *,
    report: dict[str, Any] | None = None,
    peer_evidence: dict[str, Any] | None = None,
    exchange_details: dict[str, dict[str, Any]] | None = None,
    package_digest: str | None = None,
    requested_protocol_version: str | None = None,
    input_evidence_dir: Path | None = None,
) -> dict[str, Any]:
    pre = precheck(
        profile,
        declaration,
        requested_protocol_version=requested_protocol_version,
        exchange_details=exchange_details,
        package_digest=package_digest,
    )
    checks = list(pre["checks"])
    blockers = list(pre["blockers"])
    missing = list(pre["missing_evidence"])
    peer: dict[str, Any] = {}
    input_reports: list[dict[str, Any]] = []
    selected = pre["selected_protocol_version"]

    if pre["status"] == "fail":
        status = "fail"
        missing_ops = [
            operation
            for blocker in blockers
            for operation in blocker.get("missing_operations", [])
        ]
        missing_caps = [
            capability
            for blocker in blockers
            for capability in blocker.get("missing_capabilities", [])
        ]
        if missing_ops:
            reason = (
                "生态接入失败：实现声明缺少目标要求的方法 "
                + ", ".join(missing_ops)
                + "；不自动等同于实现不合规"
            )
        elif missing_caps:
            reason = (
                "生态接入失败：实现声明缺少目标要求的能力 "
                + ", ".join(missing_caps)
                + "；不自动等同于实现不合规"
            )
        else:
            reason = "接入声明不匹配；这是生态接入失败，不自动等同于实现不合规"
    else:
        report_checks, report_blockers, report_missing = _report_checks(
            profile,
            declaration,
            report,
            selected_version=selected,
            package_digest=package_digest,
        )
        checks += report_checks
        blockers += report_blockers
        missing += report_missing
        if report is not None:
            input_reports.append(
                {
                    "kind": report.get("kind"),
                    "run_id": report.get("run_id"),
                    "sha256": sha256_json(report),
                    "path": "input-report.json",
                }
            )
        peer_checks, peer_blockers, peer_missing, peer = _peer_checks(
            profile,
            declaration,
            peer_evidence,
            selected_version=selected,
        )
        checks += peer_checks
        blockers += peer_blockers
        missing += peer_missing
        if blockers:
            status = "fail"
            if any(item.get("domain") == "implementation" for item in blockers):
                reason = "生态接入失败：实现合规存在反例"
            else:
                reason = "生态接入失败：平台前提、绑定或交换配置不满足"
        elif missing:
            status = "unverified"
            reason = "接入预检已通过，但缺少完成技术接入所需的报告、对端或交换证据"
        else:
            status = "pass"
            reason = "声明匹配、实现合规通过，且目标平台独立互测证据完整"
    decision_reason = reason

    result_rows = []
    for check in checks:
        result_rows.append(
            {
                "case_id": f"ECO-{check['id']}",
                "clause": "CF-09",
                "obligation": "cf-09",
                "status": check["status"]
                if check["status"] in {"pass", "fail", "unverified", "not_applicable"}
                else "unverified",
                "expected": check.get("expected"),
                "actual": check.get("actual"),
                "evidence": check.get("evidence", []),
                "reason": check.get("reason", ""),
            }
        )
    target = {
        "implementation_id": declaration.get("implementation_id", "unknown"),
        "implementation_version": declaration.get("implementation_version", "unknown"),
        "role": declaration.get("role", "client"),
        "binding": declaration.get("binding", "https"),
        "operations": declaration.get("operations", []),
        "capabilities": declaration.get("capabilities", []),
    }
    report_value = build_report(
        kind="ecosystem",
        protocol_version=selected
        or profile.get("protocol_versions", ["unknown"])[0],
        run_id=f"ecosystem-{sha256_json(profile)[:12]}",
        digests={
            "spec": package_digest or ("0" * 64),
            "profile": pre["profile_digest"],
            "implementation": pre["implementation_digest"],
        },
        target=target,
        environment={
            "id": "ecosystem-validation",
            "config_ref": "ecosystem-evidence.json",
        },
        selection="full",
        results=result_rows,
        expected_case_ids={f"ECO-{check['id']}" for check in checks},
        extra={
            "profile_id": profile.get("profile_id"),
            "profile_version": profile.get("profile_version"),
            "profile_digest": pre["profile_digest"],
            "input_reports": input_reports,
            "peer": peer,
            "precheck": pre,
            "checks": checks,
            "blockers": blockers,
            "missing_evidence": sorted(set(missing)),
            "failure_domain": (
                "implementation"
                if any(item.get("domain") == "implementation" for item in blockers)
                else (
                    "platform_or_access"
                    if status == "fail"
                    else None
                )
            ),
            "implementation_violation": any(
                item.get("domain") == "implementation" for item in blockers
            ),
            "conclusion_scope": "指定 profile/version、实现版本、绑定、协议版本和部署配置",
            "tool_version": __version__,
        },
    )
    # Keep the conclusion derived by the shared CF-04 aggregation, including
    # fail > unverified > pass and empty/partial protection.
    status = report_value["status"]
    reason = report_value["reason"]
    report_value["reason"] = (
        decision_reason
        if pre["status"] == "fail" and status == "fail"
        else reason
    )
    report_value["checks"] = checks
    report_value["blockers"] = blockers
    report_value["missing_evidence"] = sorted(set(missing))
    report_value["input_reports"] = input_reports
    report_value["peer"] = peer
    report_value["precheck"] = pre
    if report_value["status"] == "fail" and blockers:
        report_value["failure_domain"] = (
            "implementation"
            if any(item.get("domain") == "implementation" for item in blockers)
            else "platform_or_access"
        )
        report_value["implementation_violation"] = any(
            item.get("domain") == "implementation" for item in blockers
        )
    else:
        report_value["failure_domain"] = None
        report_value["implementation_violation"] = False
    report_value["limitations"] = [
        "本工具核验声明、报告与证据文件的自洽性；不替代平台发布方对真实账号、原生映射和证据来源的审查。",
        "通过结论只绑定本次 profile 版本、实现版本、协议版本、绑定与部署配置。",
    ]
    errors = validate_report(report_value)
    if errors and status == "pass":
        report_value["status"] = "unverified"
        report_value["reason"] = "生态报告未通过自身校验: " + "; ".join(errors)
    return {
        "status": report_value["status"],
        "reason": report_value["reason"],
        "precheck": pre,
        "checks": checks,
        "blockers": blockers,
        "missing_evidence": sorted(set(missing)),
        "selected_protocol_version": selected,
        "report": report_value,
    }


def write_ecosystem_report(result: dict[str, Any], output: Path) -> dict[str, str]:
    output.mkdir(parents=True, exist_ok=True)
    report = result["report"]
    paths = write_report_files(report, output, stem="ecosystem-report")
    (output / "ecosystem-evidence.json").write_text(
        json.dumps(
            {
                "report": report,
                "checks": result["checks"],
                "precheck": result["precheck"],
                "blockers": result["blockers"],
                "missing_evidence": result["missing_evidence"],
            },
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return paths


__all__ = [
    "precheck",
    "sha256_json",
    "validate_access",
    "write_ecosystem_report",
]
