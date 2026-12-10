# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""In-process background jobs for long-running ingest requests."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from threading import BoundedSemaphore, Condition, Event, Lock, RLock, Thread
from typing import Literal, cast
from weakref import WeakValueDictionary

from jiuwen_memory.common.errors import BackendError, ConflictError, NotFoundError, ValidationError
from jiuwen_memory.common.ingest_cancellation import ingest_cancel_signal
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.trace.runtime import background_trace
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.control.base import ControlOperatorType
from jiuwen_memory.control.ingest_job import (
    INGEST_JOB_PREFIX,
    IngestCancellation,
    IngestCancelled,
    IngestJob,
    IngestJobController,
    IngestJobProducer,
    IngestSubmission,
    IngestTask,
    check_ingest_cancelled,
    ingest_cancellation,
)
from jiuwen_memory.control.job_impl import ingest_store
from jiuwen_memory.control.job_impl.ingest_store import SharedIngestStore
from jiuwen_memory.storage.kv import KVStore
from jiuwen_memory.storage.store_manager import StoreManagerProducer, resolve_name

logger = get_logger(__name__)
_CAS_ATTEMPTS = 4
_StopReason = Literal["cancelled", "lease_lost"]


class _IngestCoordinator:
    """Admission and active ownership for controllers using one job store."""

    def __init__(self) -> None:
        self.lock = RLock()
        self.owners: dict[str, InProcessIngestJobController] = {}


_COORDINATORS_LOCK = RLock()
_COORDINATORS: WeakValueDictionary[tuple[str, str | int], _IngestCoordinator] = (
    WeakValueDictionary()
)


def _coordinator_for(key: tuple[str, str | int] | None) -> _IngestCoordinator:
    if key is None:
        return _IngestCoordinator()
    with _COORDINATORS_LOCK:
        coordinator = _COORDINATORS.get(key)
        if coordinator is None:
            coordinator = _IngestCoordinator()
            _COORDINATORS[key] = coordinator
        return coordinator


@dataclass(frozen=True)
class _PayloadKey:
    org: str
    space: str
    user: str
    agent: str
    session: str
    payload_id: str


@dataclass
class _TerminalPublication:
    job: IngestJob
    write_started: bool
    retry_at: float | None = 0.0
    retry_delay: float = 1.0


