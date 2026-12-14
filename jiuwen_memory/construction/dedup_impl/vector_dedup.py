# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""向量去重召回：Embedder → VectorStore.search → 加载 unit → 聚合。

召回命中 id 为 chunk 复合 id（``{unit_id}-{chunk_id}``），按记录 metadata 的
``unit_id`` 归并到 unit 粒度（同 unit 多 chunk 取 MaxP），再按相似度阈值过滤。
向量开关关闭时装配不选本路（改用 KeywordDedup），但本实现自身不感知。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from jiuwen_memory.common.chunker.base import Chunker, ChunkerProducer
from jiuwen_memory.common.embedder.base import Embedder, EmbedderProducer
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.type_def import (
    FilterClause,
    FilterOp,
    LifecycleState,
    MemoryUnit,
    Scope,
)
from jiuwen_memory.construction.base import OperatorType
from jiuwen_memory.construction.common import VectorProjectionSpec, project_vector_text
from jiuwen_memory.construction.dedup import (
    Dedup,
    DedupBatchContext,
    DedupProducer,
    credential_filter_clause,
    is_credential_dedup_isolated,
    is_memory_class_dedup_isolated,
    memory_type_filter_clauses,
    memory_type_matches,
    same_scope,
    sort_dedup_hits,
)
from jiuwen_memory.construction.dedup_impl.batch_context import (
    BasicDedupBatchContext,
    load_units_batch,
)
from jiuwen_memory.storage.capability import StoreCapability, capabilities_of
from jiuwen_memory.storage.store_manager import (
    StoreManager,
    StoreManagerProducer,
    resolve_name,
)
from jiuwen_memory.storage.types import ScoredID, VectorQuery
from jiuwen_memory.storage.vector import resolve_search_batch

logger = get_logger(__name__)
_SUPPORTED_PEER_METRICS = frozenset({"cosine", "ip"})


def _unit_id_from_record_id(record_id: str) -> str:
    """从向量索引 record_id (格式 ``{unit_id}-{chunk_id}``) 中提取 unit_id。

    VectorIndexBuilder 使用 f"{unit.id}-{chunk.id}" 格式，chunk.id 为整数 seq。
    取最后一个 "-" 前的部分作为 unit_id。
    """
    parts = record_id.rsplit("-", 1)
    return parts[0] if len(parts) == 2 else record_id


