# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Durable state for cross-process ingest admission, cancellation and recovery."""

from __future__ import annotations

import json
from datetime import datetime

from jiuwen_memory.common.errors import BackendError, NotFoundError
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.control.ingest_job import IngestJob
from jiuwen_memory.storage.kv import KVStore

LEASE_SECONDS = 30.0


def job_key(job_id: str) -> str:
    return f"/ingest/jobs/{job_id}"


def payload_key(payload_id: str) -> str:
    return f"/ingest/payloads/{payload_id}"


def encode_job(job: IngestJob, previous: bytes | None = None) -> bytes:
    """Retain additional persisted fields when updating a record from a newer writer."""
    data = json.loads(previous) if previous is not None else {}
    data.update(
        id=job.id,
        payload_id=job.payload_id,
        source_ref=job.source_ref,
        status=job.status,
        created_at=job.created_at.isoformat(),
        updated_at=job.updated_at.isoformat(),
        unit_ids=job.unit_ids,
        error=job.error,
        cancel_requested=job.cancel_requested,
        partial_write=job.partial_write,
        retry_requires_reconciliation=job.retry_requires_reconciliation,
    )
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def decode_job(scope: Scope, job_id: str, raw: bytes) -> IngestJob:
    try:
        data = json.loads(raw)
        if data["id"] != job_id:
            raise ValueError("job record ID differs from its key")
        return IngestJob(
            id=job_id,
            payload_id=str(data["payload_id"]),
            source_ref=str(data["source_ref"]),
            scope=scope,
            status=str(data["status"]),
            created_at=datetime.fromisoformat(data["created_at"]),
            updated_at=datetime.fromisoformat(data["updated_at"]),
            unit_ids=tuple(str(item) for item in data.get("unit_ids", [])),
            error=str(data.get("error", "")),
            cancel_requested=bool(data.get("cancel_requested", False)),
            partial_write=bool(data.get("partial_write", False)),
            retry_requires_reconciliation=bool(data.get("retry_requires_reconciliation", False)),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise BackendError(f"invalid persisted ingest job {job_id!r}") from exc


class SharedIngestStore:
    """Each payload pointer is claimed by CAS after its unique job record is published."""

    def __init__(self, kv: KVStore) -> None:
        self._kv = kv

    def read(self, scope: Scope, job_id: str) -> tuple[bytes, IngestJob] | None:
        try:
            raw = self._kv.get(scope, job_key(job_id))
        except NotFoundError:
            return None
        return raw, decode_job(scope, job_id, raw)

    def insert(self, job: IngestJob) -> None:
        self._kv.insert(job.scope, job_key(job.id), encode_job(job))

    def swap(self, raw: bytes, job: IngestJob) -> bool:
        return self._kv.compare_and_swap(job.scope, job_key(job.id), raw, encode_job(job, raw))

    def payload_job_id(self, scope: Scope, payload_id: str) -> str | None:
        try:
            return self._kv.get(scope, payload_key(payload_id)).decode("utf-8")
        except NotFoundError:
            return None

    def claim(self, job: IngestJob, previous_id: str | None) -> bool:
        expected = previous_id.encode() if previous_id is not None else None
        return self._kv.compare_and_swap(
            job.scope, payload_key(job.payload_id), expected, job.id.encode()
        )

    def discard(self, job: IngestJob) -> None:
        """Discard this submitter's unique unpublished candidate after a lost admission race."""
        self._kv.delete(job.scope, job_key(job.id))

    def start_lease(self, scope: Scope, job_id: str) -> None:
        self._kv.insert(scope, f"/ingest/leases/{job_id}", b"active", ttl=LEASE_SECONDS)

    def renew_lease(self, scope: Scope, job_id: str) -> None:
        """An expired lease raises NotFoundError and cannot be reacquired by this job."""
        self._kv.update(scope, f"/ingest/leases/{job_id}", b"active", ttl=LEASE_SECONDS)

    def alive(self, scope: Scope, job_id: str) -> bool:
        key = f"/ingest/leases/{job_id}"
        ttl = self._kv.remaining_ttl(scope, key)
        # A snapshot that restored values without their TTL cannot prove liveness.
        # Backends without TTL introspection still enforce expiration on exists().
        if ttl is not None:
            return ttl > 0
        return not self._kv.supports_remaining_ttl() and self._kv.exists(scope, key)

    def end_lease(self, scope: Scope, job_id: str) -> None:
        self._kv.delete(scope, f"/ingest/leases/{job_id}")
