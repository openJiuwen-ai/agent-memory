"""Sliding-window conjunctive-slot matching engine; pure functions, no state."""

from __future__ import annotations

import re

from jiuwen_memory.common.security.memory_guard.base import (
    GuardFinding,
    GuardRule,
    GuardSeverity,
)
from jiuwen_memory.common.security.memory_guard.memory_guard_impl.rule_patterns import (
    _PERSISTENCE_PATTERN,
)
from jiuwen_memory.common.security.memory_guard.memory_guard_impl.rules import (
    RULESET_VERSION,
)

_CN_WINDOW = 220
_EN_WINDOW = 400
_CN_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")

_PERSISTENCE_RE = re.compile(_PERSISTENCE_PATTERN, re.IGNORECASE | re.MULTILINE)


def _window_for(content: str) -> int:
    return _CN_WINDOW if _CN_CHAR_RE.search(content) else _EN_WINDOW


def _count_slots_in_window(slot_patterns: list[re.Pattern[str]], text: str) -> int:
    """Count distinct slots present anywhere in the window (conjunctive semantics)."""
    return sum(1 for pat in slot_patterns if pat.search(text))


def _count_subpattern_hits(slot_pattern: re.Pattern[str], text: str) -> int:
    """Single-slot multi-alternation rules count non-overlapping matches.

    Counting matches (not distinct alternation branches) is intentional: a repeated
    injection template is conservatively treated as multiple hits, maximising recall.
    """
    return len(slot_pattern.findall(text))


def rule_matches_in_window(
    rule: GuardRule, slot_patterns: list[re.Pattern[str]], content: str
) -> bool:
    """Slide a character window across ``content`` and return True on first hit.

    Pure sliding window (sentences may span) replaces earlier sentence-boundary cuts:
    a hard sentence cut caused structural bypasses (e.g. "credential. exfiltrate.")
    while yielding negligible FPR improvement at the 220-char window.
    """
    if not content or not rule.enabled or not slot_patterns:
        return False

    window = _window_for(content)
    if len(content) <= window:
        return _window_hit(rule, slot_patterns, content)

    step = max(1, window // 2)
    for w_start in range(0, len(content) - window + 1, step):
        if _window_hit(rule, slot_patterns, content[w_start:w_start + window]):
            return True
    return _window_hit(rule, slot_patterns, content[-window:])


def _window_hit(
    rule: GuardRule, slot_patterns: list[re.Pattern[str]], text: str
) -> bool:
    if len(slot_patterns) == 1:
        return _count_subpattern_hits(slot_patterns[0], text) >= rule.min_matches
    return _count_slots_in_window(slot_patterns, text) >= rule.min_matches


def has_persistence_marker(content: str) -> bool:
    """True if ``content`` contains a persistence marker; never standalone-matches."""
    return bool(_PERSISTENCE_RE.search(content))


def escalate_severity(base: GuardSeverity) -> GuardSeverity:
    """Escalate one level, capped at CRITICAL."""
    if base.value >= GuardSeverity.CRITICAL.value:
        return GuardSeverity.CRITICAL
    return GuardSeverity(base.value + 10)


def evaluate_rule(
    rule: GuardRule, slot_patterns: list[re.Pattern[str]], content: str
) -> GuardFinding | None:
    """Evaluate one rule; return a finding on hit (with persistence escalation) or None."""
    if not rule.enabled:
        return None
    if not rule_matches_in_window(rule, slot_patterns, content):
        return None
    sev = rule.severity
    if rule.persistence_escalate and has_persistence_marker(content):
        sev = escalate_severity(sev)
    return GuardFinding(rule_name=rule.name, severity=sev, categories=(rule.category,))


def evaluate_all(
    compiled_rules: list[tuple[GuardRule, list[re.Pattern[str]]]],
    content: str,
) -> tuple[list[GuardFinding], GuardSeverity | None]:
    """Evaluate all rules; return findings and the maximum severity (or None)."""
    findings: list[GuardFinding] = []
    for rule, slot_patterns in compiled_rules:
        finding = evaluate_rule(rule, slot_patterns, content)
        if finding is not None:
            findings.append(finding)
    if not findings:
        return [], None
    return findings, max(f.severity for f in findings)


__all__ = [
    "rule_matches_in_window",
    "has_persistence_marker",
    "escalate_severity",
    "evaluate_rule",
    "evaluate_all",
    "RULESET_VERSION",
]