class VectorDedup(Dedup):
    """向量语义去重召回路（包一个 VectorStore + Embedder）。"""

    def __init__(
        self,
        storage: StoreManager,
        embedder: Embedder,
        *,
        chunker: Chunker | None = None,
        vector_name: str = "default",
        kv_name: str = "default",
        min_similarity: float = 0.5,
        top_k: int = 5,
        tier_filter: bool = True,
        scope_filter: bool = True,
    ) -> None:
        super().__init__(
            storage.kv(kv_name),
            min_similarity=min_similarity,
            top_k=top_k,
            tier_filter=tier_filter,
            scope_filter=scope_filter,
        )
        self._vector_store = storage.vector(vector_name)
        self._embedder = embedder
        self._chunker = chunker

    def operator_type(self) -> OperatorType:
        return OperatorType.EVOLVER  # 去重召回服务于 evolver，复用其算子类型

    def health(self) -> None:
        return None

    def _build_filters(self, candidate: MemoryUnit) -> list[FilterClause]:
        filters: list[FilterClause] = [
            *memory_type_filter_clauses(candidate),
            credential_filter_clause(candidate),
        ]
        if self._tier_filter:
            filters.append(
                FilterClause(field="tier", op=FilterOp.EQ, value=candidate.tier.value)
            )
        return filters

    def _is_eligible_unit(
        self,
        candidate: MemoryUnit,
        unit: MemoryUnit,
        *,
        check_tier: bool,
    ) -> bool:
        """与 recall 一致的后置隔离与有效性过滤。"""
        if unit.lifecycle != LifecycleState.ACTIVE:
            return False
        if check_tier and self._tier_filter and unit.tier != candidate.tier:
            return False
        if not memory_type_matches(candidate, unit):
            return False
        if is_credential_dedup_isolated(candidate, unit):
            return False
        if is_memory_class_dedup_isolated(candidate, unit):
            return False
        if self._scope_filter and not same_scope(unit.scope, candidate.scope):
            return False
        if unit.id == candidate.id:
            return False
        if unit.system_metadata.get("middle") == "true":
            return False
        return True

    def _aggregate_hits(
        self,
        candidate: MemoryUnit,
        hits: Sequence[ScoredID],
        loaded_units: Mapping[str, MemoryUnit],
    ) -> list[tuple[MemoryUnit, float]]:
        aggregated: dict[str, tuple[MemoryUnit, float]] = {}
        for scored_id in hits:
            if scored_id.score < self._min_similarity:
                continue
            unit_id = _unit_id_from_record_id(scored_id.id)
            unit = loaded_units.get(unit_id)
            if unit is None or not self._is_eligible_unit(
                candidate, unit, check_tier=False
            ):
                continue
            if unit.id not in aggregated or scored_id.score > aggregated[unit.id][1]:
                aggregated[unit.id] = (unit, scored_id.score)
        return sort_dedup_hits(aggregated.values())

    def _embed_contents(
        self,
        contents: Sequence[str],
        cache: dict[str, list[float]],
    ) -> None:
        """批量向量化缺失文本写入 cache；整批失败时逐条降级，避免单条坏输入拖垮整批。"""
        missing = list(dict.fromkeys(text for text in contents if text not in cache))
        if not missing:
            return
        try:
            vectors = self._embedder.embed(missing)
            if len(vectors) == len(missing):
                for text, vec in zip(missing, vectors):
                    cache[text] = list(vec)
                return
            logger.warning(
                "VectorDedup: batch embed size mismatch (%d != %d), falling back",
                len(vectors),
                len(missing),
            )
        except Exception as exc:
            logger.warning(
                "VectorDedup: embed failed for %d item(s): %s",
                len(missing),
                exc,
            )
        if len(missing) == 1:
            return
        for text in missing:
            try:
                cache[text] = list(self._embedder.embed([text])[0])
            except Exception as exc:
                logger.warning("VectorDedup: single embed failed: %s", exc)

    def _supports_search_batch(self) -> bool:
        try:
            return StoreCapability.BATCH_SEARCH in capabilities_of(self._vector_store)
        except Exception:
            return False

    def _peer_similarity_metric(self) -> str | None:
        try:
            if not bool(self._vector_store.score_higher_is_better()):
                return None
            metric_fn = getattr(self._vector_store, "similarity_metric", None)
            metric = metric_fn() if callable(metric_fn) else None
        except Exception:
            return None
        if isinstance(metric, str) and metric in _SUPPORTED_PEER_METRICS:
            return metric
        return None

    def _search_scope_group(
        self,
        scope: Scope,
        items: Sequence[tuple[int, MemoryUnit, VectorQuery]],
        *,
        use_batch: bool,
    ) -> dict[int, list[ScoredID]]:
        """执行同一 scope 组内的向量召回；支持原生批量时优先走 ``search_batch``，异常回退逐条。"""
        raw_hits_by_idx: dict[int, list[ScoredID]] = {}
        batch_hits: list[list[ScoredID]] | None = None
        if use_batch:
            queries = [query for _, _, query in items]
            try:
                search_batch_fn = resolve_search_batch(self._vector_store)
                candidate_hits = search_batch_fn(scope, queries)
                if len(candidate_hits) == len(items):
                    batch_hits = candidate_hits
                else:
                    logger.warning(
                        "VectorDedup: BatchSearchableVectorStore.search_batch size mismatch "
                        "(%d != %d), falling back to single search",
                        len(candidate_hits),
                        len(items),
                    )
            except Exception as exc:
                logger.warning(
                    "VectorDedup: BatchSearchableVectorStore.search_batch failed for %d items, "
                    "falling back to single search: %s",
                    len(items),
                    exc,
                )

        if batch_hits is not None:
            hits_iter: list[tuple[int, MemoryUnit, list[ScoredID]]] = [
                (idx, candidate, hits)
                for (idx, candidate, _), hits in zip(items, batch_hits)
            ]
        else:
            hits_iter = []
            for idx, candidate, query in items:
                try:
                    hits = self._vector_store.search(scope, query)
                except Exception as exc:
                    logger.warning(
                        "VectorDedup: VectorStore.search failed for %s, recall empty: %s",
                        candidate.id[:8],
                        exc,
                    )
                    continue
                hits_iter.append((idx, candidate, hits))

        for idx, candidate, hits in hits_iter:
            logger.info(
                "[trace/dedup] vector_recall | candidate_id=%s | vector_store=%s "
                "| scope=%r | raw_hits=%d",
                candidate.id[:8],
                type(self._vector_store).__name__,
                scope,
                len(hits),
            )
            filtered_hits = [
                h for h in hits if not h.id.startswith(candidate.id + "-")
            ]
            if filtered_hits:
                raw_hits_by_idx[idx] = filtered_hits
        return raw_hits_by_idx

    def _recall_batch_with_vectors(
        self, candidates: Sequence[MemoryUnit]
    ) -> tuple[list[list[tuple[MemoryUnit, float]]], dict[str, list[float]]]:
        if not candidates:
            return [], {}
        vectors_by_content: dict[str, list[float]] = {}
        self._embed_contents([c.content for c in candidates], vectors_by_content)

        grouped_queries: dict[
            tuple[str, str, str, str, str],
            tuple[Scope, list[tuple[int, MemoryUnit, VectorQuery]]],
        ] = {}
        for idx, candidate in enumerate(candidates):
            vec = vectors_by_content.get(candidate.content)
            if vec is None:
                continue
            scope = candidate.scope
            query = VectorQuery(
                vector=vec,
                top_k=self._top_k,
                filters=self._build_filters(candidate),
            )
            key = _scope_key(scope)
            if key not in grouped_queries:
                grouped_queries[key] = (scope, [])
            grouped_queries[key][1].append((idx, candidate, query))

        use_batch = self._supports_search_batch()
        raw_hits_by_idx: dict[int, list[ScoredID]] = {}
        for scope, items in grouped_queries.values():
            raw_hits_by_idx.update(
                self._search_scope_group(scope, items, use_batch=use_batch)
            )

        # 按 scope 批量从 KV 加载命中的 unit（避免 N * top_k 次单条 KV 读）
        needed_ids_by_scope: dict[tuple[str, str, str, str, str], tuple[Scope, list[str]]] = {}
        for idx, hits in raw_hits_by_idx.items():
            scope = candidates[idx].scope
            key = _scope_key(scope)
            if key not in needed_ids_by_scope:
                needed_ids_by_scope[key] = (scope, [])
            id_bucket = needed_ids_by_scope[key][1]
            for scored_id in hits:
                if scored_id.score >= self._min_similarity:
                    id_bucket.append(_unit_id_from_record_id(scored_id.id))

        loaded_by_scope: dict[tuple[str, str, str, str, str], dict[str, MemoryUnit]] = {}
        for key, (scope, unit_ids) in needed_ids_by_scope.items():
            loaded_by_scope[key] = load_units_batch(
                self._kv, scope, unit_ids, fallback_load=self._load_unit
            )

        results: list[list[tuple[MemoryUnit, float]]] = [[] for _ in candidates]
        for idx, hits in raw_hits_by_idx.items():
            candidate = candidates[idx]
            loaded = loaded_by_scope.get(_scope_key(candidate.scope), {})
            results[idx] = self._aggregate_hits(candidate, hits, loaded)
        return results, vectors_by_content

    def recall(self, candidate: MemoryUnit) -> list[tuple[MemoryUnit, float]]:
        # Step A: 向量化候选
        try:
            candidate_vector = self._embedder.embed([candidate.content])[0]
        except Exception as exc:
            logger.warning(
                "VectorDedup: Embedder failed for %s, recall empty: %s",
                candidate.id[:8], exc,
            )
            return []

        # Step B: 召回已有相似记忆。类型隔离谓词（mem2.0 §2.3）恒下推——不加时
        # 同空间的高相似经验条目会占满 top_k 名额，对话候选因此漏召回同类。后端
        # 不消费 filters 时由聚合阶段的 memory_type_matches 复核兜底（见下）。
        query = VectorQuery(
            vector=candidate_vector,
            top_k=self._top_k,
            filters=self._build_filters(candidate),
        )

        scope = candidate.scope
        try:
            hits = self._vector_store.search(scope, query)
        except Exception as exc:
            logger.warning(
                "VectorDedup: VectorStore.search failed for %s, recall empty: %s",
                candidate.id[:8], exc,
            )
            return []

        logger.info(
            "[trace/dedup] vector_recall | candidate_id=%s | vector_store=%s "
            "| scope=%r | raw_hits=%d",
            candidate.id[:8],
            type(self._vector_store).__name__,
            scope,
            len(hits),
        )

        # 过滤掉候选自身的向量记录（unit.id-{chunk.id} 格式）
        hits = [h for h in hits if not h.id.startswith(candidate.id + "-")]
        if not hits:
            return []

        needed_ids = [
            _unit_id_from_record_id(scored_id.id)
            for scored_id in hits
            if scored_id.score >= self._min_similarity
        ]
        loaded = load_units_batch(
            self._kv, scope, needed_ids, fallback_load=self._load_unit
        )
        return self._aggregate_hits(candidate, hits, loaded)

    def _has_custom_recall(self) -> bool:
        """子类覆写或测试桩 monkeypatch 了 recall 时，经由 recall 保持兼容。"""
        return "recall" in self.__dict__ or type(self).recall is not VectorDedup.recall

    def supports_batch_recall(self) -> bool:
        return not self._has_custom_recall()

    def vector_projection(self) -> VectorProjectionSpec | None:
        if self._chunker is None:
            return None
        return VectorProjectionSpec(chunker=self._chunker, embedder=self._embedder)

    def recall_batch(
        self, candidates: Sequence[MemoryUnit]
    ) -> list[list[tuple[MemoryUnit, float]]]:
        if self._has_custom_recall():
            return [self.recall(candidate) for candidate in candidates]
        results, _ = self._recall_batch_with_vectors(candidates)
        return results

    def begin_batch(self, candidates: Sequence[MemoryUnit]) -> DedupBatchContext:
        if self._has_custom_recall():
            return BasicDedupBatchContext(
                [self.recall(candidate) for candidate in candidates],
                top_k=self._top_k,
            )
        results, vectors_by_content = self._recall_batch_with_vectors(candidates)
        metric = self._peer_similarity_metric()
        if metric is None or self._chunker is None:
            return BasicDedupBatchContext(results, top_k=self._top_k)
        return _VectorDedupBatchContext(
            self,
            results,
            vectors_by_content,
            top_k=self._top_k,
            metric=metric,
        )

    def score_peers_in_memory(
        self,
        candidate: MemoryUnit,
        peers: Sequence[MemoryUnit],
        vectors_by_content: dict[str, list[float]],
        *,
        metric: str = "cosine",
    ) -> list[tuple[MemoryUnit, float]]:
        """在内存中按索引投影（searchable_text + Chunker + MaxP）与后端一致度量比对同批 peers。"""
        if self._chunker is None:
            return []
        cand_scope_key = _scope_key(candidate.scope)
        eligible: list[MemoryUnit] = []
        for peer in peers:
            if _scope_key(peer.scope) != cand_scope_key:
                continue
            if self._is_eligible_unit(candidate, peer, check_tier=True):
                eligible.append(peer)
        if not eligible:
            return []

        peer_chunk_texts: list[tuple[MemoryUnit, list[str]]] = []
        needed_texts: list[str] = [candidate.content]
        for peer in eligible:
            projected = project_vector_text(peer)
            chunks = self._chunker.chunk(
                text=projected,
                unit_id=peer.id,
                metadata={"tier": peer.tier.value},
            )
            if not chunks:
                continue
            chunk_texts = [chunk.text for chunk in chunks]
            peer_chunk_texts.append((peer, chunk_texts))
            needed_texts.extend(chunk_texts)
        if not peer_chunk_texts:
            return []

        self._embed_contents(needed_texts, vectors_by_content)
        candidate_vec = vectors_by_content.get(candidate.content)
        if candidate_vec is None:
            return []

        aggregated: dict[str, tuple[MemoryUnit, float]] = {}
        for peer, chunk_texts in peer_chunk_texts:
            best_score: float | None = None
            for chunk_text in chunk_texts:
                chunk_vec = vectors_by_content.get(chunk_text)
                if chunk_vec is None:
                    continue
                chunk_score = _score_vectors(candidate_vec, chunk_vec, metric)
                if best_score is None or chunk_score > best_score:
                    best_score = chunk_score
            if best_score is None or best_score < self._min_similarity:
                continue
            if peer.id not in aggregated or best_score > aggregated[peer.id][1]:
                aggregated[peer.id] = (peer, best_score)
        if not aggregated:
            return []
        return sort_dedup_hits(aggregated.values())[: self._top_k]


