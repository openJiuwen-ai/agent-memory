"""真实 Driver → Command → Engine → AsyncTimerScheduler → EvolveJob 回归。"""

# 运行时回归需替换装配后的内部依赖并观察调度器状态，白盒访问限于本测试模块。
# pylint: disable=protected-access

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from jiuwen_memory.api.memory_api_impl.assembly import _build_kernel, _build_profile_merge
from jiuwen_memory.common.llm.base import LlmProducer
from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
from jiuwen_memory.common.security import internal_context
from jiuwen_memory.common.type_def import CandidateGroup, CandidateOutcome, FanOutCandidate, Scope
from jiuwen_memory.config import Config
from jiuwen_memory.config.context import AssemblyContext
from jiuwen_memory.construction import EvolveMode, EvolveResult
from jiuwen_memory.construction.bootstrap import register_constructors
from jiuwen_memory.control.jobs import Job
from jiuwen_memory.control.jobs_impl.evolve_job import EvolveJob
from jiuwen_memory.control.types import Channel, JobInfo, JobStatus
from tests.support.scoped_authenticator import ScopedAuthenticator

pytestmark = pytest.mark.unit
SCOPE = Scope(org="dreaming-test", user="owner")


@pytest.mark.parametrize("settings", [{}, {"llm": "profile"}, {"llm": {"target": "echo"}}])
def test_profile_model_selection(settings, monkeypatch):
    register_constructors()
    models = []

    def track_chat(model, _messages, *, max_tokens):
        assert max_tokens == 7000
        models.append(model)
        return "Lead with the conclusion."

    monkeypatch.setattr(EchoLLM, "max_output_tokens", 8192)
    monkeypatch.setattr(EchoLLM, "chat", track_chat)
    ctx = AssemblyContext.from_dict({
        "globals": {"memory_consolidation": settings, "consolidation_max_tokens": 7000},
        "llm": {"default": "echo", "profile": "echo"},
    })
    merger = _build_profile_merge(ctx)
    assert merger.merge("", ["first"]) == "Lead with the conclusion."
    assert merger.merge("", ["second"]) == "Lead with the conclusion."
    model = models[0]
    reference = settings.get("llm", "default")
    assert isinstance(model, EchoLLM)
    assert models[1] is model
    if isinstance(reference, str):
        assert model is LlmProducer.build_named(reference, ctx)
    else:
        assert model is not LlmProducer.build_named("default", ctx)


def _wait_for(predicate):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    return pytest.fail("timed out waiting for dreaming runtime")


class _BlockingJob(Job):
    def __init__(self):
        super().__init__(scope=SCOPE)
        self.started = threading.Event()
        self.release = threading.Event()

    async def run(self):
        self.started.set()
        await asyncio.to_thread(self.release.wait, 5)
        return JobInfo(scope=self.scope)


@pytest.fixture
def runtime():
    kernel = _build_kernel(
        config=Config.from_dict(
            {
                "permission": {"default": "sqlite"},
                "scheduler": {"default": {"target": "async_timer", "params": {"tick_interval": 1}}},
            }
        )
    )
    try:
        yield kernel
    finally:
        kernel.scheduler.shutdown()
        kernel.api.release_dreaming_lock()
        kernel.ingest_jobs.close(wait=True)


def _register(runtime, candidate=None):
    return runtime.api._dreaming.register(
        scope=SCOPE,
        security=internal_context(ScopedAuthenticator(SCOPE)),
        mode=EvolveMode.EXTRACT,
        channel=Channel.BACKGROUND,
        candidate=candidate,
        interval=1,
    )


def _stop(runtime, reason):
    if reason == "unregister":
        runtime.api._dreaming.unregister(SCOPE, EvolveMode.EXTRACT)
    else:
        registry = runtime.api._dreaming._registry
        registry.release_instance_lock()
        registry._notify_lock_lost()


def _pending_driver(scheduler, parent_id):
    async def snapshot():
        for info in scheduler._jobs.values():
            if info.detail.get("parent_timer") == parent_id and info.status == JobStatus.PENDING:
                return info.id
        return None

    return asyncio.run_coroutine_threadsafe(snapshot(), scheduler._runner.ensure_loop()).result(
        timeout=5
    )


def test_memory_consolidation_without_document_memory_omits_profile(runtime):
    security = internal_context(ScopedAuthenticator(SCOPE))
    job_id = runtime.api.evolve(SCOPE, EvolveMode.MEMORY_CONSOLIDATE, security=security)
    _wait_for(lambda: runtime.scheduler.status(job_id).status == JobStatus.SUCCEEDED)
    assert "profile_path" not in runtime.scheduler.status(job_id).detail


def test_real_tick_executes_evolver_and_returns_string_job_id(runtime):
    called = threading.Event()

    def evolve(units, mode):
        called.set()
        return EvolveResult()

    runtime.api._engine._evolver = SimpleNamespace(evolve=evolve)
    parent_id = _register(runtime)
    assert called.wait(5), "真实定时驱动必须触达 Evolver"
    child_id = runtime.scheduler.status(parent_id).detail["last_job_id"]
    assert isinstance(child_id, str)
    _wait_for(lambda: runtime.scheduler.status(child_id).status == JobStatus.SUCCEEDED)


