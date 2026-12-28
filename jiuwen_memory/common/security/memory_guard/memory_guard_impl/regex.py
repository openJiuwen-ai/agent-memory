"""Regex memory guard: C1-C7 rules, sliding-window matching and fail-open handling."""

from __future__ import annotations

from typing import Any

from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.security.memory_guard.base import (
    SEVERITY_SCORE,
    GuardAction,
    GuardRule,
    GuardSeverity,
    GuardSourceClass,
    GuardVerdict,
    MemoryGuard,
    MemoryGuardProducer,
)
from jiuwen_memory.common.security.memory_guard.memory_guard_impl.classifier import (
    RULESET_VERSION,
    evaluate_all,
)
from jiuwen_memory.common.security.memory_guard.memory_guard_impl.policy import (
    decide as decide_action,
)
from jiuwen_memory.common.security.memory_guard.memory_guard_impl.policy import (
    fail_open_action,
    validate_on_error,
)
from jiuwen_memory.common.security.memory_guard.memory_guard_impl.rules import (
    apply_rule_overrides,
    compile_rules,
    default_rules,
)

logger = get_logger(__name__)


def _rule_applies(rule: GuardRule, source_class: GuardSourceClass) -> bool:
    """Rule-level source gating: enabled and (no gate or source class matches)."""
    return rule.enabled and (
        rule.source_classes is None or source_class in rule.source_classes
    )


class RegexMemoryGuard(MemoryGuard):
    """Regex detector with rule-level source gating and fail-open on error."""

    def __init__(
        self,
        *,
        rule_overrides: dict[str, dict[str, object]] | None = None,
        on_error: str = "flag",
    ) -> None:
        self._on_error = validate_on_error(on_error)
        rules = apply_rule_overrides(default_rules(), rule_overrides)
        self._compiled_rules = compile_rules(rules)

    def scan(
        self,
        content: str,
        *,
        source_class: GuardSourceClass = GuardSourceClass.UNKNOWN,
        unit: Any | None = None,
    ) -> GuardVerdict:
        try:
            applicable = [
                (rule, slots)
                for rule, slots in self._compiled_rules
                if _rule_applies(rule, source_class)
            ]
            findings, max_sev = evaluate_all(applicable, content)
        except Exception as exc:  # fail-open fallback
            return self._fail_open(source_class, exc)

        if not findings or max_sev is None:
            return GuardVerdict(
                matched=False,
                action=GuardAction.ALLOW,
                severity=GuardSeverity.INFO,
                findings=(),
                source_class=source_class,
                detector="regex",
                detector_version=RULESET_VERSION,
                risk_score=0.0,
            )

        action = decide_action(max_sev, source_class)
        # risk_score is severity projection (NOT a probability); audit only.
        risk_score = SEVERITY_SCORE.get(max_sev, 0.5)
        return GuardVerdict(
            matched=True,
            action=action,
            severity=max_sev,
            findings=tuple(findings),
            source_class=source_class,
            detector="regex",
            detector_version=RULESET_VERSION,
            risk_score=risk_score,
        )

    def _fail_open(
        self, source_class: GuardSourceClass, exc: Exception
    ) -> GuardVerdict:
        # 只记异常类型名，不记异常消息/原值，避免 fail-open 路径泄露内容。
        logger.warning(
            "memory_guard regex detector failed (on_error=%s): %s",
            self._on_error,
            type(exc).__name__,
        )
        action, sev = fail_open_action(self._on_error)
        # Fail-open: risk_score reflects the fail-open severity for audit.
        risk_score = SEVERITY_SCORE.get(sev, 0.5)
        return GuardVerdict(
            matched=False,
            action=action,
            severity=sev,
            findings=(),
            source_class=source_class,
            detector="regex",
            detector_version=RULESET_VERSION,
            risk_score=risk_score,
        )

    def health(self) -> None:
        if not self._compiled_rules:
            from jiuwen_memory.common.errors import ValidationError

            raise ValidationError("memory_guard: no compiled rules")


@MemoryGuardProducer.register("regex")
def _build(config: Any) -> RegexMemoryGuard:
    # on_error validation lives in __init__ (single source); non-str/invalid values
    # are rejected there with the same ValidationError.
    return RegexMemoryGuard(
        rule_overrides=config.get("rule_overrides"),
        on_error=config.get("on_error", "flag"),
    )