class InProcessIngestJobController(IngestJobController):
    """Own queueing, status persistence and payload idempotency for ingest."""

    def __init__(
        self,
        *,
        max_workers: int = 1,
        max_pending_jobs: int = 2,
        kv: KVStore | None = None,
        require_shared: bool | None = None,
    ) -> None:
        if max_workers <= 0:
            raise ValidationError("max_workers must be greater than zero")
        if max_pending_jobs < 0:
            raise ValidationError("max_pending_jobs must be non-negative")
        self._kv = kv
        self._store_key = kv.coordination_key() if kv is not None else None
        self._coordination = _coordinator_for(self._store_key)
        # The deployed single-instance entry point opts out explicitly. Direct
        # callers that leave it unset can still select sharing by KV capability.
        can_share = (
            require_shared is not False and kv is not None and kv.supports_compare_and_swap()
        )
        self._shared = SharedIngestStore(kv) if can_share else None
        self._require_shared = require_shared is True
        self._monitor: Thread | None = None
        self._monitor_stop = Event()
        self._max_workers = max_workers
        self._executor: ThreadPoolExecutor | None = None
        self._capacity = BoundedSemaphore(max_workers + max_pending_jobs)
        self._jobs: dict[str, IngestJob] = {}
        self._unpublished: dict[str, _TerminalPublication] = {}
        self._futures: dict[str, Future[None]] = {}
        self._cancellations: dict[str, IngestCancellation] = {}
        self._job_id_by_payload: dict[_PayloadKey, str] = {}
        self._lock = RLock()
        self._admission = Condition(self._lock)
        self._submitting = 0
        self._payload_locks: WeakValueDictionary[_PayloadKey, Lock] = WeakValueDictionary()
        self._flush_lock = Lock()
        self._closed = False
        self._drained = False

    def operator_type(self) -> ControlOperatorType:
        return ControlOperatorType.INGEST_JOB

    def health(self) -> None:
        return None

    def submit(
        self,
        *,
        payload_id: str,
        source_ref: str,
        scope: Scope,
        task: IngestTask,
    ) -> IngestSubmission:
        self._check_capability()
        key = _payload_key(scope, payload_id)
        with self._submission_slot(key), self._store_binding():
            for _ in range(_CAS_ATTEMPTS):
                existing = self._find_existing(scope, payload_id, key)
                if existing is not None:
                    if existing.status in {"pending", "running", "succeeded"}:
                        if existing.source_ref != source_ref:
                            raise ConflictError(
                                "ingest_payload", payload_id,
                                "the same payload_id cannot point to a different source",
                            )
                        return IngestSubmission(existing, reused=True)
                    if existing.retry_requires_reconciliation:
                        raise ConflictError(
                            "ingest_payload", payload_id,
                            f"previous ingest job {existing.id} may have written data; "
                            "reconcile before using a new payload_id",
                        )
                now = datetime.now(UTC)
                job = IngestJob(
                    id=f"{INGEST_JOB_PREFIX}{uuid.uuid4().hex}",
                    payload_id=payload_id,
                    source_ref=source_ref,
                    scope=scope,
                    status="pending",
                    created_at=now,
                    updated_at=now,
                )
                if not self._capacity.acquire(blocking=False):
                    raise BackendError("ingest job queue is full")
                try:
                    if self._shared is None:
                        self._persist(job, update_payload=True)
                    elif not self._publish(job, existing):
                        self._capacity.release()
                        continue
                except Exception:
                    self._capacity.release()
                    raise
                break
            else:
                raise BackendError("ingest payload mapping changed repeatedly during submission")
            try:
                future = self._enqueue(job, key, task)
            except RuntimeError as exc:
                try:
                    self._update(job.id, status="failed", error=str(exc))
                except Exception:
                    if self._shared is not None:
                        with self._lock:
                            self._unpublished[job.id] = _TerminalPublication(
                                self._jobs[job.id], False,
                            )
                            self._ensure_monitor()
                    raise
                if self._shared is not None:
                    self._end_lease(job)
                raise BackendError(f"failed to submit ingest job: {exc}") from exc
            future.add_done_callback(lambda completed: self._finished(job.id, completed))
        return IngestSubmission(job, reused=False)

    @contextmanager
    def _submission_slot(self, key: _PayloadKey) -> Iterator[None]:
        if self._shared is None:
            with self._lock, self._coordination.lock:
                if self._closed:
                    raise BackendError("ingest job controller is closed")
                yield
            return
        with self._admission:
            if self._closed:
                raise BackendError("ingest job controller is closed")
            # Reuse a duplicate claim before competing for this controller's queue capacity.
            payload_lock = self._payload_locks.setdefault(key, Lock())
            self._submitting += 1
        try:
            with payload_lock:
                yield
        finally:
            with self._admission:
                self._submitting -= 1
                if not self._submitting:
                    self._admission.notify_all()

    def _enqueue(self, job: IngestJob, key: _PayloadKey, task: IngestTask) -> Future[None]:
        with self._lock:
            self._jobs[job.id] = job
            if self._shared is None:
                self._job_id_by_payload[key] = job.id
            signal = (
                _JobCancellationEvent(lambda: self._remote_stop_reason(job))
                if self._shared is not None else Event()
            )
            self._cancellations[job.id] = IngestCancellation(signal)
            try:
                if self._shared is not None:
                    self._ensure_monitor()
                if self._executor is None:
                    self._executor = ThreadPoolExecutor(
                        max_workers=self._max_workers, thread_name_prefix="memory-ingest",
                    )
                future = self._executor.submit(self._run, job.id, task)
            except RuntimeError as exc:
                self._cancellations.pop(job.id, None)
                self._capacity.release()
                raise exc
            self._futures[job.id] = future
            with self._coordination.lock:
                self._coordination.owners[job.id] = self
            return future

    def _publish(self, job: IngestJob, previous: IngestJob | None) -> bool:
        """Only the winner of the payload CAS can enqueue the callback.

        Publish a complete record before exposing its ID. An ambiguous backend failure
        leaves the record readable and its lease expires without executing the task.
        """
        store = self._shared
        store.start_lease(job.scope, job.id)
        store.insert(job)
        if store.claim(job, previous.id if previous is not None else None):
            return True
        try:
            store.discard(job)
            store.end_lease(job.scope, job.id)
        except Exception:
            # Cleanup cannot change who won the payload CAS. The unclaimed job
            # cannot execute and its lease expires even when deletion is denied.
            logger.warning("unclaimed ingest candidate cleanup failed: %s", job.id, exc_info=True)
        return False

    def _remote_stop_reason(self, job: IngestJob) -> _StopReason | None:
        with self._store_binding():
            try:
                record = self._shared.read(job.scope, job.id)
                if record is None:
                    return "lease_lost"
                current = record[1]
                if current.cancel_requested:
                    return "cancelled"
                if (
                    current.status not in {"pending", "running"}
                    or not self._shared.alive(job.scope, job.id)
                ):
                    return "lease_lost"
            except BackendError:
                logger.warning("ingest ownership check failed for %s", job.id, exc_info=True)
        return None

    def _ensure_monitor(self) -> None:
        if self._monitor is None:
            monitor = Thread(target=self._monitor_jobs, name="ingest-ownership", daemon=True)
            monitor.start()
            self._monitor = monitor

    def _monitor_jobs(self) -> None:
        """Keep pending and running work live, also waking blocked cancellation waits."""
        renew_interval = ingest_store.LEASE_SECONDS / 3
        interval = min(0.5, renew_interval)
        renew_at: dict[str, float] = {}
        while not self._monitor_stop.wait(interval):
            with self._lock:
                active = [
                    (self._jobs[job_id], future,
                     cast(_JobCancellationEvent, self._cancellations[job_id].requested))
                    for job_id, future in self._futures.items()
                ]
                terminal = [
                    pending.job for pending in self._unpublished.values()
                    if pending.retry_at is not None
                ]
                if not active and not terminal:
                    self._monitor = None
                    return
            now = time.monotonic()
            renew_at = {
                job.id: renew_at.get(job.id, signal.first_renewal)
                for job, _, signal in active
            } | {
                job.id: renew_at.get(job.id, now)
                for job in terminal
            }
            for job, future, signal in active:
                if future.done():
                    continue
                try:
                    lease_lost = self._renew_lease_if_due(job, renew_at, renew_interval)
                    signal.poll()
                    if lease_lost:
                        signal.request_stop("lease_lost")
                    if signal.reason == "cancelled":
                        future.cancel()
                except Exception:
                    logger.exception("ingest ownership check failed for %s", job.id)
            for job in terminal:
                self._renew_lease_if_due(job, renew_at, renew_interval)
            self._flush_terminal_results()

    def _renew_lease_if_due(
        self, job: IngestJob, renew_at: dict[str, float], renew_interval: float,
    ) -> bool:
        """Return True if the backend confirms that the lease can no longer be renewed."""
        if time.monotonic() < renew_at[job.id]:
            return False
        try:
            with self._store_binding():
                self._shared.renew_lease(job.scope, job.id)
        except NotFoundError:
            renew_at[job.id] = float("inf")
            return True
        except Exception:
            logger.warning("ingest lease renewal failed for %s", job.id, exc_info=True)
            renew_interval = min(1.0, renew_interval)
        renew_at[job.id] = time.monotonic() + renew_interval
        return False

    def _finished(self, job_id: str, future: Future[None]) -> None:
        failure = None if future.cancelled() else future.exception()
        with self._lock:
            if failure is not None:
                current = self._jobs[job_id]
                state = self._cancellations[job_id]
                unit_ids = tuple(dict.fromkeys((*current.unit_ids, *state.unit_ids)))
                has_writes = state.write_started or bool(unit_ids)
                # Execution is over even when a state-store write failed. Preserve an
                # already computed outcome and its IDs; never leave an orphan running.
                detail = f"ingest state persistence failed: {failure}"
                result = replace(
                    current,
                    status="failed" if current.status in {"pending", "running"} else current.status,
                    unit_ids=unit_ids,
                    error=detail if current.status in {"pending", "running"} else current.error,
                    partial_write=(
                        current.partial_write
                        or (has_writes and current.status != "succeeded")
                    ),
                    retry_requires_reconciliation=(
                        current.retry_requires_reconciliation
                        or (has_writes and current.status != "succeeded")
                    ),
                )
                if self._shared is not None:
                    self._unpublished[job_id] = _TerminalPublication(result, has_writes)
                self._jobs[job_id] = replace(
                    result, error="; ".join(dict.fromkeys(filter(None, (result.error, detail)))),
                )
            end_lease = self._shared is not None and job_id not in self._unpublished
            job = self._jobs[job_id]
            self._futures.pop(job_id, None)
            self._cancellations.pop(job_id, None)
            self._capacity.release()
            with self._coordination.lock:
                self._coordination.owners.pop(job_id, None)
        if end_lease:
            self._end_lease(job)
        if failure is not None:
            logger.error("Ingest worker failed: job_id=%s", job_id,
                         exc_info=(type(failure), failure, failure.__traceback__))

    def _end_lease(self, job: IngestJob) -> None:
        try:
            with self._store_binding():
                self._shared.end_lease(job.scope, job.id)
        except Exception:
            logger.exception("ingest lease cleanup failed for %s", job.id)

    def _flush_terminal_results(self, *, force: bool = False) -> None:
        """Retry result publication only; worker slots and callbacks are already released."""
        with self._flush_lock:
            with self._lock:
                now = time.monotonic()
                due = [
                    pending for pending in self._unpublished.values()
                    if force or (pending.retry_at is not None and pending.retry_at <= now)
                ]
            for pending in due:
                result = pending.job
                job_id = result.id
                try:
                    with self._store_binding():
                        committed = self._commit_shared(result, pending.write_started)
                except Exception as exc:
                    retryable = isinstance(exc, BackendError)
                    detail = f"ingest state persistence failed: {exc}"
                    with self._lock:
                        self._jobs[job_id] = replace(
                            result,
                            error="; ".join(dict.fromkeys(filter(None, (result.error, detail)))),
                        )
                        pending.retry_at = (
                            time.monotonic() + pending.retry_delay if retryable else None
                        )
                        pending.retry_delay = min(10.0, pending.retry_delay * 2)
                    if not retryable:
                        logger.error(
                            "ingest terminal publication stopped for %s", job_id, exc_info=True
                        )
                        self._end_lease(result)
                else:
                    with self._lock:
                        self._jobs[job_id] = committed
                        del self._unpublished[job_id]
                    self._end_lease(committed)

    def _check_capability(self) -> None:
        if self._require_shared and (
            self._shared is None or not self._kv.supports_shared_records()
        ):
            raise BackendError("multi-instance ingest requires a shared KV with compare_and_swap")

    def status(self, job_id: str, *, scope: Scope) -> IngestJob:
        self._check_capability()
        if self._shared is not None:
            with self._store_binding():
                job = self._read_shared(scope, job_id, recover=False)
        else:
            with self._lock, self._store_binding():
                job = self._jobs.get(job_id) or self._load(scope, job_id)
        if job is None or job.scope != scope:
            raise NotFoundError("ingest_job", job_id)
        return job

    def cancel(self, job_id: str, *, scope: Scope) -> None:
        job = self.status(job_id, scope=scope)
        if job.status not in {"pending", "running"} or job.cancel_requested:
            return
        with self._coordination.lock:
            owner = self._coordination.owners.get(job_id)
        if owner is not None:
            # Release the registry lock before taking another controller's lock.
            owner.cancel_owned(job_id, scope)
        elif self._shared is not None:
            self._request_shared_cancel(job)
        elif self.status(job_id, scope=scope).status in {"pending", "running"}:
            raise BackendError("ingest job has no active execution")

    def _request_shared_cancel(self, job: IngestJob) -> IngestJob:
        with self._store_binding():
            for _ in range(_CAS_ATTEMPTS):
                record = self._shared.read(job.scope, job.id)
                if record is None:
                    raise NotFoundError("ingest_job", job.id)
                raw, current = record
                if current.status not in {"pending", "running"} or current.cancel_requested:
                    return current
                updated = replace(
                    current, cancel_requested=True, updated_at=datetime.now(UTC),
                    status="cancelled" if current.status == "pending" else current.status,
                )
                if self._shared.swap(raw, updated):
                    return updated
        raise BackendError(f"ingest job changed repeatedly during cancellation: {job.id}")

    def cancel_owned(self, job_id: str, scope: Scope) -> None:
        """Cancel an ingest job on the controller that owns its execution."""
        if self._shared is not None:
            job = self.status(job_id, scope=scope)
            if job.status not in {"pending", "running"} or job.cancel_requested:
                return
            with self._lock:
                state = self._cancellations.get(job_id)
                future = self._futures.get(job_id)
            updated = self._request_shared_cancel(job)
            if updated.cancel_requested and state is not None and future is not None:
                cast(_JobCancellationEvent, state.requested).request_stop("cancelled")
                # Cancellation may synchronously invoke the callback that releases the lease.
                future.cancel()
            return
        with self._lock:
            job = self.status(job_id, scope=scope)
            if job.status not in {"pending", "running"} or job.cancel_requested:
                return
            state = self._cancellations.get(job_id)
            future = self._futures.get(job_id)
            if state is None or future is None:
                raise BackendError("ingest job has no active execution")
            updated = replace(
                job, cancel_requested=True, updated_at=datetime.now(UTC),
                status="cancelled" if job.status == "pending" else job.status,
            )
            self._persist(updated)
            self._jobs[job_id] = updated
            state.requested.set()
            # If the worker is already waiting for the lock, _run observes cancelled.
            future.cancel()

    def close(self, *, wait: bool = True) -> None:
        with self._admission:
            if self._drained:
                return
            self._closed = True
            # A shared claim admitted before close must enqueue before executor shutdown.
            self._admission.wait_for(lambda: not self._submitting)
            executor = self._executor
        # 不在状态锁内 join：任务结束时还要取得该锁持久化最终状态。
        # admission 已封闭仍允许后续 wait=True 升级为等待已提交任务全部结束。
        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=False)
        if wait:
            if self._shared is not None:
                self._flush_terminal_results(force=True)
            with self._lock:
                unpublished = tuple(self._unpublished)
                has_retryable = any(
                    pending.retry_at is not None for pending in self._unpublished.values()
                )
                if not has_retryable:
                    self._monitor_stop.set()
                    monitor = self._monitor
                else:
                    monitor = None
            if monitor is not None:
                monitor.join()
            with self._lock:
                if unpublished:
                    job_ids = ", ".join(unpublished)
                    raise BackendError(
                        f"ingest terminal results still require persistence: {job_ids}"
                    )
                self._drained = True

    def _find_existing(
        self,
        scope: Scope,
        payload_id: str,
        key: _PayloadKey,
    ) -> IngestJob | None:
        if self._shared is not None:
            job_id = self._shared.payload_job_id(scope, payload_id)
            if job_id is None:
                return None
            job = self._read_shared(scope, job_id, recover=True)
            if job is None:
                raise BackendError("ingest payload refers to a missing job")
            return job
        job_id = self._job_id_by_payload.get(key)
        mapping_key = ingest_store.payload_key(payload_id)
        if self._kv is not None and self._kv.exists(scope, mapping_key):
            job_id = self._kv.get(scope, mapping_key).decode("utf-8")
        existing = (self._jobs.get(job_id) or self._load(scope, job_id)) if job_id else None
        if existing is not None:
            if existing.scope != scope:
                return None
            if existing.id not in self._jobs and existing.id in self._coordination.owners:
                return existing  # Read fresh status from the shared store on the next call.
            if existing.id not in self._jobs:
                # This is the authorized submit path, unlike the read-only status path.
                self._persist(existing)
            self._jobs[existing.id] = existing
            self._job_id_by_payload[key] = existing.id
        return existing

    def _read_shared(self, scope: Scope, job_id: str, *, recover: bool) -> IngestJob | None:
        with self._lock:
            local = self._jobs.get(job_id)
            unpublished = job_id in self._unpublished
        if local is not None and local.scope == scope:
            if local.status not in {"pending", "running"} and not (recover and unpublished):
                return local
        for _ in range(_CAS_ATTEMPTS):
            record = self._shared.read(scope, job_id)
            if record is None:
                return None
            raw, job = record
            if job.status not in {"pending", "running"} or self._shared.alive(scope, job_id):
                return job
            # Terminal state may have committed between the record and lease reads.
            interrupted = _interrupted(job)
            if recover:
                if self._shared.swap(raw, interrupted):
                    return interrupted
            elif self._shared.read(scope, job_id) == record:
                return interrupted
        raise BackendError(f"ingest job changed repeatedly during recovery: {job_id}")

    def _run(self, job_id: str, task: IngestTask) -> None:
        current = self._update(job_id, status="running")
        if current.status != "running":
            return
        with self._lock:
            state = self._cancellations[job_id]
        token = ingest_cancellation.set(state)
        signal_token = ingest_cancel_signal.set(state.requested)
        status, error = "succeeded", ""
        interrupted = False
        unit_ids = state.unit_ids
        try:
            check_ingest_cancelled()
            with background_trace(self, current.scope, job_id, "ingest"):
                units = task()
            unit_ids = tuple(dict.fromkeys((*state.unit_ids, *(u.id for u in units))))
        except IngestCancelled as exc:
            if (
                isinstance(state.requested, _JobCancellationEvent)
                and state.requested.reason == "lease_lost"
            ):
                status, error = "failed", _interrupted(current).error
                interrupted = True
            else:
                status, error = "cancelled", str(exc)
            unit_ids = state.unit_ids
        except Exception as exc:
            logger.exception("Ingest job failed: job_id=%s", job_id)
            status, error, unit_ids = "failed", str(exc), state.unit_ids
        finally:
            ingest_cancel_signal.reset(signal_token)
            ingest_cancellation.reset(token)
        # Local cancellation and completion share the state lock. Shared completion
        # checks for cancellation again in the durable CAS.
        with self._lock if self._shared is None else nullcontext():
            cancelled = (
                state.requested.reason == "cancelled"
                if isinstance(state.requested, _JobCancellationEvent)
                else state.requested.is_set()
            )
            if status == "succeeded" and cancelled:
                status = "cancelled"
            has_writes = state.write_started or bool(unit_ids)
            partial_write = interrupted or (has_writes and status != "succeeded")
            self._update(
                job_id, status=status, error=error, unit_ids=unit_ids,
                partial_write=partial_write, retry_requires_reconciliation=partial_write,
            )

    def _update(
        self,
        job_id: str,
        *,
        status: str,
        unit_ids: tuple[str, ...] = (),
        error: str = "",
        partial_write: bool = False,
        retry_requires_reconciliation: bool = False,
    ) -> IngestJob:
        with self._lock:
            current = self._jobs[job_id]
            if status == "running" and current.status != "pending":
                return current
            desired = replace(
                current, status=status, updated_at=datetime.now(UTC),
                error=error, unit_ids=unit_ids, partial_write=partial_write,
                retry_requires_reconciliation=retry_requires_reconciliation,
            )
            if self._shared is None:
                self._jobs[job_id] = desired
                self._persist(desired)
                return desired
            cancellation = self._cancellations.get(job_id)
            write_started = cancellation is not None and cancellation.write_started
        try:
            with self._store_binding():
                result = self._commit_shared(desired, write_started)
        except Exception as exc:
            # The completion callback needs the actual outcome if durable state is unavailable.
            with self._lock:
                self._jobs[job_id] = desired
            raise exc
        with self._lock:
            self._jobs[job_id] = result
        return result

    def _commit_shared(self, desired: IngestJob, write_started: bool) -> IngestJob:
        """Reconcile a worker's observation with the newest record for this job."""
        store = self._shared
        retried = False
        for _ in range(_CAS_ATTEMPTS):
            try:
                record = store.read(desired.scope, desired.id)
                if record is None:
                    raise NotFoundError("ingest_job", desired.id)
                raw, current = record
                if current.status in {"pending", "running"}:
                    updated = replace(desired, cancel_requested=current.cancel_requested)
                    if desired.status == "running" and not store.alive(desired.scope, desired.id):
                        updated = _interrupted(current)
                    elif current.cancel_requested and desired.status == "succeeded":
                        has_writes = write_started or bool(desired.unit_ids)
                        updated = replace(
                            updated, status="cancelled", partial_write=has_writes,
                            retry_requires_reconciliation=has_writes,
                        )
                else:
                    # Recovery can commit before the synchronous write returns. Append only
                    # newly confirmed products while retaining the recovery decision.
                    ids = tuple(dict.fromkeys((*current.unit_ids, *desired.unit_ids)))
                    if (
                        current.status != "failed" or not current.retry_requires_reconciliation
                        or ids == current.unit_ids
                    ):
                        return current
                    updated = replace(current, unit_ids=ids)
                if store.swap(raw, updated):
                    return updated
            except BackendError:
                if retried:
                    raise
                retried = True
        raise BackendError(f"ingest job changed repeatedly during publication: {desired.id}")

    def _store_binding(self) -> AbstractContextManager[None]:
        if self._kv is None or self._store_key is None:
            return nullcontext()
        return self._kv.bind_coordination(self._store_key)

    def _persist(self, job: IngestJob, *, update_payload: bool = False) -> None:
        if self._kv is None:
            return
        value = ingest_store.encode_job(job)
        with self._store_binding():
            job_key = ingest_store.job_key(job.id)
            if self._kv.exists(job.scope, job_key):
                self._kv.update(job.scope, job_key, value)
            else:
                self._kv.insert(job.scope, job_key, value)
            if not update_payload:
                return
            payload_key = ingest_store.payload_key(job.payload_id)
            payload_value = job.id.encode("utf-8")
            if self._kv.exists(job.scope, payload_key):
                self._kv.update(job.scope, payload_key, payload_value)
            else:
                self._kv.insert(job.scope, payload_key, payload_value)

    def _load(self, scope: Scope, job_id: str) -> IngestJob | None:
        with self._coordination.lock:
            if self._kv is None or not self._kv.exists(scope, ingest_store.job_key(job_id)):
                return None
            raw = self._kv.get(scope, ingest_store.job_key(job_id))
            active = job_id in self._coordination.owners
        job = ingest_store.decode_job(scope, job_id, raw)
        if job.status in {"pending", "running"} and not active:
            job = _interrupted(job)
            # Recovery here is a read-only projection. Status is called before PEP
            # authorization; only authorized mutation paths may persist recovery.
        return job


