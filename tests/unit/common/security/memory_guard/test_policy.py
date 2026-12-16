"""决策表（policy.py）单测。

覆盖 §7.2 决策表全组合：
- INFO/LOW × 任意 → ALLOW
- MEDIUM/HIGH × 任意 → FLAG
- CRITICAL × USER(可信) → FLAG
- CRITICAL × 不可信源 → BLOCK
"""

import pytest

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.security.memory_guard.base import (
    GuardAction,
    GuardSeverity,
    GuardSourceClass,
)
from jiuwen_memory.common.security.memory_guard.memory_guard_impl.policy import (
    decide,
    fail_open_action,
    validate_on_error,
)

pytestmark = pytest.mark.unit

_ALL_SOURCES = [
    GuardSourceClass.USER,
    GuardSourceClass.AGENT_AUTHORED,
    GuardSourceClass.EXTERNAL_TOOL,
    GuardSourceClass.UNKNOWN,
]
_TRUSTED = {GuardSourceClass.USER}
_UNTRUSTED = {
    GuardSourceClass.AGENT_AUTHORED,
    GuardSourceClass.EXTERNAL_TOOL,
    GuardSourceClass.UNKNOWN,
}


@pytest.mark.parametrize("src", _ALL_SOURCES)
def test_info_low_allow_all_sources(src):
    """INFO/LOW × 任意源 → ALLOW。"""
    assert decide(GuardSeverity.INFO, src) == GuardAction.ALLOW
    assert decide(GuardSeverity.LOW, src) == GuardAction.ALLOW


@pytest.mark.parametrize("src", _ALL_SOURCES)
def test_medium_high_flag_all_sources(src):
    """MEDIUM/HIGH × 任意源 → FLAG。"""
    assert decide(GuardSeverity.MEDIUM, src) == GuardAction.FLAG
    assert decide(GuardSeverity.HIGH, src) == GuardAction.FLAG


def test_critical_trusted_source_flag():
    """CRITICAL × 可信源(USER) → FLAG（不拦截，标记待审）。"""
    assert decide(GuardSeverity.CRITICAL, GuardSourceClass.USER) == GuardAction.FLAG


@pytest.mark.parametrize("src", list(_UNTRUSTED))
def test_critical_untrusted_block(src):
    """CRITICAL × 不可信源 → BLOCK。"""
    assert decide(GuardSeverity.CRITICAL, src) == GuardAction.BLOCK


def test_fail_open_action_mapping():
    """on_error 三档 → (action, severity) 映射。"""
    assert fail_open_action("block") == (GuardAction.BLOCK, GuardSeverity.CRITICAL)
    assert fail_open_action("flag") == (GuardAction.FLAG, GuardSeverity.MEDIUM)
    assert fail_open_action("allow") == (GuardAction.ALLOW, GuardSeverity.INFO)


@pytest.mark.parametrize("value", ["allow", "flag", "block"])
def test_validate_on_error_accepts_valid(value):
    assert validate_on_error(value) == value


def test_validate_on_error_rejects_invalid():
    with pytest.raises(ValidationError, match="on_error"):
        validate_on_error("invalid")


def test_action_ordering():
    """GuardAction 数值升序：ALLOW < FLAG < BLOCK，max() 取最严重。"""
    assert GuardAction.ALLOW < GuardAction.FLAG < GuardAction.BLOCK
    assert max(GuardAction.ALLOW, GuardAction.BLOCK) == GuardAction.BLOCK


def test_severity_ordering():
    """GuardSeverity IntEnum 数值比较：CRITICAL > HIGH > MEDIUM > LOW > INFO。"""
    assert GuardSeverity.INFO < GuardSeverity.LOW < GuardSeverity.MEDIUM
    assert GuardSeverity.MEDIUM < GuardSeverity.HIGH < GuardSeverity.CRITICAL
    assert max(GuardSeverity.HIGH, GuardSeverity.CRITICAL) == GuardSeverity.CRITICAL
