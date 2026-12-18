"""Deterministic ingest cancellation at real Engine execution boundaries (#285)."""

# pylint: disable=protected-access

import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from itertools import product
from threading import Barrier, Event, Thread, current_thread
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.errors import BackendError, ConflictError, NotFoundError
from jiuwen_memory.common.ingest_cancellation import check_ingest_cancelled, ingest_cancel_signal
from jiuwen_memory.common.type_def import MemoryUnit, Scope, Segment
from jiuwen_memory.control.engine_impl.agent_engine import AgentEngine
from jiuwen_memory.control.engine_impl.cloud_engine import CloudEngine
from jiuwen_memory.control.engine_impl.in_memory_engine import InMemoryEngine
from jiuwen_memory.control.ingest_job import begin_ingest_write, record_ingest_units
from jiuwen_memory.control.job_impl import ingest_job
from jiuwen_memory.control.job_impl.ingest_job import InProcessIngestJobController
from jiuwen_memory.storage.kv import LeaseRenewal, kv_call_timeout
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore

pytestmark = pytest.mark.unit
SCOPE = Scope(org="acme", user="alice")
INGEST_ENGINES = (AgentEngine, CloudEngine, InMemoryEngine)
INGEST_STAGES = (
    "normalize", "classify", "write", "evolve", "evolve_read_failure", "procedural"
)


@pytest.mark.parametrize("outcome", ["succeeded", "failed", "cancelled"])
def test_terminal_persistence_failure_keeps_real_outcome_and_ids(monkeypatch, outcome) -> None:
    jobs = InProcessIngestJobController()
    entered, release, finished = Event(), Event(), Event()
    unit = MemoryUnit(id="known-written", scope=SCOPE, segments=[Segment(content="text")])
    persist, finish = jobs._persist, jobs._finished

    def fail_terminal(job, **kwargs):
        if job.status in {"succeeded", "failed", "cancelled"}:
            raise BackendError("terminal persist failed")
        return persist(job, **kwargs)

    def observe_finish(job_id, future):
        finish(job_id, future)
        finished.set()

    def task():
        begin_ingest_write()
        record_ingest_units([unit])
        entered.set()
        assert release.wait(5)
        if outcome == "failed":
            raise ValueError("business failure")
        return [unit]

    monkeypatch.setattr(jobs, "_persist", fail_terminal)
    monkeypatch.setattr(jobs, "_finished", observe_finish)
    try:
        job = jobs.submit(payload_id="p", source_ref="s", scope=SCOPE, task=task).job
        assert entered.wait(2)
        if outcome == "cancelled":
            jobs.cancel(job.id, scope=SCOPE)
        release.set()
        assert finished.wait(3), "worker must finish even when state persistence fails"
        result = jobs.status(job.id, scope=SCOPE)
        assert result.status == outcome
        assert result.unit_ids == (unit.id,)
        assert "terminal persist failed" in result.error
        if outcome == "failed":
            assert "business failure" in result.error
        assert not jobs._futures and not jobs._cancellations
        jobs.cancel(job.id, scope=SCOPE)  # Terminal idempotence, never KeyError.
        if outcome == "succeeded":
            assert jobs.submit(payload_id="p", source_ref="s", scope=SCOPE, task=task).reused
        else:
            with pytest.raises(ConflictError):
                jobs.submit(payload_id="p", source_ref="s", scope=SCOPE, task=task)
    finally:
        release.set()
        jobs.close()


