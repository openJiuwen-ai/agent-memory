# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""三个 Engine 共用的写入编排：``prepare`` 与分组 ``execute``（F10 决策 5）。

单条 ``write`` 与批量 ``write_group`` 共用同一套执行代码，避免长期出现两份实现：

- ``_prepare(item)``：引擎各自实现。构造 ``RawPayload``、跑 Ingestor、做引擎特有的
  metadata 规整与标记，并选出本次的组件（evolver / index_builder / classifier）。
- ``execute_group(prepared, *, merge_extract)``：本模块的公共实现。按「路径 + 组件」
  切段，分别执行合并抽取 / 直写 / procedural / middle，并把结果分回各条目。

分组与并发由 ``WriteOrchestrator`` 负责；本模块只处理**同一调用内**的分段与失败隔离。
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any

from jiuwen_memory.common.errors import (
    AgentMemoryError,
    ConflictError,
    LLMServiceError,
    LLMTimeoutError,
    NotFoundError,
    UnsupportedCapabilityError,
    ValidationError,
    WriteIncompleteError,
)
from jiuwen_memory.common.ingest_cancellation import (
    IngestCancelled,
    check_ingest_cancelled,
    ingest_time_budget,
    new_ingest_deadline,
)
from jiuwen_memory.common.log import get_logger, metadata_for_log
from jiuwen_memory.common.security.principal import AUTHOR_PRINCIPAL
from jiuwen_memory.common.trace import TraceLevel, trace_event, traced
from jiuwen_memory.common.type_def import LifecycleState, MemoryUnit, Modality, RawPayload, Scope
from jiuwen_memory.construction import (
    EvolveMode,
    Evolver,
    EvolveResult,
    ExtractNotCommittedError,
    IndexBuilder,
    UnitCommitState,
    UnitCommitStatus,
)
from jiuwen_memory.construction.evolver import ForgetCapability
from jiuwen_memory.construction.index_builder import align_unit_receipts
from jiuwen_memory.construction.message_role import DialogueActions, InvalidDialogueAction
from jiuwen_memory.control.executor import finish_on_cancel
from jiuwen_memory.control.ingest_job import (
    DialogueForgetSelector,
    ForgetAccess,
    begin_ingest_write,
    capture_ingest_receipts,
    ingest_cancellation,
    ingest_forget,
    record_ingest_ids,
    record_ingest_units,
)
from jiuwen_memory.control.pipeline import PipelineBinding
from jiuwen_memory.control.types import BatchWriteItem, BatchWriteOutcome
from jiuwen_memory.control.write_orchestrator_impl.signals import (
    DegradeEvent,
    WriteSignals,
)
from jiuwen_memory.retrieval.types import RetrievalResult
from jiuwen_memory.storage.types import IndexRemoveMode

logger = get_logger(__name__)


def supports_grouped_build(builder) -> bool:
    """查询批量建索引能力；未提供该方法的替身/旧实现按不支持处理。"""
    fn = getattr(builder, "supports_grouped_build", None)
    return bool(fn()) if callable(fn) else False


def supports_grouped_extract(evolver) -> bool:
    """查询合并抽取能力；未提供该方法的替身/旧实现按不支持处理。"""
    fn = getattr(evolver, "supports_grouped_extract", None)
    return bool(fn()) if callable(fn) else False


def executor_from_config(config) -> object | None:
    """引擎装配期从 ``engine.params.executor`` 取执行器；未声明时退回 to_thread。

    执行器是具名共享实例（默认 ``executor.default``），三个引擎与 API 层拿同一份。
    """
    from jiuwen_memory.control.executor import BlockingExecutorProducer

    if config.params.get("executor") is None:
        return None
    return BlockingExecutorProducer.dep(config, "executor")


_LEGACY_PATH = {
    "procedural": "procedural",
    "middle": "middle",
    "infer": "infer",
    "direct": "raw",
}


def legacy_path_name(path: WritePath) -> str:
    """写入路径的对内名称；trace 沿用历史字符串（direct → raw），避免破坏已有观测。"""
    return _LEGACY_PATH.get(path.value, path.value)


class WritePath(str, Enum):
    """本条写入走哪条路径；分段与合并判定都以它为准。"""

    PROCEDURAL = "procedural"
    MIDDLE = "middle"
    INFER = "infer"
    DIRECT = "direct"


@dataclass
class PreparedWrite:
    """``_prepare`` 的产物：已 ingest 的 unit 与本次选出的组件。"""

    item: BatchWriteItem
    units: list[MemoryUnit]
    path: WritePath
    evolver: Evolver | None = None
    index_builder: IndexBuilder | None = None
    classifier: Any = None
    binding: PipelineBinding | None = None
    middle_interval: int | None = None
    pipeline_name: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


