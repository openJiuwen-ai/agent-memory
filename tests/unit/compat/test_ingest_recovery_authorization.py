"""Ingest cancellation must pass the same trusted-context and WRITE PEP as evolve."""

# White-box fault injection verifies persistence and authorization boundaries.
# pylint: disable=protected-access

from datetime import UTC, datetime

import pytest

from jiuwen_memory.api import (
    PermissionDeniedError,
    Scope,
    assemble_runtime,
)
from jiuwen_memory.control.ingest_job import IngestJob
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from tests.unit.api.fixtures import security_for

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("method", "failure"),
    [("job_status", "authorize"), ("job_cancel", "authorize"), ("job_cancel", "audit")],
)
def test_recovery_lookup_before_denial_never_mutates_storage(monkeypatch, method, failure) -> None:
    kv = InMemoryKVStore()
    runtime = assemble_runtime(kv=kv)
    api = runtime.api
    scope = Scope(org="acme", user="alice")
    security = security_for(api, scope)
    jobs = api._ingest_jobs
    now = datetime.now(UTC)
    job = IngestJob("ing_interrupted", "p", "s", scope, "running", now, now)
    jobs._persist(job, update_payload=True)
    key = f"/ingest/jobs/{job.id}"
    before = kv.get(scope, key)

    def reject(*args, **kwargs):
        raise PermissionDeniedError("test denied")

    try:
        projected = jobs.status(job.id, scope=scope)
        assert projected.status == "failed" and projected.retry_requires_reconciliation
        assert kv.get(scope, key) == before
        monkeypatch.setattr(
            api, "_authorize" if failure == "authorize" else "_ensure_audit_integrity_healthy",
            reject,
        )
        with pytest.raises(PermissionDeniedError, match="test denied"):
            getattr(api, method)(job.id, scope=scope, security=security)
        assert kv.get(scope, key) == before
        assert not jobs._jobs and not jobs._job_id_by_payload
    finally:
        runtime.close()
