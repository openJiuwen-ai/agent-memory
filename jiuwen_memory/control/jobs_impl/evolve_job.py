# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""EvolveJob——通用演进入口（候选→演进→回显三段，dreaming F13 A 形态）。

链条 owner 在本 Job 的 :meth:`EvolveJob.run` 内：resolver 统一候选（四源
唯一汇合点）→ 逐桶排除 middle 后调 ``evolver.evolve(units, mode)`` → 从
outcome 统一翻译 JobInfo 回显。mode 由构造参数注入，Scheduler 不持有
kv/evolver。装配期依赖（真源 KV 端口）固化到 :class:`EvolveJobSpec`；
evolver 由 Engine 经 :class:`JobFactory.get_job` 运行时注入（E-06：Job 与
Engine 共用同一实例，Spec 不自行解析）。

红线（dreaming F13 D3）：立即跑与定时跑共用同一个 ``run()``——Engine 不得另写
第二份链条。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass

from jiuwen_memory.common.errors import PermissionDeniedError, ValidationError
from jiuwen_memory.common.type_def import CandidateOutcome, MemoryUnit, Scope
from jiuwen_memory.construction import EvolveMode, Evolver, EvolveResult
from jiuwen_memory.construction.dreaming import parallel
from jiuwen_memory.construction.llm_retry import track_llm_calls
from jiuwen_memory.construction.message_role import has_message_role, ingest_sort_key
from jiuwen_memory.control.jobs import Job, JobCancelledError
from jiuwen_memory.control.scheduler import RecurringJobStoppedError
from jiuwen_memory.control.types import JobDetail, JobInfo, JobStatus, MemoryConsolidationOperation
from jiuwen_memory.storage.kv import KVStore
from jiuwen_memory.storage.store_manager import StoreManagerProducer, resolve_name

from .candidate_resolver import CandidateResolver, PredicateResolver


def run_consolidation(
    consolidate: Callable[[ExitStack], list[Callable[[], list[str]]]],
    profile: Callable[[], str | None] | None,
    check_cancelled: Callable[[], None],
    result: EvolveResult,
) -> None:
    """Run authorized operations, draining workers before the progress guards exit."""
    # Commit the input window only after every target has finished writing.
    with track_llm_calls("consolidation", check_cancelled), ExitStack() as run:
        tasks = consolidate(run)
        check_cancelled()
    if profile is not None:
        def update_profile() -> list[str]:
            check_cancelled()
            result.profile_path = profile()
            return []

        tasks.append(update_profile)
    with track_llm_calls("documents", check_cancelled):
        paths = parallel(lambda task: task(), tasks)
        # After success also include unchanged cache hits in stable target order.
        result.summary_paths[:] = [path for group in paths for path in group]
        check_cancelled()