def test_pending_cancel_releases_capacity_and_persists_retry_mapping() -> None:
    kv = InMemoryKVStore()
    jobs = InProcessIngestJobController(max_workers=1, max_pending_jobs=1, kv=kv)
    started, release, unwanted = Event(), Event(), Event()

    def blocked():
        started.set()
        assert release.wait(5), "test must release active worker"
        return []

    try:
        jobs.submit(payload_id="active", source_ref="a", scope=SCOPE, task=blocked)
        assert started.wait(2)
        pending = jobs.submit(
            payload_id="pending", source_ref="b", scope=SCOPE,
            task=lambda: unwanted.set() or [],
        ).job
        with pytest.raises(NotFoundError):
            jobs.cancel(pending.id, scope=Scope(org="acme", user="bob"))
        jobs.cancel(pending.id, scope=SCOPE)
        jobs.cancel(pending.id, scope=SCOPE)
        assert jobs.status(pending.id, scope=SCOPE).status == "cancelled"
        replacement = jobs.submit(
            payload_id="pending", source_ref="c", scope=SCOPE, task=lambda: []
        )
        assert not replacement.reused
        release.set()
        jobs.close()
        assert not unwanted.is_set(), "cancelled queued task must never execute"
        assert not jobs._futures and not jobs._cancellations
        jobs.cancel(pending.id, scope=SCOPE)
        jobs.cancel(replacement.job.id, scope=SCOPE)
    finally:
        release.set()
        jobs.close()
    reader = InProcessIngestJobController(kv=kv)
    try:
        assert reader.status(pending.id, scope=SCOPE).status == "cancelled"
        assert reader.submit(
            payload_id="pending", source_ref="c", scope=SCOPE, task=lambda: []
        ).job.id == replacement.job.id
    finally:
        reader.close()


@pytest.mark.parametrize(
    ("engine_type", "stage"),
    [
        (engine_type, stage)
        for engine_type, stage in product(INGEST_ENGINES, INGEST_STAGES)
        if not (engine_type is AgentEngine and stage == "procedural")
    ],
)
def test_running_ingest_cancellation(engine_type, stage) -> None:
    entered, release = Event(), Event()
    calls = []
    unit = MemoryUnit(id="written", scope=SCOPE, segments=[Segment(content="text")])

    def pause(name):
        calls.append(name)
        if name == stage:
            entered.set()
            assert release.wait(5), "test must release synchronous operation"

    def ingest(_payloads):
        pause("normalize")
        return [unit]

    def build(_units):
        pause("write")

    def evolve(_units, _mode):
        pause(stage)
        return SimpleNamespace(
            created_units=[] if stage == "evolve_read_failure" else [unit],
            created_ids=[unit.id],
        )

    kwargs = dict(
        ingestor=SimpleNamespace(ingest=ingest),
        classifier=SimpleNamespace(classify=lambda units: pause("classify")),
        index_builder=SimpleNamespace(build=build), retriever=None, scheduler=None,
        evolver=SimpleNamespace(evolve=evolve), lifecycle=None, kv=InMemoryKVStore(),
    )
    if engine_type is not InMemoryEngine:
        kwargs["domain_store"] = None
    engine = engine_type(**kwargs)
    if stage == "evolve_read_failure":
        def fail_read(*args):
            raise ValueError("read after write failed")
        engine._load = fail_read
    jobs = InProcessIngestJobController()
    try:
        submission = jobs.submit(
            payload_id="payload", source_ref="source", scope=SCOPE,
            task=lambda: asyncio.run(engine.write(
                "text", SCOPE, system_metadata={
                    "infer": stage in {"evolve", "evolve_read_failure"},
                    "procedural": stage == "procedural",
                }
            )),
        )
        assert entered.wait(2), "ingest must reach the selected operation"
        jobs.cancel(submission.job.id, scope=SCOPE)
        jobs.cancel(submission.job.id, scope=SCOPE)
        running = jobs.status(submission.job.id, scope=SCOPE)
        assert running.status == "running", "cancel request is not execution completion"
        assert running.cancel_requested
        future = jobs._futures[submission.job.id]
        release.set()
        future.result(timeout=3)
        result = jobs.status(submission.job.id, scope=SCOPE)
        assert result.status == ("failed" if stage == "evolve_read_failure" else "cancelled")
        written = stage in {"write", "evolve", "evolve_read_failure", "procedural"}
        assert result.partial_write is written
        assert result.retry_requires_reconciliation is written
        assert result.unit_ids == ((unit.id,) if written else ())
        if not written:
            assert "write" not in calls and "evolve" not in calls
        else:
            with pytest.raises(ConflictError):
                jobs.submit(payload_id="payload", source_ref="source", scope=SCOPE, task=lambda: [])
    finally:
        release.set()
        jobs.close()


