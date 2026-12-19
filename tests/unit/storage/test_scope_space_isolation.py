from __future__ import annotations

import hashlib
import os
from io import BytesIO
from unittest.mock import Mock, PropertyMock, patch

import pytest

from jiuwen_memory.common.errors import NotFoundError, ValidationError
from jiuwen_memory.common.tokenizer.tokenizer_impl.whitespace_tokenizer import WhitespaceTokenizer
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.storage._support import (
    SCOPE_NAMESPACE_VERSION,
    decode_scope_segment,
    scope_dims,
    scope_namespace,
    scope_namespace_key,
    scope_namespace_logical_id,
    scope_path_parts,
    scope_segments,
)
from jiuwen_memory.storage.fs_impl.in_memory_fs_store import InMemoryFSStore
from jiuwen_memory.storage.fs_impl.local_fs import LocalFSStore
from jiuwen_memory.storage.fulltext_impl.elasticsearch_fulltext import ElasticsearchFulltextStore
from jiuwen_memory.storage.fulltext_impl.in_memory_fulltext_store import InMemoryFulltextStore
from jiuwen_memory.storage.fusion_impl.in_memory_fusion_store import InMemoryFusionStore
from jiuwen_memory.storage.graph_impl.in_memory_graph_store import InMemoryGraphStore
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore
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
from jiuwen_memory.storage.vector_impl import milvus_vector
from jiuwen_memory.storage.vector_impl.in_memory_vector_store import InMemoryVectorStore
from jiuwen_memory.storage.vector_impl.milvus_vector import MilvusVectorStore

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


def test_scope_namespace_is_versioned_away_from_the_old_encoding() -> None:
    """新命名空间带版本分量：旧有损编码写下的键/目录永不被新代码当成自己的数据。"""
    assert scope_namespace(_SPACE_A).startswith(f"{SCOPE_NAMESPACE_VERSION}:")
    assert scope_namespace(_SPACE_A) != ":".join(scope_segments(_SPACE_A))


def test_namespace_version_is_structurally_disjoint_from_legal_old_keys() -> None:
    """``org="v2"`` 的合法历史键不能长成新格式：版本 token 含 ``/``，旧段渲染不会产出它。

    只比 ``v2`` 前缀时，历史键 ``v2:<space>:...`` 恰好符合新格式；``scopes()`` 枚举与
    新版本点读都可能把它当成当前数据，历史记录就被算到别的 scope 头上。
    """
    legacy_scope = Scope(org="v2", space="acme", user="u", agent="a", session="s")
    legacy_key = ":".join((*scope_segments(legacy_scope), "ses:/memory/1"))
    colliding_scope = Scope(org="acme", space="u", user="a", agent="s", session="ses")

    with_bare_token = ":".join(("v2", *scope_segments(colliding_scope), "/memory/1"))
    assert with_bare_token == legacy_key, "裸 v2 版本分量与合法历史键重合（被本用例修复的缺陷）"
    assert not legacy_key.startswith(f"{SCOPE_NAMESPACE_VERSION}:")
    assert getattr(RedisKVStore, "_namespaced")(colliding_scope, "/memory/1") != legacy_key


def test_redis_scopes_ignores_legal_old_keys_whose_org_is_the_version_token() -> None:
    """旧键首段是合法 org ``v2`` 时不算新命名空间；枚举按完整版本分量判定。"""
    store = RedisKVStore(url="redis://example.invalid:6379/0")
    legacy_scope = Scope(org="v2", space="acme", user="alice", agent="a", session="s")
    legacy = (":".join((*scope_segments(legacy_scope), "/memory:1"))).encode()
    client = Mock(scan_iter=Mock(return_value=[legacy]))

    with patch.object(RedisKVStore, "client", new_callable=PropertyMock) as connection:
        connection.return_value = client
        assert store.scopes() == []
    assert client.scan_iter.call_args.kwargs == {"match": f"{SCOPE_NAMESPACE_VERSION}:*"}


def test_es_records_and_queries_carry_the_namespace_version() -> None:
    """ES 文档带版本字段、查询按版本过滤：旧索引文档（无该字段）搜得到却读不到的问题被消除。"""
    store = ElasticsearchFulltextStore(index="memory_versioned")
    source = getattr(store, "_source")(_SPACE_A, Document(id="d1", text="alpha"))
    filters = getattr(store, "_scope_filters")(_SPACE_A)

    assert source["scope_version"] == SCOPE_NAMESPACE_VERSION
    assert {"term": {"scope_version": SCOPE_NAMESPACE_VERSION}} in filters


