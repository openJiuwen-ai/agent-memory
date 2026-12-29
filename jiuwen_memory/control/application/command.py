# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""数据面写命令端口：封装 ``MemoryEngine`` 的 add/batch/update/delete/evolve。"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime

from jiuwen_memory.common.errors import AgentMemoryError
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.security.types import Action
from jiuwen_memory.common.type_def import (
    CandidateSource,
    Context,
    MemoryUnit,
    MetadataValueType,
    Modality,
    Scope,
)
from jiuwen_memory.construction import EvolveMode
from jiuwen_memory.construction.source_update import SourceUpdatePlan
from jiuwen_memory.control.engine import MemoryEngine
from jiuwen_memory.control.executor import finish_on_cancel
from jiuwen_memory.control.ingest_job import DialogueForgetSelector
from jiuwen_memory.control.policy import PolicyManager
from jiuwen_memory.control.types import (
    BackgroundJobAdmission,
    BackgroundJobStartResult,
    BatchWriteItem,
    BatchWriteOutcome,
    BatchWriteResult,
    Channel,
    DeleteSelector,
    EvolveTaskOptions,
    MemoryConsolidationOperation,
    MemoryPatch,
    PermissionContext,
)

_logger = get_logger(__name__)


class MemoryCommandService:
    """已鉴权 target scope 上的写编排入口。

    批量拆分、幂等、重试、版本和生命周期规则仍在 Engine / 构建层；本端口只转发
    已通过 PEP 的命令，供 API 与单测在不构造 ``LocalMemoryAPI`` 时复用同一入口。
    """

    def __init__(self, engine: MemoryEngine, orchestrator=None) -> None:
        self._engine = engine
        # 未装配编排器时退回旧路径（单测与最小装配）；生产装配始终注入。
        self._orchestrator = orchestrator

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
        merge_extract: bool = True,
    ) -> list[MemoryUnit]:
        if self._orchestrator is not None:
            from jiuwen_memory.control.write_orchestrator import WriteTask

            task = WriteTask(
                items=[
                    BatchWriteItem(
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
                ],
                merge_extract=merge_extract,
            )
            result = await self._orchestrator.write(self._engine, task)
            outcome = result.outcomes[0]
            if outcome.error:
                # 原始异常只用于内部诊断：领域异常按原类型重抛，其余统一为通用错误，
                # 不回显内部异常原文。
                original = outcome.error_obj
                if isinstance(original, AgentMemoryError):
                    raise original
                # 异常链只出现在日志/traceback 里，不回显给调用方。
                raise AgentMemoryError(outcome.error) from original
            return outcome.units
        return await self._engine.write(
            content,
            scope,
            source,
            assets=assets,
            tags=tags,
            system_metadata=system_metadata,
            user_metadata=user_metadata,
            occurred_at=occurred_at,
            **({"event_time": event_time} if event_time is not None else {}),
            **({"source_ref": source_ref} if source_ref else {}),
        )

    async def write_collective(
        self, unit: MemoryUnit, *, tags, user_metadata, dedup, document_mode: bool, run_io,
    ) -> list[MemoryUnit] | None:
        """Write one authorized landing. None distinguishes a duplicate from an empty write."""
        async def write():
            return await self.write(
                unit.content, unit.scope, tags=tags, system_metadata=unit.system_metadata,
                user_metadata=user_metadata, occurred_at=unit.temporal.t_message,
                event_time=unit.temporal.t_event,
            )

        if dedup is None:
            return await write()
        if document_mode:
            return None if await run_io(dedup, unit) else await write()

        key = dedup.key(unit)

        async def commit(previous):
            written = await write()
            if written:
                # A failed auxiliary index update must not invite retries of a committed write.
                try:
                    if not await run_io(dedup.remember, unit, key, previous, written):
                        _logger.warning("Collective dedup entry changed during write")
                except Exception as exc:
                    _logger.warning("Collective dedup update failed: %s", type(exc).__name__)
            return written

        guard = (
            self._orchestrator.guard_direct_write(unit.scope)
            if self._orchestrator else nullcontext()
        )
        async with guard:
            duplicate, previous = await run_io(dedup.lookup, unit, key)
            return None if duplicate else await finish_on_cancel(commit(previous))

    async def batch_write(
        self,
        items: list[BatchWriteItem],
        *,
        continue_on_error: bool = True,
        merge_extract: bool = True,
    ) -> BatchWriteResult:
        if self._orchestrator is None:
            return await self._engine.batch_write(items, continue_on_error=continue_on_error)
        from jiuwen_memory.control.write_orchestrator import WriteTask

        return await self._orchestrator.write(
            self._engine,
            WriteTask(
                items=list(items),
                merge_extract=merge_extract,
                continue_on_error=continue_on_error,
            ),
        )

    async def batch_write_aligned(
        self,
        engine_items: list[BatchWriteItem],
        origins: list[tuple[int, BatchWriteItem]],
        *,
        continue_on_error: bool = True,
        merge_extract: bool = True,
    ) -> list[BatchWriteOutcome]:
        """Write already-authorized items, then restore caller indexes and items.

        Engine items may carry author marks; ``origins`` keep the caller-visible
        item so kernel marks are not echoed as if the caller sent them.
        """
        if self._orchestrator is not None:
            return await self._orchestrator.batch_write_aligned(
                self._engine,
                engine_items,
                origins,
                merge_extract=merge_extract,
                continue_on_error=continue_on_error,
            )
        result = await self._engine.batch_write(engine_items, continue_on_error=continue_on_error)
        aligned: list[BatchWriteOutcome] = []
        for outcome, (index, item) in zip(result.outcomes, origins):
            outcome.index = index
            outcome.item = item
            aligned.append(outcome)
        return aligned

    @staticmethod
    def collect_batch_result(outcomes: dict[int, BatchWriteOutcome], size: int) -> BatchWriteResult:
        return BatchWriteResult(outcomes=[outcomes[index] for index in range(size)])

    async def update(self, unit_id: str, scope: Scope, patch: MemoryPatch) -> MemoryUnit:
        return await self._engine.update(unit_id, scope, patch)

    def requires_update_preparation(self, unit: MemoryUnit, patch: MemoryPatch) -> bool:
        return self._engine.requires_update_preparation(unit, patch)

    async def prepare_update(
        self, unit_id: str, scope: Scope, patch: MemoryPatch
    ) -> SourceUpdatePlan | None:
        return await self._engine.prepare_update(unit_id, scope, patch)

    async def commit_update(self, plan: SourceUpdatePlan) -> MemoryUnit:
        return await self._engine.commit_update(plan)

    @staticmethod
    def update_permission_contexts(
        plan: SourceUpdatePlan,
    ) -> list[tuple[Action, PermissionContext]]:
        """Expose both original and prospective routing metadata to the API PEP."""
        result = []
        for change in plan.changes:
            action = (
                Action.DELETE
                if change.after is None
                else Action.WRITE
                if change.before is None
                else Action.UPDATE
            )
            if change.after is not None and (
                change.after.id == plan.source_after.id or change.after.supersedes
            ):
                action = Action.UPDATE
            for unit in (change.before, change.after):
                if unit is None:
                    continue
                result.append(
                    (
                        action,
                        PermissionContext(
                            resource_type="memory_unit",
                            scope=unit.scope,
                            unit_id=unit.id,
                            memory_type=str(unit.system_metadata.get("memory_type", "")).strip(),
                            pipeline=str(unit.system_metadata.get("pipeline", "")).strip(),
                            tags=tuple(unit.tags),
                            metadata={
                                key: str(value) for key, value in unit.system_metadata.items()
                            },
                        ),
                    )
                )
        return result

    async def delete(self, selector: DeleteSelector) -> list[str]:
        if isinstance(selector, DialogueForgetSelector):
            return await self._engine.forget_if_unchanged(selector)
        return await self._engine.delete(selector)

    async def edit_md_file(
        self,
        context: Context,
        md_filename: str,
        old_text: str,
        new_text: str,
    ) -> list[MemoryUnit]:
        """薄包装：委托 ``MemoryEngine.edit_md_file``（F08 md 文件级编辑接口）。

        与 :meth:`write` 同构——已鉴权 target scope 上的写命令转发。鉴权（WRITE）与
        ``_ensure_space_writable`` 在 API 层 PEP 完成后才进入本端口，本端口不拆 Context
        （project 解析在 Engine 层）。edit 走继承式 SUPERSEDE，语义对齐 ``add``（WRITE）。
        """
        return await self._engine.edit_md_file(context, md_filename, old_text, new_text)

    async def delete_md_file(
        self,
        context: Context,
        md_filename: str,
        old_text: str = "",
        item_id: str = "",
    ) -> list[str]:
        """薄包装：委托 ``MemoryEngine.delete_md_file``（F08 md 文件级删除接口）。"""
        return await self._engine.delete_md_file(context, md_filename, old_text, item_id)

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
        """提交一次性 EvolveJob（纯执行链）。

        ``buckets`` / ``denied_scopes`` 为 API 层 fan-out 逐桶裁决的产物
        （PEP 边界：鉴权在 API 层，本端口只转发已获准的命令）。
        """
        return await self._engine.evolve(
            scope,
            mode,
            channel,
            candidate=candidate,
            buckets=buckets,
            denied_scopes=denied_scopes,
            **({"consolidate_memory": consolidate_memory} if consolidate_memory else {}),
        )

    async def evolve_v2(self, scope: Scope, options: EvolveTaskOptions) -> str:
        """透传已鉴权的显式建树请求。"""
        return await self._engine.evolve_v2(scope, options)

    async def start_background_jobs(
        self, scope: Scope, policy: PolicyManager,
        *, admission: BackgroundJobAdmission | None = None,
    ) -> BackgroundJobStartResult:
        """注册后台任务并透传 API 准入回调；控制层不实现判权。"""
        return await self._engine.start_background_jobs(scope, policy, admission=admission)
