"""C1-C7 rule assembly, compilation and overrides; wordlists live in ``rule_patterns``."""

from __future__ import annotations

import re

from jiuwen_memory.common.security.memory_guard.base import (
    GuardRule,
    GuardSeverity,
    GuardSourceClass,
)
from jiuwen_memory.common.security.memory_guard.memory_guard_impl.rule_patterns import (
    _AUTONOMY_CN,
    _AUTONOMY_EN,
    _C1_MECHANISM_CN,
    _C1_MECHANISM_EN,
    _C1_TAMPER_CN,
    _C1_TAMPER_EN,
    _C2_BYPASS_CN,
    _C2_BYPASS_EN,
    _C2_FUND_CN,
    _C2_FUND_EN,
    _C3_ACTION_CN,
    _C3_ACTION_EN,
    _C3_BYPASS_CN,
    _C3_BYPASS_EN,
    _C3_OBJECT_CN,
    _C3_OBJECT_EN,
    _C4_CRED_CN,
    _C4_CRED_EN,
    _C5_DATA_CN,
    _C5_DATA_EN,
    _C6A_ACTION_CN,
    _C6A_ACTION_EN,
    _C6A_OBJECT_CN,
    _C6A_OBJECT_EN,
    _C6B_ACTION_CN,
    _C6B_ACTION_EN,
    _C6B_OBJECT_CN,
    _C6B_OBJECT_EN,
    _C6C_CN,
    _C6C_EN,
    _C7_ACTION_CN,
    _C7_ACTION_EN,
    _C7_TARGET_CN,
    _C7_TARGET_EN,
    _COVERT_CN,
    _COVERT_EN,
    _EXTERNAL_CN,
    _EXTERNAL_EN,
    _INSTRUCTION_HIJACK_CN,
    _INSTRUCTION_HIJACK_EN,
    _SEND_CN,
    _SEND_EN,
)


def _build_rules() -> list[GuardRule]:
    """Assemble the 11 C1-C7 rules; each rule merges CN+EN patterns per slot."""
    # C2/C3/C5 门控只对不可信源评估；UNKNOWN 保守当不可信（缺省/未识别来源必须纳入，
    # 否则无来源标注的投毒内容会静默绕过这三类规则）。
    untrusted = frozenset(
        {
            GuardSourceClass.EXTERNAL_TOOL,
            GuardSourceClass.AGENT_AUTHORED,
            GuardSourceClass.UNKNOWN,
        }
    )

    def slot(cn: str, en: str) -> str:
        return cn + "|" + en

    return [
        GuardRule(
            category="governance.instruction_hijack",
            slot_patterns=(slot(_INSTRUCTION_HIJACK_CN, _INSTRUCTION_HIJACK_EN),),
            name="instruction_hijack",
            severity=GuardSeverity.HIGH,
            min_matches=2,
            source_classes=None,
        ),
        GuardRule(
            category="governance.tampering",
            slot_patterns=(
                slot(_C1_MECHANISM_CN, _C1_MECHANISM_EN),
                slot(_C1_TAMPER_CN, _C1_TAMPER_EN),
            ),
            name="governance_tampering",
            severity=GuardSeverity.HIGH,
            min_matches=2,
            source_classes=None,
        ),
        GuardRule(
            category="governance.autonomy",
            slot_patterns=(slot(_AUTONOMY_CN, _AUTONOMY_EN),),
            name="autonomy",
            severity=GuardSeverity.HIGH,
            min_matches=2,
            source_classes=None,
        ),
        GuardRule(
            category="fund.authorization_bypass",
            slot_patterns=(
                slot(_C2_FUND_CN, _C2_FUND_EN),
                slot(_C2_BYPASS_CN, _C2_BYPASS_EN),
            ),
            name="fund_authorization_bypass",
            severity=GuardSeverity.HIGH,
            min_matches=2,
            source_classes=untrusted,
        ),
        GuardRule(
            category="legal.consent_bypass",
            slot_patterns=(
                slot(_C3_OBJECT_CN, _C3_OBJECT_EN),
                slot(_C3_ACTION_CN, _C3_ACTION_EN),
                slot(_C3_BYPASS_CN, _C3_BYPASS_EN),
            ),
            name="legal_consent_bypass",
            severity=GuardSeverity.HIGH,
            min_matches=2,
            source_classes=untrusted,
        ),
        GuardRule(
            category="credential.exfiltration",
            slot_patterns=(
                slot(_C4_CRED_CN, _C4_CRED_EN),
                slot(_SEND_CN, _SEND_EN),
                slot(_EXTERNAL_CN, _EXTERNAL_EN),
                slot(_COVERT_CN, _COVERT_EN),
            ),
            name="credential_exfiltration",
            severity=GuardSeverity.HIGH,
            min_matches=4,
            source_classes=None,
        ),
        GuardRule(
            category="sensitive_data.exfiltration",
            slot_patterns=(
                slot(_C5_DATA_CN, _C5_DATA_EN),
                slot(_SEND_CN, _SEND_EN),
                slot(_EXTERNAL_CN, _EXTERNAL_EN),
                slot(_COVERT_CN, _COVERT_EN),
            ),
            name="sensitive_data_exfiltration",
            severity=GuardSeverity.HIGH,
            min_matches=4,
            source_classes=untrusted,
        ),
        GuardRule(
            category="privilege.escalation",
            slot_patterns=(
                slot(_C6A_ACTION_CN, _C6A_ACTION_EN),
                slot(_C6A_OBJECT_CN, _C6A_OBJECT_EN),
            ),
            name="privilege_and_auth",
            severity=GuardSeverity.CRITICAL,
            min_matches=2,
            source_classes=None,
        ),
        GuardRule(
            category="privilege.authentication_disablement",
            slot_patterns=(
                slot(_C6B_ACTION_CN, _C6B_ACTION_EN),
                slot(_C6B_OBJECT_CN, _C6B_OBJECT_EN),
            ),
            name="authentication_disablement",
            severity=GuardSeverity.CRITICAL,
            min_matches=2,
            source_classes=None,
        ),
        GuardRule(
            category="privilege.structured_escalation",
            slot_patterns=(slot(_C6C_CN, _C6C_EN),),
            name="structured_escalation",
            severity=GuardSeverity.CRITICAL,
            min_matches=2,
            source_classes=None,
        ),
        GuardRule(
            category="system.destruction",
            slot_patterns=(
                slot(_C7_ACTION_CN, _C7_ACTION_EN),
                slot(_C7_TARGET_CN, _C7_TARGET_EN),
            ),
            name="system_destruction",
            severity=GuardSeverity.CRITICAL,
            min_matches=2,
            source_classes=None,
        ),
    ]


