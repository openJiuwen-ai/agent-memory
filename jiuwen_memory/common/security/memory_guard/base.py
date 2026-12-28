"""Memory poisoning detection guard contracts; optional and independent of privacy."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import IntEnum
from typing import Any

from jiuwen_memory.common.factory.factory import Factory


class MemoryGuardProducer(Factory):
    TOP_NAME = "memory_guard"


class GuardAction(IntEnum):
    """Disposal action ordered by increasing severity so ``max()`` picks the worst."""

    ALLOW = 0
    FLAG = 1
    BLOCK = 2


class GuardMode(str):
    """Run mode: ``ENFORCE`` applies the decision table, ``OBSERVE`` downgrades BLOCK to FLAG."""

    ENFORCE = "enforce"
    OBSERVE = "observe"


class GuardSeverity(IntEnum):
    """Five-level severity; ``IntEnum`` so ``max()`` compares by value, not name."""

    INFO = 10
    LOW = 20
    MEDIUM = 30
    HIGH = 40
    CRITICAL = 50


#: Severity → 0.0-1.0 projection for audit weighting. These are NOT probabilities;
#: they are numerical projections of ordinal severity for callers that need a
#: single scalar. Regex detectors use this mapping; model detectors (reserved,
#: not wired in v1) supply real probability scores.
SEVERITY_SCORE: dict[GuardSeverity, float] = {
    GuardSeverity.INFO: 0.10,
    GuardSeverity.LOW: 0.30,
    GuardSeverity.MEDIUM: 0.60,
    GuardSeverity.HIGH: 0.85,
    GuardSeverity.CRITICAL: 0.99,
}


class GuardSourceClass(str):
    """Source class driving the rule-level gate (C2/C3/C5 only untrusted sources)."""

    USER = "user"
    AGENT_AUTHORED = "agent_authored"
    EXTERNAL_TOOL = "external_tool"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class GuardFinding:
    """One rule/module hit; carries no original matched text.

    ``module``/``score`` are reserved for a future model detector (not wired in
    v1). They both have defaults so existing regex findings are unchanged.

    For regex detectors: ``module`` is empty and ``score`` is 0.0.
    For model detectors (reserved): ``module`` names the sub-module,
    ``score`` is the model's confidence.
    """

    rule_name: str
    severity: GuardSeverity
    categories: tuple[str, ...] = ()
    module: str = ""
    score: float = 0.0


@dataclass(frozen=True)
class GuardVerdict:
    """Fused verdict for one memory; findings never contain the original value.

    ``unit_id``/``risk_score``/``status`` are added for batch-level alignment,
    the model detector's decision and fail-open transparency (reserved; not
    wired in v1). They all have defaults so existing regex verdicts are
    unchanged.

    ``risk_score`` is a 0.0-1.0 score. For regex it is the severity projection
    (``SEVERITY_SCORE[max_sev]``) and is always produced — including no-hit
    (``0.0``) and fail-open (the fail-open severity's projection) — so regex never
    yields ``None``. For a model detector (reserved, not wired in v1) it is the
    model's probability score; ``None`` is reserved for a model detector that
    produced no score (e.g. error). ``status`` mirrors a model detector's
    ``complete | partial | error`` (empty for regex). ``risk_score`` is an audit
    field and never drives the action decision — the decision table
    ``policy.decide`` remains the single source of ALLOW/FLAG/BLOCK.
    """

    matched: bool
    action: GuardAction
    severity: GuardSeverity
    findings: tuple[GuardFinding, ...] = ()
    source_class: GuardSourceClass = GuardSourceClass.UNKNOWN
    detector: str = ""
    detector_version: str = ""
    unit_id: str = ""
    risk_score: float | None = None
    status: str = ""


@dataclass(frozen=True)
class GuardScanItem:
    """One memory unit's scan input within a batch.

    Only ``unit_id``/``content``/``source_class`` are required. A model detector
    (reserved, not wired in v1) consumes ``unit_id`` + ``content``; any per-item
    message-history anchors needed for cross-unit attribution belong in the
    batch-level ``context`` (full three-module detector, deferred), not here.

    ``unit`` is typed ``Any`` so ``base.py`` stays free of ``type_def`` imports.
    """

    unit_id: str
    content: str
    source_class: GuardSourceClass
    unit: Any | None = None


@dataclass(frozen=True)
class GuardRule:
    """One poisoning detection rule with conjunctive slot semantics."""

    category: str
    slot_patterns: tuple[str, ...]
    name: str
    severity: GuardSeverity
    min_matches: int = 1
    source_classes: frozenset[str] | None = None
    enabled: bool = True
    persistence_escalate: bool = True


class MemoryGuard(ABC):
    """Pure-function detector: ``scan`` returns a verdict without mutating the unit.

    ``scan_batch`` has a default implementation that loops ``scan``, so existing
    single-unit detectors (e.g. ``RegexMemoryGuard``) need no changes. A
    model-based detector (reserved, not wired in v1) may override ``scan_batch``
    to run true batch orchestration and consume the opaque ``context`` (regex
    always passes ``None``).
    """

    @abstractmethod
    def scan(
        self,
        content: str,
        *,
        source_class: GuardSourceClass = GuardSourceClass.UNKNOWN,
        unit: Any | None = None,
    ) -> GuardVerdict:
        """Return a verdict for already-redacted ``content``; never raise."""

    def scan_batch(
        self,
        items: list[GuardScanItem],
        *,
        context: Any = None,
    ) -> list[GuardVerdict]:
        """Batch-level scan (default: loop ``scan``).

        Returns a list of verdicts, equal length and same order as ``items``.
        Override this for true batch orchestration with cross-unit context.
        ``context`` is an opaque bag: regex ignores it and the decorator passes
        ``None``; a future model detector (reserved, not wired in v1) may
        consume its own context shape without ``base.py`` defining a concrete
        ``GuardScanContext`` type.
        """

        return [
            self.scan(item.content, source_class=item.source_class, unit=item.unit)
            for item in items
        ]

    @abstractmethod
    def health(self) -> None:
        """Raise if compiled rules or configuration are unusable."""


def optional_memory_guard(config: Any) -> MemoryGuard | None:
    specs = config.ctx.namespaces.get(MemoryGuardProducer.TOP_NAME, {})
    enabled = config.ctx.globals.get("memory_guard_enabled", bool(specs))
    from jiuwen_memory.common.errors import ValidationError

    if not isinstance(enabled, bool):
        raise ValidationError("globals.memory_guard_enabled must be bool")
    if not enabled:
        return None
    if not specs:
        raise ValidationError("memory_guard_enabled requires memory_guard.default configuration")

    if set(specs) != {"default"} or specs["default"].new_instance:
        raise ValidationError("memory_guard requires one shared instance named default")
    return MemoryGuardProducer.build_named("default", config.ctx)
