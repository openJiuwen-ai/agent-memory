# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""GraphMem：在已有倒排和层次引用上按需投影邻接关系，只输出新增证据。"""

from __future__ import annotations

from dataclasses import replace

from jiuwen_memory.common.type_def import MemoryUnit, ParsedQuery, RecallChannel, Scope, ScoredUnit
from jiuwen_memory.common.type_def.hierarchy import HierarchyStatus
from jiuwen_memory.common.type_def.retrieval_filter import (
    is_retrieval_candidate,
    matches_retrieval_filters,
)
from jiuwen_memory.storage.domain_store import DomainStore

from .recaller import Recaller

_SEEDS = 6
_TERMS = 4
_FANOUT = 8


def _is_child(seed: MemoryUnit, unit: MemoryUnit) -> bool:
    tree = seed.hierarchy
    child = unit.hierarchy
    if tree.kind is None or tree.kind != child.kind:
        return False
    if tree.status != HierarchyStatus.ACTIVE or child.status != HierarchyStatus.ACTIVE:
        return False
    if child.parent_id != seed.id or child.resolved_parent_scope(unit.scope) != seed.scope:
        return False
    for index, uid in enumerate(tree.child_ids[:_FANOUT]):
        if uid == unit.id and tree.child_scope_at(index, seed.scope) == unit.scope:
            return True
    return False


def _terms(values: list[str]) -> list[str]:
    return [value.strip() for value in values if value.strip()]


def _scenes(unit: MemoryUnit) -> list[str]:
    # 抽取器给所有推断结果附加的来源标记不能作为场景。
    return [tag for tag in _terms(unit.tags) if tag != "extracted"]


def _related_score(seed: MemoryUnit, unit: MemoryUnit) -> float:
    """倒排命中只是候选。真源确认父子、实体或场景，时间邻近仅作加权。"""
    if _is_child(seed, unit):
        return 1.0
    entity = not set(_terms(seed.entities)).isdisjoint(_terms(unit.entities))
    scene = not set(_scenes(seed)).isdisjoint(_scenes(unit))
    if not (entity or scene):
        return 0.0
    left, right = seed.temporal.t_event, unit.temporal.t_event
    bonus = 0.0
    if left and right and (left.tzinfo is None) == (right.tzinfo is None):
        bonus = 0.1 / (1 + abs((left - right).total_seconds()) / 86400)
    return 0.55 * entity + 0.3 * scene + bonus


class GraphMemRecaller(Recaller):
    """复用当前数据面的全文端口和授权回读，不持有跨请求状态。"""

    def __init__(
        self, domain: DomainStore, keyword: Recaller, vector: Recaller | None = None,
    ) -> None:
        self._domain = domain
        self._keyword = keyword
        self._vector = vector

    def health(self) -> None:
        self._keyword.health()

    def channel(self) -> RecallChannel:
        return RecallChannel.GRAPH

    def _read(self, scope: Scope, query: ParsedQuery, ids: list[str]) -> list[MemoryUnit]:
        if not ids:
            return []
        visible = []
        for unit in self._domain.get_for_recall(scope, ids):
            if not is_retrieval_candidate(unit, query, filters=query.scalar_filters):
                continue
            if matches_retrieval_filters(unit, query.recheck_filters):
                visible.append(unit)
        return visible

    def recall(self, scope: Scope, query: ParsedQuery, top_k: int) -> list[ScoredUnit]:
        if top_k <= 0:
            return []
        ranked = query.extensions.get("idxmem_candidates")
        if ranked is not None:
            return self._ranked_candidates(scope, query, ranked, top_k)
        seeds = self._seeds(scope, query)
        if not seeds:
            return []
        seed_ids = {seed.id for seed in seeds}
        neighbors = self._neighbors(scope, query, seeds)
        ids = [uid for uid in neighbors if uid not in seed_ids]
        scores: dict[str, float] = {}
        related = self._read(scope, query, ids)
        for unit in related:
            score = max(_related_score(seed, unit) for seed in seeds)
            if score > 0:
                scores[unit.id] = score

        # 跨会话定位摘要后再向下取一层，禁止递归发散。
        parents = sorted(
            (u for u in related if u.id in scores and u.hierarchy.child_ids),
            key=lambda u: (-scores[u.id], u.id),
        )[:_SEEDS]
        children = dict.fromkeys(uid for u in parents for uid in u.hierarchy.child_ids[:_FANOUT])
        for unit in self._read(scope, query, [uid for uid in children if uid not in seed_ids]):
            for parent in parents:
                if _is_child(parent, unit):
                    scores[unit.id] = max(scores.get(unit.id, 0.0), scores[parent.id] * 0.95)
        ranked = sorted(scores, key=lambda uid: (-scores[uid], uid))
        return [self._hit(uid, scores[uid]) for uid in ranked[:top_k]]

    def _hit(self, uid: str, score: float) -> ScoredUnit:
        return ScoredUnit(unit_id=uid, channel=self.channel(), score=score)

    def _ranked_candidates(
        self, scope: Scope, query: ParsedQuery, ranked: object, top_k: int,
    ) -> list[ScoredUnit]:
        # 仅传递单元 ID，分数由排序位置确定。所有外部候选均须经真源复核。
        if not isinstance(ranked, list) or not all(isinstance(i, str) for i in ranked[:top_k]):
            return []
        ids = list(dict.fromkeys(ranked[:top_k]))
        visible = {unit.id for unit in self._read(scope, query, ids)}
        return [self._hit(uid, 1 / (i + 1)) for i, uid in enumerate(ids) if uid in visible]

    def _seeds(self, scope: Scope, query: ParsedQuery) -> list[MemoryUnit]:
        # 向量索引可能滞后于真源。只在没有可见种子时回退全文。
        seeds = []
        for channel in (self._vector if query.vector else None, self._keyword):
            if channel is None:
                continue
            hits = channel.recall(scope, query, _SEEDS)
            seeds = self._read(scope, query, list(dict.fromkeys(h.unit_id for h in hits[:_SEEDS])))
            if seeds:
                break
        return seeds

    def _neighbors(
        self, scope: Scope, query: ParsedQuery, seeds: list[MemoryUnit],
    ) -> dict[str, None]:
        neighbors: dict[str, None] = {}
        terms: dict[str, None] = {}
        for seed in seeds:
            neighbors.update(dict.fromkeys(seed.hierarchy.child_ids[:_FANOUT]))
            for term in (*_terms(seed.entities), *_scenes(seed)):
                terms[term] = None
        text = (query.rewritten or query.raw).casefold()
        ordered = sorted(terms, key=lambda term: term.casefold() not in text)
        for term in ordered[:_TERMS]:
            # 不把原问题的实体或向量带入关系查询。过滤条件仍沿用原请求。
            probe = replace(query, raw=term, rewritten=term, keywords=[term],
                            tokens=[term], entities=[], vector=[])
            hits = self._keyword.recall(scope, probe, _FANOUT)
            neighbors.update(dict.fromkeys(hit.unit_id for hit in hits[:_FANOUT]))
        return neighbors