def test_milvus_expressions_pin_the_namespace_version() -> None:
    """Milvus 搜索/点读/删除共用同一版本过滤：旧集合里的旧物理 ID 一律不命中。"""
    store = MilvusVectorStore(dim=4)
    expected = f'id like "{SCOPE_NAMESPACE_VERSION}%"'

    assert expected in getattr(store, "_expr")(_SPACE_A, None)
    assert expected in getattr(store, "_expr")(Scope(), None)  # 根 scope 也要带版本



def test_physical_ids_round_trip_back_to_the_logical_id() -> None:
    """物理 ID 带版本分量后是七段：逆变换按已知段数切分，不能只剩 session 段 + 逻辑 ID。"""
    logical_id = "memory_unit:1"  # 逻辑 ID 自身可含 ``:``，不能被当成段边界
    # 断言对象就是内部编码器本身，按仓库既有写法经 getattr 取用（类外直取受保护成员被
    # G.CLS.11 判为破坏封装，而编码器不对外提供公开入口）
    es_id = getattr(ElasticsearchFulltextStore, "_doc_id")(_SPACE_A, logical_id)
    milvus_id = getattr(MilvusVectorStore, "_physical_id")(_SPACE_A, logical_id)
    assert es_id == milvus_id == f"{scope_namespace(_SPACE_A)}:{logical_id}"
    assert getattr(ElasticsearchFulltextStore, "_logical_id")(es_id) == logical_id
    assert getattr(milvus_vector, "_logical_id")(milvus_id) == logical_id


def test_es_doc_id_stays_within_the_512_byte_limit() -> None:
    """旧编码 510 字节的物理 ID 加版本前缀会超过 ES ``_id`` 512 字节上限。"""
    scope = Scope(org="a" * 495)
    logical_id = "d" * 6
    legacy = ":".join((*scope_segments(scope), logical_id))
    assert len(legacy.encode("utf-8")) == 510

    doc_id = getattr(ElasticsearchFulltextStore, "_doc_id")(scope, logical_id)

    assert len(doc_id.encode("utf-8")) <= 512
    assert doc_id != f"{scope_namespace(scope)}:{logical_id}"
    assert doc_id == getattr(ElasticsearchFulltextStore, "_doc_id")(scope, logical_id)
    assert doc_id != getattr(ElasticsearchFulltextStore, "_doc_id")(
        Scope(org="a" * 494 + "b"), logical_id
    )


def test_milvus_primary_key_budget_covers_escaped_max_length() -> None:
    """建表上限必须容纳版本前缀、五段最坏转义与满长逻辑 ID，旧预算不够。"""
    scope_len, id_len = 8, 16
    max_scope = ("%/:" * 3)[:scope_len]
    scope = Scope(
        org=max_scope,
        space=max_scope,
        user=max_scope,
        agent=max_scope,
        session=max_scope,
    )
    logical_id = "l" * id_len
    physical_id = getattr(MilvusVectorStore, "_physical_id")(scope, logical_id)
    store = MilvusVectorStore(
        dim=4, scope_field_max_length=scope_len, id_max_length=id_len
    )

    assert len(physical_id) == getattr(store, "_physical_id_len"), (
        "边界物理 ID 必须正好落在主键 VARCHAR 上限内"
    )
    assert len(physical_id) > id_len + 5 * (scope_len + 1), "旧编码预算不足以容纳新编码"


def test_logical_id_decodes_the_old_encoding_but_not_unknown_shapes() -> None:
    """旧有损编码的物理 ID（逻辑 ID 可含 ``:``）可回退；其他版本/摘要形状原样返回。"""
    legacy = ":".join((*scope_segments(_SPACE_A), "doc:1"))
    assert scope_namespace_logical_id(legacy) == "doc:1"
    assert scope_namespace_logical_id("v3/:a:b:c:d:e:doc-1") == "v3/:a:b:c:d:e:doc-1"
    assert scope_namespace_logical_id("v2/h:abc") == "v2/h:abc"
    assert scope_namespace_logical_id("not-a-physical-id") == "not-a-physical-id"


