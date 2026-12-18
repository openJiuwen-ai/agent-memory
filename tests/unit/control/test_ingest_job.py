from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import closing
from threading import Event, Thread
from unittest.mock import Mock

import pytest

from jiuwen_memory.common.errors import BackendError, ConflictError, NotFoundError
from jiuwen_memory.common.type_def import MemoryUnit, Modality, Scope, Segment
from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource
from jiuwen_memory.config.routing import ActiveRouter, RoutingKVStore
from jiuwen_memory.control.ingest_job import check_ingest_cancelled
from jiuwen_memory.control.job_impl.ingest_job import InProcessIngestJobController
from jiuwen_memory.storage._privacy_kv import PrivacyKVStore
from jiuwen_memory.storage.kv_impl.encrypted_kv_store import EncryptedKVStore
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore
from tests.conftest import make_storage

pytestmark = pytest.mark.unit


def test_nonwaiting_ingest_close_can_be_upgraded_to_waiting_drain() -> None:
    controller = InProcessIngestJobController(max_workers=1)
    started = Event()
    release = Event()
    completed = Event()
    joining = Event()
    drained = Event()
    scope = Scope(org="acme", user="alice")

    def task():
        started.set()
        assert release.wait(5)
        completed.set()
        return []

    def drain():
        joining.set()
        controller.close(wait=True)
        drained.set()

    waiter = Thread(target=drain)
    try:
        job = controller.submit(
            payload_id="active", source_ref="test:active", scope=scope, task=task
        )
        assert started.wait(2)
        controller.close(wait=False)
        assert not completed.is_set()
        waiter.start()
        assert joining.wait(2)
        assert not drained.wait(0.1), "closed admission does not mean the executor has drained"
        release.set()
        assert drained.wait(3)
        assert completed.is_set()
        assert controller.status(job.job.id, scope=scope).status == "succeeded"
    finally:
        release.set()
        if waiter.ident is not None:
            waiter.join(timeout=3)
        controller.close(wait=True)


@pytest.mark.parametrize("concurrent_call", ["duplicate", "close"])
def test_shared_ingest_claim_can_enqueue_before_duplicate_or_close(monkeypatch, concurrent_call):
    kv = InMemoryKVStore()
    controller = InProcessIngestJobController(kv=kv, max_workers=1, max_pending_jobs=0)
    scope = Scope(user="alice")
    claiming, allow_claim = Event(), Event()
    started, finish = Event(), Event()
    swap = kv.compare_and_swap

    def slow_claim(target_scope, key, expected, value):
        if key == "/ingest/payloads/upload":
            claiming.set()
            assert allow_claim.wait(5)
        return swap(target_scope, key, expected, value)

    def task():
        started.set()
        assert finish.wait(5)
        return []

    def submit():
        return controller.submit(scope=scope, payload_id="upload", source_ref="u", task=task)

    monkeypatch.setattr(kv, "compare_and_swap", slow_claim)
    with closing(controller), ThreadPoolExecutor(max_workers=2) as callers:
        try:
            first = callers.submit(submit)
            assert claiming.wait(2)
            if concurrent_call == "duplicate":
                concurrent = callers.submit(submit)
            else:
                concurrent = callers.submit(controller.close, wait=False)
            with pytest.raises(FutureTimeoutError):
                concurrent.result(timeout=0.2)
            allow_claim.set()
            admitted = first.result(timeout=2)
            assert not admitted.reused and started.wait(2)
            result = concurrent.result(timeout=2)
            if concurrent_call == "duplicate":
                assert result.reused and result.job.id == admitted.job.id
            else:
                with pytest.raises(BackendError, match="closed"):
                    submit()
                assert controller.status(admitted.job.id, scope=scope).status == "running"
        finally:
            allow_claim.set()
            finish.set()
    assert controller.status(admitted.job.id, scope=scope).status == "succeeded"