class EvolveJob(Job):
    """通用演进任务。

    ``resolver.resolve()`` 统一候选（默认谓词源 = list scope 全量，现状行为
    的等价物）→ 逐桶演进（middle 排除留在链条——该类 unit 由
    MiddleToLongJob 专门处理，避免同一原文被两次处理）→ outcome 统一回显。
    ``interval=0``：一次性任务（提交后执行一次即完成）。

    纯执行件（PEP 边界，S03）：不做鉴权。持续授权（dreaming 每 tick 复验）
    在 API 层的驱动任务（``DreamingDriverJob``）里做——本 Job 只被它逐次
    提交，任务存续期间授权语义由驱动侧持有。
    """

    def __init__(
        self,
        scope: Scope,
        kv: KVStore,
        evolver: Evolver,
        mode: EvolveMode = EvolveMode.EXTRACT,
        interval: int = 0,
        resolver: CandidateResolver | None = None,
        evolver_for_unit: Callable[[MemoryUnit], Evolver | None] | None = None,
        consolidate_memory: MemoryConsolidationOperation | None = None,
    ) -> None:
        super().__init__(scope=scope, interval=interval)
        self._kv = kv
        self._evolver = evolver
        self._mode = mode
        # None → 默认谓词源（list 全量）——不传 resolver 的旧调用路径行为不变。
        self._resolver = resolver
        if mode is EvolveMode.MEMORY_CONSOLIDATE and not callable(consolidate_memory):
            raise ValidationError(
                "MEMORY_CONSOLIDATE requires an authorized consolidation operation",
            )
        self._consolidate_memory = consolidate_memory
        # None → 全部条目交 self._evolver（现行为）；非 None → 逐条取所属
        # profile 的 evolver 按实例分组分别演进（mem2.0 §2.5.1 改动 1）：
        # Dreaming 读入的条目按 memory_type 分发，经验条目交经验 profile
        # 的 evolver，其余仍交全局 evolver。逐条选取，是因为现有
        # select_for_write 对一批条目只取第一条带路由值的条目的 memory_type。
        self._evolver_for_unit = evolver_for_unit

    @property
    def trace_type(self) -> str:
        return "evolve"

    @property
    def mode(self) -> str:
        return self._mode.value

    @property
    def schedule_key(self) -> str:
        """调度去重键：同 scope 下不同 mode 的演进是不同任务（含 mode）。

        Scheduler 去重只依赖本键，不感知 EvolveJob 业务字段——"EXTRACT 与
        FORGET 定时器互不覆盖"在这里声明一次，各 Scheduler 实现零业务知识。
        """
        fields = ("org", "space", "user", "agent", "session")
        coords = "/".join(getattr(self.scope, f) or "" for f in fields)
        return f"evolve:{self._mode.value}@{coords}"

    async def run(self) -> JobInfo:
        self.check_cancelled()
        if self._mode is EvolveMode.MEMORY_CONSOLIDATE:
            outcome = await self._resolver.resolve() if self._resolver is not None else None
            groups = outcome.groups if outcome is not None else None
            result = EvolveResult()
            cancellation = None
            failure = None
            try:
                await asyncio.to_thread(
                    self._evolver.evolve_memory_consolidation,
                    self._consolidate_memory, self.check_cancelled, groups, result,
                )
            except JobCancelledError as exc:
                cancellation = exc
            except (PermissionDeniedError, RecurringJobStoppedError):
                raise  # The scheduler handles these signals by stopping the parent timer.
            except Exception as exc:
                if not (result.consolidation_changes or result.document_published):
                    raise
                failure = exc
            path = result.profile_path
            detail: JobDetail = {"profile_path": path} if path is not None else {}
            detail["participating_count"] = len(result.consolidation_participants)
            detail["profile_updated"] = result.profile_updated
            if result.summary_paths:
                detail["summary_paths"] = result.summary_paths
            if result.consolidation_changes:
                detail["consolidation_changes"] = result.consolidation_changes
            cancelled = cancellation is not None or self.cancellation_signal.is_set()
            if result.archived_ids:
                detail["archived_ids"] = result.archived_ids
            if result.deferred_ids:
                detail["deferred_ids"] = result.deferred_ids
            changed = bool(result.updated_ids or result.superseded_ids or result.archived_ids)
            interrupted = cancelled or failure is not None
            if outcome is not None or interrupted or changed:
                resolved = outcome or CandidateOutcome()
                detail.update(self._result_detail(
                    resolved, result.created_ids, result.updated_ids, result.superseded_ids,
                    result.forgotten_ids,
                    completed_groups=0 if failure or cancellation else len(resolved.groups),
                    cancelled=cancelled,
                ))
            if failure is not None:
                detail.update(
                    error_type=type(failure).__name__, error=str(failure),
                    partial_write="true", retry_requires_reconciliation="true",
                )
                return JobInfo(scope=self.scope, status=JobStatus.FAILED, detail=detail)
            if cancelled:
                if result.document_published or result.archived_ids:
                    detail["partial_write"] = "true"
                if cancellation is not None:
                    cancellation.detail.update(detail)
                    raise cancellation
                raise JobCancelledError("memory consolidation cancelled", detail=detail)
            return JobInfo(scope=self.scope, status=JobStatus.SUCCEEDED, detail=detail)
        resolver = self._resolver or PredicateResolver(scope=self.scope, kv=self._kv)
        outcome = await resolver.resolve()
        created: list[str] = []
        updated: list[str] = []
        superseded: list[str] = []
        forgotten: list[str] = []
        completed_groups = 0
        experience_counts: dict[str, int] = {}
        for group in outcome.groups:
            # 空桶仍调 evolver（空 units）——单桶空跑是既有契约（与
            # InProcessScheduler 行为一致）；fan-out 桶来自 scopes()，本身
            # 有数据才存在，空桶罕见。
            units = []
            for unit in group.units:
                if unit.system_metadata.get("middle") == "true":
                    continue
                if (
                    self._mode is EvolveMode.EXPERIENCE_CONSOLIDATE
                    and unit.system_metadata.get("memory_type") != "experience"
                ):
                    continue
                units.append(unit)
            if self._mode is EvolveMode.EXTRACT and has_message_role(units):
                # 抵消 PredicateResolver / list_memory_entries 默认按 t_ingest 降序返回，
                # 保证离线抽取带角色对话时按旧→新顺序送模；无 role 桶保持原序。
                units.sort(key=ingest_sort_key)
            if self.cancellation_signal.is_set():
                raise JobCancelledError(
                    "job cancelled before next evolve group",
                    detail=self._result_detail(
                        outcome,
                        created,
                        updated,
                        superseded,
                        forgotten,
                        completed_groups=completed_groups,
                        cancelled=True,
                    ),
                )
            # 在线程实际取得执行机会后再检查，覆盖线程池排队期间的取消。
            result = await asyncio.to_thread(self._evolve_group, units)
            if self._mode is EvolveMode.EXPERIENCE_CONSOLIDATE:
                for key, count in result.experience_counts.items():
                    experience_counts[key] = experience_counts.get(key, 0) + count
            # 同步 Evolver 返回意味着其写入可能已经提交；必须先收集结果，
            # 再响应取消，否则状态只剩 CANCELLED，实际落盘 ID 全部丢失。
            created.extend(result.created_ids)
            updated.extend(result.updated_ids)
            superseded.extend(result.superseded_ids)
            forgotten.extend(result.forgotten_ids)
            completed_groups += 1
            if self.cancellation_signal.is_set():
                raise JobCancelledError(
                    "job cancelled after evolve side effects may have committed",
                    detail=self._result_detail(
                        outcome,
                        created,
                        updated,
                        superseded,
                        forgotten,
                        completed_groups=completed_groups,
                        cancelled=True,
                    ),
                )
        detail = self._result_detail(
            outcome,
            created,
            updated,
            superseded,
            forgotten,
            completed_groups=completed_groups,
            cancelled=False,
        )
        if self._mode is EvolveMode.EXPERIENCE_CONSOLIDATE:
            detail["experience_counts"] = experience_counts
            if experience_counts.get("incomplete"):
                detail["error_type"] = "ExperienceConsolidationIncomplete"
                return JobInfo(scope=self.scope, status=JobStatus.FAILED, detail=detail)
        return JobInfo(scope=self.scope, status=JobStatus.SUCCEEDED, detail=detail)

    def _result_detail(
        self,
        outcome: CandidateOutcome,
        created: list[str],
        updated: list[str],
        superseded: list[str],
        forgotten: list[str],
        *,
        completed_groups: int,
        cancelled: bool,
    ) -> dict[str, str]:
        detail: dict[str, str] = {
            "created_ids": ",".join(created),
            "updated_ids": ",".join(updated),
            "superseded_ids": ",".join(superseded),
            "forgotten_ids": ",".join(forgotten),
            "mode": self._mode.value,
            "groups": str(len(outcome.groups)),
            "completed_groups": str(completed_groups),
        }
        if cancelled:
            detail["partial_write"] = "true" if any(
                (created, updated, superseded, forgotten)
            ) else "false"
            detail["retry_requires_reconciliation"] = "true"
        if outcome.requested_ids is not None:  # ② 点名源差集回显（dreaming F13 D3）
            detail["requested_ids"] = ",".join(outcome.requested_ids)
            detail["loaded_ids"] = ",".join(outcome.loaded_ids or [])
            detail["skipped"] = ";".join(outcome.skipped or [])
        if outcome.denied_scopes:  # ④ 枚举源逐桶授权拒绝回显（dreaming F13 D7）
            detail["denied_scopes"] = ";".join(outcome.denied_scopes)
        return detail

    def _evolve_group(self, units: list[MemoryUnit]) -> EvolveResult:
        self.check_cancelled()
        had_inputs = bool(units)
        # Relation JSON and durable source events are evidence, not model input to rewrite.
        eligible_units = []
        for unit in units:
            if unit.system_metadata.get("continuity_kind") == "relation":
                continue
            if unit.system_metadata.get("continuity_event"):
                continue
            eligible_units.append(unit)
        units = eligible_units
        if self._mode == EvolveMode.FORGET:
            units = [u for u in units if not self._evolver.retains(u)]
        if had_inputs and not units:
            return EvolveResult()
        # 空桶仍调全局 evolver（既有契约）；未配 evolver_for_unit 的调用路径
        # 整批交 self._evolver——两条旧行为都不变。
        if (
            self._mode is EvolveMode.EXPERIENCE_CONSOLIDATE
            or self._evolver_for_unit is None
            or not units
        ):
            return self._evolver.evolve(units, self._mode)
        # 逐条取所属 profile 的 evolver（取不到回落全局），按实例分组分别
        # 演进，结果合并（mem2.0 §2.5.1 改动 1）。
        groups: dict[int, tuple[Evolver, list[MemoryUnit]]] = {}
        for unit in units:
            evolver = self._evolver_for_unit(unit) or self._evolver
            marker = id(evolver)
            if marker not in groups:
                groups[marker] = (evolver, [])
            groups[marker][1].append(unit)
        merged = EvolveResult()
        for evolver, group_units in groups.values():
            result = evolver.evolve(group_units, self._mode)
            merged.created_ids.extend(result.created_ids)
            merged.updated_ids.extend(result.updated_ids)
            merged.superseded_ids.extend(result.superseded_ids)
            merged.forgotten_ids.extend(result.forgotten_ids)
            merged.created_units.extend(result.created_units)
            merged.duplicate_ids.extend(result.duplicate_ids)
        return merged


