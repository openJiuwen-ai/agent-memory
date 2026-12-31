# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""API 层 dreaming 编排（dreaming F13 —— 定时演进的注册 / 注销 / 恢复 / 持续授权）。

PEP 边界（S03）下的分工：Control 层（Engine / EvolveJob / resolver）是**纯执行件**
——不认识 actor、不做鉴权；本模块是 API 层的 dreaming 调度服务，承担全部授权语义：

- **入口鉴权**（query_ops.evolve）：WRITE + 演进空间动作 + 空间可写，只在当次有效；
- **持续授权**（每 tick）：:class:`DreamingDriverJob` 以注册者 actor 复验同一套判定
  （:meth:`DreamingCoordinator.check_authorization`）——拒绝即注销注册表并抛
  :class:`~common.errors.PermissionDeniedError`，调度器停父定时器并记
  ``stopped_reason=permission_denied``；
- **fan-out 逐桶裁决**（立即路径与每 tick 共用
  :meth:`DreamingCoordinator.authorize_fan_out`）：枚举命中桶 → 逐桶鉴权 +
  空间可写校验 → 只把获准桶下发给 Engine（``buckets`` / ``denied_scopes``），
  拒绝桶标签回显不静默吞、不中断其余桶。

驱动链：DriverJob（定时）→ 每 tick 复验 + 逐桶裁决 → ``commands.evolve`` →
Engine.evolve → 一次性 EvolveJob（唯一执行链条，dreaming F13 红线：不得另写执行链）。
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from math import ceil
from typing import Any

from jiuwen_memory.common.errors import (
    BackendError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    UnsupportedCapabilityError,
    ValidationError,
)
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.loop_runner import run_coro_sync
from jiuwen_memory.common.security.types import Action, RequestSecurityContext
from jiuwen_memory.common.type_def import (
    CandidateGroup,
    CandidateSource,
    FanOutCandidate,
    Scope,
    candidate_from_dict,
    candidate_to_dict,
)
from jiuwen_memory.construction import EvolveMode
from jiuwen_memory.construction.evolver import EvolveResult
from jiuwen_memory.control.engine_impl.dreaming_registry import (
    _SCOPE_FIELDS,
    DreamingEntry,
    DreamingEntryState,
    DreamingRegistry,
)
from jiuwen_memory.control.jobs import Job, JobCancelledError
from jiuwen_memory.control.jobs_impl.candidate_resolver import (
    MAX_FAN_OUT_BUCKETS,
    covered_by,
)
from jiuwen_memory.control.scheduler import RecurringJobStoppedError, Scheduler
from jiuwen_memory.control.types import Channel, JobInfo, JobStatus

from .dreaming_security import _registration_identity, _restored_security
from .local_support import _evolve_space_action

logger = get_logger(__name__)

_ELECTION_RETRY_SECONDS = 2.0
_STARTUP_RETRY_SECONDS = 1.0
_LEASE_GRACE_SECONDS = 5.0


class _DreamingLockHeld(RuntimeError):
    """The shared lock is held by another instance."""

    def __init__(self) -> None:
        super().__init__("dreaming 实例锁被其他实例持有：当前实例不是 leader，拒绝操作")


def _parse_timestamp(value: str) -> datetime | None:
    """兼容旧版无时区时间；损坏的计时字段不作为墙钟锚点。"""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def _due_at(entry: DreamingEntry) -> datetime | None:
    due = _parse_timestamp(entry.next_due_at)
    if due is not None:
        return due
    last = _parse_timestamp(entry.last_triggered)
    return last + timedelta(seconds=entry.interval) if last is not None else None


def _first_delay_from(entry: DreamingEntry) -> int | None:
    """按持久化到期时间等剩余秒数；旧记录回退到上次触发时间。"""
    due = _due_at(entry)
    if due is None:
        return None
    return max(0, ceil((due - datetime.now(UTC)).total_seconds()))


def _registration_due_at(old: DreamingEntry | None, interval: int) -> str:
    """重复注册沿用起算点，修改 interval 时也不丢失已经等待的时间。"""
    due = _due_at(old) if old is not None else None
    anchor = (
        due - timedelta(seconds=old.interval)
        if due is not None and old is not None
        else datetime.now(UTC)
    )
    return (anchor + timedelta(seconds=interval)).isoformat()


def _scope_label(scope: Scope) -> str:
    """桶标签（denied_scopes 回显形态）——五元组扁平化，与注册键同格式。"""
    return "/".join(getattr(scope, f) or "" for f in _SCOPE_FIELDS)


def _candidate_dsl(candidate: CandidateSource | dict | None) -> dict | None:
    """候选源 → 经完整校验、规范化的可持久化 dict DSL。"""
    if candidate is None:
        return None
    if isinstance(candidate, dict):
        return candidate_to_dict(candidate_from_dict(candidate))
    # dataclass 可能在构造后被调用方改写；round-trip 再校验一次，确保不会把
    # 失效对象写进长命注册表。
    return candidate_to_dict(candidate_from_dict(candidate_to_dict(candidate)))


def _parse_fan_out(candidate: CandidateSource | dict | None) -> FanOutCandidate | None:
    """candidate → FanOutCandidate；非 fan-out（None/谓词/点名/召回）→ None。

    损坏的 dict DSL 会在此抛错——立即路径与 tick 路径同语义失败，不静默降级
    （降级成谓词全量源会把「本该枚举的桶」跑成「scope 直查」，方向错误）。
    """
    if candidate is None:
        return None
    parsed = candidate if not isinstance(candidate, dict) else candidate_from_dict(candidate)
    return parsed if isinstance(parsed, FanOutCandidate) else None


