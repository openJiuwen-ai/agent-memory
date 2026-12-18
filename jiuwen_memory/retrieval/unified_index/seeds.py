# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""种子适配：基础倒排/记忆向量、独立向量入口与固定种子。"""

from __future__ import annotations

import math
from typing import Any

from jiuwen_memory.common.errors import AuthenticationError, PermissionDeniedError
from jiuwen_memory.common.type_def import (
    EdgeRef,
    MemoryUnit,
    NodeKind,
    NodeRef,
    ParsedQuery,
    QueryContext,
    ScoredMemoryUnit,
    Seed,
    normalize_scores,
)
from jiuwen_memory.common.type_def.retrieval_filter import is_retrieval_candidate
from jiuwen_memory.config.unified_memory_index import UnifiedIndexConfig

_CHANNEL_KIND = {
    "source": NodeKind.SOURCE,
    "entity": NodeKind.ENTITY,
    "event": NodeKind.EVENT,
    "summary": NodeKind.SUMMARY,
}


def _scope_key(scope) -> tuple[str, str, str, str, str]:
    return (scope.org, scope.space, scope.user, scope.agent, scope.session)


def node_ref_for_unit(view: Any, unit: MemoryUnit) -> NodeRef:
    scope = unit.scope
    key = _scope_key(scope)
    if view is not None:
        for ref, _ in view.nodes().items():
            if ref.id == unit.id and _scope_key(ref.scope) == key:
                if ref.kind in {NodeKind.MEMORY, NodeKind.SUMMARY}:
                    return ref
    return NodeRef(scope, NodeKind.MEMORY, unit.id)


def _base_channel(candidate: ScoredMemoryUnit) -> str:
    value = getattr(candidate.channel, "value", str(candidate.channel))
    return "keyword" if value in {"keyword", "document"} else "memory"


class BaseSeedProvider:
    """Convert already-authorized base recall candidates into memory/keyword seeds."""

    def __init__(
        self,
        candidates: list[ScoredMemoryUnit],
        parsed: ParsedQuery,
        config: UnifiedIndexConfig,
        view: Any,
    ) -> None:
        self._candidates = candidates
        self._parsed = parsed
        self._config = config
        self._view = view

    def recall(self, ctx: QueryContext, *, verify_memory: bool = False) -> list[Seed]:
        groups: dict[str, list[tuple[float, NodeRef]]] = {"keyword": [], "memory": []}
        memory_candidates: list[ScoredMemoryUnit] = []
        for candidate in self._candidates:
            channel = _base_channel(candidate)
            if not self._config.seed_enabled(channel):
                continue
            ref = node_ref_for_unit(self._view, candidate.unit)
            groups[channel].append((float(candidate.score), ref))
            if channel == "memory":
                memory_candidates.append(candidate)
        if verify_memory and groups["memory"]:
            visible = self._visible_memory_candidates(ctx, memory_candidates)
            groups["memory"] = [
                item for item in groups["memory"]
                if item[1] in visible
            ]
        seeds: list[Seed] = []
        for channel, rows in groups.items():
            if not rows:
                continue
            rows.sort(key=lambda item: (-item[0], item[1].key()))
            raw = {index: score for index, (score, _) in enumerate(rows)}
            normalized = normalize_scores(raw)
            weight = float(self._config.seed_weight.get(channel, 1.0))
            for index, (score, ref) in enumerate(rows):
                seeds.append(
                    Seed(
                        target=ref,
                        channel=channel,
                        rank=index + 1,
                        raw_score=score,
                        normalized_score=normalized[index] * weight,
                        source="base",
                    )
                )
        return seeds


    def _visible_memory_candidates(
        self, ctx: QueryContext, candidates: list[ScoredMemoryUnit]
    ) -> set[NodeRef]:
        if ctx.readback is None:
            return set()
        by_scope: dict[tuple[str, str, str, str, str], tuple[Any, list[str]]] = {}
        for candidate in candidates:
            scope = candidate.unit.scope
            key = _scope_key(scope)
            _, ids = by_scope.setdefault(key, (scope, []))
            if candidate.unit.id not in ids:
                ids.append(candidate.unit.id)
        visible: set[NodeRef] = set()
        parsed = ctx.parsed
        filters = (
            getattr(parsed, "recheck_filters", None) if ctx.filters is None else ctx.filters
        )
        for scope, ids in by_scope.values():
            try:
                units = list(ctx.readback(scope, list(ids)))
            except (AuthenticationError, PermissionDeniedError):
                raise
            except Exception:  # noqa: BLE001 - unreadable memory seeds fall back to keyword
                continue
            for unit in units:
                if unit.scope != scope:
                    continue
                if parsed is not None and not is_retrieval_candidate(unit, parsed, filters=filters):
                    continue
                visible.add(node_ref_for_unit(self._view, unit))
        return visible


