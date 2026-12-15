# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded, content-free diagnostics for one authorized personal search."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from time import perf_counter

from jiuwen_memory.common.errors import BackendError, StorageRetrievalError
from jiuwen_memory.common.type_def import RecallChannel
from jiuwen_memory.retrieval.types import RetrievalResult, TrajectoryStep

_STAGES = frozenset({
    "parse", "recall", "fuse", "recheck", "rerank", "resolve", "threshold", "select",
    "secondary_rank", "content_pack", "disclose", "rollup", "schema_temporal",
})
_MAX_STEPS = 128
_CHANNELS = {item.value: item.value for item in RecallChannel}
_MAX_SAFE_INTEGER = 2**53 - 1  # Portal renders JSON numbers as JavaScript Number.


@dataclass(frozen=True)
class PersonalStep:
    stage: str
    group: int | None
    candidate_count: int | None
    cost_ms: float | None
    channel: str | None = None
    status: str = "ok"
    reason: str = ""
    layer: str | None = None


@dataclass(frozen=True)
class PersonalTrace:
    steps: list[PersonalStep]
    elapsed_ms: float
    status: str
    truncated: bool
    # One entry per returned hit, in response order. No record identifiers.
    selection: list[dict[str, int]]
    version: int = 1


def personal_error_trace(error: object) -> PersonalTrace | None:
    """Read the bounded diagnostic without changing the exception's type or status."""
    trace = getattr(error, "personal_retrieval_trace", None)
    return trace if isinstance(trace, PersonalTrace) else None


def _channel(value: object) -> str | None:
    return _CHANNELS.get(value) if isinstance(value, str) else None


def _candidate_count(step: TrajectoryStep) -> int | None:
    # Parse reports a token count, not candidates. A JSON boolean is not a count.
    count = step.candidate_count
    if step.stage == "parse" or isinstance(count, bool) or not isinstance(count, int):
        return None
    return count if 0 <= count <= _MAX_SAFE_INTEGER else None


def _cost_ms(step: TrajectoryStep, status: str) -> float | None:
    cost = step.cost_ms
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        return None
    if not 0 <= cost <= _MAX_SAFE_INTEGER:
        return None
    # Built-in stages without an independent timer report a placeholder zero.
    if cost == 0 and (step.stage in ("fuse", "recheck") or status == "skipped"):
        return None
    return round(cost, 3)


def _outcome(step: TrajectoryStep) -> tuple[str, str]:
    # Never forward arbitrary diagnostic text (provider errors, queries, IDs or metadata).
    detail = step.detail if isinstance(step.detail, dict) else {}
    # Rerank also reports the parser's rewrite status, even when reranking succeeded.
    if step.stage == "parse" and detail.get("rewrite") == "fallback":
        return "degraded", "rewrite_fallback"
    if "degraded" in detail or "error" in detail or detail.get("skipped") == "degraded":
        return "degraded", "stage_unavailable"
    if step.stage == "parse" and detail.get("rewrite") == "no_intent":
        return "skipped", "no_intent"
    if detail.get("skipped") in ("reranker_unavailable", "no_reranker_configured"):
        return "degraded", "stage_unavailable"
    if "skipped" in detail:
        return "skipped", "not_run"
    if step.stage == "parse" and detail.get("rewrite") in ("off", "used"):
        return "ok", "rewrite_" + detail["rewrite"]
    return "ok", ""


class PersonalTraceBuilder:
    """Collect only selected fields. Reserve the last slot for success or failure."""

    def __init__(self) -> None:
        self.started = perf_counter()
        self.group = 0
        self.steps: list[PersonalStep] = []
        self.selection: list[dict[str, int]] = []
        self.truncated = False
        self.degraded = False
        self.failed_channels: list[str] = []

    def _append(self, step: PersonalStep) -> None:
        self.degraded |= step.status == "degraded"
        if len(self.steps) < _MAX_STEPS - 1:
            self.steps.append(step)
        else:
            self.truncated = True

    def eligible(self, count: int, started: float) -> None:
        self.group += 1
        self._append(PersonalStep("eligible", self.group, count, _elapsed(started)))

    def collect(self, result: RetrievalResult, *, top_k: int | None = None) -> None:
        if result.errors:
            self.failed_channels = _failed_channels(result.errors)
        if not isinstance(result.trajectory, (list, tuple)):
            self._append(PersonalStep(
                "trajectory", self.group, None, None, status="degraded", reason="stage_unavailable",
            ))
            return
        for step in result.trajectory:
            if not isinstance(step, TrajectoryStep) or not isinstance(step.stage, str):
                continue
            if step.stage == "trace_truncated":
                self.truncated = True
                continue
            if step.stage not in _STAGES:
                continue
            if len(self.steps) >= _MAX_STEPS - 1:
                self.truncated = True
                # Only degradation can still affect the summary after the budget is spent.
                if self.degraded:
                    break
                self.degraded = _outcome(step)[0] == "degraded"
                continue
            status, reason = _outcome(step)
            # Packing and disclosure may themselves drop rows. Only report a cut
            # confirmed by the engine, never infer one from adjacent counts.
            detail = step.detail if isinstance(step.detail, dict) else {}
            if (top_k is not None and step.stage in ("content_pack", "disclose")
                    and detail.get("top_k_cut") == str(top_k)):
                self._append(PersonalStep("limit", self.group, top_k, None, reason="top_k"))
            channel = _channel(step.channel)
            layer = None
            if step.stage == "recall" and channel in ("keyword", "vector"):
                layer = next((
                    key for key in ("l0", "l1", "l2")
                    if detail.get("source") == f"{channel}_{key}"
                ), None)
            self._append(PersonalStep(
                step.stage, self.group, _candidate_count(step), _cost_ms(step, status),
                channel, status, reason, layer,
            ))

    def checked(self, count: int, started: float) -> None:
        self._append(PersonalStep("authorize", self.group, count, _elapsed(started)))

    def merged(self, started: float, *, limited: bool) -> None:
        self.steps.append(PersonalStep(
            "merge", None, len(self.selection), _elapsed(started),
            reason="top_k" if limited else "round_robin",
        ))

    def finish(self) -> PersonalTrace:
        return PersonalTrace(
            self.steps, _elapsed(self.started),
            "degraded" if self.degraded else "ok", self.truncated, self.selection,
        )

    def attach_failure(self, exc: BackendError | StorageRetrievalError) -> None:
        channels = self.failed_channels
        if isinstance(exc, StorageRetrievalError):
            channels = _failed_channels(exc.errors)
        failures = [
            PersonalStep("failure", self.group or None, None, None, channel, "failed",
                         "channel_failure")
            for channel in channels
        ] or [PersonalStep("failure", None, None, None, status="failed", reason="backend_failure")]
        # A failed channel may have multiple physical sources. Keep each channel once,
        # even when the successful earlier groups have already used the step budget.
        budget = _MAX_STEPS - len(failures)
        exc.personal_retrieval_trace = PersonalTrace(
            self.steps[:budget] + failures, _elapsed(self.started), "failed",
            self.truncated or len(self.steps) > budget, [],
        )


def _failed_channels(errors: Sequence[object]) -> list[str]:
    channels: list[str] = []
    for error in errors:
        channel = _channel(getattr(error, "channel", None))
        if channel and channel not in channels:
            channels.append(channel)
    return channels


def _elapsed(started: float) -> float:
    return round((perf_counter() - started) * 1000, 3)