@pytest.mark.parametrize("engine_type", [CloudEngine, InMemoryEngine])
def test_cancel_after_middle_write_preserves_ids_without_scheduling(engine_type) -> None:
    entered, release = Event(), Event()
    scheduled = []
    unit = MemoryUnit(id="middle", scope=SCOPE, segments=[Segment(content="text")])

    def build(units):
        entered.set()
        assert release.wait(5)

    async def submit(*args, **kwargs):
        scheduled.append(args)

    kwargs = dict(
        ingestor=SimpleNamespace(ingest=lambda payloads: [unit]),
        index_builder=SimpleNamespace(build=build), retriever=None,
        scheduler=SimpleNamespace(validate=lambda job: None, submit=submit),
        evolver=object(), lifecycle=None, kv=InMemoryKVStore(),
        job_factory=SimpleNamespace(get_job=lambda *args, **kwargs: object()),
    )
    if engine_type is CloudEngine:
        kwargs["domain_store"] = None
    engine = engine_type(**kwargs)
    jobs = InProcessIngestJobController()
    try:
        job = jobs.submit(
            payload_id="middle", source_ref="source", scope=SCOPE,
            task=lambda: asyncio.run(engine.write(
                "text", SCOPE, system_metadata={"infer": True, "middle": True}
            )),
        ).job
        assert entered.wait(2)
        jobs.cancel(job.id, scope=SCOPE)
        release.set()
        jobs.close()
        result = jobs.status(job.id, scope=SCOPE)
        assert result.status == "cancelled"
        assert result.unit_ids == (unit.id,)
        assert result.retry_requires_reconciliation
        assert not scheduled, "cancellation must prevent the next scheduled stage"
    finally:
        release.set()
        jobs.close()


def test_real_failure_is_not_masked_by_cancellation() -> None:
    started, release = Event(), Event()
    jobs = InProcessIngestJobController()

    def fail():
        started.set()
        assert release.wait(5)
        raise ValueError("real failure")

    try:
        job = jobs.submit(payload_id="p", source_ref="s", scope=SCOPE, task=fail).job
        assert started.wait(2)
        jobs.cancel(job.id, scope=SCOPE)
        release.set()
        jobs.close()
        assert jobs.status(job.id, scope=SCOPE).status == "failed"
        assert jobs.status(job.id, scope=SCOPE).error == "real failure"
    finally:
        release.set()
        jobs.close()


@pytest.mark.parametrize("committed", [False, True], ids=["before-commit", "lost-ack"])
def test_transient_terminal_cas_failure_converges_across_replicas(monkeypatch, committed):
    kv = InMemoryKVStore()
    owner = InProcessIngestJobController(kv=kv)
    observer = InProcessIngestJobController(kv=kv)
    cas = kv.compare_and_swap
    interrupted = Event()
    unit = MemoryUnit(id="written", scope=SCOPE, segments=[Segment(content="once")])

    def interrupt_once(scope, key, expected, value):
        if (
            not interrupted.is_set()
            and key.startswith("/ingest/jobs/")
            and json.loads(value)["status"] == "succeeded"
        ):
            interrupted.set()
            if committed:
                assert cas(scope, key, expected, value), "lost ACK follows the write"
            raise BackendError("connection lost during terminal CAS")
        return cas(scope, key, expected, value)

    def task():
        begin_ingest_write()
        record_ingest_units([unit])
        return [unit]

    monkeypatch.setattr(kv, "compare_and_swap", interrupt_once)
    try:
        job = owner.submit(scope=SCOPE, payload_id="p", source_ref="s", task=task).job
        owner.close()
        assert interrupted.is_set(), "terminal CAS fault was not exercised"
        result = observer.status(job.id, scope=SCOPE)
        assert result.status == "succeeded" and result.unit_ids == (unit.id,)
        assert result == owner.status(job.id, scope=SCOPE), "owner and observer must converge"
        retry = observer.submit(scope=SCOPE, payload_id="p", source_ref="s", task=task)
        assert retry.reused and retry.job.id == job.id, "retry must reuse the completed job"
    finally:
        owner.close()
        observer.close()


