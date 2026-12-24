# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AgentEngine — ToC（个人 agent）方向的引擎：MemoryEngine 独立实现。

引擎分野：CloudEngine 服务 ToB 云侧部署（message_type/profile 路由、
DomainStore 数据面、安全 KV）；本引擎服务 ToC 个人 agent 记忆场景，读取
对齐 CloudEngine——经 DomainStore（list/get/scopes 文档模式分流 shadow）、
metadata 保留原生类型落库、admin_* 不落引擎（API 层直达 PolicyManager）。
不继承任何 Engine：避免与本地最小实现/云侧实现产生隐式耦合，agent 方向的
特化在本文件独立演进。

与 InMemoryEngine 的差异（write 分化面 + scope 语义 + 文档模式 lifecycle 绕过）：

1. **多空间**：不设 ``scope.space == ""`` 本地域校验——delete / 候选枚举扫
   全部 scopes，支撑个人 agent 的 project 分目录等多空间落点。
2. **文本和可选视频输入**：文本编码到 ``data``；视频 URI 放入 ``uri`` 并沿用
   调用方提供的 ``payload_id``。启用视频需要配置支持 VIDEO 的 normalizer 和
   对应抽取流水线，文档模式仍存储可通过文本向量和 BM25 检索的抽取结果。
3. **无 procedural / middle 分流**：agent 链路无过程性记忆与中位延迟写入
   语义，write 只保留 infer=true 的派生抽取与缺省直写两路。middle /
   middle_interval 是调用级开关，本引擎不识别、不剥除、不生效——文档模式
   默认不支持中期记忆（middle 强绑 KV 后端），如需支持应转需求而非静默透传。
4. **文档模式 lifecycle 绕过**：默认装配文档模式（真源 md + shadow，KV 不
   持有 MemoryUnit）。KVLifecycleManager 的 supersede/transition/sweep 都从
   KVStore 取 unit，文档模式下走它必 NotFoundError / 静默失效。update
   SUPERSEDE 与 delete FORGET/ARCHIVE 在 engine 侧绕过 lifecycle 直接改
   unit 落 shadow（对齐 CloudEngine SUPERSEDE 范式，见 doc_mode_support）。

默认装配为文档模式（markdown 真源 + 影子索引 + 看门狗，见
config/document_flag.py 的 resolve_index_builder_default）。
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from jiuwen_memory.common.errors import (
    AgentMemoryError,
    NotFoundError,
    UnsupportedCapabilityError,
    ValidationError,
)
from jiuwen_memory.common.log import (
    get_logger,
    scope_for_log,
)
from jiuwen_memory.common.normalizer.base import LocalMediaPreflight
from jiuwen_memory.common.trace import TraceLevel, trace_event, traced
from jiuwen_memory.common.type_def import (
    ISOLATED_MEMORY_TYPES,
    SYSTEM_T_VALID_KEY,
    CandidateSource,
    Context,
    FilterExpr,
    LifecycleState,
    MemoryTier,
    MemoryUnit,
    MetadataValueType,
    Modality,
    Scope,
)
from jiuwen_memory.common.type_def.memory import DIRECT_KIND_KEY
from jiuwen_memory.config.document_flag import resolve_index_builder_default
from jiuwen_memory.construction import EvolveMode
from jiuwen_memory.construction.classifier import Classifier, ClassifierProducer
from jiuwen_memory.construction.document_classification import DocumentClassification
from jiuwen_memory.construction.evolver import (
    Evolver,
    EvolverProducer,
)
from jiuwen_memory.construction.index_builder import (
    IndexBuilder,
    IndexBuilderProducer,
    require_full_write_chain,
)
from jiuwen_memory.construction.source_update import SourceUpdatePlan
from jiuwen_memory.control.audio_ingest import build_audio_ingest
from jiuwen_memory.control.base import ControlOperatorType
from jiuwen_memory.control.engine import EngineProducer, MemoryEngine
from jiuwen_memory.control.engine_impl.doc_mode_support import (
    delete_document,
    document_options,
    edit_document,
    restore_coords_from_md_filename,
)
from jiuwen_memory.control.engine_impl.evolve_dispatch import (
    ModeEvolverBinding,
    build_mode_evolvers,
    mode_candidate_scopes,
    submit_evolve,
    validate_mode_evolver_binding,
)
from jiuwen_memory.control.engine_impl.grouped_write import (
    GroupedWriteMixin,
    PreparedWrite,
    WritePath,
    executor_from_config,
    legacy_path_name,
)
from jiuwen_memory.control.engine_impl.human_view import HumanViewEngineMixin
from jiuwen_memory.control.engine_impl.retrieval_pipelines import (
    RetrievalPipelineBinding,
    RetrievalPipelines,
    build_retrieval_pipelines,
)
from jiuwen_memory.control.engine_impl.schema_update_support import (
    commit_schema_update,
    is_schema_update_candidate,
    prepare_schema_update,
)
from jiuwen_memory.control.engine_impl.sweep_support import run_sweep
from jiuwen_memory.control.engine_impl.temporal_support import (
    matches_delete_selector,
    matches_update_selector,
    valid_at,
)
from jiuwen_memory.control.engine_impl.temporal_support import (
    valid_sort_key as _valid_sort_key,
)
from jiuwen_memory.control.engine_impl.update_support import (
    apply_memory_patch,
    build_new_or_rollback,
    doc_supersede_lock,
    ensure_unit_active_for_update,
    finalize_supersede_or_rollback,
    should_rollback_after_supersede_error,
)
from jiuwen_memory.control.ingest_job import (
    check_ingest_cancelled,
)
from jiuwen_memory.control.jobs import JobFactory, JobFactoryProducer
from jiuwen_memory.control.lifecycle import LifecycleManager, LifecycleProducer
from jiuwen_memory.control.pipeline import (
    MemoryPipeline,
    PipelineBinding,
    PipelineProducer,
    require_experience_profile,
)
from jiuwen_memory.control.scheduler import Scheduler, SchedulerProducer
from jiuwen_memory.control.types import (
    BatchWriteItem,
    BatchWriteOutcome,
    BatchWriteResult,
    Channel,
    DeleteMode,
    DeleteSelector,
    MemoryConsolidationOperation,
    MemoryListResult,
    MemoryPatch,
    PermissionContext,
    SweepResult,
    UpdateMode,
    UpdateSelector,
)
from jiuwen_memory.control.write_orchestrator_impl.signals import WriteSignals
from jiuwen_memory.ingest.ingestor import Ingestor, IngestorProducer
from jiuwen_memory.retrieval.retriever import Retriever, RetrieverProducer
from jiuwen_memory.retrieval.types import RetrievalQuery, RetrievalResult
from jiuwen_memory.storage.domain_store import DomainStore
from jiuwen_memory.storage.kv import KVStore
from jiuwen_memory.storage.store_manager import StoreManagerProducer, resolve_name
from jiuwen_memory.storage.types import IndexRemoveMode

