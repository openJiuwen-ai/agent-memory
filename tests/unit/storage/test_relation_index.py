"""RelationIndex adapters must share revision, snapshot and recovery semantics."""

from __future__ import annotations

import pytest

from jiuwen_memory.common.type_def import (
    ApplyStatus,
    QueryContext,
    RecordStatus,
    Scope,
)
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore
from jiuwen_memory.storage.relation_index_impl.kv_relation_index import KVRelationIndex
from jiuwen_memory.storage.relation_index_impl.memory_relation_index import MemoryRelationIndex
from jiuwen_memory.storage.relation_index_impl.sqlite_relation_index import SQLiteRelationIndex
from tests.unit.retrieval.unified_index_fixtures import delta, edge, node, ref, scope

pytestmark = pytest.mark.unit


def _adapters(tmp_path):
    return [
        ("memory", MemoryRelationIndex()),
        ("sqlite", SQLiteRelationIndex(tmp_path / "relation.db")),
        ("kv", KVRelationIndex(SQLiteKVStore(str(tmp_path / "kv.db")))),
    ]


def _sample(scope_a, scope_b):
    m1 = ref(scope_a, "M1")
    m2 = ref(scope_b, "M2")
    nodes = [
        node(scope_a, "M1", revision=1, text="小张负责星河项目"),
        node(scope_b, "M2", revision=1, text="星河项目在深圳交付"),
    ]
    edges = [
        edge(scope_a, "R1", m1, m2, kind=__import__(
            "jiuwen_memory.common.type_def", fromlist=["EdgeKind"]
        ).EdgeKind.SHARED_ENTITY, evidence=(m1,)),
    ]
    return nodes, edges, m1, m2


@pytest.mark.parametrize("name", ["memory", "sqlite", "kv"])
def test_apply_idempotent_stale_conflict_and_snapshot(tmp_path, name):
    adapters = dict(_adapters(tmp_path))
    index = adapters[name]
    scope_a, scope_b = scope("a"), scope("b")
    nodes, edges, m1, m2 = _sample(scope_a, scope_b)
    result = index.apply(scope_a, delta(nodes, edges))
    assert result.status is ApplyStatus.APPLIED
    again = index.apply(scope_a, delta(nodes, edges))
    assert again.status is ApplyStatus.DUPLICATE
    changed = index.apply(scope_a, delta([node(scope_a, "M1", revision=1, text="改")]))
    assert changed.status is ApplyStatus.CONFLICT
    stale = index.apply(scope_a, delta([node(scope_a, "M1", revision=1, text="other")]))
    assert stale.status in {ApplyStatus.CONFLICT, ApplyStatus.STALE}
    newer = index.apply(scope_a, delta([node(scope_a, "M1", revision=2, text="新值")]))
    assert newer.status is ApplyStatus.APPLIED
    old = index.apply(scope_a, delta([node(scope_a, "M1", revision=1, text="旧值")]))
    assert old.status is ApplyStatus.STALE
    view = index.snapshot(QueryContext(scope=scope_a, config=None))
    assert view.nodes()[m1].text == "新值"
    assert m2 in view.nodes()


@pytest.mark.parametrize("name", ["memory", "sqlite", "kv"])
def test_tombstone_and_lower_revision_do_not_revive(tmp_path, name):
    index = dict(_adapters(tmp_path))[name]
    scope_a = scope("a")
    unit = node(scope_a, "M1", text="原文")
    index.apply(scope_a, delta([unit]))
    tombstone = index.apply(scope_a, delta([node(
        scope_a, "M1", revision=2, status=RecordStatus.TOMBSTONE
    )]))
    assert tombstone.status is ApplyStatus.APPLIED
    stale = index.apply(scope_a, delta([node(scope_a, "M1", revision=1, text="旧")]))
    assert stale.status is ApplyStatus.STALE
    view = index.snapshot(QueryContext(scope=scope_a, config=None))
    assert ref(scope_a, "M1") not in view.nodes()


def test_sqlite_restart_keeps_records(tmp_path):
    path = tmp_path / "relation.db"
    scope_a = scope("a")
    index = SQLiteRelationIndex(path)
    index.apply(scope_a, delta([node(scope_a, "M1", text="持久")]))
    index.close()
    reopened = SQLiteRelationIndex(path)
    try:
        view = reopened.snapshot(QueryContext(scope=scope_a, config=None))
        assert view.nodes()[ref(scope_a, "M1")].text == "持久"
    finally:
        reopened.close()


def test_kv_restart_and_half_write_repair(tmp_path):
    index = KVRelationIndex(SQLiteKVStore(str(tmp_path / "kv.db")))
    scope_a = scope("a")
    src = ref(scope_a, "M1")
    dst = ref(scope_a, "M2")
    index.apply(scope_a, delta(
        [node(scope_a, "M1", text="A"), node(scope_a, "M2", text="B")],
        [edge(scope_a, "R1", src, dst, evidence=(src,))],
    ))
    # Drop one adjacency side; repair must restore it from the committed edge.

    edge_ref = edge(scope_a, "R1", src, dst, evidence=(src,)).ref
    identity = __import__("hashlib").sha256(edge_ref.stable_id().encode()).hexdigest()
    adjacency_key = index._key(
        index._active_generation(scope_a), "adjacency",
        f"in/{__import__('hashlib').sha256(dst.stable_id().encode()).hexdigest()}/{identity}",
    )
    index._kv.delete(Scope(org=scope_a.org, space=scope_a.space), adjacency_key)
    repaired = index.repair(scope_a)
    assert repaired["repaired"] >= 1
    # Simulate a half-written edge: record exists without commit marker -> invisible.
    record_key = index._key(index._active_generation(scope_a), "edges", identity)
    marker_key = index._key(index._active_generation(scope_a), "committed", identity)
    index._kv.delete(Scope(org=scope_a.org, space=scope_a.space), marker_key)
    view = index.snapshot(QueryContext(scope=scope_a, config=None))
    assert edge_ref not in view.edges()
    # Restart with a fresh adapter over the same persistent KV.
    del record_key
    restarted = KVRelationIndex(SQLiteKVStore(str(tmp_path / "kv.db")))
    view2 = restarted.snapshot(QueryContext(scope=scope_a, config=None))
    assert edge_ref not in view2.edges()


def test_generation_switch_keeps_old_snapshot_and_activates_new(tmp_path):
    scope_a = scope("a")
    index = MemoryRelationIndex()
    index.apply(scope_a, delta([node(scope_a, "M1", text="旧代")]))
    old_ctx = QueryContext(scope=scope_a, config=None)
    old_view = index.snapshot(old_ctx)
    generation = index.begin_generation()
    index.apply_to(scope_a, delta([node(scope_a, "M2", text="新代")]), generation=generation)
    assert ref(scope_a, "M2") not in index.snapshot(old_ctx).nodes()
    index.activate_generation(generation)
    assert ref(scope_a, "M1") not in index.snapshot(old_ctx).nodes()
    assert ref(scope_a, "M2") in index.snapshot(old_ctx).nodes()
    assert old_view.nodes()[ref(scope_a, "M1")].text == "旧代"