def test_ingest_job_runs_in_background_and_reuses_payload() -> None:
    scope = Scope(user="user-1")
    started = Event()
    release = Event()
    controller = InProcessIngestJobController(max_workers=1, max_pending_jobs=1)

    def task() -> list[MemoryUnit]:
        started.set()
        assert release.wait(2)
        return [
            MemoryUnit(
                id="unit-1",
                scope=scope,
                segments=[Segment(content="video memory", source=Modality.VIDEO)],
            )
        ]

    try:
        first = controller.submit(
            payload_id="video-1",
            source_ref="file:///data/demo.mp4",
            scope=scope,
            task=task,
        )
        assert first.job.id.startswith("ing_")
        assert started.wait(1)

        duplicate = controller.submit(
            payload_id="video-1",
            source_ref="file:///data/demo.mp4",
            scope=scope,
            task=task,
        )
        assert duplicate.reused is True
        assert duplicate.job.id == first.job.id

        with pytest.raises(ConflictError):
            controller.submit(
                payload_id="video-1",
                source_ref="file:///data/other.mp4",
                scope=scope,
                task=task,
            )

        release.set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            job = controller.status(first.job.id, scope=scope)
            if job.status == "succeeded":
                break
            time.sleep(0.01)

        assert job.status == "succeeded"
        assert job.unit_ids == ("unit-1",)
    finally:
        release.set()
        controller.close()


def test_ingest_payload_idempotency_isolated_by_space() -> None:
    controller = InProcessIngestJobController(max_workers=1, max_pending_jobs=1)
    try:
        first = controller.submit(
            payload_id="video-1",
            source_ref="file:///data/a.mp4",
            scope=Scope(org="org-1", space="space-a", user="user-1"),
            task=lambda: [],
        )
        second = controller.submit(
            payload_id="video-1",
            source_ref="file:///data/b.mp4",
            scope=Scope(org="org-1", space="space-b", user="user-1"),
            task=lambda: [],
        )
        assert second.reused is False
        assert second.job.id != first.job.id
    finally:
        controller.close()


def test_failed_ingest_allows_payload_retry_with_corrected_source() -> None:
    scope = Scope(user="user-1")
    controller = InProcessIngestJobController(max_workers=1, max_pending_jobs=1)
    try:
        failed = controller.submit(
            payload_id="video-1",
            source_ref="file:///data/missing.mp4",
            scope=scope,
            task=lambda: (_ for _ in ()).throw(BackendError("missing video")),
        )
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if controller.status(failed.job.id, scope=scope).status == "failed":
                break
            time.sleep(0.01)

        retried = controller.submit(
            payload_id="video-1",
            source_ref="file:///data/correct.mp4",
            scope=scope,
            task=lambda: [],
        )

        assert retried.reused is False
        assert retried.job.id != failed.job.id
        assert retried.job.source_ref == "file:///data/correct.mp4"
    finally:
        controller.close()


def test_ingest_job_status_does_not_pollute_cross_scope_payload_mapping() -> None:
    """P1-1: 跨 scope 查 job_id 不得污染 payload 映射；同 payload_id 提交不复用。"""
    scope_a = Scope(org="tnt", user="alice")
    scope_b = Scope(org="tnt", user="bob")
    controller = InProcessIngestJobController(max_workers=1, max_pending_jobs=2)
    try:
        # A 提交任务
        sub_a = controller.submit(
            payload_id="video-001",
            source_ref="file:///a.mp4",
            scope=scope_a,
            task=lambda: [],
        )
        # B 偷到 A 的 job_id，用 scope B 查 → NotFoundError（不得泄露）
        with pytest.raises(NotFoundError):
            controller.status(sub_a.job.id, scope=scope_b)
        # B 用相同 payload_id 提交自己的视频 → 不应复用 A 的任务
        sub_b = controller.submit(
            payload_id="video-001",
            source_ref="file:///b.mp4",
            scope=scope_b,
            task=lambda: [],
        )
        assert sub_b.reused is False
        assert sub_b.job.id != sub_a.job.id
    finally:
        controller.close()


