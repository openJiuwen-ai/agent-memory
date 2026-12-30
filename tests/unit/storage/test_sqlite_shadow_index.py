"""SQLite 影子索引（``SqliteDocumentShadowIndex``）——静态派生与降级模式 CRUD/召回。

影子索引是文档模式的机器真源：memory_unit（全量）+ memory_fts（FTS5 倒排）+ memory_vec
（vec0 向量，仅完整模式），三表同库靠隐式 rowid 关联。基础用例走降级模式
（embedder=None）；候选截断用例另以可选的真实 sqlite-vec 和离线 hashing 验证向量路径。
失效方向：

- ``get_units`` 缺失 id 省略（与 KV ``mget`` 抛 NotFoundError 刻意不同）：召回物化侧
  命中的 unit_id 中途被删应静默跳过，而非整批失败。
- update 的「空兜底守卫」：coords 是 TRANSIENT 键（dumps 剥除），read-modify-write 的
  unit 读回后 project 落 default；不守卫会重写归属、下次按 project 隔离召回丢失。
- 系统谓词（lifecycle/t_valid/t_invalid/t_event）编译下推：OR 组含无约束 child 须整体
  放弃（恒真不可下推），点读后复核兜底。
"""

from __future__ import annotations

# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
import hashlib
import ntpath
import os
import posixpath
import sqlite3
import struct
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jiuwen_memory.common.embedder.embedder_impl.hashing_embedder import HashingEmbedder
from jiuwen_memory.common.errors import (
    ConflictError,
    NotFoundError,
    UnsupportedStorageCapabilityError,
    ValidationError,
)
from jiuwen_memory.common.tokenizer.tokenizer_impl.whitespace_tokenizer import (
    WhitespaceTokenizer,
)
from jiuwen_memory.common.type_def import (
    COORDS_KEY,
    MD_FILENAME_KEY,
    MEMORY_CLASS_KEY,
    T_EVENT_UNKNOWN,
    T_INVALID_OPEN,
    FilterClause,
    FilterGroup,
    FilterLogic,
    FilterOp,
    MemoryUnit,
    Scope,
    Segment,
    Temporal,
)
from jiuwen_memory.common.type_def.filter import and_merge
from jiuwen_memory.config.context import AssemblyContext, ComponentConfig
from jiuwen_memory.storage.shadow import DocumentShadowIndex, ShadowIndexProducer
from jiuwen_memory.storage.shadow_impl import sqlite_shadow_index
from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import (
    SqliteDocumentShadowIndex,
    _build_schema,
    _compile_clause,
    _compile_system_filters,
    _epoch_ms,
    _lifecycle_of,
    _t_event_of,
    _t_invalid_of,
    _t_valid_of,
    _vec_to_blob,
)
from jiuwen_memory.storage.types import ScoredID, TextQuery, VectorQuery

# 这几个是 ``SqliteDocumentShadowIndex`` 的 @staticmethod（非模块级函数），
# 以别名暴露，测试体调用保持简洁（与上方模块级纯函数区分开）。
_content_of = SqliteDocumentShadowIndex._content_of
_content_hash = SqliteDocumentShadowIndex._content_hash
_project_of = SqliteDocumentShadowIndex._project_of
_has_project_predicate = SqliteDocumentShadowIndex._has_project_predicate
_category_of = SqliteDocumentShadowIndex._category_of
_md_filename_of = SqliteDocumentShadowIndex._md_filename_of
_scope_of = SqliteDocumentShadowIndex._scope_of

pytestmark = pytest.mark.unit

SCOPE = Scope(org="acme", user="u1")


def _store(tmp_path, tokenizer=None) -> SqliteDocumentShadowIndex:
    return SqliteDocumentShadowIndex(
        db_path=str(tmp_path / "shadow.db"),
        tokenizer=tokenizer or WhitespaceTokenizer(),
    )


def _unit(uid: str, content: str, metadata: dict | None = None) -> MemoryUnit:
    return MemoryUnit(
        id=uid,
        scope=SCOPE,
        segments=[Segment(content=content)],
        system_metadata=dict(metadata or {}),
    )


def test_empty_vector_table_does_not_block_embedding_change(tmp_path):
    from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import _has_indexed_vectors

    pytest.importorskip("sqlite_vec")
    tokenizer = WhitespaceTokenizer()
    path = tmp_path / "shadow.db"
    with closing(SqliteDocumentShadowIndex(
        str(path), tokenizer=tokenizer, embedder=HashingEmbedder(tokenizer, dim=8),
    )) as index:
        index.insert_units(SCOPE, [_unit("a", "first")])
        assert _has_indexed_vectors(path)
        index.delete_units(SCOPE, ["a"])
        assert not _has_indexed_vectors(path)


def test_legacy_hashing_upgrade_checks_stored_vectors(tmp_path):
    pytest.importorskip("sqlite_vec")
    tokenizer = WhitespaceTokenizer()
    encoder = HashingEmbedder(tokenizer, dim=8)
    path = str(tmp_path / "shadow.db")
    query = VectorQuery(vector=encoder.embed(["first"])[0], top_k=1)

    def client(space, embedder, legacy=None):
        return closing(SqliteDocumentShadowIndex(
            path, tokenizer=tokenizer, embedder=embedder,
            embedding_space=space, legacy_hashing_space=legacy,
        ))

    with client("old", encoder) as old:
        old.insert_units(SCOPE, [_unit("a", "first")])

    class DifferentTokenizer(WhitespaceTokenizer):
        def tokenize(self, text):
            return []

    incompatible = HashingEmbedder(DifferentTokenizer(), dim=8)
    with client("wrong", incompatible, "old") as wrong:
        assert wrong.search_vector(SCOPE, query) == []
        assert wrong.get_units(SCOPE, ["a"])[0].id == "a"
        with pytest.raises(ValidationError, match="legacy Hashing"):
            wrong.insert_units(SCOPE, [_unit("b", "second")])
        with pytest.raises(ValidationError, match="legacy Hashing"):
            wrong.update_units(SCOPE, [_unit("a", "changed")])
        wrong.update_units(SCOPE, [_unit("a", "first", {"label": "updated"})])
        hits = wrong.search_fulltext(SCOPE, TextQuery(text="first"))
        assert [hit.id for hit in hits] == ["a"]
    with client("new", encoder, "old") as upgraded:
        original, = upgraded.get_units(SCOPE, ["a", "b"])
        assert original.segments[0].content == "first"
        assert original.system_metadata["label"] == "updated"
        assert [hit.id for hit in upgraded.search_vector(SCOPE, query)] == ["a"]
        upgraded.insert_units(SCOPE, [_unit("b", "second")])
        upgraded.update_units(SCOPE, [_unit("a", "changed")])
        both = VectorQuery(vector=encoder.embed(["changed"])[0], top_k=2)
        assert {hit.id for hit in upgraded.search_vector(SCOPE, both)} == {"a", "b"}
    with client("old", encoder) as stale:
        assert stale.search_vector(SCOPE, query) == []


def test_legacy_hashing_upgrade_retries_after_writer_unlocks(tmp_path, monkeypatch):
    pytest.importorskip("sqlite_vec")
    path = str(tmp_path / "shadow.db")
    tokenizer = WhitespaceTokenizer()
    encoder = HashingEmbedder(tokenizer, dim=8)
    with closing(SqliteDocumentShadowIndex(
        path, tokenizer=tokenizer, embedder=encoder, embedding_space="old",
    )) as old:
        old.insert_units(SCOPE, [_unit("a", "first")])

    with closing(sqlite3.connect(path)) as writer, closing(SqliteDocumentShadowIndex(
        path, tokenizer=tokenizer, embedder=encoder,
        embedding_space="new", legacy_hashing_space="old",
    )) as index:
        upgrade = index._upgrade_hashing_space

        def contend(conn):
            conn.execute("PRAGMA busy_timeout=0")
            writer.execute("BEGIN IMMEDIATE")
            upgrade(conn)

        with monkeypatch.context() as patch:
            patch.setattr(index, "_upgrade_hashing_space", contend)
            with pytest.raises(sqlite3.OperationalError) as error:
                index.insert_units(SCOPE, [_unit("b", "second")])
            assert error.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
        writer.rollback()
        index.insert_units(SCOPE, [_unit("b", "second")])
        query = VectorQuery(vector=encoder.embed(["first"])[0], top_k=2)
        assert {hit.id for hit in index.search_vector(SCOPE, query)} == {"a", "b"}


def test_populated_index_without_space_requires_verification(tmp_path):
    pytest.importorskip("sqlite_vec")
    path = str(tmp_path / "shadow.db")
    tokenizer = WhitespaceTokenizer()
    encoder = HashingEmbedder(tokenizer, dim=8)
    with closing(SqliteDocumentShadowIndex(path, tokenizer=tokenizer, embedder=encoder)) as old:
        old.insert_units(SCOPE, [_unit("old", "old fact")])
    with closing(SqliteDocumentShadowIndex(
        path, tokenizer=tokenizer, embedder=encoder, embedding_space="unconfirmed",
    )) as index:
        query = VectorQuery(vector=encoder.embed(["old fact"])[0], top_k=1)
        assert index.search_vector(SCOPE, query) == []
        with pytest.raises(ValidationError, match="embedding space"):
            index.insert_units(SCOPE, [_unit("new", "new fact")])
        assert [unit.id for unit in index.get_units(SCOPE, ["old", "new"])] == ["old"]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT space FROM memory_vec_space").fetchall() == []


def test_live_clients_check_embedding_space_on_each_write(tmp_path):
    pytest.importorskip("sqlite_vec")
    tokenizer = WhitespaceTokenizer()
    embedder = HashingEmbedder(tokenizer, dim=8)
    query = VectorQuery(vector=embedder.embed(["first"])[0], top_k=1)

    def client(space):
        return closing(SqliteDocumentShadowIndex(
            str(tmp_path / "shadow.db"), tokenizer=tokenizer, embedder=embedder,
            embedding_space=space,
        ))

    with client("first") as first, client("second") as second:
        assert second.search_vector(SCOPE, query) == []
        first.insert_units(SCOPE, [_unit("a", "first")])
        assert second.search_vector(SCOPE, query) == []
        with pytest.raises(ValidationError, match="embedding space"):
            second.update_units(SCOPE, [_unit("a", "replacement")])
        assert [hit.id for hit in first.search_vector(SCOPE, query)] == ["a"]
        first.delete_units(SCOPE, ["a"])
        second.insert_units(SCOPE, [_unit("b", "second")])
        with pytest.raises(ValidationError, match="embedding space"):
            first.insert_units(SCOPE, [_unit("c", "first again")])


def _unit_scope(uid: str, content: str, scope: Scope, metadata: dict | None = None) -> MemoryUnit:
    """指定 scope 的 unit（scope 原生隔离用例用，与固定 SCOPE 的 ``_unit`` 区分）。"""
    return MemoryUnit(
        id=uid,
        scope=scope,
        segments=[Segment(content=content)],
        system_metadata=dict(metadata or {}),
    )


def _unit_with_md(uid: str, content: str, scope: Scope, md_filename: str) -> MemoryUnit:
    """带 ``md_filename`` 回填的 unit（list_units_by_md 用例用）。"""
    return _unit_scope(uid, content, scope, {MD_FILENAME_KEY: md_filename})


# -- 静态派生 ---------------------------------------------------------------- #


