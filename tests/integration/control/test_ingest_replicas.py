# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Independent interpreter replicas share a job store, not an executor."""

from __future__ import annotations

import multiprocessing
import os
import sqlite3
import time
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from threading import Event

import pytest

from jiuwen_memory.api import Modality, assemble_runtime
from jiuwen_memory.common.errors import BackendError, ConflictError, NotFoundError
from jiuwen_memory.common.ingest_cancellation import wait_ingest_cancelled
from jiuwen_memory.common.lock import MutexScope
from jiuwen_memory.common.lock.lock_impl.in_memory_lock import InMemoryLockProvider
from jiuwen_memory.common.security.cryptography.cryptography_impl.local_envelope import (
    LocalEnvelopeCryptographyProvider,
    LocalKeyProvider,
)
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource
from jiuwen_memory.config.routing import ActiveRouter, RoutingKVStore
from jiuwen_memory.construction import UnitCommitState
from jiuwen_memory.construction.extractor_impl.keyword_extractor import KeywordExtractor
from jiuwen_memory.construction.index_builder_impl.hybrid_index_builder import HybridIndexBuilder
from jiuwen_memory.control.job_impl.ingest_job import InProcessIngestJobController
from jiuwen_memory.storage.kv_impl.encrypted_kv_store import EncryptedKVStore
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from jiuwen_memory.storage.kv_impl.shard_routed_kv import ShardRoutedKVStore
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore
from jiuwen_memory.storage.shard_routing import RuleBasedShardResolver
from tests.unit.api.fixtures import security_for

pytestmark = pytest.mark.integration
_SCOPE = Scope(org="acme", user="alice")
_SHORT_LEASE_SECONDS = 2


@contextmanager
def _controller(directory: Path, mode: str = "plain", *, store=None):
    if store is None:
        store = SQLiteKVStore(str(directory / "jobs.sqlite"))
    kv = store
    if mode == "encrypted":
        crypto = LocalEnvelopeCryptographyProvider(LocalKeyProvider(key_hex="11" * 32))
        kv = EncryptedKVStore(store, crypto)
    elif mode == "sharded":
        kv = ShardRoutedKVStore(
            resolver=RuleBasedShardResolver(shards=["main"], default_shard="main", rules=[]),
            passthrough=store,
            placement=InMemoryKVStore(),
            shard_stores={"main": InMemoryKVStore()},
        )
        kv = RoutingKVStore(ActiveRouter(
            namespace="kv_store", instances={"sharded": kv},
            config_source=DictConfigSource({}), default_name="sharded",
        ))
    jobs = InProcessIngestJobController(kv=kv, require_shared=True)
    try:
        yield jobs
    finally:
        jobs.close()
        store.close()


def _submit(jobs, payload, task):
    return jobs.submit(payload_id=payload, source_ref=payload, scope=_SCOPE, task=task)


def _record_execution(directory):
    with (directory / "executions").open("a", encoding="utf-8") as output:
        output.write("executed\n")
    return []


def _run_owner(directory, channel, *, mode="plain"):
    """Hold a running task at a cooperative boundary and a second task in the queue."""
    entered, finish = Event(), Event()

    def running_task():
        entered.set()
        while not finish.is_set():
            wait_ingest_cancelled(0.05)
        return []

    with _controller(directory, mode) as jobs:
        try:
            running = _submit(jobs, "running", running_task).job
            assert entered.wait(10), "owner did not start running task"
            pending = _submit(jobs, "queued", lambda: _record_execution(directory)).job
            channel.send((running.id, pending.id))
            channel.recv()
        finally:
            finish.set()


def _run_short_lease_owner(directory, channel, *, lease_seconds=_SHORT_LEASE_SECONDS):
    from jiuwen_memory.control.job_impl import ingest_store

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ingest_store, "LEASE_SECONDS", lease_seconds)
        _run_owner(directory, channel)


@contextmanager
def _replica(directory, target):
    ctx = multiprocessing.get_context("spawn")
    local, remote = ctx.Pipe()
    process = ctx.Process(target=target, args=(directory, remote))
    process.start()
    remote.close()
    try:
        assert local.poll(15), "replica did not reach its synchronization point"
        yield process, local
    finally:
        if process.is_alive():
            try:
                local.send("finish")
            except (OSError, EOFError):
                pass
            process.join(timeout=10)
        local.close()
        if process.is_alive():
            process.kill()
            process.join()
            pytest.fail("replica did not shut down")
        process.close()


