# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""GraphMem 读侧关系投影与原生图的独立装配。"""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.type_def import ParsedQuery, RecallChannel, normalize
from jiuwen_memory.common.type_def.hierarchy import HierarchyKind
from jiuwen_memory.common.type_def.memory import LifecycleState, memory_key
from jiuwen_memory.common.type_def.memory_codec import dumps
from jiuwen_memory.config import AssemblyContext
from jiuwen_memory.storage.bootstrap import register_backends
from jiuwen_memory.storage.domain_store_impl import CompositeDomainStore
from jiuwen_memory.storage.domain_store_impl.graphmem_recaller import GraphMemRecaller
from jiuwen_memory.storage.store_manager import StoreManagerProducer
from jiuwen_memory.storage.store_manager_impl import CompositeStoreManager
from jiuwen_memory.storage.types import Document

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolate_factories():
    Factory.reset_all()
    yield
    Factory.reset_all()


@pytest.fixture
def graphmem(world):
    manager = CompositeStoreManager(kv=world.kv, fulltext=world.fulltext)
    return GraphMemRecaller(CompositeDomainStore.for_manager(manager), world.keyword)


def test_project_current_truth(graphmem, world, scope, unit_factory, index_unit_fn) -> None:
    seed = unit_factory("s", "flight Alice")
    seed.entities = ["Alice"]
    other = unit_factory("t", "Alice Berlin")
    other.entities = ["Alice"]
    for unit in (seed, other, unit_factory("noise", "Alice")):
        index_unit_fn(world, unit)
    query = ParsedQuery(raw="flight")
    assert [h.unit_id for h in graphmem.recall(scope, query, 3)] == ["t"]
    filtered = replace(query, recheck_filters=normalize({"tags": "unknown"}))
    assert not graphmem.recall(scope, filtered, 3)
    for unit in (replace(other, entities=[]), replace(other, lifecycle=LifecycleState.FORGOTTEN)):
        world.kv.update(scope, memory_key(unit.id), dumps(unit))
        assert not graphmem.recall(scope, query, 3)
    world.kv.delete(scope, memory_key("t"))
    assert not graphmem.recall(scope, query, 3)


def test_scoped_tree_edges(graphmem, world, scope, unit_factory, index_unit_fn) -> None:
    seed = unit_factory("root", "holiday")
    seed.hierarchy.kind = HierarchyKind.TOPIC
    seed.hierarchy.child_ids = ["a", "b", "c"]
    seed.hierarchy.child_scopes = [scope, replace(scope, user="other"), scope]
    index_unit_fn(world, seed)
    for uid in ("a", "b", "c"):
        child = unit_factory(uid, "photo")
        child.hierarchy.kind = HierarchyKind.TOPIC
        child.hierarchy.parent_id = "root" if uid != "c" else "old"
        index_unit_fn(world, child)
    assert [h.unit_id for h in graphmem.recall(scope, ParsedQuery(raw="holiday"), 5)] == ["a"]


def _domain(native: bool, enabled: bool, *, document: bool = False):
    register_backends()
    profile = {"graphmem_enabled": enabled, "write_document": document}
    ctx = AssemblyContext.from_dict({
        "globals": {"store_manager": "main", "vector_enabled": False,
                    "layers_index_enabled": False, "graph_enabled": native},
        "kv_store": {"default": "memory"},
        "store_manager": {"main": {"target": "composite", "params": {
            "domain_stores": {"default": profile},
        }}},
    })
    return StoreManagerProducer.build_named("main", ctx).domain_store()


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
def test_independent_switches(scope, native, enabled) -> None:
    domain = _domain(native, enabled)
    query = ParsedQuery(raw="test")
    result = domain.recall(scope, query, channels=[RecallChannel.GRAPH], recall_limit=5)
    expected = (["GraphRecaller"] if native else []) + (["GraphMemRecaller"] if enabled else [])
    assert [batch.source for batch in result.batches] == expected
    result = domain.recall(scope, query, channels=[RecallChannel.KEYWORD], recall_limit=5)
    assert len(result.batches) == 1 and result.batches[0].channel == RecallChannel.KEYWORD


def test_document_mode_rejected() -> None:
    with pytest.raises(ValidationError, match="GraphMem"):
        _domain(False, True, document=True)


def test_cross_session_descent_and_ambiguity(graphmem, world, scope, unit_factory) -> None:
    query_scope = replace(scope, session="")
    remote = replace(scope, session="other")
    seed = unit_factory("s", "flight", scope=scope)
    seed.entities = ["Alice"]
    parent = unit_factory("p", "Alice", scope=remote)
    parent.entities = ["Alice"]
    parent.hierarchy.kind = HierarchyKind.TOPIC
    parent.hierarchy.child_ids = ["photo"]
    leaf = unit_factory("photo", "sunset", scope=remote)
    leaf.hierarchy.kind = HierarchyKind.TOPIC
    leaf.hierarchy.parent_id = "p"
    for unit in (seed, parent, leaf):
        world.kv.insert(unit.scope, memory_key(unit.id), dumps(unit))

    # 模拟跨会话全文端口；真源由真实 KV 按 scope_dims 物化。

    world.fulltext.insert(query_scope, [
        Document(id="s", text="flight"), Document(id="p", text="Alice"),
    ])
    query = ParsedQuery(raw="flight")
    assert [h.unit_id for h in graphmem.recall(query_scope, query, 5)] == ["p", "photo"]
    world.kv.insert(scope, memory_key("p"), dumps(replace(parent, scope=scope)))
    assert not graphmem.recall(query_scope, query, 5)