logger = get_logger(__name__)

_LIFECYCLE_OF_DELETE = {
    DeleteMode.FORGET: LifecycleState.FORGOTTEN,
    DeleteMode.ARCHIVE: LifecycleState.ARCHIVED,
    DeleteMode.DOWNWEIGHT: LifecycleState.ACTIVE,
}


def _apply_patch(old: MemoryUnit, patch: MemoryPatch) -> MemoryUnit:
    """把非 None 的 patch 字段叠加到旧单元的深拷贝上（公共实现见 update_support）。"""
    return apply_memory_patch(old, patch)


def _now() -> datetime:
    return datetime.now(UTC)


def _downweight_importance(unit: MemoryUnit) -> None:
    raw = unit.system_metadata.get("importance")
    try:
        value = float(raw) if raw is not None else 1.0
    except (ValueError, TypeError):
        value = 1.0
    unit.system_metadata["importance"] = f"{max(0.0, value * 0.5):g}"


@dataclass(frozen=True)
class _ScopedUnitId:
    org: str
    space: str
    user: str
    agent: str
    session: str
    unit_id: str


def _scoped_unit_id(scope: Scope, unit_id: str) -> _ScopedUnitId:
    return _ScopedUnitId(
        org=scope.org,
        space=scope.space,
        user=scope.user,
        agent=scope.agent,
        session=scope.session,
        unit_id=unit_id,
    )


def _permission_context_from_unit(unit: MemoryUnit) -> PermissionContext:
    return PermissionContext(
        resource_type="memory_unit",
        memory_type=str(unit.system_metadata.get("memory_type", "")).strip(),
        pipeline=str(unit.system_metadata.get("pipeline", "")).strip(),
        unit_id=unit.id,
        scope=unit.scope,
        tags=tuple(unit.tags),
        metadata={key: str(value) for key, value in unit.system_metadata.items()},
    )


def _expand_provenance_descendants(
    units: list[tuple[Scope, str, MemoryUnit]],
    seed_ids: set[_ScopedUnitId],
) -> set[_ScopedUnitId]:
    purge_ids = set(seed_ids)
    changed = True
    while changed:
        changed = False
        for scope, _, unit in units:
            unit_ref = _scoped_unit_id(scope, unit.id)
            if unit_ref in purge_ids:
                continue
            if any(
                _scoped_unit_id(scope, parent_id) in purge_ids
                for parent_id in unit.provenance
            ):
                purge_ids.add(unit_ref)
                changed = True
    return purge_ids