def test_ingest_job_status_does_not_populate_idempotency_cache() -> None:
    """状态读取不应在 READ 鉴权前修改进程缓存或 payload 映射。"""
    scope = Scope(org="tnt", user="alice")
    kv = InMemoryKVStore()
    writer = InProcessIngestJobController(kv=kv)
    try:
        submission = writer.submit(
            payload_id="video-001",
            source_ref="file:///a.mp4",
            scope=scope,
            task=lambda: [],
        )
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if writer.status(submission.job.id, scope=scope).status == "succeeded":
                break
            time.sleep(0.01)
    finally:
        writer.close()

    reader = InProcessIngestJobController(kv=kv)
    try:
        job = reader.status(submission.job.id, scope=scope)

        assert job.status == "succeeded"
        assert not vars(reader).get("_jobs")
        assert not vars(reader).get("_job_id_by_payload")
    finally:
        reader.close()


def test_second_controller_reuses_a_live_job_from_the_shared_store() -> None:
    scope = Scope(org="tnt", user="alice")
    kv = InMemoryKVStore()
    writer = InProcessIngestJobController(kv=kv)
    reader = InProcessIngestJobController(kv=kv)
    started = Event()
    release = Event()

    def task():
        started.set()
        assert release.wait(5)
        return []

    def duplicate_task():
        pytest.fail("a live ingest job must not be submitted twice")

    kwargs = {"payload_id": "video-001", "source_ref": "file:///a.mp4", "scope": scope}
    try:
        submission = writer.submit(**kwargs, task=task)
        assert started.wait(2)
        assert reader.status(submission.job.id, scope=scope).status == "running"
        duplicate = reader.submit(**kwargs, task=duplicate_task)
        assert duplicate.reused
        assert duplicate.job.id == submission.job.id
        assert duplicate.job.status == "running"
        release.set()
        writer.close()
        assert reader.status(submission.job.id, scope=scope).status == "succeeded"
    finally:
        release.set()
        writer.close()
        reader.close()


def test_old_controller_reuses_the_successful_retry_in_the_shared_store() -> None:
    scope = Scope(org="tnt", user="alice")
    kv = InMemoryKVStore()
    writer = InProcessIngestJobController(kv=kv)
    retry = InProcessIngestJobController(kv=kv)

    def fail():
        raise ValueError("retryable")

    kwargs = {"payload_id": "video-001", "source_ref": "file:///a.mp4", "scope": scope}
    try:
        first = writer.submit(**kwargs, task=fail)
        deadline = time.monotonic() + 2
        while writer.status(first.job.id, scope=scope).status != "failed":
            assert time.monotonic() < deadline
            time.sleep(0.01)
        second = retry.submit(**kwargs, task=lambda: [])
        assert second.job.id != first.job.id
        retry.close()
        repeated = writer.submit(**kwargs, task=fail)
        assert repeated.reused
        assert repeated.job.id == second.job.id
        assert repeated.job.status == "succeeded"
    finally:
        writer.close()
        retry.close()


def test_sqlite_coordination_binding_pins_late_bound_path(tmp_path) -> None:
    first = tmp_path / "first.sqlite"
    second = tmp_path / "second.sqlite"
    config = DictConfigSource({"kv_store.db_path": str(first)})
    store = SQLiteKVStore(config_source=config)
    scope = Scope(org="tnt", user="alice")
    try:
        original_key = store.coordination_key()
        with store.bind_coordination(original_key):
            config.put("kv_store.db_path", str(second))
            store.insert(scope, "job", b"first")
        assert not store.exists(scope, "job")
        with pytest.raises(BackendError, match="ingest job store changed"):
            with store.bind_coordination(original_key):
                pytest.fail("a different store must be rejected")
        config.put("kv_store.db_path", str(first))
        assert store.get(scope, "job") == b"first"
    finally:
        store.close()