def _interrupted(job: IngestJob) -> IngestJob:
    return replace(
        job, status="failed", updated_at=datetime.now(UTC),
        error="ingest job was interrupted after losing its execution owner",
        partial_write=job.status == "running",
        retry_requires_reconciliation=job.status == "running",
    )


class _JobCancellationEvent(Event):
    """Wake cooperative waits for cancellation or lost ownership, retaining the first cause."""

    def __init__(self, remote_stop_reason: Callable[[], _StopReason | None]) -> None:
        super().__init__()
        self._remote_stop_reason = remote_stop_reason
        self._reason_lock = Lock()
        self.reason: _StopReason | None = None
        self.first_renewal = time.monotonic() + ingest_store.LEASE_SECONDS / 3

    def request_stop(self, reason: _StopReason) -> None:
        with self._reason_lock:
            if self.reason is None:
                self.reason = reason
                self.set()

    def poll(self) -> None:
        if not super().is_set():
            reason = self._remote_stop_reason()
            if reason is not None:
                self.request_stop(reason)

    def is_set(self) -> bool:
        self.poll()
        return super().is_set()


def _payload_key(scope: Scope, payload_id: str) -> _PayloadKey:
    return _PayloadKey(
        org=scope.org,
        space=scope.space,
        user=scope.user,
        agent=scope.agent,
        session=scope.session,
        payload_id=payload_id,
    )


@IngestJobProducer.register("in_process")
def _build(config):
    deployment = config.ctx.globals.get("deployment")
    return InProcessIngestJobController(
        max_workers=int(config.get("ingest_max_workers", 1)),
        max_pending_jobs=int(config.get("ingest_max_pending_jobs", 2)),
        kv=StoreManagerProducer.resolve(config).kv(resolve_name(config, "kv_store")),
        require_shared=isinstance(deployment, dict) and deployment.get("multi_instance") is True,
    )