class AgentEngine(GroupedWriteMixin, HumanViewEngineMixin, MemoryEngine):
    """ToC（个人 agent）编排中枢：驱动接入/构建/检索算子与真源 KVStore 完成。"""

    @property
    def audio_ingest(self):
        return self._audio_ingest


    def configure_retention(self, guard) -> None:
        self._lifecycle.configure_retention(guard)
        if self._evolver is not None:
            self._evolver.configure_retention(guard)

    def __init__(
        self,
        ingestor: Ingestor,
        index_builder: IndexBuilder,
        retriever: Retriever,
        domain_store: DomainStore,
        scheduler: Scheduler,
        evolver: Evolver,
        lifecycle: LifecycleManager,
        *,
        kv: KVStore,
        classifier: Classifier | None = None,
        document_classification: DocumentClassification | None = None,
        pipeline: MemoryPipeline | None = None,
        job_factory: JobFactory | None = None,
        retrieval_pipelines: dict[str, Retriever | RetrievalPipelineBinding] | None = None,
        mode_evolvers: dict[EvolveMode, Evolver | ModeEvolverBinding] | None = None,
        audio_ingest=None,
        executor=None,
    ) -> None:
        self._audio_ingest = audio_ingest
        self._ingestor = ingestor
        self._index = index_builder
        image_port_method = getattr(type(index_builder), "image_revision_port", None)
        image_port = image_port_method(index_builder) if image_port_method else None
        from jiuwen_memory.construction.image_revision import require_image_port

        require_image_port(image_port)
        if image_port is not None:
            self._ingestor.configure_image_snapshot(image_port.prepare_image_snapshot)
        self._retriever = retriever
        self._retrieval_pipelines = RetrievalPipelines(retriever, retrieval_pipelines)
        self._mode_evolvers = dict(mode_evolvers or {})
        self._domain_store = domain_store
        self._kv = kv
        self._scheduler = scheduler
        self._evolver = evolver
        self._lifecycle = lifecycle
        self._pipeline = pipeline
        # classifier 可选：infer=false（默认路径）时给原文打 tier+tags；
        # None 时跳过（原文 tier 保持 EPISODIC 默认，向后兼容）。
        self._classifier = classifier
        self._document_classification = document_classification or DocumentClassification()
        self._job_factory = job_factory
        self._executor = executor
        self._signals = WriteSignals()

    def operator_type(self) -> ControlOperatorType:
        return ControlOperatorType.ENGINE

    @property
    def kv(self) -> KVStore:
        """真源 KV 端口（API 层 dreaming 编排读注册表用，见 MemoryEngine.kv）。

        文档模式下 KV 不持有 MemoryUnit（真源在 shadow），本端口仅供 dreaming 注册表
        读写（注册表 key 非 MemoryUnit）；MemoryUnit 读取经 ``_domain_store``。
        """
        return self._kv

    supports_default_memory_consolidation = True

    @property
    def document_store(self) -> DomainStore:
        return self._domain_store

    def candidate_scopes(self) -> list[Scope]:
        """返回演进候选数据面中已有记忆的作用域（对齐 CloudEngine，经 DomainStore）。

        文档模式下 KV 不持有 MemoryUnit，默认实现走 ``self.kv.scopes()`` 会漏 scope。
        """
        return self._domain_store.scopes()

    @property
    def pipeline(self) -> MemoryPipeline | None:
        """流水线路由（API 层校验空间绑定 profile 用，见 MemoryEngine.pipeline）。

        AgentEngine 可选注入（``pipeline.default`` 具名实例存在时，``_opt_pipeline``）；
        未注入的部署为 ``None``——与 CloudEngine 同构。
        """
        return self._pipeline

    def health(self) -> None:
        self._retrieval_pipelines.health()

    def _video_write_binding(self) -> PipelineBinding | None:
        if self._pipeline is None:
            return None
        binding = self._pipeline.explicit_write_binding({"pipeline": "video"})
        if binding is None or Modality.VIDEO not in binding.evolver.structured_modalities():
            return None
        return binding

    def video_ingest_preflight(self) -> LocalMediaPreflight | None:
        if self._video_write_binding() is None:
            return None
        return self._ingestor.local_media_preflight(Modality.VIDEO)

    @traced("write", level=TraceLevel.SIMPLE)
    async def write(
        self,
        content: str,
        scope: Scope,
        source: Modality = Modality.TEXT,
        *,
        assets: list[str] | None = None,
        tags: list[str] | None = None,
        system_metadata: dict[str, MetadataValueType] | None = None,
        user_metadata: dict[str, MetadataValueType] | None = None,
        occurred_at: datetime | None = None,
        event_time: datetime | None = None,
        source_ref: str = "",
    ) -> list[MemoryUnit]:
        item = BatchWriteItem(
            content=content,
            scope=scope,
            source=source,
            assets=assets,
            tags=tags,
            system_metadata=system_metadata,
            user_metadata=user_metadata,
            occurred_at=occurred_at,
            event_time=event_time,
            source_ref=source_ref,
        )
        prepared = await self._prepare_async(item)
        outcomes = await self._execute_group([prepared], merge_extract=False)
        outcome = outcomes[0]
        if outcome.error:
            raise outcome.error_obj or AgentMemoryError(outcome.error)
        return outcome.units

    def supports_grouped_write(self, items: list[BatchWriteItem]) -> bool:
        return self._supports_grouped_write(items)

    def grouped_write_blocker(self, items: list[BatchWriteItem]) -> str | None:
        return self._grouped_write_blocker(items)

    def _prepare(self, item: BatchWriteItem) -> PreparedWrite:
        """构造 RawPayload → ingest → 选组件（F10 决策 5 的 prepare 阶段）。"""
        if item.source is None:
            item = replace(item, source=Modality.TEXT)
        # 调用级开关（经 metadata 下推，对齐常见记忆层 add(infer=True)）：
        # - infer=true：同步抽取——原文落 /messages/（不建索引），evolver 收集最近10条原文
        #   （指代消解/语境）+ 召回10条相关记忆（去重提示），调 extractor 抽派生落 /memory/。
        # - 缺省：原始落 /memory/ + 建索引，不自动提交演进（由调用方显式 evolve() 触发）。
        # agent 场景无 procedural（过程记忆汇总）与 middle（中期缓冲）路径。
        meta = dict(item.system_metadata or {})
        direct_kind = meta.pop(DIRECT_KIND_KEY, None)

        if item.source == Modality.IMAGE:
            meta.update(pipeline="image", infer=False, procedural=False, middle=False)
        if item.source == Modality.VIDEO:
            meta.setdefault("infer", True)
            meta.setdefault("pipeline", "video")

        def _is_true(key: str) -> bool:
            return str(meta.get(key, "")).strip().lower() == "true"

        infer = _is_true("infer")
        require_experience_profile(
            self._pipeline, str(meta.get("memory_type", "")).strip(),
            infer=infer, procedural=_is_true("procedural"), middle=_is_true("middle"),
        )

        video_binding = None
        if item.source == Modality.VIDEO and str(meta.get("pipeline", "")).strip() == "video":
            video_binding = self._video_write_binding()
            if not infer or video_binding is None:
                raise UnsupportedCapabilityError("write_pipeline", "video", type(self).__name__)
        payload, audio_binding, infer = self._ingest_payload(item, meta, infer)
        # 两条路径共用：Ingestor 规约。
        check_ingest_cancelled()
        trace_event(type(self).__name__, "write_input", lambda: {
            "content": item.content, "modality": item.source.value,
        }, level=TraceLevel.DEBUG)
        units = self._ingestor.ingest([payload])
        if meta.get("collective_destination"):
            for unit in units:
                unit.tier = MemoryTier.SEMANTIC
        check_ingest_cancelled()
        # Explicit input time is a write contract, independent of Ingestor choice.
        if item.event_time is not None:
            for unit in units:
                unit.temporal.t_event = item.event_time
        for unit in units:
            unit.tags = list(item.tags or [])
            if "session_id" in meta:
                unit.system_metadata["session_id"] = meta["session_id"]

        path = WritePath.INFER if infer else WritePath.DIRECT
        trace_event(type(self).__name__, "ingest", {
            "units": len(units), "modality": item.source.value, "path": legacy_path_name(path),
        })
        binding = audio_binding or video_binding or self._write_binding(units)
        classifier = binding.classifier if binding is not None else self._classifier
        if item.source == Modality.IMAGE:
            classifier = None
        direct_text = direct_kind and not infer and item.source == Modality.TEXT
        if meta.get("collective_destination"):
            classifier = None
        elif direct_text and not meta.get("memory_type") and not meta.get("pipeline"):
            if self._domain_store.should_write_document():
                classifier = self._document_classification.prepare(units, direct_kind)
        return PreparedWrite(
            item=item,
            units=units,
            path=path,
            evolver=binding.evolver if binding is not None else self._evolver,
            index_builder=binding.index_builder if binding is not None else self._index,
            classifier=classifier,
            binding=binding,
            extra={"meta": meta, "infer": infer},
        )

    async def _execute_middle_item(self, prepared: PreparedWrite) -> list[MemoryUnit]:
        raise UnsupportedCapabilityError("write_path", "middle", type(self).__name__)

    async def batch_write(
        self,
        items: list[BatchWriteItem],
        *,
        continue_on_error: bool = True,
    ) -> BatchWriteResult:
        outcomes: list[BatchWriteOutcome] = []
        for index, item in enumerate(items):
            try:
                units = await self.write(
                    item.content,
                    item.scope,
                    item.source,
                    assets=item.assets,
                    tags=item.tags,
                    system_metadata=item.system_metadata,
                    user_metadata=item.user_metadata,
                    occurred_at=item.occurred_at,
                    event_time=item.event_time,
                    source_ref=item.source_ref,
                )
                outcomes.append(BatchWriteOutcome(index=index, item=item, units=units))
            except Exception as exc:
                is_domain_error = isinstance(exc, AgentMemoryError)
                if not is_domain_error:
                    logger.exception("unexpected batch write failure at item %s", index)
                outcomes.append(
                    BatchWriteOutcome(
                        index=index,
                        item=item,
                        error=str(exc) if is_domain_error else "unexpected batch write failure",
                        error_type=type(exc).__name__ if is_domain_error else "InternalError",
                    )
                )
                if not continue_on_error:
                    outcomes.extend(
                        BatchWriteOutcome(
                            index=skipped_index,
                            item=skipped_item,
                            error="skipped after previous item failed",
                            error_type="Skipped",
                        )
                        for skipped_index, skipped_item in enumerate(items[index + 1:], index + 1)
                    )
                    break
        return BatchWriteResult(outcomes=outcomes)

    def retrieval_pipeline_names(self) -> tuple[str, ...]:
        return self._retrieval_pipelines.names()

    def retrieval_pipeline_filter(self, name: str | None) -> FilterExpr | None:
        self.validate_retrieval_pipeline(name)
        return self._retrieval_pipelines.type_filter(name)

    def prepare_retrieval_query(self, query: RetrievalQuery) -> RetrievalQuery:
        self.validate_retrieval_pipeline(query.pipeline)
        return self._retrieval_pipelines.prepare(query)

    async def get_for_recall(self, scope: Scope, unit_ids: list[str]) -> list[MemoryUnit]:
        unique_ids = list(dict.fromkeys(unit_ids))
        if not unique_ids:
            return []
        by_id = {
            unit.id: unit
            for unit in self._domain_store.get_for_recall(scope, unique_ids)
        }
        missing = [uid for uid in unique_ids if uid not in by_id]
        store = self._experience_domain() if missing else None
        if store is not None and store is not self._domain_store:
            for unit in store.get_for_recall(scope, missing):
                if unit.system_metadata.get("memory_type") in ISOLATED_MEMORY_TYPES:
                    by_id[unit.id] = unit
        return [by_id[uid] for uid in unique_ids if uid in by_id]

    def candidate_scopes_for_mode(self, mode: EvolveMode) -> list[Scope]:
        return mode_candidate_scopes(mode, self._mode_evolvers, self.candidate_scopes)

    def validate_evolve_mode(
        self, mode: EvolveMode, candidate: CandidateSource | dict | None = None,
    ) -> None:
        validate_mode_evolver_binding(mode, self._mode_evolvers, candidate)

    async def recall(self, scope: Scope, query: RetrievalQuery) -> RetrievalResult:
        query = self.prepare_retrieval_query(query)
        binding = self._recall_binding(query) if query.pipeline is None else None
        return await self._recall_channels(scope, query, binding)

    async def list(
        self,
        scope: Scope,
        *,
        offset: int = 0,
        limit: int = 100,
        memory_types: list[str] | None = None,
        extensions: dict[str, str] | None = None,
        filters: FilterExpr | None = None,
    ) -> MemoryListResult:
        if offset < 0:
            raise ValidationError("offset must be >= 0")
        if limit <= 0:
            raise ValidationError("limit must be > 0")
        store = self._domain_store
        requested_types = {str(value).strip() for value in memory_types or ()} - {""}
        if requested_types and requested_types <= ISOLATED_MEMORY_TYPES:
            store = self._experience_domain() or store
        result = store.list(
            scope,
            offset=offset,
            limit=limit,
            memory_types=memory_types,
            extensions=extensions,
            filters=filters,
        )
        return MemoryListResult(items=result.items, count=result.count)

    async def permission_context_for_unit(
        self, unit_id: str, scope: Scope
    ) -> PermissionContext:
        return _permission_context_from_unit(self._load(scope, unit_id))

    async def list_with_permission_contexts(
        self,
        scope: Scope,
        *,
        offset: int = 0,
        limit: int = 100,
        memory_types: list[str] | None = None,
        extensions: dict[str, str] | None = None,
        filters: FilterExpr | None = None,
    ) -> tuple[MemoryListResult, list[PermissionContext]]:
        result = await self.list(
            scope,
            offset=offset,
            limit=limit,
            memory_types=memory_types,
            extensions=extensions,
            filters=filters,
        )
        contexts = [_permission_context_from_unit(unit) for unit in result.items]
        return result, contexts

    async def permission_contexts_for_delete(
        self, selector: DeleteSelector
    ) -> list[PermissionContext]:
        contexts: list[PermissionContext] = []
        for _, _, unit in self._scan_delete_units(selector):
            if (
                unit.lifecycle == LifecycleState.SUPERSEDED
                and selector.mode is not DeleteMode.PURGE
            ):
                continue
            if matches_delete_selector(unit, selector):
                contexts.append(_permission_context_from_unit(unit))
        return contexts

    async def permission_contexts_for_update(
        self, selector: UpdateSelector
    ) -> list[PermissionContext]:
        scopes = [selector.scope] if selector.scope is not None else self._domain_store.scopes()
        if not scopes:
            scopes = [Scope()]
        contexts: list[PermissionContext] = []
        for scope in scopes:
            for unit in self._list_units(scope):
                if unit.scope != scope:
                    raise ValidationError("Batch update candidate scope mismatch")
                # 仅匹配 ACTIVE 态：SUPERSEDED 历史版本不应参与批量更新（Issue #8）
                if unit.lifecycle != LifecycleState.ACTIVE:
                    continue
                if matches_update_selector(unit, selector):
                    contexts.append(_permission_context_from_unit(unit))
        return contexts

    async def get(
        self, unit_id: str, scope: Scope, as_of: datetime | None = None
    ) -> MemoryUnit:
        if as_of is None:
            return self._load(scope, unit_id)

        candidates = []
        for unit in self._version_family(scope, unit_id):
            if unit.lifecycle == LifecycleState.FORGOTTEN:
                continue
            if valid_at(unit, as_of):
                candidates.append(unit)
        if not candidates:
            logger.warning(
                "AgentEngine.get as_of miss: unit_id=%s scope=%s as_of=%s",
                unit_id,
                scope_for_log(scope),
                as_of,
            )
            raise NotFoundError("memory_unit", unit_id)
        selected = max(candidates, key=_valid_sort_key)
        logger.debug(
            "AgentEngine.get as_of hit: unit_id=%s selected_id=%s scope=%s as_of=%s",
            unit_id,
            selected.id,
            scope_for_log(scope),
            as_of,
        )
        return selected

    def requires_update_preparation(self, unit: MemoryUnit, patch: MemoryPatch) -> bool:
        return is_schema_update_candidate(unit, patch)

    async def prepare_update(
        self, unit_id: str, scope: Scope, patch: MemoryPatch
    ) -> SourceUpdatePlan | None:
        old = self._load(scope, unit_id)
        ensure_unit_active_for_update(old)
        return await self._prepare_update_from_old(old, patch)

    async def _prepare_update_from_old(
        self, old: MemoryUnit, patch: MemoryPatch
    ) -> SourceUpdatePlan | None:
        """Prepare against the same source snapshot used for the eligibility check."""
        if not self.requires_update_preparation(old, patch):
            return None
        return await prepare_schema_update(
            self._evolver_for_unit, old, _apply_patch(old, patch), patch
        )

    async def commit_update(self, plan: SourceUpdatePlan) -> MemoryUnit:
        return await commit_schema_update(
            self._evolver_for_unit, plan, index_for=self._index_for_unit
        )

    async def update(
        self, unit_id: str, scope: Scope, patch: MemoryPatch
    ) -> MemoryUnit:
        old, store = self._load_with_domain(scope, unit_id)
        ensure_unit_active_for_update(old)
        if self.requires_update_preparation(old, patch):
            plan = await self._prepare_update_from_old(old, patch)
            if plan is not None:
                return await self.commit_update(plan)
        new = _apply_patch(old, patch)
        if old.source == Modality.IMAGE and old.system_metadata.get("media_asset_id"):
            new.id = old.id
            self._index.update([new])
            return new
        isolated = store is not self._domain_store
        index = self._index
        if isolated:
            binding = (
                self._pipeline.explicit_write_binding(old.system_metadata)
                if self._pipeline is not None else None
            )
            if binding is None and self._pipeline is not None:
                binding = self._pipeline.explicit_write_binding({"memory_type": "experience"})
            if binding is None:
                raise ValidationError("experience updates require a matching index profile")
            index = binding.index_builder
        document_mode = store.should_write_document()
        if patch.mode == UpdateMode.OVERWRITE:
            new.id = old.id
            index.update([new])
            logger.info(
                "AgentEngine.update overwrite: unit_id=%s scope=%s",
                new.id,
                scope_for_log(scope),
            )
        else:  # SUPERSEDE：新 id、记版本链，旧版标记 superseded
            if patch.t_valid is None:
                new.temporal.t_valid = _now()
                new.system_metadata[SYSTEM_T_VALID_KEY] = "true"
            self._supersede_unit(
                scope,
                old,
                new,
                index,
                store=store,
                document_mode=document_mode,
                isolated=isolated,
            )
        return new

    def _supersede_unit(
        self,
        scope: Scope,
        old: MemoryUnit,
        new: MemoryUnit,
        index: IndexBuilder,
        *,
        store: DomainStore,
        document_mode: bool,
        isolated: bool,
    ) -> None:
        new.id = str(uuid.uuid4())
        new.supersedes = old.id
        new.lifecycle = LifecycleState.ACTIVE
        if document_mode:
            # 文档模式 supersede：old 经 shadow 读回 coords 是 TRANSIENT 键（dumps
            # 剥除），deepcopy 的 new 无 coords → domain_store.add 内 _project_of
            # 读 coords 落空 → 新版落错 md 文件。从 old 的 md_filename（落盘键，不
            # 剥除）反推 project 回写 new 的 coords（对齐 CloudEngine，文档记忆 F08 §5.2.1）。
            restore_coords_from_md_filename(new, old)
        # 新版先落地再废旧版：构建中途失败回滚新版；废旧真源失败仅在旧版未由本次
        # 更新废止时回滚新版；非文档模式二级索引刷新放在真源废旧成功之后，不误删新版。
        build_new_or_rollback(
            new_id=new.id,
            build_new=lambda: index.build([new]),
            rollback_new=lambda: index.remove([new]),
        )
        invalid_at = new.temporal.t_valid or _now()
        if document_mode or isolated:
            write_attempted = False

            def _finalize_doc_old() -> MemoryUnit:
                nonlocal write_attempted
                with doc_supersede_lock(store, scope, old.id):
                    latest, _ = self._load_with_domain(scope, old.id)
                    ensure_unit_active_for_update(latest)
                    latest.lifecycle = LifecycleState.SUPERSEDED
                    latest.temporal.t_invalid = invalid_at
                    write_attempted = True
                    index.update([latest])
                    return latest

            old = finalize_supersede_or_rollback(
                new_unit=new,
                finalize_old=_finalize_doc_old,
                rollback_new=lambda: index.remove([new]),
                map_validation_error=False,
                should_rollback=lambda: (
                    True
                    if not write_attempted
                    else should_rollback_after_supersede_error(
                        lambda s, u: self._load_with_domain(s, u)[0],
                        scope,
                        old.id,
                        invalid_at,
                    )
                ),
            )
        else:
            old = finalize_supersede_or_rollback(
                new_unit=new,
                finalize_old=lambda: self._lifecycle.supersede(scope, old.id, invalid_at),
                rollback_new=lambda: index.remove([new]),
                map_validation_error=True,
            )
            index.update([old])
        logger.info(
            "AgentEngine.update supersede: old_id=%s new_id=%s scope=%s t_valid=%s",
            old.id,
            new.id,
            scope_for_log(scope),
            new.temporal.t_valid,
        )


    def _scan_delete_units(
        self, selector: DeleteSelector,
    ) -> list[tuple[Scope, str, MemoryUnit]]:
        """Read the same document candidates for permission checks and deletion."""
        # 多空间：selector 未指定 scope 时扫全部 scopes（不滤 space）。
        scopes = (
            [selector.scope]
            if selector.scope is not None
            else list(self._domain_store.scopes())
        )
        experience_store = self._experience_domain()
        if experience_store is not None and not experience_store.should_write_document():
            experience_store = None
        if experience_store is not None and selector.scope is None:
            scopes = list(scopes)
            scopes.extend(scope for scope in experience_store.scopes() if scope not in scopes)
        if not scopes:
            scopes = [Scope()]
        scanned: list[tuple[Scope, str, MemoryUnit]] = []
        for scope in scopes:
            scanned.extend((scope, unit.id, unit) for unit in self._list_units(scope))
            if experience_store is not None:
                page = experience_store.list(scope, limit=1_000_000, memory_types=["experience"])
                scanned.extend((scope, unit.id, unit) for unit in page.items)
        return scanned

    async def delete(self, selector: DeleteSelector) -> list[str]:
        selector_is_empty = (
            not selector.unit_ids
            and not selector.tags
            and selector.before is None
            and selector.filters is None
        )
        if selector_is_empty:
            logger.warning("AgentEngine.delete rejected empty selector")
            raise ValidationError("DeleteSelector requires unit_ids, tags, before, or filters")

        scanned = self._scan_delete_units(selector)

        matches = []
        for scope, unit_id, unit in scanned:
            # PURGE 物理删除需覆盖 SUPERSEDED 历史版本（S02/S03 合规硬删）；
            # FORGET/ARCHIVE 因流转非法（SUPERSEDED→ARCHIVED 禁止）仍排除。
            if (
                unit.lifecycle == LifecycleState.SUPERSEDED
                and selector.mode is not DeleteMode.PURGE
            ):
                continue
            if matches_delete_selector(unit, selector):
                matches.append((scope, unit_id, unit))
        affected = [unit.id for _, _, unit in matches]
        if not affected:
            logger.info(
                "AgentEngine.delete no matches: mode=%s scope=%s",
                selector.mode.value,
                scope_for_log(selector.scope),
            )
            return []

        if selector.mode == DeleteMode.PURGE:
            purge_ids = _expand_provenance_descendants(
                scanned,
                {_scoped_unit_id(scope, unit.id) for scope, _, unit in matches},
            )
            purged_units: list[MemoryUnit] = []
            for scope, _, unit in scanned:
                if _scoped_unit_id(scope, unit.id) in purge_ids:
                    purged_units.append(unit)
            # 物理删除：记忆本体与派生索引由 IndexBuilder 一并移除。
            for unit in purged_units:
                self._index_for_unit(unit).remove([unit])
            logger.info(
                "AgentEngine.delete purge: count=%d scope=%s",
                len(purged_units),
                scope_for_log(selector.scope),
            )
            return [unit.id for unit in purged_units]

        if selector.mode == DeleteMode.DOWNWEIGHT:
            update_index: list[MemoryUnit] = []
            for scope, _, unit in matches:
                _downweight_importance(unit)
                update_index.append(unit)
            for unit in update_index:
                self._index_for_unit(unit).update([unit])
            logger.info(
                "AgentEngine.delete downweight: count=%d scope=%s",
                len(affected),
                scope_for_log(selector.scope),
            )
            return affected

        target = _LIFECYCLE_OF_DELETE[selector.mode]
        if self._domain_store.should_write_document():
            # 文档模式绕过 KV lifecycle（doc-mode-supersede-kv-lifecycle-break）：
            # KVLifecycleManager.transition 从 KVStore 取 unit，文档模式真源在 shadow、
            # KV 不持有 MemoryUnit，走它读空→lifecycle 不变但 remove(SOFT) 退索引→真源
            # 与索引不一致。直接改 unit.lifecycle 落 shadow（对齐 update SUPERSEDE 绕过
            # 范式；DOWNWEIGHT 在上方已单独处理，此处只 FORGET/ARCHIVE）。
            for _, _, unit in matches:
                unit.lifecycle = target
                self._index_for_unit(unit).update([unit])
        else:
            by_scope: dict[tuple[str, str, str, str, str], tuple[Scope, list[str]]] = {}
            for matched_scope, _, unit in matches:
                key = (
                    matched_scope.org,
                    matched_scope.space,
                    matched_scope.user,
                    matched_scope.agent,
                    matched_scope.session,
                )
                _, unit_ids = by_scope.setdefault(key, (matched_scope, []))
                unit_ids.append(unit.id)
            for matched_scope, unit_ids in by_scope.values():
                self._lifecycle.transition(matched_scope, unit_ids, target)
        # 非破坏式：lifecycle 已改（文档模式落 shadow / 非文档回写 KV）并保留，
        # 此处仅让检索索引退出检索。
        for _, _, unit in matches:
            self._index_for_unit(unit).remove([unit], mode=IndexRemoveMode.SOFT)
        logger.info(
            "AgentEngine.delete transition: mode=%s target=%s count=%d scope=%s",
            selector.mode.value,
            _LIFECYCLE_OF_DELETE[selector.mode].value,
            len(affected),
            scope_for_log(selector.scope),
        )
        return affected

    async def sweep_expired(self) -> SweepResult:
        # C-03：lifecycle 只纯计算 transition，索引清理与真源回写由本编排完成。
        transitions = self._lifecycle.sweep()
        return run_sweep(
            transitions,
            self._lifecycle,
            lambda units: self._index.remove(units, mode=IndexRemoveMode.SOFT),
        )

    async def purge_space(self, org: str, space: str) -> list[str]:
        purged_units: list[MemoryUnit] = []
        for scope in [
            candidate
            for candidate in self._domain_store.scopes()
            if candidate.org == org and candidate.space == space
        ]:
            units = self._list_units(scope)
            purged_units.extend(units)
        self._index.remove(purged_units)
        return [unit.id for unit in purged_units]

    async def evolve(
        self,
        scope: Scope,
        mode: EvolveMode,
        channel: Channel = Channel.BACKGROUND,
        *,
        candidate: CandidateSource | dict | None = None,
        buckets: list[Scope] | None = None,
        denied_scopes: list[str] | None = None,
        consolidate_memory: MemoryConsolidationOperation | None = None,
    ) -> str | None:
        if self._job_factory is None:
            raise RuntimeError(
                "evolve requires job_factory, please configure "
                "engine.default.job_factory"
            )
        if self._evolver is None:
            raise RuntimeError(
                "AgentEngine.evolve requires an Evolver (装配未注入 evolver)"
            )
        # E-06：evolver 必传注入——Job 使用 Engine 装配的同一实例，
        # 不允许 Spec 侧自行解析另一套。纯执行（鉴权在 API 层）：
        # candidate→resolver 翻译 + 一次性 EvolveJob 提交。
        return await submit_evolve(
            scope=scope,
            mode=mode,
            channel=channel,
            candidate=candidate,
            # 传 DomainStore 非 KV：candidate_resolver 双适配（KVStore | DomainStore），
            # 文档模式走 DomainStore 分支读 shadow 候选（对齐 CloudEngine）。
            kv=self._domain_store,
            scheduler=self._scheduler,
            job_factory=self._job_factory,
            evolver=self._evolver,
            mode_evolvers=self._mode_evolvers,
            retriever=self._retriever,
            buckets=buckets,
            denied_scopes=denied_scopes,
            consolidate_memory=consolidate_memory,
        )

    async def admin_get(self, key: str) -> str:  # 由 API 层直达 PolicyManager
        raise NotImplementedError("admin 经 API 层直达 PolicyManager")

    async def admin_set(self, key: str, value: str) -> None:
        raise NotImplementedError("admin 经 API 层直达 PolicyManager")

    async def admin_all(self) -> dict[str, str]:
        raise NotImplementedError("admin 经 API 层直达 PolicyManager")

    async def read_md_file(
        self,
        context: Context,
        md_filename: str,
        *,
        line_range: tuple[int, int] | None = None,
        body_contains: str | None = None,
    ) -> list[MemoryUnit]:
        """异步协程：委托 DomainStore.read_md_file（``asyncio.to_thread``），文档记忆 F08。

        与 :meth:`CloudEngine.read_md_file` 同构——project 从 ``context.extensions``
        拆出（:func:`project_from_context`），scope 从 ``context.scope`` 取，经
        ``asyncio.to_thread`` 委托 DomainStore（Engine 协程一律 to_thread 桥接同步
        DomainStore，行为铁律 2）。
        """
        return await asyncio.to_thread(
            self._domain_store.read_md_file,
            context.scope,
            md_filename,
            **document_options(context),
            line_range=line_range,
            **({"body_contains": body_contains} if body_contains is not None else {}),
        )

    async def edit_md_file(
        self,
        context: Context,
        md_filename: str,
        old_text: str,
        new_text: str,
    ) -> list[MemoryUnit]:
        """异步协程：委托 DomainStore.edit_md_file（``asyncio.to_thread``），文档记忆 F08。

        与 :meth:`CloudEngine.edit_md_file` 同构。AgentEngine 默认文档模式，DomainStore
        内部完成继承式 SUPERSEDE 同步（scope 取 ``context.scope``——AgentEngine 多空间、
        scope 由 API 层鉴权后传入，Engine 信任）。
        """
        return await asyncio.to_thread(
            edit_document,
            self._domain_store,
            context,
            md_filename,
            old_text,
            new_text,
        )

    async def delete_md_file(
        self,
        context: Context,
        md_filename: str,
        old_text: str = "",
        item_id: str = "",
    ) -> list[str]:
        """异步协程：委托 DomainStore.delete_md_file（``asyncio.to_thread``），文档记忆 F08。"""
        return await asyncio.to_thread(
            delete_document,
            self._domain_store,
            context,
            md_filename,
            old_text,
            item_id,
        )

    def _write_binding(self, units: list[MemoryUnit]) -> PipelineBinding | None:
        if self._pipeline is None:
            return None
        return self._pipeline.select_for_write(units)

    def _evolver_for_unit(self, unit: MemoryUnit) -> Evolver | None:
        binding = self._write_binding([unit])
        return binding.evolver if binding is not None else self._evolver

    def _index_for_unit(self, unit: MemoryUnit) -> IndexBuilder:
        binding = self._write_binding([unit])
        return binding.index_builder if binding is not None else self._index

    def _recall_binding(self, query: RetrievalQuery) -> PipelineBinding | None:
        if self._pipeline is None:
            return None
        return self._pipeline.select_for_recall(query)

    def _experience_domain(self) -> DomainStore | None:
        binding = self._mode_evolvers.get(EvolveMode.EXPERIENCE_CONSOLIDATE)
        if isinstance(binding, ModeEvolverBinding) and isinstance(
            binding.candidate_store, DomainStore
        ):
            return binding.candidate_store
        return None

    def _load_with_domain(self, scope: Scope, unit_id: str) -> tuple[MemoryUnit, DomainStore]:
        units = self._domain_store.get(scope, [unit_id])
        if units:
            return units[0], self._domain_store
        store = self._experience_domain()
        if store is not None and store is not self._domain_store:
            units = store.get(scope, [unit_id])
            if units and units[0].system_metadata.get("memory_type") in ISOLATED_MEMORY_TYPES:
                return units[0], store
        raise NotFoundError("memory_unit", unit_id)

    def _load(self, scope: Scope, unit_id: str) -> MemoryUnit:
        return self._load_with_domain(scope, unit_id)[0]

    def _list_units(self, scope: Scope) -> list[MemoryUnit]:
        # 经 DomainStore 列建索引记忆：文档模式走 shadow.list_units，非文档走 KV.list。
        # 版本链（SUPERSEDE/supersedes）只在建索引记忆间；原文 /messages/ 无版本链。
        return self._domain_store.list(scope, limit=1_000_000).items

    def _version_family(self, scope: Scope, unit_id: str) -> list[MemoryUnit]:
        _, store = self._load_with_domain(scope, unit_id)
        memory_types = sorted(ISOLATED_MEMORY_TYPES) if store is not self._domain_store else None
        units_by_id = {
            unit.id: unit
            for unit in store.list(scope, limit=1_000_000, memory_types=memory_types).items
        }
        if unit_id not in units_by_id:
            raise NotFoundError("memory_unit", unit_id)

        neighbors: dict[str, set[str]] = {uid: set() for uid in units_by_id}
        for unit in units_by_id.values():
            if unit.supersedes in units_by_id:
                neighbors[unit.id].add(unit.supersedes)
                neighbors[unit.supersedes].add(unit.id)

        seen: set[str] = set()
        pending = [unit_id]
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            pending.extend(neighbors[current] - seen)
        return [units_by_id[uid] for uid in seen]


