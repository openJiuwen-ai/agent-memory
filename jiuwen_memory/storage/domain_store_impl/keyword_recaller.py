# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""最小实现：:class:`~storage.domain_store_impl.recaller.Recaller` 的 KEYWORD 通道。

消费 ``ParsedQuery``，组装 :class:`~storage.types.TextQuery`（scope 落查询的专用
scope 入参做原生隔离、``scalar_filters`` 落 filters 做硬过滤），经注入的
:class:`~storage.fulltext.FulltextStore` 召回，再按记录 ``metadata['unit_id']`` 归并到
unit 粒度（与向量通道同一套口径，全文按 unit 建索引时为恒等映射）。多路并行与合并由
``CompositeDomainStore.recall`` 负责，本通道不感知其他通道。

支持 L0/L1 分层召回：``layer`` 参数（默认 "l2"=content 全文；"l0"/"l1"=预生成
概要/片段分表倒排）。store 为 None 时 recall 返空（该层未注入）。
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import asdict
from statistics import median

from jiuwen_memory.common.errors import UnsupportedStorageCapabilityError
from jiuwen_memory.common.log import get_logger, scope_for_log
from jiuwen_memory.common.plaintext import PlaintextDataError
from jiuwen_memory.common.trace import TraceLevel, trace_event
from jiuwen_memory.common.type_def import (
    MemoryUnit,
    ParsedQuery,
    RecallChannel,
    Scope,
    ScoredUnit,
    memory_key,
)
from jiuwen_memory.common.type_def.entity import (
    EntityStoreFilters,
    hash_entity_text,
)
from jiuwen_memory.common.type_def.normalizer import EntityNormalizer
from jiuwen_memory.common.type_def.retrieval_filter import is_retrieval_candidate
from jiuwen_memory.common.type_def.scope import space_id_from_scope
from jiuwen_memory.storage.capability import StoreCapability
from jiuwen_memory.storage.entity_store import EntityStore
from jiuwen_memory.storage.fulltext import FulltextStore
from jiuwen_memory.storage.kv import load_memory_unit
from jiuwen_memory.storage.shard_search import parse_shards
from jiuwen_memory.storage.store_manager import (
    StoreManager,
    StoreManagerProducer,
    resolve_name,
)
from jiuwen_memory.storage.types import TextQuery

from .recaller import Recaller, RecallerProducer
from .unit_aggregation import aggregate_to_units

logger = get_logger(__name__)

# batch 2（实体关联扩展）候选数硬上限，也是批读真源的 key 数上限：反查拿到
# 的候选先按 IDF 相关性预筛到这个数，再按写入 Scope 分组批读做生产过滤，把
# 真源读取从"反查拉回的全部 id（最坏上千）"压到 ≤ 本上限、每次调用一个 Scope。
_ENTITY_EXPANSION_TOP_K = 20