class DreamingDriverJob(Job):
    """dreaming 驱动任务（API 层）——每 tick：复验授权 → fan-out 裁决 → 提交 EvolveJob。

    持续授权的载体（dreaming F13 D7）：一次性入口鉴权不覆盖任务存续期——本 Job 持有
    注册者 actor，每 tick 以它重新走 API 层鉴权（与入口同一套组件，判定不漂移）。
    拒绝 → 注销注册表（防重启复活）→ 抛 PermissionDeniedError（调度器停父
    定时器）。任务本体**不执行演进**——每 tick 经 ``commands.evolve`` 提交一次性
    EvolveJob 走唯一执行链，演进发生在 EvolveJob 内。
    """

    def __init__(
        self,
        coordinator: DreamingCoordinator,
        *,
        scope: Scope,
        mode: EvolveMode,
        channel: Channel,
        candidate: CandidateSource | dict | None,
        security: RequestSecurityContext,
        interval: int,
        generation: int,
        first_delay: int | None = None,
        registration_ready: Future[None] | None = None,
    ) -> None:
        # 注册与恢复均按持久化到期时间换算；第一次执行前重启也延续已等待时间。
        super().__init__(scope=scope, interval=interval, first_delay=first_delay)
        self._coordinator = coordinator
        self._mode = mode
        self._channel = channel
        self._candidate = candidate
        self._security = security
        self._generation = generation
        self._registration_ready = registration_ready
        self._registration_interval = interval

    async def ready_for_tick(self) -> bool:
        if self._mode is not EvolveMode.EXPERIENCE_CONSOLIDATE:
            return True
        return await self._coordinator.experience_ready(self.scope, self._registration_interval)

    @property
    def trace_type(self) -> str:
        return "dreaming"

    @property
    def mode(self) -> str:
        return self._mode.value

    @property
    def schedule_key(self) -> str:
        """调度去重键：同 scope 下不同 mode 的注册是不同任务（含 mode）。

        前缀 ``dreaming:`` 与一次性 EvolveJob 的 ``evolve:`` 键空间隔离——
        同 scope 的注册态驱动与一次性演进互不干扰。
        """
        return self._coordinator.registration_key(self.scope, self._mode)

    async def run(self) -> JobInfo:
        self.check_cancelled()
        if self._registration_ready is not None and not self._registration_ready.done():
            # The Scheduler can start a due tick as soon as submit returns.
            await asyncio.shield(asyncio.wrap_future(self._registration_ready))
            self.check_cancelled()
        coordinator = self._coordinator
        coordinator.check_leadership()
        coordinator.check_registration_active(
            self.scope,
            self._mode,
            generation=self._generation,
            job_id=self.parent_job_id or None,
        )
        # 1) 每 tick 复验（持续授权）——拒绝即注销 + 抛错（调度器停父定时器）。
        try:
            security = _restored_security(_registration_identity(self._security))
            coordinator.check_authorization(security, self.scope, self._mode)
        except PermissionDeniedError:
            coordinator.remove_registration(
                self.scope,
                self._mode,
                generation=self._generation,
                job_id=self.parent_job_id or None,
            )
            raise
        except ValidationError as exc:
            coordinator.remove_registration(
                self.scope,
                self._mode,
                generation=self._generation,
                job_id=self.parent_job_id or None,
            )
            raise RecurringJobStoppedError("space_not_writable", str(exc)) from exc
        if (
            self._mode is EvolveMode.MEMORY_CONSOLIDATE
            and not await coordinator.memory_consolidation_ready(self.scope)
        ):
            coordinator.note_consolidation_activity(self.scope, None, automatic=True)
            return JobInfo(
                scope=self.scope, status=JobStatus.SUCCEEDED,
                detail={"skip_reason": "user_busy"},
            )
        # 2) fan-out 逐桶裁决（API 层）：获准桶下发给 Engine，拒绝桶回显。
        buckets, denied = coordinator.authorize_fan_out(
            security, self.scope, self._candidate, self._mode
        )
        # 3) 提交一次性 EvolveJob（唯一执行链条）——演进在 EvolveJob 内发生。
        self.check_cancelled()
        coordinator.check_leadership()
        coordinator.check_registration_active(
            self.scope,
            self._mode,
            generation=self._generation,
            job_id=self.parent_job_id or None,
        )
        spawned = await coordinator.submit_evolve(
            scope=self.scope,
            mode=self._mode,
            channel=self._channel,
            candidate=self._candidate,
            buckets=buckets,
            denied_scopes=denied,
            security=security,
            automatic=True,
        )
        # 本轮已提交演进——回写注册记录的上次触发时间（改动 2）。generation
        # 不匹配（注册已换代）时 note_triggered 内部跳过，防旧代任务改写新代
        # 记录；此刻不写则重启后 first_delay 换算无锚点。
        coordinator.note_triggered(
            self.scope, self._mode, generation=self._generation, job_id=self.parent_job_id,
        )
        if spawned and self.parent_job_id:
            coordinator.link_spawned_job(spawned, self.parent_job_id)
        detail: dict[str, str] = {"spawned_job_id": spawned or ""}
        if denied:
            detail["denied_scopes"] = ";".join(denied)
        return JobInfo(
            channel=self._channel,
            mode=self._mode.value,
            scope=self.scope,
            status=JobStatus.SUCCEEDED,
            detail=detail,
        )


