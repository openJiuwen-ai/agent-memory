"""中期记忆 mem2.0 端到端集成测试——Engine + AsyncTimerScheduler + MiddleToLongJob 联调。

覆盖设计文档 §8.3 核心场景：
1. write(infer=true, middle=true) → 原文落盘 + tier=WORKING + index 立即可检索
   + submit MiddleToLongJob；
2. Timer 触发 → MiddleToLongJob.run → evolver.evolve → 原文 ARCHIVED + index.remove。

策略：不通过 build_kernel（真实 OrchestratingEvolver 链路需 LLM/索引等真实依赖，
不适合快速单测）。直接构造 InMemoryEngine + AsyncTimerScheduler + stub evolver/llm，
让 Timer 在 1s tick 内真实驱动 MiddleToLongJob 执行。
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from concurrent.futures import Future

import pytest

from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.llm.base import LLM
from jiuwen_memory.common.normalizer.normalizer_impl.passthrough_normalizer import (
    PassthroughNormalizer,
)
from jiuwen_memory.common.type_def import (
    LifecycleState,
    MemoryTier,
    MemoryUnit,
    Scope,
    memory_key,
)
from jiuwen_memory.common.type_def.chat import ChatMessage
from jiuwen_memory.common.type_def.memory_codec import dumps, loads
from jiuwen_memory.construction import EvolveMode, Evolver, EvolveResult
from jiuwen_memory.construction.base import OperatorType
from jiuwen_memory.construction.index_builder import IndexBuilder
from jiuwen_memory.control.base import ControlOperatorType
from jiuwen_memory.control.engine_impl.in_memory_engine import InMemoryEngine
from jiuwen_memory.control.jobs import Job, JobFactory, JobType
from jiuwen_memory.control.jobs_impl.middle_to_long_job import MiddleToLongJobSpec
from jiuwen_memory.control.lifecycle import LifecycleManager, SweepTransition
from jiuwen_memory.control.scheduler_impl.async_timer_scheduler import AsyncTimerScheduler
from jiuwen_memory.control.types import Channel, JobInfo, JobStatus
from jiuwen_memory.ingest.ingestor_impl.simple_ingestor import SimpleIngestor
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from jiuwen_memory.storage.types import IndexRemoveMode, IndexWriteMode
from tests.unit.control.fixtures import hold_middle_timer

pytestmark = pytest.mark.unit


# ---- 测试替身 ----


class _StubEvolver(Evolver):
    """可脚本化的 Evolver——按 evolve 调用次数返回 EvolveResult 或抛错。

    ``fail_first_n``：前 N 次抛错（用于测试"失败批次原文保留"）。
    ``created_id_for``：按调用次数给 created id（确保每次 evolve 落盘不同派生 id）。
    """

    def __init__(self, fail_first_n: int = 0) -> None:
        self._fail_first_n = fail_first_n
        self._call_count = 0

    def operator_type(self) -> OperatorType:
        return OperatorType.EVOLVER

    def health(self) -> None:
        return None

    def evolve(self, units, mode: EvolveMode) -> EvolveResult:
        self._call_count += 1
        if self._call_count <= self._fail_first_n:
            raise RuntimeError(f"mock evolve fail on call {self._call_count}")
        # 派生结果——每批 1 条派生 unit（id 含调用次数，避免重复）
        return EvolveResult(created_ids=[f"derived-{self._call_count}"])


class _StubLLM(LLM):
    """连续性检测 LLM——返回固定 JSON 让全部连续。"""

    def plugin_type(self) -> PluginType:
        return PluginType.LLM

    def health(self) -> None:
        return None

    def chat(self, messages: list[ChatMessage], **options: object) -> str:
        return '{"results":["true"]}'


class _RecordingIndex(IndexBuilder):
    """记录 build/remove 的 IndexBuilder，并交付真源。

    IndexBuilder 是记忆写入的唯一入口，替身必须交付真源，否则 KV 为空。
    交付走 KV 直写（``memory_key`` + ``dumps``，ForwardIndexBuilder 模式）。
    """

    def __init__(self, kv=None) -> None:
        self.built: list[MemoryUnit] = []
        self.removed: list[MemoryUnit] = []
        self._kv = kv

    def operator_type(self) -> OperatorType:
        return OperatorType.INDEX_BUILDER

    def health(self) -> None:
        return None

    def build(self, units, *, mode: IndexWriteMode = IndexWriteMode.ALL) -> None:
        self.built.extend(units)
        if self._kv is not None:
            for unit in units:
                self._kv.insert(unit.scope, memory_key(unit.id), dumps(unit))

    def update(self, units, *, mode: IndexWriteMode = IndexWriteMode.ALL) -> None:
        if self._kv is not None:
            for unit in units:
                self._kv.update(unit.scope, memory_key(unit.id), dumps(unit))

    def remove(self, units, *, mode: IndexRemoveMode = IndexRemoveMode.HARD) -> None:
        self.removed.extend(units)

    def rebuild(self) -> None:
        return None


class _KvBackedLifecycle(LifecycleManager):
    """真实落 KV 的 LifecycleManager——transition 把 lifecycle 字段写回 KV。

    真实 KVBasedLifecycleManager 行为：transition(scope, ids, target) 从 KV 读 unit、
    改 lifecycle、写回 KV。本替身简化为只改 lifecycle 字段，
    不重索引（由 IndexBuilder.remove 负责）。
    """

    def __init__(self, kv: InMemoryKVStore) -> None:
        self._kv = kv
        self.transition_calls: list[tuple[Scope, list[str], LifecycleState]] = []

    def operator_type(self) -> ControlOperatorType:
        return ControlOperatorType.LIFECYCLE

    def health(self) -> None:
        return None

    def transition(self, scope, unit_ids, target) -> None:
        self.transition_calls.append((scope, list(unit_ids), target))
        for uid in unit_ids:
            try:
                raw = self._kv.get(scope, memory_key(uid))
                unit = loads(raw)
                if unit is not None:
                    unit.lifecycle = target
                    self._kv.update(scope, memory_key(uid), dumps(unit))
            except Exception:
                pass  # KV 不存在的 id 忽略（与真实行为一致）

    def supersede(self, scope, unit_id, invalid_at):
        raise NotImplementedError

    def sweep(self) -> list[SweepTransition]:
        return []


# ---- 公共装配 ----


class _SchedulerThreadProbe(Job):
    """Capture thread handles from work executed by the submitted scheduler."""

    def __init__(self, scope: Scope) -> None:
        super().__init__(scope=scope)
        self.threads: Future[tuple[threading.Thread, threading.Thread]] = Future()

    async def run(self) -> JobInfo:
        loop_thread = threading.current_thread()
        worker_thread = await asyncio.to_thread(threading.current_thread)
        self.threads.set_result((loop_thread, worker_thread))
        return JobInfo(scope=self.scope, status=JobStatus.SUCCEEDED)


def _probe_scheduler_threads(
    instance: AsyncTimerScheduler, scope: Scope
) -> tuple[threading.Thread, threading.Thread]:
    probe = _SchedulerThreadProbe(scope)
    asyncio.run(instance.submit(probe, Channel.BACKGROUND))
    return probe.threads.result(timeout=5)


@pytest.fixture
def scheduler() -> Iterator[AsyncTimerScheduler]:
    instance = AsyncTimerScheduler(tick_interval=1)
    try:
        yield instance
    finally:
        instance.shutdown(wait=True)


def _build_engine(
    scheduler: AsyncTimerScheduler,
    *,
    evolver=None,
    middle_concurrency: int = 1,
) -> tuple[InMemoryEngine, _RecordingIndex, InMemoryKVStore, _KvBackedLifecycle]:
    """构造最小可测 Engine + AsyncTimerScheduler（短 tick_interval=1）。

    mem2.0 重构后：llm 与 middle_* 业务参数经 JobFactory 固化到
    :class:`MiddleToLongJobSpec`——Engine 不再持 middle_interval，该参数经
    write metadata 透传。本装配构造的 JobSpec 不显式设 interval，走 Spec 默认 50；
    各测试通过 system_metadata={"middle_interval": "1"} 覆盖。
    """
    kv = InMemoryKVStore()
    index = _RecordingIndex(kv)
    lifecycle = _KvBackedLifecycle(kv)
    evolver = evolver or _StubEvolver()
    ingestor = SimpleIngestor(normalizer=PassthroughNormalizer())

    # 构造测试 JobFactory——MiddleToLongJobSpec 固化依赖与业务参数。
    factory = JobFactory()
    factory.register(
        JobType.MIDDLE_TO_LONG,
        MiddleToLongJobSpec(
            kv=kv,
            evolver=evolver,
            lifecycle=lifecycle,
            index=index,
            llm=_StubLLM(),
            max_fetch=100,
            batch_size=10,
            concurrency=middle_concurrency,
        ).with_scope,
    )

    engine = InMemoryEngine(
        ingestor=ingestor,
        index_builder=index,
        retriever=None,  # write 路径不依赖 retriever
        kv=kv,
        scheduler=scheduler,
        evolver=evolver,
        lifecycle=lifecycle,
        classifier=None,
        pipeline=None,
        job_factory=factory,
    )
    return engine, index, kv, lifecycle


# ---- 场景 1：write(middle=true) 立即落盘 + submit ----


def test_e2e_write_middle_persists_originals_and_submits_job(scheduler) -> None:
    """场景 1：write(infer=true, middle=true) → 原文落 /memory/ + tier=WORKING +
    index.build + scheduler 收到 MiddleToLongJob。

    Timer 运行在 Scheduler 自有循环，fixture 负责关闭它。
    """
    engine, index, kv, _ = _build_engine(scheduler)
    scope = Scope(org="acme", user="u1")

    async def _run():
        units = await engine.write(
            "alice likes tea",
            scope,
            system_metadata={"infer": "true", "middle": "true", "middle_interval": "1"},
        )
        # 在事件循环内存断言——Timer 还在跑
        assert len(units) == 1
        persisted = loads(kv.get(scope, memory_key(units[0].id)))
        assert persisted.tier == MemoryTier.WORKING
        assert persisted.lifecycle == LifecycleState.ACTIVE
        assert persisted.system_metadata.get("middle") == "true"
        assert index.built == units
        scope_key = scheduler._scope_key(scope)  # pylint: disable=protected-access
        assert scope_key in scheduler._wheels  # pylint: disable=protected-access
        wheel = scheduler._wheels[scope_key]  # pylint: disable=protected-access
        assert len(wheel.entries) == 1
        assert wheel.entries[0].interval == 1
        assert wheel.task is not None and not wheel.task.done()
        return units

    asyncio.run(_run())


def test_e2e_shutdown_cancels_pending_middle_conversion(scheduler, monkeypatch) -> None:
    engine, index, kv, _ = _build_engine(scheduler)
    scope = Scope(org="acme", user="u1")
    owned_threads = _probe_scheduler_threads(scheduler, scope)
    submitted_ids: list[str] = []
    submit = scheduler.submit

    async def record_submission(job: Job, channel: Channel) -> str:
        job_id = await submit(job, channel)
        submitted_ids.append(job_id)
        return job_id

    monkeypatch.setattr(scheduler, "submit", record_submission)
    units = asyncio.run(
        engine.write(
            "alice likes tea",
            scope,
            system_metadata={"infer": "true", "middle": "true", "middle_interval": "60"},
        )
    )
    job_id, = submitted_ids
    assert scheduler.status(job_id).status == JobStatus.RUNNING, "timer must be registered"

    peer = AsyncTimerScheduler(tick_interval=1)
    try:
        peer_threads = _probe_scheduler_threads(peer, scope)
        scheduler.shutdown(wait=True)

        assert not any(thread.is_alive() for thread in owned_threads), "owned threads must exit"
        assert all(thread.is_alive() for thread in peer_threads), "peer threads must stay live"
    finally:
        peer.shutdown(wait=True)

    assert scheduler.status(job_id).status == JobStatus.CANCELLED, "shutdown must cancel the timer"
    persisted = loads(kv.get(scope, memory_key(units[0].id)))
    assert persisted.lifecycle == LifecycleState.ACTIVE, "pending conversion must preserve input"
    assert not index.removed, "shutdown must preserve the pending input's index"


def test_e2e_two_writes_stay_active_until_middle_timer_is_advanced(scheduler, monkeypatch) -> None:
    advance_timer = hold_middle_timer(monkeypatch, timeout=5)
    engine, index, _, _ = _build_engine(scheduler)
    scope = Scope(org="acme", user="u1")
    metadata = {"infer": "true", "middle": "true", "middle_interval": "1"}

    async def scenario(first: MemoryUnit) -> None:
        # Let the private loop poll across the configured interval with the clock held.
        await asyncio.sleep(1.2)
        second, = await engine.write("bob likes coffee", scope, system_metadata=metadata)
        for original in (first, second):
            unit = await engine.get(original.id, scope)
            assert unit.lifecycle == LifecycleState.ACTIVE, "original must be active before tick"
        assert not index.removed, "the timer must not remove either original before the tick"

        await advance_timer(1)

        removed_ids = {unit.id for unit in index.removed}
        assert removed_ids == {first.id, second.id}, "one conversion must remove both originals"
        for original in (first, second):
            unit = await engine.get(original.id, scope)
            assert unit.lifecycle == LifecycleState.ARCHIVED, "the conversion must archive both"

    try:
        first, = asyncio.run(engine.write("alice likes tea", scope, system_metadata=metadata))
        asyncio.run(scenario(first))
    finally:
        # Stop the scheduler before pytest restores the real clock.
        scheduler.shutdown(wait=True)


# ---- 场景 2：Timer 触发 → 转长期 → 原文 ARCHIVED + index.remove ----


def test_e2e_timer_triggers_middle_to_long_and_archives_originals(scheduler) -> None:
    """场景 2：Timer 触发 → MiddleToLongJob.run → evolver.evolve → 原文 ARCHIVED + index.remove。"""
    engine, index, kv, lifecycle = _build_engine(scheduler)
    scope = Scope(org="acme", user="u1")

    async def _run():
        units = await engine.write(
            "alice likes tea",
            scope,
            system_metadata={"infer": "true", "middle": "true", "middle_interval": "1"},
        )
        original_id = units[0].id
        # Timer 首次 tick(t=1s) 触发实例入队 + drain 跑 run()——等 t≈2.2s 让 drain 完成
        await asyncio.sleep(2.2)
        return original_id

    original_id = asyncio.run(_run())

    # 事件循环已结束，但 KV/lifecycle 状态已写入——可跨循环验证
    archived_unit = loads(kv.get(scope, memory_key(original_id)))
    assert archived_unit.lifecycle == LifecycleState.ARCHIVED
    assert any(u.id == original_id for u in index.removed)
    assert len(lifecycle.transition_calls) >= 1
    s, ids, target = lifecycle.transition_calls[0]
    assert s == scope
    assert original_id in ids
    assert target == LifecycleState.ARCHIVED
