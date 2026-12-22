# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compact API/engine regression for issue #208 and request-local Schema updates."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jiuwen_memory.api.memory_api_impl.assembly import _build_kernel
from jiuwen_memory.common.errors import (
    BackendError,
    ConflictError,
    NotFoundError,
    PartialFailureError,
    PermissionDeniedError,
)
from jiuwen_memory.common.security import internal_context
from jiuwen_memory.common.security.basic_sec.types import Action, Grant
from jiuwen_memory.common.type_def import Context, EntityBatchResult, LifecycleState, Scope
from jiuwen_memory.construction.evolver_impl import schema_update
from jiuwen_memory.construction.evolver_impl.temporal_validity import time_context
from jiuwen_memory.construction.extractor_impl.entity_schema_extractor import (
    InvalidSchemaExtractionError,
)
from jiuwen_memory.construction.source_update import STRICT_ENTITY_WRITES
from jiuwen_memory.control.engine_impl import in_memory_engine
from jiuwen_memory.control.types import MemoryPatch, UpdateMode
from tests.support.scoped_authenticator import ScopedAuthenticator
from tests.unit.control.fixtures import T0, T1, SchemaWorld, capture_engine

pytestmark = pytest.mark.unit


@pytest.fixture(params=["in_memory", "cloud"])
def world(request, tmp_path, monkeypatch):
    result = SchemaWorld(tmp_path, monkeypatch, request.param)
    yield result
    result.kernel.ingest_jobs.close(wait=True)


@pytest.mark.parametrize("mode", list(UpdateMode))
def test_issue208_refreshes_entities_properties_and_search(world, mode):
    source, old_props = world.add("陈静负责推荐算法迭代")
    world.llm.facts = [("陈静", "review", "陈静上周评审了召回方案的设计文档", "")]
    sentinel, _ = world.add("陈静上周评审了召回方案的设计文档")
    raw_messages = dict(world.kernel.kv.scan(world.scope, "/messages/"))
    world.llm.facts = [("李红", "occupation", "李红负责推荐算法迭代", "")]

    updated = world.update(
        source, MemoryPatch(content="李红负责推荐算法迭代", mode=mode, t_valid=T1)
    )

    assert world.get(updated.id).entities == ["李红"]
    assert world.linked("李红") == {updated.id}
    assert sentinel.id in world.linked("陈静")
    assert updated.id not in world.linked("陈静")
    assert world.get(sentinel.id).content == sentinel.content
    assert dict(world.kernel.kv.scan(world.scope, "/messages/")) == raw_messages
    assert world.kernel.kv.scan(world.scope, "/schema_updates/") == []
    props = [
        u
        for u in world.units()
        if u.provenance == [updated.id] and u.system_metadata.get("schema_entity_name") == "李红"
    ]
    assert len(props) == 1 and props[0].entities == []
    assert props[0].system_metadata["schema_property_name"] == "occupation"
    assert not props[0].supersedes  # Changing the person must not invent a property version chain.
    if mode is UpdateMode.OVERWRITE:
        assert updated.id == source.id
        with pytest.raises(NotFoundError):
            world.get(old_props[0].id)
        assert world.linked("陈静") == {sentinel.id}
    else:
        assert updated.supersedes == source.id
        assert world.get(source.id).lifecycle is LifecycleState.SUPERSEDED
        assert world.get(old_props[0].id).temporal.t_invalid == T1
        assert world.get(updated.id, T0 + timedelta(days=1)).content == source.content
    assert len(world.units()) > 2
    new_hits = world.api.search(
        "李红负责推荐算法迭代", Context(scope=world.scope), top_k=2, security=world.security
    )
    old_hits = world.api.search(
        "陈静", Context(scope=world.scope), top_k=2, security=world.security
    )
    assert updated.id in {item.unit_id for item in new_hits.items}
    assert updated.id not in {item.unit_id for item in old_hits.items}