def _wait_status(read_status, job_id, expected, *, timeout=5):
    deadline = time.monotonic() + timeout
    while True:
        job = read_status(job_id, scope=_SCOPE)
        if job.status == expected:
            return job
        assert time.monotonic() < deadline, f"expected {expected}, found {job.status}"
        time.sleep(0.02)


def test_observer_sees_running_and_queued_jobs(tmp_path):
    with _controller(tmp_path) as observer, _replica(tmp_path, _run_owner) as (_, pipe):
        running, queued = pipe.recv()
        assert observer.status(running, scope=_SCOPE).status == "running"
        assert observer.status(queued, scope=_SCOPE).status == "pending"


def test_queued_resubmit_sees_the_original_job_complete(tmp_path):
    with _controller(tmp_path) as observer, _replica(tmp_path, _run_owner) as (owner, pipe):
        _, queued = pipe.recv()
        repeated = _submit(observer, "queued", lambda: _record_execution(tmp_path))
        pipe.send("finish")
        owner.join(timeout=10)
        assert owner.exitcode == 0
        assert observer.status(queued, scope=_SCOPE).status == "succeeded", (
            "resubmitting on the observer must not cache a failed projection of the original job"
        )
        assert repeated.reused and repeated.job.id == queued
        assert (tmp_path / "executions").read_text().splitlines() == ["executed"]


@pytest.mark.parametrize("mode", ["plain", "sharded", "encrypted"])
def test_observer_cancels_queued_and_running_jobs_in_owner_process(tmp_path, mode):
    target = partial(_run_owner, mode=mode)
    with _controller(tmp_path, mode) as observer, _replica(tmp_path, target) as (_, pipe):
        running, queued = pipe.recv()
        observer.cancel(queued, scope=_SCOPE)
        assert _wait_status(observer.status, queued, "cancelled").cancel_requested
        observer.cancel(running, scope=_SCOPE)
        assert _wait_status(observer.status, running, "cancelled").cancel_requested
        assert not (tmp_path / "executions").exists(), "cancelled queue entry executed"


def _submit_grouped(runtime, security):
    return runtime.api.submit_ingest(
        "Alice prefers morning meetings.", _SCOPE, Modality.TEXT,
        security=security, payload_id="grouped", source_ref="test:grouped",
        system_metadata={"infer": True},
    )


def _grouped_runtime(store, patch):
    config = {
        "deployment": {"multi_instance": True},
        "extractor": {"default": {"target": "keyword"}},
    }
    redis_url = os.environ.get("AGENT_MEMORY_TEST_REDIS_URL")
    if redis_url:
        config["lock"] = {"default": {"target": "redis", "params": {"url": redis_url}}}
    else:
        # This scenario has just one writer at a time, including the ordered retry.
        patch.setattr(InMemoryLockProvider, "mutex_scope", MutexScope.CROSS_INSTANCE)
    return assemble_runtime(config=config, kv=store)


def _run_grouped_ingest_owner(directory, channel, *, after_commit):
    store = SQLiteKVStore(str(directory / "jobs.sqlite"))
    entered = Event()

    def await_cancel():
        entered.set()
        wait_ingest_cancelled(8)
        pytest.fail("observer did not cancel the job at the chosen boundary")

    with pytest.MonkeyPatch.context() as patch:
        runtime = _grouped_runtime(store, patch)
        if after_commit:
            build_grouped = HybridIndexBuilder.build_grouped

            def build_grouped_then_cancel(builder, *args, **kwargs):
                receipts = build_grouped(builder, *args, **kwargs)
                assert receipts and all(
                    receipt.state is UnitCommitState.COMMITTED for receipt in receipts
                ), "grouped build did not commit before cancellation"
                await_cancel()

            patch.setattr(HybridIndexBuilder, "build_grouped", build_grouped_then_cancel)
        else:
            patch.setattr(KeywordExtractor, "extract", lambda *args, **kwargs: await_cancel())
        try:
            submission = _submit_grouped(runtime, security_for(runtime.api, _SCOPE))
            assert entered.wait(5), "submit_ingest did not reach grouped inference"
            channel.send(submission.job.id)
            channel.recv()
        finally:
            runtime.close()
            store.close()


