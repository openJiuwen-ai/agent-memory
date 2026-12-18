# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""摄入任务经真实提取编排后的失败回执与重提行为。"""

import asyncio
from contextlib import closing
from dataclasses import replace
from functools import partial
from threading import Event
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.errors import ConflictError, LLMTimeoutError
from jiuwen_memory.common.ingest_cancellation import IngestCancelled
from jiuwen_memory.common.lock.lock_impl.in_memory_lock import InMemoryLockProvider
from jiuwen_memory.common.type_def import memory_key
from jiuwen_memory.construction.evolver import EvolveResult, GroupedExtractResult
from jiuwen_memory.construction.evolver_impl.orchestrating_evolver import OrchestratingEvolver
from jiuwen_memory.construction.index_builder_impl.forward_index_builder import (
    ForwardIndexBuilder,
)
from jiuwen_memory.control.application.command import MemoryCommandService
from jiuwen_memory.control.engine_impl.cloud_engine import CloudEngine
from jiuwen_memory.control.executor_impl.thread_pool import ThreadPoolBlockingExecutor
from jiuwen_memory.control.ingest_job import IngestCancellation, ingest_cancellation
from jiuwen_memory.control.job_impl.ingest_job import InProcessIngestJobController
from jiuwen_memory.control.types import BatchWriteItem
from jiuwen_memory.control.write_orchestrator_impl.grouped import GroupedWriteOrchestrator
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from tests.conftest import make_storage
from tests.unit.construction.fixtures import capture_created
from tests.unit.construction.test_evolver_grouped_extract import (
    _SCOPE,
    _evolver,
    _unit,
)

pytestmark = pytest.mark.unit


class _ReceiptEvolver(OrchestratingEvolver):
    """Tests drive the same extract, index and persistence paths as the built-in evolver."""

    @property
    def domain(self):
        return self._domain

    @property
    def index(self):
        return self._index

    @property
    def extractor(self):
        return self._extractor

    def persist(self, units):
        return self._persist(units)


_receipt_evolver = partial(_evolver, evolver_type=_ReceiptEvolver)


def _engine(kv, evolver, executor=None):
    return CloudEngine(
        domain_store=evolver.domain,
        ingestor=SimpleNamespace(ingest=lambda _: [_unit("src", "two facts")]),
        classifier=None, index_builder=evolver.index, retriever=None, scheduler=None,
        evolver=evolver, lifecycle=None, kv=kv, executor=executor,
    )


def _run_ingest(kv, evolver, *, grouped=True, prior_write=False):
    command = MemoryCommandService(
        _engine(kv, evolver),
        GroupedWriteOrchestrator(lock=InMemoryLockProvider(wait_timeout_ms=5000)),
    )

    async def write():
        if prior_write:
            await command.write("two facts", _SCOPE)
        return await command.write(
            "two facts", _SCOPE, system_metadata={"infer": True}, merge_extract=grouped,
        )

    with closing(InProcessIngestJobController(kv=kv)) as jobs:
        job = jobs.submit(
            payload_id="p", source_ref="s", scope=_SCOPE, task=lambda: asyncio.run(write()),
        ).job
    with closing(InProcessIngestJobController(kv=kv)) as reader:
        return reader.status(job.id, scope=_SCOPE)


@pytest.mark.parametrize("error", [ValueError("lost reply"), IngestCancelled("cancelled"), None])
def test_unknown_grouped_failure_cannot_replay(error) -> None:
    kv = InMemoryKVStore()
    evolver = _receipt_evolver(kv, derived=[], hits={})

    def plugin(_units):
        evolver.index.build([_unit("independent", "fact", ["src"])])
        if error is not None:
            raise error
        return None  # 写入后的无效回执同样无法证明未提交

    evolver.evolve_grouped = plugin
    result = _run_ingest(kv, evolver)
    assert kv.exists(_SCOPE, memory_key("independent"))
    assert result.status == ("cancelled" if isinstance(error, IngestCancelled) else "failed")
    assert result.unit_ids == ()
    assert result.partial_write and result.retry_requires_reconciliation
    with closing(InProcessIngestJobController(kv=kv)) as reader, pytest.raises(ConflictError):
        reader.submit(payload_id="p", source_ref="s", scope=_SCOPE, task=lambda: [])


@pytest.mark.parametrize("after_write", [False, True])
def test_non_grouped_failure_preserves_baseline(after_write) -> None:
    kv = InMemoryKVStore()
    evolver = _receipt_evolver(kv, derived=[], hits={})

    def plugin(_units, _mode):
        if after_write:
            evolver.index.build([_unit("independent", "fact", ["src"])])
        raise ValueError("failed")

    evolver.evolve = plugin
    result = _run_ingest(kv, evolver, grouped=False)
    assert kv.exists(_SCOPE, memory_key("independent")) is after_write
    assert result.status == "failed" and result.unit_ids == ()
    assert result.partial_write and result.retry_requires_reconciliation


