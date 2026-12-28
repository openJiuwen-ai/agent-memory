"""Decision table (severity, source_class) → GuardAction, plus fail-open policy."""

from __future__ import annotations

from jiuwen_memory.common.security.memory_guard.base import (
    GuardAction,
    GuardSeverity,
    GuardSourceClass,
)

_TRUSTED_SOURCES = frozenset({GuardSourceClass.USER})

_ON_ERROR_VALUES = frozenset({"allow", "flag", "block"})


def decide(severity: GuardSeverity, source_class: GuardSourceClass) -> GuardAction:
    """INFO/LOW -> ALLOW; MEDIUM/HIGH -> FLAG; CRITICAL x trusted -> FLAG; else BLOCK."""
    if severity.value <= GuardSeverity.LOW.value:
        return GuardAction.ALLOW
    if severity.value < GuardSeverity.CRITICAL.value:
        return GuardAction.FLAG
    if source_class in _TRUSTED_SOURCES:
        return GuardAction.FLAG
    return GuardAction.BLOCK


def fail_open_action(on_error: str) -> tuple[GuardAction, GuardSeverity]:
    """Map a validated ``on_error`` to the fail-open ``(action, severity)``.

    block → (BLOCK, CRITICAL); flag → (FLAG, MEDIUM); allow → (ALLOW, INFO).
    """
    if on_error == "block":
        return GuardAction.BLOCK, GuardSeverity.CRITICAL
    if on_error == "flag":
        return GuardAction.FLAG, GuardSeverity.MEDIUM
    return GuardAction.ALLOW, GuardSeverity.INFO


def validate_on_error(on_error: str) -> str:
    """Validate ``on_error`` (allow/flag/block); raise ``ValidationError`` otherwise."""
    if not isinstance(on_error, str) or on_error not in _ON_ERROR_VALUES:
        from jiuwen_memory.common.errors import ValidationError

        raise ValidationError(
            f"memory_guard on_error must be one of {sorted(_ON_ERROR_VALUES)}, "
            f"got {on_error!r}"
        )
    return on_error


__all__ = ["decide", "fail_open_action", "validate_on_error"]
