from __future__ import annotations

from io import BytesIO

import pytest

from jiuwen_memory.common.errors import NotFoundError, ValidationError
from jiuwen_memory.common.tokenizer.tokenizer_impl.whitespace_tokenizer import WhitespaceTokenizer
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.storage._support import decode_scope_segment, scope_dims, scope_segments
from jiuwen_memory.storage.fs_impl.in_memory_fs_store import InMemoryFSStore
from jiuwen_memory.storage.fs_impl.local_fs import LocalFSStore
from jiuwen_memory.storage.fulltext_impl.in_memory_fulltext_store import InMemoryFulltextStore
from jiuwen_memory.storage.fusion_impl.in_memory_fusion_store import InMemoryFusionStore
from jiuwen_memory.storage.graph_impl.in_memory_graph_store import InMemoryGraphStore
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore
from jiuwen_memory.storage.types import (
    Document,
    Edge,
    FusionQuery,
    FusionRecord,
    GraphQuery,
    Node,
    TextQuery,
    VectorQuery,
    VectorRecord,
)
from jiuwen_memory.storage.vector_impl.in_memory_vector_store import InMemoryVectorStore

pytestmark = pytest.mark.unit


_SPACE_A = Scope(org="acme", space="product", user="alice")
_SPACE_B = Scope(org="acme", space="coding", user="alice")


def _scope_tuple(scope: Scope) -> tuple[str, str, str, str, str]:
    return (scope.org, scope.space, scope.user, scope.agent, scope.session)


def test_scope_helpers_treat_space_as_fixed_partition_under_org() -> None:
    assert scope_dims(Scope(org="acme", user="alice")) == [
        ("org", "acme"),
        ("space", ""),
        ("user", "alice"),
    ]
    assert scope_segments(Scope(org="acme", user="alice")) == [
        "acme",
        "_",
        "alice",
        "_",
        "_",
    ]


@pytest.mark.parametrize("dim", ["org", "space", "user", "agent", "session"])
@pytest.mark.parametrize("value", [".", "..", "a.", "..\\x", "a\x00b", " a", "a ", "_"])
def test_scope_segments_rejects_path_unsafe_values(dim: str, value: str) -> None:
    """任意维度都不能渲染成路径分量（issue #374）。"""
    scope = Scope(**{dim: value})

    with pytest.raises(ValidationError):
        scope_segments(scope)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ({"org": "a/b"}, {"org": "a_b"}),
        ({"org": "a:b"}, {"org": "a_b"}),
        ({"space": "a:b"}, {"space": "a_b"}),
        ({"org": "a/b"}, {"org": "a", "space": "b"}),
        ({"user": "a%2Fb"}, {"user": "a/b"}),
    ],
)
def test_scope_segments_are_injective(left: dict[str, str], right: dict[str, str]) -> None:
    """不同取值必须渲染成不同段：替换式渲染会让 ``a/b`` 与 ``a_b`` 撞同一命名空间。"""
    assert scope_segments(Scope(**left)) != scope_segments(Scope(**right))


@pytest.mark.parametrize("value", ["", "acme", "a/b", "a:b", "a%2Fb", "a_b"])
def test_scope_segment_rendering_round_trips(value: str) -> None:
    """段可逆：``scope_segments`` 与 ``decode_scope_segment`` 互逆。"""
    assert decode_scope_segment(scope_segments(Scope(org=value))[0]) == value


def test_local_fs_scopes_with_dot_segments_never_collide(tmp_path) -> None:
    """``space=".."`` 不得让两个 org 落到同一物理目录，也不得越出 root。"""
    store = LocalFSStore(root=str(tmp_path / "memfs"))
    org_a = Scope(org="orgA", space="..")
    org_b = Scope(org="orgB", space="..")

    with pytest.raises(ValidationError):
        store.insert(org_a, "asset-1", BytesIO(b"alice-secret"))
    with pytest.raises(ValidationError):
        store.get(org_b, "asset-1")
    # ``org=".."`` 修复前会把 base 解析到 root 之外，资产管理直接写出 root
    with pytest.raises(ValidationError):
        store.insert(Scope(org=".."), "leak.txt", BytesIO(b"escaped"))
    assert not list(tmp_path.rglob("leak.txt")), "root 之外不得出现被拒绝取值的文件"


