# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Lease lifetime spans candidate publication, execution and terminal reconciliation."""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from threading import Condition, Event, RLock, current_thread
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.errors import BackendError
from jiuwen_memory.common.ingest_cancellation import ingest_cancel_signal
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.control.ingest_job import IngestJob, begin_ingest_write
from jiuwen_memory.control.job_impl import ingest_job, ingest_leases, ingest_store
from jiuwen_memory.control.job_impl.ingest_job import InProcessIngestJobController
from jiuwen_memory.control.job_impl.ingest_leases import IngestLeases, JobLease
from jiuwen_memory.storage.kv import LeaseRenewal
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore

pytestmark = pytest.mark.unit
SCOPE = Scope(org="acme", user="alice")


class _LeaseController(InProcessIngestJobController):
    """Inject store faults and synchronize with the real monitor under its condition."""

    @property
    def store(self):
        return self._shared

    def wait_for_idle_renewal(self):
        with self._admission:
            return self._admission.wait_for(lambda: self._leases.inflight_until is None, timeout=2)


def _submit(owner, payload, task=lambda: []):
    return owner.submit(scope=SCOPE, payload_id=payload, source_ref=payload, task=task)


def test_slow_claim_does_not_shift_first_renewal(monkeypatch):
    monkeypatch.setattr(ingest_store, "LEASE_SECONDS", 3.0)
    kv = InMemoryKVStore()
    owner = _LeaseController(kv=kv)
    claim = owner.store.claim
    renewed = Event()

    def wait_for_renewal(job, previous):
        assert renewed.wait(2), "the lease must be renewable before the claim returns"
        return claim(job, previous)

    def renew(keys, **options):
        result = InMemoryKVStore.renew_leases(kv, keys, **options)
        renewed.set()
        return result

    monkeypatch.setattr(owner.store, "claim", wait_for_renewal)
    monkeypatch.setattr(kv, "renew_leases", renew)
    with closing(owner):
        job = _submit(owner, "slow").job
    assert owner.status(job.id, scope=SCOPE).status == "succeeded"


def test_claim_response_lost(monkeypatch):
    kv = InMemoryKVStore()
    owner = _LeaseController(kv=kv, max_pending_jobs=0)
    claim = owner.store.claim
    ran = Event()

    def ambiguous(job, previous):
        assert claim(job, previous)
        raise BackendError("lost response")

    monkeypatch.setattr(owner.store, "claim", ambiguous)
    with closing(owner), closing(_LeaseController(kv=kv)) as observer:
        with pytest.raises(BackendError, match="lost response"):
            _submit(owner, "one", ran.set)
        old_id = observer.store.payload_job_id(SCOPE, "one")
        assert old_id and not observer.store.alive(SCOPE, old_id)
        assert observer.store.read(SCOPE, old_id)[1].status == "pending"
        retry = _submit(observer, "one")
        assert not retry.reused and retry.job.id != old_id
        assert observer.store.read(SCOPE, old_id)[1].status == "failed"
    assert not ran.is_set()


def test_unpublished_counts_toward_lease_limit(monkeypatch):
    kv = InMemoryKVStore()
    swap = kv.compare_and_swap
    available, done = Event(), Event()

    def outage(scope, key, expected, value):
        if key.startswith("/ingest/jobs/") and json.loads(value)["status"] == "succeeded":
            if not available.is_set():
                raise BackendError("outage")
        return swap(scope, key, expected, value)

    class ObservedController(_LeaseController):
        def _finished(self, job_id, future):
            super()._finished(job_id, future)
            done.set()

        def retry_terminal(self):
            self._flush_terminal_results(deadline=time.monotonic() + self._leases.budget)

    owner = ObservedController(kv=kv, max_pending_jobs=0)
    monkeypatch.setattr(kv, "compare_and_swap", outage)
    try:
        job = _submit(owner, "known").job
        assert done.wait(2)
        assert _submit(owner, "known").reused
        with pytest.raises(BackendError, match="full"):
            _submit(owner, "new")
        owner.store.end_lease(SCOPE, job.id)
        with pytest.raises(BackendError, match="full"):
            _submit(owner, "new")
        available.set()
        owner.retry_terminal()
        assert not _submit(owner, "new").reused
    finally:
        available.set()
        owner.close()


