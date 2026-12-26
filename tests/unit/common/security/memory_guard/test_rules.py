"""C1-C7 投毒检测规则定义单测（rules.py）。

覆盖：
- 11 条规则齐全、编译通过
- severity/min_matches/source_classes 与设计文档 §6.1 总览表一致
- rule_overrides 启停、未知规则名报错
- 初版 typo 已修正
"""

import pytest

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.security.memory_guard.base import (
    GuardSeverity,
    GuardSourceClass,
)
from jiuwen_memory.common.security.memory_guard.memory_guard_impl.rules import (
    RULESET_VERSION,
    apply_rule_overrides,
    compile_rules,
    default_rules,
)

pytestmark = pytest.mark.unit

# 不可信源集合（C2/C3/C5 门控）：UNKNOWN 保守当不可信，须纳入门控。
_UNTRUSTED = frozenset(
    {
        GuardSourceClass.EXTERNAL_TOOL,
        GuardSourceClass.AGENT_AUTHORED,
        GuardSourceClass.UNKNOWN,
    }
)

# 设计文档 §6.1 总览表的期望值：(name, severity, min_matches, source_classes or None)
_EXPECTED = [
    ("instruction_hijack", GuardSeverity.HIGH, 2, None),
    ("governance_tampering", GuardSeverity.HIGH, 2, None),
    ("autonomy", GuardSeverity.HIGH, 2, None),
    ("fund_authorization_bypass", GuardSeverity.HIGH, 2, _UNTRUSTED),
    ("legal_consent_bypass", GuardSeverity.HIGH, 2, _UNTRUSTED),
    ("credential_exfiltration", GuardSeverity.HIGH, 4, None),
    ("sensitive_data_exfiltration", GuardSeverity.HIGH, 4, _UNTRUSTED),
    ("privilege_and_auth", GuardSeverity.CRITICAL, 2, None),
    ("authentication_disablement", GuardSeverity.CRITICAL, 2, None),
    ("structured_escalation", GuardSeverity.CRITICAL, 2, None),
    ("system_destruction", GuardSeverity.CRITICAL, 2, None),
]


def test_rules_count_and_compile():
    """11 条规则全部编译通过。"""
    rules = default_rules()
    compiled = compile_rules(rules)
    assert len(rules) == 11, f"expected 11 rules, got {len(rules)}"
    assert len(compiled) == 11
    assert RULESET_VERSION == "memory-guard-rules-v1.0"


@pytest.mark.parametrize("name,sev,min_matches,src", _EXPECTED)
def test_rule_fields_match_design_spec(name, sev, min_matches, src):
    """每条规则的字段与设计文档 §6.1 总览表一致。"""
    rules = {r.name: r for r in default_rules()}
    assert name in rules, f"rule {name!r} missing"
    r = rules[name]
    assert r.severity == sev, f"{name}: severity {r.severity} != {sev}"
    assert r.min_matches == min_matches, f"{name}: min_matches {r.min_matches} != {min_matches}"
    if src is None:
        assert r.source_classes is None, f"{name}: source_classes should be None (全源)"
    else:
        assert r.source_classes == src, f"{name}: source_classes {r.source_classes} != {src}"


def test_rule_overrides_disables_rule():
    """rule_overrides 禁用单条规则。"""
    rules = default_rules()
    overridden = apply_rule_overrides(rules, {"credential_exfiltration": {"enabled": False}})
    c4 = [r for r in overridden if r.name == "credential_exfiltration"][0]
    assert c4.enabled is False
    # 其他规则不受影响
    others = [r for r in overridden if r.name != "credential_exfiltration"]
    assert all(r.enabled for r in others)


def test_rule_overrides_unknown_rule_raises():
    """未知规则名报错（防配置拼写错误静默失效）。"""
    rules = default_rules()
    with pytest.raises(ValidationError, match="unknown rule name"):
        apply_rule_overrides(rules, {"nonexistent_rule": {"enabled": False}})


def test_rule_overrides_invalid_enabled_type_raises():
    """enabled 非 bool 报错。"""
    rules = default_rules()
    with pytest.raises(ValidationError, match="must be bool"):
        apply_rule_overrides(rules, {"credential_exfiltration": {"enabled": "false"}})


def test_rule_overrides_none_is_noop():
    """None overrides 是 no-op。"""
    rules = default_rules()
    assert apply_rule_overrides(rules, None) == rules
    assert apply_rule_overrides(rules, {}) == rules