def test_local_fs_escaped_segments_never_collide(tmp_path) -> None:
    """``a/b`` 与 ``a_b`` 是不同的 org，必须落到不同物理目录（跨租户撞目录）。"""
    store = LocalFSStore(root=str(tmp_path / "memfs"))
    slash = Scope(org="a/b")
    underscore = Scope(org="a_b")

    store.insert(slash, "asset", BytesIO(b"slash"))
    store.insert(underscore, "asset", BytesIO(b"underscore"))

    with store.get(slash, "asset") as fh:
        assert fh.read() == b"slash"
    with store.get(underscore, "asset") as fh:
        assert fh.read() == b"underscore"


def test_in_memory_kv_isolates_same_key_by_space() -> None:
    store = InMemoryKVStore()

    store.insert(_SPACE_A, "same", b"a")
    store.insert(_SPACE_B, "same", b"b")

    assert store.get(_SPACE_A, "same") == b"a"
    assert store.get(_SPACE_B, "same") == b"b"
    assert {_scope_tuple(scope) for scope in store.scopes()} == {
        _scope_tuple(_SPACE_A),
        _scope_tuple(_SPACE_B),
    }


def test_sqlite_kv_isolates_same_key_by_space(tmp_path) -> None:
    store = SQLiteKVStore(str(tmp_path / "kv.sqlite3"))

    store.insert(_SPACE_A, "same", b"a")
    store.insert(_SPACE_B, "same", b"b")

    assert store.get(_SPACE_A, "same") == b"a"
    assert store.get(_SPACE_B, "same") == b"b"
    assert {_scope_tuple(scope) for scope in store.scopes()} == {
        _scope_tuple(_SPACE_A),
        _scope_tuple(_SPACE_B),
    }


def test_vector_store_isolates_same_id_by_space() -> None:
    store = InMemoryVectorStore()

    store.insert(_SPACE_A, [VectorRecord(id="same", vector=[1.0, 0.0])])
    store.insert(_SPACE_B, [VectorRecord(id="same", vector=[0.0, 1.0])])

    assert store.get(_SPACE_A, ["same"])[0].vector == [1.0, 0.0]
    assert store.get(_SPACE_B, ["same"])[0].vector == [0.0, 1.0]
    assert [hit.id for hit in store.search(_SPACE_A, VectorQuery(vector=[1.0, 0.0]))] == ["same"]


def test_fulltext_store_isolates_same_id_by_space() -> None:
    store = InMemoryFulltextStore(WhitespaceTokenizer())

    store.insert(_SPACE_A, [Document(id="same", text="alpha")])
    store.insert(_SPACE_B, [Document(id="same", text="beta")])

    assert store.get(_SPACE_A, ["same"])[0].text == "alpha"
    assert store.get(_SPACE_B, ["same"])[0].text == "beta"
    assert store.search(_SPACE_A, TextQuery(text="beta")) == []


def test_graph_store_isolates_same_node_by_space() -> None:
    store = InMemoryGraphStore()

    store.insert(
        _SPACE_A,
        nodes=[Node(id="root"), Node(id="neighbor-a")],
        edges=[Edge(id="edge", source="root", target="neighbor-a")],
    )
    store.insert(
        _SPACE_B,
        nodes=[Node(id="root"), Node(id="neighbor-b")],
        edges=[Edge(id="edge", source="root", target="neighbor-b")],
    )

    assert [node.id for node in store.search(_SPACE_A, GraphQuery(start_id="root"))] == [
        "neighbor-a"
    ]
    assert [node.id for node in store.search(_SPACE_B, GraphQuery(start_id="root"))] == [
        "neighbor-b"
    ]


def test_fusion_store_isolates_same_id_by_space() -> None:
    store = InMemoryFusionStore(WhitespaceTokenizer())

    store.insert(_SPACE_A, [FusionRecord(id="same", vector=[1.0, 0.0], text="alpha")])
    store.insert(_SPACE_B, [FusionRecord(id="same", vector=[0.0, 1.0], text="beta")])

    assert store.get(_SPACE_A, ["same"])[0].text == "alpha"
    assert store.get(_SPACE_B, ["same"])[0].text == "beta"
    assert store.search(_SPACE_A, FusionQuery(vector=[0.0, 1.0], text="beta")) == []


def test_fs_store_isolates_refs_by_space() -> None:
    store = InMemoryFSStore()

    ref_a = store.insert(_SPACE_A, "same.bin", BytesIO(b"a"))
    ref_b = store.insert(_SPACE_B, "same.bin", BytesIO(b"b"))

    assert ref_a != ref_b
    assert store.get(_SPACE_A, ref_a).read() == b"a"
    assert store.get(_SPACE_B, ref_b).read() == b"b"
    with pytest.raises(NotFoundError):
        store.get(_SPACE_A, ref_b)