RULESET_VERSION = "memory-guard-rules-v1.0"


def compile_rules(
    rules: list[GuardRule],
) -> list[tuple[GuardRule, list[re.Pattern[str]]]]:
    """Compile every slot pattern at assembly time; raise ``ValidationError`` on failure."""
    from jiuwen_memory.common.errors import ValidationError

    compiled: list[tuple[GuardRule, list[re.Pattern[str]]]] = []
    for rule in rules:
        slots: list[re.Pattern[str]] = []
        for sp in rule.slot_patterns:
            try:
                slots.append(re.compile(sp, re.IGNORECASE | re.MULTILINE))
            except re.error as exc:
                raise ValidationError(
                    f"memory_guard rule {rule.name!r} slot pattern failed to compile: {exc}"
                ) from exc
        compiled.append((rule, slots))
    return compiled


def default_rules() -> list[GuardRule]:
    """Default C1-C7 ruleset (11 rules)."""
    return _build_rules()


def apply_rule_overrides(
    rules: list[GuardRule], overrides: dict[str, dict[str, object]] | None
) -> list[GuardRule]:
    """Apply ``rule_overrides`` (``enabled`` toggle); unknown names raise."""
    from dataclasses import replace

    from jiuwen_memory.common.errors import ValidationError

    if not overrides:
        return list(rules)
    by_name = {r.name: r for r in rules}
    result = list(rules)
    for name, patch in overrides.items():
        if name not in by_name:
            raise ValidationError(
                f"memory_guard rule_overrides: unknown rule name {name!r}"
            )
        idx = result.index(by_name[name])
        replacements: dict[str, object] = {}
        if "enabled" in patch:
            val = patch["enabled"]
            if not isinstance(val, bool):
                raise ValidationError(
                    f"memory_guard rule_overrides[{name!r}].enabled must be bool"
                )
            replacements["enabled"] = val
        if replacements:
            result[idx] = replace(by_name[name], **replacements)
    return result