def test_schema_update_accepts_mixed_timezone_validity_boundaries(world):
    source, properties = world.add("陈静负责推荐算法迭代")
    old_property = properties[0]
    old_property.temporal.t_invalid = T1 + timedelta(days=365)
    world.index.update([old_property])
    world.llm.facts = [("陈静", "occupation", "陈静负责大模型评测", "")]
    boundary = T1.replace(tzinfo=None)
    source_expiry = T1 + timedelta(days=180)

    updated = world.update(
        source,
        MemoryPatch(
            content="陈静负责大模型评测",
            mode=UpdateMode.SUPERSEDE,
            t_valid=boundary,
            t_invalid=source_expiry,
        ),
    )

    replacements = [unit for unit in world.units() if unit.supersedes == old_property.id]
    assert updated.temporal.t_valid == boundary
    assert updated.temporal.t_invalid == source_expiry
    assert world.get(old_property.id).temporal.t_invalid == boundary
    assert len(replacements) == 1
    assert replacements[0].temporal.t_invalid == source_expiry


@pytest.mark.parametrize("mode", list(UpdateMode))
def test_empty_content_retracts_entities_and_single_source_property(world, mode):
    source, props = world.add("陈静负责推荐算法迭代")
    updated = world.update(source, MemoryPatch(content="", mode=mode, t_valid=T1))
    assert world.get(updated.id).entities == []
    assert updated.id not in world.linked("陈静")
    if mode is UpdateMode.OVERWRITE:
        with pytest.raises(NotFoundError):
            world.get(props[0].id)
    else:
        assert world.get(props[0].id).temporal.t_invalid == T1


@pytest.mark.parametrize(
    ("response", "error"),
    [("broken json", InvalidSchemaExtractionError), (TimeoutError("LLM timeout"), TimeoutError)],
)
def test_failed_extraction_does_not_change_memory_or_entities(world, response, error):
    source, _ = world.add("陈静负责推荐算法迭代")
    before = world.snapshot()
    world.llm.response = response
    with pytest.raises(error):
        world.update(source, MemoryPatch(content="李红负责算法"))
    assert world.snapshot() == before
    assert world.linked("陈静") == {source.id}
    assert world.linked("李红") == set()
    assert world.kernel.kv.scan(world.scope, "/schema_updates/") == []


@pytest.mark.parametrize("denied_action", [Action.WRITE, Action.DELETE])
def test_update_only_grant_cannot_create_or_delete_properties(world, denied_action):
    source, _ = world.add("陈静负责推荐算法迭代")
    actor = Scope(org=world.scope.org, user="editor")
    world.api.grant(
        Grant(grantor=world.scope, grantee=actor, actions={Action.UPDATE}),
        security=world.security,
    )
    world.llm.facts = [("李红", "occupation", "李红负责算法", "")]
    content = "李红负责算法" if denied_action is Action.WRITE else ""
    before = world.snapshot()
    with pytest.raises(PermissionDeniedError, match=denied_action.value):
        world.api.update(
            source.id,
            world.scope,
            MemoryPatch(content=content, mode=UpdateMode.OVERWRITE),
            security=internal_context(ScopedAuthenticator(actor)),
        )
    assert world.snapshot() == before
    assert world.linked("陈静") == {source.id}
    assert world.kernel.kv.scan(world.scope, "/schema_updates/") == []


def test_index_failure_reports_partial_write_without_persistent_recovery(world, monkeypatch):
    source, _ = world.add("陈静负责推荐算法迭代")
    world.llm.facts = [("李红", "occupation", "李红负责算法", "")]
    monkeypatch.setattr(
        world.entity_store,
        "execute_operations",
        Mock(return_value=EntityBatchResult(successful_ids=[], failed_ids=["unavailable"])),
    )
    with pytest.raises(PartialFailureError) as caught:
        world.update(source, MemoryPatch(content="李红负责算法", mode=UpdateMode.OVERWRITE))
    assert caught.value.retry_action == "inspect affected records before another update"
    assert isinstance(caught.value.__cause__, BackendError)
    assert any(u.content == "李红负责算法" for u in world.units())
    assert world.kernel.kv.scan(world.scope, "/schema_updates/") == []
    assert STRICT_ENTITY_WRITES.get() is False


