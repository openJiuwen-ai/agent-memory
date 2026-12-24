# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CloudEngine — 面向云侧部署的 profile-aware 读写编排实现。

CloudEngine 直接实现 :class:`control.engine.MemoryEngine`，不继承
``InMemoryEngine``，避免云侧 message_type 路由、安全 KV、scope 一致性校验与本地
最小实现产生隐式耦合。它只编排已装配的 Ingestor / construction / retrieval /
DomainStore / control 算子，不在 engine 内拼 prompt、选模型或执行鉴权。
"""

from __future__ import annotations

import asyncio
import copy
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from jiuwen_memory.common.errors import AgentMemoryError, NotFoundError, ValidationError
from jiuwen_memory.common.log import (
    get_logger,
    metadata_for_log,
    scope_for_log,
)
from jiuwen_memory.common.security.privacy.base import PrivacyProtection
from jiuwen_memory.common.trace import TraceLevel, trace_event, traced
from jiuwen_memory.common.type_def import (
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
from jiuwen_memory.config.document_flag import resolve_index_builder_default
from jiuwen_memory.construction import EvolveMode
from jiuwen_memory.construction.classifier import Classifier, ClassifierProducer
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
from jiuwen_memory.control.engine_impl.middle_support import parse_middle_interval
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
from jiuwen_memory.control.evolution.background import (
    BackgroundDependencies,
    start_hierarchy_derivation,
)
from jiuwen_memory.control.evolution.hierarchy_submission import (
    HierarchySubmissionDependencies,
    submit_hierarchy,
)
from jiuwen_memory.control.ingest_job import (
    begin_ingest_write,
    check_ingest_cancelled,
    record_ingest_units,
)
from jiuwen_memory.control.jobs import JobFactory, JobFactoryProducer, JobType
from jiuwen_memory.control.lifecycle import LifecycleManager, LifecycleProducer
from jiuwen_memory.control.pipeline import (
    MemoryPipeline,
    PipelineBinding,
    PipelineProducer,
    require_experience_profile,
    route_value_from_query,
    route_value_of,
)
from jiuwen_memory.control.policy import PolicyManager, PolicyProducer
from jiuwen_memory.control.scheduler import Scheduler, SchedulerProducer
from jiuwen_memory.control.types import (
    BackgroundJobAdmission,
    BackgroundJobStartResult,
    BatchWriteItem,
    BatchWriteOutcome,
    BatchWriteResult,
    Channel,
    DeleteMode,
    DeleteSelector,
    EvolveTaskOptions,
    MemoryConsolidationOperation,
    MemoryListResult,
    MemoryPatch,
    PermissionContext,
    SweepResult,
    UpdateMode,
    UpdateSelector,
)
from jiuwen_memory.control.write_orchestrator_impl.signals import WriteSignals
from jiuwen_memory.ingest.hierarchy_hints import ALLOWED_HINTS, enrich_snapshot_hints
from jiuwen_memory.ingest.ingestor import Ingestor, IngestorProducer
from jiuwen_memory.retrieval.retriever import Retriever, RetrieverProducer
from jiuwen_memory.retrieval.types import RetrievalQuery, RetrievalResult
from jiuwen_memory.storage.domain_store import DomainStore
from jiuwen_memory.storage.kv import KVStore
from jiuwen_memory.storage.store_manager import StoreManagerProducer, resolve_name
from jiuwen_memory.storage.types import IndexRemoveMode, IndexWriteMode

logger = get_logger(__name__)
_LIFECYCLE_OF_DELETE = {
    DeleteMode.FORGET: LifecycleState.FORGOTTEN,
    DeleteMode.ARCHIVE: LifecycleState.ARCHIVED,
    DeleteMode.DOWNWEIGHT: LifecycleState.ACTIVE,
}


@dataclass
class _IndexGroup:
    builder: IndexBuilder
    units: list[MemoryUnit]


def _now() -> datetime:
    return datetime.now(UTC)


def _apply_patch(old: MemoryUnit, patch: MemoryPatch) -> MemoryUnit:
    """把非 None 的 patch 字段叠加到旧单元的深拷贝上（公共实现见 update_support）。"""
    return apply_memory_patch(old, patch)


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


def _truthy(metadata: dict[str, MetadataValueType], key: str) -> bool:
    return str(metadata.get(key, "")).strip().lower() == "true"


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


class CloudEngine(GroupedWriteMixin, HumanViewEngineMixin, MemoryEngine):
    """云侧读写编排：以 message_type 选择构建/查询 profile。"""

    @property
    def audio_ingest(self):
        return self._audio_ingest


    supports_default_memory_consolidation = True

    @property
    def document_store(self) -> DomainStore:
        return self._domain_store

    @property
    def supports_exact_metadata_lookup(self) -> bool:
        """Whether list metadata equality reads committed truth without index lag."""
        return self._domain_store.supports_exact_metadata_lookup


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
        kv: KVStore | None = None,
        classifier: Classifier | None = None,
        pipeline: MemoryPipeline | None = None,
        message_type_key: str = "message_type",
        default_message_type: str = "chat",
        default_pipeline_name: str = "default",
        job_factory: JobFactory | None = None,
        policy: PolicyManager | None = None,
        retrieval_pipelines: dict[str, Retriever | RetrievalPipelineBinding] | None = None,
        mode_evolvers: dict[EvolveMode, Evolver | ModeEvolverBinding] | None = None,
        privacy: PrivacyProtection | None = None,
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
        self._classifier = classifier
        self._pipeline = pipeline
        self._message_type_key = message_type_key.strip()
        if not self._message_type_key:
            raise ValidationError("CloudEngine message_type_key must not be empty")
        self._default_message_type = default_message_type.strip()
        self._default_pipeline_name = default_pipeline_name.strip()
        self._job_factory = job_factory
        self._policy = policy
        self._privacy = privacy
        self._executor = executor
        self._signals = WriteSignals()

    def operator_type(self) -> ControlOperatorType:
        return ControlOperatorType.ENGINE

    @property
    def kv(self) -> KVStore:
        """真源 KV 端口（API 层 dreaming 编排读注册表用，见 MemoryEngine.kv）。"""
        if self._kv is None:
            raise RuntimeError("CloudEngine dreaming requires a KVStore")
        return self._kv

    @property
    def pipeline(self) -> MemoryPipeline | None:
        """流水线路由（API 层校验空间绑定 profile 用，见 MemoryEngine.pipeline）。"""
        return self._pipeline

    def candidate_scopes(self) -> list[Scope]:
        return self._domain_store.scopes()

    def health(self) -> None:
        self._retrieval_pipelines.health()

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
        """构造 RawPayload → ingest → 规整 metadata → 选组件（F10 决策 5 的 prepare 阶段）。"""
        if item.source is None:
            item = replace(item, source=Modality.TEXT)
        raw_meta = enrich_snapshot_hints(
            item.system_metadata, item.occurred_at,
            enabled=(
                self._policy is not None
                and str(self._policy.all().get("hierarchy.enabled", "false")).strip().lower()
                == "true"
            ),
        )
        if item.source == Modality.IMAGE:
            raw_meta.update(pipeline="image", infer=False, procedural=False, middle=False)
        if item.source == Modality.VIDEO:
            raw_meta.setdefault("infer", True)
            raw_meta.setdefault("pipeline", "video")

        procedural = _truthy(raw_meta, "procedural")
        infer = _truthy(raw_meta, "infer")
        middle = _truthy(raw_meta, "middle")  # 二级开关（仅在 infer=true 下生效）
        if middle and not infer and not procedural:
            raise ValueError(
                "metadata.middle=true requires infer=true (middle 是 infer 下的二级开关)"
            )
        # 不回落的取值（§2.1「experience 不回落」）在选 profile 之前核对：无 profile、
        # 或不经过对应 profile 的派生流程（infer 非 true / procedural / middle）即
        # 参数错误，不写入任何内容。
        self._require_profile(
            route_value_of(raw_meta, None, self._message_type_key),
            infer=infer,
            procedural=procedural,
            middle=middle,
        )

        middle_interval = raw_meta.pop("middle_interval", None)
        raw_meta.pop("middle", None)

        meta = self._normalized_metadata(raw_meta)
        payload, audio_binding, infer = self._ingest_payload(item, meta, infer)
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
        self._prepare_ingested_units(units, item.scope, meta, tags=item.tags)
        path = (
            WritePath.PROCEDURAL
            if procedural
            else WritePath.MIDDLE
            if middle
            else WritePath.INFER
            if infer
            else WritePath.DIRECT
        )
        trace_event(
            type(self).__name__,
            "ingest",
            {"units": len(units), "modality": item.source.value, "path": legacy_path_name(path)},
        )

        binding = audio_binding or self._write_binding(units)
        pipeline_name = binding.name if binding is not None else self._default_pipeline_name
        self._stamp_pipeline(units, pipeline_name)

        return PreparedWrite(
            item=item,
            units=units,
            path=path,
            evolver=binding.evolver if binding is not None else self._evolver,
            index_builder=binding.index_builder if binding is not None else self._index,
            classifier=(
                None if item.source == Modality.IMAGE or meta.get("collective_destination")
                else binding.classifier if binding is not None else self._classifier
            ),
            binding=binding,
            middle_interval=parse_middle_interval(middle_interval),
            pipeline_name=pipeline_name,
            extra={"meta": meta, "infer": infer, "procedural": procedural},
        )

    async def _execute_middle_item(self, prepared: PreparedWrite) -> list[MemoryUnit]:
        if not prepared.units:
            return []
        return await self._write_middle_path(
            prepared.units,
            prepared.units[0].scope,
            prepared.index_builder,
            prepared.evolver,
            prepared.pipeline_name,
            middle_interval=prepared.middle_interval,
        )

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

    # ---- 中期缓冲子路径 ----

    async def _write_middle_path(
        self,
        units: list[MemoryUnit],
        scope: Scope,
        index_builder: IndexBuilder,
        evolver: Evolver,
        pipeline_name: str,
        *,
        middle_interval: int | None,
    ) -> list[MemoryUnit]:
        """中期缓冲子路径：原文落 /memory/ + 建索引 + tier=WORKING + 提交定时 MiddleToLongJob。

        多 profile 适配：此处通过 ``get_job`` 的运行时覆盖入参 ``evolver=`` / ``index=``
        注入 binding 选的——保证 Job 内部 evolver/index 与原文落盘时一致（否则原文用
        chat_index 建索引但归档调 default_index.remove，索引不会被正确清理）。

        ``middle_interval`` 已在 write 入口经 :func:`parse_middle_interval` 校验；
        ``None`` 时由 Spec 装配期默认兜底。
        """
        if self._job_factory is None:
            raise RuntimeError(
                "middle path requires job_factory, please configure "
                "engine.default.job_factory"
            )
        if evolver is None:
            raise RuntimeError(
                "CloudEngine.write middle=true requires an Evolver (装配未注入 evolver)"
            )

        # 先构造 Job（纯内存操作）——通过 get_job 运行时覆盖入参注入 binding 的
        # evolver/index（保证归档时 index.remove 用对正确的 index）；
        # middle_interval=None 在此解析为 Spec 装配期默认值。
        job = self._job_factory.get_job(
            JobType.MIDDLE_TO_LONG,
            scope=scope,
            evolver=evolver,
            index=index_builder,
            interval=middle_interval,
        )
        # 落盘前校验可调度性（如 interval >= tick_interval）——失败时原文
        # 未写 Storage、未建索引，不留「报错但数据已残留」的窗口。
        self._scheduler.validate(job)

        for unit in units:
            unit.tier = MemoryTier.WORKING
            unit.system_metadata["middle"] = "true"
        begin_ingest_write()
        await asyncio.to_thread(index_builder.build, units)
        record_ingest_units(units)
        check_ingest_cancelled()

        await self._scheduler.submit(job, channel=Channel.BACKGROUND)
        middle_metadata = {
            "middle": units[0].system_metadata.get("middle", "") if units else "",
            "pipeline": pipeline_name,
            "middle_interval": middle_interval,
        }
        logger.info(
            "CloudEngine.write system_metadata=%s: %d originals buffered, scope=%s",
            metadata_for_log(middle_metadata),
            len(units),
            scope_for_log(scope),
        )
        return units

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
        return list(self._domain_store.get_for_recall(scope, unique_ids))

    def candidate_scopes_for_mode(self, mode: EvolveMode) -> list[Scope]:
        return mode_candidate_scopes(mode, self._mode_evolvers, self.candidate_scopes)

    def validate_evolve_mode(
        self, mode: EvolveMode, candidate: CandidateSource | dict | None = None,
    ) -> None:
        validate_mode_evolver_binding(mode, self._mode_evolvers, candidate)

    async def recall(self, scope: Scope, query: RetrievalQuery) -> RetrievalResult:
        routed_query = self.prepare_retrieval_query(self._normalized_query(query))
        binding = None
        if routed_query.pipeline is None:
            self._require_profile(
                route_value_from_query(routed_query, self._message_type_key)
            )
            binding = self._recall_binding(routed_query)
        return await self._recall_channels(scope, routed_query, binding)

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
        result = self._domain_store.list(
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
        extensions: dict[str, Any] | None = None,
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
        scopes = [selector.scope] if selector.scope is not None else self._domain_store.scopes()
        if not scopes:
            scopes = [Scope()]
        contexts: list[PermissionContext] = []
        for scope in scopes:
            for unit in self._list_units(scope):
                # 排除 SUPERSEDED 历史版本：FORGET/ARCHIVE 流转非法（SUPERSEDED→
                # ARCHIVED 禁止）；PURGE 物理删除仍需覆盖历史版本（S02/S03
                # 合规硬删，不得残留明文）。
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
            raise NotFoundError("memory_unit", unit_id)
        return max(candidates, key=_valid_sort_key)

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
        new = _apply_patch(old, patch)
        self._normalize_unit_metadata(new)
        binding = self._write_binding([new])
        new.system_metadata["pipeline"] = (
            binding.name if binding is not None else self._default_pipeline_name
        )
        return await prepare_schema_update(self._evolver_for_unit, old, new, patch)

    async def commit_update(self, plan: SourceUpdatePlan) -> MemoryUnit:
        return await commit_schema_update(
            self._evolver_for_unit, plan, index_for=self._index_for_unit
        )

    async def update(
        self, unit_id: str, scope: Scope, patch: MemoryPatch
    ) -> MemoryUnit:
        old = self._load(scope, unit_id)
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
        self._normalize_unit_metadata(new)
        new_binding = self._write_binding([new])
        new_pipeline = new_binding.name if new_binding is not None else self._default_pipeline_name
        new.system_metadata["pipeline"] = new_pipeline
        new_index = new_binding.index_builder if new_binding is not None else self._index

        if patch.mode == UpdateMode.OVERWRITE:
            new.id = old.id
            old_index = self._index_for_unit(old)
            if old_index is new_index:
                new_index.update([new])
            else:
                # 跨 pipeline 迁移：记忆本体就地更新（id 不变），检索索引从旧承载者换到
                # 新承载者。本体全程在位——不删不重建，中途失败也不会留下指向空本体的
                # 孤儿检索索引（而那种孤儿无法经 delete 清理：删除路径的扫描源正是正排）。
                # 注：unified 装配下 RETRIEVAL_ONLY/SOFT 调用都会退化为空操作——
                # 一体化后端的 pipeline 绑定本就不改变存储拓扑。
                new_index.update([new], mode=IndexWriteMode.FORWARD_ONLY)
                old_index.remove([old], mode=IndexRemoveMode.SOFT)
                new_index.build([new], mode=IndexWriteMode.RETRIEVAL_ONLY)
            update_metadata = {"pipeline": new_pipeline}
            logger.info(
                "CloudEngine.update overwrite: unit_id=%s scope=%s system_metadata=%s",
                new.id,
                scope_for_log(scope),
                metadata_for_log(update_metadata),
            )
            return new

        if patch.t_valid is None:
            new.temporal.t_valid = _now()
            new.system_metadata[SYSTEM_T_VALID_KEY] = "true"
        self._supersede_unit(scope, old, new, new_index, new_pipeline)
        return new

    def _supersede_unit(
        self,
        scope: Scope,
        old: MemoryUnit,
        new: MemoryUnit,
        new_index: IndexBuilder,
        new_pipeline: str,
    ) -> None:
        new.id = str(uuid.uuid4())
        new.supersedes = old.id
        new.lifecycle = LifecycleState.ACTIVE
        # 文档模式 supersede：old 经 shadow.get_units 读回，coords 是 TRANSIENT 键
        # （dumps 剥除），读回的 old.system_metadata 无 coords → deepcopy 的 new 也无 →
        # domain_store.add 内 _md_path._project_of 读 coords 落空 → md_filename 重算成
        # memory/MEMORY.md（丢失 project 维）。从 old 的 md_filename（落盘键，
        # 不剥除）反推 project 回写 new 的 coords，让新版落进与旧版同一文件（版本链
        # 同文件追加，文档记忆 F08 §5.2.1）。非文档模式无此问题（KV 不走 md 分流）。
        document_mode = self._domain_store.should_write_document()
        if document_mode:
            restore_coords_from_md_filename(new, old)
        # 新版先落地再废旧版：构建中途失败回滚新版；废旧真源失败仅在旧版未由本次
        # 更新废止时回滚新版；非文档模式二级索引刷新放在真源废旧成功之后，不误删新版。
        build_new_or_rollback(
            new_id=new.id,
            build_new=lambda: new_index.build([new]),
            rollback_new=lambda: new_index.remove([new]),
        )
        invalid_at = new.temporal.t_valid or _now()
        if document_mode:
            write_attempted = False

            def _finalize_doc_old() -> MemoryUnit:
                nonlocal write_attempted
                with doc_supersede_lock(self._domain_store, scope, old.id):
                    latest = self._load(scope, old.id)
                    ensure_unit_active_for_update(latest)
                    latest.lifecycle = LifecycleState.SUPERSEDED
                    latest.temporal.t_invalid = invalid_at
                    write_attempted = True
                    new_index.update([latest])
                    return latest

            old = finalize_supersede_or_rollback(
                new_unit=new,
                finalize_old=_finalize_doc_old,
                rollback_new=lambda: new_index.remove([new]),
                map_validation_error=False,
                should_rollback=lambda: (
                    True
                    if not write_attempted
                    else should_rollback_after_supersede_error(
                        self._load, scope, old.id, invalid_at
                    )
                ),
            )
        else:
            old = finalize_supersede_or_rollback(
                new_unit=new,
                finalize_old=lambda: self._lifecycle.supersede(scope, old.id, invalid_at),
                rollback_new=lambda: new_index.remove([new]),
                map_validation_error=True,
            )
            self._update_indexes([old])
        update_metadata = {"pipeline": new_pipeline}
        logger.info(
            "CloudEngine.update supersede: old_id=%s new_id=%s scope=%s "
            "system_metadata=%s",
            old.id,
            new.id,
            scope_for_log(scope),
            metadata_for_log(update_metadata),
        )


    async def delete(self, selector: DeleteSelector) -> list[str]:
        selector_is_empty = (
            not selector.unit_ids
            and not selector.tags
            and selector.before is None
            and selector.filters is None
        )
        if selector_is_empty:
            raise ValidationError("DeleteSelector requires unit_ids, tags, before, or filters")

        scopes = [selector.scope] if selector.scope is not None else self._domain_store.scopes()
        if not scopes:
            scopes = [Scope()]

        scanned: list[tuple[Scope, str, MemoryUnit]] = []
        for scope in scopes:
            for unit in self._list_units(scope):
                self._ensure_unit_scope(unit, scope)
                scanned.append((scope, unit.id, unit))

        matches = []
        for scope, key, unit in scanned:
            # PURGE 物理删除需覆盖 SUPERSEDED 历史版本（S02/S03 合规硬删）；
            # FORGET/ARCHIVE 因流转非法（SUPERSEDED→ARCHIVED 禁止）仍排除。
            if (
                unit.lifecycle == LifecycleState.SUPERSEDED
                and selector.mode is not DeleteMode.PURGE
            ):
                continue
            if matches_delete_selector(unit, selector):
                matches.append((scope, key, unit))
        affected = [unit.id for _, _, unit in matches]

        if not affected:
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
            # 物理删除：记忆本体与派生索引由各 pipeline 的 IndexBuilder 一并移除。
            self._remove_indexes(purged_units)
            return [unit.id for unit in purged_units]

        if selector.mode == DeleteMode.DOWNWEIGHT:
            update_units: list[MemoryUnit] = []
            for scope, _, unit in matches:
                _downweight_importance(unit)
                update_units.append(unit)
            self._update_indexes(update_units)
            return affected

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
            self._lifecycle.transition(
                matched_scope,
                unit_ids,
                _LIFECYCLE_OF_DELETE[selector.mode],
            )
        # 非破坏式：lifecycle 已把真源改为 ARCHIVED/FORGOTTEN 并保留，
        # 此处仅让检索索引退出检索。
        self._remove_indexes([unit for _, _, unit in matches], mode=IndexRemoveMode.SOFT)
        return affected

    async def sweep_expired(self) -> SweepResult:
        # C-03：lifecycle 只纯计算 transition；索引按各 pipeline 的 builder
        # 分组做 remove(SOFT)，成功后回写真源（共享编排语义见 sweep_support）。
        transitions = self._lifecycle.sweep()
        for transition in transitions:
            self._ensure_unit_scope(transition.unit, transition.scope)
        return run_sweep(
            transitions,
            self._lifecycle,
            lambda units: self._remove_indexes(units, mode=IndexRemoveMode.SOFT),
        )

    async def purge_space(self, org: str, space: str) -> list[str]:
        purged: list[str] = []
        for scope in [
            candidate
            for candidate in self._domain_store.scopes()
            if candidate.org == org and candidate.space == space
        ]:
            units = self._list_units(scope)
            if not units:
                continue
            purged.extend(
                await self.delete(
                    DeleteSelector(
                        unit_ids=[unit.id for unit in units],
                        scope=scope,
                        mode=DeleteMode.PURGE,
                    )
                )
            )
        return purged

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
        """提交 EvolveJob——一次性演进执行共用件（dreaming F13 D3，纯执行）。"""
        if self._job_factory is None:
            raise RuntimeError(
                "evolve requires job_factory, please configure "
                "engine.default.job_factory"
            )
        if self._evolver is None:
            raise RuntimeError(
                "CloudEngine.evolve requires an Evolver (装配未注入 evolver)"
            )
        # E-06：evolver 必传注入——Job 使用 Engine 装配的同一实例，Spec 不自行解析。
        # 纯执行（鉴权在 API 层）：candidate→resolver 翻译 + 一次性 EvolveJob 提交。
        # evolver_for_unit（mem2.0 §2.5.1 改动 1）：条目按 memory_type 分发到所属
        # profile 的 evolver（引擎现有的逐条选取方法），经验条目不再被对话记忆的
        # 整理规则处理。
        return await submit_evolve(
            scope=scope,
            mode=mode,
            channel=channel,
            candidate=candidate,
            kv=self._domain_store,
            scheduler=self._scheduler,
            job_factory=self._job_factory,
            evolver=self._evolver,
            mode_evolvers=self._mode_evolvers,
            retriever=self._retriever,
            buckets=buckets,
            denied_scopes=denied_scopes,
            consolidate_memory=consolidate_memory,
            evolver_for_unit=self._evolver_for_unit,
        )

    async def evolve_v2(self, scope: Scope, options: EvolveTaskOptions) -> str:
        """提交建树任务，沿用本 Engine 同源真源与构建器。"""
        return await submit_hierarchy(
            scope, options, HierarchySubmissionDependencies(
                self._policy, self._scheduler, self._job_factory, self._evolver, self._domain_store,
            ),
        )

    async def start_background_jobs(
        self, scope: Scope, policy: PolicyManager,
        *, admission: BackgroundJobAdmission | None = None,
    ) -> BackgroundJobStartResult:
        """将同源真源与 Evolver 注入后台任务，周期由 Scheduler 管理。"""
        return await start_hierarchy_derivation(scope, policy, BackgroundDependencies(
            self._job_factory, self._scheduler, self._evolver, self._domain_store,
        ), admission=admission)

    async def admin_get(self, key: str) -> str:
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

        Engine 层拆 project（:func:`project_from_context` 从 ``context.extensions``
        读 coords.project），显式传给 DomainStore（Context 不下沉存储层）。
        scope 从 ``context.scope`` 取（鉴权轴）。非文档模式 DomainStore 内部抛
        ``ValidationError``（Engine 信任 DomainStore 的文档模式判定，不重复检查）。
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

        project 从 ``context.extensions["coords"]["project"]`` 拆出（见
        :func:`project_from_context`），scope 从 ``context.scope`` 取。DomainStore
        内部完成写窗保护 + edit_content 原子替换 + 继承式 SUPERSEDE 同步 shadow。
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

    def _load(self, scope: Scope, unit_id: str) -> MemoryUnit:
        units = self._domain_store.get(scope, [unit_id])
        if not units:
            raise NotFoundError("memory_unit", unit_id)
        unit = units[0]
        self._ensure_unit_scope(unit, scope)
        return unit

    def _list_units(self, scope: Scope) -> list[MemoryUnit]:
        units = self._domain_store.list(scope, limit=1_000_000).items
        for unit in units:
            self._ensure_unit_scope(unit, scope)
        return units

    def _normalized_metadata(
        self, metadata: dict[str, MetadataValueType] | None
    ) -> dict[str, MetadataValueType]:
        meta = dict(metadata or {})
        message_type = (
            str(meta.get(self._message_type_key, "")).strip()
            or self._default_message_type
        )
        if message_type:
            meta[self._message_type_key] = message_type
        return meta

    def _normalize_unit_metadata(self, unit: MemoryUnit) -> None:
        meta = dict(unit.system_metadata)
        message_type = (
            str(meta.get(self._message_type_key, "")).strip()
            or self._default_message_type
        )
        if message_type:
            meta[self._message_type_key] = message_type
        unit.system_metadata = meta

    def _normalized_query(self, query: RetrievalQuery) -> RetrievalQuery:
        value = str(query.extensions.get(self._message_type_key, "")).strip()
        if value or not self._default_message_type:
            return query
        # 仅为路由默认值创建浅副本。extensions 允许承载调用方注入的运行时对象，
        # 例如 db_query_service / encryption_port；深拷贝会破坏对象身份或直接失败。
        routed = copy.copy(query)
        routed.extensions = {
            **query.extensions,
            self._message_type_key: self._default_message_type,
        }
        return routed

    def _prepare_ingested_units(
        self,
        units: list[MemoryUnit],
        scope: Scope,
        system_metadata: dict[str, MetadataValueType],
        *,
        tags: list[str] | None,
    ) -> None:
        for unit in units:
            self._ensure_unit_scope(unit, scope)
            # 已被 Ingestor 消费的叶提示不再回写为普通 metadata。
            consumed_hints = (
                ALLOWED_HINTS - unit.system_metadata.keys()
                if not unit.hierarchy.is_empty
                else frozenset()
            )
            unit.system_metadata.update(
                (key, value) for key, value in system_metadata.items()
                if key not in consumed_hints
            )
            unit.tags = list(tags or [])

    def _stamp_pipeline(self, units: list[MemoryUnit], pipeline_name: str) -> None:
        if not pipeline_name:
            return
        for unit in units:
            unit.system_metadata["pipeline"] = pipeline_name

    def _require_profile(
        self,
        value: str,
        *,
        infer: bool | None = None,
        procedural: bool = False,
        middle: bool = False,
    ) -> None:
        """不回落的 ``memory_type`` 取值（:data:`NO_FALLBACK_MEMORY_TYPES`）的准入核对。

        无对应 profile 即 ``ValidationError``：回落会把轨迹 JSON 当作一段对话抽取、写入
        用户自己的空间，而 ``add`` 仍返回成功（§2.1）。``write`` 侧另核对三个写入开关
        （``infer=None`` 表示检索侧，不核对）；这三种请求都不经过对应 profile 的派生流程：
        ``infer`` 不为真走直接写入、``procedural=true`` 转过程记忆分支、``middle=true``
        走工作记忆建索引。

        ``skill`` 在写入侧整体拒绝（§2.3「类型不能伪造」）：技能由技能归纳算子从多条
        复现的经验里产出（§2.5），不经写入接口——放行即贡献者可把自己的一条记忆写成
        技能注入其他用户。检索侧（``infer=None``）放行：技能条目按等值谓词可读，读
        权限沿用空间的现有规则。
        """
        require_experience_profile(
            self._pipeline, value, infer=infer, procedural=procedural, middle=middle,
        )

    def _write_binding(self, units: list[MemoryUnit]) -> PipelineBinding | None:
        if self._pipeline is None:
            return None
        return self._pipeline.select_for_write(units)

    def _evolver_for_unit(self, unit: MemoryUnit) -> Evolver | None:
        binding = self._write_binding([unit])
        return binding.evolver if binding is not None else self._evolver

    def _recall_binding(self, query: RetrievalQuery) -> PipelineBinding | None:
        if self._pipeline is None:
            return None
        return self._pipeline.select_for_recall(query)

    def _index_for_unit(self, unit: MemoryUnit) -> IndexBuilder:
        binding = self._write_binding([unit])
        return binding.index_builder if binding is not None else self._index

    def _group_by_index(self, units: list[MemoryUnit]) -> list[_IndexGroup]:
        groups: dict[int, _IndexGroup] = {}
        for unit in units:
            builder = self._index_for_unit(unit)
            marker = id(builder)
            if marker not in groups:
                groups[marker] = _IndexGroup(builder=builder, units=[])
            groups[marker].units.append(unit)
        return list(groups.values())

    def _remove_indexes(
        self, units: list[MemoryUnit], *, mode: IndexRemoveMode = IndexRemoveMode.HARD
    ) -> None:
        for group in self._group_by_index(units):
            group.builder.remove(group.units, mode=mode)

    def _update_indexes(self, units: list[MemoryUnit]) -> None:
        for group in self._group_by_index(units):
            group.builder.update(group.units)

    def _version_family(self, scope: Scope, unit_id: str) -> list[MemoryUnit]:
        units_by_id = {unit.id: unit for unit in self._list_units(scope)}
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

    def _ensure_unit_scope(self, unit: MemoryUnit, scope: Scope) -> None:
        if unit.scope != scope:
            raise ValidationError(
                f"memory unit {unit.id!r} scope mismatch: expected {scope!r}, got {unit.scope!r}"
            )


def _optional_classifier(config) -> Classifier | None:
    if ClassifierProducer.TOP_NAME in config.params:
        return ClassifierProducer.dep(config)
    ns = config.ctx.namespaces.get(ClassifierProducer.TOP_NAME, {})
    if "default" not in ns:
        return None
    return ClassifierProducer.build_named("default", config.ctx)


def _optional_pipeline(config) -> MemoryPipeline | None:
    if PipelineProducer.TOP_NAME in config.params:
        return PipelineProducer.dep(config)
    ns = config.ctx.namespaces.get(PipelineProducer.TOP_NAME, {})
    if "default" not in ns:
        return None
    return PipelineProducer.build_named("default", config.ctx)


def _optional_job_factory(config) -> JobFactory | None:
    """与 InMemoryEngine._opt_job_factory 一致——具名实例则注入，None 时
    evolve/middle 路径报错（向后兼容）。"""
    ctx = config.ctx
    ns = ctx.namespaces.get(JobFactoryProducer.TOP_NAME, {})
    if "default" not in ns:
        return None
    import jiuwen_memory.control.jobs_impl as _ji  # noqa: F401
    _ = _ji
    return JobFactoryProducer.build_named("default", ctx)


@EngineProducer.register("cloud")
def _build(config):
    # index_builder 缺省经公共函数 resolve_index_builder_default：文档模式 → document
    # 三处消费方（engine/evolver/job_factory）必须共用本函数，否则缺省判定分叉会让
    # 同一份装配拿到不一致的 IndexBuilder（见 config.document_flag docstring）。
    ib_default = resolve_index_builder_default(config)
    manager = StoreManagerProducer.resolve(config)
    retriever = RetrieverProducer.dep(config, default="pipeline")
    retrieval_pipelines = build_retrieval_pipelines(config)
    return CloudEngine(
        IngestorProducer.dep(config, default="simple"),
        require_full_write_chain(
            IndexBuilderProducer.dep(config, "index_builder", default=ib_default)
        ),
        retriever,
        manager.domain_store(resolve_name(config, "domain_store")),
        SchedulerProducer.dep(config, default="in_process"),
        EvolverProducer.dep(config, default="orchestrating"),
        LifecycleProducer.dep(config, default="kv"),
        kv=manager.kv(resolve_name(config, "kv_store")),
        retrieval_pipelines=retrieval_pipelines,
        mode_evolvers=build_mode_evolvers(config),
        classifier=_optional_classifier(config),
        pipeline=_optional_pipeline(config),
        message_type_key=str(config.get("message_type_key", "message_type")),
        default_message_type=str(config.get("default_message_type", "chat")),
        default_pipeline_name=str(config.get("default_pipeline_name", "default")),
        job_factory=_optional_job_factory(config),
        policy=PolicyProducer.build_named("default", config.ctx),
        audio_ingest=build_audio_ingest(config),
        executor=executor_from_config(config),
    )