@pytest.mark.parametrize("disconnected", [True, False])
def test_checkpoint_read_crosses_deadline(monkeypatch, disconnected):
    monkeypatch.setattr(ingest_store, "LEASE_SECONDS", 0.6)
    kv = InMemoryKVStore()
    owner = _LeaseController(kv=kv)
    read = kv.get
    wrote, entered = Event(), Event()

    def stalled_read(scope, key):
        raw = read(scope, key)
        if ingest_cancel_signal.get() is not None and entered.is_set():
            time.sleep(0.7)
            if disconnected:
                raise BackendError("offline")
        return raw

    def task():
        entered.set()
        begin_ingest_write()
        wrote.set()
        return []

    def offline(*args, **kwargs):
        raise BackendError("offline")

    monkeypatch.setattr(kv, "get", stalled_read)
    monkeypatch.setattr(kv, "renew_leases", offline)
    with closing(owner):
        job = _submit(owner, "deadline", task).job
    result = owner.status(job.id, scope=SCOPE)
    assert entered.is_set() and not wrote.is_set()
    assert result.status == "failed" and result.retry_requires_reconciliation
    assert "interrupted" in result.error


def test_late_reply_cannot_restore_lost_job(monkeypatch):
    monkeypatch.setattr(ingest_store, "LEASE_SECONDS", 0.9)
    kv = InMemoryKVStore()
    owner = _LeaseController(kv=kv)
    stalled, release, awakened, returned, wrote = (Event() for _ in range(5))
    attempts = []

    # Advance only the store clock past the original TTL. The renewed key must
    # stay live while the controller's real monotonic deadline expires.
    store_time = 1000.0
    monkeypatch.setattr(
        "jiuwen_memory.storage.kv_impl.in_memory_kv_store.time",
        SimpleNamespace(time=lambda: store_time),
    )

    def late(keys, **kwargs):
        nonlocal store_time
        attempts.append(keys)
        store_time += 0.3
        result = InMemoryKVStore.renew_leases(kv, keys, **kwargs)
        assert result == [LeaseRenewal.RENEWED]
        store_time += 0.7
        stalled.set()
        assert release.wait(4)
        returned.set()
        return result

    def task():
        assert ingest_cancel_signal.get().wait(3)
        awakened.set()
        assert returned.wait(3)
        begin_ingest_write()
        wrote.set()
        return []

    monkeypatch.setattr(kv, "renew_leases", late)
    with closing(owner):
        try:
            job = _submit(owner, "one", task).job
            assert stalled.wait(2)
            assert awakened.wait(2), "a blocked renewal must not stall the deadline timer"
            assert _submit(owner, "one").reused
            with pytest.raises(BackendError):
                _submit(owner, "new")
        finally:
            release.set()
    assert len(attempts) == 1 and not wrote.is_set()
    assert owner.status(job.id, scope=SCOPE).status == "failed"


def test_publish_timeout_races_enqueue(monkeypatch):
    monkeypatch.setattr(ingest_store, "LEASE_SECONDS", 0.9)
    kv = InMemoryKVStore()
    owner = _LeaseController(kv=kv)
    claim, end = owner.store.claim, owner.store.end_lease
    committed, cleaned, resume, ran = (Event() for _ in range(4))
    deleted = []

    def late(job, previous):
        assert claim(job, previous)
        committed.set()
        assert resume.wait(5)
        return True

    def observe_end(scope, job_id):
        end(scope, job_id)
        deleted.append(job_id)
        cleaned.set()

    monkeypatch.setattr(owner.store, "claim", late)
    monkeypatch.setattr(owner.store, "end_lease", observe_end)
    with closing(owner), closing(_LeaseController(kv=kv)) as observer:
        with ThreadPoolExecutor(2) as callers:
            try:
                submitted = callers.submit(_submit, owner, "one", ran.set)
                assert committed.wait(2)
                drain = callers.submit(owner.close)
                assert cleaned.wait(2), "revoke publication without waiting for the CAS reply"
                assert not drain.done()
                retry = _submit(observer, "one")
                assert not retry.reused
            finally:
                resume.set()
            with pytest.raises(BackendError):
                submitted.result(timeout=2)
            drain.result(timeout=2)
    assert not ran.is_set() and len(deleted) == 1