class KeywordRecaller(Recaller):
    """关键词/全文召回路（包一个 FulltextStore，支持 content/L0/L1 分层）。"""

    def __init__(
        self,
        storage: StoreManager,
        *,
        layer: str = "l2",
        entity_store: EntityStore | None = None,
        fulltext_name: str | None = None,
        kv_name: str = "default",
    ) -> None:
        # 端口名：显式配置优先于 layer 推导（l2→default；l0/l1→layers_l0/l1 分表约定）。
        port_name = fulltext_name or ("default" if layer == "l2" else f"layers_{layer}")
        self._fulltext = (
            storage.fulltext(port_name) if storage.has_fulltext(port_name) else None
        )
        self._layer = layer  # "l2"(content) | "l0" | "l1"
        self._entity_store = entity_store  # L2 实体关联扩展用；None/非 L2 时不扩展
        # L2 实体扩展需要点读真源做生产过滤（is_retrieval_candidate）；非 L2 不用，
        # 但装配期统一注入（避免 __init__ 分层条件分支）。纯按 unit_id 点读走 KV
        # 端口 + load_units（运行期持最小接口，F07 决策 10 修订）。kv 端口是
        # 可选依赖：无 KV 的 manager（如分层索引专用装配）下实体扩展自动跳过。
        self._kv = storage.kv(kv_name) if storage.has_kv(kv_name) else None

    @property
    def layer(self) -> str:
        """当前召回层级（l2/l0/l1），公开只读。"""
        return self._layer

    @property
    def fulltext_store(self) -> FulltextStore | None:
        """注入的全文 store（只读；None 表示该层未注入，recall 返空）。"""
        return self._fulltext

    @staticmethod
    def _entity_list_limit(hash_count: int) -> int:
        """hash→实体记录的 list 上限。按 hash 数给余量，但封顶防过大。"""
        return max(hash_count * 2, 50)

    def _load_entity_candidates(
        self, candidate_ids: list[str], scope_by_uid: dict[str, Scope | None]
    ) -> dict[str, MemoryUnit]:
        """按实体记录回带的写入 Scope 分组批读候选真源（命中子集，缺失省略）。

        请求不带 session 时，实体索引会返回其它 session 的实体记录（后端对值为
        ``None`` 的过滤维度不追加 term）；若仍用请求 scope 点读，这些跨 session
        的关联 unit 会在预筛阶段被判缺失而丢掉，候选回带的写入 Scope 也就用不上。
        这里按记录的写入 Scope 分组，每组一次 ``KVStore.mget_partial`` 精确批读，
        与物化层 ``_load_recall_units`` 同口径：不逐候选点读、不枚举 scope。
        同一 unit 被多个 Scope 关联时作用域不唯一，视为未命中，不猜。
        """
        grouped: dict[tuple[str, str, str, str, str], tuple[Scope, list[str]]] = {}
        for uid in candidate_ids:
            write_scope = scope_by_uid.get(uid)
            if write_scope is None:
                continue
            key = (
                write_scope.org,
                write_scope.space,
                write_scope.user,
                write_scope.agent,
                write_scope.session,
            )
            if key not in grouped:
                grouped[key] = (write_scope, [])
            grouped[key][1].append(uid)
        units: dict[str, MemoryUnit] = {}
        for write_scope, uids in grouped.values():
            keys = [memory_key(uid) for uid in uids]
            raws = self._kv.mget_partial(write_scope, keys)
            for uid, key in zip(uids, keys, strict=True):
                raw = raws.get(key)
                if raw is None:
                    continue
                unit = load_memory_unit(raw, scope=write_scope, key=key)
                if unit is not None:
                    units[uid] = unit
        return units

    @staticmethod
    def _merge_maxp(batch1: list[ScoredUnit], batch2: list[ScoredUnit]) -> list[ScoredUnit]:
        """同 unit_id 取 MaxP，按分降序合并 batch 1/2。不负责 top_k 截断——
        截断是 recall 对 ``Recaller.recall`` 契约（≤ top_k）的承诺，在 recall
        里切。batch 1 已排除 batch 2 的重复 id，直接拼即可保证 MaxP。
        """
        merged = list(batch1) + list(batch2)
        merged.sort(key=lambda u: u.score, reverse=True)
        return merged

    def _entity_supports_shards(self) -> bool:
        store = self._entity_store
        capabilities = getattr(store, "capabilities", None)
        return callable(capabilities) and StoreCapability.SHARD_ROUTED in capabilities()

    def supports_shards(self) -> bool:
        """关键词通道要求全文与实体两个下游都能按分片收窄。

        只认 ``SHARD_ROUTED``：``SHARD_PREFILTER`` 说明「给了分片条件就能在截断前
        过滤」，不代表**这条通道会注入**分片条件。把内层能力当作通道能力会让
        「普通全文索引 + 分片 KV」的混合拓扑自称支持，实际却先召回全部再后过滤
        （S09 #6 / S02）。
        """
        store = self._fulltext
        capabilities = getattr(store, "capabilities", None)
        fulltext_ok = callable(capabilities) and (
            StoreCapability.SHARD_ROUTED in capabilities()
        )
        if self._entity_store is None:
            return fulltext_ok
        return fulltext_ok and self._entity_supports_shards()

    def health(self) -> None:
        return None

    def channel(self) -> RecallChannel:
        return RecallChannel.KEYWORD

    def recall(self, scope: Scope, query: ParsedQuery, top_k: int) -> list[ScoredUnit]:
        if self._fulltext is None:
            return []  # store 未注入（该层未配）→ 跳过
        tq = TextQuery(
            text=query.rewritten or query.raw,
            top_k=top_k,
            filters=query.scalar_filters,  # scope 不混进 filters，单独走入参
            extensions=dict(query.extensions),
        )
        trace_event(type(self).__name__, "recall_syntax", lambda: {
            "text": tq.text, "filters": asdict(tq.filters) if tq.filters else None,
            "top_k": top_k, "layer": self._layer,
        }, level=TraceLevel.DEBUG)
        try:
            hits = self._fulltext.recall(scope, tq, output_fields=["metadata"])
        except NotImplementedError:
            hits = self._fulltext.search(scope, tq)
            records = self._fulltext.get(scope, [h.id for h in hits])
        else:
            records = hits
        batch1 = aggregate_to_units(hits, records, RecallChannel.KEYWORD)

        # L2 实体关联扩展：从 batch 1 候选 metadata['entities'] 反查关联 unit。
        # batch1 已满足 top_k 时短路：实体扩展打分（anchor×decay ≤ batch1 中位数）
        # 注定挤不进 top_k 高分区，反查 + 点读 + 过滤属无用功，直接跳过。
        batch2: list[ScoredUnit] = []
        if len(batch1) < top_k:
            batch2 = self._expand_by_entities(scope, query, records, batch1)

        result = self._merge_maxp(batch1, batch2)[:top_k]
        logger.info(
            "KeywordRecaller: layer=%s scope=%s top_k=%d hits=%d units=%d "
            "batch2=%d merged=%d returned=%d%s",
            self._layer,
            scope_for_log(scope),
            top_k,
            len(hits),
            len(batch1),
            len(batch2),
            len(batch1) + len(batch2),
            len(result),
            " (short-circuit: batch1>=top_k)" if not batch2 and len(batch1) >= top_k else "",
        )
        return result

    # ------------------------------------------------------------------
    # L2 实体关联扩展
    # ------------------------------------------------------------------

    def _expand_by_entities(
        self,
        scope: Scope,
        query: ParsedQuery,
        records: list,
        batch1: list[ScoredUnit],
    ) -> list[ScoredUnit]:
        """从 batch 1 候选的 entities metadata 反查关联 unit，返回 batch 2 候选。

        不抽 query 实体（零 spaCy）：种子明文来自写入侧 LLM 抽取并落进 L2 文档
        metadata['entities']。打分用中位数锚定 + IDF 抑制高频泛化实体 + cap 软封顶，
        保证关联记忆分不会过低也不会压过 batch 1 原生命中。

        打分量 = Σ_{e∈E_u} idf(df_e)，df_e = len(er.linked_memory_ids) 是该实体
        关联的记忆数（真正的文档频率，user-scope 内）。方向修正：多实体命中 →
        Σ 累加 → 提权（原 decay 用查询命中数 qh 反向衰减是错的）；高频泛化实体
        df 大 → idf 小 → 抑制（检视者例子：A 关联 1000 条，单实体 idf≈0.145）。
        idf(df)=1/log(1+df)。

        生产过滤先于 top_k（S04:40 不变量）：entity_store 只存 unit_id，无
        lifecycle/time/scalar，无法反查时下推过滤。但真源读取可后移——先按 IDF
        相关性预筛到 _ENTITY_EXPANSION_TOP_K（纯内存，无 IO），再按实体记录回带的
        写入 Scope 分组批读这 ≤N 个真源做 is_retrieval_candidate 过滤。预筛的是
        相关性、非有效性；有效性过滤仍守在召回契约 top_k 之前。反查拉回的全部 id
        （最坏上千）→ 批读 key 数压到 ≤N，调用次数只为涉及的写入 Scope 数。

        无效候选（SUPERSEDED/expired/不满足 scalar_filters）若挤进预筛 N，过滤
        后被剔，名单缩水但仍守 top_k 契约——这是容量与假阴性的折中：N=20 让
        高频实体的海量候选先被 IDF 压相关分排到 N 外，再批读，IO 与召回质量平衡。
        """
        if self._entity_store is None or self._kv is None:
            return []
        if self._layer != "l2" or not batch1:
            return []

        # 收集 batch 1 候选记录里的所有 entities 明文，归一化+hash 去重。
        entity_texts: list[str] = []
        hashes: set[str] = set()
        for rec in records:
            meta = getattr(rec, "metadata", None) or {}
            for entity_text in meta.get("entities") or []:
                normalized = EntityNormalizer.normalize(entity_text)
                if normalized:
                    entity_texts.append(entity_text)
                    hashes.add(hash_entity_text(normalized))
        if not hashes:
            return []

        space_id = space_id_from_scope(scope)
        filters = EntityStoreFilters.from_scope(scope)
        requested = parse_shards(query.extensions)
        shards = frozenset(requested) if requested is not None else None
        if shards is not None and not self._entity_supports_shards():
            # 不支持即报错，不能吞掉后静默退回全分片（F09 D11 / P2）。
            raise UnsupportedStorageCapabilityError(
                "entity channel does not support shards narrowing"
            )
        try:
            entity_records = list(self._entity_store.find_by_entity_text_hash(
                scope,
                tuple(hashes),
                filters=filters,
                shards=shards,
                limit=self._entity_list_limit(len(hashes)),
            ))
        except PlaintextDataError:
            raise
        except Exception:
            logger.warning("entity_expansion_lookup_failed space_id=%s", space_id, exc_info=True)
            return []

        # Upgrades that change normalization leave pre-existing entity rows
        # under the old strip+lower hash. Query that hash only for entities
        # with no new-key row, so mixed indexes stay readable without
        # double-counting an entity that already has a normalized row. A
        # failure here must not discard the new-key hits already collected.
        found_hashes = {record.entity_text_hash for record in entity_records}
        legacy_hashes = {
            hash_entity_text(EntityNormalizer.normalize_legacy(text))
            for text in entity_texts
            if hash_entity_text(EntityNormalizer.normalize(text)) not in found_hashes
        }
        legacy_hashes -= hashes
        if legacy_hashes:
            try:
                entity_records.extend(self._entity_store.find_by_entity_text_hash(
                    scope,
                    tuple(sorted(legacy_hashes)),
                    filters=filters,
                    shards=shards,
                    limit=self._entity_list_limit(len(legacy_hashes)),
                ))
            except PlaintextDataError:
                raise
            except Exception:
                logger.warning(
                    "entity_expansion_legacy_lookup_failed space_id=%s", space_id, exc_info=True
                )

        # 聚合：unit_id → Σ idf(df_e)。df 用 EntityRecord.linked_memory_ids 全长
        # （实体固有属性，不因 batch1 命中浮动）。batch1 已命中 id 不扩展（MaxP 归并）。
        batch1_ids = {u.unit_id for u in batch1}
        raw_contrib: dict[str, float] = defaultdict(float)
        scope_by_uid: dict[str, Scope | None] = {}
        for er in entity_records:
            df = len(er.linked_memory_ids)
            if df <= 0:
                continue
            # 实体记录自带写入侧过滤维度；用它还原关联 unit 的完整 Scope，
            # 供预筛批量读取与物化层精确回读。记录缺某维时退回请求 scope 的
            # 同名维度（旧记录可能只写了部分过滤字段），不能用空串顶掉请求值。
            # 同一 unit 若被不同 scope 的实体记录关联，置 None 交由物化层按
            # 「作用域唯一」解析，不猜。
            record_scope = Scope(
                org=scope.org,
                space=scope.space,
                user=er.filters.actor_id or scope.user,
                agent=er.filters.assistant_id or scope.agent,
                session=er.filters.session_id or scope.session,
            )
            weight = 1.0 / math.log(1.0 + df)  # idf(df): df=1→1.44, df=10→0.42, df=1000→0.145
            for uid in er.linked_memory_ids:
                if uid in batch1_ids:
                    continue
                raw_contrib[uid] += weight
                if uid in scope_by_uid and scope_by_uid[uid] != record_scope:
                    scope_by_uid[uid] = None
                else:
                    scope_by_uid.setdefault(uid, record_scope)
        if not raw_contrib:
            return []

        # 中位数锚定（rank-based，与 RRF 口径一致——fuser 只看 rank 不看绝对分）。
        scores = [u.score for u in batch1]
        if len(scores) >= 3:
            anchor = median(scores)
        else:
            anchor = (max(scores) if scores else 0.0) * 0.5  # batch1<3 fallback
        if anchor <= 0.0:
            return []
        # cap = max/anchor ≥ 1：保证 score=anchor×min(raw,cap) ≤ anchor×cap = max(batch1)，
        # 严格不压过 batch1 最高分。max==anchor（batch1<3 时 max×0.5=anchor）退化为 cap=2.0。
        cap = (max(scores) / anchor) if scores and anchor > 0 else 1.0

        # 按 raw 相关分预筛到 _ENTITY_EXPANSION_TOP_K（纯内存，无 IO），再按写入
        # scope 分组批读真源做生产过滤。读取量从"反查全部 id"压到 ≤ N=20。
        ranked = sorted(raw_contrib.items(), key=lambda kv: kv[1], reverse=True)
        top_n = ranked[:_ENTITY_EXPANSION_TOP_K]
        candidate_ids = [uid for uid, _ in top_n]

        units = self._load_entity_candidates(candidate_ids, scope_by_uid)
        eligible: list[tuple[str, float]] = []
        for uid, raw in top_n:
            if uid not in units:
                continue
            if not is_retrieval_candidate(
                units[uid],
                query,
                filters=query.scalar_filters,
            ):
                continue
            eligible.append((uid, raw))
        if not eligible:
            return []

        batch2: list[ScoredUnit] = []
        for uid, raw in eligible:
            boost = min(raw, cap)
            batch2.append(ScoredUnit(
                unit_id=uid,
                score=anchor * boost,
                channel=RecallChannel.KEYWORD,
                scope=scope_by_uid.get(uid),
            ))
        batch2.sort(key=lambda u: u.score, reverse=True)
        return batch2