class DreamingCoordinator:
    """dreaming 调度服务（API 层）——注册 / 注销 / 恢复 / 授权裁决，一簿账。

    只持注册表、Scheduler、CommandService、鉴权与 scope 枚举窄端口，不反向
    持有完整 LocalMemoryAPI。调度语义：

    - **注册**（dreaming=True）：调度器能力校验 → submit 驱动 Job → 注册表落盘
      （含注册者 ``created_by``——持续授权锚点）；
    - **注销**（dreaming=False）：幂等——注册表删除 + scheduler.cancel（不命中
      返回 None，不退化为立即跑）；
    - **恢复**（重启）：单实例锁 → 全量加载 → 逐条以 ``created_by`` 复验 →
      复验通过的重新提交（换绑新 job_id）；拒绝的注销（权限已撤，不复跑）。
    """

    def __init__(
        self,
        api=None,
        registry: DreamingRegistry | None = None,
        *,
        scheduler: Scheduler | None = None,
        commands: Any = None,
        authorize: Callable[..., None] | None = None,
        ensure_space_writable: Callable[[Scope], None] | None = None,
        consolidate_memory: Callable[
            [
                Scope, RequestSecurityContext, Callable[[], None],
                list[CandidateGroup] | None, EvolveResult,
            ],
            None,
        ] | None = None,
        scope_supplier: Callable[[], list[Scope]] | None = None,
        mode_scope_supplier: Callable[[EvolveMode], list[Scope]] | None = None,
        mode_validator: Callable[[EvolveMode, CandidateSource | dict | None], None] | None = None,
        consolidation_ready: Callable[[Scope], Awaitable[bool]] | None = None,
        standby: bool = False,
    ) -> None:
        # api 参数仅作内部兼容；正式装配传窄端口，避免长命 Job 反向持有整个
        # LocalMemoryAPI 及其全部组件。
        if api is not None:
            scheduler = scheduler or api._scheduler
            commands = commands or api._commands
            authorize = authorize or api._authorize
            ensure_space_writable = ensure_space_writable or api._ensure_space_writable
            scope_supplier = scope_supplier or getattr(
                api._engine, "candidate_scopes", api._engine.kv.scopes
            )
            mode_scope_supplier = mode_scope_supplier or getattr(
                api._engine, "candidate_scopes_for_mode", None
            )
            mode_validator = mode_validator or getattr(api._engine, "validate_evolve_mode", None)
            registry = registry or DreamingRegistry(api._engine.kv)
        required = (
            scheduler,
            commands,
            authorize,
            ensure_space_writable,
            scope_supplier,
            registry,
        )
        if any(port is None for port in required):
            raise TypeError("DreamingCoordinator requires all narrow runtime ports")
        if standby and not registry.has_distributed_lock:
            raise ValidationError("dreaming_standby requires a distributed lock.dreaming provider")
        if standby and not scheduler.supports_recurring:
            raise ValidationError("dreaming_standby requires a recurring scheduler")
        self._scheduler = scheduler
        self._commands = commands
        self._authorize = authorize
        self._ensure_space_writable = ensure_space_writable
        self._consolidate_memory = consolidate_memory
        self._consolidation_ready = consolidation_ready
        self._scope_supplier = scope_supplier
        self._mode_scope_supplier = mode_scope_supplier
        self._mode_validator = mode_validator
        self._registry = registry
        self._active_jobs: dict[str, str] = {}
        self._submitting_experience: set[str] = set()
        self._consolidation_activity: OrderedDict[
            str, deque[tuple[str | None, bool, str]]
        ] = OrderedDict()
        self._experience_readiness: dict[str, tuple[int, Callable[[], Awaitable[bool]]]] = {}
        # 生命周期操作串行锁可跨 Scheduler 阻塞调用持有；Scheduler loop 上的
        # tick 清理绝不获取它，避免 unregister(cancel) 与 remove_registration
        # 形成锁反转。_mutation_lock 只保护短小的注册表/本地状态变更，持有时
        # 禁止调用 Scheduler。
        self._operation_lock = threading.RLock()
        self._mutation_lock = threading.RLock()
        self._standby = standby
        self._election_stop = threading.Event()
        self._election_thread: threading.Thread | None = None
        # restore 幂等缓存只在当前 leader 任期内有效；失锁或主动
        # 释放后必须清空，使下一任期重扫共享注册表。
        self._restored: list[str] | None = None
        # 回调可由续租看守线程触发；先建好上述状态与锁，
        # 再将 self 暴露给 registry。
        self._registry.set_lock_lost_callback(self._on_lock_lost)

    def _registration_key(self, scope: Scope, mode: EvolveMode | str) -> str:
        value = mode.value if isinstance(mode, EvolveMode) else str(mode)
        return self._registry.key_of(scope, value)

    def registration_key(self, scope: Scope, mode: EvolveMode | str) -> str:
        """调度器与注册表共用的无歧义任务键。"""
        return self._registration_key(scope, mode)

    @contextmanager
    def _serialize_mutation(self, scope: Scope, mode: EvolveMode | str):
        del scope, mode
        with self._operation_lock:
            yield

    def _ensure_leader(self) -> None:
        if not self._registry.acquire_instance_lock():
            raise _DreamingLockHeld()

    def _require_leader_for_mutation(self) -> None:
        if not self._standby:
            self._ensure_leader()
            return
        if (
            self._election_stop.is_set()
            or self._restored is None
            or not self._registry.owns_instance_lock
        ):
            raise BackendError("dreaming leader is unavailable on this instance")

    def check_leadership(self) -> None:
        if not self._registry.owns_instance_lock:
            raise RecurringJobStoppedError(
                "leadership_lost",
                "dreaming leader 租约已丢失，停止周期任务以避免多实例双跑",
            )

    def _save_registration(self, entry: DreamingEntry, expected: DreamingEntry | None) -> None:
        if not self._standby:
            self._registry.save(entry)
            return
        self.check_leadership()
        if not self._registry.replace_if_current(entry.scope, entry.mode, expected, entry):
            raise RecurringJobStoppedError(
                "registration_changed", "dreaming registration changed before the write",
            )

    def _remove_registration(self, entry: DreamingEntry) -> None:
        if self._standby:
            self.check_leadership()
            self._registry.replace_if_current(entry.scope, entry.mode, entry, None)
        else:
            self._registry.remove(entry.scope, entry.mode)

    def _detach_local_jobs(self) -> list[str]:
        """短锁内废弃当前任期并摘下本地任务；不等待 Scheduler。"""
        with self._mutation_lock:
            self._restored = None
            job_ids = list(self._active_jobs.values())
            self._active_jobs.clear()
            return job_ids

    def _cancel_local_jobs(self, job_ids: list[str]) -> None:
        """在协调器状态锁外取消任务，避免 Scheduler loop 锁反转。"""
        for job_id in job_ids:
            try:
                self._scheduler.cancel(job_id)
            except Exception:
                logger.exception("failed to stop dreaming timer after lock loss: %s", job_id)

    def _on_lock_lost(self) -> None:
        """租约续租失败时摘下并在状态锁外停掉本地周期驱动。"""
        self._cancel_local_jobs(self._detach_local_jobs())

    def check_registration_active(
        self,
        scope: Scope,
        mode: EvolveMode | str,
        *,
        generation: int,
        job_id: str | None,
    ) -> None:
        """tick 的持久化声明闸门；同一 timer 的换代只取消旧 tick。"""
        mode_value = mode.value if isinstance(mode, EvolveMode) else str(mode)
        with self._mutation_lock:
            entry = self._registry.find(scope, mode_value)
        if (
            entry is not None
            and entry.state == DreamingEntryState.ACTIVE.value
            and job_id == entry.job_id
        ):
            if generation != entry.generation:
                raise JobCancelledError("dreaming timer 已切换注册代次")
        active = (
            entry is not None
            and entry.state == DreamingEntryState.ACTIVE.value
            and entry.generation == generation
            and (job_id is None or entry.job_id == job_id)
        )
        if not active:
            raise RecurringJobStoppedError(
                "registration_inactive",
                "dreaming 注册已注销、正在注销或已被新一代声明替换",
            )

    # ---- 授权（入口 / 持续 / 恢复复用同一套，判定不漂移） ------------------ #

    def check_authorization(
        self, security: RequestSecurityContext, scope: Scope, mode: EvolveMode | str
    ) -> None:
        """以 actor 复验演进授权：WRITE + 演进空间动作 + 空间可写。

        mode 取值无法解析（存量任务记录的自由字符串）时按 WRITE 基础动作判——
        与 :func:`~api.memory_api_impl.local_support._evolve_space_action` 同口径。
        拒绝抛 :class:`PermissionDeniedError`。同步方法——调用方（tick 的
        Scheduler 事件循环）直接调用，不得引入 ``asyncio.run``。
        """
        try:
            mode_value: EvolveMode | str = EvolveMode(mode)
        except ValueError:
            mode_value = mode
        self._authorize(
            security,
            scope,
            Action.WRITE,
            "evolve",
            space_action=_evolve_space_action(mode_value),
        )
        self._ensure_space_writable(scope)

    def note_triggered(
        self, scope: Scope, mode: EvolveMode | str, *, generation: int, job_id: str | None = None,
    ) -> None:
        """成功提交后记录触发时间与下一次到期时间。

        DriverJob 每 tick 成功提交演进后调用；重启恢复据此换算首次触发延迟
        （:func:`_first_delay_from`）。generation 不匹配（注册已换代或注销）
        时跳过——防上一代任务的迟到回写覆盖新代记录。
        """
        mode_value = mode.value if isinstance(mode, EvolveMode) else str(mode)
        with self._mutation_lock:
            entry = self._registry.find(scope, mode_value)
            if entry is None or entry.generation != generation:
                return
            if job_id and entry.job_id != job_id:
                return
            now = datetime.now(UTC)
            self._save_registration(
                replace(
                    entry,
                    last_triggered=now.isoformat(),
                    next_due_at=(now + timedelta(seconds=entry.interval)).isoformat(),
                ),
                entry,
            )

    def authorize_fan_out(
        self,
        security: RequestSecurityContext,
        scope: Scope,
        candidate: CandidateSource | dict | None,
        mode: EvolveMode,
    ) -> tuple[list[Scope] | None, list[str] | None]:
        """fan-out 候选源的逐桶裁决：枚举命中桶 → 逐桶鉴权 → (获准桶, 拒绝标签)。

        非 fan-out 候选源返回 ``(None, None)``——Engine 按内核直调路径自行取数，
        无逐桶语义。枚举与 ``FanOutResolver`` 同源（候选数据面 ``scopes()`` ×
        :func:`covered_by` 前缀 + 形状约束）：``scopes()`` 只枚举有数据的桶，
        裁决时刻与执行时刻之间新建的桶不在获准列表里（fail-closed，下一 tick
        自然纳入）。

        拒绝桶只跳过不中断（denied_scopes 回显）；全拒时仍提交（空桶集 +
        完整拒绝标签）——单链执行不因空集分叉，拒绝信息随 JobInfo 回显。
        """
        fan_out = _parse_fan_out(candidate)
        if fan_out is None:
            return None, None
        hit: list[Scope] = []
        denied_count = 0
        matched_count = 0
        scopes = (
            self._mode_scope_supplier(mode)
            if self._mode_scope_supplier is not None else self._scope_supplier()
        )
        for child in scopes:
            if not covered_by(
                scope,
                child,
                require_empty=fan_out.require_empty,
                require_nonempty=fan_out.require_nonempty,
            ):
                continue
            matched_count += 1
            if matched_count > MAX_FAN_OUT_BUCKETS:
                raise ValidationError(
                    f"fan_out 命中桶数超过单次上限 {MAX_FAN_OUT_BUCKETS}；请收窄父 scope 或形状约束"
                )
            try:
                self.check_authorization(security, child, mode)
            except (PermissionDeniedError, ValidationError):
                # 不把调用者无权读取的真实 scope 名称写进用户可见 JobInfo，
                # 否则 fan-out 可被用来枚举资源存在性。
                denied_count += 1
                continue
            hit.append(child)
        return hit, ([f"count:{denied_count}"] if denied_count else None)

    # ---- 三态编排（query_ops.evolve 的执行件） ---------------------------- #

    def set_experience_readiness(
        self, scope: Scope, interval: int, ready: Callable[[], Awaitable[bool]],
    ) -> None:
        key = self._registration_key(scope, EvolveMode.EXPERIENCE_CONSOLIDATE)
        with self._mutation_lock:
            self._experience_readiness[key] = (interval, ready)

    async def experience_ready(self, scope: Scope, interval: int) -> bool:
        key = self._registration_key(scope, EvolveMode.EXPERIENCE_CONSOLIDATE)
        with self._mutation_lock:
            policy = self._experience_readiness.get(key)
        if policy is None:
            return True
        expected_interval, ready = policy
        return interval == expected_interval and await ready()

    async def memory_consolidation_ready(self, scope: Scope) -> bool:
        ready = self._consolidation_ready
        return ready is None or await ready(scope)

    def register(
        self,
        *,
        scope: Scope,
        mode: EvolveMode,
        channel: Channel,
        candidate: CandidateSource | dict | None,
        interval: int,
        security: RequestSecurityContext,
        if_absent: bool = False,
        keep_matching_interval: bool = False,
    ) -> str:
        """注册定时演进（dreaming=True）：能力校验 → submit → 注册表落盘。

        顺序：调度器能力（``supports_recurring``）→ ``validate``（interval <
        tick_interval 拒绝）→ submit（拿到 job_id）→ 落盘。校验全部在副作用
        （落盘）之前——「注册了但任务拒绝」不产生残留注册；落盘失败回滚
        ``cancel``（dreaming F13 D8 写序）——不留「定时器在跑、注册表无记录」的
        注销不掉幽灵任务。
        """
        scheduler = self._scheduler
        if not scheduler.supports_recurring:
            raise ValidationError(
                "dreaming 注册要求支持周期任务的调度器（如 async_timer）；"
                "当前装配的调度器不支持，注册被拒绝"
            )
        self.check_authorization(security, scope, mode)
        if self._mode_validator is not None:
            self._mode_validator(mode, candidate)
        identity = _registration_identity(security)
        dsl = _candidate_dsl(candidate)
        with self._serialize_mutation(scope, mode):
            self._require_leader_for_mutation()
            with self._mutation_lock:
                old_entry = self._registry.find(scope, mode.value)
                if old_entry is not None and old_entry.state == DreamingEntryState.ACTIVE.value:
                    if if_absent or (keep_matching_interval and old_entry.interval == interval):
                        return old_entry.job_id
            entry = DreamingEntry(
                scope=scope,
                mode=mode.value,
                interval=interval,
                candidate=dsl,
                job_id="",
                channel=channel.value,
                created_by=identity,
                state=DreamingEntryState.ACTIVE.value,
                generation=old_entry.generation + 1 if old_entry is not None else 1,
                last_triggered=old_entry.last_triggered if old_entry is not None else "",
                next_due_at=_registration_due_at(old_entry, interval),
            )
            ready: Future[None] = Future()
            job = DreamingDriverJob(
                self,
                scope=scope,
                mode=mode,
                channel=channel,
                candidate=dsl,
                security=security,
                interval=interval,
                generation=entry.generation,
                first_delay=_first_delay_from(entry),
                registration_ready=ready,
            )
            scheduler.validate(job)
            job_id = None
            try:
                job_id = run_coro_sync(scheduler.submit(job, channel))
                self.check_leadership()
                with self._mutation_lock:
                    self._save_registration(replace(entry, job_id=job_id), old_entry)
                # save 可能阻塞到租约过期；落盘后再验一次，防止
                # 失锁实例把新 timer 当作成功注册留在本地。
                self.check_leadership()
                with self._mutation_lock:
                    self._active_jobs[self._registration_key(scope, mode)] = job_id
            except RecurringJobStoppedError:
                if job_id is not None:
                    scheduler.cancel(job_id)
                self._cancel_local_jobs(self._detach_local_jobs())
                raise
            except Exception:
                if job_id is None:
                    raise
                if old_entry is None:
                    scheduler.cancel(job_id)
                elif self._registry.owns_instance_lock:
                    old_security = _restored_security(old_entry.created_by)
                    if old_security is not None:
                        try:
                            old_job = DreamingDriverJob(
                                self,
                                scope=old_entry.scope,
                                mode=EvolveMode(old_entry.mode),
                                channel=Channel(old_entry.channel),
                                candidate=old_entry.candidate,
                                security=old_security,
                                interval=old_entry.interval,
                                generation=old_entry.generation,
                                first_delay=_first_delay_from(old_entry),
                            )
                            run_coro_sync(scheduler.submit(old_job, Channel(old_entry.channel)))
                        except Exception:
                            logger.exception(
                                "dreaming register rollback could not restore previous timer"
                            )
                raise
            finally:
                ready.set_result(None)
            return job_id

    def unregister(self, scope: Scope, mode: EvolveMode) -> DreamingEntry | None:
        """注销定时演进（dreaming=False，幂等）：先持久化意图，再取消。

        未注册返回 None——**不退化为立即执行**（立即跑只能由 dreaming=None
        明确触发，dreaming F13 D2）。Scheduler 取消在协调器状态锁外等待；失败时保留
        ``CANCEL_REQUESTED``，旧 Driver 下个 tick 会自停，重启恢复也不会复活。
        """
        with self._serialize_mutation(scope, mode):
            self._require_leader_for_mutation()
            with self._mutation_lock:
                entry = self._registry.find(scope, mode.value)
                if entry is None:
                    return None
                pending = replace(
                    entry,
                    state=DreamingEntryState.CANCEL_REQUESTED.value,
                )
                self._save_registration(pending, entry)
                self._active_jobs.pop(self._registration_key(scope, mode), None)
            # 绝不在 _mutation_lock 内等待 Scheduler 私有循环。
            self._scheduler.cancel(entry.job_id)
            with self._mutation_lock:
                current = self._registry.find(scope, mode.value)
                if current is None or current.generation != entry.generation:
                    return entry
                if current.job_id != entry.job_id:
                    return entry
                if current.state == DreamingEntryState.CANCEL_REQUESTED.value:
                    if not self._standby or self._registry.owns_instance_lock:
                        self._remove_registration(current)
            return entry

    def remove_registration(
        self,
        scope: Scope,
        mode: EvolveMode,
        *,
        generation: int,
        job_id: str | None,
    ) -> None:
        """tick 复验拒绝路径的注销（不做调度器取消——父定时器由 PermissionDeniedError 停）。"""
        with self._mutation_lock:
            if not self._registry.owns_instance_lock:
                return
            entry = self._registry.find(scope, mode.value)
            if entry is None or entry.generation != generation:
                return
            if job_id is not None and entry.job_id != job_id:
                return
            self._remove_registration(entry)
            self._active_jobs.pop(self._registration_key(scope, mode), None)

    async def submit_evolve(
        self,
        *,
        scope: Scope,
        mode: EvolveMode,
        channel: Channel,
        candidate: CandidateSource | dict | None,
        buckets: list[Scope] | None,
        denied_scopes: list[str] | None,
        security: RequestSecurityContext,
        automatic: bool = False,
    ) -> str | None:
        """提交一次性 EvolveJob（tick 驱动与立即路径共用件，纯执行链）。"""
        operation = self._consolidate_memory
        consolidate_memory = (
            partial(operation, scope, security)
            if mode is EvolveMode.MEMORY_CONSOLIDATE and operation is not None else None
        )
        key = None
        if mode is EvolveMode.EXPERIENCE_CONSOLIDATE:
            key = self._registration_key(scope, mode)
            # Reserve only the submission window. Never await the scheduler under the lock.
            with self._mutation_lock:
                if key in self._submitting_experience:
                    if automatic:
                        return None
                    raise ConflictError(message="Experience consolidation is being submitted")
                self._submitting_experience.add(key)
        try:
            if key is not None and self.consolidation_activity(scope, mode)["active"]:
                if automatic:
                    return None
                raise ConflictError(message="Experience consolidation already running")
            job_id = await self._commands.evolve(
                scope,
                mode,
                channel,
                candidate=candidate,
                buckets=buckets,
                denied_scopes=denied_scopes,
                **({"consolidate_memory": consolidate_memory} if consolidate_memory else {}),
            )
            if job_id and (key is not None or mode is EvolveMode.MEMORY_CONSOLIDATE):
                self.note_consolidation_activity(scope, job_id, automatic=automatic, mode=mode)
            return job_id
        finally:
            if key is not None:
                with self._mutation_lock:
                    self._submitting_experience.discard(key)

    def note_consolidation_activity(
        self, scope: Scope, job_id: str | None, *, automatic: bool,
        mode: EvolveMode = EvolveMode.MEMORY_CONSOLIDATE,
    ) -> None:
        key = self._registration_key(scope, mode)
        with self._mutation_lock:
            runs = self._consolidation_activity.setdefault(key, deque(maxlen=16))
            runs.appendleft((job_id, automatic, datetime.now(UTC).isoformat()))
            self._consolidation_activity.move_to_end(key)
            if len(self._consolidation_activity) > 1024:
                self._consolidation_activity.popitem(last=False)

    def consolidation_activity(
        self, scope: Scope, mode: EvolveMode = EvolveMode.MEMORY_CONSOLIDATE,
    ) -> dict:
        key = self._registration_key(scope, mode)
        with self._mutation_lock:
            runs = tuple(self._consolidation_activity.get(key, ()))
        latest = active = completed = None
        for job_id, automatic, at in runs:
            if job_id is None:
                latest = latest or {"status": "skipped", "at": at, "automatic": automatic}
                continue
            try:
                info = self._scheduler.status(job_id)
            except NotFoundError:
                continue
            if info.scope != scope or info.mode != mode.value:
                continue
            run = {"job": info, "at": at, "automatic": automatic}
            latest = latest or run
            if info.status in {JobStatus.PENDING, JobStatus.RUNNING}:
                active = active or run
            if info.status is JobStatus.SUCCEEDED:
                completed = completed or run
            if latest and active and completed:
                break
        return {"latest": latest, "active": active, "completed": completed}

    def link_spawned_job(self, job_id: str, parent_job_id: str) -> None:
        self._scheduler.link_child(job_id, parent_job_id)

    # ---- 重启恢复（dreaming F13 D8 单实例部署模型） -------------------------------- #

    def restore(
        self, *, startup: bool = False, stop_requested: Callable[[], bool] | None = None,
    ) -> list[str]:
        """串行化恢复与在线注册/注销，避免同一声明被交叉换绑。"""
        with self._operation_lock:
            if self._election_stop.is_set():
                return []
            try:
                restored = self._restore_locked(startup=startup, stop_requested=stop_requested)
            except _DreamingLockHeld:
                if not self._standby:
                    raise
                logger.info("dreaming instance is on standby")
                restored = []
            except Exception:
                if self._standby:
                    self._cancel_local_jobs(self._detach_local_jobs())
                raise
            if self._standby and self._election_thread is None:
                self._election_thread = threading.Thread(
                    target=self._run_election, name="dreaming-election", daemon=True,
                )
                self._election_thread.start()
            return restored

    def _run_election(self) -> None:
        while not self._election_stop.wait(_ELECTION_RETRY_SECONDS):
            with self._operation_lock:
                if self._election_stop.is_set():
                    return
                try:
                    if self._restored is not None and self._registry.owns_instance_lock:
                        continue
                    self._restore_locked()
                except _DreamingLockHeld:
                    continue
                except Exception:
                    self._cancel_local_jobs(self._detach_local_jobs())
                    logger.exception("dreaming election or recovery failed")

    def stop_election(self) -> bool:
        """Prevent further attempts without blocking the Runtime stop request."""
        self._election_stop.set()
        return self._standby

    def wait_for_election(self) -> None:
        """Wait for any startup restore or background election already in progress."""
        with self._operation_lock:
            thread = self._election_thread
        if thread is not None:
            thread.join()

    def _acquire_for_restore(
        self, startup: bool, stop_requested: Callable[[], bool] | None,
    ) -> bool:
        """只在单实例启动时等候残留租约，不重扫注册表或重复提交任务。"""
        if not startup or self._standby:
            self._ensure_leader()
            return True
        deadline = None
        while not self._election_stop.is_set():
            if stop_requested is not None and stop_requested():
                return False
            if self._registry.acquire_instance_lock():
                return True
            lease = self._registry.instance_lease_seconds
            if lease is None:
                raise _DreamingLockHeld()
            if deadline is None:
                budget = lease + _LEASE_GRACE_SECONDS
                deadline = time.monotonic() + budget
                logger.info("Waiting up to %.1fs for the dreaming instance lease", budget)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _DreamingLockHeld()
            self._election_stop.wait(min(_STARTUP_RETRY_SECONDS, remaining))
        return False

    def _restore_locked(
        self, *, startup: bool = False, stop_requested: Callable[[], bool] | None = None,
    ) -> list[str]:
        """重启恢复注册态任务：单实例锁 → 逐条复验 → 重新提交（换绑 job_id）。

        单实例启动仅在租约竞争时有界等待，文件锁冲突或等待超时抛 RuntimeError。
        主备模式由外层竞选循环重试。逐条处理：

        - ``created_by`` 缺失（旧版本 entry）→ 跳过（fail-closed，不允许无主
          定时任务复跑），记录保留；
        - mode / channel 取值损坏 → 跳过并告警，记录保留（装配修复后下次
          重启可恢复）；
        - 复验拒绝（权限已撤）→ 注销（不删记录外的任何东西）——注册表不再
          让它在下次重启复活；
        - 复验通过 → 重新提交驱动 Job，注册表换绑新 job_id（旧 id 随旧进程
          消亡，注销必须取消的是新 id）。

        幂等：二次调用返回首次结果，不重扫注册表（恢复后注册表的真相已由
        本协调器维护）。
        """
        if self._restored is not None and (
            not self._standby or self._registry.owns_instance_lock
        ):
            return self._restored
        scheduler = self._scheduler
        with self._mutation_lock:
            entries = self._registry.load_all()
        if not scheduler.supports_recurring and not entries:
            # 不支持周期任务的短命/同步 surface 无需竞选 leader。
            self._restored = []
            return []
        if not scheduler.supports_recurring:
            raise ValidationError(
                "dreaming 恢复要求支持周期任务的调度器（如 async_timer）；当前装配的调度器不支持"
            )
        if not self._acquire_for_restore(startup, stop_requested):
            return []
        if self._election_stop.is_set():
            return []
        # 必须在持锁后重新读取，避免 load → acquire 窗口漏掉并发注册。
        with self._mutation_lock:
            entries = self._registry.load_all()
        restored: list[str] = []
        for entry in entries:
            if self._election_stop.is_set():
                return []
            try:
                self.check_leadership()
            except RecurringJobStoppedError:
                self._cancel_local_jobs(self._detach_local_jobs())
                raise
            job_id: str | None = None
            if entry.state != DreamingEntryState.ACTIVE.value:
                # CANCEL_REQUESTED 是持久化的期望状态。旧进程已经退出，其本地
                # Timer 不可能跨重启存活；恢复只需收口记录，绝不能重新提交。
                with self._mutation_lock:
                    current = self._registry.find(entry.scope, entry.mode)
                    if (
                        current is not None
                        and current.generation == entry.generation
                        and current.state != DreamingEntryState.ACTIVE.value
                    ):
                        self._remove_registration(current)
                continue
            try:
                security = _restored_security(entry.created_by)
                if security is None:
                    logger.warning(
                        "dreaming restore skip legacy entry without trusted security: "
                        "scope=%s mode=%s",
                        _scope_label(entry.scope),
                        entry.mode,
                    )
                    continue
                mode = EvolveMode(entry.mode)
                channel = Channel(entry.channel)
            except (TypeError, ValueError):
                logger.warning(
                    "dreaming restore skip entry with bad actor/mode/channel: "
                    "scope=%s mode=%s channel=%s",
                    _scope_label(entry.scope),
                    entry.mode,
                    entry.channel,
                )
                continue
            try:
                self.check_authorization(security, entry.scope, entry.mode)
            except PermissionDeniedError:
                with self._mutation_lock:
                    self._remove_registration(entry)
                logger.warning(
                    "dreaming restore unregister revoked entry: scope=%s mode=%s",
                    _scope_label(entry.scope),
                    entry.mode,
                )
                continue
            except ValidationError:
                with self._mutation_lock:
                    self._remove_registration(entry)
                logger.warning(
                    "dreaming restore unregister non-writable entry: scope=%s mode=%s",
                    _scope_label(entry.scope),
                    entry.mode,
                )
                continue
            ready: Future[None] = Future()
            expected = entry
            try:
                candidate = _candidate_dsl(entry.candidate)
                if self._mode_validator is not None:
                    self._mode_validator(mode, candidate)
                # 旧版本首次执行前没有计时锚点；只在首次恢复时补齐并持久化，
                # 后续重启继续使用同一到期时间，而非反复等待完整 interval。
                if _due_at(entry) is None:
                    entry = replace(
                        entry, next_due_at=_registration_due_at(None, entry.interval)
                    )
                job = DreamingDriverJob(
                    self,
                    scope=entry.scope,
                    mode=mode,
                    channel=channel,
                    candidate=candidate,
                    security=security,
                    interval=entry.interval,
                    generation=entry.generation + 1,
                    first_delay=_first_delay_from(entry),
                    registration_ready=ready,
                )
                scheduler.validate(job)
                job_id = run_coro_sync(scheduler.submit(job, channel))
                if not job_id:
                    raise RuntimeError("scheduler returned an empty recurring job id")
                self.check_leadership()
                with self._mutation_lock:
                    self._save_registration(
                        replace(
                            entry,
                            job_id=job_id,
                            state=DreamingEntryState.ACTIVE.value,
                            generation=entry.generation + 1,
                        ),
                        expected,
                    )
                self.check_leadership()
                with self._mutation_lock:
                    self._active_jobs[self._registration_key(entry.scope, entry.mode)] = job_id
                restored.append(job_id)
            except RecurringJobStoppedError:
                if job_id is not None:
                    scheduler.cancel(job_id)
                self._cancel_local_jobs(self._detach_local_jobs())
                raise
            except Exception as exc:
                # 同 register 写序（dreaming F13 D8）：换绑落盘失败回滚 cancel——否则
                # 注册表留着旧 job_id，注销 cancel 旧 id 是 no-op，新定时器成幽灵。entry
                # 保留旧值（与损坏记录同待遇），装配修复后下次重启可恢复。
                if job_id is not None:
                    scheduler.cancel(job_id)
                if self._standby and isinstance(exc, (BackendError, UnsupportedCapabilityError)):
                    raise
                logger.warning(
                    "dreaming restore skip invalid/failed entry: scope=%s mode=%s error=%s: %s",
                    _scope_label(entry.scope),
                    entry.mode,
                    type(exc).__name__,
                    exc,
                )
                continue
            finally:
                ready.set_result(None)
        try:
            self.check_leadership()
        except RecurringJobStoppedError:
            self._cancel_local_jobs(self._detach_local_jobs())
            raise
        with self._mutation_lock:
            self._restored = restored
        if self._standby:
            logger.info("dreaming instance is leader: restored_jobs=%d", len(restored))
        return restored

    def release_lock(self) -> None:
        """释放恢复实例锁（优雅关闭路径）。幂等——未持锁 / 锁已易主均无害。"""
        if self._standby:
            self.stop_election()
            self.wait_for_election()
        with self._operation_lock:
            self._cancel_local_jobs(self._detach_local_jobs())
            self._registry.release_instance_lock()
