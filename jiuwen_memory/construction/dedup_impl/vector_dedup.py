# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""向量去重召回：Embedder → VectorStore.search → 加载 unit → 聚合。

召回命中 id 为 chunk 复合 id（``{unit_id}-{chunk_id}``），按记录 metadata 的
``unit_id`` 归并到 unit 粒度（同 unit 多 chunk 取 MaxP），再按 cosine 阈值过滤。
向量开关关闭时装配不选本路（改用 KeywordDedup），但本实现自身不感知。
"""

from __future__ import annotations

from jiuwen_memory.common.embedder.base import Embedder, EmbedderProducer
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.type_def import FilterClause, FilterOp, LifecycleState, MemoryUnit
from jiuwen_memory.construction.base import OperatorType
from jiuwen_memory.construction.dedup import (
    Dedup,
    DedupProducer,
    credential_filter_clause,
    is_credential_dedup_isolated,
    is_memory_class_dedup_isolated,
    memory_type_filter_clauses,
    memory_type_matches,
    same_scope,
)
from jiuwen_memory.storage.store_manager import (
    StoreManager,
    StoreManagerProducer,
    resolve_name,
)
from jiuwen_memory.storage.types import VectorQuery

logger = get_logger(__name__)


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

    def operator_type(self) -> OperatorType:
        return OperatorType.EVOLVER  # 去重召回服务于 evolver，复用其算子类型

    def health(self) -> None:
        return None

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
        filters: list[FilterClause] = [
            *memory_type_filter_clauses(candidate),
            credential_filter_clause(candidate),
        ]
        if self._tier_filter:
            filters.append(FilterClause(field="tier", op=FilterOp.EQ, value=candidate.tier.value))

        query = VectorQuery(vector=candidate_vector, top_k=self._top_k, filters=filters)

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

        # 加载 unit → dict 聚合取 MaxP（O(1) 查找/更新，替代旧 O(n²) 列表扫描）
        aggregated: dict[str, tuple[MemoryUnit, float]] = {}
        for scored_id in hits:
            if scored_id.score < self._min_similarity:
                continue
            unit_id = _unit_id_from_record_id(scored_id.id)
            unit = self._load_unit(unit_id, scope)
            if unit is None or unit.lifecycle != LifecycleState.ACTIVE:
                continue
            # 类型隔离复核（mem2.0 §2.3）：谓词已在 Step B 下推，但内存类后端
            # （InMemoryVectorStore）不消费 VectorQuery.filters——只在下推侧过滤
            # 时这些部署的隔离静默失效。tier 过滤不复核（失效方向是多召回几个
            # 候选、危害低）；类型跨判会污染复现计数，加载后必须再兜一层。
            if not memory_type_matches(candidate, unit):
                continue
            if is_credential_dedup_isolated(candidate, unit):
                continue
            if is_memory_class_dedup_isolated(candidate, unit):
                continue
            # scope_filter：只保留与候选同 scope 的 unit
            if self._scope_filter and not same_scope(unit.scope, candidate.scope):
                continue
            # 跳过候选自身
            if unit.id == candidate.id:
                continue
            # 跳过中期记忆原文——派生必然与源原文语义接近，让原文参与对照会触发
            # LLM dedup 判 NOOP 丢派生。Engine.write middle=true 时给原文打
            # metadata.middle=true 标记，dedup 按此过滤。
            if unit.system_metadata.get("middle") == "true":
                continue
            # dict MaxP 聚合
            if unit.id not in aggregated or scored_id.score > aggregated[unit.id][1]:
                aggregated[unit.id] = (unit, scored_id.score)

        hit_units = sorted(aggregated.values(), key=lambda x: x[1], reverse=True)
        return hit_units


# -- 注册到 DedupProducer（实现自注册，新增无需改 producer/build_kernel） -------- #




@DedupProducer.register("vector")
def _build(config):
    return VectorDedup(
        storage=StoreManagerProducer.resolve(config),
        embedder=EmbedderProducer.dep(config, default="hashing"),
        vector_name=resolve_name(config, "vector_store"),
        kv_name=resolve_name(config, "kv_store"),
        min_similarity=config.get("dedup_min_similarity", 0.5),
        top_k=config.get("dedup_top_k", 5),
        tier_filter=config.get("dedup_tier_filter", False),
        scope_filter=config.get("dedup_scope_filter", True),
    )
