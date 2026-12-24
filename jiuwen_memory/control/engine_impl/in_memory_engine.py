# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""最小实现：:class:`~control.engine.MemoryEngine`（接口层各语义的编排中枢）。

串起 write→recall→get（及 update/delete/evolve），按架构 §14 Write 路径：
规约（Ingestor）→ 真源落盘（UnitStore）→ hot 索引（IndexBuilder）→ 提交
background 演进（Scheduler）。接入/构建/检索算子与真源 Store 由装配注入；
``admin_*`` 在本最小实现里不落引擎（由 API 层直达 PolicyManager）。
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from jiuwen_memory.common.errors import AgentMemoryError, NotFoundError, ValidationError
from jiuwen_memory.common.log import (
    get_logger,
    metadata_for_log,
    scope_for_log,
)
from jiuwen_memory.common.security.principal import AUTHOR_PRINCIPAL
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
from jiuwen_memory.config.document_flag import (
    WRITE_DOCUMENT_KEY,
    resolve_index_builder_default,
    should_write_document,
)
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
from jiuwen_memory.construction.message_role import message_role_of
from jiuwen_memory.construction.source_update import SourceUpdatePlan
from jiuwen_memory.control.audio_ingest import build_audio_ingest
from jiuwen_memory.control.base import ControlOperatorType
from jiuwen_memory.control.engine import EngineProducer, MemoryEngine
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
from jiuwen_memory.control.engine_impl.list_support import list_page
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
    ensure_unit_active_for_update,
    finalize_supersede_or_rollback,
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
    ingest_forget,
    record_ingest_units,
)
from jiuwen_memory.control.jobs import JobFactory, JobFactoryProducer, JobType
from jiuwen_memory.control.lifecycle import LifecycleManager, LifecycleProducer
from jiuwen_memory.control.pipeline import (
    MemoryPipeline,
    PipelineBinding,
    PipelineProducer,
    require_experience_profile,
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
from jiuwen_memory.ingest.hierarchy_hints import enrich_snapshot_hints
from jiuwen_memory.ingest.ingestor import Ingestor, IngestorProducer
from jiuwen_memory.retrieval.retriever import Retriever, RetrieverProducer
from jiuwen_memory.retrieval.types import RetrievalQuery, RetrievalResult
from jiuwen_memory.storage.domain_store import DomainStore
from jiuwen_memory.storage.kv import KVStore, list_units, load_units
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


def _ensure_local_scope(scope: Scope) -> None:
    if scope.space:
        raise ValidationError("InMemoryEngine only supports scope.space == ''")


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


class InMemoryEngine(GroupedWriteMixin, HumanViewEngineMixin, MemoryEngine):
    """编排接口层各语义；驱动接入/构建/检索算子与真源 Store 完成。"""

    @property
    def audio_ingest(self):
        return self._audio_ingest


    supports_default_memory_consolidation = True

    @property
    def supports_exact_metadata_lookup(self) -> bool:
        """Whether list metadata equality reads committed truth without index lag."""
        return True


    def configure_retention(self, guard) -> None:
        self._lifecycle.configure_retention(guard)
        if self._evolver is not None:
            self._evolver.configure_retention(guard)

    def __init__(
        self,
        ingestor: Ingestor,
        index_builder: IndexBuilder,
        retriever: Retriever,
        kv: KVStore,
        scheduler: Scheduler,
        evolver: Evolver,
        lifecycle: LifecycleManager,
        classifier: Classifier | None = None,
        pipeline: MemoryPipeline | None = None,
        job_factory: JobFactory | None = None,
        policy: PolicyManager | None = None,
        retrieval_pipelines: dict[str, Retriever | RetrievalPipelineBinding] | None = None,
        mode_evolvers: dict[EvolveMode, Evolver | ModeEvolverBinding] | None = None,
        privacy: PrivacyProtection | None = None,
        audio_ingest=None,
        executor=None,
        domain_store: DomainStore | None = None,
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
        self._kv = kv
        self._domain_store = domain_store
        self._scheduler = scheduler
        self._evolver = evolver
        self._lifecycle = lifecycle
        self._pipeline = pipeline
        # classifier 可选：infer=false（默认路径）时给原文打 tier+tags；
        # None 时跳过（原文 tier 保持 EPISODIC 默认，向后兼容）。
        self._classifier = classifier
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
        return self._kv

    @property
    def document_store(self) -> DomainStore | None:
        return self._domain_store

    @property
    def pipeline(self) -> MemoryPipeline | None:
        """流水线路由（API 层校验空间绑定 profile 用，见 MemoryEngine.pipeline）。"""
        return self._pipeline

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
        """构造 RawPayload → ingest → 打标记 → 选组件（F10 决策 5 的 prepare 阶段）。"""
        if item.source is None:
            item = replace(item, source=Modality.TEXT)
        _ensure_local_scope(item.scope)
        raw_meta = enrich_snapshot_hints(
            item.system_metadata, item.occurred_at,
            enabled=(
                self._policy is not None
                and str(self._policy.all().get("hierarchy.enabled", "false")).strip().lower()
                == "true"
            ),
        )

        def _is_true(key: str) -> bool:
            return str(raw_meta.get(key, "")).strip().lower() == "true"

        if item.source == Modality.IMAGE:
            raw_meta.update(pipeline="image", infer=False, procedural=False, middle=False)
        if item.source == Modality.VIDEO:
            raw_meta.setdefault("infer", True)
            raw_meta.setdefault("pipeline", "video")

        procedural = _is_true("procedural")
        infer = _is_true("infer")
        middle = _is_true("middle")  # 二级开关（仅在 infer=true 下生效）
        if middle and not infer and not procedural:
            raise ValueError(
                "metadata.middle=true requires infer=true (middle 是 infer 下的二级开关)"
            )
        require_experience_profile(
            self._pipeline, str(raw_meta.get("memory_type", "")).strip(),
            infer=infer, procedural=procedural, middle=middle,
        )

        middle_interval = raw_meta.pop("middle_interval", None)
        raw_meta.pop("middle", None)
        # meta 保留原生类型落库（与 CloudEngine 不同——后者走 _normalized_metadata str 化）。
        meta = raw_meta

        payload, audio_binding, infer = self._ingest_payload(item, meta, infer)
        # 三条路径共用：Ingestor 规约。
        check_ingest_cancelled()
        trace_event(type(self).__name__, "write_input", lambda: {
            "content": item.content, "modality": item.source.value,
        }, level=TraceLevel.DEBUG)
        units = self._ingestor.ingest([payload])
        check_ingest_cancelled()
        dialogue = (
            ingest_forget.get() is not None and bool(item.scope.user)
            and item.source == Modality.TEXT and not item.assets and not item.source_ref
            and not procedural and not middle and not meta.get("memory_type")
            and not meta.get("continuity_kind") and not meta.get("continuity_event")
            and not meta.get("pipeline")
            and len(units) == 1 and units[0].scope == item.scope
            and len(units[0].segments) == 1
            and units[0].system_metadata.get(AUTHOR_PRINCIPAL) == f"user:{item.scope.user}"
            and message_role_of(units[0]).casefold() in {"user", "assistant"}
        )
        # Explicit input time is a write contract, independent of Ingestor choice.
        if item.event_time is not None:
            for unit in units:
                unit.temporal.t_event = item.event_time
        for unit in units:
            unit.tags = list(item.tags or [])
            if middle:  # 中期缓冲标记——MiddleToLongJob 据此过滤候选
                unit.system_metadata["middle"] = "true"
            if "session_id" in meta:
                unit.system_metadata["session_id"] = meta["session_id"]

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
        return PreparedWrite(
            item=item,
            units=units,
            path=path,
            evolver=binding.evolver if binding is not None else self._evolver,
            index_builder=binding.index_builder if binding is not None else self._index,
            classifier=(None if item.source == Modality.IMAGE
                        else binding.classifier if binding is not None else self._classifier),
            binding=binding,
            middle_interval=parse_middle_interval(middle_interval),
            extra={"meta": meta, "infer": infer, "procedural": procedural, "dialogue": dialogue},
        )

    async def _execute_middle_item(self, prepared: PreparedWrite) -> list[MemoryUnit]:
        if not prepared.units:
            return []
        return await self._write_middle_path(
            prepared.units,
            prepared.units[0].scope,
            prepared.index_builder,
            prepared.evolver,
            prepared.middle_interval,
        )

    # ---- 中期缓冲子路径 ----

    async def _write_middle_path(
        self,
        units: list[MemoryUnit],
        scope: Scope,
        index_builder: IndexBuilder,
        evolver: Evolver,
        middle_interval: int | None,
    ) -> list[MemoryUnit]:
        """中期缓冲子路径：原文落 /memory/ + 建索引 + tier=WORKING + 提交定时 MiddleToLongJob。

        ``middle_interval`` 已在 write 入口经 :func:`parse_middle_interval` 校验；
        ``None`` 时由 Spec 装配期默认兜底，与 ``evolver=`` / ``index=`` 覆盖入参一致。
        """
        if self._job_factory is None:
            raise RuntimeError(
                "middle path requires job_factory, please configure "
                "engine.default.job_factory"
            )
        if evolver is None:
            raise RuntimeError(
                "Engine.write middle=true requires an Evolver (装配未注入 evolver)"
            )

        # 先构造 Job ——middle_interval=None 在此解析为 Spec 装配期
        # 默认值，validate 看到的是最终 interval。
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
            "middle_interval": middle_interval,
        }
        logger.info(
            "Engine.write system_metadata=%s: %d originals buffered, scope=%s",
            metadata_for_log(middle_metadata),
            len(units),
            scope_for_log(scope),
        )
        return units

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

    def candidate_scopes_for_mode(self, mode: EvolveMode) -> list[Scope]:
        return mode_candidate_scopes(mode, self._mode_evolvers, self.candidate_scopes)

    def validate_evolve_mode(
        self, mode: EvolveMode, candidate: CandidateSource | dict | None = None,
    ) -> None:
        validate_mode_evolver_binding(mode, self._mode_evolvers, candidate)

    async def recall(self, scope: Scope, query: RetrievalQuery) -> RetrievalResult:
        _ensure_local_scope(scope)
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
        _ensure_local_scope(scope)
        return list_page(
            self._kv,
            scope,
            offset=offset,
            limit=limit,
            memory_types=memory_types,
            extensions=extensions,
            filters=filters,
        )

    async def permission_context_for_unit(
        self, unit_id: str, scope: Scope
    ) -> PermissionContext:
        _ensure_local_scope(scope)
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
        if selector.scope is not None:
            _ensure_local_scope(selector.scope)
        scopes = (
            [selector.scope]
            if selector.scope is not None
            else [scope for scope in self._kv.scopes() if not scope.space]
        )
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
        if selector.scope is not None:
            _ensure_local_scope(selector.scope)
        scopes = (
            [selector.scope]
            if selector.scope is not None
            else [scope for scope in self._kv.scopes() if not scope.space]
        )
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
        _ensure_local_scope(scope)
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
                "Engine.get as_of miss: unit_id=%s scope=%s as_of=%s",
                unit_id,
                scope_for_log(scope),
                as_of,
            )
            raise NotFoundError("memory_unit", unit_id)
        selected = max(candidates, key=_valid_sort_key)
        logger.debug(
            "Engine.get as_of hit: unit_id=%s selected_id=%s scope=%s as_of=%s",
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
        _ensure_local_scope(scope)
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
        _ensure_local_scope(scope)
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
        if patch.mode == UpdateMode.OVERWRITE:
            new.id = old.id
            self._index.update([new])
            logger.info(
                "Engine.update overwrite: unit_id=%s scope=%s",
                new.id,
                scope_for_log(scope),
            )
        else:  # SUPERSEDE：新 id、记版本链，旧版标记 superseded
            new.id = str(uuid.uuid4())
            new.supersedes = old.id
            new.lifecycle = LifecycleState.ACTIVE
            if patch.t_valid is None:
                new.temporal.t_valid = _now()
                new.system_metadata[SYSTEM_T_VALID_KEY] = "true"
            # 新版先落地再废旧版：构建中途失败回滚新版；废旧真源失败回滚新版；
            # 二级索引刷新放在真源废旧成功之后，不误删唯一现行新版。
            build_new_or_rollback(
                new_id=new.id,
                build_new=lambda: self._index.build([new]),
                rollback_new=lambda: self._index.remove([new]),
            )
            old = finalize_supersede_or_rollback(
                new_unit=new,
                finalize_old=lambda: self._lifecycle.supersede(
                    scope, old.id, new.temporal.t_valid
                ),
                rollback_new=lambda: self._index.remove([new]),
                map_validation_error=True,
            )
            self._index.update([old])
            logger.info(
                "Engine.update supersede: old_id=%s new_id=%s scope=%s t_valid=%s",
                old.id,
                new.id,
                scope_for_log(scope),
                new.temporal.t_valid,
            )
        return new


    async def delete(self, selector: DeleteSelector) -> list[str]:
        selector_is_empty = (
            not selector.unit_ids
            and not selector.tags
            and selector.before is None
            and selector.filters is None
        )
        if selector_is_empty:
            logger.warning("Engine.delete rejected empty selector")
            raise ValidationError("DeleteSelector requires unit_ids, tags, before, or filters")

        if selector.scope is not None:
            _ensure_local_scope(selector.scope)
        scopes = (
            [selector.scope]
            if selector.scope is not None
            else [scope for scope in self._kv.scopes() if not scope.space]
        )
        if not scopes:
            scopes = [Scope()]
        scanned: list[tuple[Scope, str, MemoryUnit]] = []
        for scope in scopes:
            scanned.extend((scope, unit.id, unit) for unit in self._list_units(scope))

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
                "Engine.delete no matches: mode=%s scope=%s",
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
            self._index.remove(purged_units)
            logger.info(
                "Engine.delete purge: count=%d scope=%s",
                len(purged_units),
                scope_for_log(selector.scope),
            )
            return [unit.id for unit in purged_units]

        if selector.mode == DeleteMode.DOWNWEIGHT:
            update_index: list[MemoryUnit] = []
            for scope, _, unit in matches:
                _downweight_importance(unit)
                update_index.append(unit)
            self._index.update(update_index)
            logger.info(
                "Engine.delete downweight: count=%d scope=%s",
                len(affected),
                scope_for_log(selector.scope),
            )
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
        self._index.remove([unit for _, _, unit in matches], mode=IndexRemoveMode.SOFT)
        logger.info(
            "Engine.delete transition: mode=%s target=%s count=%d scope=%s",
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
        # 空间治理（create/delete_space）在 OFFLINE 装配下同样可用，而本引擎的
        # 写路径全部经 _ensure_local_scope 拒绝 space scope——引擎里不可能存在
        # 空间记忆，purge 天然是 no-op。此处不能再守卫：delete_space 的两步事务
        # 先置 DELETING 再 purge，守卫会让删除必败、空间永久卡在 DELETING。
        purged_units: list[MemoryUnit] = []
        for scope in [
            candidate
            for candidate in self._kv.scopes()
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
        _ensure_local_scope(scope)
        if self._job_factory is None:
            raise RuntimeError(
                "evolve requires job_factory, please configure "
                "engine.default.job_factory"
            )
        if self._evolver is None:
            raise RuntimeError(
                "Engine.evolve requires an Evolver (装配未注入 evolver)"
            )
        # E-06：evolver 必传注入——Job 使用 Engine 装配的同一实例，
        # 不允许 Spec 侧自行解析另一套（middle 路径的 index/evolver 同理）。
        # 纯执行（鉴权在 API 层）：candidate→resolver 翻译 + 一次性 EvolveJob 提交。
        # evolver_for_unit（mem2.0 §2.5.1 改动 1）与 CloudEngine 同款：条目按
        # memory_type 分发到所属 profile 的 evolver。
        return await submit_evolve(
            scope=scope,
            mode=mode,
            channel=channel,
            candidate=candidate,
            kv=self._kv,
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
        _ensure_local_scope(scope)
        return await submit_hierarchy(
            scope, options, HierarchySubmissionDependencies(
                self._policy, self._scheduler, self._job_factory, self._evolver, self._kv,
            ),
        )

    async def start_background_jobs(
        self, scope: Scope, policy: PolicyManager,
        *, admission: BackgroundJobAdmission | None = None,
    ) -> BackgroundJobStartResult:
        """将同源真源与 Evolver 注入后台任务，周期由 Scheduler 管理。"""
        _ensure_local_scope(scope)
        return await start_hierarchy_derivation(scope, policy, BackgroundDependencies(
            self._job_factory, self._scheduler, self._evolver, self._kv,
        ), admission=admission)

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
        """InMemoryEngine 不支持 md 文件接口（文档记忆 F08 已知遗留 5）。

        read_md_file / edit_md_file 仅文档模式可用（真源是 md + 影子索引）。
        InMemoryEngine 真源是 KV，无 md 文件——非文档模式无 md 文件语义。
        抛 ``ValidationError``（与 DomainStore 非文档模式拒绝同口径）。
        """
        raise ValidationError(
            "read_md_file requires document mode; InMemoryEngine has no md files"
        )

    async def edit_md_file(
        self,
        context: Context,
        md_filename: str,
        old_text: str,
        new_text: str,
    ) -> list[MemoryUnit]:
        """InMemoryEngine 不支持 md 文件接口（文档记忆 F08 已知遗留 5），抛 ``ValidationError``。"""
        raise ValidationError(
            "edit_md_file requires document mode; InMemoryEngine has no md files"
        )

    async def delete_md_file(
        self,
        context: Context,
        md_filename: str,
        old_text: str = "",
        item_id: str = "",
    ) -> list[str]:
        """InMemoryEngine 不支持 md 文件接口（文档记忆 F08 已知遗留 5），抛 ``ValidationError``。"""
        raise ValidationError(
            "delete_md_file requires document mode; InMemoryEngine has no md files"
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

    def _load(self, scope: Scope, unit_id: str) -> MemoryUnit:
        """从真源读字节并反序列化（产出结果的边界点）。"""
        units = load_units(self._kv, scope, [unit_id])
        if not units:
            raise NotFoundError("memory_unit", unit_id)
        return units[0]

    def _list_units(self, scope: Scope) -> list[MemoryUnit]:
        # 只列建索引记忆（/memory/ 前缀）。loads 对非 MemoryUnit 记录返回 None，自然过滤。
        # 版本链（SUPERSEDE/supersedes）只在建索引记忆间；原文 /messages/ 无版本链。
        units, _ = list_units(self._kv, scope, limit=1_000_000)
        return units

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


# -- 注册到 EngineProducer（实现自注册，新增无需改 producer/build_kernel） -------- #


@EngineProducer.register("in_memory")
def _build(config):
    # index_builder 缺省经公共函数 resolve_index_builder_default：文档模式 → document
    # 薄编排层（全委托 storage.add 文档分流，写真源 md + 影子索引，不碰 KV）；非文档
    # 模式随 vector_enabled 在 hybrid/fulltext 间择一。evolver / job_factory 共用同一
    # 函数，避免缺省判定分叉导致三处拿到不一致的 IndexBuilder。
    ib_default = resolve_index_builder_default(config)
    # classifier 可选：config 声明了 classifier 命名空间具名实例则注入，None 时跳过（向后兼容）。
    # infer=false 默认路径用它给原文打 tier+tags；infer=true 由 extractor 产出不经 classifier。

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
    # None 时 evolve/middle 路径报错（向后兼容——纯默认配置不走演进）。
    def _opt_job_factory():
        ctx = config.ctx
        ns = ctx.namespaces.get(JobFactoryProducer.TOP_NAME, {})
        if "default" not in ns:
            return None
        import jiuwen_memory.control.jobs_impl as _ji  # noqa: F401
        _ = _ji
        return JobFactoryProducer.build_named("default", ctx)

    retriever = RetrieverProducer.dep(config, default="pipeline")
    retrieval_pipelines = build_retrieval_pipelines(config)
    storage = StoreManagerProducer.resolve(config)
    kv_name = resolve_name(config, "kv_store")
    domain_store = (
        None if should_write_document(config.get(WRITE_DOCUMENT_KEY, False))
        else storage.domain_store_for_kv(kv_name)
    )
    return InMemoryEngine(
        IngestorProducer.dep(config, default="simple"),
        require_full_write_chain(
            IndexBuilderProducer.dep(config, "index_builder", default=ib_default)
        ),
        retriever,
        storage.kv(kv_name),
        SchedulerProducer.dep(config, default="in_process"),
        EvolverProducer.dep(config, default="orchestrating"),
        LifecycleProducer.dep(config, default="kv"),
        retrieval_pipelines=retrieval_pipelines,
        mode_evolvers=build_mode_evolvers(config),
        classifier=_opt_classifier(),
        pipeline=_opt_pipeline(),
        job_factory=_opt_job_factory(),
        policy=PolicyProducer.build_named("default", config.ctx),
        audio_ingest=build_audio_ingest(config),
        executor=executor_from_config(config),
        domain_store=domain_store,
    )