def test_unregister_cancels_queued_driver_and_reregister_starts_fresh(runtime):
    called = threading.Event()
    runtime.api._engine._evolver = SimpleNamespace(
        evolve=lambda units, mode: (called.set(), EvolveResult())[1],
    )
    blocker = _BlockingJob()
    asyncio.run(runtime.scheduler.submit(blocker, Channel.BACKGROUND))
    try:
        assert blocker.started.wait(5)
        parent_id = _register(runtime)
        driver_id = _wait_for(lambda: _pending_driver(runtime.scheduler, parent_id))
        _stop(runtime, "unregister")
        blocker.release.set()
        _wait_for(lambda: runtime.scheduler.status(driver_id).status == JobStatus.CANCELLED)
        assert not called.is_set(), "已注销的排队驱动不能再提交演进"
        new_id = _register(runtime)
        assert new_id != parent_id
        assert called.wait(5), "新注册不能继承旧生命周期的取消信号"
    finally:
        blocker.release.set()


@pytest.mark.parametrize("reason", ["unregister", "lock_lost"])
def test_stop_cancels_already_queued_evolve_job(runtime, reason):
    called = threading.Event()
    runtime.api._engine._evolver = SimpleNamespace(
        evolve=lambda units, mode: (called.set(), EvolveResult())[1],
    )
    first, second = _BlockingJob(), _BlockingJob()
    asyncio.run(runtime.scheduler.submit(first, Channel.BACKGROUND))
    try:
        assert first.started.wait(5)
        parent_id = _register(runtime)
        _wait_for(lambda: _pending_driver(runtime.scheduler, parent_id))
        # FIFO: first → driver → second → driver 派生的 EvolveJob。
        asyncio.run(runtime.scheduler.submit(second, Channel.BACKGROUND))
        first.release.set()
        assert second.started.wait(5)
        child_id = runtime.scheduler.status(parent_id).detail["last_job_id"]
        assert runtime.scheduler.status(child_id).status == JobStatus.PENDING
        _stop(runtime, reason)
        second.release.set()
        _wait_for(lambda: runtime.scheduler.status(child_id).status == JobStatus.CANCELLED)
        assert not called.is_set(), "派生任务入队后也必须受父任务取消约束"
    finally:
        first.release.set()
        second.release.set()