def test_terminal_read_failure_preserves_returned_unit_and_reconciles(monkeypatch):
    kv = InMemoryKVStore()
    owner, observer = (InProcessIngestJobController(kv=kv) for _ in range(2))
    read = kv.get
    interrupt = Event()
    unit = MemoryUnit(id="committed", scope=SCOPE, segments=[Segment(content="committed")])

    def fail_once(scope, key):
        if interrupt.is_set() and key.startswith("/ingest/jobs/"):
            interrupt.clear()
            raise BackendError("disconnected before publishing the result")
        return read(scope, key)

    def task():
        interrupt.set()
        return [unit]

    monkeypatch.setattr(kv, "get", fail_once)
    try:
        job = owner.submit(scope=SCOPE, payload_id="p", source_ref="s", task=task).job
        owner.close()
        result = observer.status(job.id, scope=SCOPE)
        assert not interrupt.is_set()
        assert result.status == "succeeded" and result.unit_ids == (unit.id,)
        assert owner.status(job.id, scope=SCOPE) == result
    finally:
        owner.close()
        observer.close()


def test_interrupted_running_job_retains_ids_returned_by_its_original_worker():
    kv = InMemoryKVStore()
    owner, observer = (InProcessIngestJobController(kv=kv) for _ in range(2))
    written, release = Event(), Event()
    unit = MemoryUnit(id="late-unit", scope=SCOPE, segments=[Segment(content="already written")])

    def task():
        begin_ingest_write()
        kv.insert(SCOPE, unit.id, b"committed")
        written.set()
        assert release.wait(5), "keep the worker in the synchronous write until recovery"
        return [unit]

    def resubmit():
        return observer.submit(
            scope=SCOPE, payload_id="p", source_ref="s", task=lambda: pytest.fail("ran twice")
        )

    try:
        job = owner.submit(scope=SCOPE, payload_id="p", source_ref="s", task=task).job
        assert written.wait(5)
        owner._shared.end_lease(job.scope, job.id)
        with pytest.raises(ConflictError):
            resubmit()
        recovered = observer.status(job.id, scope=SCOPE)
        assert recovered.status == "failed" and recovered.retry_requires_reconciliation
        assert recovered.partial_write and not recovered.unit_ids
        release.set()
        owner.close()

        observed = observer.status(job.id, scope=SCOPE)
        assert observed.unit_ids == (unit.id,), "the completed write must be available for review"
        assert observed.status == "failed" and observed.error == recovered.error
        assert observed.partial_write and observed.retry_requires_reconciliation
        assert owner.status(job.id, scope=SCOPE) == observed
        with pytest.raises(ConflictError):
            resubmit()
    finally:
        release.set()
        owner.close()
        observer.close()


@pytest.mark.parametrize("checkpoint", [True, False])
def test_lease_loss_without_remote_recovery_is_not_a_user_cancellation(checkpoint):
    kv = InMemoryKVStore()
    owner, observer = (InProcessIngestJobController(kv=kv) for _ in range(2))
    entered = Event()
    unit = MemoryUnit(id="written", scope=SCOPE, segments=[Segment(content="written")])

    def task():
        begin_ingest_write()
        record_ingest_units([unit])
        entered.set()
        assert ingest_cancel_signal.get().wait(4), "monitor must wake the worker on lease loss"
        if checkpoint:
            check_ingest_cancelled()
        return [unit]

    try:
        job = owner.submit(scope=SCOPE, payload_id="p", source_ref="s", task=task).job
        assert entered.wait(4)
        owner._shared.end_lease(job.scope, job.id)
        owner.close()
        outcome = observer.status(job.id, scope=SCOPE)
        assert outcome.status == ("failed" if checkpoint else "succeeded")
        assert not outcome.cancel_requested
        assert outcome.unit_ids == (unit.id,)
        assert outcome.partial_write is checkpoint
        assert outcome.retry_requires_reconciliation is checkpoint
        if checkpoint:
            assert "interrupted" in outcome.error
    finally:
        owner.close()
        observer.close()