@pytest.mark.parametrize("busy", [1, 2])
def test_saturated_renewals_keep_healthy_job(monkeypatch, busy):
    # Keep registration and the first batch independent of host scheduling delays.
    # Only the controller and KV clocks advance. Thread waits retain real timeouts.
    now = 0.0
    clock = SimpleNamespace(monotonic=lambda: now, time=lambda: now)
    monkeypatch.setattr(ingest_job, "time", clock)
    monkeypatch.setattr(ingest_leases, "time", clock)
    monkeypatch.setattr("jiuwen_memory.storage.kv.time", clock)
    monkeypatch.setattr("jiuwen_memory.storage.kv_impl.in_memory_kv_store.time", clock)
    kv = InMemoryKVStore()
    calls = []
    started, release, expired = Event(), Event(), Event()

    class TimedController(_LeaseController):
        def advance_to(self, instant):
            nonlocal now
            with self._admission:
                now = instant
                self._admission.notify_all()
                assert self._admission.wait_for(
                    lambda: self._leases.next_round > now and self._leases.inflight_until is None,
                    timeout=2,
                ), "renewal round did not complete"

    owner = TimedController(kv=kv, max_pending_jobs=10)

    def mixed(keys, **options):
        calls.append(keys)
        healthy = [key for key in keys if key not in blocked]
        renewed = iter(InMemoryKVStore.renew_leases(kv, healthy, **options))
        return [LeaseRenewal.RETRY if key in blocked else next(renewed) for key in keys]

    def running():
        started.set()
        assert ingest_cancel_signal.get().wait(4)
        expired.set()
        assert release.wait(4)
        return []

    def reject_update(*args, **kwargs):
        pytest.fail("lease renewal must use the atomic batch operation")

    monkeypatch.setattr(kv, "renew_leases", mixed)
    monkeypatch.setattr(kv, "update", reject_update)
    with closing(owner), closing(_LeaseController(kv=kv)) as observer:
        try:
            jobs = [_submit(owner, "0", running).job]
            jobs.extend(_submit(owner, str(i)).job for i in range(1, 11))
            assert started.wait(2)
            keys = [(SCOPE, f"/ingest/leases/{j.id}") for j in jobs]
            blocked = keys[:busy]
            ttl = owner.store.lease_seconds
            owner.advance_to(ttl / 3)
            owner.advance_to(ttl / 3 + 1)  # Retry within one second of the first batch.
            assert calls == [keys, keys]
            owner.advance_to(2 * ttl / 3)
            assert not expired.is_set()
            owner.advance_to(ttl)
            assert expired.wait(3)
            assert kv.remaining_ttl(*keys[-1]) > ttl / 2
            assert _submit(observer, "10").job.id == jobs[-1].id
            observer.cancel(jobs[-1].id, scope=SCOPE)
            assert observer.status(jobs[-1].id, scope=SCOPE).status == "cancelled"
        finally:
            release.set()