def test_cancel_before_grouped_commit_can_retry() -> None:
    kv = InMemoryKVStore()
    evolver = _receipt_evolver(kv, derived=[], hits={})

    def cancel(_units, *, context):
        raise IngestCancelled("cancelled during extraction")

    evolver.extractor.extract = cancel
    result = _run_ingest(kv, evolver)
    assert result.status == "cancelled" and result.unit_ids == ()
    assert not result.partial_write and not result.retry_requires_reconciliation
    with closing(InProcessIngestJobController(kv=kv)) as reader:
        retry = reader.submit(payload_id="p", source_ref="s", scope=_SCOPE, task=lambda: [])
    assert not retry.reused and retry.job.id != result.id


@pytest.mark.parametrize("prior_write", [False, True])
def test_extract_not_committed_does_not_clear_previous_receipts(prior_write) -> None:
    kv = InMemoryKVStore()
    evolver = _receipt_evolver(kv, derived=[], hits={})

    def timeout(_units, *, context):
        raise LLMTimeoutError("extraction timed out")

    evolver.extractor.extract = timeout
    result = _run_ingest(kv, evolver, prior_write=prior_write)
    assert result.status == "failed" and "extraction timed out" in result.error
    assert result.retry_requires_reconciliation is prior_write
    assert result.unit_ids == (("src",) if prior_write else ())


@pytest.mark.parametrize("grouped", [True, False])
def test_partial_group_retains_confirmed_ids(grouped) -> None:
    kv = InMemoryKVStore()

    class FailOnSecond(ForwardIndexBuilder):
        def build(self, units, *, mode=None):
            if units[0].id == "two":
                raise ValueError("failed on second candidate")
            super().build(units)

    evolver = _receipt_evolver(
        kv, derived=[_unit("one", "first", ["src"]), _unit("two", "second", ["src"])],
        hits={}, builder=FailOnSecond(make_storage(kv=kv)),
    )
    result = _run_ingest(kv, evolver, grouped=grouped)
    assert kv.exists(_SCOPE, memory_key("one")) and not kv.exists(_SCOPE, memory_key("two"))
    assert result.status == "failed" and result.retry_requires_reconciliation
    assert result.unit_ids == ("one",)


@pytest.mark.parametrize("reply", ["full", "ids", "failure"])
def test_only_receipts_in_ingest_scope_are_visible(reply) -> None:
    kv = InMemoryKVStore()
    evolver = _receipt_evolver(kv, derived=[], hits={})

    def plugin(_units):
        foreign = replace(_unit("foreign", "foreign"), scope=replace(_SCOPE, session="elsewhere"))
        units = [foreign, _unit("local", "local")]
        ids = evolver.persist(units)
        if reply == "failure":
            raise ValueError("failure after commit")
        if reply == "ids":
            return GroupedExtractResult(EvolveResult(created_ids=ids))
        return GroupedExtractResult(EvolveResult(created_ids=ids, created_units=units))

    evolver.evolve_grouped = plugin
    result = _run_ingest(kv, evolver)
    assert result.status == ("failed" if reply == "failure" else "succeeded")
    assert result.unit_ids == ("local",)


def test_foreign_receipt_does_not_reload_local_namesake() -> None:
    kv = InMemoryKVStore()
    evolver = _receipt_evolver(kv, derived=[], hits={})
    evolver.index.build([_unit("same", "older local memory")])

    def plugin(_units, _mode):
        unit = replace(_unit("same", "foreign"), scope=replace(_SCOPE, agent="other"))
        return EvolveResult(created_ids=evolver.persist([unit]))

    evolver.evolve = plugin
    result = _run_ingest(kv, evolver, grouped=False)
    assert result.status == "succeeded" and result.unit_ids == ()


@pytest.mark.parametrize("local_first", [False, True])
def test_id_only_result_reloads_new_local_namesake_once(local_first) -> None:
    kv = InMemoryKVStore()
    evolver = _receipt_evolver(kv, derived=[], hits={})
    state = IngestCancellation(Event(), scope=_SCOPE)

    def plugin(_units, _mode):
        local = _unit("same", "new local")
        foreign = replace(_unit("same", "foreign"), scope=replace(_SCOPE, agent="other"))
        units = [local, foreign] if local_first else [foreign, local]
        return EvolveResult(created_ids=evolver.persist(units))

    evolver.evolve = plugin
    token = ingest_cancellation.set(state)
    try:
        units = asyncio.run(_engine(kv, evolver).write(
            "two facts", _SCOPE, system_metadata={"infer": True},
        ))
    finally:
        ingest_cancellation.reset(token)
    assert [(unit.id, unit.content) for unit in units] == [("same", "new local")]
    assert state.unit_ids == ("same",)