def test_transient_checkpoint_read_failure_does_not_abort_ingest(monkeypatch):
    kv = InMemoryKVStore()
    owner = InProcessIngestJobController(kv=kv)
    read = kv.get

    def task():
        with monkeypatch.context() as patch:
            def disconnected(scope, key):
                if ingest_cancel_signal.get() is not None:
                    raise BackendError("temporary KV disconnect")
                return read(scope, key)

            patch.setattr(kv, "get", disconnected)
            begin_ingest_write()
        return []

    try:
        job = owner.submit(scope=SCOPE, payload_id="p", source_ref="s", task=task).job
        owner.close()
        assert owner.status(job.id, scope=SCOPE).status == "succeeded"
    finally:
        owner.close()


def test_known_write_after_cancel_always_requires_reconciliation():
    kv = InMemoryKVStore()
    owner = InProcessIngestJobController(kv=kv)
    entered, release = Event(), Event()
    unit = MemoryUnit(id="written", scope=SCOPE, segments=[Segment(content="written")])

    def task():
        record_ingest_units([unit])
        entered.set()
        assert release.wait(5)
        return [unit]

    try:
        job = owner.submit(scope=SCOPE, payload_id="p", source_ref="s", task=task).job
        assert entered.wait(4)
        owner.cancel(job.id, scope=SCOPE)
        release.set()
        owner.close()
        result = owner.status(job.id, scope=SCOPE)
        assert result.status == "cancelled" and result.unit_ids == (unit.id,)
        assert result.partial_write and result.retry_requires_reconciliation
    finally:
        release.set()
        owner.close()


@pytest.mark.parametrize("operation", ["submit", "cancel", "recover"])
def test_shared_ingest_stops_retrying_repeated_cas_contention(monkeypatch, operation):
    kv = InMemoryKVStore()
    owner = InProcessIngestJobController(kv=kv)
    entered, release = Event(), Event()

    def task():
        entered.set()
        assert release.wait(5)
        return []

    attempts = 0
    swap = kv.compare_and_swap

    def lose_cas(scope, key, expected, value):
        nonlocal attempts
        if current_thread() is not caller:
            return swap(scope, key, expected, value)
        attempts += 1
        assert attempts < 20, "the operation must stop after bounded CAS contention"
        return False

    caller = current_thread()
    submit = dict(scope=SCOPE, payload_id="p", source_ref="s", task=task)
    try:
        if operation != "submit":
            job = owner.submit(**submit).job
            assert entered.wait(4)
            if operation == "recover":
                owner._shared.end_lease(job.scope, job.id)
        monkeypatch.setattr(kv, "compare_and_swap", lose_cas)
        with pytest.raises(BackendError):
            if operation == "cancel":
                owner.cancel(job.id, scope=SCOPE)
            else:
                owner.submit(**submit)
        assert attempts > 1
    finally:
        release.set()
        owner.close()


def test_slow_monitor_read_does_not_hold_the_controller_lock(monkeypatch):
    kv = InMemoryKVStore()
    owner = InProcessIngestJobController(kv=kv)
    read = kv.get
    monitoring, resume_monitor, task_started, resume_task, queried = (Event() for _ in range(5))
    observed = []

    def slow_read(scope, key):
        if kv_call_timeout.get() is not None and not monitoring.is_set():
            monitoring.set()
            assert resume_monitor.wait(5)
        return read(scope, key)

    def task():
        task_started.set()
        assert resume_task.wait(5)
        return []

    def query():
        observed.append(owner.status(job.id, scope=SCOPE).status)
        queried.set()

    monkeypatch.setattr(kv, "get", slow_read)
    reader = None
    try:
        job = owner.submit(scope=SCOPE, payload_id="p", source_ref="s", task=task).job
        assert task_started.wait(4) and monitoring.wait(4)
        reader = Thread(target=query)
        reader.start()
        assert queried.wait(1), "a slow monitor read must not block status"
        assert observed == ["running"]
    finally:
        resume_monitor.set()
        resume_task.set()
        if reader is not None:
            reader.join()
        owner.close()