def _cosine(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    if not left or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    return dot / (left_norm * right_norm)


class GraphVectorSeedProvider:
    """Independent graph-node/edge vector entry points (source/entity/event/relation/summary)."""

    def __init__(
        self,
        parsed: ParsedQuery,
        config: UnifiedIndexConfig,
        view: Any,
        *,
        embedder: Any | None = None,
    ) -> None:
        self._parsed = parsed
        self._config = config
        self._view = view
        self._embedder = embedder
        self._query_vector: tuple[float, ...] = tuple(float(x) for x in (parsed.vector or ()))

    def _vector(self) -> tuple[float, ...]:
        if self._query_vector:
            return self._query_vector
        if self._embedder is None:
            return ()
        text = self._parsed.rewritten or self._parsed.raw
        if not text:
            return ()
        try:
            vectors = self._embedder.embed([text])
        except Exception:  # noqa: BLE001
            return ()
        if not vectors:
            return ()
        self._query_vector = tuple(float(item) for item in vectors[0])
        return self._query_vector

    def recall(self, ctx: QueryContext) -> list[Seed]:
        query_vector = self._vector()
        if not query_vector or self._view is None:
            return []
        vectors = self._view.vectors()
        seeds: list[Seed] = []
        for channel in ("source", "entity", "event", "relation", "summary"):
            if not self._config.seed_enabled(channel):
                continue
            scored: list[tuple[float, NodeRef | EdgeRef]] = []
            if channel == "relation":
                for target, entry in vectors.items():
                    if isinstance(target, EdgeRef):
                        score = _cosine(query_vector, entry.vector)
                        if score > 0:
                            scored.append((score, target))
            else:
                kind = _CHANNEL_KIND[channel]
                for target, entry in vectors.items():
                    if isinstance(target, NodeRef) and target.kind is kind:
                        score = _cosine(query_vector, entry.vector)
                        if score > 0:
                            scored.append((score, target))
            if not scored:
                continue
            scored.sort(key=lambda item: (-item[0], item[1].key()))
            top = scored[: int(self._config.seed_k[channel])]
            normalized = normalize_scores({i: score for i, (score, _) in enumerate(top)})
            weight = float(self._config.seed_weight.get(channel, 1.0))
            for index, (score, target) in enumerate(top):
                seeds.append(
                    Seed(
                        target=target,
                        channel=channel,
                        rank=index + 1,
                        raw_score=score,
                        normalized_score=normalized[index] * weight,
                        source="graph_vector",
                    )
                )
        return seeds


def fixed_seeds_from_extension(parsed: ParsedQuery) -> tuple[Seed, ...]:
    raw = parsed.extensions.get("unified_seeds")
    if not raw:
        return ()
    seeds: list[Seed] = []
    for item in raw:
        if isinstance(item, Seed):
            seeds.append(item)
            continue
        if not isinstance(item, dict):
            continue
        target_payload = item.get("target") or item.get("node")
        if not isinstance(target_payload, dict):
            continue
        try:
            if "kind" in target_payload and "scope" in target_payload:
                target: NodeRef | EdgeRef = NodeRef.from_dict(target_payload)
            else:
                target = NodeRef.from_dict(target_payload)
        except Exception:  # noqa: BLE001
            continue
        seeds.append(
            Seed(
                target=target,
                channel=str(item.get("channel", "memory")),
                rank=int(item.get("rank", 1)),
                raw_score=float(item.get("score", 1.0)),
                normalized_score=float(item.get("normalized_score", 1.0)),
                source=str(item.get("source", "fixed")),
            )
        )
    return tuple(seeds)


class UnifiedSeedProvider:
    """Combine base, graph-vector and fixed providers per seed_policy."""

    def __init__(
        self,
        candidates: list[ScoredMemoryUnit],
        parsed: ParsedQuery,
        config: UnifiedIndexConfig,
        view: Any,
        *,
        embedder: Any | None = None,
    ) -> None:
        self._config = config
        self._parsed = parsed
        self._base = BaseSeedProvider(candidates, parsed, config, view)
        self._graph = GraphVectorSeedProvider(parsed, config, view, embedder=embedder)

    def recall(self, ctx: QueryContext) -> list[Seed]:
        policy = self._config.seed_policy
        fixed = ctx.fixed_seeds or fixed_seeds_from_extension(self._parsed)
        if policy == "fixed":
            return self._dedupe(list(fixed))
        if policy == "vector_then_keyword":
            base = self._base.recall(ctx, verify_memory=True)
            graph = self._graph.recall(ctx)
            memory = [seed for seed in base if seed.channel == "memory"]
            keyword = [seed for seed in base if seed.channel == "keyword"]
            chosen = memory if memory else keyword
            return self._dedupe([*chosen, *graph])
        base = self._base.recall(ctx)
        graph = self._graph.recall(ctx)
        return self._dedupe([*base, *graph])

    def _dedupe(self, seeds: list[Seed]) -> list[Seed]:
        best: dict[tuple[Any, str], Seed] = {}
        for seed in seeds:
            if not self._config.seed_enabled(seed.channel):
                continue
            key = (seed.target.key(), seed.channel)
            current = best.get(key)
            if current is None or seed.normalized_score > current.normalized_score:
                best[key] = seed
        return sorted(
            best.values(),
            key=lambda seed: (seed.channel, -seed.normalized_score, seed.target.key()),
        )


__all__ = ["BaseSeedProvider", "GraphVectorSeedProvider", "UnifiedSeedProvider"]