# -- 内部向量度量与同批内存 peer 复核上下文 ------------------------------------- #


def _scope_key(scope: Scope) -> tuple[str, str, str, str, str]:
    return (scope.org, scope.space, scope.user, scope.agent, scope.session)


def _cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """计算两向量的余弦相似度；维度不匹配或零/非有限范数时返回 0.0。"""
    if not vec_a or len(vec_a) != len(vec_b):
        return 0.0
    dot = 0.0
    norm_a_sq = 0.0
    norm_b_sq = 0.0
    for a, b in zip(vec_a, vec_b):
        dot += a * b
        norm_a_sq += a * a
        norm_b_sq += b * b
    denom = math.sqrt(norm_a_sq) * math.sqrt(norm_b_sq)
    if denom <= 0.0 or not math.isfinite(denom) or not math.isfinite(dot):
        return 0.0
    return dot / denom


def _dot_product(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """计算两向量的内积（IP 度量）；维度不匹配或非有限时返回 0.0。"""
    if not vec_a or len(vec_a) != len(vec_b):
        return 0.0
    dot = 0.0
    for a, b in zip(vec_a, vec_b):
        dot += a * b
    if not math.isfinite(dot):
        return 0.0
    return dot


def _score_vectors(
    vec_a: Sequence[float], vec_b: Sequence[float], metric: str
) -> float:
    if metric == "ip":
        return _dot_product(vec_a, vec_b)
    if metric == "cosine":
        return _cosine_similarity(vec_a, vec_b)
    return 0.0


class _VectorDedupBatchContext(BasicDedupBatchContext):
    """复用批量初次召回向量的内存同批 peer 复核上下文。"""

    def __init__(
        self,
        dedup: VectorDedup,
        initial_hits: list[list[tuple[MemoryUnit, float]]],
        vectors_by_content: dict[str, list[float]],
        *,
        top_k: int,
        metric: str = "cosine",
    ) -> None:
        super().__init__(initial_hits, top_k=top_k)
        self._dedup = dedup
        self._vectors_by_content = vectors_by_content
        self._metric = metric

    @property
    def supports_peer_recheck(self) -> bool:
        return True

    def recall_peers(
        self,
        candidate: MemoryUnit,
        peers: Sequence[MemoryUnit],
    ) -> list[tuple[MemoryUnit, float]]:
        return self._dedup.score_peers_in_memory(
            candidate,
            peers,
            self._vectors_by_content,
            metric=self._metric,
        )


# -- 注册到 DedupProducer（实现自注册，新增无需改 producer/build_kernel） -------- #


@DedupProducer.register("vector")
def _build(config):
    return VectorDedup(
        storage=StoreManagerProducer.resolve(config),
        embedder=EmbedderProducer.dep(config, default="hashing"),
        chunker=ChunkerProducer.dep(config, default="fixed_window"),
        vector_name=resolve_name(config, "vector_store"),
        kv_name=resolve_name(config, "kv_store"),
        min_similarity=config.get("dedup_min_similarity", 0.5),
        top_k=config.get("dedup_top_k", 5),
        tier_filter=config.get("dedup_tier_filter", False),
        scope_filter=config.get("dedup_scope_filter", True),
    )