def test_sqlite_job_coordination_uses_the_live_store_not_the_job_id(tmp_path) -> None:
    scope = Scope(org="tnt", user="alice")
    db = tmp_path / "jobs.sqlite"
    source = SQLiteKVStore(str(db))
    shared = SQLiteKVStore(str(db))
    snapshot = SQLiteKVStore(str(tmp_path / "snapshot.sqlite"))
    writer = InProcessIngestJobController(kv=source)
    config = DictConfigSource({"kv_store.active": "shared"})
    routed = RoutingKVStore(ActiveRouter(
        namespace="kv_store", instances={"shared": shared, "snapshot": snapshot},
        config_source=config, default_name="shared",
    ))
    reader = InProcessIngestJobController(kv=routed)
    isolated = InProcessIngestJobController(kv=snapshot)
    started = Event()
    release = Event()

    def task():
        started.set()
        assert release.wait(5)
        check_ingest_cancelled()
        pytest.fail("a cancelled job must stop before writing")

    try:
        submission = writer.submit(
            payload_id="video-001", source_ref="file:///a.mp4", scope=scope, task=task,
        )
        job_id = submission.job.id
        assert started.wait(2)
        with pytest.raises(NotFoundError):
            reader.cancel(job_id, scope=Scope(org="tnt", user="bob"))
        assert reader.status(job_id, scope=scope).status == "running"
        for key, value in source.scan(scope):
            snapshot.insert(scope, key, value)
        with routed.bind_coordination(shared.coordination_key()):
            config.put("kv_store.active", "snapshot")
            assert routed.coordination_key() == shared.coordination_key()
        assert routed.coordination_key() == snapshot.coordination_key()
        with pytest.raises(BackendError, match="ingest job store changed"):
            reader.cancel(job_id, scope=scope)
        config.put("kv_store.active", "shared")
        interrupted = isolated.status(job_id, scope=scope)
        assert interrupted.status == "failed"
        assert interrupted.retry_requires_reconciliation
        isolated.cancel(job_id, scope=scope)
        assert not writer.status(job_id, scope=scope).cancel_requested
        reader.cancel(job_id, scope=scope)
        assert writer.status(job_id, scope=scope).cancel_requested
        release.set()
        writer.close()
        assert reader.status(job_id, scope=scope).status == "cancelled"
    finally:
        release.set()
        writer.close()
        reader.close()
        isolated.close()
        for store in (source, shared, snapshot):
            store.close()


def test_declared_replicas_reject_ingest_on_store_without_atomic_claim(monkeypatch):
    kv = InMemoryKVStore()
    monkeypatch.setattr(kv, "supports_compare_and_swap", lambda: False)
    jobs = InProcessIngestJobController(kv=kv, require_shared=True)
    scope = Scope(user="alice")
    try:
        with pytest.raises(BackendError, match="compare_and_swap"):
            jobs.submit(scope=scope, payload_id="p", source_ref="s", task=lambda: [])
        with pytest.raises(BackendError, match="compare_and_swap"):
            jobs.status("ing_unknown", scope=scope)
        assert not kv.scan(scope), "a rejected submission must not publish a job"
    finally:
        jobs.close()


