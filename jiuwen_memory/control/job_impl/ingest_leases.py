# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Local execution deadlines and one renewal schedule per ingest controller."""

from __future__ import annotations

import time
from collections.abc import Callable
from threading import Event, RLock
from typing import Literal

from jiuwen_memory.common.errors import BackendError
from jiuwen_memory.control.ingest_job import IngestJob
from jiuwen_memory.storage.kv import LeaseRenewal

StopReason = Literal["cancelled", "lease_lost", "denied"]


class JobLease(Event):
    """Cooperative stop signal. The first stop reason survives all late replies."""

    def __init__(
        self, job: IngestJob, lock: RLock, remote: Callable[[], StopReason | None],
        started: float, ttl: float,
    ) -> None:
        super().__init__()
        self.job = job
        self._lock = lock
        self._remote = remote
        self.started = started
        self.publish_until = started + ttl
        self.confirmed_until = self.publish_until
        self.phase: Literal["reserved", "publishing", "active"] = "reserved"
        self.reason: StopReason | None = None
        self.lost = False

    def request_stop(self, reason: StopReason) -> None:
        with self._lock:
            if reason != "cancelled":
                self.lost = True
            if self.reason is None:
                self.reason = reason
                self.set()

    def check_deadline(self, now: float) -> None:
        with self._lock:
            if now >= self.confirmed_until:
                self.request_stop("lease_lost")

    def poll(self) -> None:
        self.check_deadline(time.monotonic())
        if not super().is_set():
            try:
                reason = self._remote()
            finally:
                self.check_deadline(time.monotonic())
            if reason is not None:
                self.request_stop(reason)

    def is_set(self) -> bool:
        self.poll()
        return super().is_set()


class IngestLeases:
    """All registry transitions run under the controller lock. No KV calls here."""

    def __init__(self, capacity: int, ttl: float) -> None:
        self.capacity = capacity
        self.ttl = ttl
        self.budget = min(5.0, ttl / 6)
        self.retry = min(1.0, ttl / 30)
        self.interval = ttl / 3
        self.entries: dict[str, JobLease] = {}
        self.next_round = float("inf")
        self.inflight_until: float | None = None
        self.paused = False
        self.probe_after = 0.0
        self.probe: str | None = None

    def reserve(self, lease: JobLease) -> None:
        if len(self.entries) >= self.capacity:
            raise BackendError("ingest lease queue is full")
        if self.inflight_until is not None and lease.started >= self.inflight_until:
            self.paused = True
        if self.paused:
            busy = self.inflight_until is not None or self.probe is not None
            if (
                busy or lease.started < self.probe_after
                or any(not entry.lost for entry in self.entries.values())
            ):
                raise BackendError("ingest lease renewal is paused")
            self.probe = lease.job.id
        self.entries[lease.job.id] = lease

    def activate(self, lease: JobLease, now: float) -> None:
        if now >= lease.started + self.budget:
            raise BackendError("ingest lease registration timed out")
        if self.probe == lease.job.id:
            self.probe = None
            self.paused = False
            self.next_round = float("inf")
        lease.phase = "publishing"
        self.next_round = min(self.next_round, now + self.interval)

    def check_publishing(self, lease: JobLease, now: float) -> None:
        registered = self.entries.get(lease.job.id) is lease and lease.phase == "publishing"
        if not registered or lease.lost or now >= min(lease.publish_until, lease.confirmed_until):
            raise BackendError("ingest publication lost its lease")

    def mark_published(self, lease: JobLease, now: float) -> None:
        self.check_publishing(lease, now)
        lease.phase = "active"

    def release(self, job_id: str, now: float) -> bool:
        """Only the remover owns cleanup. Retryable terminal results retain their slot."""
        if self.probe == job_id:
            self.probe = None
            self.probe_after = now + self.retry
        return self.entries.pop(job_id, None) is not None

    def expire(self, now: float) -> list[IngestJob]:
        if self.inflight_until is not None and now >= self.inflight_until:
            self.paused = True
        abandoned = []
        for lease in self.entries.values():
            if lease.phase == "publishing" and (lease.lost or now >= lease.publish_until):
                abandoned.append(lease.job)
            elif lease.phase == "active":
                lease.check_deadline(now)
        for job in abandoned:
            self.release(job.id, now)
        return abandoned

    def wake_at(self) -> float:
        """The timer must still run when an earlier round is blocked in the backend."""
        at = self.next_round if self.inflight_until is None else (
            float("inf") if self.paused else self.inflight_until
        )
        for lease in self.entries.values():
            if lease.phase == "publishing":
                at = min(at, lease.publish_until)
            elif lease.phase == "active" and not lease.lost:
                at = min(at, lease.confirmed_until)
        return at

    def start_round(self, now: float) -> list[IngestJob]:
        if self.inflight_until is not None or now < self.next_round:
            return []
        jobs = [
            lease.job for lease in self.entries.values()
            if lease.phase != "reserved" and not lease.lost
        ]
        if not jobs:
            self.next_round = float("inf")
            return []
        self.inflight_until = now + self.budget
        self.next_round += self.interval
        if self.next_round <= now:
            self.next_round = now + self.interval
        return jobs

    def finish_round(
        self, jobs: list[IngestJob], started: float, now: float, results: list[LeaseRenewal] | None,
    ) -> None:
        self.inflight_until = None
        expired = now >= started + self.budget
        if expired:
            self.paused = True
        if expired or results is None:
            self.probe_after = now + self.retry
        if results is None:
            results = [LeaseRenewal.RETRY] * len(jobs)
        for job, outcome in zip(jobs, results, strict=True):
            lease = self.entries.get(job.id)
            if lease is None:
                continue
            lease.check_deadline(now)
            if lease.lost:
                continue
            # A late reply can revoke authority but cannot extend it.
            if outcome in (LeaseRenewal.DENIED, LeaseRenewal.LOST):
                lease.request_stop("denied" if outcome == LeaseRenewal.DENIED else "lease_lost")
            elif outcome == LeaseRenewal.RENEWED and not expired:
                lease.confirmed_until = started + self.ttl
                self.paused = False
            else:
                # Pull the entire next round forward, including newly registered jobs.
                self.next_round = min(self.next_round, now + self.retry)