# -- Spec + builder ------------------------------------------------------- #


@dataclass
class EvolveJobSpec:
    """EvolveJob 装配期固化的部分——不含 scope/mode/evolver（evolve 调用时补）。

    ``mode`` 是运行时参数（每次 evolve 入参不同），不进 Spec。
    ``evolver`` 同为运行时注入（E-06）：``Engine.evolve`` 经 ``get_job``
    传入装配给 Engine 的同一实例，保证演进与写入使用同一套索引组件；
    缺失时显式报错，不回退默认实现。
    """

    kv: KVStore
    evolver: Evolver | None = None

    def with_scope(self, scope: Scope, **kwargs) -> EvolveJob:
        """生成完整 Job 实例——``kwargs`` 透传运行时参数（``mode`` / ``evolver``
        / ``evolver_for_unit`` / ``resolver`` 等）。
        """
        evolver = kwargs.pop("evolver", None) or self.evolver
        if evolver is None:
            raise ValidationError(
                "EvolveJob requires an Evolver (由 Engine 经 get_job 运行时注入，"
                "Spec 不自行解析)"
            )
        return EvolveJob(scope=scope, kv=self.kv, evolver=evolver, **kwargs)


def _build_evolve_job_spec(config) -> EvolveJobSpec:
    """装配期固化 EvolveJob 的依赖——返回 Spec dataclass。

    E-06：evolver 不在此解析——Engine.evolve 提交时注入装配给 Engine 的
    同一实例，Job 不得自行解析另一套。
    """
    return EvolveJobSpec(
        kv=StoreManagerProducer.resolve(config).kv(resolve_name(config, "kv_store"))
    )