def test_content_of_reads_first_segment() -> None:
    assert _content_of(_unit("u1", "hello")) == "hello"
    assert _content_of(MemoryUnit(id="empty", scope=SCOPE, segments=[])) == ""


def test_content_hash_is_sha256_of_raw_content() -> None:
    assert _content_hash("hello") == hashlib.sha256(b"hello").hexdigest()
    assert _content_hash("hello") != _content_hash("hello ")


def test_project_of_reads_scalar_or_coords() -> None:
    # agent 场景：project 作标量直传 system_metadata（coords dict 会被标量校验拒）
    assert _project_of(_unit("u1", "x", {"project": "p1"})) == "p1"
    assert _project_of(_unit("u1", "x", {"project": ""})) == ""
    # router 场景：coords.project（_route 回写）
    assert _project_of(_unit("u1", "x", {COORDS_KEY: {"project": "p1"}})) == "p1"
    assert _project_of(_unit("u1", "x", {})) == ""  # 空串兜底（跨项目可见）
    # scalar 优先于 coords（两者并有时标量胜出）
    assert _project_of(_unit("u1", "x", {"project": "s", COORDS_KEY: {"project": "c"}})) == "s"


def test_category_of_reads_memory_class_or_defaults() -> None:
    assert (
        _category_of(_unit("u1", "x", {MEMORY_CLASS_KEY: "long_term_memory"})) == "long_term_memory"
    )
    assert _category_of(_unit("u1", "x", {})) == "long_term_memory"


def test_md_filename_of_reads_backfilled_path() -> None:
    unit = _unit("u1", "x", {MD_FILENAME_KEY: "memory/p1/MEMORY.md"})
    assert _md_filename_of(unit) == "memory/p1/MEMORY.md"
    assert _md_filename_of(_unit("u1", "x", {})) == ""


# -- 时间/生命周期投影 ------------------------------------------------------- #


def test_epoch_ms_converts_datetime_and_none() -> None:
    dt = datetime(2026, 9, 1, tzinfo=UTC)
    assert _epoch_ms(dt) == int(dt.timestamp() * 1000)
    assert _epoch_ms(None) is None


def test_temporal_projection_uses_sentinels_for_open_ends() -> None:
    dt = datetime(2026, 9, 1, tzinfo=UTC)
    unit = MemoryUnit(id="u1", scope=SCOPE, temporal=Temporal(t_valid=dt))
    assert _t_valid_of(unit) == int(dt.timestamp() * 1000)
    assert _t_invalid_of(unit) == T_INVALID_OPEN  # t_invalid=None → 开放哨兵
    assert _t_event_of(unit) == T_EVENT_UNKNOWN  # t_event=None → 未知哨兵
    assert _lifecycle_of(unit) == "active"


# -- 系统谓词编译 ------------------------------------------------------------ #


def test_compile_clause_covers_all_operators() -> None:
    assert _compile_clause("lifecycle", FilterOp.EQ, "active") == ("lifecycle = ?", ["active"])
    assert _compile_clause("lifecycle", FilterOp.NE, "active") == ("lifecycle != ?", ["active"])
    assert _compile_clause("t_event", FilterOp.IN, [1, 2]) == ("t_event IN (?,?)", [1, 2])
    assert _compile_clause("t_event", FilterOp.NOT_IN, [1]) == ("t_event NOT IN (?)", [1])
    assert _compile_clause("t_valid", FilterOp.GT, 5) == ("t_valid > ?", [5])
    assert _compile_clause("t_valid", FilterOp.GTE, 5) == ("t_valid >= ?", [5])
    assert _compile_clause("t_valid", FilterOp.LT, 5) == ("t_valid < ?", [5])
    assert _compile_clause("t_valid", FilterOp.LTE, 5) == ("t_valid <= ?", [5])
    # CONTAINS 对系统字段无意义 → 不可编译
    assert _compile_clause("lifecycle", FilterOp.CONTAINS, "x") == (None, [])


def test_compile_system_filters_compiles_project_field() -> None:
    """project 是系统字段，经编译路径下推（保留 AND/OR，替代 _projects_from_filters 平铺）。"""
    clause = FilterClause("system_metadata.project", FilterOp.EQ, "p1")
    sql, params = _compile_system_filters(clause)
    assert sql == "project = ?"
    assert params == ["p1"]
    # IN ["", value] 仍是一条 SQL 同时搜当前 project + 默认 project（跨项目可见）
    sql_in, params_in = _compile_system_filters(
        FilterClause("system_metadata.project", FilterOp.IN, ["", "p1"])
    )
    assert sql_in == "project IN (?,?)"
    assert params_in == ["", "p1"]


def test_compile_system_filters_drops_non_system_fields() -> None:
    """非系统字段（如 user_metadata 键）叶子返回无约束，由点读后复核兜底。"""
    sql, params = _compile_system_filters(FilterClause("user_metadata.x", FilterOp.EQ, "v"))
    assert sql is None
    assert params == []


def test_compile_clause_empty_in_list_compiles_to_constant_predicate() -> None:
    """IN [] 恒假 / NOT IN [] 恒真：空集合不得编译成 ``IN ()``（SQLite 语法错误）。"""
    assert _compile_clause("project", FilterOp.IN, []) == ("1 = 0", [])
    assert _compile_clause("project", FilterOp.NOT_IN, []) == ("1", [])
    # 非空集合行为不变
    assert _compile_clause("project", FilterOp.IN, ["p1"]) == ("project IN (?)", ["p1"])


def test_compile_system_filters_user_injected_empty_in_is_reachable_and_safe() -> None:
    """system_metadata.project 注入空 IN 编译为恒假（1 = 0），AND 组合语义不变。"""
    clause = FilterClause("system_metadata.project", FilterOp.IN, [])
    sql, params = _compile_system_filters(clause)
    assert sql == "1 = 0"
    assert params == []
    # AND 组中空 IN 与其他系统谓词组合：恒假分支正常参与编译
    group = FilterGroup(
        FilterLogic.AND,
        [
            FilterClause("lifecycle", FilterOp.EQ, "active"),
            FilterClause("system_metadata.project", FilterOp.IN, []),
        ],
    )
    sql_group, params_group = _compile_system_filters(group)
    assert sql_group == "(lifecycle = ?) AND (1 = 0)"
    assert params_group == ["active"]


def test_compile_system_filters_and_skips_unconstrained_children() -> None:
    group = FilterGroup(
        FilterLogic.AND,
        [
            FilterClause("lifecycle", FilterOp.EQ, "active"),
            FilterClause("system_metadata.project", FilterOp.EQ, "p1"),  # 现为系统字段，被编译
            FilterClause("t_event", FilterOp.GT, 0),
            FilterClause("user_metadata.x", FilterOp.EQ, "v"),  # 非系统字段，无约束
        ],
    )
    sql, params = _compile_system_filters(group)
    assert sql == "(lifecycle = ?) AND (project = ?) AND (t_event > ?)"
    assert params == ["active", "p1", 0]


def test_compile_system_filters_or_with_unconstrained_child_is_abandoned() -> None:
    """OR 组含无约束 child → 整体恒真，不可下推（放弃整组）。project 现为系统字段不再触发。"""
    # project + lifecycle 均为系统字段 → OR 组正常编译（不再被放弃）
    group = FilterGroup(
        FilterLogic.OR,
        [
            FilterClause("lifecycle", FilterOp.EQ, "active"),
            FilterClause("system_metadata.project", FilterOp.EQ, "p1"),
        ],
    )
    sql, params = _compile_system_filters(group)
    assert sql == "(lifecycle = ?) OR (project = ?)"
    assert params == ["active", "p1"]
    # 含真正无约束 child（user_metadata）→ 仍整体放弃
    group_abandon = FilterGroup(
        FilterLogic.OR,
        [
            FilterClause("lifecycle", FilterOp.EQ, "active"),
            FilterClause("user_metadata.x", FilterOp.EQ, "v"),  # 无约束
        ],
    )
    assert _compile_system_filters(group_abandon) == (None, [])


# -- 建表 DDL 与向量编码 ----------------------------------------------------- #


