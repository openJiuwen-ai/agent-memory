"""Middle conversion must read the same document store as the write pipeline."""

import asyncio
from dataclasses import replace

import pytest

from jiuwen_memory.api import assemble_runtime, internal_context
from jiuwen_memory.common.type_def import LifecycleState, MemoryTier, Scope, memory_key
from jiuwen_memory.common.type_def.memory_codec import dumps
from jiuwen_memory.construction.index_builder_impl.document_index_builder import (
    DocumentIndexBuilder,
)
from jiuwen_memory.control.jobs_impl.middle_to_long_job import MiddleToLongJob
from jiuwen_memory.control.lifecycle_impl.kv_lifecycle_manager import KVLifecycleManager
from tests.support.scoped_authenticator import ScopedAuthenticator
from tests.support.whitebox import private
from tests.unit.control.test_middle_to_long_job import _make_unit, _RecordingEvolver, _ScriptedLLM

pytestmark = pytest.mark.unit


@pytest.fixture
def document_runtime(tmp_path):
    runtime = assemble_runtime(config={
        "globals": {
            "write_document": True, "watch_document": False,
            "vector_enabled": False, "graph_enabled": False,
        },
        "markdown_store": {"default": {"target": "local", "params": {"root": str(tmp_path)}}},
        "shadow_index": {"default": {"target": "sqlite", "params": {"tokenizer": "default"}}},
        "constructor": {"default": {"target": "document"}},
        "extractor": {"default": {"target": "keyword", "params": {"chunker": "default"}}},
        "dedup": {"default": {"target": "shadow", "params": {"embedder": "default"}}},
        "scheduler": {"default": {"target": "in_process"}},
    })
    try:
        yield runtime
    finally:
        runtime.close()


def test_document_middle_extracts_and_archives_original(document_runtime) -> None:
    """The synchronous scheduler finishes the actual job before add returns."""
    scope = Scope(org="acme", user="alice")
    (original,) = document_runtime.api.add(
        "Budget is 180000", scope, security=internal_context(ScopedAuthenticator(scope)),
        system_metadata={"infer": "true", "middle": "true"},
    )
    storage = private(document_runtime, "_kernel").storage
    assert not storage.kv().list(scope).entries
    units = storage.domain_store().list(scope).items
    assert len(units) == 2, "expected the archived original and a derived document"
    by_id = {unit.id: unit for unit in units}
    source = by_id.pop(original.id)
    assert source.tier == MemoryTier.WORKING
    assert source.lifecycle == LifecycleState.ARCHIVED
    assert source.system_metadata["middle"] == "true"
    (derived,) = by_id.values()
    assert derived.provenance == [source.id]
    assert derived.tier == MemoryTier.SEMANTIC
    assert derived.lifecycle == LifecycleState.ACTIVE
    assert "middle" not in derived.system_metadata


def test_document_middle_retries_only_marked_units_in_scope(document_runtime) -> None:
    storage = private(document_runtime, "_kernel").storage
    kv, domain = storage.kv(), storage.domain_store()
    scope = Scope(org="acme", user="alice", agent="sales", session="s1", space="demo")
    index = DocumentIndexBuilder(domain)
    # A stale KV row must never be mixed in, even after the document queue empties.
    stale = dumps(_make_unit("old", scope, "old"))
    kv.insert(scope, memory_key("old"), stale)
    index.build([
        _make_unit("pending", scope, "pending"),
        _make_unit("unmarked", scope, "unmarked", middle=False),
        *(_make_unit(key, replace(scope, **{key: "other"}), key)
          for key in ("org", "space", "user", "agent", "session")),
    ])
    evolver = _RecordingEvolver(fail_on_batches=1)
    job = MiddleToLongJob(
        scope, kv, evolver, KVLifecycleManager(kv, domain_store=domain), index,
        _ScriptedLLM([]), concurrency=1,
    )
    first = asyncio.run(job.run())
    assert first.detail["processed"] == "0"
    assert domain.get(scope, ["pending"])[0].lifecycle == LifecycleState.ACTIVE
    second = asyncio.run(job.run())
    assert second.detail["processed"] == "1"
    assert domain.get(scope, ["pending"])[0].lifecycle == LifecycleState.ARCHIVED
    assert asyncio.run(job.run()).detail["is_done"] == "true"
    assert [[u.id for u in batch] for batch, _ in evolver.calls] == [["pending"], ["pending"]]
    assert kv.get(scope, memory_key("old")) == stale