@pytest.mark.parametrize("operation", ["lookup", "claim", "start", "cancel", "finish"])
def test_slow_shared_ingest_io_does_not_block_unrelated_jobs(monkeypatch, operation):
    kv = InMemoryKVStore()
    owner = InProcessIngestJobController(kv=kv, max_workers=2, max_pending_jobs=2)
    read, swap = kv.get, kv.compare_and_swap
    io_entered, io_release = Event(), Event()
    task_entered, task_release = Event(), Event()
    other_entered, other_release = Event(), Event()
    transition = {
        "start": ("running", False), "cancel": ("running", True), "finish": ("succeeded", False),
    }.get(operation)

    def pause_io():
        io_entered.set()
        assert io_release.wait(8), "test must release the paused KV call"

    def slow_read(scope, key):
        if operation == "lookup" and key == "/ingest/payloads/slow":
            pause_io()
        return read(scope, key)

    def slow_swap(scope, key, expected, value):
        if operation == "claim" and key == "/ingest/payloads/slow":
            pause_io()
        if transition is not None and key.startswith("/ingest/jobs/"):
            record = json.loads(value)
            if record["payload_id"] == "slow" and (
                record["status"], record["cancel_requested"],
            ) == transition:
                pause_io()
        return swap(scope, key, expected, value)

    def task(entered, release):
        entered.set()
        assert release.wait(8)
        return []

    def submit_slow():
        return owner.submit(
            scope=SCOPE, payload_id="slow", source_ref="s",
            task=lambda: task(task_entered, task_release),
        ).job

    def progress_other_jobs():
        if operation == "finish":
            assert owner.status(slow_job.id, scope=SCOPE).status == "running"
        assert owner.status(other.id, scope=SCOPE).status == "running"
        owner.cancel(other.id, scope=SCOPE)
        assert owner.status(other.id, scope=SCOPE).cancel_requested
        return owner.submit(scope=SCOPE, payload_id="new", source_ref="n", task=lambda: [])

    monkeypatch.setattr(kv, "get", slow_read)
    monkeypatch.setattr(kv, "compare_and_swap", slow_swap)
    with closing(owner), ThreadPoolExecutor(max_workers=2) as callers:
        try:
            other = owner.submit(
                scope=SCOPE, payload_id="other", source_ref="o",
                task=lambda: task(other_entered, other_release),
            ).job
            assert other_entered.wait(4)
            if operation in {"lookup", "claim", "start"}:
                slow_call = callers.submit(submit_slow)
            else:
                slow_job = submit_slow()
                assert task_entered.wait(4)
                if operation == "cancel":
                    slow_call = callers.submit(owner.cancel, slow_job.id, scope=SCOPE)
                else:
                    task_release.set()
                    slow_call = None
            assert io_entered.wait(4)
            assert not callers.submit(progress_other_jobs).result(timeout=2).reused
        finally:
            io_release.set()
            task_release.set()
            other_release.set()
        if slow_call is not None:
            slow_call.result(timeout=4)