def test_one_idle_probe(monkeypatch):
    monkeypatch.setattr(ingest_store, "LEASE_SECONDS", 1.2)
    kv = InMemoryKVStore()
    owner = _LeaseController(kv=kv)
    stalled, release, finish, finished, probing, recover = (Event() for _ in range(6))
    attempts = []
    renew, end = kv.renew_leases, owner.store.end_lease

    def interrupted(keys, **kwargs):
        attempts.append(keys)
        if len(attempts) == 1:
            stalled.set()
            assert release.wait(4)
            return [LeaseRenewal.RENEWED]
        if len(attempts) == 2:
            return [LeaseRenewal.DENIED]
        probing.set()
        assert recover.wait(2)
        return renew(keys, **kwargs)

    def task():
        assert finish.wait(4)
        return []

    def ended(scope, job_id):
        end(scope, job_id)
        finished.set()

    monkeypatch.setattr(kv, "renew_leases", interrupted)
    monkeypatch.setattr(owner.store, "end_lease", ended)
    with closing(owner), ThreadPoolExecutor(1) as callers:
        try:
            _submit(owner, "first", task)
            assert stalled.wait(2)
            finish.set()
            assert finished.wait(2)
            time.sleep(0.25)
            with pytest.raises(BackendError, match="paused"):
                _submit(owner, "busy")
            release.set()
            assert owner.wait_for_idle_renewal()
            time.sleep(0.06)
            with pytest.raises(BackendError, match="probe"):
                _submit(owner, "denied")
            assert owner.store.payload_job_id(SCOPE, "denied") is None
            with pytest.raises(BackendError, match="paused"):
                _submit(owner, "too-soon")
            time.sleep(0.06)
            probe = callers.submit(_submit, owner, "probe")
            assert probing.wait(2)
            with pytest.raises(BackendError, match="paused"):
                _submit(owner, "concurrent")
            recover.set()
            assert not probe.result(timeout=2).reused
            assert not _submit(owner, "healthy").reused
            assert len(attempts) == 3
        finally:
            release.set()
            recover.set()
            finish.set()


def test_denial_during_insert_prevents_claim(monkeypatch):
    monkeypatch.setattr(ingest_store, "LEASE_SECONDS", 1.2)
    kv = InMemoryKVStore()
    owner = _LeaseController(kv=kv)
    insert, end = owner.store.insert, owner.store.end_lease
    stopped, ran = Event(), Event()

    def delayed(job):
        insert(job)
        assert stopped.wait(2)

    def cleaned(scope, job_id):
        end(scope, job_id)
        stopped.set()

    monkeypatch.setattr(owner.store, "insert", delayed)
    monkeypatch.setattr(owner.store, "end_lease", cleaned)
    monkeypatch.setattr(kv, "renew_leases", lambda *a, **kw: [LeaseRenewal.DENIED])
    with closing(owner):
        with pytest.raises(BackendError):
            _submit(owner, "denied", ran.set)
        assert owner.store.payload_job_id(SCOPE, "denied") is None
    assert not ran.is_set()


def test_store_and_controller_keep_same_lease_duration(monkeypatch):
    kv = InMemoryKVStore()
    with closing(_LeaseController(kv=kv)) as owner:
        monkeypatch.setattr(ingest_store, "LEASE_SECONDS", 1.0)
        owner.store.start_lease(SCOPE, "job")
        assert kv.remaining_ttl(SCOPE, "/ingest/leases/job") > 29


def test_retry_pulls_forward_entire_round_without_extending_unconfirmed_work():
    lock = RLock()
    leases = IngestLeases(3, 30)
    timestamp = datetime.now(UTC)

    def register(job_id, started, activated):
        job = IngestJob(job_id, job_id, "s", SCOPE, "pending", timestamp, timestamp)
        entry = JobLease(job, lock, lambda: None, started, 30)
        leases.reserve(entry)
        leases.activate(entry, activated)
        leases.mark_published(entry, activated)
        return entry

    first = register("one", 0, 0)
    late = register("two", 5.01, 10)
    jobs = leases.start_round(10)
    assert jobs == [first.job, late.job]
    third = register("three", 11, 12)
    leases.finish_round(jobs, 10, 15, None)
    assert not leases.start_round(15.99)
    jobs = leases.start_round(16)
    assert jobs == [first.job, late.job, third.job]
    leases.finish_round(jobs, 16, 20.99, [LeaseRenewal.RENEWED] * 3)
    assert not leases.paused
    assert not leases.start_round(25.99)
    assert leases.start_round(26) == jobs
    leases.finish_round(
        jobs, 26, 27, [LeaseRenewal.RETRY, LeaseRenewal.DENIED, LeaseRenewal.RENEWED],
    )
    assert late.reason == "denied"
    assert leases.start_round(28) == [first.job, third.job]
    leases.finish_round([first.job, third.job], 28, 46, [LeaseRenewal.RENEWED] * 2)
    assert first.reason == "lease_lost" and third.reason is None
    leases.expire(56)
    assert third.reason == "lease_lost", "an over-budget reply cannot extend a local deadline"