@pytest.mark.parametrize("after_commit", [False, True], ids=["before-commit", "after-commit"])
def test_submit_ingest_remote_cancel_respects_grouped_commit_boundary(
    tmp_path, monkeypatch, after_commit,
):
    target = partial(_run_grouped_ingest_owner, after_commit=after_commit)
    store = SQLiteKVStore(str(tmp_path / "jobs.sqlite"))
    observer = _grouped_runtime(store, monkeypatch)
    security = security_for(observer.api, _SCOPE)
    try:
        with _replica(tmp_path, target) as (owner, pipe):
            job_id = pipe.recv()
            assert observer.api.list(_SCOPE, security=security).count == int(after_commit)
            observer.api.job_cancel(job_id, scope=_SCOPE, security=security)
            pipe.send("finish")
            owner.join(timeout=12)
            assert owner.exitcode == 0

            cancelled = observer.api.job_status(job_id, scope=_SCOPE, security=security)
            assert cancelled.status.value == "cancelled"
            assert cancelled.detail["retry_requires_reconciliation"] == str(after_commit).lower()
            if after_commit:
                with pytest.raises(ConflictError, match="may have written data"):
                    _submit_grouped(observer, security)
            else:
                retry = _submit_grouped(observer, security)
                assert not retry.reused and retry.job.id != job_id
                read_status = partial(observer.api.job_status, security=security)
                _wait_status(read_status, retry.job.id, "succeeded")
            assert observer.api.list(_SCOPE, security=security).count == 1
    finally:
        observer.close()
        store.close()


class _RacingPayloadStore(SQLiteKVStore):
    def __init__(self, directory, rendezvous):
        super().__init__(str(directory / "jobs.sqlite"))
        self._rendezvous = rendezvous

    def _pause_after_miss(self, key):
        if key == "/ingest/payloads/same" and self._rendezvous is not None:
            rendezvous, self._rendezvous = self._rendezvous, None
            rendezvous()

    def get(self, scope, key):
        try:
            return super().get(scope, key)
        except NotFoundError:
            self._pause_after_miss(key)
            raise

    def exists(self, scope, key):
        # The pre-CAS implementation checks absence through exists().
        found = super().exists(scope, key)
        if not found:
            self._pause_after_miss(key)
        return found


def _racing_submitter(directory, channel):
    finish = Event()

    def rendezvous():
        channel.send("lookup_miss")
        assert channel.poll(10), "observer did not read the absent mapping"
        assert channel.recv() == "claim"

    with _controller(directory, store=_RacingPayloadStore(directory, rendezvous)) as jobs:
        try:
            submission = _submit(jobs, "same", lambda: _hold_execution(directory, finish))
            channel.send((submission.job.id, submission.reused))
            channel.recv()
        finally:
            finish.set()


def _hold_execution(directory, finish):
    assert finish.wait(10), "the race must finish while both submissions are active"
    return _record_execution(directory)


def test_concurrent_first_submit_runs_payload_once(tmp_path):
    with _replica(tmp_path, _racing_submitter) as (owner, pipe):
        def rendezvous():
            assert pipe.recv() == "lookup_miss"
            pipe.send("claim")

        with _controller(tmp_path, store=_RacingPayloadStore(tmp_path, rendezvous)) as observer:
            finish = Event()
            try:
                local = _submit(observer, "same", lambda: _hold_execution(tmp_path, finish))
                assert pipe.poll(10)
                remote_id, remote_reused = pipe.recv()
            finally:
                finish.set()
            pipe.send("finish")
            owner.join(timeout=10)
            assert owner.exitcode == 0
            _wait_status(observer.status, local.job.id, "succeeded")
            executions = (tmp_path / "executions").read_text().splitlines()
            assert remote_id == local.job.id and executions == ["executed"], (
                f"expected one job and one execution, got jobs {local.job.id} and "
                f"{remote_id} with {len(executions)} executions"
            )
            assert remote_reused is not local.reused