@pytest.mark.parametrize("operation", ["get", "renew_leases", "compare_and_swap"])
def test_one_slow_job_does_not_expire_another_jobs_lease(monkeypatch, operation):
    lease = 0.9
    monkeypatch.setattr(ingest_job.ingest_store, "LEASE_SECONDS", lease)
    kv = InMemoryKVStore()
    owner = InProcessIngestJobController(kv=kv, max_workers=2)
    observer = InProcessIngestJobController(kv=kv)
    blocked, resume, release = Event(), Event(), Event()
    original = getattr(kv, operation)
    started = Barrier(3, timeout=4)
    finish_first = Event()
    budgets = []

    def task(done):
        started.wait()
        assert done.wait(8)
        return []

    def busy_row(keys, *, ttl, deadline):
        # The backend skips one locked row while the rest of the batch commits.
        held = [(scope, key) for scope, key in keys if key.endswith(first.id)]
        if not held:
            return original(keys, ttl=ttl, deadline=deadline)
        budgets.append(deadline - time.monotonic())
        blocked.set()
        others = [item for item in keys if item not in held]
        results = iter(original(others, ttl=ttl, deadline=deadline))
        return [LeaseRenewal.RETRY if item in held else next(results) for item in keys]

    def slow_call(scope, key, *args, **kwargs):
        if key.endswith(first.id):
            if operation == "compare_and_swap" and kv_call_timeout.get() is None:
                raise BackendError("force terminal publication into the monitor")
            budgets.append(kv_call_timeout.get())
            blocked.set()
            assert resume.wait(6)
        return original(scope, key, *args, **kwargs)

    try:
        first = owner.submit(
            scope=SCOPE, payload_id="first", source_ref="a", task=lambda: task(finish_first),
        ).job
        other = owner.submit(
            scope=SCOPE, payload_id="other", source_ref="b", task=lambda: task(release),
        ).job
        started.wait()
        monkeypatch.setattr(kv, operation, busy_row if operation == "renew_leases" else slow_call)
        if operation == "compare_and_swap":
            finish_first.set()
        assert blocked.wait(3), "first job must be blocked in the backend"
        time.sleep(lease * 1.5)
        if operation == "renew_leases":
            assert len(budgets) >= 2 and all(0 < budget <= lease / 6 for budget in budgets)
        else:
            assert budgets == [lease / 3], "only one bounded poll may be in flight per job"
        if operation == "compare_and_swap":
            assert observer.status(first.id, scope=SCOPE).status == "running"
        assert observer.status(other.id, scope=SCOPE).status == "running"
        duplicate = observer.submit(
            scope=SCOPE, payload_id="other", source_ref="b", task=lambda: [],
        )
        assert duplicate.reused and duplicate.job.id == other.id
    finally:
        resume.set()
        finish_first.set()
        release.set()
        owner.close()
        observer.close()


def test_transient_lease_renewal_retries_before_the_regular_interval(monkeypatch):
    monkeypatch.setattr(ingest_job.ingest_store, "LEASE_SECONDS", 2.4)
    kv = InMemoryKVStore()
    owner = InProcessIngestJobController(kv=kv)
    renew = kv.renew_leases
    renewed, release = Event(), Event()
    attempts = []

    def transient(keys, **kwargs):
        attempts.append(time.monotonic())
        if len(attempts) == 1:
            raise BackendError("temporary renewal failure")
        results = renew(keys, **kwargs)
        renewed.set()
        return results

    def task():
        assert release.wait(5)
        return []

    monkeypatch.setattr(kv, "renew_leases", transient)
    try:
        job = owner.submit(scope=SCOPE, payload_id="p", source_ref="s", task=task).job
        assert renewed.wait(3)
        assert attempts[1] - attempts[0] < 0.8, "retry before the next regular renewal"
        assert owner.status(job.id, scope=SCOPE).status == "running"
    finally:
        release.set()
        owner.close()


def test_missing_job_record_stops_background_terminal_publication(monkeypatch):
    kv = InMemoryKVStore()
    owner = InProcessIngestJobController(kv=kv)
    read = kv.get
    entered, release, publication_attempted = Event(), Event(), Event()
    monitor_reads = []

    def observe_read(scope, key):
        try:
            return read(scope, key)
        except NotFoundError:
            if (
                key.startswith("/ingest/jobs/")
                and kv_call_timeout.get() is not None
                and owner._unpublished
            ):
                monitor_reads.append(key)
                publication_attempted.set()
            raise

    def task():
        entered.set()
        assert release.wait(5)
        return []

    monkeypatch.setattr(kv, "get", observe_read)
    try:
        job = owner.submit(scope=SCOPE, payload_id="p", source_ref="s", task=task).job
        assert entered.wait(3)
        with owner._lock:
            kv.delete(SCOPE, f"/ingest/jobs/{job.id}")
            release.set()
        assert publication_attempted.wait(3)
        with owner._lock:
            monitor = owner._monitor
        if monitor is not None:
            monitor.join(2)
            assert not monitor.is_alive(), "a confirmed missing job must stop background retries"
        assert monitor_reads == [f"/ingest/jobs/{job.id}"]
        assert owner.status(job.id, scope=SCOPE).status == "succeeded"
    finally:
        release.set()
        with pytest.raises(BackendError, match="terminal results still require persistence"):
            owner.close()