def test_release_failure_expires(monkeypatch):
    monkeypatch.setattr(ingest_store, "LEASE_SECONDS", 0.6)
    kv = InMemoryKVStore()
    owner = _LeaseController(kv=kv)
    claim = owner.store.claim
    attempts = []

    def ambiguous(job, previous):
        assert claim(job, previous)
        raise BackendError("lost response")

    def offline(scope, job_id):
        attempts.append(job_id)
        raise BackendError("cannot clean")

    monkeypatch.setattr(owner.store, "claim", ambiguous)
    monkeypatch.setattr(owner.store, "end_lease", offline)
    with closing(owner), closing(_LeaseController(kv=kv)) as observer:
        with pytest.raises(BackendError, match="lost response"):
            _submit(owner, "late")
        first = _submit(observer, "late")
        assert first.reused and attempts == [first.job.id]
        time.sleep(0.7)
        assert not _submit(observer, "late").reused


def test_enqueue_rejection_publishes_failure_and_releases_capacity(monkeypatch):
    kv = InMemoryKVStore()
    owner = _LeaseController(kv=kv, max_pending_jobs=0)
    ran = Event()

    def rejected(*args):
        raise RuntimeError("executor offline")

    with closing(owner):
        with monkeypatch.context() as patch, ThreadPoolExecutor(1) as executor:
            patch.setattr(owner, "_executor", executor)
            patch.setattr(executor, "submit", rejected)
            with pytest.raises(BackendError, match="executor offline"):
                _submit(owner, "one", ran.set)
        old_id = owner.store.payload_job_id(SCOPE, "one")
        assert owner.store.read(SCOPE, old_id)[1].status == "failed"
        assert not owner.store.alive(SCOPE, old_id)
        assert not _submit(owner, "one").reused
    assert not ran.is_set()


def test_slow_registration_never_claims(monkeypatch):
    monkeypatch.setattr(ingest_store, "LEASE_SECONDS", 0.6)
    kv = InMemoryKVStore()
    owner = _LeaseController(kv=kv, max_pending_jobs=0)
    start = owner.store.start_lease

    def slow(scope, job_id):
        start(scope, job_id)
        time.sleep(0.15)

    with closing(owner):
        with monkeypatch.context() as patch:
            patch.setattr(owner.store, "start_lease", slow)
            with pytest.raises(BackendError, match="registration"):
                _submit(owner, "slow")
        assert not kv.scan(SCOPE)
        assert not _submit(owner, "slow").reused


def test_expired_publisher_returns_capacity_before_its_reply(monkeypatch):
    monkeypatch.setattr(ingest_store, "LEASE_SECONDS", 0.6)
    kv = InMemoryKVStore()
    owner = _LeaseController(kv=kv, max_pending_jobs=0)
    claim, end = owner.store.claim, owner.store.end_lease
    cleaned, resume = Event(), Event()

    def late(job, previous):
        assert claim(job, previous)
        if job.payload_id == "slow":
            assert resume.wait(4)
        return True

    def observe_end(scope, job_id):
        end(scope, job_id)
        cleaned.set()

    monkeypatch.setattr(owner.store, "claim", late)
    monkeypatch.setattr(owner.store, "end_lease", observe_end)
    with closing(owner), ThreadPoolExecutor(1) as callers:
        try:
            delayed = callers.submit(_submit, owner, "slow")
            assert cleaned.wait(2)
            assert not _submit(owner, "new").reused
        finally:
            resume.set()
        with pytest.raises(BackendError, match="lost"):
            delayed.result(timeout=2)