def test_local_fs_plain_normalizes_extended_unc_paths() -> None:
    if os.name != "nt":
        return
    from pathlib import Path

    from jiuwen_memory.storage.fs_impl import local_fs

    plain = getattr(local_fs, "_plain")
    assert plain(Path(r"\\?\UNC\server\share\file")) == plain(
        Path(r"\\server\share\file")
    )


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ({"org": "a_b", "space": "c"}, {"org": "a", "space": "b_c"}),
        ({"org": "a", "space": "b_c"}, {"org": "a_b", "space": "c"}),
        ({"org": "a", "user": "b_c"}, {"org": "a_b", "user": "c"}),
    ],
)
def test_scope_namespace_key_keeps_segment_boundaries(
    left: dict[str, str], right: dict[str, str]
) -> None:
    """图/融合后端用整组命名空间做实例键，``_`` 拼接会让不同段边界撞成同一个。"""
    assert scope_namespace_key(Scope(**left)) != scope_namespace_key(Scope(**right))


def test_scope_path_parts_stay_distinct_under_case_insensitive_comparison() -> None:
    """大小写不敏感的文件系统按折叠后的名字比较，全量摘要必须让两者仍然不同。"""
    upper = [part.casefold() for part in scope_path_parts(Scope(org="Acme"))]
    lower = [part.casefold() for part in scope_path_parts(Scope(org="acme"))]
    assert upper != lower


def test_scope_path_parts_fit_filesystem_component_limit(tmp_path) -> None:
    """目录名用完整 scope 的 64 位摘要，恒有界且不能只靠 32 位短指纹区分。"""
    long_value = "a" * 250
    scope = Scope(org=long_value)
    parts = scope_path_parts(scope)
    assert all(len(part.encode("utf-8")) <= 255 for part in parts)
    assert len(parts) == 2
    assert len(parts[1]) == 64
    assert parts[1] == hashlib.sha256(scope_namespace(scope).encode("utf-8")).hexdigest()
    assert parts != scope_path_parts(Scope(org=long_value[:-1] + "b"))
    multibyte = Scope(org="界" * 100)
    assert all(len(part.encode("utf-8")) <= 255 for part in scope_path_parts(multibyte))

    if os.name != "nt":  # Windows 另有 MAX_PATH 总长限制，组件上限由上面的字节断言覆盖
        store = LocalFSStore(root=str(tmp_path / "memfs"))
        store.insert(scope, "asset", BytesIO(b"long"))
        with store.get(scope, "asset") as fh:
            assert fh.read() == b"long"


def test_local_fs_never_reads_data_written_under_the_old_namespace(tmp_path) -> None:
    """旧命名空间的数据不参与读取：升级后必须迁移或重建，不能靠猜归属读回来。"""
    root = tmp_path / "memfs"
    legacy = root.joinpath(*scope_segments(_SPACE_A))
    legacy.mkdir(parents=True)
    (legacy / "asset").write_bytes(b"legacy")
    store = LocalFSStore(root=str(root))

    with pytest.raises(NotFoundError):
        store.get(_SPACE_A, "asset")


def test_local_fs_isolates_scopes_that_differ_only_in_case(tmp_path) -> None:
    """仅大小写不同的两个 org 在大小写不敏感文件系统上也不得共用目录。"""
    store = LocalFSStore(root=str(tmp_path / "memfs"))
    upper, lower = Scope(org="Acme"), Scope(org="acme")

    store.insert(upper, "asset", BytesIO(b"upper"))
    with pytest.raises(NotFoundError):
        store.get(lower, "asset")


def test_redis_scopes_ignores_keys_from_the_old_encoding() -> None:
    """Redis ``scopes()`` 只枚举当前版本前缀，历史键既不读也不错算归属。"""
    store = RedisKVStore(url="redis://example.invalid:6379/0")
    current = f"{scope_namespace(_SPACE_A)}:/memory/1".encode()
    legacy = f"{':'.join(scope_segments(_SPACE_A))}:/memory/2".encode()
    client = Mock(scan_iter=Mock(return_value=[current, legacy]))

    with patch.object(RedisKVStore, "client", new_callable=PropertyMock) as connection:
        connection.return_value = client
        assert store.scopes() == [_SPACE_A]
    assert client.scan_iter.call_args.kwargs == {"match": f"{SCOPE_NAMESPACE_VERSION}:*"}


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