@pytest.mark.parametrize(
    "database", [None, "", ":memory:", "file:replica?mode=memory&cache=shared", "file:/x?vfs=memdb"]
)
def test_declared_replicas_reject_process_private_job_store(database, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    kv = InMemoryKVStore() if database is None else SQLiteKVStore(database)
    jobs = InProcessIngestJobController(kv=kv, require_shared=True)
    try:
        with pytest.raises(BackendError, match="shared KV"):
            jobs.submit(scope=Scope(user="alice"), payload_id="p", source_ref="s", task=lambda: [])
    finally:
        jobs.close()
        if database is not None:
            kv.close()


def test_declared_replicas_accept_routed_file_backed_job_store(tmp_path):
    shared = SQLiteKVStore(str(tmp_path / "jobs.db"))
    routed = RoutingKVStore(ActiveRouter(
        namespace="kv_store", instances={"disk": shared},
        config_source=DictConfigSource({}), default_name="disk",
    ))
    jobs = InProcessIngestJobController(kv=routed, require_shared=True)
    try:
        job = jobs.submit(
            scope=Scope(user="alice"), payload_id="p", source_ref="s", task=lambda: []
        )
        jobs.close()
        assert jobs.status(job.job.id, scope=job.job.scope).status == "succeeded"
    finally:
        jobs.close()
        shared.close()


def test_store_capability_survives_security_and_encryption_wrappers(tmp_path):
    class ExternalStore(SQLiteKVStore):
        # A durable external KV can declare sharing without exporting a location identifier.
        def resource_descriptor(self):
            return None

        @property
        def persistent_atomic_records(self):
            return True

    raw = ExternalStore(str(tmp_path / "private-location.db"))
    try:
        for backend, expected in [(raw, True), (InMemoryKVStore(), False)]:
            wrapped = PrivacyKVStore(EncryptedKVStore(backend, Mock()), Mock())
            security = Mock()
            managed = make_storage(kv=wrapped, security=security).kv()
            assert managed.supports_shared_records() is expected
            assert managed.supports_compare_and_swap()
            security.authorize.assert_not_called()
    finally:
        raw.close()


def test_single_instance_does_not_require_conditional_writes(monkeypatch):
    kv = InMemoryKVStore()
    controller = InProcessIngestJobController(kv=kv, require_shared=False)
    scope = Scope(org="acme", user="alice")

    def reject_cas(*args):
        pytest.fail("a single instance with only CRUD access must not use CAS")

    monkeypatch.setattr(kv, "compare_and_swap", reject_cas)
    try:
        job = controller.submit(
            scope=scope, payload_id="p", source_ref="source", task=lambda: [],
        ).job
        controller.close()
        assert controller.status(job.id, scope=scope).status == "succeeded"
    finally:
        controller.close()


@pytest.mark.parametrize("require_shared", [True, None])
def test_cas_store_without_batch_renewal_rejects_all_operations(monkeypatch, require_shared):
    kv = InMemoryKVStore()
    monkeypatch.setattr(kv, "supports_shared_records", lambda: True)
    monkeypatch.setattr(kv, "supports_lease_renewal", lambda: False, raising=False)
    scope = Scope(user="alice")
    with closing(InProcessIngestJobController(kv=kv, require_shared=require_shared)) as jobs:
        with pytest.raises(BackendError, match="renew_leases"):
            jobs.submit(scope=scope, payload_id="p", source_ref="s", task=lambda: [])
        with pytest.raises(BackendError, match="renew_leases"):
            jobs.status("ing_unknown", scope=scope)
        with pytest.raises(BackendError, match="renew_leases"):
            jobs.cancel("ing_unknown", scope=scope)
        assert not kv.scan(scope)


def test_checkpoint_rejects_switched_job_store(tmp_path):
    path = str(tmp_path / "original.sqlite")
    replacement = tmp_path / "replacement.sqlite"
    config = DictConfigSource({"kv_store.db_path": path})
    scope = Scope(user="alice")
    wrote = Event()

    def task():
        config.put("kv_store.db_path", str(replacement))
        try:
            check_ingest_cancelled()
            wrote.set()
            return []
        finally:
            config.put("kv_store.db_path", path)

    with closing(SQLiteKVStore(config_source=config)) as kv:
        with closing(InProcessIngestJobController(kv=kv)) as owner:
            job = owner.submit(scope=scope, payload_id="p", source_ref="s", task=task).job
        result = owner.status(job.id, scope=scope)
        assert not wrote.is_set() and not replacement.exists()
        assert result.status == "failed" and "store changed" in result.error