def test_monitor_wakes_when_last_ownership_check_finishes(monkeypatch):
    finish_task, poll_started, finish_poll, monitor_waiting = (Event() for _ in range(4))
    lease_ended = Event()
    admissions = []

    class ObservedAdmission(Condition):
        monitor = None

        def wait(self, timeout=None):
            thread = current_thread()
            if thread.name == "ingest-monitor" and lease_ended.is_set() and self.monitor is None:
                # Require a notification after the last lease is gone.
                self.monitor = thread
                monitor_waiting.set()
                return super().wait()
            return super().wait(timeout)

    class PausedPollController(_LeaseController):
        def _poll_jobs(self, active):
            poll_started.set()
            assert finish_poll.wait(4)

    def observe_admission(lock):
        admission = ObservedAdmission(lock)
        admissions.append(admission)
        return admission

    with monkeypatch.context() as patch:
        patch.setattr(ingest_job, "Condition", observe_admission)
        owner = PausedPollController(kv=InMemoryKVStore())
    admission, = admissions
    end = owner.store.end_lease

    def task():
        assert finish_task.wait(4)
        return []

    def observe_end(scope, job_id):
        end(scope, job_id)
        with admission:
            lease_ended.set()
            admission.notify_all()

    monkeypatch.setattr(owner.store, "end_lease", observe_end)
    with closing(owner):
        try:
            _submit(owner, "active", task)
            assert poll_started.wait(2)
            finish_task.set()
            assert monitor_waiting.wait(2)
            monitor = admission.monitor
            assert monitor is not None
            finish_poll.set()
            monitor.join(timeout=2)
            assert not monitor.is_alive(), "the last ownership check must wake the monitor"
        finally:
            finish_task.set()
            finish_poll.set()
            with admission:
                admission.notify_all()


def test_late_mixed_reply_latches_stops_but_retries_unconfirmed_success():
    leases = IngestLeases(3, 30)
    lock = RLock()
    timestamp = datetime.now(UTC)
    entries = []
    for key in ("denied", "missing", "healthy"):
        job = IngestJob(key, key, "s", SCOPE, "pending", timestamp, timestamp)
        lease = JobLease(job, lock, lambda: None, 0, 30)
        leases.reserve(lease)
        leases.activate(lease, 0)
        leases.mark_published(lease, 0)
        entries.append(lease)
    jobs = leases.start_round(10)
    leases.finish_round(
        jobs, 10, 15.25, [LeaseRenewal.DENIED, LeaseRenewal.LOST, LeaseRenewal.RENEWED],
    )
    denied, missing, healthy = entries
    assert denied.reason == "denied" and missing.reason == "lease_lost"
    assert leases.paused and healthy.confirmed_until == 30
    retry = leases.start_round(16.25)
    assert retry == [healthy.job]
    leases.finish_round(retry, 16.25, 17, [LeaseRenewal.RENEWED])
    assert not leases.paused and healthy.confirmed_until == 46.25
    assert denied.wait(0) and missing.wait(0)


def test_queued_renewal_denial_keeps_reason_without_implying_a_write(monkeypatch):
    monkeypatch.setattr(ingest_store, "LEASE_SECONDS", 1.5)
    kv = InMemoryKVStore()
    owner = _LeaseController(kv=kv)
    entered, wrote = Event(), Event()

    def task():
        entered.set()
        assert ingest_cancel_signal.get().wait(3)
        begin_ingest_write()
        wrote.set()
        return []

    def denied(keys, **options):
        return [LeaseRenewal.DENIED] * len(keys)

    monkeypatch.setattr(kv, "renew_leases", denied)
    with closing(_LeaseController(kv=kv)) as observer:
        with closing(owner):
            active = _submit(owner, "active", task).job
            assert entered.wait(2)
            queued = _submit(owner, "queued", wrote.set).job
        assert not wrote.is_set()
        for job, started in ((active, True), (queued, False)):
            result = observer.status(job.id, scope=SCOPE)
            assert result.status == "failed" and "denied" in result.error
            assert result.partial_write is started
            assert result.retry_requires_reconciliation is started