def test_vector_probe_distinguishes_missing_directories_from_file_parent(tmp_path, monkeypatch):
    root = tmp_path / "memory"
    db = root / ".shadow" / "shadow.db"
    config = ComponentConfig({"db_path": str(db)}, AssemblyContext(), "sqlite", "default")
    probe = ShadowIndexProducer.inspect_config("sqlite", "vector_index_probe", config)
    original_stat = Path.stat

    def windows_stat(path, *, follow_symlinks=True):
        # Windows reports ERROR_PATH_NOT_FOUND for both cases below.
        if root in path.parents:
            raise FileNotFoundError(path)
        return original_stat(path, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", windows_stat)
    assert probe() is False
    assert not root.exists()
    root.touch()
    assert probe() is None


def test_build_schema_skips_vec_table_in_degraded_mode() -> None:
    ddl = _build_schema(None)
    assert "memory_unit" in ddl
    assert "memory_fts" in ddl
    assert "memory_vec" not in ddl


def test_build_schema_includes_vec_table_in_full_mode() -> None:
    ddl = _build_schema(64)
    assert "memory_vec" in ddl
    assert "float[64]" in ddl


def test_vec_to_blob_is_little_endian_float32() -> None:
    vec = [1.0, -2.5, 3.0]
    assert _vec_to_blob(vec) == struct.pack("<3f", 1.0, -2.5, 3.0)


# -- project 谓词走编译路径保留 AND/OR ----------------------------------------- #


def test_project_predicate_compiled_preserves_and_semantics() -> None:
    """系统收窄 project AND 用户冲突值 project → AND 在 SQL 层正确还原（不再降级 OR）。

    回归 P1：旧 ``_projects_from_filters`` 把两谓词值平铺成 ``{p1, p2}`` 丢 AND，
    导致冲突值时 p2 越权泄露。改走 ``_compile_system_filters`` 后保留 AND → 空集正确。
    """
    # 系统 narrow：project IN ["", "p1"]（space_predicates 口径）
    sys_clause = FilterClause("system_metadata.project", FilterOp.IN, ["", "p1"])
    # 用户过滤：project == "p2"（与系统冲突）
    user_clause = FilterClause("system_metadata.project", FilterOp.EQ, "p2")
    combined = and_merge(user_clause, [sys_clause])

    sql, params = _compile_system_filters(combined)
    # AND 编译：两个 project 谓词都保留，逻辑 AND（非 OR 并集）
    assert "project IN (?,?)" in sql
    assert "project = ?" in sql
    assert " AND " in sql
    assert " OR " not in sql
    assert params == ["", "p1", "p2"]  # sys 先（IN ['','p1']）、user 后（EQ 'p2'），and_merge 顺序


def test_project_predicate_compiled_preserves_or_semantics() -> None:
    """用户 OR(p1, p2) → SQL 保留 OR（不被合并成 IN 并集）。"""
    group = FilterGroup(
        FilterLogic.OR,
        [
            FilterClause("system_metadata.project", FilterOp.EQ, "p1"),
            FilterClause("system_metadata.project", FilterOp.EQ, "p2"),
        ],
    )
    sql, params = _compile_system_filters(group)
    assert sql == "(project = ?) OR (project = ?)"
    assert params == ["p1", "p2"]


def test_has_project_predicate_detects_presence() -> None:
    proj_clause = FilterClause("system_metadata.project", FilterOp.EQ, "p1")
    assert _has_project_predicate(proj_clause) is True
    assert _has_project_predicate(None) is False
    assert _has_project_predicate(FilterClause("user_metadata.x", FilterOp.EQ, "v")) is False


def test_search_fulltext_no_project_predicate_defaults_to_empty_string(tmp_path) -> None:
    """无 project 谓词 → 兜底 project=''（只召回跨项目可见空串行，不放宽成全库）。"""
    store = _store(tmp_path)
    # 空串 project（跨项目可见）+ 具体 project 各一条
    store.insert_units(SCOPE, [_unit("u-empty", "alpha", {MEMORY_CLASS_KEY: "daily_memory"})])
    p1_meta = {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": "p1"}}
    store.insert_units(SCOPE, [_unit("u-p1", "alpha", p1_meta)])
    # 无 project 谓词召回
    hits = store.search_fulltext(SCOPE, TextQuery(text="alpha", top_k=10))
    hit_ids = [h.id for h in hits]
    assert "u-empty" in hit_ids  # 空串行命中
    assert "u-p1" not in hit_ids  # 具体 project 行不命中（兜底未放宽）


def test_search_fulltext_project_and_conflict_values_yields_empty(tmp_path) -> None:
    """系统 p1 AND 用户 p2（冲突）→ 召回空集（AND 语义正确，P1 修复回归）。"""
    store = _store(tmp_path)
    p1_meta = {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": "p1"}}
    p2_meta = {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": "p2"}}
    store.insert_units(SCOPE, [_unit("u-p1", "alpha", p1_meta)])
    store.insert_units(SCOPE, [_unit("u-p2", "alpha", p2_meta)])

    sys_clause = FilterClause("system_metadata.project", FilterOp.IN, ["", "p1"])
    user_clause = FilterClause("system_metadata.project", FilterOp.EQ, "p2")
    combined = and_merge(user_clause, [sys_clause])
    hits = store.search_fulltext(SCOPE, TextQuery(text="alpha", top_k=10, filters=combined))
    assert hits == []  # AND(p1, p2) 空集，p2 不泄露


# -- 降级模式 CRUD 往返 ------------------------------------------------------ #


def test_insert_and_get_roundtrip(tmp_path) -> None:
    store = _store(tmp_path)
    unit = _unit(
        "u1", "hello world", {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": "p1"}}
    )

    store.insert_units(SCOPE, [unit])

    got = store.get_units(SCOPE, ["u1"])
    assert [u.id for u in got] == ["u1"]
    assert got[0].segments[0].content == "hello world"


def test_get_units_omits_missing_ids_and_preserves_order(tmp_path) -> None:
    store = _store(tmp_path)
    store.insert_units(SCOPE, [_unit("u1", "a"), _unit("u2", "b")])

    got = store.get_units(SCOPE, ["u2", "missing", "u1"])
    assert [u.id for u in got] == ["u2", "u1"]


def test_insert_duplicate_id_conflicts(tmp_path) -> None:
    store = _store(tmp_path)
    store.insert_units(SCOPE, [_unit("u1", "a")])
    with pytest.raises(ConflictError):
        store.insert_units(SCOPE, [_unit("u1", "b")])


def test_consolidation_target_lock_is_shared_by_sqlite_connections(tmp_path):
    with closing(_store(tmp_path)) as first, closing(_store(tmp_path)) as second:
        with first.consolidation_guard(SCOPE, "team"), second.consolidation_guard(SCOPE, "project"):
            with pytest.raises(ConflictError, match="Memory consolidation writer already exists"):
                second.consolidation_guard(SCOPE, "team")
        with second.consolidation_guard(SCOPE, "team"):
            assert second.consolidation_cluster_revision(SCOPE, "team") == 0


def test_existing_profile_index_tracks_edit_before_first_summary_after_restart(tmp_path):
    store = _store(tmp_path)
    unit = _unit("u1", "old content")
    store.insert_units(SCOPE, [unit])
    consumed = store.profile_input_high_watermark(SCOPE)
    # Recreate the previous schema, which only recorded inserts and deletes.
    store.close()
    with closing(sqlite3.connect(tmp_path / "shadow.db")) as connection:
        connection.execute("DROP TRIGGER profile_input_update")
        connection.commit()

    store = _store(tmp_path)
    try:
        unit.segments[0].content = "corrected content"
        store.update_units(SCOPE, [unit])
        upper = store.profile_input_high_watermark(SCOPE)
        assert upper > consumed
        page = store.profile_input_page(SCOPE, consumed, upper, 8)
        assert [(seq, uid) for seq, uid, _ in page] == [(upper, "u1")]
        unit.system_metadata["collective_parent_project"] = "parent-project"
        store.update_units(SCOPE, [unit])
        after_move = store.profile_input_high_watermark(SCOPE)
        assert after_move > upper
        page = store.profile_input_page(SCOPE, upper, after_move, 8)
        assert [(seq, uid) for seq, uid, _ in page] == [(after_move, "u1")]
    finally:
        store.close()


def test_profile_revisits_start_and_end_without_an_edit_after_restart(tmp_path, monkeypatch):
    class Clock(datetime):
        current = datetime(2026, 12, 7, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    monkeypatch.setattr(sqlite_shadow_index, "datetime", Clock)
    unit = _unit("future", "喜欢吃苹果")
    unit.temporal.t_valid = datetime(2026, 12, 8, tzinfo=UTC)
    unit.temporal.t_invalid = datetime(2026, 12, 9, tzinfo=UTC)

    with closing(_store(tmp_path)) as store:
        store.insert_units(SCOPE, [unit])
        inserted = store.profile_input_high_watermark(SCOPE)

    with closing(_store(tmp_path)) as store:
        Clock.current = datetime(2026, 12, 8, 0, 0, 1, tzinfo=UTC)
        activated = store.profile_input_high_watermark(SCOPE)
        assert activated > inserted
        assert [uid for _, uid, _ in store.profile_input_page(SCOPE, inserted, activated, 8)] == [
            "future",
        ]
        assert store.profile_input_high_watermark(SCOPE) == activated

        Clock.current = datetime(2026, 12, 9, 0, 0, 1, tzinfo=UTC)
        expired = store.profile_input_high_watermark(SCOPE)
        assert expired > activated
        assert [uid for _, uid, _ in store.profile_input_page(SCOPE, activated, expired, 8)] == [
            "future",
        ]


def test_update_overwrites_content_and_preserves_project_guard(tmp_path) -> None:
    """coords 是 TRANSIENT 键（dumps 剥除），read-modify-write 后 project 落 default；
    空兜底守卫须保留旧 project，否则按 project 隔离召回丢失。
    """
    store = _store(tmp_path)
    store.insert_units(
        SCOPE,
        [
            _unit(
                "u1",
                "hello world",
                {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": "p1"}},
            )
        ],
    )
    # 读回（无 coords），改 content，再 update
    (read_back,) = store.get_units(SCOPE, ["u1"])
    read_back.segments[0].content = "updated content"
    read_back.system_metadata = dict(read_back.system_metadata)  # 已无 coords

    store.update_units(SCOPE, [read_back])

    assert store.get_units(SCOPE, ["u1"])[0].segments[0].content == "updated content"
    # project 仍为 p1（非 default）：按 project 过滤召回应命中
    hits = store.search_fulltext(
        SCOPE,
        TextQuery(
            text="updated", filters=FilterClause("system_metadata.project", FilterOp.IN, ["p1"])
        ),
    )
    assert [h.id for h in hits] == ["u1"]


def test_update_missing_id_raises_not_found(tmp_path) -> None:
    store = _store(tmp_path)
    with pytest.raises(NotFoundError):
        store.update_units(SCOPE, [_unit("nope", "x")])


def test_update_state_only_keeps_content(tmp_path) -> None:
    """content 不变（只改状态字段）→ 只覆写 unit_json，不重建投影。"""
    from jiuwen_memory.common.type_def import LifecycleState

    store = _store(tmp_path)
    store.insert_units(SCOPE, [_unit("u1", "hello world")])
    (read_back,) = store.get_units(SCOPE, ["u1"])
    read_back.lifecycle = LifecycleState.SUPERSEDED  # content 不变

    store.update_units(SCOPE, [read_back])

    got = store.get_units(SCOPE, ["u1"])[0]
    assert got.lifecycle is LifecycleState.SUPERSEDED
    assert got.segments[0].content == "hello world"


def test_update_preserves_md_filename_in_unit_json_when_new_unit_lacks_it(tmp_path) -> None:
    """new unit 不带 MD_FILENAME_KEY 时，空兜底守卫须把旧值回填进 unit.system_metadata，
    使 dumps(unit) 序列化的 unit_json 保键——否则 get_units 读回不带键，传染性丢失。

    复现 bug B：守卫只保护投影列局部变量、未回填 system_metadata。
    """
    store = _store(tmp_path)
    md = "memory/p1/MEMORY.md"
    store.insert_units(
        SCOPE,
        [_unit("u1", "hello world", {MD_FILENAME_KEY: md, MEMORY_CLASS_KEY: "long_term_memory"})],
    )
    # 构造 new unit：同 id、改 content，但**不带** MD_FILENAME_KEY（模拟 evolver dedup
    # 多源交集丢键 / 上游重建对象丢键）。
    new_unit = MemoryUnit(
        id="u1",
        scope=SCOPE,
        segments=[Segment(content="updated content")],
        system_metadata={MEMORY_CLASS_KEY: "long_term_memory"},  # 故意无 MD_FILENAME_KEY
    )
    store.update_units(SCOPE, [new_unit])

    # ① 投影列 md_filename 保留（守卫已兜进局部变量）
    by_md = store.list_units_by_md(SCOPE, md)
    assert {uid for uid, _ in by_md} == {"u1"}
    # ② unit_json 保键：get_units 读回的 unit 仍带 MD_FILENAME_KEY（阻断传染）
    (read_back,) = store.get_units(SCOPE, ["u1"])
    assert read_back.system_metadata[MD_FILENAME_KEY] == md


def test_update_md_filename_loss_is_not_contagious_across_rounds(tmp_path) -> None:
    """两轮 update 验证传染被阻断：首轮 new unit 不带键，第二轮用读回的 unit（作为 old）
    再改 content 调 update——修复前第二轮 old 已不带键（bug B 传染），修复后仍带键。
    """
    store = _store(tmp_path)
    md = "memory/p1/MEMORY.md"
    store.insert_units(
        SCOPE,
        [_unit("u1", "first", {MD_FILENAME_KEY: md, MEMORY_CLASS_KEY: "long_term_memory"})],
    )
    # 第一轮：new unit 不带 MD_FILENAME_KEY
    store.update_units(
        SCOPE,
        [
            MemoryUnit(
                id="u1",
                scope=SCOPE,
                segments=[Segment(content="second")],
                system_metadata={MEMORY_CLASS_KEY: "long_term_memory"},
            )
        ],
    )
    # 第二轮：读回第一轮结果（作为 old），改 content 再 update
    (round1,) = store.get_units(SCOPE, ["u1"])
    round1.segments[0].content = "third"
    round1.system_metadata = dict(round1.system_metadata)  # 模拟 read-modify-write
    store.update_units(SCOPE, [round1])

    (round2,) = store.get_units(SCOPE, ["u1"])
    assert round2.system_metadata[MD_FILENAME_KEY] == md
    assert round2.segments[0].content == "third"


def test_delete_is_idempotent(tmp_path) -> None:
    store = _store(tmp_path)
    store.insert_units(SCOPE, [_unit("u1", "a"), _unit("u2", "b")])

    store.delete_units(SCOPE, ["u1", "missing", "u1"])
    assert [u.id for u in store.get_units(SCOPE, ["u1", "u2"])] == ["u2"]


def test_list_units_and_list_by_md(tmp_path) -> None:
    store = _store(tmp_path)
    md = "memory/p1/MEMORY.md"
    store.insert_units(
        SCOPE,
        [
            _unit("u1", "hello", {MD_FILENAME_KEY: md}),
            _unit("u2", "world", {MD_FILENAME_KEY: md}),
            _unit("u3", "other", {MD_FILENAME_KEY: "memory/else.md"}),
        ],
    )

    assert [uid for uid, _ in store.list_units(SCOPE)] == ["u1", "u2", "u3"]
    by_md = store.list_units_by_md(SCOPE, md)
    assert {uid for uid, _ in by_md} == {"u1", "u2"}
    assert all(ch == _content_hash(c) for ch, c in zip((x[1] for x in by_md), ("hello", "world")))


# -- 召回（降级模式） -------------------------------------------------------- #


def test_search_fulltext_returns_ranked_hits(tmp_path) -> None:
    store = _store(tmp_path)
    store.insert_units(
        SCOPE,
        [
            _unit(
                "u1",
                "deploy cluster",
                {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": "p1"}},
            ),
            _unit(
                "u2",
                "cluster failure",
                {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": "p1"}},
            ),
            _unit("u3", "coffee preference", {MEMORY_CLASS_KEY: "user_profile"}),
        ],
    )

    hits = store.search_fulltext(
        SCOPE,
        TextQuery(
            text="cluster",
            top_k=10,
            filters=FilterClause("system_metadata.project", FilterOp.IN, ["p1"]),
        ),
    )

    assert {h.id for h in hits} == {"u1", "u2"}
    assert all(isinstance(h, ScoredID) for h in hits)


def test_search_fulltext_recalls_when_query_has_unseen_token(tmp_path) -> None:
    """OR 连接：查询含文档没有的词（疑问词/停用词）不应让整条查询落空。

    FTS5 空格分隔是隐式 AND——「张三 喜欢 什么 咖啡」里的「什么」不在任何文档
    时整条 0 命中。MATCH 串改 ``" OR "`` 连接后，任一词命中即进候选，多词同命中
    靠 bm25 排到前面（回归锁，防改回 AND）。
    """
    store = _store(tmp_path)
    store.insert_units(
        SCOPE,
        [
            _unit("u1", "张三喜欢喝拿铁咖啡"),
            _unit("u2", "李四的工位在B区3楼"),
        ],
    )

    # 查询分出「什么」，两篇文档都没有——OR 语义下仍应召回 u1。
    hits = store.search_fulltext(SCOPE, TextQuery(text="张三 喜欢 什么 咖啡", top_k=5))

    assert {h.id for h in hits} == {"u1"}


def test_search_fulltext_returns_empty_for_empty_tokens(tmp_path) -> None:
    store = _store(tmp_path)
    store.insert_units(SCOPE, [_unit("u1", "hello world")])
    assert store.search_fulltext(SCOPE, TextQuery(text="   ")) == []


def test_search_vector_is_empty_in_degraded_mode(tmp_path) -> None:
    store = _store(tmp_path)
    assert store.vec_enabled is False

    assert store.search_vector(SCOPE, VectorQuery(vector=[0.1])) == []


def test_health_and_close(tmp_path) -> None:
    store = _store(tmp_path)
    assert store.health() is None
    store.insert_units(SCOPE, [_unit("u1", "hello")])
    store.close()
    store.close()  # 幂等


# -- 契约默认值与降级可观测性 ------------------------------------------------ #


def test_document_shadow_index_defaults_for_minimal_implementation() -> None:
    """契约（shadow.py）默认安全关闭：不覆盖 ``vec_enabled`` 的实现默认 False（降级），
    调用方据此区分「能力不可用」与「零召回」——而非靠 ``search_vector`` 空结果反推。
    """

    class _MinimalShadow(DocumentShadowIndex):
        def insert_units(self, scope, units):
            pass

        def get_units(self, scope, unit_ids):
            pass

        def update_units(self, scope, units):
            pass

        def delete_units(self, scope, unit_ids):
            pass

        def list_units(self, scope):
            pass

        def list_units_by_md(self, scope, md_filename, *, lifecycle=None):
            pass

        def find_unit_ids_by_content_hash(self, scope, content_hash):
            pass

        def latest_scope_by_md(self, scope, md_filename):
            pass

        def search_fulltext(self, scope, query):
            pass

        def search_vector(self, scope, query):
            pass

        def health(self):
            pass

    from jiuwen_memory.storage.watchdog_impl.local_watchdog import LocalWatchdog

    shadow = _MinimalShadow()
    assert shadow.vec_enabled is False
    assert shadow.supports_unowned_blocks is False
    assert shadow.latest_project_by_md(SCOPE, "USER.md") == ""
    with pytest.raises(UnsupportedStorageCapabilityError):
        shadow.unowned_hashes_by_md(SCOPE, "USER.md")
    with pytest.raises(UnsupportedStorageCapabilityError):
        shadow.quarantine_empty_watchdog_units()
    with pytest.raises(UnsupportedStorageCapabilityError):
        shadow.update_unowned_hashes_by_md(SCOPE, "USER.md", add={"hash"}, remove=set())
    with pytest.raises(UnsupportedStorageCapabilityError):
        shadow.pending_watchdog_paths()
    with pytest.raises(UnsupportedStorageCapabilityError):
        shadow.set_pending_watchdog_paths(set())
    with pytest.raises(ValidationError, match="supports_unowned_blocks"):
        LocalWatchdog(shadow, ".", SCOPE)

    class _IncompleteShadow(_MinimalShadow):
        supports_unowned_blocks = True

    incomplete = _IncompleteShadow()
    with pytest.raises(NotImplementedError):
        incomplete.unowned_hashes_by_md(SCOPE, "USER.md")
    with pytest.raises(NotImplementedError):
        incomplete.quarantine_empty_watchdog_units()
    with pytest.raises(NotImplementedError):
        incomplete.pending_watchdog_paths()


def test_vec_load_failure_logs_warning(tmp_path, caplog, monkeypatch) -> None:
    """``sqlite_vec.load`` 失败须打 warning（可观测）——否则「插件缺失」被静默吞掉，
    向量召回缺一路无从定位（建议 7 修复回归锁）。
    """
    import logging

    class _FakeVecModule:
        @staticmethod
        def load(_conn) -> None:
            raise RuntimeError("vec0 extension unavailable")

    store = _store(tmp_path)
    # 伪造「embedder 非 None + sqlite_vec 可导入但 load 失败」→ 触发降级分支
    store._embedder = object()
    store._sqlite_vec = _FakeVecModule()

    # caplog 的 handler 只挂在 root 上；而 assemble 入口的 setup_logging 会把
    # agent_memory 的 propagate 置 False（common/log/base.py 刻意阻断向上传播）。
    # 同进程先跑过任一装配用例后，这里就经 root 捕获不到，断言随执行顺序变红。
    # 把 handler 直接挂到产生记录的 logger，使本用例与全局传播状态无关。
    module_logger = logging.getLogger(
        "agent_memory.storage.shadow_impl.sqlite_shadow_index"
    )
    module_logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.WARNING):
            store._ensure_conn()
    finally:
        module_logger.removeHandler(caplog.handler)
        store.close()

    assert store.vec_enabled is False
    assert any("sqlite_vec load failed" in r.message for r in caplog.records)


# -- scope 原生隔离 ---------------------------------------------------------- #


def test_scope_of_extracts_five_segments() -> None:
    """_scope_of 取 unit.scope 五段（org/space/user/agent/session）。"""
    s = Scope(org="o", space="sp", user="us", agent="ag", session="se")
    unit = MemoryUnit(id="u1", scope=s, segments=[Segment(content="x")])
    assert _scope_of(unit) == ("o", "sp", "us", "ag", "se")


def test_insert_writes_scope_columns(tmp_path) -> None:
    """insert 落 scope 五列（原生 SQL 查列值验证五段落库）。"""
    store = _store(tmp_path)
    s = Scope(org="o", space="sp", user="us", agent="ag", session="se")
    store.insert_units(s, [_unit_scope("u1", "hello", s)])
    row = (
        store._ensure_conn()
        .execute(
            'SELECT org, space, "user", agent, session FROM memory_unit WHERE unit_id=?',
            ("u1",),
        )
        .fetchone()
    )
    assert row == ("o", "sp", "us", "ag", "se")


def test_get_units_filters_by_scope(tmp_path) -> None:
    """scope A 插入，scope B 点查 → 空（scope 原生隔离，不跨 scope 返回）。"""
    store = _store(tmp_path)
    scope_a = Scope(org="o", user="a")
    scope_b = Scope(org="o", user="b")
    store.insert_units(scope_a, [_unit_scope("u1", "hello", scope_a)])
    # scope B 点查 scope A 的 unit_id → 空
    assert store.get_units(scope_b, ["u1"]) == []
    # scope A 自己点查 → 命中
    assert [u.id for u in store.get_units(scope_a, ["u1"])] == ["u1"]


def test_list_units_filters_by_scope(tmp_path) -> None:
    """scope A 插入，scope B list → 空（对齐 KV scan 按 scope 物理约束）。"""
    store = _store(tmp_path)
    scope_a = Scope(org="o", user="a")
    scope_b = Scope(org="o", user="b")
    store.insert_units(scope_a, [_unit_scope("u1", "hello", scope_a)])
    assert store.list_units(scope_b) == []
    assert [uid for uid, _ in store.list_units(scope_a)] == ["u1"]


def test_search_fulltext_filters_by_scope(tmp_path) -> None:
    """scope A 插入，scope B 召回 → 空（scope WHERE 与 sys_where 并列 AND）。"""
    store = _store(tmp_path)
    scope_a = Scope(org="o", user="a")
    scope_b = Scope(org="o", user="b")
    store.insert_units(scope_a, [_unit_scope("u1", "alpha", scope_a)])
    # scope B 召回 → 空
    assert store.search_fulltext(scope_b, TextQuery(text="alpha", top_k=10)) == []
    # scope A 召回 → 命中
    hits = store.search_fulltext(scope_a, TextQuery(text="alpha", top_k=10))
    assert [h.id for h in hits] == ["u1"]


def test_search_fulltext_relaxes_session(tmp_path) -> None:
    """召回放宽 session 等值——同一 user/agent 不同 session 的记忆跨 session 可召回。

    session 是 scope 五段里最细的会话级，记忆应跨 session 共享（同一 user/agent 在不同
    session 的记忆互通）。search_fulltext/search_vector 的 scope WHERE 不含 session 等值。
    注意：get_units/list_units 仍保留 session 等值（点查/列表不放宽），故跨 session 召回的
    unit 在 list 看不到、get 拉不到——召回侧有意放宽的已知边界。
    """
    store = _store(tmp_path)
    scope_s1 = Scope(org="o", user="u", agent="ag", session="s1")
    scope_s2 = Scope(org="o", user="u", agent="ag", session="s2")
    store.insert_units(scope_s1, [_unit_scope("u1", "alpha", scope_s1)])
    # s2 召回 → 仍命中 s1 写入的 unit（session 不参与等值过滤）
    hits = store.search_fulltext(scope_s2, TextQuery(text="alpha", top_k=10))
    assert [h.id for h in hits] == ["u1"]
    # 对照：get_units 仍按 session 等值 → s2 拉不到 s1 的 unit
    assert store.get_units(scope_s2, ["u1"]) == []


def test_recall_and_relaxed_materialize_follow_scope_dims_hierarchy(tmp_path) -> None:
    """仅非空 space 纯空间 Scope 放宽主体维，其余含主体维/空 space/strict_scope 严格隔离。"""
    tokenizer = WhitespaceTokenizer()
    embedder = HashingEmbedder(tokenizer=tokenizer, dim=16)
    store = SqliteDocumentShadowIndex(
        db_path=str(tmp_path / "shadow.db"),
        tokenizer=tokenizer,
        embedder=embedder,
    )
    project_scope = Scope(org="local", space="proj-a")
    user_scope = Scope(org="local", space="proj-a", user="swarm-1", agent="main", session="s1")
    other_agent = Scope(org="local", space="proj-a", user="swarm-1", agent="helper", session="s2")
    codex_scope = Scope(org="local", space="proj-a", agent="codex-1")
    other_space = Scope(org="local", space="proj-b", user="swarm-1", agent="main")
    other_org = Scope(org="other", space="proj-a", user="swarm-1", agent="main")
    try:
        store.insert_units(project_scope, [_unit_scope("task-u", "alpha beta", project_scope)])
        store.insert_units(user_scope, [_unit_scope("daily-u", "alpha beta", user_scope)])
        store.insert_units(other_agent, [_unit_scope("helper-u", "alpha beta", other_agent)])
        store.insert_units(codex_scope, [_unit_scope("codex-u", "alpha beta", codex_scope)])
        store.insert_units(other_space, [_unit_scope("other-space-u", "alpha beta", other_space)])
        store.insert_units(other_org, [_unit_scope("other-org-u", "alpha beta", other_org)])

        # 1. 纯空间 Scope(org, space)：命中同项目空间所有 user/agent，严格隔离其他 space/org
        ft_hits = store.search_fulltext(project_scope, TextQuery(text="alpha", top_k=10))
        assert {h.id for h in ft_hits} == {"task-u", "daily-u", "helper-u", "codex-u"}

        # 2. strict_scope=True：严格五维匹配（仅命中完全同 Scope 的 task-u）
        strict_ft = store.search_fulltext(
            project_scope, TextQuery(text="alpha", top_k=10), strict_scope=True
        )
        assert [h.id for h in strict_ft] == ["task-u"]

        if store.vec_enabled:
            vec = embedder.embed(["alpha beta"])[0]
            # KNN 路径：纯空间 Scope 命中全部同空间主体，隔离其他 space/org
            vec_hits = store.search_vector(project_scope, VectorQuery(vector=vec, top_k=10))
            assert {h.id for h in vec_hits} == {"task-u", "daily-u", "helper-u", "codex-u"}
            # 预过滤路径（带 category 谓词触发 prefilter SQL 分支）
            prefilter_hits = store.search_vector(
                project_scope,
                VectorQuery(
                    vector=vec,
                    top_k=10,
                    filters={"system_metadata.memory_class": {"eq": "long_term_memory"}},
                ),
            )
            assert {h.id for h in prefilter_hits} == {"task-u", "daily-u", "helper-u", "codex-u"}
            # strict_scope=True 在向量路径严格五维隔离
            strict_vec = store.search_vector(
                project_scope, VectorQuery(vector=vec, top_k=10), strict_scope=True
            )
            assert [h.id for h in strict_vec] == ["task-u"]
            # 携带主体维时维持四段严格等值（不越权跨主体）
            vec_exact_hits = store.search_vector(user_scope, VectorQuery(vector=vec, top_k=10))
            assert {h.id for h in vec_exact_hits} == {"daily-u"}

        # 3. 检索物化回读（relax_session=True）与召回同口径
        materialized = store.get_units(
            project_scope,
            ["task-u", "daily-u", "helper-u", "codex-u", "other-space-u", "other-org-u"],
            relax_session=True,
        )
        assert [u.id for u in materialized] == ["task-u", "daily-u", "helper-u", "codex-u"]

        # 4. 含空主体维“空洞”的 Scope（仅 user 或仅 agent）必须走严格四段等值，不得越权跨主体
        user_only = Scope(org="local", space="proj-a", user="swarm-1")
        assert store.search_fulltext(user_only, TextQuery(text="alpha", top_k=10)) == []
        agent_only = Scope(org="local", space="proj-a", agent="main")
        assert store.search_fulltext(agent_only, TextQuery(text="alpha", top_k=10)) == []

        # 5. 完整 user + agent：精确隔离同 user 下其他 agent
        exact_agent_hits = store.search_fulltext(user_scope, TextQuery(text="alpha", top_k=10))
        assert {h.id for h in exact_agent_hits} == {"daily-u"}

        # 6. 普通点查（relax_session=False）与 list_units 仍保持严格 5 维隔离
        assert [u.id for u in store.get_units(project_scope, ["task-u", "daily-u"])] == ["task-u"]
        assert [uid for uid, _ in store.list_units(project_scope)] == ["task-u"]
    finally:
        store.close()


def test_recall_scope_clause_reuses_scope_dims_and_keeps_hard_partitions() -> None:
    """_recall_scope_clause 仅对非空 space 纯空间放宽主体维，其余走四段或五段严格等值。"""
    # pylint: disable=protected-access
    from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import _recall_scope_clause

    # 空 space 严禁放宽主体维
    sql_empty, params_empty = _recall_scope_clause(Scope())
    assert sql_empty == ' AND "org"=? AND "space"=? AND "user"=? AND "agent"=?'
    assert params_empty == ["", "", "", ""]

    # 非空 space 且主体维全空：仅按硬分区维过滤
    sql_space, params_space = _recall_scope_clause(Scope(org="local", space="proj-a"))
    assert sql_space == ' AND "org"=? AND "space"=?'
    assert params_space == ["local", "proj-a"]

    # 携带任一主体维（含仅 user 或仅 agent 空洞）：严格四段等值
    sql_user, params_user = _recall_scope_clause(
        Scope(org="local", space="proj-a", user="alice", session="s1")
    )
    assert sql_user == ' AND "org"=? AND "space"=? AND "user"=? AND "agent"=?'
    assert params_user == ["local", "proj-a", "alice", ""]

    sql_agent, params_agent = _recall_scope_clause(
        Scope(org="local", space="", user="", agent="bot-1", session="s1")
    )
    assert sql_agent == ' AND "org"=? AND "space"=? AND "user"=? AND "agent"=?'
    assert params_agent == ["local", "", "", "bot-1"]

    # strict_scope=True：完整五维严格等值
    sql_strict, params_strict = _recall_scope_clause(
        Scope(org="local", space="proj-a", session="s1"), strict_scope=True
    )
    assert sql_strict == ' AND "org"=? AND "space"=? AND "user"=? AND "agent"=? AND "session"=?'
    assert params_strict == ["local", "proj-a", "", "", "s1"]


def test_shadow_dedup_strict_scope_prevents_other_principals_crowding_top_k(tmp_path) -> None:
    """P2 回归：ShadowDedup 在 Top-K 前严格五维隔离，不被其他主体相似记忆挤掉同 Scope 重复项。"""
    from jiuwen_memory.construction.dedup_impl.shadow_dedup import ShadowDedup
    from jiuwen_memory.storage.store_manager_impl.composite_store_manager import (
        CompositeStoreManager,
    )

    tokenizer = WhitespaceTokenizer()
    embedder = HashingEmbedder(tokenizer=tokenizer, dim=32)
    store = SqliteDocumentShadowIndex(
        db_path=str(tmp_path / "shadow.db"),
        tokenizer=tokenizer,
        embedder=embedder,
    )
    manager = CompositeStoreManager(shadow_index=store)
    project_scope = Scope(org="local", space="proj-a")
    try:
        # 21 条其他主体近邻干扰记忆（超过 KNN 4 倍过采样 5 * 4 = 20），验证向量路也走严格预过滤
        for idx in range(21):
            other_scope = Scope(org="local", space="proj-a", user=f"user-{idx}", agent="main")
            store.insert_units(
                other_scope,
                [
                    _unit_scope(
                        f"other-{idx}",
                        "release checklist pipeline deployment verification",
                        other_scope,
                    )
                ],
            )
        # 1 条同 Scope 的真实重复候选（略少一词，避免比干扰项分数更高）
        store.insert_units(
            project_scope,
            [_unit_scope("same-scope-dup", "release checklist pipeline deployment", project_scope)],
        )

        # 1. 单独验证向量路径 strict_scope=True 在 21 条其他主体近邻下仍命中同 Scope 候选
        if store.vec_enabled:
            vec = embedder.embed(["release checklist pipeline deployment verification"])[0]
            vec_hits = store.search_vector(
                project_scope, VectorQuery(vector=vec, top_k=5), strict_scope=True
            )
            assert [hit.id for hit in vec_hits] == ["same-scope-dup"], (
                "strict_scope=True 向量召回必须走预过滤，不得被 21 条其他主体近邻挤出 KNN 过采样"
            )

        # 2. 端到端验证 ShadowDedup 在 21 条其他主体近邻下仍命中同 Scope 重复候选
        dedup = ShadowDedup(manager, embedder, top_k=5, min_similarity=0.5)
        candidate = _unit_scope(
            "incoming-u", "release checklist pipeline deployment verification", project_scope
        )
        hits = dedup.recall(candidate)
        assert [unit.id for unit, _score in hits] == ["same-scope-dup"], (
            "写入去重必须在 Top-K 截断前按严格 Scope 隔离，不被其他主体记忆挤掉真实重复项"
        )
    finally:
        store.close()


def test_list_units_by_md_does_not_filter_by_scope(tmp_path) -> None:
    """跨 scope 同 md_filename 两条都能查到（看门狗跨 scope 诊断语义回归锁）。"""
    store = _store(tmp_path)
    scope_a = Scope(org="o", user="a")
    scope_b = Scope(org="o", user="b")
    md = "MEMORY.md"
    store.insert_units(scope_a, [_unit_with_md("u1", "alpha", scope_a, md)])
    store.insert_units(scope_b, [_unit_with_md("u2", "beta", scope_b, md)])
    # 空 Scope() 看门狗查 → 两条都见（不限 scope）
    entries = store.list_units_by_md(Scope(), md)
    assert {uid for uid, _ in entries} == {"u1", "u2"}


def test_list_units_by_md_lifecycle_filter(tmp_path) -> None:
    """lifecycle 传值只返回该 lifecycle 行；None 返回全部（看门狗 delete/insert 两侧基准）。"""
    from jiuwen_memory.common.type_def import LifecycleState

    store = _store(tmp_path)
    md = "MEMORY.md"
    active = MemoryUnit(
        id="u1",
        scope=SCOPE,
        lifecycle=LifecycleState.ACTIVE,
        segments=[Segment(content="alpha")],
        system_metadata={MD_FILENAME_KEY: md},
    )
    superseded = MemoryUnit(
        id="u2",
        scope=SCOPE,
        lifecycle=LifecycleState.SUPERSEDED,
        segments=[Segment(content="beta")],
        system_metadata={MD_FILENAME_KEY: md},
    )
    store.insert_units(SCOPE, [active, superseded])

    # 不过滤：全集两条（insert 侧「已知块」扣除基准）
    assert {uid for uid, _ in store.list_units_by_md(SCOPE, md)} == {"u1", "u2"}
    # lifecycle=active：只 active 行（delete 侧基准，排除历史版本）
    active_entries = store.list_units_by_md(SCOPE, md, lifecycle=LifecycleState.ACTIVE.value)
    assert [uid for uid, _ in active_entries] == ["u1"]


def test_delete_units_cross_scope_idempotent(tmp_path) -> None:
    """scope A 插入，scope B delete → 仍删（幂等按 unit_id 不限 scope）。"""
    store = _store(tmp_path)
    scope_a = Scope(org="o", user="a")
    scope_b = Scope(org="o", user="b")
    store.insert_units(scope_a, [_unit_scope("u1", "hello", scope_a)])
    # scope B 删 scope A 的 unit → 幂等删除（不限 scope）
    store.delete_units(scope_b, ["u1"])
    assert store.get_units(scope_a, ["u1"]) == []
    assert store.list_units(scope_a) == []


def test_scopes_enumerates_distinct(tmp_path) -> None:
    """插入两 scope，scopes() 枚举到两者（对齐 KV scopes 范式）。"""
    store = _store(tmp_path)
    scope_a = Scope(org="o", user="a")
    scope_b = Scope(org="o", user="b")
    store.insert_units(scope_a, [_unit_scope("u1", "hello", scope_a)])
    store.insert_units(scope_b, [_unit_scope("u2", "world", scope_b)])
    result = store.scopes()
    assert scope_a in result
    assert scope_b in result


def test_scopes_filters_by_memory_type_and_keeps_mixed_scopes(tmp_path) -> None:
    store = _store(tmp_path)
    only_experience = Scope(org="o", space="experience")
    only_ordinary = Scope(org="o", space="ordinary")
    mixed = Scope(org="o", space="mixed")
    try:
        for idx, scope in enumerate((only_experience, mixed)):
            unit = _unit_scope(f"experience-{idx}", "lesson", scope)
            unit.system_metadata["memory_type"] = "experience"
            store.insert_units(scope, [unit])
        for idx, scope in enumerate((only_ordinary, mixed)):
            store.insert_units(scope, [_unit_scope(f"ordinary-{idx}", "note", scope)])

        assert {s.space for s in store.scopes(memory_type="experience")} == {"experience", "mixed"}
        ordinary = store.scopes(memory_type="experience", exclude_memory_type=True)
        assert {s.space for s in ordinary} == {"ordinary", "mixed"}
    finally:
        store.close()


def test_latest_scope_by_md_returns_latest_scope(tmp_path) -> None:
    """同 md_filename 插两条不同 scope（rowid 后插为新）→ 返回后插的 scope。"""
    store = _store(tmp_path)
    scope_a = Scope(org="o", user="a")
    scope_b = Scope(org="o", user="b")
    md = "MEMORY.md"
    store.insert_units(scope_a, [_unit_with_md("u1", "alpha", scope_a, md)])
    store.insert_units(scope_b, [_unit_with_md("u2", "beta", scope_b, md)])
    store.insert_units(Scope(), [_unit_with_md("u3", "legacy", Scope(), md)])
    result = store.latest_scope_by_md(Scope(), md)
    assert result == scope_b  # 最新的有效归属仍为 u2


@pytest.mark.parametrize("windows", [False, True])
def test_md_aliases_follow_commits_from_another_connection(tmp_path, monkeypatch, windows):
    path = "memory/PröjA/MEMORY.md"
    alias = "memory/pröja/MEMORY.md"
    newer = Scope(org="acme", user="newer")
    with closing(_store(tmp_path)) as reader, closing(_store(tmp_path)) as writer:
        monkeypatch.setattr(os.path, "normcase", ntpath.normcase if windows else posixpath.normcase)
        original = _unit_with_md("a", "original", SCOPE, path)
        original.system_metadata["project"] = "PröjA"
        reader.insert_units(SCOPE, [original])
        assert reader.latest_scope_by_md(SCOPE, path) == SCOPE
        writer.insert_units(newer, [_unit_with_md("b", "extra", newer, alias)])
        assert reader.latest_scope_by_md(SCOPE, path) == (newer if windows else SCOPE)
        assert reader.latest_project_by_md(SCOPE, path) == "PröjA"
        ids = {uid for uid, _ in reader.list_units_by_md(SCOPE, path, lifecycle="active")}
        assert ids == ({"a", "b"} if windows else {"a"})
        assert len(reader.list_md_filenames(SCOPE)) == (1 if windows else 2)
        writer.delete_units(newer, ["b"])
        assert reader.list_md_filenames(SCOPE) == [path]
        assert reader.latest_scope_by_md(SCOPE, path) == SCOPE


def test_quarantine_only_unowned_active_watchdog_rows(tmp_path):
    scope = Scope()
    paths = {
        "broken": "USER.md",
        "legacy": r"memory\project\MEMORY.md",
        "other": "USER.md",
        "migrated": "USER.md",
        "protected": "memory/MEMORY.md",
        "skill": "USER.md",
        "retired": "USER.md",
        "diary": "memory/team_memory/projects/p/daily_memory/2026-12-01.md",
        "noncanonical": "memory/team_memory/2026-12-01.md",
        "unwatched": "notes.md",
        "experience": "memory/experience/EXPERIENCE.md",
    }
    rows = {uid: _unit_with_md(uid, uid, scope, path) for uid, path in paths.items()}
    for uid, unit in rows.items():
        if uid != "other":
            unit.provenance = ["watchdog_sync"]
    rows["migrated"].scope = SCOPE
    rows["skill"].system_metadata["memory_type"] = "skill"
    with closing(_store(tmp_path)) as store:
        store.insert_units(scope, list(rows.values()))
        conn = store._ensure_conn()
        conn.execute("UPDATE memory_unit SET org='', user='' WHERE unit_id='migrated'")
        conn.execute("UPDATE memory_unit SET lifecycle='archived' WHERE unit_id='retired'")
        conn.execute("UPDATE memory_unit SET unit_json=? WHERE unit_id='broken'", (b'{"id":"x"}',))
        conn.execute(
            "INSERT INTO protected_document VALUES (?, '', '[]')", (paths["protected"],)
        )
        assert store.quarantine_empty_watchdog_units() == 1
        assert store.quarantine_empty_watchdog_units() == 0
        assert store.unowned_hashes_by_md(scope, "memory/project/MEMORY.md") == {
            _content_hash("legacy")
        }
        assert {uid for uid, _ in store.list_units(scope)} == paths.keys() - {"legacy"}
        assert conn.execute("SELECT count(*) FROM memory_fts").fetchone()[0] == len(paths) - 1


@pytest.mark.parametrize("limit", [999, 64])
def test_quarantine_batches_large_deletes_in_one_transaction(tmp_path, limit, monkeypatch):
    scope = Scope()
    units = [_unit_with_md(str(i), f"legacy {i}", scope, "USER.md") for i in range(1001)]
    for unit in units:
        unit.provenance = ["watchdog_sync"]
    with closing(_store(tmp_path)) as store:
        store.insert_units(scope, units)
        conn = store._ensure_conn()
        batch_size = min(limit, sqlite_shadow_index._SQLITE_IN_BATCH)
        if hasattr(conn, "setlimit") and hasattr(sqlite3, "SQLITE_LIMIT_VARIABLE_NUMBER"):
            conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, limit)
        else:
            monkeypatch.setattr(sqlite_shadow_index, "_SQLITE_IN_BATCH", batch_size)
        # 只跟踪每批的行号查询，避免把触发器重复报告的 DELETE 计入批数。
        batches = []

        def trace_batch(sql):
            if sql.startswith("SELECT rowid FROM memory_unit WHERE unit_id IN"):
                batches.append(sql)

        conn.set_trace_callback(trace_batch)
        expected_batches = (len(units) + batch_size - 1) // batch_size
        conn.execute(
            "CREATE TEMP TRIGGER reject_last BEFORE DELETE ON memory_unit "
            "WHEN (SELECT count(*) FROM memory_unit)=1 "
            "BEGIN SELECT RAISE(ABORT, 'last batch'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="last batch"):
            store.quarantine_empty_watchdog_units()
        assert len(batches) == expected_batches
        assert not store.unowned_hashes_by_md(scope, "USER.md")
        assert len(store.list_units(scope)) == len(units)
        assert conn.execute("SELECT count(*) FROM memory_fts").fetchone()[0] == len(units)
        conn.execute("DROP TRIGGER reject_last")
        batches.clear()
        assert store.quarantine_empty_watchdog_units() == len(units)
        assert len(batches) == expected_batches
        assert len(store.unowned_hashes_by_md(scope, "USER.md")) == len(units)
        assert not store.list_units(scope)
        assert conn.execute("SELECT count(*) FROM memory_fts").fetchone()[0] == 0
        assert store.quarantine_empty_watchdog_units() == 0


@pytest.mark.parametrize("extension_available", [True, False])
def test_degraded_quarantine_and_edit_invalidate_old_vectors(
    tmp_path, monkeypatch, extension_available,
):
    sqlite_vec = pytest.importorskip("sqlite_vec")
    tokenizer = WhitespaceTokenizer()
    embedder = HashingEmbedder(tokenizer, dim=32)
    path = str(tmp_path / "shadow.db")
    legacy = _unit_with_md("ghost", "legacy", Scope(), "USER.md")
    legacy.provenance = ["watchdog_sync"]
    with closing(SqliteDocumentShadowIndex(path, embedder=embedder, tokenizer=tokenizer)) as full:
        full.insert_units(SCOPE, [_unit("edit", "before"), legacy])
        if not full.vec_enabled:
            pytest.skip("requires loadable sqlite_vec")

    def fail_load(_conn):
        raise RuntimeError("unavailable")

    with monkeypatch.context() as patch, closing(_store(tmp_path)) as degraded:
        if not extension_available:
            patch.setattr(sqlite_vec, "load", fail_load)
        conn = degraded._ensure_conn()
        assert not degraded.vec_enabled
        conn.execute(
            "CREATE TEMP TRIGGER reject_delete BEFORE DELETE ON memory_unit "
            "BEGIN SELECT RAISE(ABORT, 'rollback'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="rollback"):
            degraded.quarantine_empty_watchdog_units()
        assert not degraded.unowned_hashes_by_md(SCOPE, "USER.md")
        if extension_available:
            assert conn.execute("SELECT count(*) FROM memory_vec").fetchone() == (2,)
        else:
            assert conn.execute("SELECT count(*) FROM memory_vec_pending_delete").fetchone() == (0,)
        conn.execute("DROP TRIGGER reject_delete")
        assert degraded.quarantine_empty_watchdog_units() == 1
        degraded.update_units(SCOPE, [_unit("edit", "after")])
        if extension_available:
            assert conn.execute("SELECT count(*) FROM memory_vec").fetchone() == (0,)
        else:
            assert conn.execute("SELECT count(*) FROM memory_vec_pending_delete").fetchone() == (2,)
            degraded.insert_units(SCOPE, [_unit("reuse", "other")])

    with closing(SqliteDocumentShadowIndex(path, embedder=embedder, tokenizer=tokenizer)) as full:
        full.health()
        query = VectorQuery(vector=embedder.embed(["legacy"])[0], top_k=5)
        assert not full.search_vector(SCOPE, query)
        full.insert_units(SCOPE, [_unit("fresh", "fresh")])
        assert [hit.id for hit in full.search_vector(SCOPE, query)] == ["fresh"]


def test_latest_scope_by_md_no_history_returns_none(tmp_path) -> None:
    """无历史 md_filename → 返 None。"""
    store = _store(tmp_path)
    assert store.latest_scope_by_md(Scope(), "no-such.md") is None


def test_latest_scope_by_md_does_not_filter_by_scope(tmp_path) -> None:
    """空 Scope 调用能取到非空 scope 的历史（跨 scope 不限 WHERE，看门狗诊断例外）。"""
    store = _store(tmp_path)
    scope_a = Scope(org="o", user="a")
    md = "MEMORY.md"
    store.insert_units(scope_a, [_unit_with_md("u1", "alpha", scope_a, md)])
    # 空 Scope 调用 → 仍取到 scope_a（不限 scope WHERE）
    assert store.latest_scope_by_md(Scope(), md) == scope_a


# -- find_unit_ids_by_content_hash（F08 §D3）--------------------------------- #


def test_find_unit_ids_by_content_hash_returns_matching_ids(tmp_path) -> None:
    """content_hash 命中 → 返回对应 unit_id 列表。"""
    store = _store(tmp_path)
    store.insert_units(SCOPE, [_unit("u1", "hello")])
    ch = _content_hash("hello")
    ids = store.find_unit_ids_by_content_hash(SCOPE, ch)
    assert ids == ["u1"], f"expect ['u1'], got {ids}"


def test_find_unit_ids_by_content_hash_returns_empty_on_no_match(tmp_path) -> None:
    """无命中返回空列表（不抛异常）。"""
    store = _store(tmp_path)
    ids = store.find_unit_ids_by_content_hash(SCOPE, _content_hash("nonexistent"))
    assert ids == []


def test_find_unit_ids_by_content_hash_is_scope_isolated(tmp_path) -> None:
    """scope 5 维等值隔离：他 scope 同 content_hash 的 unit 查不到（F08 铁律 1）。"""
    store = _store(tmp_path)
    scope_a = Scope(org="acme", user="u1")
    scope_b = Scope(org="acme", user="u2")
    store.insert_units(scope_a, [_unit_scope("u1", "shared content", scope_a)])
    store.insert_units(scope_b, [_unit_scope("u2", "shared content", scope_b)])
    ch = _content_hash("shared content")
    # scope_a 只查到自己的 u1，不含 scope_b 的 u2
    assert store.find_unit_ids_by_content_hash(scope_a, ch) == ["u1"]
    assert store.find_unit_ids_by_content_hash(scope_b, ch) == ["u2"]


def test_find_unit_ids_by_content_hash_handles_multiple_units_same_content(tmp_path) -> None:
    """同 scope 下多条同 content_hash 的 unit 全部返回（去重前）。"""
    store = _store(tmp_path)
    store.insert_units(SCOPE, [_unit("u1", "dup")])
    store.insert_units(SCOPE, [_unit("u2", "dup")])
    ids = store.find_unit_ids_by_content_hash(SCOPE, _content_hash("dup"))
    assert set(ids) == {"u1", "u2"}, f"expect both u1 and u2, got {ids}"


@pytest.mark.parametrize("channel", ["fulltext", "vector"])
@pytest.mark.parametrize("id_field", ["unit_id", "id"])
def test_explicit_ids_filter_before_candidate_truncation(tmp_path, channel, id_field):

    tokenizer = WhitespaceTokenizer()
    embedder = None
    if channel == "vector":
        pytest.importorskip("sqlite_vec")
        embedder = HashingEmbedder(tokenizer, dim=64)
    store = SqliteDocumentShadowIndex(
        str(tmp_path / "candidates.db"), tokenizer=tokenizer, embedder=embedder,
    )
    own = Scope(org="acme", user="u1", agent="same", session="a")
    other = Scope(org="acme", user="u1", agent="same", session="b")
    try:
        store.insert_units(own, [_unit_scope("own", "ocean " + "filler " * 40, own)])
        store.insert_units(other, [
            _unit_scope(f"other-{index}", "ocean", other) for index in range(65)
        ])
        filters = FilterGroup(FilterLogic.AND, [
            FilterClause(id_field, FilterOp.IN, ["own"]),
            FilterClause("lifecycle", FilterOp.EQ, "active"),
        ])
        if channel == "fulltext":
            unfiltered = store.search_fulltext(own, TextQuery(text="ocean", top_k=60))
            assert "own" not in {hit.id for hit in unfiltered}
            search = store.search_fulltext
            query = TextQuery(text="ocean", top_k=1, filters=filters)
        else:
            assert store.vec_enabled, "sqlite-vec must be active to verify vector truncation"
            vector = embedder.embed(["ocean"])[0]
            unfiltered = store.search_vector(own, VectorQuery(vector=vector, top_k=1))
            assert "own" not in {hit.id for hit in unfiltered}
            search = store.search_vector
            query = VectorQuery(vector=vector, top_k=1, filters=filters)
        assert [hit.id for hit in search(own, query)] == ["own"]
    finally:
        store.close()


def test_search_handles_sqlite_driver_without_limit_methods(tmp_path, monkeypatch):
    connection = Mock(
        spec_set=["execute", "executescript", "close"],
        wraps=sqlite3.connect(":memory:", isolation_level=None),
    )
    driver = SimpleNamespace(
        connect=Mock(return_value=connection), OperationalError=sqlite3.OperationalError,
    )
    monkeypatch.setattr(sqlite_shadow_index, "sqlite3", driver)
    store = _store(tmp_path)
    query = TextQuery(text="ocean")
    try:
        store.insert_units(SCOPE, [_unit("own", "ocean")])
        assert [hit.id for hit in store.search_fulltext(SCOPE, query)] == ["own"]
        store.delete_units(SCOPE, ["own"])
        assert not store.search_fulltext(SCOPE, query)
        connection.execute.side_effect = sqlite3.OperationalError("too many SQL variables")
        with pytest.raises(ValidationError, match="SQLite parameter limit"):
            store.search_fulltext(SCOPE, query)
        connection.execute.side_effect = sqlite3.OperationalError("database is locked")
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            store.search_fulltext(SCOPE, query)
    finally:
        store.close()


@pytest.mark.parametrize("channel", ["fulltext", "vector"])
@pytest.mark.parametrize("target", ["project", "team"])
def test_team_partition_filters_before_top_k(tmp_path, channel, target):
    if channel == "vector":
        pytest.importorskip("sqlite_vec")


    tokenizer = WhitespaceTokenizer()
    embedder = HashingEmbedder(tokenizer, dim=64) if channel == "vector" else None
    store = SqliteDocumentShadowIndex(
        str(tmp_path / "teams.db"), tokenizer=tokenizer, embedder=embedder,
    )
    selected_class = "team_memory" if target == "team" else "long_term_memory"
    own = _unit("own", "ocean " + "filler " * 40)
    own.system_metadata.update(project="repo", memory_class=selected_class, team="ours")
    others = [_unit(f"other-{i}", "ocean") for i in range(70)]
    for unit in others:
        unit.system_metadata.update(project="repo", memory_class="team_memory", team="other")
    filters = FilterGroup(FilterLogic.AND, [
        FilterClause("system_metadata.project", FilterOp.EQ, "repo"),
        FilterClause("system_metadata.memory_class", FilterOp.EQ, selected_class),
    ] + ([FilterClause("system_metadata.team", FilterOp.EQ, "ours")] if target == "team" else []))
    try:
        store.insert_units(SCOPE, [own, *others])
        if channel == "vector":
            assert store.vec_enabled
            hits = store.search_vector(SCOPE, VectorQuery(
                vector=embedder.embed(["ocean"])[0], top_k=1, filters=filters))
        else:
            hits = store.search_fulltext(SCOPE, TextQuery(text="ocean", top_k=1, filters=filters))
        assert [hit.id for hit in hits] == ["own"]
    finally:
        store.close()


@pytest.mark.parametrize(("team_count", "extra_filter", "expected"), [
    pytest.param(1, None, ["own"], id="knn-filters-team-project-and-scope"),
    pytest.param(5, None, [], id="knn-does-not-refill"),
    pytest.param(5, FilterClause("unit_id", FilterOp.IN, ["own"]), ["own"], id="id-prefilter"),
    pytest.param(5, FilterClause("system_metadata.team", FilterOp.EQ, "ours"),
                 ["own"], id="team-prefilter"),
    pytest.param(5, FilterClause("system_metadata.memory_class", FilterOp.EQ, "long_term_memory"),
                 ["own"], id="class-equality-prefilter"),
    pytest.param(5, FilterClause("system_metadata.memory_class", FilterOp.NE, "daily_memory"),
                 ["own"], id="other-class-exclusion-prefilter"),
    pytest.param(5, FilterGroup(FilterLogic.OR, [
        FilterClause("system_metadata.memory_class", FilterOp.NE, "team_memory"),
        FilterClause("system_metadata.project", FilterOp.EQ, "missing"),
    ]), ["own"], id="or-preserves-prefilter"),
])
def test_vector_team_exclusion_query_path(tmp_path, team_count, extra_filter, expected):
    pytest.importorskip("sqlite_vec")

    tokenizer = WhitespaceTokenizer()
    embedder = HashingEmbedder(tokenizer, dim=64)
    store = SqliteDocumentShadowIndex(
        str(tmp_path / "exclusion.db"), tokenizer=tokenizer, embedder=embedder,
    )
    own = _unit("own", "ocean " + "filler " * 40,
                {"project": "repo", "memory_class": "long_term_memory", "team": "ours"})
    others = [_unit(f"team-{i}", "ocean", {"project": "repo", "memory_class": "team_memory"})
              for i in range(team_count)]
    other_scope = Scope(org="acme", user="other")
    filters = and_merge(extra_filter, [
        FilterClause("system_metadata.project", FilterOp.EQ, "repo"),
        FilterClause("system_metadata.memory_class", FilterOp.NE, "team_memory"),
        FilterClause("lifecycle", FilterOp.EQ, "active"),
    ])
    try:
        store.insert_units(SCOPE, [
            own, *others, _unit("other-project", "ocean", {"project": "else"}),
        ])
        store.insert_units(other_scope, [
            _unit_scope("other-scope", "ocean", other_scope, {"project": "repo"}),
        ])
        assert store.vec_enabled, "sqlite-vec must be active to verify candidate truncation"
        hits = store.search_vector(SCOPE, VectorQuery(
            vector=embedder.embed(["ocean"])[0], top_k=1, filters=filters,
        ))
        assert [hit.id for hit in hits] == expected, "query must preserve its filtering and budget"
    finally:
        store.close()


@pytest.mark.parametrize("kind", ["shareable", "legacy_private", "legacy_diary"])
def test_vector_visibility_keeps_knn_for_unrestricted_scope(tmp_path, kind):
    pytest.importorskip("sqlite_vec")
    from jiuwen_memory.common.security.authorization.collective_read import ORDINARY_VISIBILITY

    tokenizer = WhitespaceTokenizer()
    embedder = HashingEmbedder(tokenizer, dim=64)
    store = SqliteDocumentShadowIndex(
        str(tmp_path / "visibility.db"), tokenizer=tokenizer, embedder=embedder,
    )
    try:
        private = kind != "shareable"
        shareable = "true" if kind == "legacy_private" else True
        daily = {"memory_class": "daily_memory"} if kind == "legacy_diary" else {}
        rows = [_unit("visible", "ocean " + "filler " * 20, {
            "md_filename": "memory/team_memory/daily_memory/2026-11-24.md",
        })]
        for index in range(3):
            rows.extend([
                _unit(f"metadata-{index}", "ocean", {
                    "collective_destination": "project", "shareable": shareable, **daily,
                }),
                _unit(f"path-{index}", "ocean", {
                    "md_filename": "memory/team_memory/projects/repo/daily_memory/2026-11-24.md",
                    "shareable": shareable, **daily,
                }),
            ])
        store.insert_units(SCOPE, rows)
        if kind == "legacy_diary":
            store._ensure_conn().executescript(
                'DROP INDEX idx_private_scope; '
                'CREATE INDEX idx_private_scope ON memory_unit(org, space, "user", agent) '
                'WHERE 0'
            )
            store.close()
            [index_sql] = store._ensure_conn().execute(
                "SELECT sql FROM sqlite_master WHERE name='idx_private_scope'"
            ).fetchone()
            assert "category = 'daily_memory'" in index_sql
        queries: list[str] = []
        store._ensure_conn().set_trace_callback(queries.append)
        hits = store.search_vector(SCOPE, VectorQuery(
            vector=embedder.embed(["ocean"])[0], top_k=1, filters=ORDINARY_VISIBILITY,
        ))
        assert any("v.embedding MATCH" in sql for sql in queries) is not private
        if private:
            from jiuwen_memory.common.type_def.memory_filter import matches_memory_unit

            assert [hit.id for hit in hits] == ["visible"]
            assert not matches_memory_unit(_unit("invalid", "ocean", {
                "collective_destination": "project", "shareable": "true",
            }), ORDINARY_VISIBILITY)
    finally:
        store.close()


@pytest.mark.parametrize(
    "kind",
    ["long_term_memory", "user_profile", "daily_memory", "team_memory", "collective_diary"],
)
def test_team_conclusions_do_not_suppress_ordinary_dedup(tmp_path, kind):
    from datetime import date

    from jiuwen_memory.construction.dedup_impl.project_team_dedup import ProjectTeamDedup
    from jiuwen_memory.storage.markdown_impl._md_path import collective_document_path

    store = _store(tmp_path)
    ordinary = _unit("ordinary", "ocean")
    ordinary.system_metadata.update(project="repo", memory_class="long_term_memory")
    profile = _unit("profile", "ocean")
    profile.system_metadata.update(project="", memory_class="user_profile")
    team = _unit("team", "ocean")
    team.system_metadata.update(project="repo", memory_class="team_memory", team="ours")
    other = _unit("other", "ocean")
    other.system_metadata.update(project="repo", memory_class="team_memory", team="other")
    diary = _unit("diary", "ocean")
    diary.system_metadata.update(project="repo", memory_class="daily_memory")
    collective_diary = _unit("collective-diary", "ocean")
    collective_diary.system_metadata.update(
        project="repo",
        memory_class="daily_memory",
        collective_destination="project",
        shareable=True,
        md_filename=collective_document_path("project", "repo", f"{date.today().isoformat()}.md"),
    )
    candidate = {
        "long_term_memory": ordinary,
        "user_profile": profile,
        "daily_memory": diary,
        "team_memory": team,
        "collective_diary": collective_diary,
    }[kind]
    try:
        store.insert_units(SCOPE, [ordinary, profile, team, other, diary, collective_diary])
        hits = store.search_fulltext(SCOPE, TextQuery(
            text="ocean", top_k=10, filters=ProjectTeamDedup.recall_filter(candidate)))
        assert ProjectTeamDedup.contains_exact(store, candidate)
        if kind == "team_memory":
            multiline = _unit("new", "oc\nean")
            multiline.system_metadata.update(team.system_metadata)
            stored = _unit("multiline", "oc ean")
            stored.system_metadata.update(team.system_metadata)
            store.insert_units(SCOPE, [stored])
            assert ProjectTeamDedup.contains_exact(store, multiline)
        expected = {
            "long_term_memory": {"ordinary"},
            "user_profile": {"profile"},
            "daily_memory": {"diary"},
            "team_memory": {"team"},
            "collective_diary": {"collective-diary"},
        }[kind]
        assert {hit.id for hit in hits} == expected
    finally:
        store.close()


def test_session_only_scope_does_not_relax_principals_in_fulltext_vector_and_materialization(
    tmp_path,
):
    """P1 #1：仅携带 session 的 Scope 不得被误判为纯空间 Scope 而在全文/向量/物化路径泄露记忆。"""
    tokenizer = WhitespaceTokenizer()
    embedder = HashingEmbedder(tokenizer, dim=64)
    store = SqliteDocumentShadowIndex(
        str(tmp_path / "session_only.db"), tokenizer=tokenizer, embedder=embedder,
    )
    alice_scope = Scope(org="local", space="proj-a", user="alice", agent="bot", session="s0")
    space_only_scope = Scope(org="local", space="proj-a", user="", agent="", session="s0")
    session_only_query = Scope(org="local", space="proj-a", user="", agent="", session="s1")
    pure_space_query = Scope(org="local", space="proj-a")
    try:
        alice_unit = _unit_scope(
            "alice-u1", "nebula release architecture", alice_scope, {"project": "proj-a"},
        )
        anon_unit = _unit_scope(
            "anon-u1", "nebula release architecture", space_only_scope, {"project": "proj-a"},
        )
        store.insert_units(alice_scope, [alice_unit])
        store.insert_units(space_only_scope, [anon_unit])

        project_filter = FilterClause("system_metadata.project", FilterOp.EQ, "proj-a")
        ft_hits = store.search_fulltext(
            session_only_query,
            TextQuery(text="nebula release architecture", top_k=10, filters=project_filter),
        )
        assert [h.id for h in ft_hits] == ["anon-u1"], (
            "仅携带 session 时只能跨 session 命中 user='' & agent=''，严禁放宽命中 alice 记忆"
        )

        if store.vec_enabled:
            vec_hits = store.search_vector(
                session_only_query,
                VectorQuery(
                    vector=embedder.embed(["nebula release architecture"])[0],
                    top_k=10,
                    filters=project_filter,
                ),
            )
            assert [h.id for h in vec_hits] == ["anon-u1"]

        mat = store.get_units(session_only_query, ["alice-u1", "anon-u1"], relax_session=True)
        assert [u.id for u in mat] == ["anon-u1"], (
            "物化回读 relax_session=True 对仅携带 session 的 Scope 亦不得放宽主体维"
        )

        # 对照：完整 KERNEL_COORD_KEYS 全空的纯空间 Scope 仍可按硬分区维命中同空间全部记忆
        pure_ft = store.search_fulltext(
            pure_space_query,
            TextQuery(text="nebula release architecture", top_k=10, filters=project_filter),
        )
        assert {h.id for h in pure_ft} == {"alice-u1", "anon-u1"}
    finally:
        store.close()


def test_shadow_dedup_rejects_legacy_shadow_index_without_strict_scope_capability():
    """P1 #3：未声明 supports_strict_scope=True 的旧 ShadowIndex 必须在装配期报错，不得静默降级。"""
    from jiuwen_memory.construction.dedup_impl.shadow_dedup import ShadowDedup

    class _LegacyShadow(DocumentShadowIndex):
        def store_type(self):
            return None

        def health(self) -> None:
            return None

        def insert_units(self, scope, units) -> None:
            _ = (scope, units)

        def get_units(self, scope, unit_ids, *, relax_session=False):
            _ = (scope, unit_ids, relax_session)
            return []

        def find_unit_ids_by_content_hash(self, scope, content_hash):
            _ = (scope, content_hash)
            return []

        def update_units(self, scope, units) -> None:
            _ = (scope, units)

        def delete_units(self, scope, unit_ids) -> None:
            _ = (scope, unit_ids)

        def list_units(self, scope):
            _ = scope
            return []

        def list_units_by_md(self, scope, md_filename, *, lifecycle=None):
            _ = (scope, md_filename, lifecycle)
            return []

        def latest_scope_by_md(self, scope, md_filename):
            _ = (scope, md_filename)
            return None

        def search_fulltext(self, scope, query):  # pylint: disable=arguments-differ
            _ = (scope, query)
            return []

        def search_vector(self, scope, query):  # pylint: disable=arguments-differ
            _ = (scope, query)
            return []

    class _Storage:
        def __init__(self, shadow):
            self._shadow = shadow

        @staticmethod
        def has_shadow_index() -> bool:
            return True

        def shadow_index(self, _name: str = "default"):
            return self._shadow

    legacy = _LegacyShadow()
    assert legacy.supports_strict_scope is False
    embedder = HashingEmbedder(WhitespaceTokenizer(), dim=32)
    with pytest.raises(RuntimeError, match="supports_strict_scope"):
        ShadowDedup(_Storage(legacy), embedder)  # type: ignore[arg-type]


def test_shadow_dedup_does_not_swallow_type_error_on_broken_strict_scope_plugin():
    """P1 #3：错误声明 supports_strict_scope=True 却缺参数的插件不得被静默吞掉。"""
    from jiuwen_memory.construction.dedup_impl.shadow_dedup import ShadowDedup

    class _BrokenShadow:
        vec_enabled = False
        supports_strict_scope = True

        @staticmethod
        def search_fulltext(scope, query):
            _ = (scope, query)
            return []

        @staticmethod
        def get_units(scope, unit_ids):
            _ = (scope, unit_ids)
            return []

    class _Storage:
        @staticmethod
        def has_shadow_index() -> bool:
            return True

        @staticmethod
        def shadow_index(_name: str = "default"):
            return _BrokenShadow()

    dedup = ShadowDedup(
        _Storage(), HashingEmbedder(WhitespaceTokenizer(), dim=32),  # type: ignore[arg-type]
    )
    with pytest.raises(TypeError):
        dedup.recall(_unit("cand-1", "alpha beta"))


def test_vector_strict_scope_survives_high_density_cross_project_interference(tmp_path):
    """P2 #7：跨项目高密度向量干扰下，strict_scope=True 预过滤与全文召回均稳定命中本作用域目标。"""
    pytest.importorskip("sqlite_vec")

    tokenizer = WhitespaceTokenizer()
    embedder = HashingEmbedder(tokenizer, dim=64)
    store = SqliteDocumentShadowIndex(
        str(tmp_path / "cross_proj_vec.db"), tokenizer=tokenizer, embedder=embedder,
    )
    target_scope = Scope(org="local", space="proj-a", user="u1", agent="a1", session="s1")
    noise_scope = Scope(org="local", space="proj-other", user="u2", agent="a2", session="s2")
    try:
        noise_units = [
            _unit_scope(
                f"noise-{i}", "nebula vector target", noise_scope, {"project": "proj-other"}
            )
            for i in range(25)
        ]
        target_unit = _unit_scope(
            "target-a",
            "nebula vector target " + "context " * 15,
            target_scope,
            {"project": "proj-a"},
        )
        store.insert_units(noise_scope, noise_units)
        store.insert_units(target_scope, [target_unit])
        assert store.vec_enabled

        vec_hits = store.search_vector(
            target_scope,
            VectorQuery(
                vector=embedder.embed(["nebula vector target"])[0],
                top_k=5,
                filters=FilterClause("system_metadata.project", FilterOp.EQ, "proj-a"),
            ),
            strict_scope=True,
        )
        assert [h.id for h in vec_hits] == ["target-a"]

        ft_hits = store.search_fulltext(
            target_scope,
            TextQuery(
                text="nebula vector target",
                top_k=5,
                filters=FilterClause("system_metadata.project", FilterOp.EQ, "proj-a"),
            ),
        )
        assert [h.id for h in ft_hits] == ["target-a"]
    finally:
        store.close()