# -- 注册到 EngineProducer（实现自注册，新增无需改 producer/build_kernel） -------- #


@EngineProducer.register("agent")
def _build(config):
    # 参考 InMemoryEngine._build 同构装配：index_builder 缺省经公共函数
    # resolve_index_builder_default（文档模式 → document 薄编排层）；classifier /
    # pipeline / job_factory 按命名空间具名实例可选注入。
    ib_default = resolve_index_builder_default(config)

    def _opt_classifier():
        ctx = config.ctx
        ns = ctx.namespaces.get(ClassifierProducer.TOP_NAME, {})
        if "default" not in ns:
            return None
        return ClassifierProducer.build_named("default", ctx)

    def _opt_pipeline():
        ctx = config.ctx
        ns = ctx.namespaces.get(PipelineProducer.TOP_NAME, {})
        if "default" not in ns:
            return None
        return PipelineProducer.build_named("default", ctx)

    # JobFactory 可选注入——config 声明了 job_factory 命名空间具名实例则注入，
    # None 时 evolve 报错（向后兼容——纯默认配置不走演进）。
    def _opt_job_factory():
        ctx = config.ctx
        ns = ctx.namespaces.get(JobFactoryProducer.TOP_NAME, {})
        if "default" not in ns:
            return None
        import jiuwen_memory.control.jobs_impl as _ji  # noqa: F401
        _ = _ji
        return JobFactoryProducer.build_named("default", ctx)

    manager = StoreManagerProducer.resolve(config)
    # 写入链校验先于检索依赖解析：非法 IndexBuilder 是装配错误，应最先失败。
    index_builder = require_full_write_chain(
        IndexBuilderProducer.dep(config, "index_builder", default=ib_default)
    )
    retriever = RetrieverProducer.dep(config, default="pipeline")
    retrieval_pipelines = build_retrieval_pipelines(config)
    if config.name == "default":
        # JobFactory 由 _opt_job_factory 按名称获取，不走匿名缺省。
        fallbacks = (
            ("ingestor", IngestorProducer.TOP_NAME, "simple"),
            ("index_builder", IndexBuilderProducer.TOP_NAME, ib_default),
            ("retriever", RetrieverProducer.TOP_NAME, "pipeline"),
            ("scheduler", SchedulerProducer.TOP_NAME, "in_process"),
            ("evolver", EvolverProducer.TOP_NAME, "orchestrating"),
            ("lifecycle", LifecycleProducer.TOP_NAME, "kv"),
        )
        bypassed = []
        for field, namespace, target in fallbacks:
            if config.params.get(field) is None and "default" in config.ctx.namespaces.get(
                namespace, {}
            ):
                bypassed.append(
                    f"engine.default.params.{field} bypasses {namespace}.default"
                    f" (anonymous {target})"
                )
        if bypassed:
            logger.warning("AgentEngine dependency fallback: %s", ", ".join(bypassed))
    return AgentEngine(
        IngestorProducer.dep(config, default="simple"),
        index_builder,
        retriever,
        manager.domain_store(resolve_name(config, "domain_store")),
        SchedulerProducer.dep(config, default="in_process"),
        EvolverProducer.dep(config, default="orchestrating"),
        LifecycleProducer.dep(config, default="kv"),
        kv=manager.kv(resolve_name(config, "kv_store")),
        retrieval_pipelines=retrieval_pipelines,
        mode_evolvers=build_mode_evolvers(config),
        classifier=_opt_classifier(),
        document_classification=DocumentClassification.from_config(config),
        pipeline=_opt_pipeline(),
        job_factory=_opt_job_factory(),
        audio_ingest=build_audio_ingest(config),
        executor=executor_from_config(config),
    )
