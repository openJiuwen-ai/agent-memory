# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""EntityIndexBuilder — 实体反向索引的 IndexBuilder 实现。"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from uuid import uuid4

from jiuwen_memory.common.embedder.base import Embedder
from jiuwen_memory.common.errors import BackendError, UnsupportedCapabilityError
from jiuwen_memory.common.log import get_logger, redact_for_log
from jiuwen_memory.common.type_def import (
    LifecycleState,
    MemoryTier,
    MemoryUnit,
    Scope,
)
from jiuwen_memory.common.type_def.entity import (
    EntityLinkResult,
    EntityMention,
    EntityOperation,
    EntityOpType,
    EntityRecord,
    EntityStoreFilters,
    hash_entity_text,
)
from jiuwen_memory.common.type_def.normalizer import EntityNormalizer
from jiuwen_memory.common.type_def.scope import space_id_from_scope
from jiuwen_memory.construction.base import OperatorType
from jiuwen_memory.construction.index_builder import IndexBuilder
from jiuwen_memory.construction.source_update import STRICT_ENTITY_WRITES
from jiuwen_memory.storage.entity_store import EntityStore
from jiuwen_memory.storage.types import IndexRemoveMode, IndexWriteMode

logger = get_logger(__name__)

_DEFAULT_LIST_LIMIT = 10000
_DEFAULT_SEMANTIC_MATCH_THRESHOLD = 0.95

# ---------------------------------------------------------------------------
# 准入策略（原 entity_linker/admission.py）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EntityIndexAdmission:
    """单条 MemoryUnit 是否进实体索引的判断结果。"""

    admitted: bool
    text: str = ""
    reason: str = ""


class EntityIndexAdmissionPolicy:
    """实体索引准入策略：保持聚焦于稳定检索锚点。

    原模块按 ``strategy_type`` 判定（只放 ``semantic:memory`` 和
    ``user_preference:memory``），吃 ``MemoryRecordVector``。当前工程改用
    ``tier``（``MemoryTier``），吃 ``MemoryUnit``：

    - **SEMANTIC / CORE / EPISODIC** 准入（含具体实体，值得建索引）
    - **WORKING**（易失态）/ **ARCHIVAL**（冷数据默认不召回）跳过

    所有准入 tier 全实体类型放行——当前 entity_type 生产路径只产 PROPER，
    无需按类型过滤；保留字段供未来 LLM 抽取细化分类时复用 schema。
    """

    # 准入 tier（含具体实体，值得建索引）
    _ADMITTED_TIERS = frozenset(
        {
            MemoryTier.SEMANTIC,  # 事实/概念
            MemoryTier.CORE,  # 高价值画像
            MemoryTier.EPISODIC,  # 情景（含具体事件实体）
        }
    )

    def decide(self, unit: MemoryUnit) -> EntityIndexAdmission:
        content = (unit.content or "").strip()
        if not content:
            return EntityIndexAdmission(admitted=False, reason="empty_content")

        if unit.tier in self._ADMITTED_TIERS:
            return EntityIndexAdmission(
                admitted=True,
                text=content,  # 直接用 unit.content（已是纯文本）
            )

        return EntityIndexAdmission(
            admitted=False,
            reason=f"tier_not_entity_indexed:{unit.tier.value}",
        )


# ---------------------------------------------------------------------------
# 写入侧编排（原 entity_linker/linker.py 的 EntityLinkService）
# ---------------------------------------------------------------------------