def test_foreign_receipt_does_not_hide_legacy_id_in_next_call() -> None:
    kv = InMemoryKVStore()
    evolver = _receipt_evolver(kv, derived=[], hits={})
    state = IngestCancellation(Event(), scope=_SCOPE)
    item = BatchWriteItem("two facts", scope=_SCOPE, system_metadata={"infer": True})
    engine = _engine(kv, evolver)

    def foreign(_units):
        unit = replace(_unit("same", "foreign"), scope=replace(_SCOPE, agent="other"))
        return GroupedExtractResult(EvolveResult(created_ids=evolver.persist([unit])))

    def legacy(_units):
        evolver.index.build([_unit("same", "local")])
        return GroupedExtractResult(EvolveResult(created_ids=["same"]))

    token = ingest_cancellation.set(state)
    try:
        evolver.evolve_grouped = foreign
        asyncio.run(engine.write_group([item], merge_extract=True))
        assert state.write_started and state.unit_ids == ()
        evolver.evolve_grouped = legacy
        asyncio.run(engine.write_group([item], merge_extract=True))
        assert state.unit_ids == ("same",)
    finally:
        ingest_cancellation.reset(token)


@pytest.mark.parametrize("change", [
    "updated_ids", "superseded_ids", "forgotten_ids", "archived_ids", "duplicate_ids", None,
])
def test_remote_cancel_after_grouped_result_only_blocks_real_changes(change) -> None:
    kv = InMemoryKVStore()
    evolver = _receipt_evolver(kv, derived=[], hits={})
    evolver.index.build([_unit("old", "original")])
    entered, release = Event(), Event()
    changed = change not in {None, "duplicate_ids"}

    def plugin(_units):
        if changed:
            evolver.index.update([_unit("old", "changed")])
        entered.set()
        assert release.wait(3)
        return GroupedExtractResult(EvolveResult(**({change: ["old"]} if change else {})))

    evolver.evolve_grouped = plugin
    command = MemoryCommandService(
        _engine(kv, evolver),
        GroupedWriteOrchestrator(lock=InMemoryLockProvider(wait_timeout_ms=5000)),
    )

    def task():
        return asyncio.run(command.write("fact", _SCOPE, system_metadata={"infer": True}))

    with closing(InProcessIngestJobController(kv=kv)) as reader:
        with closing(InProcessIngestJobController(kv=kv)) as jobs:
            job = jobs.submit(payload_id="p", source_ref="s", scope=_SCOPE, task=task).job
            assert entered.wait(2)
            reader.cancel(job.id, scope=_SCOPE)
            release.set()
        result = reader.status(job.id, scope=_SCOPE)
        assert (b"changed" in kv.get(_SCOPE, memory_key("old"))) is changed
        assert result.status == "cancelled" and result.unit_ids == ()
        assert result.partial_write is changed
        assert result.retry_requires_reconciliation is changed
        if changed:
            with pytest.raises(ConflictError):
                reader.submit(payload_id="p", source_ref="s", scope=_SCOPE, task=task)
        else:
            retry = reader.submit(payload_id="p", source_ref="s", scope=_SCOPE, task=task)
            assert not retry.reused


def test_foreign_only_return_after_cancellation_still_needs_reconciliation() -> None:
    entered, release = Event(), Event()
    foreign = replace(_unit("foreign", "foreign"), scope=replace(_SCOPE, session="elsewhere"))

    def task():
        entered.set()
        assert release.wait(3)
        return [foreign]

    with closing(InProcessIngestJobController()) as jobs:
        job = jobs.submit(payload_id="p", source_ref="s", scope=_SCOPE, task=task).job
        assert entered.wait(2)
        jobs.cancel(job.id, scope=_SCOPE)
        release.set()
    result = jobs.status(job.id, scope=_SCOPE)
    assert result.status == "cancelled" and result.unit_ids == ()
    assert result.partial_write and result.retry_requires_reconciliation


def test_receipt_context_restored_after_failed_threaded_extract() -> None:
    kv = InMemoryKVStore()
    evolver = _receipt_evolver(kv, derived=[], hits={})
    state = IngestCancellation(Event(), scope=_SCOPE)
    item = BatchWriteItem("two facts", scope=_SCOPE, system_metadata={"infer": True})
    ids = iter(["ingest", "ordinary"])

    def plugin(_units):
        evolver.persist([_unit(next(ids), "fact")])
        raise ValueError("after commit")

    async def run(engine):
        token = ingest_cancellation.set(state)
        try:
            await engine.write_group([item], merge_extract=True)
        finally:
            ingest_cancellation.reset(token)
        await engine.write_group([item], merge_extract=True)

    evolver.evolve_grouped = plugin
    with closing(ThreadPoolBlockingExecutor(llm_workers=1)) as executor, capture_created() as outer:
        asyncio.run(run(_engine(kv, evolver, executor)))
    assert state.unit_ids == ("ingest",)
    assert outer == [(_SCOPE, "ordinary")]
