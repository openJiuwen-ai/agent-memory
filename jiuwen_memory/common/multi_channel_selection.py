# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""multi-channel 请求局部预算、独立 RRF、初排、rearrangement 与双段选择。

Request-local budgets, independent route RRF, initial ranking, rearrangement
features, and dual-stage selection for multi-channel retrieval.
"""

from __future__ import annotations

import math
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def import (
    ChannelEvidence,
    RecallBatch,
    RecallChannel,
    ScoredMemoryUnit,
)

MULTI_CHANNEL_SCHEME = "multi_channel_scheme_v1"
MULTI_CHANNEL_BM25_SOURCE = "memory_page_bm25"
MULTI_CHANNEL_QMD_SOURCE = "qmd_consensus"
MULTI_CHANNEL_DENSE_SOURCE = "dense_leaf"
MULTI_CHANNEL_RRF_K = 60
MULTI_CHANNEL_RESULT_LIMIT = 24
MULTI_CHANNEL_HEAD_LIMIT = 10
MULTI_CHANNEL_PRE_CUT_RATIO = 2.5
MULTI_CHANNEL_ROUTE_LIMIT_EXTENSION = "_multi_channel_route_limit"

_BASE_FEATURES = ("bm25", "tfidf", "coverage", "proximity", "position", "length")
_PARENT_FEATURES = ("parent_bm25", "parent_coverage", "parent_proximity", "parent_rank")
_FEEDBACK_FEATURES = (
    "feedback_leaf_bm25", "feedback_leaf_tfidf", "feedback_leaf_coverage",
)
_TAIL_WEIGHTS = {
    "rrf": 1.50, "bm25": 0.30, "tfidf": 0.15, "coverage": 0.225,
    "proximity": 0.075, "position": 0.0375, "length": 0.015,
}
_PARENT_WEIGHTS = {
    "parent_bm25": 0.65, "parent_coverage": 0.45,
    "parent_proximity": 0.20, "parent_rank": 0.30,
}
_FEEDBACK_WEIGHTS = {
    "feedback_leaf_bm25": 0.35, "feedback_leaf_tfidf": 0.10,
    "feedback_leaf_coverage": 0.125,
}
_HEAD_WEIGHTS = {
    **_TAIL_WEIGHTS,
    "rrf": 3.0,
    **_PARENT_WEIGHTS,
    "speaker_match": 2.25,
    "head_feedback_leaf_bm25": 0.70,
    "head_feedback_leaf_tfidf": 0.20,
    "head_feedback_leaf_coverage": 0.25,
    "leaf_char": 3.0,
    "diverse_leaf_word": 1.5,
}


@dataclass(frozen=True, slots=True)
class MultiChannelBudget:
    """单次请求的结果、头部、尾部和 precut 名额。 / Result, head, tail, and precut quotas for one request."""

    requested_top_k: int
    target: int
    head_size: int
    tail_size: int
    precut_limit: int


@dataclass(frozen=True, slots=True)
class MultiChannelPolicy:
    """已审核的固定比率运行点；不接受任意逐请求权重。

    Reviewed fixed-ratio operating point; arbitrary per-request weights are rejected.
    """

    result_limit: int = MULTI_CHANNEL_RESULT_LIMIT
    scale_to_request_top_k: bool = False
    dense_head_weight: float = 3.0
    dense_tail_weight: float = 8.0
    traditional_features_enabled: bool = True
    parent_features_enabled: bool = True

    @property
    def route_limit(self) -> int:
        return self.result_limit

    @property
    def precut_limit(self) -> int:
        return math.ceil(MULTI_CHANNEL_PRE_CUT_RATIO * self.result_limit)

    def budget_for(self, top_k: int) -> MultiChannelBudget:
        if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k <= 0:
            raise ValidationError("top_k must be a positive integer")
        target = min(top_k, self.result_limit)
        head = min(MULTI_CHANNEL_HEAD_LIMIT, target)
        return MultiChannelBudget(top_k, target, head, target - head, self.precut_limit)

    def for_request_top_k(self, top_k: int) -> MultiChannelPolicy:
        if not self.scale_to_request_top_k or top_k <= self.result_limit:
            return self
        return replace(self, result_limit=top_k)


@dataclass
class MultiChannelPrecutFeatures:
    """precut 候选的 speaker、feedback 和 n-gram 特征。

    Speaker, feedback, and n-gram features for precut candidates.
    """

    speaker_match: dict[str, float]
    tail_feedback: dict[str, dict[str, float]]
    head_feedback: dict[str, dict[str, float]]
    leaf_char: dict[str, float]
    diverse_leaf_word: dict[str, float]
    diagnostics: dict[str, int] = field(default_factory=dict)


@dataclass
class MultiChannelInitialRanking:
    """完整候选并集的初排及后续阶段所需局部统计。

    Initial full-union ranking and request-local statistics for later stages.
    """

    candidates: list[ScoredMemoryUnit]
    rrf_scores: dict[str, float]
    traditional_features: dict[str, dict[str, float]]
    parent_features: dict[str, dict[str, float]]
    dense_scores: dict[str, float] = field(default_factory=dict)
    diagnostics: dict[str, int] = field(default_factory=dict)


@dataclass
class MultiChannelPreparedScores:
    """rearrangement 已算好的 head/tail 分和顺序。

    Prepared head/tail scores and orders produced by rearrangement.
    """

    candidates: list[ScoredMemoryUnit]
    tail_order: list[str]
    head_scores: dict[str, float]
    tail_base_scores: dict[str, float]
    tail_scores: dict[str, float]


def _finite(value: float, name: str, unit_id: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValidationError(f"multi-channel feature {name} for {unit_id} is not finite")
    return float(value)


def _rows(
    rows: Mapping[str, Mapping[str, float]], unit_ids: Sequence[str],
    features: Sequence[str], name: str,
) -> dict[str, dict[str, float]]:
    expected = set(unit_ids)
    if set(rows) != expected:
        raise ValidationError(f"multi-channel {name} rows do not match candidate IDs")
    result = {}
    for unit_id in unit_ids:
        if set(rows[unit_id]) != set(features):
            raise ValidationError(f"multi-channel {name} features differ for {unit_id}")
        result[unit_id] = {
            feature: _finite(rows[unit_id][feature], f"{name}.{feature}", unit_id)
            for feature in features
        }
    return result


def _scalar_rows(
    rows: Mapping[str, float], unit_ids: Sequence[str], name: str,
) -> dict[str, float]:
    if set(rows) != set(unit_ids):
        raise ValidationError(f"multi-channel {name} rows do not match candidate IDs")
    return {unit_id: _finite(rows[unit_id], name, unit_id) for unit_id in unit_ids}


def _maximum(rows: Mapping[str, Mapping[str, float]], feature: str) -> float:
    return max((values[feature] for values in rows.values()), default=0.0)


def _normalized(value: float, maximum: float, name: str, unit_id: str) -> float:
    return _finite(value / maximum if maximum > 0 else 0.0, name, unit_id)


def _weighted(
    unit_id: str, rows: Mapping[str, Mapping[str, float]], maxima: Mapping[str, float],
    weights: Mapping[str, float],
) -> float:
    return _finite(sum(
        weight * _normalized(rows[unit_id][name], maxima[name], name, unit_id)
        for name, weight in weights.items()
    ), "weighted_score", unit_id)


def rank_traditional_union(
    candidates: Sequence[ScoredMemoryUnit], rrf_scores: Mapping[str, float],
    traditional: Mapping[str, Mapping[str, float]], *, enabled: bool = True,
) -> list[ScoredMemoryUnit]:
    """在完整并集上归一化传统特征并确定 precut 前顺序。

    Normalize traditional features over the full union and order candidates before precut.
    """
    ids = [candidate.unit_id for candidate in candidates]
    if len(set(ids)) != len(ids) or set(rrf_scores) != set(ids):
        raise ValidationError("initial ranking requires unique union IDs and RRF scores")
    rows = _rows(traditional, ids, _BASE_FEATURES, "traditional_features")
    raw = {unit_id: {"rrf": rrf_scores[unit_id], **rows[unit_id]} for unit_id in ids}
    weights = dict(_TAIL_WEIGHTS)
    if not enabled:
        weights = {"rrf": weights["rrf"], **dict.fromkeys(_BASE_FEATURES, 0.0)}
    maxima = {name: _maximum(raw, name) for name in weights}
    by_id = {candidate.unit_id: candidate for candidate in candidates}
    ranked = [
        replace(by_id[unit_id], score=_weighted(unit_id, raw, maxima, weights))
        for unit_id in ids
    ]
    ranked.sort(key=lambda item: (-item.score, -rrf_scores[item.unit_id], item.unit_id))
    return ranked


def rank_initial(
    batches: Sequence[RecallBatch[ScoredMemoryUnit]],
    traditional: Mapping[str, Mapping[str, float]],
    parent: Mapping[str, Mapping[str, float]], policy: MultiChannelPolicy,
    *, dense_scores: Mapping[str, float] | None = None,
) -> MultiChannelInitialRanking:
    """BM25、QMD、dense 分别从 1 排名并独立累加 RRF 票。

    Rank BM25, QMD, and dense from one independently and accumulate separate RRF votes.
    """
    sources = {MULTI_CHANNEL_BM25_SOURCE, MULTI_CHANNEL_QMD_SOURCE, MULTI_CHANNEL_DENSE_SOURCE}
    if len(batches) != 3 or {batch.source for batch in batches} != sources:
        raise ValidationError("multi-channel retrieval requires exactly the three fixed routes")
    expected_channels = {
        MULTI_CHANNEL_BM25_SOURCE: RecallChannel.KEYWORD,
        MULTI_CHANNEL_QMD_SOURCE: RecallChannel.QMD,
        MULTI_CHANNEL_DENSE_SOURCE: RecallChannel.VECTOR,
    }
    rrf: dict[str, float] = {}
    representatives: dict[str, ScoredMemoryUnit] = {}
    evidence: dict[str, list[ChannelEvidence]] = {}
    roots: dict[str, list[str]] = {}
    counts: dict[str, int] = {}
    for batch in batches:
        expected_channel = expected_channels.get(batch.source)
        if expected_channel is None or batch.channel != expected_channel:
            raise ValidationError(f"route {batch.source} has the wrong recall channel")
        seen: set[str] = set()
        ordered = []
        for hit in batch.candidates:
            if hit.unit_id in seen:
                continue
            seen.add(hit.unit_id)
            ordered.append(hit)
        if len(ordered) > policy.route_limit:
            raise ValidationError(f"route {batch.source} exceeds its leaf limit")
        counts[batch.source] = len(ordered)
        for rank, hit in enumerate(ordered, start=1):
            unit_id = hit.unit_id
            if hit.unit.hierarchy.child_ids:
                raise ValidationError(f"route returned a non-final leaf {unit_id}")
            score = _finite(hit.score, f"route.{batch.source}", unit_id)
            contribution = 1.0 / (MULTI_CHANNEL_RRF_K + rank)
            rrf[unit_id] = rrf.get(unit_id, 0.0) + contribution
            if unit_id not in representatives:
                representatives[unit_id] = ScoredMemoryUnit(
                    unit=hit.unit, score=0.0, channel=batch.channel,
                )
            evidence.setdefault(unit_id, []).append(ChannelEvidence(
                channel=batch.channel, rank=rank - 1, score=score,
                weight=1.0, contribution=contribution,
            ))
            merged_roots = roots.setdefault(unit_id, [])
            for root in hit.route_roots:
                if root not in merged_roots:
                    merged_roots.append(root)
    ids = list(rrf)
    if len(ids) > 3 * policy.route_limit:
        raise ValidationError("union exceeds three routes of unique leaves")
    traditional_rows = _rows(traditional, ids, _BASE_FEATURES, "traditional_features")
    parent_rows = _rows(parent, ids, _PARENT_FEATURES, "parent_features")
    union = [
        replace(
            representatives[unit_id], evidence=evidence[unit_id],
            route_roots=tuple(roots.get(unit_id, ())),
        )
        for unit_id in ids
    ]
    candidates = rank_traditional_union(
        union, rrf, traditional_rows, enabled=policy.traditional_features_enabled,
    )
    return MultiChannelInitialRanking(
        candidates=candidates, rrf_scores=rrf, traditional_features=traditional_rows,
        parent_features=parent_rows, dense_scores=dict(dense_scores or {}),
        diagnostics={**{f"route_{name}_leaves": count for name, count in counts.items()},
                     "union_candidates": len(candidates)},
    )


def prepare_selection(
    initial: MultiChannelInitialRanking, candidates: Sequence[ScoredMemoryUnit],
    features: MultiChannelPrecutFeatures, policy: MultiChannelPolicy,
    *, allow_missing_dense: bool = True,
) -> MultiChannelPreparedScores:
    """计算 precut 内独立 head/tail 分；缺失 dense 不伪造存储零分。

    Compute separate head/tail scores inside precut; missing dense values are not
    fabricated by storage.
    """
    selected = list(candidates)
    ids = [item.unit_id for item in selected]
    if len(set(ids)) != len(ids) or set(ids) - initial.rrf_scores.keys():
        raise ValidationError("precut candidates must be a unique subset of the union")
    parent = initial.parent_features
    parent_maxima = {name: _maximum(parent, name) for name in _PARENT_FEATURES}
    speaker = _scalar_rows(features.speaker_match, ids, "speaker_match")
    tail_feedback = _rows(features.tail_feedback, ids, _FEEDBACK_FEATURES, "tail_feedback")
    head_raw = _rows(features.head_feedback, ids, _FEEDBACK_FEATURES, "head_feedback")
    head_feedback = {
        unit_id: {f"head_{name}": value for name, value in head_raw[unit_id].items()}
        for unit_id in ids
    }
    leaf_char = _scalar_rows(features.leaf_char, ids, "leaf_char")
    diverse_word = _scalar_rows(features.diverse_leaf_word, ids, "diverse_leaf_word")
    missing = set(ids) - initial.dense_scores.keys()
    if missing and not allow_missing_dense:
        raise ValidationError("dense scores do not cover every precut candidate")
    dense = {unit_id: initial.dense_scores.get(unit_id, 0.0) for unit_id in ids}
    speaker_max = max(speaker.values(), default=0.0)
    feedback_maxima = {name: _maximum(tail_feedback, name) for name in _FEEDBACK_FEATURES}
    parent_weights = _PARENT_WEIGHTS if policy.parent_features_enabled else {}
    tail: dict[str, float] = {}
    by_id = {item.unit_id: item for item in selected}
    for unit_id in ids:
        score = by_id[unit_id].score
        score += _weighted(unit_id, parent, parent_maxima, parent_weights)
        score += 1.5 * _normalized(speaker[unit_id], speaker_max, "speaker_match", unit_id)
        score += _weighted(unit_id, tail_feedback, feedback_maxima, _FEEDBACK_WEIGHTS)
        tail[unit_id] = _finite(score, "tail_before_dense", unit_id)
    tail_order = sorted(ids, key=lambda uid: (-tail[uid], -initial.rrf_scores[uid], uid))
    head_rows = {
        unit_id: {
            "rrf": initial.rrf_scores[unit_id], **initial.traditional_features[unit_id],
            **parent[unit_id], "speaker_match": speaker[unit_id],
            **head_feedback[unit_id], "leaf_char": leaf_char[unit_id],
            "diverse_leaf_word": diverse_word[unit_id],
        } for unit_id in tail_order
    }
    weights = dict(_HEAD_WEIGHTS)
    if not policy.traditional_features_enabled:
        weights.update(dict.fromkeys(_BASE_FEATURES, 0.0))
    if not policy.parent_features_enabled:
        weights.update(dict.fromkeys(_PARENT_FEATURES, 0.0))
    head_maxima = {name: _maximum(head_rows, name) for name in weights}
    dense_head = {uid: max(0.0, dense[uid]) for uid in tail_order}
    dense_head_max = max(dense_head.values(), default=0.0)
    heads: dict[str, float] = {}
    for unit_id in tail_order:
        heads[unit_id] = _finite(
            _weighted(unit_id, head_rows, head_maxima, weights)
            + policy.dense_head_weight * _normalized(
                dense_head[unit_id], dense_head_max, "dense_head", unit_id,
            ), "head_after_dense", unit_id,
        )
        tail[unit_id] = _finite(
            tail[unit_id] + policy.dense_tail_weight * dense[unit_id],
            "tail_after_dense", unit_id,
        )
    base = {uid: tail[uid] - policy.dense_tail_weight * dense[uid] for uid in ids}
    return MultiChannelPreparedScores(selected, tail_order, heads, base, tail)


def dual_stage_select(
    prepared: MultiChannelPreparedScores, initial: MultiChannelInitialRanking,
    budget: MultiChannelBudget,
) -> list[ScoredMemoryUnit]:
    """先选 head，再从剩余 ID 补 tail，绝不重复。

    Select the head first, then fill the tail from remaining IDs without duplicates.
    """
    by_id = {item.unit_id: item for item in prepared.candidates}
    if len(by_id) != len(prepared.candidates):
        raise ValidationError("dual-stage selection rejects duplicate IDs")
    head_order = sorted(prepared.tail_order, key=lambda uid: (
        -prepared.head_scores[uid], -initial.rrf_scores[uid], uid,
    ))
    head = head_order[:budget.head_size]
    chosen = set(head)
    tail = sorted(
        (uid for uid in prepared.tail_order if uid not in chosen),
        key=lambda uid: (-prepared.tail_scores[uid], -initial.rrf_scores[uid], uid),
    )[:budget.tail_size]
    return [
        replace(by_id[uid], score=prepared.tail_scores[uid])
        for uid in [*head, *tail]
    ]


@dataclass(frozen=True, slots=True)
class MultiChannelSelectionContext:
    """仅在当前请求的 rearrangement/selector 调用期间可见的分数上下文。

    Score context visible only during this request's rearrangement/selector calls.
    """

    prepared: MultiChannelPreparedScores
    initial: MultiChannelInitialRanking
    budget: MultiChannelBudget


_SELECTION_CONTEXT: ContextVar[MultiChannelSelectionContext | None] = ContextVar(
    "multi_channel_selection_context", default=None,
)


@contextmanager
def use_multi_channel_selection(
    context: MultiChannelSelectionContext,
) -> Iterator[None]:
    """设置并在 finally 重置 ContextVar，禁止请求数据驻留共享插件。

    Set and reset a ContextVar in finally so request data never resides in shared plugins.
    """
    token = _SELECTION_CONTEXT.set(context)
    try:
        yield
    finally:
        _SELECTION_CONTEXT.reset(token)


def current_multi_channel_selection() -> MultiChannelSelectionContext:
    """读取当前请求上下文；缺失时明确失败而不是回退普通选择。

    Read the current request context and fail explicitly instead of falling back to
    ordinary selection.
    """
    context = _SELECTION_CONTEXT.get()
    if context is None:
        raise ValidationError("multi-channel selection context is not active")
    return context