@pytest.mark.parametrize("mode", list(UpdateMode))
@pytest.mark.parametrize("entry", ["prepare", "update"])
def test_schema_update_does_not_repeat_source_reads(world, monkeypatch, mode, entry):
    source, _ = world.add("陈静负责推荐算法迭代")
    world.llm.facts = [("李红", "occupation", "李红负责算法", "")]
    patch = MemoryPatch(content="李红负责算法", mode=mode, t_valid=T1)
    store = world.kernel.storage.domain_store()
    local_reads = Mock(wraps=in_memory_engine.load_units)
    cloud_reads = Mock(wraps=store.get)
    commit_reads = Mock(wraps=schema_update.load_units)
    monkeypatch.setattr(in_memory_engine, "load_units", local_reads)
    monkeypatch.setattr(store, "get", cloud_reads)
    monkeypatch.setattr(schema_update, "load_units", commit_reads)

    if entry == "prepare":
        plan = asyncio.run(world.engine.prepare_update(source.id, world.scope, patch))
        updated = asyncio.run(world.engine.commit_update(plan))
    else:
        updated = asyncio.run(world.engine.update(source.id, world.scope, patch))

    assert updated.content == patch.content
    assert updated.entities == ["李红"]
    assert local_reads.call_count + cloud_reads.call_count == 1
    source_reads = sum(c.args[2] == [source.id] for c in commit_reads.call_args_list)
    # One revision check and one existence check when writing the source (or retiring its old ID).
    assert source_reads == 2


@pytest.mark.parametrize("mode", list(UpdateMode))
@pytest.mark.parametrize("change", ["source_modified", "source_deleted", "property_modified"])
def test_commit_still_rejects_changed_inputs_before_writing(world, mode, change):
    source, props = world.add("陈静负责推荐算法迭代")
    world.llm.facts = [("李红", "occupation", "李红负责算法", "")]
    plan = asyncio.run(
        world.engine.prepare_update(
            source.id, world.scope, MemoryPatch(content="李红负责算法", mode=mode, t_valid=T1)
        )
    )
    if change == "source_deleted":
        world.index.remove([source])
    else:
        edited = props[0] if change == "property_modified" else source
        edited.user_metadata["concurrent_edit"] = True
        world.index.update([edited])
    before = world.snapshot()
    old_links = world.linked("陈静")

    with pytest.raises(ConflictError):
        asyncio.run(world.engine.commit_update(plan))

    assert world.snapshot() == before
    assert world.linked("陈静") == old_links
    assert world.linked("李红") == set()


@pytest.mark.parametrize("engine_kind", ["in_memory", "cloud"])
@pytest.mark.parametrize("mode", list(UpdateMode))
def test_schema_disabled_keeps_original_update_path(engine_kind, mode, monkeypatch):
    monkeypatch.setattr("jiuwen_memory.api.memory_api_impl.assembly.setup_logging", lambda _: None)
    route = Mock(return_value=None)
    wiring = capture_engine(monkeypatch, engine_kind, SimpleNamespace(select_for_write=route))
    kernel = _build_kernel(
        config={
            "globals": {"schema_enabled": False, "graph_enabled": False, "rerank_enabled": False},
            "engine": {"default": {"target": engine_kind}},
        }
    )
    try:
        api, engine = kernel.api, wiring.instance
        scope = Scope(org="ordinary", user="alice")
        security = internal_context(ScopedAuthenticator(scope))
        source = api.add("Original", scope, security=security)[0]
        route.reset_mock()
        prepare = Mock(side_effect=AssertionError("ordinary update must bypass Schema preparation"))
        if engine_kind == "cloud":
            store = kernel.storage.domain_store()
            load = Mock(wraps=store.get)
            monkeypatch.setattr(store, "get", load)
        else:
            load = Mock(wraps=in_memory_engine.load_units)
            monkeypatch.setattr(in_memory_engine, "load_units", load)
        monkeypatch.setattr(engine, "prepare_update", prepare)
        updated = api.update(
            source.id, scope, MemoryPatch(content="Updated", mode=mode), security=security
        )
        assert updated.content == "Updated"
        assert (updated.id == source.id) == (mode is UpdateMode.OVERWRITE)
        prepare.assert_not_called()
        # Permission context, audit snapshot and original Engine update each read the source once.
        assert load.call_count == 3
        assert route.call_count == (2 if engine_kind == "cloud" else 0)
    finally:
        kernel.ingest_jobs.close(wait=True)