def test_recovery_after_owner_process_dies_preserves_retry_boundary(tmp_path):
    with _controller(tmp_path) as observer, _replica(tmp_path, _run_short_lease_owner) as replica:
        owner, pipe = replica
        running, queued = pipe.recv()
        owner.kill()
        owner.join(timeout=10)
        assert owner.exitcode != 0 and owner.exitcode is not None
        # Crash recovery waits for the dead owner's last durable lease to expire.
        interrupted = _wait_status(observer.status, running, "failed")
        assert interrupted.partial_write and interrupted.retry_requires_reconciliation
        with pytest.raises(ConflictError):
            _submit(observer, "running", lambda: _record_execution(tmp_path))
        unstarted = _wait_status(observer.status, queued, "failed")
        assert not unstarted.retry_requires_reconciliation
        retry = _submit(observer, "queued", lambda: _record_execution(tmp_path))
        assert retry.job.id != queued and not retry.reused
        _wait_status(observer.status, retry.job.id, "succeeded")
        assert (tmp_path / "executions").read_text().splitlines() == ["executed"]


def test_owner_renews_active_work_but_cannot_start_a_recovered_pending_job(tmp_path):
    from jiuwen_memory.control.job_impl import ingest_store

    target = partial(_run_short_lease_owner, lease_seconds=6)
    with _controller(tmp_path) as observer, _replica(tmp_path, target) as replica:
        owner, pipe = replica
        running, queued = pipe.recv()
        store = SQLiteKVStore(str(tmp_path / "jobs.sqlite"))
        try:
            def expiration(job_id):
                ttl = store.remaining_ttl(_SCOPE, f"/ingest/leases/{job_id}")
                assert ttl is not None and ttl > 0, f"expected a live lease for {job_id}"
                return time.monotonic() + ttl

            original = [(job_id, expiration(job_id)) for job_id in (running, queued)]
            deadline = time.monotonic() + 10
            while not all(expiration(job_id) > expires + 0.1 for job_id, expires in original):
                assert time.monotonic() < deadline, "the owner did not extend both leases"
                time.sleep(0.05)
            assert observer.status(running, scope=_SCOPE).status == "running"
            assert observer.status(queued, scope=_SCOPE).status == "pending"

            # Revoke just the pending job's lease while its local executor remains alive.
            ingest_store.SharedIngestStore(store).end_lease(_SCOPE, queued)
        finally:
            store.close()
        replacement = _submit(observer, "queued", lambda: _record_execution(tmp_path))
        assert not replacement.reused and replacement.job.id != queued
        _wait_status(observer.status, replacement.job.id, "succeeded")
        pipe.send("finish")
        owner.join(timeout=10)
        assert owner.exitcode == 0
        assert observer.status(running, scope=_SCOPE).status == "succeeded"
        assert observer.status(queued, scope=_SCOPE).status == "failed"
        assert (tmp_path / "executions").read_text().splitlines() == ["executed"]


def test_sqlite_renewal_recovers_after_database_lock(tmp_path, monkeypatch):
    """A locked database is an unknown round, not evidence of a missing lease."""
    from jiuwen_memory.control.job_impl import ingest_store

    monkeypatch.setattr(ingest_store, "LEASE_SECONDS", 2.4)
    path = str(tmp_path / "jobs.sqlite")
    writer = SQLiteKVStore(path)
    lock = sqlite3.connect(path)
    renew = writer.renew_leases
    acquired, timed_out, renewed, entered, release = (Event() for _ in range(5))

    def observe(keys, **kwargs):
        assert acquired.is_set(), "the transaction must hold the writer lock during renewal"
        try:
            results = renew(keys, **kwargs)
        except BackendError:
            timed_out.set()
            raise
        renewed.set()
        return results

    def task():
        entered.set()
        assert release.wait(6)
        wait_ingest_cancelled(0)
        return []

    monkeypatch.setattr(writer, "renew_leases", observe)
    with _controller(tmp_path, store=writer) as owner, _controller(tmp_path) as observer:
        try:
            job = _submit(owner, "locked", task).job
            assert entered.wait(3)
            lock.execute("BEGIN IMMEDIATE")
            acquired.set()
            assert timed_out.wait(3)
            lock.rollback()
            assert renewed.wait(2)
            assert writer.remaining_ttl(_SCOPE, f"/ingest/leases/{job.id}") > 1.5
            duplicate = _submit(observer, "locked", lambda: _record_execution(tmp_path))
            assert duplicate.reused and duplicate.job.id == job.id
        finally:
            lock.close()
            release.set()
        owner.close()
        assert observer.status(job.id, scope=_SCOPE).status == "succeeded"
        assert not (tmp_path / "executions").exists()