# -- 注册到 RecallerProducer（实现自注册，新增无需改 producer/build_kernel） -------- #


@RecallerProducer.register("keyword")
def _build(config):
    # entity_enabled 默认 False（与构建侧 HybridIndexBuilder 同名同义）。开启时经
    # manager 的 ENTITY 端口取 EntityStore 做 L2 实体关联扩展——与写入侧取的是同一
    # manager 的同一端口，读写共享同一实例由 manager 保证（F07），不再依赖两侧各自
    # 在 params 里引用同一具名实例的配置纪律。端口未装配时关闭扩展，不破坏原召回。
    manager = StoreManagerProducer.resolve(config)
    entity_store = None
    if config.get("entity_enabled", False):
        entity_name = resolve_name(config, "entity_store")
        if manager.has_entity(entity_name):
            entity_store = manager.entity(entity_name)
        else:
            logger.info(
                "entity_enabled=true 但 manager 未装配 entity 端口 %r，L2 实体扩展关闭",
                entity_name,
            )
    return KeywordRecaller(
        manager,
        layer="l2",
        entity_store=entity_store,
        fulltext_name=config.params.get("fulltext_store"),
        kv_name=resolve_name(config, "kv_store"),
    )


@RecallerProducer.register("keyword_l0")
def _build_l0(config):
    # layers_index_enabled 默认 true；未配置命名端口时该层返回空结果。
    if not config.get("layers_index_enabled", True):
        return KeywordRecaller(StoreManagerProducer.resolve(config), layer="l0")
    recaller = KeywordRecaller(StoreManagerProducer.resolve(config), layer="l0")
    if recaller.fulltext_store is None:
        logger.info("KeywordRecaller(keyword_l0): store 未注入，recall 将返空")
    return recaller


@RecallerProducer.register("keyword_l1")
def _build_l1(config):
    if not config.get("layers_index_enabled", True):
        return KeywordRecaller(StoreManagerProducer.resolve(config), layer="l1")
    recaller = KeywordRecaller(StoreManagerProducer.resolve(config), layer="l1")
    if recaller.fulltext_store is None:
        logger.info("KeywordRecaller(keyword_l1): store 未注入，recall 将返空")
    return recaller