@pytest.mark.parametrize("reason", ["unregister", "lock_lost"])
def test_stop_during_first_fan_out_bucket_prevents_second_bucket(runtime, reason, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls = []

    def evolve(units, mode):
        calls.append(mode)
        entered.set()
        assert release.wait(5), "测试必须释放执行中的同步 Evolver"
        return EvolveResult(created_ids=["committed-before-cancel"])

    runtime.api._engine._evolver = SimpleNamespace(evolve=evolve)
    buckets = [Scope(org=SCOPE.org, user=SCOPE.user, session=str(i)) for i in range(2)]
    # 普通 mode 由 mode 感知枚举端口回退到 Engine 的原候选源；替换公开窄口，
    # 不依赖协调器内部保存的是旧回调还是新 mode 回调。
    monkeypatch.setattr(runtime.api._engine, "candidate_scopes", lambda: buckets)
    parent_id = _register(runtime, FanOutCandidate())
    try:
        assert entered.wait(5)
        child_id = runtime.scheduler.status(parent_id).detail["last_job_id"]
        _stop(runtime, reason)
        release.set()
        _wait_for(lambda: runtime.scheduler.status(child_id).status == JobStatus.CANCELLED)
        assert len(calls) == 1, "当前同步调用结束后不得开始第二个桶"
        info = runtime.scheduler.status(child_id)
        assert info.detail["partial_write"] == "true"
        assert info.detail["created_ids"] == "committed-before-cancel"
        assert info.detail["completed_groups"] == "1"
        assert info.detail["retry_requires_reconciliation"] == "true"
    finally:
        release.set()


def test_cancel_while_evolver_waits_in_thread_pool(runtime):
    """任务已过主循环检查但尚未取得工作线程时，取消仍阻止同步调用。"""
    occupied, release, resolved = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def occupy_worker():
        occupied.set()
        release.wait(5)

    class Resolver:
        async def resolve(self):
            resolved.set()
            return CandidateOutcome(groups=[CandidateGroup(scope=SCOPE)])

    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(occupy_worker)
        assert occupied.wait(5)
        scheduler = runtime.scheduler
        # 长间隔父任务仅用于取消归属，不在测试期间触发。
        parent = _BlockingJob()
        parent.interval = 60
        parent_id = asyncio.run(scheduler.submit(parent, Channel.BACKGROUND))

        async def submit_child():
            asyncio.get_running_loop().set_default_executor(executor)
            child = EvolveJob(
                scope=SCOPE,
                kv=runtime.kv,
                resolver=Resolver(),
                evolver=SimpleNamespace(evolve=lambda units, mode: calls.append(mode)),
            )
            child_id = await scheduler.submit(child, Channel.BACKGROUND)
            scheduler.link_child(child_id, parent_id)
            return child_id

        try:
            child_id = asyncio.run_coroutine_threadsafe(
                submit_child(),
                scheduler._runner.ensure_loop(),
            ).result(timeout=5)
            assert resolved.wait(5)
            scheduler.cancel(parent_id)
            release.set()
            _wait_for(lambda: scheduler.status(child_id).status == JobStatus.CANCELLED)
            assert calls == [], "线程池中尚未开始的 Evolver 必须检查取消信号"
        finally:
            release.set()


def test_engine_and_job_factory_reject_unbound_memory_consolidation(built_component, runtime):
    from jiuwen_memory.common.errors import ValidationError
    from jiuwen_memory.construction import Evolver
    from jiuwen_memory.control.engine import MemoryEngine
    from jiuwen_memory.control.jobs import JobFactory, JobType

    engine = built_component(MemoryEngine)
    jobs = built_component(JobFactory)
    evolver = built_component(Evolver)
    with pytest.raises(ValidationError, match="requires an authorized consolidation operation"):
        asyncio.run(engine.evolve(SCOPE, EvolveMode.MEMORY_CONSOLIDATE))
    with pytest.raises(ValidationError, match="requires an authorized consolidation operation"):
        jobs.get_job(JobType.EVOLVE, SCOPE, mode=EvolveMode.MEMORY_CONSOLIDATE, evolver=evolver)

    def operation(check_cancelled, groups, result):
        check_cancelled()
        assert groups is None
        result.updated_ids.append("already-committed")

    job_id = asyncio.run(engine.evolve(
        SCOPE, EvolveMode.MEMORY_CONSOLIDATE, consolidate_memory=operation,
    ))
    _wait_for(lambda: runtime.scheduler.status(job_id).status == JobStatus.SUCCEEDED)
    assert runtime.scheduler.status(job_id).detail["updated_ids"] == "already-committed"


def test_failed_second_target_releases_guards_without_advancing_the_first():
    from contextlib import nullcontext
    from unittest.mock import Mock

    from jiuwen_memory.construction.evolver_impl.memory_consolidation import MemoryConsolidation
    from jiuwen_memory.control.jobs_impl.evolve_job import run_consolidation

    owner = Scope(user="owner")
    store = Mock()
    store.consolidation_guard.side_effect = [nullcontext(), nullcontext()]
    store.consolidation_page.side_effect = [(17, []), RuntimeError("second target")]
    operation = MemoryConsolidation(store, None)

    def consolidate(run):
        for target in ("one", "two"):
            operation.consolidate_units(
                owner, [owner], target, Mock(), Mock(), Mock(), Mock(), Mock(), None, run=run,
            )
        return []

    with pytest.raises(RuntimeError, match="second target"):
        run_consolidation(consolidate, None, Mock(), EvolveResult())
    store.advance_consolidation.assert_not_called()


@pytest.mark.parametrize("fail_second", [False, True])
def test_all_targets_finish_before_documents_start(fail_second):
    from unittest.mock import Mock

    from jiuwen_memory.api.memory_api_impl.profile_ops import ProfileOpsMixin

    owner = Scope(user="owner")
    api = ProfileOpsMixin()
    api._ensure_audit_integrity_healthy = Mock()
    api._dreaming = Mock()
    api._document_mode = True
    api._profile_summary = Mock()
    api._long_term_summary = Mock()
    api._authorize_profile_owner = Mock()
    api._authorize = Mock()
    api._log_consolidation = Mock()
    api._profile_storage_access = Mock()
    api._consolidation_targets = Mock(return_value=[("one", [owner]), ("two", [owner])])
    api._consolidation_buckets = Mock(return_value=[owner])
    committed = []
    started = []
    documents = threading.Barrier(3, timeout=5)

    def consolidate(scope, security, check_cancelled, groups, path, *args):
        if fail_second and path == "two":
            raise RuntimeError("write failed")
        committed.append(path)

    def start(name):
        assert committed == ["one", "two"]
        started.append(name)
        documents.wait()

    def summarize(scope, security, check_cancelled, path, *args):
        start(path)
        return [path]

    def summarize_profile(*args):
        return start("profile")

    api._run_consolidation = consolidate
    api._summarize_target = summarize
    api._summarize_profile = summarize_profile
    result = EvolveResult()

    def run():
        api._execute_memory_consolidation(owner, Mock(), lambda: None, None, result)

    if fail_second:
        with pytest.raises(RuntimeError, match="write failed"):
            run()
        assert not started
    else:
        run()
        assert sorted(started) == ["one", "profile", "two"]
        assert result.summary_paths == ["one", "two"]