class EntityLinkService:
    """维护实体到 memory_id 的反向索引。

    迁移自原 ``core.application.entities.linker``，核心编排逻辑做工程化改造：

    1. **吃 MemoryUnit**：``link_memories(records: list[MemoryRecordVector])`` →
       ``link_memories(units: list[MemoryUnit])``，去 async（配合 §3.4 sync 决策）。
    2. **分组用 Scope**：``EntityStoreFilters.from_scope(unit.scope)`` +
       ``space_id_from_scope(unit.scope)``，不再 ``record.space_id``（UUID）。
    3. **str 化**：``memory_id`` 全程 ``unit.id``（str），
       ``linked_memory_ids`` 存 str，对齐召回侧 ``ScoredUnit.unit_id``。

    recall 侧的 boost 逻辑迁到 ``EntityRecaller``，本类只管写入侧维护。
    """

    def __init__(
        self,
        *,
        entity_store: EntityStore,
        embedder: Embedder | None = None,
        admission_policy: EntityIndexAdmissionPolicy | None = None,
        semantic_match_threshold: float = _DEFAULT_SEMANTIC_MATCH_THRESHOLD,
        list_limit: int = _DEFAULT_LIST_LIMIT,
    ) -> None:
        self._entity_store = entity_store
        self._embedder = embedder
        self._admission_policy = admission_policy or EntityIndexAdmissionPolicy()
        self._semantic_match_threshold = semantic_match_threshold
        self._list_limit = list_limit

    # ------------------------------------------------------------------
    # link_memories：吃 MemoryUnit（不再是 MemoryRecordVector），sync 调用
    # ------------------------------------------------------------------

    def link_memories(self, units: list[MemoryUnit]) -> EntityLinkResult:
        """一批 MemoryUnit 落盘后维护实体反向索引。sync 调用（配合 IndexBuilder 契约）。"""
        if not units:
            return EntityLinkResult()

        admitted: list[tuple[MemoryUnit, str]] = []
        skipped_count = 0
        for unit in units:
            admission = self._admission_policy.decide(unit)
            if not admission.admitted:
                skipped_count += 1
                logger.debug(
                    "entity_link_skipped_by_admission unit_id=%s tier=%s reason=%s",
                    unit.id,
                    unit.tier.value,
                    admission.reason,
                )
                continue
            admitted.append((unit, admission.text))

        if not admitted:
            if skipped_count:
                logger.info("entity_link_no_admitted_records skipped=%d", skipped_count)
            return EntityLinkResult()

        # 抽实体：只消费 unit.entities 明文（LLM 写入前抽好），无 spaCy 兜底。
        # unit.entities 非空时构造 EntityMention（display_name=实体文本，
        # normalized_name 走 normalizer 归一化 + 去重，entity_type 统一 PROPER——
        # LLM 抽的是专名级实体）；为空的 unit 跳过，不入实体索引。
        extracted_by_unit: list[list[EntityMention]] = [[] for _ in admitted]
        for index, (unit, _text) in enumerate(admitted):
            if not unit.entities:
                # 无 LLM 抽取的实体明文 → 跳过该 unit（已砍 spaCy 兜底）。
                logger.debug(
                    "entity_link_skipped_no_entities unit_id=%s", unit.id,
                )
                continue
            # LLM 抽取的实体：display_name=实体文本，normalized_name 走 normalizer
            # 归一化 + 去重，与 _to_mentions 同形态（entity_type 统一 PROPER——
            # LLM 抽的是专名级实体，spaCy 五路里的 NER/专名 span 也产 PROPER）
            seen: dict[tuple[str, str], int] = {}
            mentions: list[EntityMention] = []
            for ent_text in unit.entities:
                normalized = EntityNormalizer.normalize(ent_text)
                if not normalized:
                    continue
                key = ("PROPER", normalized)
                if key in seen:
                    position = seen[key]
                    mention = mentions[position]
                    if ent_text not in mention.aliases:
                        mentions[position] = EntityMention(
                            entity_type=mention.entity_type,
                            display_name=mention.display_name,
                            normalized_name=mention.normalized_name,
                            aliases=mention.aliases + (ent_text,),
                        )
                    continue
                seen[key] = len(mentions)
                mentions.append(
                    EntityMention(
                        entity_type="PROPER",
                        display_name=ent_text,
                        normalized_name=normalized,
                    )
                )
            extracted_by_unit[index].extend(mentions)

        # 分组：按 (space_id, 隔离三元组)，同组共享一次 bulk 查询/写入
        grouped: dict[tuple[str, tuple], list[tuple[MemoryUnit, int]]] = defaultdict(list)
        for index, (unit, _) in enumerate(admitted):
            filters = EntityStoreFilters.from_scope(unit.scope)  # ← 改吃 Scope
            space_id = space_id_from_scope(unit.scope)  # ← routing 算值
            grouped[(space_id, filters.key())].append((unit, index))

        result = EntityLinkResult()
        for (space_id, _), group in grouped.items():
            group_result = self._link_group(space_id, group, extracted_by_unit)
            result = EntityLinkResult(
                extracted_count=result.extracted_count + group_result.extracted_count,
                inserted_count=result.inserted_count + group_result.inserted_count,
                updated_count=result.updated_count + group_result.updated_count,
                deleted_count=result.deleted_count + group_result.deleted_count,
                failed_count=result.failed_count + group_result.failed_count,
            )
        logger.info(
            "entity_link_complete unit_count=%d extracted=%d inserted=%d "
            "updated=%d deleted=%d failed=%d",
            len(units), result.extracted_count, result.inserted_count,
            result.updated_count, result.deleted_count, result.failed_count,
        )
        return result

    def unlink_memory(self, *, scope: Scope, memory_id: str) -> EntityLinkResult:
        """删除记忆时清理 entity 链接。memory_id 是 str（unit.id）。

        scope 同时提供 space_id（routing）和 actor_id（隔离 term）：反查时带
        actor_id filter，只命中调用方 scope 所属的实体文档，避免 space 内
        跨 user 的孤立误删（纵深防御：当前 unit.id 是 UUID4 不会撞，但隔离
        下沉到存储层后，即便未来出现非 UUID 的 id 路径也安全）。
        """
        space_id = space_id_from_scope(scope)
        filters = EntityStoreFilters.from_scope(scope)
        try:
            entities = self._entity_store.find_by_linked_memory_id(
                scope, memory_id, filters=filters,
            )
        except Exception as exc:
            logger.warning(
                "entity_unlink_lookup_failed space_id=%s memory_id=%s error_type=%s",
                redact_for_log(space_id),
                memory_id,
                type(exc).__name__,
                exc_info=True,
            )
            return EntityLinkResult(failed_count=1)

        # Phase 1: 增量解除关联——总是发 UNLINK（单文档原子、不删记录）；
        # 读到的剩余关联为空时才在同一批次追加 DELETE_IF_EMPTY。这样并发 LINK
        # 新增的关联不会被「读出→整体替换」覆盖掉（F09 D9）。
        pending_ops: list[EntityOperation] = []
        updated_count = 0
        deleted_count = 0
        for entity in entities:
            remaining = tuple(mid for mid in entity.linked_memory_ids if mid != memory_id)
            pending_ops.append(EntityOperation(
                type=EntityOpType.UNLINK,
                record_id=entity.id,
                unlink_memory_ids=(memory_id,),
            ))
            updated_count += 1
            if not remaining:
                pending_ops.append(EntityOperation(
                    type=EntityOpType.DELETE_IF_EMPTY,
                    record_id=entity.id,
                ))
                deleted_count += 1

        # Phase 2: 一次 bulk 提交所有 UNLINK（+ 必要时 DELETE_IF_EMPTY）
        failed_count = 0
        if pending_ops:
            try:
                batch_result = self._entity_store.execute_operations(scope, pending_ops)
            except Exception as exc:
                failed_count = len(pending_ops)
                logger.warning(
                    "entity_unlink_batch_failed space_id=%s memory_id=%s "
                    "op_count=%d error_type=%s",
                    redact_for_log(space_id),
                    memory_id,
                    len(pending_ops),
                    type(exc).__name__,
                    exc_info=True,
                )
            else:
                failed_count = len(batch_result.failed_ids)
                for failed_id in batch_result.failed_ids:
                    logger.warning("entity_unlink_failed entity_id=%s space_id=%s memory_id=%s",
                                   str(failed_id), redact_for_log(space_id), memory_id)

        return EntityLinkResult(
            updated_count=updated_count, deleted_count=deleted_count, failed_count=failed_count,
        )

    # ------------------------------------------------------------------
    # _link_group：两级匹配（hash 精确 → INSERT/LINK）
    # ------------------------------------------------------------------

    def _semantic_lookup(
            self,
            scope: Scope,
            entity_text: str,
            filters: EntityStoreFilters,
    ) -> tuple[list[float] | None, EntityRecord | None, bool]:
        """向量语义归并阶段：返回 (embedding, 匹配记录 | None, 是否临时失败)。

        - 后端声明 ``supports_semantic_search=False``、embedder 为 None 或文本空 →
          hash-only 模式，直接短路返回 (None, None, False)（零次多余 embed 调用）。
        - 算 embedding 失败 → (None, None, False)，由调用方走 INSERT。
        - search 抛 UnsupportedCapabilityError → 稳定的后端能力缺失，降级走
          INSERT，返回 (None, None, False)。
        - search 抛其他异常 → 临时故障，返回 (embedding, None, True)，由调用方
          计 failed 不中断（不降级 INSERT，避免语义同实体被建成多条记录导致
          召回 boost 翻倍）。
        - score ≥ threshold → (embedding, match, False)，调用方走 LINK。
        - score < threshold → (embedding, None, False)，调用方走 INSERT。
        """
        if (
            not getattr(self._entity_store, "supports_semantic_search", True)
            or self._embedder is None
            or not entity_text
        ):
            return None, None, False
        space_id = space_id_from_scope(scope)

        try:
            embedding = self._embedder.embed([entity_text])[0]
        except Exception:
            logger.warning(
                "entity_embedding_failed entity_text=%r space_id=%s",
                entity_text,
                space_id,
                exc_info=True,
            )
            return None, None, False

        if embedding is None:
            return None, None, False

        try:
            matches = self._entity_store.search(
                scope,
                embedding,
                top_k=1,
                filters=filters,
            )
            if matches and matches[0].score >= self._semantic_match_threshold:
                return embedding, matches[0].record, False
            return embedding, None, False
        except UnsupportedCapabilityError:
            logger.debug(
                "entity_semantic_search_unsupported entity_text=%r space_id=%s "
                "backend has no kNN, falling back to INSERT",
                entity_text,
                space_id,
            )
            return None, None, False
        except Exception:
            logger.warning(
                "entity_semantic_search_failed entity_text=%r space_id=%s",
                entity_text,
                space_id,
                exc_info=True,
            )
            return embedding, None, True

    def _link_group(
        self,
        space_id: str,
        group: list[tuple[MemoryUnit, int]],
        extracted_by_unit: list,
    ) -> EntityLinkResult:
        first_unit = group[0][0]
        scope = first_unit.scope
        space_id = space_id_from_scope(scope)
        filters = EntityStoreFilters.from_scope(scope)

        # 归一化 + hash 聚合：同 hash 的不同 unit_id 合并到一个 set
        entities_by_key: dict[str, tuple[str, str, str, set[str]]] = {}
        legacy_keys_by_key: dict[str, set[str]] = {}
        extracted_count = 0
        for unit, index in group:
            mentions = extracted_by_unit[index] if index < len(extracted_by_unit) else []
            for mention in mentions:
                normalized = EntityNormalizer.normalize(mention.display_name)
                if not normalized:
                    continue
                key = hash_entity_text(normalized)
                for name in (mention.display_name, *mention.aliases):
                    legacy_normalized = EntityNormalizer.normalize_legacy(name)
                    legacy_key = hash_entity_text(legacy_normalized) if legacy_normalized else key
                    if legacy_key != key:
                        legacy_keys_by_key.setdefault(key, set()).add(legacy_key)
                extracted_count += 1
                if key not in entities_by_key:
                    entities_by_key[key] = (
                        mention.entity_type, mention.display_name, normalized, {unit.id},
                    )
                else:
                    entities_by_key[key][3].add(unit.id)  # ← unit.id（str）存进 set

        if not entities_by_key:
            return EntityLinkResult()

        # 阶段1: hash 精确匹配——命中即 LINK，未命中直接 INSERT（不做向量归并）
        try:
            existing = self._entity_store.find_by_entity_text_hash(
                scope, tuple(entities_by_key.keys()),
                filters=filters, limit=self._list_limit,
            )
            existing_by_hash = {r.entity_text_hash: r for r in existing if r.entity_text_hash}
        except Exception as exc:
            # 查询失败不能降级成"全 INSERT"——查不到不等于不存在。若置
            # existing_by_hash={} 继续走循环，每个实体会走 INSERT 分支，对已
            # 存在的实体新建重复文档（同 hash 多条 EntityRecord，召回侧
            # find_by_entity_text_hash 命中多条，raw_contrib 累加翻倍，打分失真）。
            # 整组 abort + 计 failed：不造重复副作用，失败可见，下次同实体写入
            # 时查询恢复→命中→LINK 自愈。
            logger.error(
                "entity_exact_lookup_failed space_id=%s entity_count=%d "
                "abort_group error_type=%s",
                redact_for_log(space_id),
                len(entities_by_key),
                type(exc).__name__,
                exc_info=True,
            )
            return EntityLinkResult(
                extracted_count=extracted_count,
                failed_count=len(entities_by_key),
            )

        # 阶段1b: 升级前写入的实体仍用旧 normalize 的 key。新 key 未命中时，
        # 用 legacy hash 补查一次；命中就把本次 unit LINK 到旧记录，避免同一
        # 实体被写入成两条 EntityRecord。只在确有未命中的实体时发查询。
        missing_keys = [key for key in entities_by_key if key not in existing_by_hash]
        legacy_keys = sorted({
            legacy_key
            for key in missing_keys
            for legacy_key in legacy_keys_by_key.get(key, ())
        })
        if legacy_keys:
            try:
                legacy_existing = self._entity_store.find_by_entity_text_hash(
                    scope, tuple(legacy_keys),
                    filters=filters, limit=self._list_limit,
                )
            except Exception as exc:
                logger.error(
                    "entity_legacy_lookup_failed space_id=%s entity_count=%d "
                    "abort_group error_type=%s",
                    redact_for_log(space_id),
                    len(entities_by_key),
                    type(exc).__name__,
                    exc_info=True,
                )
                return EntityLinkResult(
                    extracted_count=extracted_count,
                    failed_count=len(entities_by_key),
                )
            legacy_by_hash = {
                record.entity_text_hash: record
                for record in legacy_existing if record.entity_text_hash
            }
            for key in missing_keys:
                for legacy_key in legacy_keys_by_key.get(key, ()):
                    legacy_match = legacy_by_hash.get(legacy_key)
                    if legacy_match is not None:
                        existing_by_hash[key] = legacy_match
                        break

        # 读 + 分类（per-entity try/except，单条失败不中断全组）
        pending_ops: list[tuple[EntityOperation, str]] = []
        inserted_count = 0
        updated_count = 0
        failed_count = 0
        for key, (entity_type, entity_text, _normalized, memory_ids) in entities_by_key.items():
            try:
                # 阶段1 命中：hash 精确匹配 → LINK
                match = existing_by_hash.get(key)
                if match is None:
                    # 阶段2: 向量语义归并——hash 未命中时算 embedding，search
                    # top_k=1，score ≥ threshold 当同实体 LINK。embedder 为 None
                    # 时 _semantic_lookup 直接返回 (None, None, False) → 走 INSERT。
                    embedding, semantic_match, search_failed = self._semantic_lookup(
                        scope,
                        entity_text,
                        filters,
                    )
                    if search_failed:
                        failed_count += 1
                        continue
                    match = semantic_match

                if match is not None:
                    # LINK：追加新 unit_id（去重已有）
                    ids_to_add = tuple(sorted(
                        set(memory_ids) - set(match.linked_memory_ids), key=str,
                    ))
                    if ids_to_add:
                        pending_ops.append((
                            EntityOperation(
                                type=EntityOpType.LINK, record_id=match.id,
                                link_memory_ids=ids_to_add,
                                # 模板让 split 包装层在目标分片缺失物理文档时可 upsert，
                                # 不依赖进程内目录（F09 D9）。
                                record=match,
                            ),
                            key,
                        ))
                        updated_count += 1
                    continue

                # INSERT：新建 entity 文档（hash 未命中即当新实体，不做向量归并）
                pending_ops.append((
                    EntityOperation(
                        type=EntityOpType.INSERT,
                        record=EntityRecord(
                            id=str(uuid4()),
                            space_id=space_id,  # str，不再 UUID
                            entity_text=entity_text,
                            entity_text_hash=key,
                            entity_type=entity_type,
                            linked_memory_ids=tuple(sorted(memory_ids, key=str)),
                            filters=filters,
                            embedding=embedding,
                        ),
                    ),
                    key,
                ))
                inserted_count += 1
            except Exception as exc:
                failed_count += 1
                logger.warning(
                    "entity_link_failed entity_text_hash=%s space_id=%s error_type=%s",
                    key,
                    redact_for_log(space_id),
                    type(exc).__name__,
                    exc_info=True,
                )

        # 一次 bulk 提交整组
        if pending_ops:
            ops = [op for op, _ in pending_ops]
            hash_by_id: dict = {}
            for op, key in pending_ops:
                op_id = op.record_id if op.record_id is not None else op.record.id
                hash_by_id[op_id] = key
            try:
                batch_result = self._entity_store.execute_operations(scope, ops)
            except Exception as exc:
                failed_count += len(pending_ops)
                logger.warning(
                    "entity_link_batch_failed space_id=%s op_count=%d error_type=%s",
                    redact_for_log(space_id),
                    len(pending_ops),
                    type(exc).__name__,
                    exc_info=True,
                )
            else:
                failed_count += len(batch_result.failed_ids)
                for failed_id in batch_result.failed_ids:
                    logger.warning(
                        "entity_link_failed entity_text_hash=%s space_id=%s record_id=%s",
                        hash_by_id.get(failed_id),
                        redact_for_log(space_id),
                        str(failed_id),
                    )

        return EntityLinkResult(
            extracted_count=extracted_count,
            inserted_count=inserted_count,
            updated_count=updated_count,
            failed_count=failed_count,
        )