class GroupedWriteMixin:
    """给三个 Engine 提供 ``_execute_group`` / ``write_group`` 的公共实现。

    引擎需提供 ``self._executor``（``BlockingExecutor | None``）；为 ``None`` 时退回
    ``asyncio.to_thread``，保证旧装配与单测不依赖执行器也能工作。
    """

    async def _recall_channels(self, scope, query, binding):
        from jiuwen_memory.control.image_search import recall_images
        from jiuwen_memory.retrieval.image_results import bound_image_budget
        from jiuwen_memory.retrieval.types import DisclosureLevel

        adaptive = query.disclosure == DisclosureLevel.ADAPTIVE
        if query.top_k <= 0:
            raise ValidationError("top_k must be positive")
        if query.max_tokens is not None and query.max_tokens <= 0:
            raise ValidationError("max_tokens must be positive")

        port_method = getattr(type(self._index), "image_revision_port", None)
        port = port_method(self._index) if port_method else None
        mode = query.extensions.get("image_recall", "native")
        if mode not in {"native", "visual", "hybrid"}:
            raise ValidationError("invalid image recall mode")
        if mode != "native" or query.extensions.get("image_query_uri"):
            if port is None:
                raise ValidationError("image recall is not configured")
            if mode == "visual":
                images = await asyncio.to_thread(recall_images, port, self._ingestor, scope, query)
                return bound_image_budget(images, query.max_tokens, adaptive=adaptive)
            # Admit URI before native text models, preserving Scope trust boundaries.
            images_query = replace(query, max_tokens=(max(1, query.max_tokens // 2)
                                   if query.max_tokens is not None else None))
            images = await asyncio.to_thread(
                recall_images, port, self._ingestor, scope, images_query,
            )
            native = self._retrieval_pipelines.retrieve(scope, images_query, binding)
            from jiuwen_memory.retrieval.image_results import fuse_images

            return bound_image_budget(fuse_images(native, images, query.top_k), query.max_tokens,
                                      adaptive=adaptive)
        native_query = replace(query, max_tokens=(max(1, query.max_tokens // 2)
                               if port is not None and query.pipeline is None
                               and query.max_tokens is not None else query.max_tokens))
        native = self._retrieval_pipelines.retrieve(scope, native_query, binding)
        if port is None or query.pipeline is not None or native.__class__ is not RetrievalResult:
            return native
        combined = await self._with_image_recall(native, scope, native_query)
        return bound_image_budget(combined, query.max_tokens, adaptive=adaptive)

    async def _with_image_recall(self, native, scope, query):
        """Fuse the optional whole-image channel into the single query orchestration."""
        explicit = query.extensions.get("image_recall", "native") != "native"
        # Custom result subclasses keep their own recall contract.
        if not explicit and (query.pipeline is not None or native.__class__ is not RetrievalResult):
            return native
        if not explicit and not query.text.strip() and not query.extensions.get("image_query_uri"):
            return native
        port_method = getattr(type(self._index), "image_revision_port", None)
        builder = port_method(self._index) if port_method else None
        if builder is None:
            if any(key.startswith("image_") for key in query.extensions):
                raise ValidationError("image recall is not configured")
            return native
        from jiuwen_memory.control.image_search import recall_images
        from jiuwen_memory.retrieval.image_results import fuse_images

        try:
            images = await asyncio.to_thread(recall_images, builder, self._ingestor, scope, query)
        except AgentMemoryError as exc:
            if explicit:
                raise
            from jiuwen_memory.common.type_def import ChannelError, RecallChannel

            return replace(native, errors=[*native.errors, ChannelError(
                channel=RecallChannel.VECTOR, source="image",
                error_type=type(exc).__name__, message="Optional image recall unavailable",
            )])
        if query.extensions.get("image_recall") == "visual":
            return images
        if not images.items:
            return native
        return fuse_images(native, images, query.top_k)

    @property
    def image_projection(self):
        port_method = getattr(type(self._index), "image_revision_port", None)
        port = port_method(self._index) if port_method else None
        return port



    @property
    def write_signals(self) -> WriteSignals:
        """本引擎实例的降级计数（装配期可与编排器共享同一实例）。

        ``_signals`` 由各引擎在 ``__init__`` 中初始化，本属性只读——避免在
        ``__init__`` 之外引入实例属性。
        """
        return self._signals

    # -- 执行器适配 ---------------------------------------------------------- #

    async def _run_blocking(self, lane, fn, *args, **kwargs):
        """把同步调用交给执行器对应通道；未装配执行器时退回默认线程池。"""
        if getattr(self, "_executor", None) is None:
            return await asyncio.to_thread(fn, *args, **kwargs)
        return await self._executor.run(lane, fn, *args, **kwargs)

    # -- 分段 ---------------------------------------------------------------- #

    @staticmethod
    def _segment_key(prepared: PreparedWrite) -> tuple:
        return (
            prepared.path,
            id(prepared.binding),
            id(prepared.evolver),
            id(prepared.index_builder),
            id(prepared.classifier),
        )

    @classmethod
    def _segments(cls, prepared: list[PreparedWrite]) -> list[list[PreparedWrite]]:
        segments: list[list[PreparedWrite]] = []
        for entry in prepared:
            if segments and cls._segment_key(segments[-1][0]) == cls._segment_key(entry):
                segments[-1].append(entry)
            else:
                segments.append([entry])
        return segments

    # -- 入口 ---------------------------------------------------------------- #

    @staticmethod
    def _concurrent_document_binding(binding: PipelineBinding | None) -> bool:
        if binding is None or binding.name != "document_fact":
            return False
        supports = getattr(binding.evolver, "supports_concurrent_document_extract", None)
        return callable(supports) and supports() is True

    def supports_concurrent_document_write(self, items: list[BatchWriteItem]) -> bool:
        if getattr(self.write_group, "__func__", None) is not GroupedWriteMixin.write_group:
            # 重写 write_group 的旧引擎只接受基础端口的参数。
            return False
        return all(
            (item.system_metadata or {}).get("pipeline") == "document_fact"
            and self._concurrent_document_binding(self._binding_for_item(item)) for item in items
        )

    def _can_split_prepared(self, entry: PreparedWrite) -> bool:
        # Ingest 后才确定实际路由。特殊单元须走原 Evolver 入口及其过滤语义。
        return (
            entry.path is WritePath.INFER and self._concurrent_document_binding(entry.binding)
            and bool(entry.units) and all(
                not unit.system_metadata.get("continuity_event")
                and not unit.system_metadata.get("continuity_kind")
                and not unit.system_metadata.get("collective_destination")
                and str(unit.system_metadata.get("procedural", "")).strip().lower() != "true"
                for unit in entry.units
            )
        )

    @traced("write", level=TraceLevel.SIMPLE)
    async def write_group(
        self, items: list[BatchWriteItem], *, merge_extract: bool, guard=None,
    ) -> list[BatchWriteOutcome]:
        """批量写入：逐条 prepare，再按路径分段执行。结果与 ``items`` 逐条对齐。

        prepare 的异常按条隔离：一条 ingest 失败不能带走整批（``continue_on_error=True``
        时后续条目必须继续写）。prepare 在工作线程执行——Ingestor 可以是同步阻塞实现。
        """
        outcomes = [
            BatchWriteOutcome(index=index, item=item) for index, item in enumerate(items)
        ]
        async with AsyncExitStack() as locks:
            owns_lock = guard is not None
            if owns_lock:
                await locks.enter_async_context(guard())
            prepared, positions = await finish_on_cancel(
                self._prepare_items(items, outcomes), shield=owns_lock,
            )
            if owns_lock and all(self._can_split_prepared(entry) for entry in prepared):
                await locks.aclose()
            else:
                guard = None
            group_outcomes = await finish_on_cancel(
                self._execute_group(prepared, merge_extract=merge_extract, guard=guard),
                shield=owns_lock and guard is None,
            )
        for position, outcome in zip(positions, group_outcomes):
            outcome.index = position
            outcomes[position] = outcome
        return outcomes

    async def _prepare_items(self, items, outcomes):
        prepared: list[PreparedWrite] = []
        positions: list[int] = []
        for index, item in enumerate(items):
            try:
                prepared.append(await self._prepare_async(item))
            except Exception as exc:  # noqa: BLE001 —— 单条失败不扩散到整批
                _raise_if_cancelled(exc)
                _set_failure(outcomes[index], exc)
                continue
            positions.append(index)
        return prepared, positions

    def _supports_grouped_write(self, items: list[BatchWriteItem]) -> bool:
        return self._grouped_write_blocker(items) is None

    def _grouped_write_blocker(self, items: list[BatchWriteItem]) -> str | None:
        """判断整批能否走分组编排：只拦「组件解析不出」这种引擎级降级。

        构建器不支持批量建索引，只影响直写段的落盘方式——段内逐条 build，组间并发照旧；
        Evolver 不支持合并抽取，只影响 infer 段的抽取方式——段内逐条抽取。两者都由
        ``_execute_group`` 按段降级并记信号，不应把整批推到逐条执行（那会让文档栈等
        只做逐条 build 的装配失去组间并发与合并抽取）。
        """
        if not items:
            return DegradeEvent.ENGINE_DEGRADED.value
        for item in items:
            binding = self._binding_for_item(item)
            if getattr(self, "_pipeline", None) is not None and binding is None:
                return DegradeEvent.ENGINE_DEGRADED.value
        return None

    def _binding_for_item(self, item: BatchWriteItem) -> PipelineBinding | None:
        pipeline = getattr(self, "_pipeline", None)
        if pipeline is None:
            return None
        explicit_fn = getattr(pipeline, "explicit_write_binding", None)
        explicit = explicit_fn(item.system_metadata or {}) if callable(explicit_fn) else None
        if explicit is not None:
            return explicit
        default = getattr(pipeline, "default_write_binding", None)
        return default() if callable(default) else None

    def _ingest_payload(
        self, item: BatchWriteItem, meta: dict, infer: bool,
    ) -> tuple[RawPayload, PipelineBinding | None, bool]:
        """Build a reference-only media payload. Admission stays in Ingest."""
        if item.source == Modality.IMAGE:
            meta.update(pipeline="image", infer=False)
        audio_binding = None
        audio_input = None
        if item.source == Modality.AUDIO:
            from jiuwen_memory.control.audio_ingest import audio_payload_metadata

            item.source_ref = item.source_ref or item.content
            meta.update(pipeline="audio", infer=True)
            infer = True
            audio_binding = self.audio_write_binding()

            def audio_input():
                return audio_payload_metadata(self, item, meta)[2]

        is_media = item.source in {Modality.VIDEO, Modality.IMAGE, Modality.AUDIO}
        payload_id = str(meta.get("payload_id", "")).strip() if is_media else ""
        payload = RawPayload(
            audio_input=audio_input,
            id=payload_id or str(uuid.uuid4()),
            scope=item.scope,
            modality=item.source,
            data=b"" if is_media else item.content.encode("utf-8"),
            uri=item.content if is_media else "",
            assets=list(item.assets or []),
            system_metadata=meta,
            user_metadata=dict(item.user_metadata or {}),
            occurred_at=item.occurred_at,
            event_time=item.event_time,
            source_ref=item.source_ref,
        )
        return payload, audio_binding, infer

    async def _prepare_async(self, item: BatchWriteItem) -> PreparedWrite:
        """在 IO 泳道执行同步 prepare（ingest / watermark / payload 规约）。"""
        if item.source == Modality.AUDIO and self.audio_ingest is not None:
            deadline = new_ingest_deadline(self.audio_ingest.timeout_seconds)
            with ingest_time_budget(deadline):
                prepared = await self._run_blocking(_io_lane(), self._prepare, item)
                check_ingest_cancelled()
            prepared.extra["audio_deadline"] = deadline
            return prepared
        return await self._run_blocking(_io_lane(), self._prepare, item)

    async def _execute_group(
        self, prepared: list[PreparedWrite], *, merge_extract: bool, guard=None,
    ) -> list[BatchWriteOutcome]:
        outcomes = [
            BatchWriteOutcome(index=index, item=entry.item)
            for index, entry in enumerate(prepared)
        ]
        for segment in self._segments(prepared):
            indices = [prepared.index(entry) for entry in segment]
            try:
                path = segment[0].path
                if path is WritePath.DIRECT:
                    await self._execute_direct(segment, outcomes, indices)
                elif path is WritePath.MIDDLE:
                    await self._execute_middle(segment, outcomes, indices)
                else:
                    wants_merge = merge_extract and path is WritePath.INFER
                    merge = wants_merge and all(
                        entry.evolver is not None
                        and supports_grouped_extract(entry.evolver)
                        for entry in segment
                    )
                    if wants_merge and not merge and len(segment) > 1:
                        self.write_signals.record(
                            DegradeEvent.EXTRACT_UNSUPPORTED,
                            scope=_segment_scope(segment),
                            batch_size=len(segment),
                            reason="evolver.supports_grouped_extract() is False",
                        )
                    await self._execute_extract(
                        segment, outcomes, indices, merge=merge, guard=guard,
                    )
            except Exception as exc:  # noqa: BLE001 —— 失败按段归集，不中断其他段
                _raise_if_cancelled(exc)
                self._fail_segment(segment, outcomes, indices, exc)
            finally:
                trace_event(
                    type(self).__name__,
                    "result",
                    {
                        "path": legacy_path_name(segment[0].path),
                        "originals": sum(len(entry.units) for entry in segment),
                        "returned": sum(len(outcomes[index].units) for index in indices),
                    },
                    level=TraceLevel.SIMPLE,
                )
        return outcomes

    @staticmethod
    def _fail_segment(
        segment: list[PreparedWrite],
        outcomes: list[BatchWriteOutcome],
        indices: list[int],
        exc: Exception,
    ) -> None:
        if not isinstance(exc, AgentMemoryError):
            logger.exception("grouped write failed for %d items", len(segment))
        for index in indices:
            _set_failure(outcomes[index], exc)

    # -- 各路径 -------------------------------------------------------------- #

    async def _evolve_units(self, segment: list[PreparedWrite], units, *, grouped, guard):
        deadline = getattr(segment[0], "extra", {}).get("audio_deadline")
        with ingest_time_budget(deadline):
            if deadline is not None:
                check_ingest_cancelled()
            evolver = segment[0].evolver

            async def commit(fn, *args):
                # 合并提取含候选生成和落盘两段，在 Evolver 的真实写入边界记账。
                try:
                    with capture_ingest_receipts(grouped=grouped) as created_locally:
                        result = await self._run_blocking(_llm_lane(), fn, *args)
                    extracted = _record_extract_result(
                        segment, result.result if grouped else result, created_locally,
                    )
                except ExtractNotCommittedError:
                    raise
                except Exception as exc:  # 提交入口已执行，无法确认整批的落盘状态。
                    if isinstance(exc, IngestCancelled) and exc.before_memory_commit:
                        raise
                    if grouped:
                        state = ingest_cancellation.get()
                        if state is not None:
                            # 插件可能没有调用提交钩子。此时只标风险，不重新检查取消或覆盖原异常。
                            state.write_started = True
                        self.write_signals.record(
                            DegradeEvent.UNKNOWN_NO_REPLAY, scope=_segment_scope(segment),
                            batch_size=len(segment), reason=type(exc).__name__,
                        )
                    raise
                if deadline is not None:
                    check_ingest_cancelled()
                return result if grouped else extracted

            if guard is None:
                if grouped:
                    return await commit(evolver.evolve_grouped, units)
                return await commit(evolver.evolve, units, EvolveMode.EXTRACT)

            async def run_stage(fn, *args, committing=False):
                # 只等待已提交给线程的工作；等锁期间可取消。已落盘的 ID 随提交一起记账。
                work = (commit(fn, *args) if committing
                        else self._run_blocking(_llm_lane(), fn, *args))
                return await finish_on_cancel(work)

            return await evolver.evolve_document_facts(
                units, grouped=grouped, run=run_stage, guard=guard,
            )

    async def _execute_extract(
        self,
        segment: list[PreparedWrite],
        outcomes: list[BatchWriteOutcome],
        indices: list[int],
        *,
        merge: bool,
        guard=None,
    ) -> None:
        units = [unit for entry in segment for unit in entry.units]
        # Audio owns per-analysis receipts and coverage. Preserve each input's partial
        # result instead of flattening it into a merged extraction receipt.
        if any(entry.item.source == Modality.AUDIO for entry in segment):
            merge = False
        if merge:
            try:
                if await self._execute_dialogue(segment, outcomes, indices, merged=True):
                    return
                grouped = await self._evolve_units(segment, units, grouped=True, guard=guard)
            except ExtractNotCommittedError as exc:
                cause = exc.__cause__
                if len(segment) == 1 and (
                    isinstance(cause, (LLMTimeoutError, LLMServiceError))
                    or segment[0].item.source == Modality.AUDIO
                ):
                    _set_failure(outcomes[indices[0]], cause)
                    return
                self.write_signals.record(
                    DegradeEvent.MERGE_FALLBACK,
                    scope=_segment_scope(segment),
                    batch_size=len(segment),
                    reason=type(exc).__name__,
                )
                await self._execute_extract_per_item(segment, outcomes, indices, guard=guard)
                return
            _distribute(segment, indices, outcomes, units, grouped, self.write_signals)
            self._trace_segment(segment, grouped.result, merged=True)
            return
        await self._execute_extract_per_item(segment, outcomes, indices, guard=guard)

    async def _execute_extract_per_item(
        self,
        segment: list[PreparedWrite],
        outcomes: list[BatchWriteOutcome],
        indices: list[int],
        *,
        guard=None,
    ) -> None:
        loader = getattr(self, "_load", None)
        for index, entry in zip(indices, segment):
            if entry.evolver is None:
                raise RuntimeError(f"{type(self).__name__} requires an Evolver for extract")
            try:
                if await self._execute_dialogue([entry], outcomes, [index], merged=False):
                    continue
                begin_ingest_write()
                result = await self._evolve_units(
                    [entry], entry.units, grouped=False, guard=guard,
                )
                derived = list(result.created_units)
                if not derived and loader is not None and entry.units:
                    derived = [
                        loader(entry.units[0].scope, unit_id) for unit_id in result.created_ids
                    ]
                outcomes[index].units = [unit for unit in derived if unit is not None]
                if entry.item.source == Modality.AUDIO:
                    from jiuwen_memory.common.type_def.audio_evidence import (
                        analysis_key,
                        ledger_key,
                    )
                    evidence = self.audio_ingest.evidence
                    ledger = evidence.get(
                        entry.item.scope, ledger_key(entry.item.system_metadata["payload_id"])
                    )
                    analysis = evidence.get(
                        entry.item.scope, analysis_key(ledger["asset_id"], ledger["analysis_id"])
                    )
                    if analysis["analysis_state"] == "partial":
                        from jiuwen_memory.common.errors import BackendError

                        raise BackendError(
                            "audio coverage is partial; reconcile committed memory IDs"
                        )
                self._trace_segment([entry], result, merged=False)
            except Exception as exc:  # noqa: BLE001 —— 逐条隔离，不影响同批其他条目
                _raise_if_cancelled(exc)
                _set_failure(outcomes[index], exc)

    async def _execute_dialogue(
        self, segment: list[PreparedWrite], outcomes: list[BatchWriteOutcome],
        indices: list[int], *, merged: bool,
    ) -> bool:
        """先合批抽取或分类一次，再按遗忘指令切分提交。无动作时整段只提交一次。"""
        eligible = {e.units[0].id: e.units[0] for e in segment if e.extra.get("dialogue")}
        access_for = ingest_forget.get()
        evolver = segment[0].evolver
        if not eligible or access_for is None or evolver is None:
            return False
        declare = getattr(evolver, "forget_capability", None)
        capability = declare() if callable(declare) else None
        if capability is None:
            return False
        if not isinstance(capability, ForgetCapability):
            raise UnsupportedCapabilityError("dialogue_forget", "contract", type(evolver).__name__)
        units = [u for entry in segment for u in entry.units]
        dialogue = DialogueActions(eligible)
        direct = segment[0].path is WritePath.DIRECT
        if direct:
            classifier = segment[0].classifier
            supports = getattr(classifier, "supports_dialogue", None)
            if not callable(supports) or not supports():
                return False
            await self._run_blocking(_llm_lane(), classifier.classify_dialogue, units, dialogue)
        else:
            try:
                commit = await self._run_blocking(
                    _llm_lane(), evolver.prepare_dialogue, units, dialogue,
                )
            except (IngestCancelled, InvalidDialogueAction):
                raise
            except Exception as exc:
                if merged:
                    raise ExtractNotCommittedError("dialogue extraction failed") from exc
                raise
            if commit is None:
                return False

        async def flush(entries: list[PreparedWrite], positions: list[int]) -> None:
            if not entries:
                return
            try:
                if direct:
                    await self._build_direct(entries, outcomes, positions)
                    return
                begin_ingest_write()
                active = [u for entry in entries for u in entry.units]
                with capture_ingest_receipts() as created_locally:
                    grouped = await self._run_blocking(_llm_lane(), commit, active)
                _record_extract_result(entries, grouped.result, created_locally)
                _distribute(entries, positions, outcomes, active, grouped, self.write_signals)
                self._trace_segment(entries, grouped.result, merged=merged)
            except Exception as exc:
                _raise_if_cancelled(exc)
                if merged and not isinstance(exc, ExtractNotCommittedError):
                    self.write_signals.record(
                        DegradeEvent.UNKNOWN_NO_REPLAY, scope=_segment_scope(entries),
                        batch_size=len(entries), reason=type(exc).__name__,
                    )
                self._fail_segment(entries, outcomes, positions, exc)

        pending, positions = [], []
        for entry, index in zip(segment, indices):
            if entry.extra.get("dialogue"):
                source = entry.units[0]
                if source.id in dialogue.failures:
                    _set_failure(outcomes[index], dialogue.failures[source.id])
                    continue
                if source.id in dialogue.subjects:
                    await flush(pending, positions)
                    pending, positions = [], []
                    try:
                        await self._apply_forget(
                            source, dialogue.subjects[source.id], capability,
                            access_for(source.scope),
                        )
                    except Exception as exc:
                        _raise_if_cancelled(exc)
                        _set_failure(outcomes[index], exc)
                    continue
                if source.id in dialogue.acknowledgements:
                    remainder = dialogue.remainder(source)
                    if not remainder:
                        continue
                    source.segments = [replace(source.segments[0], content=remainder)]
            pending.append(entry)
            positions.append(index)
        await flush(pending, positions)
        return True

    async def _apply_forget(
        self, request: MemoryUnit, subject: str, capability: ForgetCapability, access: ForgetAccess,
    ) -> None:
        # 授权读删是同步 API，不能在它们自身依赖的执行器泳道中阻塞。
        scope = request.scope
        # 先补偿已生效的删除，避免重试时没有 ACTIVE 候选就提前返回。
        await self._run_blocking(_io_lane(), capability.recover_forget_context, scope)
        candidates = await asyncio.to_thread(_forget_candidates, access, scope, subject)
        if not candidates:
            return
        selected = await self._run_blocking(
            _llm_lane(), capability.resolve_forget, request, candidates,
        )
        if not selected:
            return
        by_id = {u.id: u for u in candidates}
        if not set(selected).issubset(by_id):
            raise ValidationError("Unexpected forget target")
        for unit_id in selected:
            try:
                current = await asyncio.to_thread(access.get, unit_id)
            except NotFoundError as exc:
                raise ConflictError(
                    "memory_unit", unit_id, message="Forget target removed",
                ) from exc
            if (not _eligible_forget_target(current, scope)
                    or current.content != by_id[unit_id].content):
                raise ConflictError("memory_unit", unit_id, message="Forget target changed")
        begin_ingest_write()

        targets = [by_id[uid] for uid in selected]
        selector = DialogueForgetSelector.for_targets(scope, targets)

        def prepare() -> None:
            capability.stage_forget_context(targets)

        affected = await asyncio.to_thread(access.delete, selector, prepare)
        if affected:
            await self._run_blocking(
                _io_lane(), capability.forget_context, [by_id[i] for i in affected if i in by_id],
            )
        if set(affected) != set(selected):
            raise ConflictError(message="Forget targets changed during execution")

    def supports_atomic_forget(self) -> bool:
        store = self.document_store
        if store is not None and store.should_write_document():
            return False
        return self._lifecycle.supports_atomic_forget(self.kv)

    async def forget_if_unchanged(self, selector: DialogueForgetSelector) -> list[str]:
        """先原子更新全部真源，成功后才退出派生索引。"""
        if not self.supports_atomic_forget() or selector.scope is None:
            raise UnsupportedCapabilityError("dialogue_forget", "atomic_batch", "backend")
        snapshots = {uid: selector.snapshots[uid] for uid in selector.unit_ids}
        units = self._lifecycle.forget_if_unchanged(selector.scope, snapshots)
        for unit in units:
            self._index_for_unit(unit).remove([unit], mode=IndexRemoveMode.SOFT)
        return [unit.id for unit in units]

    async def _execute_direct(
        self,
        segment: list[PreparedWrite],
        outcomes: list[BatchWriteOutcome],
        indices: list[int],
    ) -> None:
        units = [unit for entry in segment for unit in entry.units]
        if await self._execute_dialogue(segment, outcomes, indices, merged=False):
            return
        classifier = segment[0].classifier
        if classifier is not None:
            await self._run_blocking(_llm_lane(), classifier.classify, units)
        await self._build_direct(segment, outcomes, indices)

    async def _build_direct(
        self, segment: list[PreparedWrite], outcomes: list[BatchWriteOutcome], indices: list[int],
    ) -> None:
        units = [unit for entry in segment for unit in entry.units]
        index_builder = segment[0].index_builder
        owns_boundary = getattr(type(index_builder), "owns_commit_boundary", None)
        if owns_boundary is None or not owns_boundary(index_builder, units):
            begin_ingest_write()
        if (
            index_builder is not None
            and not supports_grouped_build(index_builder)
            and len(segment) > 1
        ):
            self.write_signals.record(
                DegradeEvent.BUILD_UNSUPPORTED,
                scope=_segment_scope(segment),
                batch_size=len(segment),
                reason="index_builder.supports_grouped_build() is False",
            )
        if index_builder is not None and supports_grouped_build(index_builder):
            try:
                statuses = await self._run_blocking(
                    _io_lane(), index_builder.build_grouped, units
                )
            except Exception as exc:  # noqa: BLE001 —— 写入可能已发生，拿不到回执即未知
                _raise_if_cancelled(exc)
                # builder 已经进入写入才抛错：无法确认哪些 unit 落盘，必须按「提交状态
                # 未知」返回，要求调用方先核对再重试；不能当成普通失败，否则重试会重复写入。
                logger.warning(
                    "build_grouped raised without per-unit receipts for %d units (%s)",
                    len(units),
                    type(exc).__name__,
                )
                statuses = [
                    UnitCommitStatus(
                        unit_id=unit.id,
                        state=UnitCommitState.UNKNOWN,
                        error=exc,
                    )
                    for unit in units
                ]
            else:
                # 所有消费方在产生索引/记账副作用前统一校验回执：漏项、跨 scope 同名 id
                # 都不能让位置 zip 把别的 unit 的 COMMITTED 套到本条上。
                statuses = align_unit_receipts(units, statuses)
            _apply_commit_statuses(segment, outcomes, indices, statuses)
            record_ingest_units(
                [unit for unit, status in zip(units, statuses)
                 if status.state is UnitCommitState.COMMITTED]
            )
            return
        for index, entry in zip(indices, segment):
            try:
                if entry.index_builder is not None:
                    await self._run_blocking(_io_lane(), entry.index_builder.build, entry.units)
                record_ingest_units(entry.units)
                outcomes[index].units = list(entry.units)
            except Exception as exc:  # noqa: BLE001 —— 单条 build 失败不连累同段其他条目
                _raise_if_cancelled(exc)
                _set_failure(outcomes[index], exc)

    async def _execute_middle(
        self,
        segment: list[PreparedWrite],
        outcomes: list[BatchWriteOutcome],
        indices: list[int],
    ) -> None:
        for index, entry in zip(indices, segment):
            try:
                outcomes[index].units = await self._execute_middle_item(entry)
            except Exception as exc:  # noqa: BLE001 —— 单条 middle 失败不连累同段其他条目
                _raise_if_cancelled(exc)
                _set_failure(outcomes[index], exc)

    # -- 引擎钩子 ------------------------------------------------------------ #

    @staticmethod
    def _prepare(item: BatchWriteItem) -> PreparedWrite:
        """引擎实现：把一条输入变成已 ingest 的 unit + 路径 + 组件。"""
        raise NotImplementedError

    @staticmethod
    async def _execute_middle_item(prepared: PreparedWrite) -> list[MemoryUnit]:
        """引擎实现：middle 子路径（提交 MiddleToLongJob）。"""
        raise NotImplementedError

    @staticmethod
    def _trace_segment(
        segment: list[PreparedWrite], result: EvolveResult, *, merged: bool,
    ) -> None:
        logger.info(
            "write extract: %s",
            metadata_for_log({"merged": merged, "items": len(segment),
                              "derived": len(result.created_ids)}),
        )


def _llm_lane():
    from jiuwen_memory.control.executor import ExecutorLane

    return ExecutorLane.LLM


def _io_lane():
    from jiuwen_memory.control.executor import ExecutorLane

    return ExecutorLane.IO


def _raise_if_cancelled(exc: Exception) -> None:
    """任务取消不是写入失败：必须原样上抛，由摄入控制器记录 cancelled 终态。"""
    if isinstance(exc, IngestCancelled):
        raise exc


def _is_infer_item(item: BatchWriteItem) -> bool:
    """本条是否走纯 infer（middle / procedural 不参与合并、也不要求合并抽取能力）。"""
    metadata = item.system_metadata or {}
    if str(metadata.get("procedural", "")).strip().lower() == "true":
        return False
    if str(metadata.get("middle", "")).strip().lower() == "true":
        return False
    return str(metadata.get("infer", "")).strip().lower() == "true"


def _set_failure(outcome: BatchWriteOutcome, exc: Exception) -> None:
    """把异常写成一条失败回执；域内异常保留类型与消息，其余按内部错误。

    非领域异常必须留下堆栈：回执对调用方屏蔽了原文，日志是唯一现场来源。
    """
    if isinstance(exc, TimeoutError) and outcome.item.source in {
        Modality.IMAGE, Modality.AUDIO, Modality.VIDEO,
    }:
        outcome.error = "Media write timed out."
        outcome.error_type = "TimeoutError"
        outcome.error_obj = TimeoutError(outcome.error)
        return
    domain_error = isinstance(exc, AgentMemoryError)
    if not domain_error:
        # 只记位置与异常类型：记忆正文是隐私能力保护的数据，不能进运行日志。
        logger.exception(
            "write failed for item #%d (%s)", outcome.index, type(exc).__name__
        )
    outcome.error = str(exc) if domain_error else "unexpected write failure"
    outcome.error_type = type(exc).__name__ if domain_error else "InternalError"
    outcome.error_obj = exc


def _eligible_forget_target(unit: MemoryUnit, scope: Scope) -> bool:
    meta = unit.system_metadata
    return (
        unit.scope == scope and unit.lifecycle == LifecycleState.ACTIVE
        and meta.get(AUTHOR_PRINCIPAL) == f"user:{scope.user}"
        and unit.source == Modality.TEXT and not unit.assets
        and not meta.get("continuity_kind") and not meta.get("continuity_event")
        and str(meta.get("procedural", "")).casefold() != "true"
        and not meta.get("memory_type")
    )


def _forget_candidates(
    access: ForgetAccess, scope: Scope, subject: str,
) -> list[MemoryUnit]:
    # 最近写入的建议可能与用户的撤回请求没有共同词，先取近期页再补充检索。
    limit = 24
    page = access.recent(limit)
    units = {unit.id: unit for unit in page.items}
    if page.count > len(page.items):
        for uid in access.search_ids(subject, limit):
            if uid not in units:
                units[uid] = access.get(uid)
    return [u for u in units.values() if _eligible_forget_target(u, scope)]


def _record_extract_result(
    segment: list[PreparedWrite], result: EvolveResult, created_locally: dict[str, bool],
) -> EvolveResult:
    state = ingest_cancellation.get()
    if state is None:
        return result
    # 旧插件可能只报告创建。修改既有记忆同样阻止重放，但不能计作新增 ID。
    changed_fields = (
        "updated_ids", "superseded_ids", "forgotten_ids", "archived_ids",
        "document_published", "profile_updated", "consolidation_changes",
    )
    if any(getattr(result, field, None) for field in changed_fields):
        state.write_started = True
    if result.created_units:
        record_ingest_units(result.created_units)
    else:
        # 跨域同名时只回读一次本次新建的本域记忆。无回执的旧式 ID 仍按输入域解释。
        if created_locally:
            ids = [
                uid for uid in dict.fromkeys(result.created_ids) if created_locally.get(uid, True)
            ]
            if ids != result.created_ids:
                result = replace(result, created_ids=ids)
        record_ingest_ids(_segment_scope(segment), result.created_ids)
    return result


def _segment_scope(segment: list[PreparedWrite]) -> Scope | None:
    for entry in segment:
        if entry.units:
            return entry.units[0].scope
    return None


def _source_index(segment: list[PreparedWrite]) -> dict[str, list[int]]:
    mapping: dict[str, list[int]] = {}
    for position, entry in enumerate(segment):
        for unit in entry.units:
            mapping.setdefault(unit.id, []).append(position)
    return mapping


def _distribute(
    segment: list[PreparedWrite],
    indices: list[int],
    outcomes: list[BatchWriteOutcome],
    units: list[MemoryUnit],
    grouped,
    signals: WriteSignals,
) -> None:
    """按 ``GroupedExtractResult.sources`` 把派生记忆分回各条（F10 决策 6）。

    来源缺失（抽取器没标注）时整批共享，并留下可观测信号——这是唯一允许共享的情形。
    """
    source_index = _source_index(segment)
    per_item: list[list[MemoryUnit]] = [[] for _ in segment]
    shared: list[MemoryUnit] = []
    for unit in grouped.result.created_units:
        source_ids = grouped.sources.get(unit.id, [])
        targets: set[int] = set()
        for source_id in source_ids:
            targets.update(source_index.get(source_id, []))
        if not targets:
            shared.append(unit)
            continue
        for position in targets:
            per_item[position].append(unit)
    if shared:
        signals.record(
            DegradeEvent.SHARED_ATTRIBUTION,
            scope=_segment_scope(segment),
            batch_size=len(segment),
            reason=f"{len(shared)} derived units without provenance",
        )
        for position in range(len(segment)):
            per_item[position].extend(shared)
    for position, index in enumerate(indices):
        outcomes[index].units = per_item[position]


def _error_message(error: Exception) -> str:
    """回执错误消息：附上次级原因（``add_note`` 或 ``__cause__`` 链）。"""
    parts = [str(error)]
    parts.extend(str(note) for note in getattr(error, "__notes__", ()))
    cause = error.__cause__
    depth = 0
    while cause is not None and depth < 4:
        text = str(cause)
        if text and text not in parts[0]:
            parts.append(f"{type(cause).__name__}: {text}")
        cause = cause.__cause__
        depth += 1
    return "；".join(part for part in parts if part)


def _apply_commit_statuses(
    segment: list[PreparedWrite],
    outcomes: list[BatchWriteOutcome],
    indices: list[int],
    statuses,
) -> None:
    """把 ``UnitCommitStatus`` 按 unit id 分回输入条目。

    一个条目可能产出多条 unit：任一未提交即让该条带错误；已提交的 unit 仍出现在
    ``units`` 里，表示部分提交（F10 决策 4）。
    """
    # 按位置消费已对齐的回执：不能按裸 unit_id 建表，否则跨 scope 同名 id 会互相覆盖，
    # 与按位置执行的摄入记账产生分歧。
    cursor = 0
    for index, entry in zip(indices, segment):
        committed: list[MemoryUnit] = []
        errors: list[Exception] = []
        unknown_ids: list[str] = []
        failed_ids: list[str] = []
        for unit in entry.units:
            status = statuses[cursor] if cursor < len(statuses) else None
            cursor += 1
            if status is None:
                # 插件没给回执：不能假定已提交——按「无法确认」处理。
                unknown_ids.append(unit.id)
                continue
            if status.state is UnitCommitState.COMMITTED:
                committed.append(unit)
                if status.error is not None:
                    # 本体已提交、检索索引失败：部分提交。
                    errors.append(status.error)
                continue
            if status.state is UnitCommitState.UNKNOWN:
                unknown_ids.append(unit.id)
            else:
                failed_ids.append(unit.id)
            if status.error is not None:
                errors.append(status.error)
        outcome = outcomes[index]
        outcome.units = committed
        if not (unknown_ids or failed_ids or errors):
            continue
        detail = ""
        if unknown_ids:
            detail = f"提交状态未知的 unit: {', '.join(sorted(unknown_ids))}"
        elif failed_ids:
            detail = f"提交失败的 unit: {', '.join(sorted(failed_ids))}"
        first = errors[0] if errors else None
        message = _error_message(first) if first is not None else "index builder reported no status"
        outcome.error = f"{message}（{detail}）" if detail else message
        if unknown_ids:
            # 单条与批量入口必须给出同一个领域异常：调用方按「先核实落盘再重试」处理。
            error: Exception = WriteIncompleteError(
                operation_id="",
                status="unknown",
                retry_action="recover_then_retry",
                message=outcome.error,
            )
            if first is not None:
                # 原始异常类型只保留在链上：回执对调用方是「未知」，诊断仍能追到根因。
                error.__cause__ = first
        elif first is not None:
            error = first
        else:
            error = RuntimeError(outcome.error)
        outcome.error_type = type(error).__name__
        outcome.error_obj = error
