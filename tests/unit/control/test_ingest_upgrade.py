# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Recovery after draining an older writer with contradictory terminal evidence."""

import json
from contextlib import closing

import pytest

from jiuwen_memory.common.errors import ConflictError
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.control.job_impl.ingest_job import InProcessIngestJobController
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("status", ["cancelled", "failed"])
@pytest.mark.parametrize("evidence", ["unit_ids", "partial_write", "retry_requires_reconciliation"])
def test_legacy_terminal_evidence_requires_reconciliation(tmp_path, status, evidence, shared):
    scope = Scope(org="acme", space="prod", user="u1")
    record = {
        "future": {"marker": 42},
        "id": "old",
        "payload_id": "p",
        "source_ref": "s",
        "status": status,
        "created_at": "2026-12-15T06:59:09.609245+00:00",
        "updated_at": "2026-12-15T06:59:09.613180+00:00",
        "cancel_requested": status == "cancelled",
        "unit_ids": [],
        "partial_write": False,
        "retry_requires_reconciliation": False,
    }
    record[evidence] = ["old-unit"] if evidence == "unit_ids" else True
    raw = json.dumps(record).encode()
    path = str(tmp_path / "jobs.sqlite")
    with closing(SQLiteKVStore(path)) as writer:
        writer.insert(scope, "/ingest/jobs/old", raw)
        writer.insert(scope, "/ingest/payloads/p", b"old")
    with (
        closing(SQLiteKVStore(path)) as kv,
        closing(InProcessIngestJobController(kv=kv, require_shared=shared)) as jobs,
    ):
        job = jobs.status("old", scope=scope)
        assert job.retry_requires_reconciliation
        assert job.unit_ids == tuple(record["unit_ids"])
        with pytest.raises(ConflictError, match="reconcile"):
            jobs.submit(scope=scope, payload_id="p", source_ref="s", task=lambda: [])
        assert kv.get(scope, "/ingest/jobs/old") == raw
        assert kv.get(scope, "/ingest/payloads/p") == b"old"


def test_single_instance_recovers_orphan_without_dropping_newer_fields(tmp_path):
    scope = Scope(user="u")
    raw = json.dumps(
        {
            "future": {"marker": 42},
            "id": "old",
            "payload_id": "p",
            "source_ref": "s",
            "status": "running",
            "created_at": "2026-12-02",
            "updated_at": "2026-12-03",
        }
    ).encode()
    with (
        closing(SQLiteKVStore(str(tmp_path / "kv"))) as kv,
        closing(InProcessIngestJobController(kv=kv, require_shared=False)) as jobs,
    ):
        kv.insert(scope, "/ingest/jobs/old", raw)
        kv.insert(scope, "/ingest/payloads/p", b"old")
        assert jobs.status("old", scope=scope).status == "failed"
        assert kv.get(scope, "/ingest/jobs/old") == raw
        with pytest.raises(ConflictError):
            jobs.submit(scope=scope, payload_id="p", source_ref="s", task=lambda: [])
        recovered = json.loads(kv.get(scope, "/ingest/jobs/old"))
        assert recovered["status"] == "failed" and recovered["retry_requires_reconciliation"]
        assert recovered["future"] == {"marker": 42}