# ---------------------------------------------------------------------------
# IndexBuilder 实现
# ---------------------------------------------------------------------------


class EntityIndexBuilder(IndexBuilder):
    """实体反向索引构建：MemoryUnit → EntityLinkService 落 ES。

    SUPERSEDE/UPDATE 场景下 unit 内容可能变化，update 走"先 unlink 旧实体链
    接，再 link 新内容实体"的刷新语义。但 SUPERSEDE 里旧 unit 仅 lifecycle 变
    SUPERSEDED（内容未变）时不 unlink——召回侧 UnitReader 的 lifecycle 过滤会
    把失效 unit 滤掉，entity 索引保留链接以支持 as_of 回溯查询；累积的失效
    链接靠定期清理。
    """

    def __init__(self, entity_link_service: EntityLinkService) -> None:
        self._linker = entity_link_service

    def operator_type(self) -> OperatorType:
        return OperatorType.INDEX_BUILDER

    def health(self) -> None:
        return None

    def supported_write_modes(self) -> set[IndexWriteMode]:
        # Retrieval-only: never delivers the memory body, so it cannot satisfy the main
        # write chain's ALL requirement (S05 / S09 §9).
        return {IndexWriteMode.RETRIEVAL_ONLY}

    def build(self, units: list[MemoryUnit], *, mode: IndexWriteMode = IndexWriteMode.ALL) -> None:
        # 本实现只建检索索引，不交付记忆本体：FORWARD_ONLY 即整体跳过。
        if mode is IndexWriteMode.FORWARD_ONLY:
            return
        if not units:
            return
        logger.info("EntityIndexBuilder: building entity index for %d units", len(units))
        try:
            result = self._linker.link_memories(units)
        except Exception as exc:
            if STRICT_ENTITY_WRITES.get():
                raise
            # entity 是增强层（fulltext/vector 已落盘、真源 KV 已在前置 write
            # 落盘），失败不回滚、不阻断 write——与 update 路径同语义（update 的
            # unlink/link 失败也只 log 不抛）。但失败必须可见：用 error 级别 +
            # 带回 EntityLinkResult 的 failed_count，便于告警与对账。下次同实体
            # 写入时 hash 精确匹配会重新命中并 LINK，有机会自愈。
            logger.error(
                "EntityIndexBuilder: link_memories failed for %d units (entity index "
                "stale, will self-heal on next write): error_type=%s",
                len(units),
                type(exc).__name__,
                exc_info=True,
            )
            return
        if result.failed_count:
            if STRICT_ENTITY_WRITES.get():
                raise BackendError("Schema update entity linking failed")
            # 部分失败（如查询超时整组 abort）：不阻断 write，但 error 级别可见。
            logger.error(
                "EntityIndexBuilder: link_memories partial failure for %d units: "
                "extracted=%d inserted=%d updated=%d deleted=%d failed=%d",
                len(units), result.extracted_count, result.inserted_count,
                result.updated_count, result.deleted_count, result.failed_count,
            )

    def update(
        self, units: list[MemoryUnit], *, mode: IndexWriteMode = IndexWriteMode.ALL
    ) -> None:
        """增量更新：先 unlink 旧实体链接，再按新内容 link。

        SUPERSEDE 场景下若旧 unit 已是 SUPERSEDED 状态（仅 lifecycle 变化），
        跳过 unlink，靠召回侧 lifecycle 过滤处理（保留链接支持 as_of 回溯）。
        """
        # 本实现只建实体反向索引（检索）：调用方要求只动正排时整体跳过。
        if mode is IndexWriteMode.FORWARD_ONLY:
            return
        if not units:
            return
        logger.info("EntityIndexBuilder: updating entity index for %d units", len(units))
        for unit in units:
            if unit.lifecycle == LifecycleState.SUPERSEDED:
                continue
            try:
                result = self._linker.unlink_memory(
                    scope=unit.scope,
                    memory_id=unit.id,
                )
                if STRICT_ENTITY_WRITES.get() and result.failed_count:
                    raise BackendError("Schema update entity unlinking failed")
            except Exception as exc:
                if STRICT_ENTITY_WRITES.get():
                    raise
                logger.warning(
                    "EntityIndexBuilder: unlink_memory failed for unit %s: error_type=%s",
                    unit.id[:8],
                    type(exc).__name__,
                )
        try:
            result = self._linker.link_memories(units)
            if STRICT_ENTITY_WRITES.get() and result.failed_count:
                raise BackendError("Schema update entity linking failed")
        except Exception as exc:
            if STRICT_ENTITY_WRITES.get():
                raise
            logger.warning(
                "EntityIndexBuilder: link_memories failed in update for %d units: error_type=%s",
                len(units),
                type(exc).__name__,
            )

    def remove(
        self, units: list[MemoryUnit], *, mode: IndexRemoveMode = IndexRemoveMode.HARD
    ) -> None:
        # 同 build：不持有记忆本体，SOFT/HARD 都要移出检索，行为相同。
        if not units:
            return
        logger.info("EntityIndexBuilder: removing entity index for %d units", len(units))
        for unit in units:
            try:
                result = self._linker.unlink_memory(
                    scope=unit.scope,
                    memory_id=unit.id,
                )
                if STRICT_ENTITY_WRITES.get() and result.failed_count:
                    raise BackendError("Schema update entity removal failed")
            except Exception as exc:
                if STRICT_ENTITY_WRITES.get():
                    raise
                logger.warning(
                    "EntityIndexBuilder: unlink_memory failed for unit %s: error_type=%s",
                    unit.id[:8],
                    type(exc).__name__,
                )

    def remove_with_scope(self, unit_ids: list[str], scope: Scope) -> None:
        """已知 scope 时直接清理 entity 反向索引，避免 lookup。

        与 fulltext/vector 子 builder 同名的便捷方法。unlink_memory 收
        scope + memory_id（scope 内含 space_id routing 和 actor_id 隔离 term），
        因此这里拿 unit_ids + scope 即可逐条清理。修复：原先
        HybridIndexBuilder.remove_with_scope 只委托 fulltext/vector，漏掉 entity，
        会留孤立链接（entity 文档的 linked_memory_ids 仍指向已删 unit_id，
        召回侧会拉回已删记忆）。
        """
        if not unit_ids:
            return
        logger.info(
            "EntityIndexBuilder: removing entity index for %d unit_ids (by scope)", len(unit_ids),
        )
        for unit_id in unit_ids:
            try:
                self._linker.unlink_memory(scope=scope, memory_id=unit_id)
            except Exception as exc:
                logger.warning(
                    "EntityIndexBuilder: unlink_memory failed for unit_id %s: error_type=%s",
                    unit_id[:8],
                    type(exc).__name__,
                )

    def rebuild(self) -> None:
        return None