def test_bounded_expansion(
    graphmem, world, scope, unit_factory, index_unit_fn, monkeypatch,
) -> None:
    seed = unit_factory("s", "travel")
    seed.tags = [f"tag{i}" for i in range(60)]
    index_unit_fn(world, seed)
    for i in range(10):
        index_unit_fn(world, unit_factory(str(i), "tag0", tags=["tag0"]))
    calls = []
    recall = world.keyword.recall

    def counted(owner, query, top_k):
        calls.append(top_k)
        return recall(owner, query, top_k)

    monkeypatch.setattr(world.keyword, "recall", counted)
    assert len(graphmem.recall(scope, ParsedQuery(raw="travel"), 2)) == 2
    assert calls == [6, 8, 8, 8, 8]


def test_vector_seed_uses_existing_embedding(world, scope, unit_factory, index_unit_fn) -> None:
    manager = CompositeStoreManager(kv=world.kv, fulltext=world.fulltext, vector=world.vector)
    recaller = GraphMemRecaller(
        CompositeDomainStore.for_manager(manager), world.keyword, world.vector_recaller,
    )
    seed = unit_factory("seed", "travel")
    seed.hierarchy.kind = HierarchyKind.TOPIC
    seed.hierarchy.child_ids = ["detail"]
    detail = unit_factory("detail", "photo")
    detail.hierarchy.kind = HierarchyKind.TOPIC
    detail.hierarchy.parent_id = "seed"
    index_unit_fn(world, seed)
    world.kv.insert(scope, memory_key(detail.id), dumps(detail))
    query = ParsedQuery(raw="vacation", vector=world.embedder.embed(["travel"])[0])
    assert [h.unit_id for h in recaller.recall(scope, query, 1)] == ["detail"]


def test_idxmem_candidates_are_scoped_filtered_and_ordered(
    graphmem, world, scope, unit_factory, index_unit_fn,
) -> None:
    for uid in ["a", "b", "forgotten", "foreign"]:
        unit = unit_factory(uid, "Project Atlas")
        if uid == "foreign":
            unit.scope = replace(scope, user="other")
        if uid == "forgotten":
            unit.lifecycle = LifecycleState.FORGOTTEN
        index_unit_fn(world, unit)
    ids = ["b", "missing", "foreign", "forgotten", "a", "b"]
    query = ParsedQuery(raw="Atlas", extensions={"idxmem_candidates": ids})
    assert [x.unit_id for x in graphmem.recall(scope, query, 10)] == ["b", "a"]
    assert not graphmem.recall(scope, replace(query, extensions={"idxmem_candidates": []}), 10)
    assert not graphmem.recall(scope, replace(query, extensions={"idxmem_candidates": "a"}), 10)


@pytest.mark.parametrize("field", ["entities", "tags"])
def test_filtered_vector_seed_falls_back_to_keywords(
    world, scope, unit_factory, index_unit_fn, field,
) -> None:
    seed = unit_factory("seed", "flight Alice")
    target = unit_factory("other", "Alice Berlin")
    setattr(seed, field, [" Alice ", " ", " extracted "])
    setattr(target, field, ["Alice  ", ""])
    noise = unit_factory("noise", "Alice")
    noise.tags = ["extracted", " "]
    for unit in (seed, target, noise):
        index_unit_fn(world, unit)
    manager = CompositeStoreManager(kv=world.kv, fulltext=world.fulltext)
    vector = SimpleNamespace(recall=lambda *_: [SimpleNamespace(unit_id="deleted")])
    recaller = GraphMemRecaller(CompositeDomainStore.for_manager(manager), world.keyword, vector)
    query = ParsedQuery(raw="flight", vector=[1.0])
    assert [h.unit_id for h in recaller.recall(scope, query, 3)] == ["other"]


def test_shard_recall_uses_native_channels_only() -> None:
    from tests.unit.storage.test_shards_extension import SCOPE, FakeRecaller, build_stack

    _, domain, _ = build_stack()
    native = FakeRecaller(["u1", "u2"])
    domain.bind_recallers([native, GraphMemRecaller(domain, native)])
    query = ParsedQuery(raw="x", extensions={"shards": ["profile"], "idxmem_candidates": ["u2"]})
    result = domain.recall(SCOPE, query, channels=None, recall_limit=10)
    assert len(result.batches) == 1
    assert [item.unit_id for item in result.batches[0].candidates] == ["u1"]