@pytest.mark.parametrize("recovery", ["monitor", "drain", "failed_drain", "blocked", "contended"])
def test_terminal_outage_is_reconciled_without_rerunning_the_task(monkeypatch, recovery):
    kv = InMemoryKVStore()
    owner, observer = (InProcessIngestJobController(kv=kv) for _ in range(2))
    cas, finish = kv.compare_and_swap, owner._finished
    available, worker_finished, persisted = Event(), Event(), Event()
    attempts = []
    blocked = Event()
    budgets = []
    unit = MemoryUnit(id="produced-once", scope=SCOPE, segments=[Segment(content="payload")])

    def fail_terminal_while_offline(scope, key, expected, value):
        if key.startswith("/ingest/jobs/") and json.loads(value)["status"] == "succeeded":
            attempts.append(key)
            if not available.is_set():
                if recovery == "failed_drain" and worker_finished.is_set():
                    budgets.append(kv_call_timeout.get())
                if recovery == "blocked" and worker_finished.is_set():
                    blocked.set()
                    available.wait(2)
                raise BackendError("terminal writes unavailable")
            changed = cas(scope, key, expected, value)
            if changed:
                persisted.set()
            return changed
        return cas(scope, key, expected, value)

    def finished(job_id, future):
        finish(job_id, future)
        worker_finished.set()

    def task():
        begin_ingest_write()
        kv.insert(SCOPE, unit.id, b"exactly once")
        return [unit]

    monkeypatch.setattr(kv, "compare_and_swap", fail_terminal_while_offline)
    monkeypatch.setattr(owner, "_finished", finished)
    try:
        job = owner.submit(scope=SCOPE, payload_id="p", source_ref="s", task=task).job
        assert worker_finished.wait(5), "wait until the immediate retries have been exhausted"
        assert len(attempts) >= 2
        assert owner.status(job.id, scope=SCOPE).unit_ids == (unit.id,)
        assert observer.status(job.id, scope=SCOPE).status == "running", (
            "keep the lease until a durable outcome exists"
        )
        if recovery in {"failed_drain", "blocked", "contended"}:
            owner._leases.budget = 0.15
            with ThreadPoolExecutor(1) as executor:
                if recovery == "contended":
                    owner._flush_lock.acquire()
                try:
                    with pytest.raises(BackendError, match=job.id):
                        executor.submit(owner.close, wait=True).result(timeout=0.75)
                    if recovery == "blocked":
                        assert blocked.is_set()
                    if recovery == "failed_drain":
                        assert 0 < budgets[1] < budgets[0] <= owner._leases.budget
                    assert job.id in owner._unpublished
                finally:
                    if recovery == "contended":
                        owner._flush_lock.release()
            assert owner._monitor is not None and owner._monitor.is_alive(), (
                "monitor must stay alive to renew leases while retryable results remain"
            )
        available.set()
        if recovery != "monitor":
            owner.close(wait=True)
        assert persisted.wait(5), "the terminal result must be republished without resubmission"
        result = observer.status(job.id, scope=SCOPE)
        assert result.status == "succeeded" and result.unit_ids == (unit.id,) and not result.error
        assert owner.status(job.id, scope=SCOPE) == result
        assert observer.submit(scope=SCOPE, payload_id="p", source_ref="s", task=task).reused
    finally:
        available.set()
        owner.close()
        observer.close()