def test_schema_source_update_clears_property_consolidation_marks(world):
    """外部 update 修正源记忆后，重建的派生属性不保留已失效的巩固标记。"""
    source, props = world.add("陈静负责推荐算法迭代")
    assert props
    for unit in [source, *props]:
        unit.system_metadata["consolidation_done_at"] = "2026-01-01T00:00:00+00:00"
        unit.system_metadata["consolidation_run_id"] = "run-1"
    world.index.update([source, *props])

    world.llm.facts = [("陈静", "occupation", "陈静负责检索算法迭代", "")]
    world.update(source, MemoryPatch(content="陈静负责检索算法迭代"))

    active_properties = []
    for unit in world.units():
        if unit.lifecycle is not LifecycleState.ACTIVE:
            continue
        if unit.system_metadata.get("extraction_mode") != "schema":
            continue
        active_properties.append(unit)
    assert active_properties
    for unit in active_properties:
        assert not unit.system_metadata.get("consolidation_done_at")


def test_schema_update_rejects_non_active_source_with_conflict(world):
    source, _ = world.add("陈静负责推荐算法迭代")
    world.llm.facts = [("李红", "occupation", "李红负责推荐算法迭代", "")]
    second = world.update(
        source, MemoryPatch(content="李红负责推荐算法迭代", mode=UpdateMode.SUPERSEDE, t_valid=T1)
    )

    with pytest.raises(ConflictError):
        asyncio.run(
            world.engine.prepare_update(
                source.id,
                world.scope,
                MemoryPatch(content="王五负责推荐算法迭代", mode=UpdateMode.SUPERSEDE),
            )
        )
    with pytest.raises(ConflictError):
        world.update(
            source,
            MemoryPatch(content="王五负责推荐算法迭代", mode=UpdateMode.SUPERSEDE),
        )

    active_sources = []
    for unit in world.units():
        if unit.lifecycle is not LifecycleState.ACTIVE:
            continue
        if unit.system_metadata.get("schema_source_evidence") is not True:
            continue
        if unit.system_metadata.get("extraction_mode") == "schema":
            continue
        active_sources.append(unit)
    assert [unit.id for unit in active_sources] == [second.id]


@pytest.mark.parametrize("engine_kind", ["in_memory", "cloud"])
def test_schema_overwrite_preserves_t_ingest_and_keeps_time_context_deterministic(
    tmp_path, monkeypatch, engine_kind
):
    schema_world = SchemaWorld(tmp_path, monkeypatch, engine_kind)
    try:
        source, before_props = schema_world.add("陈静负责推荐算法迭代")
        assert len(before_props) == 1
        before = before_props[0]
        # SchemaWorld.add 将 t_valid 固定为 T0；这里还原真实抽取产物 t_valid == t_ingest == T1。
        before.temporal.t_valid = before.temporal.t_ingest
        schema_world.index.update([before])
        assert before.temporal.t_ingest == before.temporal.t_valid

        schema_world.llm.facts = [("陈静", "occupation", "陈静负责检索算法迭代", "")]
        schema_world.update(
            source,
            MemoryPatch(content="陈静负责检索算法迭代", mode=UpdateMode.OVERWRITE),
        )

        after_props = []
        for unit in schema_world.units():
            if unit.lifecycle is not LifecycleState.ACTIVE:
                continue
            if unit.system_metadata.get("extraction_mode") != "schema":
                continue
            after_props.append(unit)
        assert len(after_props) == 1
        after = after_props[0]
        assert after.id == before.id
        assert after.temporal.t_ingest == before.temporal.t_ingest
        assert after.temporal.t_valid == before.temporal.t_valid
        assert "Validity interval: [None, None)" in time_context(after)
    finally:
        schema_world.kernel.ingest_jobs.close(wait=True)