def test_local_fs_store_rejects_symlinked_scope_directory_redirect(tmp_path) -> None:
    store = LocalFSStore(root=str(tmp_path))
    store.insert(_SPACE_A, "secret.bin", BytesIO(b"tenant-a-only"))

    parts_a = scope_path_parts(_SPACE_A)
    parts_b = scope_path_parts(_SPACE_B)
    dir_a = tmp_path.joinpath(*parts_a)
    dir_b = tmp_path.joinpath(*parts_b)
    dir_b.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(dir_a, dir_b, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not permitted in this environment")

    with pytest.raises(ValidationError):
        store.get(_SPACE_B, "secret.bin")
    with pytest.raises(ValidationError):
        store.insert(_SPACE_B, "overwrite.bin", BytesIO(b"cross-scope"))
    with pytest.raises(ValidationError):
        store.object_id(_SPACE_B, "secret.bin")


def test_local_fs_store_rejects_symlinked_version_directory(tmp_path) -> None:
    store = LocalFSStore(root=str(tmp_path))
    external = tmp_path / "external_target"
    external.mkdir()
    version_dir = tmp_path / scope_path_parts(_SPACE_A)[0]
    try:
        os.symlink(external, version_dir, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not permitted in this environment")

    with pytest.raises(ValidationError):
        store.insert(_SPACE_A, "escape.bin", BytesIO(b"data"))


def test_local_fs_store_rejects_symlink_leaf_and_toctou_swap(tmp_path) -> None:
    store = LocalFSStore(root=str(tmp_path))
    store.insert(_SPACE_A, "secret.bin", BytesIO(b"tenant-a"))
    store.insert(_SPACE_B, "placeholder.bin", BytesIO(b"b"))

    dir_a = tmp_path.joinpath(*scope_path_parts(_SPACE_A))
    dir_b = tmp_path.joinpath(*scope_path_parts(_SPACE_B))
    link_leaf = dir_b / "stolen.bin"
    try:
        os.symlink(dir_a / "secret.bin", link_leaf)
    except OSError:
        pytest.skip("symlinks are not permitted in this environment")

    with pytest.raises(ValidationError):
        store.get(_SPACE_B, "stolen.bin")
    with pytest.raises(ValidationError):
        store.stat(_SPACE_B, "stolen.bin")
    with pytest.raises(ValidationError):
        store.update(_SPACE_B, "stolen.bin", BytesIO(b"overwrite"))

    supports_nofollow = (
        os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
        and hasattr(os, "O_NOFOLLOW")
    )
    if supports_nofollow:
        # 模拟校验通过后、真正打开目录前发生目录替换（TOCTOU）
        real_resolve_target = getattr(LocalFSStore, "_resolve_target")

        def _swap_after_validate(self_store, scope, ref, *, require_leaf=False):
            result = real_resolve_target(self_store, scope, ref, require_leaf=require_leaf)
            if scope == _SPACE_B and dir_b.exists() and not dir_b.is_symlink():
                for child in list(dir_b.iterdir()):
                    child.unlink()
                dir_b.rmdir()
                os.symlink(dir_a, dir_b, target_is_directory=True)
            return result

        with patch.object(LocalFSStore, "_resolve_target", _swap_after_validate):
            with pytest.raises(ValidationError):
                store.get(_SPACE_B, "secret.bin")


def test_local_fs_object_id_uses_single_root_snapshot_on_late_binding_switch(tmp_path) -> None:
    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    roots = iter([str(root_a), str(root_b)])

    class _SwitchingConfig:
        def fetch(self, key: str) -> str | None:
            if key == "fs_store.root":
                return next(roots, str(root_b))
            return None

    store = LocalFSStore(root=str(root_a), config_source=_SwitchingConfig())
    obj_id = store.object_id(_SPACE_A, "nested/../sample.bin")
    assert obj_id == "sample.bin"
    assert not obj_id.startswith("..")


def test_local_fs_rejects_root_replaced_by_symlink_after_resolve(tmp_path) -> None:
    if not (
        os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
        and hasattr(os, "O_NOFOLLOW")
    ):
        pytest.skip("POSIX dir_fd + O_NOFOLLOW required")

    real_root = tmp_path / "real_root"
    other_root = tmp_path / "other_root"
    other_root.mkdir()
    store = LocalFSStore(root=str(real_root))
    real_resolve_target = getattr(LocalFSStore, "_resolve_target")

    def _swap_root_after_validate(self_store, scope, ref, *, require_leaf=False):
        result = real_resolve_target(self_store, scope, ref, require_leaf=require_leaf)
        if real_root.exists() and not real_root.is_symlink():
            real_root.rmdir()
            os.symlink(other_root, real_root, target_is_directory=True)
        return result

    with patch.object(LocalFSStore, "_resolve_target", _swap_root_after_validate):
        with pytest.raises(ValidationError):
            store.insert(_SPACE_A, "escape.bin", BytesIO(b"data"))
