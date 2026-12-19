# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MySQL/MariaDB fulltext adapter: token normalisation, SQL shapes, ranking and gates.

两个方言共用同一实现，本测试对 ``dialect`` 参数化，锁住「除 collation 外行为
完全一致」这一契约；方言特有的 SQL（布尔 / 数组包含）单独断言。
"""

from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jiuwen_memory.common.errors import ConflictError, NotFoundError, ValidationError
from jiuwen_memory.common.type_def import FilterClause, FilterOp, Scope
from jiuwen_memory.config import AssemblyContext
from jiuwen_memory.storage.bootstrap import register_backends
from jiuwen_memory.storage.capability import StoreCapability
from jiuwen_memory.storage.fulltext import FulltextProducer
from jiuwen_memory.storage.fulltext_impl.mysql_fulltext import (
    DEFAULT_MIN_TOKEN_SIZE,
    MySQLFulltextStore,
    normalize_tokens,
)
from jiuwen_memory.storage.types import Document, TextQuery
from tests.unit.storage.mysql_fixtures import (
    RecordingConnection,
    RecordingCursor,
    RoutedCursor,
    bind_cursor,
)

pytestmark = pytest.mark.unit

SCOPE = Scope(org="org", space="space", user="user", agent="agent", session="session")
SCOPE_PARAMS = ("org", "space", "user", "agent", "session")
DIALECTS = ["mysql", "mariadb"]
COLLATIONS = {"mysql": "utf8mb4_0900_bin", "mariadb": "utf8mb4_nopad_bin"}


class BatchCursor(RecordingCursor):
    """executemany 展开为逐行 execute，便于断言绑定参数。"""

    def executemany(self, statement, rows):
        for row in rows:
            self.execute(statement, row)


class WhitespaceTokenizer:
    """Deterministic stand-in for jieba: splits on whitespace only."""

    @staticmethod
    def tokenize(text: str) -> list[str]:
        return text.split()


def dsn_for(dialect: str) -> str:
    return f"{dialect}://user:secret@example.invalid:3306/memory"


def make_store(dialect: str = "mysql", **kwargs):
    kwargs.setdefault("dsn", dsn_for(dialect))
    kwargs.setdefault("tokenizer", WhitespaceTokenizer())
    kwargs.setdefault("dialect", dialect)
    return MySQLFulltextStore(**kwargs)


def calls(cursor, prefix: str):
    return [c for c in cursor.calls if c[0].startswith(prefix)]


# -- token 规范化 ------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("汇率", ["汇率_"]),
        ("的", ["的__"]),
        ("存款保险", ["存款保险"]),
        ("人民币", ["人民币"]),
        ("  利率  ", ["利率_"]),
        ("，", []),
        (" ", []),
        ("", []),
        ("\x00", []),
        ("a+b", ["a__", "b__"]),
        ('say"hi', ["say", "hi_"]),
        ("(x)", ["x__"]),
        ("c++", ["c__"]),
        ("0", ["0__"]),
        ("ab", ["ab_"]),
    ],
)
def test_normalize_single_token(token, expected):
    assert normalize_tokens([token], DEFAULT_MIN_TOKEN_SIZE) == expected


def test_normalization_honours_configured_min_token_size():
    assert normalize_tokens(["汇率", "汇"], 2) == ["汇率", "汇_"]
    assert normalize_tokens(["汇率"], 1) == ["汇率"]


def test_index_text_is_space_separated_and_keeps_duplicates():
    # 词数口径同进程内全文实现：不去重，重复词各计一次。
    store = make_store()
    cursor = BatchCursor()
    bind_cursor(store, cursor)
    store.insert(SCOPE, [Document(id="d1", text="汇率 汇率 上涨")])
    assert calls(cursor, "insert into")[0][1][7] == "汇率_ 汇率_ 上涨_"


@pytest.mark.parametrize(
    ("raw_tokens", "expected"),
    [
        # InnoDB 只认下划线与字母/数字：% . # @ 等都是分隔符，必须先切段。
        (["50%"], ["50_"]),
        (["3.5%"], ["3__", "5__"]),
        (["C#"], ["C__"]),
        (["a@b.com"], ["a__", "b__", "com"]),
        (["v1.2"], ["v1_", "2__"]),
        (["汇率", "上升"], ["汇率_", "上升_"]),
        (["，", "。"], []),  # 纯标点仍丢弃
        ([], []),
    ],
)
def test_normalize_tokens_splits_on_non_word_characters(raw_tokens, expected):
    """切段后才能送进 MATCH：不切段时 ``MATCH('50%')`` / ``MATCH('a@b')`` 实测失效。"""
    assert normalize_tokens(raw_tokens, DEFAULT_MIN_TOKEN_SIZE) == expected


def test_normalize_tokens_never_emits_boolean_syntax_or_non_word_chars():
    hazards = ["+-~<>()\"*", "a@b", "x(y)", "50%", 'say"hi']
    tokens = normalize_tokens(hazards, DEFAULT_MIN_TOKEN_SIZE)
    assert all(ch not in "".join(tokens) for ch in '@%()"*+-~<>')


# -- 注册与装配 ------------------------------------------------------------------- #


@pytest.mark.parametrize("dialect", DIALECTS)
def test_registered_factory_is_lazy_and_validates_required_parameters(dialect, monkeypatch):
    register_backends()
    assert dialect in FulltextProducer.known()
    with pytest.raises(ValidationError, match="dsn"):
        FulltextProducer.build(dialect, {}, AssemblyContext())
    store = FulltextProducer.build(
        dialect,
        {"dsn": dsn_for(dialect), "auto_create_schema": "false", "pool_timeout": 0.25},
        AssemblyContext(),
    )
    assert isinstance(store, MySQLFulltextStore)
    assert store.connection_budget() == 8
    assert store.resource_descriptor() == "example.invalid:3306/memory/agent_memory_fulltext"
    assert "secret" not in store.resource_descriptor()
    cursor = record_schema(monkeypatch, dialect, {"select table_name": []})
    with pytest.raises(ValidationError, match="auto_create_schema"):
        store.health()
    assert not calls(cursor, "create table")
    assert store.store_type().value == "fulltext"
    assert StoreCapability.RESOURCE_DESCRIPTOR in store.capabilities()
    assert StoreCapability.SHARD_PREFILTER in store.capabilities()
    assert StoreCapability.UNIT_RECORD_LOOKUP in store.capabilities()


@pytest.mark.parametrize(
    ("dialect", "name"),
    [("mysql", "MySQLFulltextStore"), ("mariadb", "MariaDBFulltextStore")],
)
def test_backend_info_names_dialect(dialect, name):
    assert make_store(dialect).backend_info() == (name, None)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_builder_reports_at_rest_location(dialect):
    register_backends()
    assert FulltextProducer.inspect_config(
        dialect, "at_rest_locations", {"dsn": dsn_for(dialect)}
    ) == {"dsn": dsn_for(dialect)}


def test_builder_accepts_inline_tokenizer_mapping():
    register_backends()
    store = FulltextProducer.build(
        "mysql", {"dsn": dsn_for("mysql"), "tokenizer": {"target": "whitespace"}}, AssemblyContext()
    )
    cursor = BatchCursor()
    bind_cursor(store, cursor)
    store.insert(SCOPE, [Document(id="d1", text="汇率 BOND")])
    assert calls(cursor, "insert into")[0][1][7] == "汇__ 率__ bond"


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    "kwargs",
    [
        {"min_token_size": 0},
        {"min_token_size": -1},
        {"min_token_size": True},
        {"min_token_size": 2.5},
        {"min_token_size": 17},
        {"candidate_limit": 0},
        {"candidate_limit": 100_001},
        {"pool_min_size": 10, "pool_max_size": 2},
        {"pool_timeout": -1},
        {"connect_timeout": float("inf")},
        {"pool_ping_idle_seconds": -1},
        {"ssl_verify": True},
        {"table": "a" * 65},
        {"dialect": "sqlite"},
    ],
)
def test_invalid_configuration_fails_before_connection(dialect, kwargs):
    if kwargs.get("dialect") is not None:
        # 非法 dialect 单独构造（kwargs 里的 dialect 会与位置参数冲突）。
        with pytest.raises(ValidationError):
            make_store(**{**kwargs, "dsn": dsn_for(dialect), "tokenizer": WhitespaceTokenizer()})
        return
    with pytest.raises(ValidationError):
        make_store(dialect, **kwargs)


# -- schema DDL 与预存表校验 ---------------------------------------------------------- #


def record_schema(monkeypatch, dialect, overrides=None):
    """用指定的数据库目录响应，驱动公开 health() 的首次连接和建表路径。"""
    version = "11.8.8-MariaDB" if dialect == "mariadb" else "8.4.13"
    comment = "MariaDB Server" if dialect == "mariadb" else "MySQL Community Server"
    metadata = ("longtext", "NO", "utf8mb4") if dialect == "mariadb" else ("json", "NO", None)
    primary = ("scope_org", "scope_space", "scope_user", "scope_agent", "scope_session", "id")
    columns = (*primary, "text", "tokens_text", "metadata")
    ddl = "CREATE TABLE t (\n  `metadata` longtext NOT NULL CHECK (json_valid(`metadata`))\n)"
    catalog = {
        "select version()": (version, comment, 0, "memory", "agent_memory_fulltext"),
        "select table_name": [("agent_memory_fulltext",)],
        "select column_name from information_schema.columns": [(name,) for name in columns],
        "s.index_name = 'primary'": [
            (name, None, COLLATIONS[dialect], "varchar", 165 if name == "id" else 120)
            for name in primary
        ],
        "select engine": ("InnoDB",),
        "column_name = 'metadata'": metadata,
        "column_name in ('text', 'tokens_text')": [
            ("text", "longtext", "NO", "utf8mb4"), ("tokens_text", "mediumtext", "NO", "utf8mb4"),
        ],
        "show create table": ("agent_memory_fulltext", ddl),
        "index_type = 'fulltext'": [("ft_tokens_text", "tokens_text", 1)],
        "@@innodb_ft_max_token_size": (3, 84),
    }
    cursor = RoutedCursor(catalog | (overrides or {}))
    driver = SimpleNamespace(connect=Mock(return_value=RecordingConnection(cursor)))
    monkeypatch.setitem(sys.modules, "pymysql", driver)
    monkeypatch.setitem(sys.modules, "pymysql.constants", SimpleNamespace(
        CLIENT=SimpleNamespace(FOUND_ROWS=2)
    ))
    return cursor


@pytest.mark.parametrize("dialect", DIALECTS)
def test_schema_ddl_has_fulltext_index_on_pre_tokenised_column(dialect, monkeypatch):
    store = make_store(dialect)
    cursor = record_schema(monkeypatch, dialect, {"select table_name": []})
    store.health()
    table_sql, _ = calls(cursor, "create table")[0]
    assert table_sql.startswith("create table if not exists `memory`.`agent_memory_fulltext` (")
    assert "id varchar(165) not null" in table_sql
    assert "text longtext not null" in table_sql
    # TEXT 的 65535 字节在约 2 万汉字处溢出（实测 1406），预分词列必须是 MEDIUMTEXT。
    assert "tokens_text mediumtext not null" in table_sql
    assert "metadata json not null" in table_sql
    assert "fulltext key ft_tokens_text (tokens_text)" in table_sql
    # 唯一随方言变化的 DDL 片段是表级 collation。
    assert f"collate={COLLATIONS[dialect]}" in table_sql
    assert "ngram" not in table_sql  # MariaDB 无 ngram parser，实现统一走默认 parser
    assert (
        "primary key (scope_org, scope_space, scope_user, scope_agent, scope_session, id)"
        in table_sql
    )


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(
    "index_rows", [[], [("ft_both", "tokens_text", 1), ("ft_both", "text", 2)]]
)
def test_existing_table_requires_single_column_fulltext_index(dialect, index_rows, monkeypatch):
    cursor = record_schema(monkeypatch, dialect, {"index_type = 'fulltext'": index_rows})
    with pytest.raises(ValidationError, match="1191"):
        make_store(dialect, auto_create_schema=False).health()
    sql, params = calls(cursor, "select index_name, column_name, seq_in_index")[0]
    assert "index_type = 'fulltext'" in sql and "column_name" in sql
    assert params == ("memory", "memory", "agent_memory_fulltext", "agent_memory_fulltext")


@pytest.mark.parametrize("dialect", DIALECTS)
def test_existing_fulltext_schema_passes_health_check(dialect, monkeypatch):
    cursor = record_schema(monkeypatch, dialect)
    make_store(dialect, auto_create_schema=False).health()
    assert calls(cursor, "select @@innodb_ft_min_token_size")
    assert not calls(cursor, "create table")
    show_create = calls(cursor, "show create table")
    if dialect == "mariadb":
        assert show_create == [("show create table `memory`.`agent_memory_fulltext`", ())]
    else:
        assert not show_create


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("column", ["text", "tokens_text"])
def test_preexisting_fulltext_columns_require_utf8mb4(dialect, column, monkeypatch):
    rows = [
        (name, kind, "NO", "utf8mb3" if name == column else "utf8mb4")
        for name, kind in (("text", "longtext"), ("tokens_text", "mediumtext"))
    ]
    record_schema(monkeypatch, dialect, {"column_name in ('text', 'tokens_text')": rows})
    with pytest.raises(ValidationError, match=rf"{column}.*utf8mb4"):
        make_store(dialect, auto_create_schema=False).health()


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize(("kind", "nullable"), [("mediumtext", "NO"), ("longtext", "YES")])
def test_preexisting_body_requires_longtext_not_null(dialect, kind, nullable, monkeypatch):
    rows = [
        ("text", kind, nullable, "utf8mb4"),
        ("tokens_text", "mediumtext", "NO", "utf8mb4"),
    ]
    record_schema(monkeypatch, dialect, {"column_name in ('text', 'tokens_text')": rows})
    with pytest.raises(ValidationError, match="text must be LONGTEXT NOT NULL"):
        make_store(dialect, auto_create_schema=False).health()


@pytest.mark.parametrize("dialect", DIALECTS)
def test_padding_cannot_exceed_server_maximum(dialect, monkeypatch):
    record_schema(monkeypatch, dialect, {"@@innodb_ft_max_token_size": (3, 10)})
    make_store(dialect, min_token_size=10).health()
    with pytest.raises(ValidationError, match="innodb_ft_max_token_size=10"):
        make_store(dialect, min_token_size=11).health()


@pytest.mark.parametrize(
    ("dialect", "column"),
    [
        ("mysql", ("json", "YES")),
        ("mysql", ("text", "NO")),
        ("mysql", ("longtext", "NO")),
        ("mariadb", ("longtext", "YES")),
        ("mariadb", ("text", "NO")),
    ],
)
def test_preexisting_metadata_column_must_be_json_not_null(dialect, column, monkeypatch):
    record_schema(monkeypatch, dialect, {"column_name = 'metadata'": (*column, "utf8mb4")})
    with pytest.raises(ValidationError, match="JSON NOT NULL"):
        make_store(dialect, auto_create_schema=False).health()


def test_mariadb_metadata_requires_utf8mb4(monkeypatch):
    column = ("longtext", "NO", "latin1")
    record_schema(monkeypatch, "mariadb", {"column_name = 'metadata'": column})
    with pytest.raises(ValidationError, match="metadata must use utf8mb4"):
        make_store("mariadb", auto_create_schema=False).health()


def test_mariadb_longtext_metadata_without_json_valid_check_is_rejected(monkeypatch):
    ddl = "CREATE TABLE t (\n  `metadata` longtext NOT NULL\n)"
    cursor = record_schema(monkeypatch, "mariadb", {"show create table": ("t", ddl)})
    with pytest.raises(ValidationError, match="json_valid"):
        make_store("mariadb", auto_create_schema=False).health()
    assert calls(cursor, "show create table") == [
        ("show create table `memory`.`agent_memory_fulltext`", ()),
    ]


# -- 写入路径 ---------------------------------------------------------------------- #


@pytest.mark.parametrize("dialect", DIALECTS)
def test_insert_binds_pre_tokenised_text_and_metadata_json(dialect):
    store = make_store(dialect)
    cursor = BatchCursor()
    bind_cursor(store, cursor)
    store.insert(
        SCOPE, [Document(id="d1", text="汇率 上涨 存款保险", metadata={"unit_id": "mem1"})]
    )
    insert_sql, params = calls(cursor, "insert into")[0]
    assert "(scope_org, scope_space, scope_user, scope_agent, scope_session, " in insert_sql
    assert "id, text, tokens_text, metadata)" in insert_sql
    assert params == (
        *SCOPE_PARAMS,
        "d1",
        "汇率 上涨 存款保险",
        "汇率_ 上涨_ 存款保险",
        '{"unit_id":"mem1"}',
    )


@pytest.mark.parametrize("dialect", DIALECTS)
def test_insert_duplicate_key_is_reported_as_conflict(dialect):
    store = make_store(dialect)
    cursor = BatchCursor(failures={"insert into": RuntimeError(1062, "duplicate")})
    bind_cursor(store, cursor)
    with pytest.raises(ConflictError):
        store.insert(SCOPE, [Document(id="d1", text="汇率")])


@pytest.mark.parametrize("dialect", DIALECTS)
def test_insert_batch_with_duplicate_ids_is_conflict(dialect):
    store = make_store(dialect)
    cursor = BatchCursor()
    bind_cursor(store, cursor)
    with pytest.raises(ConflictError, match="duplicate document ids"):
        store.insert(SCOPE, [Document(id="d1", text="汇率"), Document(id="d1", text="利率")])
    assert cursor.calls == []


@pytest.mark.parametrize("dialect", DIALECTS)
def test_update_batch_with_duplicate_ids_is_validation_error(dialect):
    store = make_store(dialect)
    cursor = BatchCursor()
    bind_cursor(store, cursor)
    with pytest.raises(ValidationError, match="duplicate document ids"):
        store.update(SCOPE, [Document(id="d1", text="汇率"), Document(id="d1", text="利率")])
    assert cursor.calls == []


@pytest.mark.parametrize("dialect", DIALECTS)
def test_update_missing_document_is_not_found(dialect):
    store = make_store(dialect)
    cursor = RecordingCursor(rowcounts=[0])
    bind_cursor(store, cursor)
    with pytest.raises(NotFoundError):
        store.update(SCOPE, [Document(id="missing", text="汇率")])


@pytest.mark.parametrize("dialect", DIALECTS)
def test_update_rewrites_pre_tokenised_column(dialect):
    store = make_store(dialect)
    cursor = RecordingCursor(rowcounts=[1])
    bind_cursor(store, cursor)
    store.update(SCOPE, [Document(id="d1", text="利率 下调", metadata={"k": "v"})])
    update_sql, params = calls(cursor, "update")[0]
    assert "set text = %s, tokens_text = %s, metadata = %s" in update_sql
    assert params == ("利率 下调", "利率_ 下调_", '{"k":"v"}', *SCOPE_PARAMS, "d1")


@pytest.mark.parametrize("dialect", DIALECTS)
def test_document_text_with_nul_is_rejected_before_connection(dialect):
    store = make_store(dialect)
    cursor = BatchCursor()
    bind_cursor(store, cursor)
    with pytest.raises(ValidationError, match="NUL"):
        store.insert(SCOPE, [Document(id="d1", text="has\x00nul")])
    assert cursor.calls == []


@pytest.mark.parametrize("dialect", DIALECTS)
def test_blank_text_is_stored_with_an_empty_pre_tokenised_column(dialect):
    # 现状：空白文本不被拒，tokens_text 为空，写入后不会被全文检索命中。
    store = make_store(dialect)
    cursor = BatchCursor()
    bind_cursor(store, cursor)
    store.insert(SCOPE, [Document(id="d1", text="   ")])
    assert calls(cursor, "insert into")[0][1][7] == ""


@pytest.mark.parametrize("dialect", DIALECTS)
def test_empty_batches_touch_no_connection(dialect):
    store = make_store(dialect)
    cursor = RecordingCursor()
    bind_cursor(store, cursor)
    store.insert(SCOPE, [])
    store.update(SCOPE, [])
    store.delete(SCOPE, [])
    assert store.get(SCOPE, []) == []
    assert store.record_ids_for_units(SCOPE, []) == {}
    assert cursor.calls == []


# -- 检索路径 ---------------------------------------------------------------------- #


@pytest.mark.parametrize("dialect", DIALECTS)
def test_search_combines_scope_filter_and_match_then_ranks_in_application(dialect):
    store = make_store(dialect)
    rows = [
        ("d2", "存款_ 利率_ 下调_ 汇率_", "{}"),  # 1/4
        ("d1", "今天_ 银行_ 汇率_ 上涨_", "{}"),  # 1/4，id 在前
        ("d3", "汇率_ 汇率_ 汇率_", "{}"),  # 重复词各计一次：3/3
        ("d4", "外汇_ 牌价_", "{}"),  # 未命中查询词：得 0 分，不出现
    ]
    cursor = RecordingCursor(batches=[rows])
    bind_cursor(store, cursor)
    hits = store.search(
        SCOPE,
        TextQuery(text="汇率 的", top_k=2, filters=FilterClause("unit_type", FilterOp.EQ, "fact")),
    )
    assert [(hit.id, hit.score) for hit in hits] == [("d3", 1.0), ("d1", 0.25)]
    select_sql, params = calls(cursor, "select id, tokens_text")[0]
    assert "match(tokens_text) against(%s in boolean mode)" in select_sql
    assert "json_extract(metadata" in select_sql
    assert (
        "order by match(tokens_text) against(%s in boolean mode) desc, id asc, "
        "scope_org, scope_space, scope_user, scope_agent, scope_session limit %s"
        in select_sql
    )
    # 停用词「的」不进查询；表达式整体作为一个参数绑定，不给词加 + 前缀（保持 OR 召回）。
    assert "汇率_" in params and "的__" not in params
    assert params.count("汇率_") == 2 and params[-1] == 1000


@pytest.mark.parametrize("dialect", DIALECTS)
def test_blank_or_stopword_only_query_never_reaches_the_database(dialect):
    store = make_store(dialect)
    cursor = RecordingCursor()
    bind_cursor(store, cursor)
    assert store.search(SCOPE, TextQuery(text="的 了", top_k=5)) == []
    assert store.recall(SCOPE, TextQuery(text="   ", top_k=5)) == []
    assert cursor.calls == []


@pytest.mark.parametrize("dialect", DIALECTS)
def test_query_of_pure_punctuation_returns_nothing(dialect):
    store = make_store(dialect)
    cursor = RecordingCursor()
    bind_cursor(store, cursor)
    assert store.search(SCOPE, TextQuery(text="，。！", top_k=5)) == []
    assert cursor.calls == []


@pytest.mark.parametrize("dialect", DIALECTS)
def test_document_without_tokens_is_skipped_by_ranking(dialect):
    store = make_store(dialect)
    cursor = RecordingCursor(batches=[[("d1", "", "{}")]])
    bind_cursor(store, cursor)
    assert store.search(SCOPE, TextQuery(text="汇率", top_k=5)) == []


@pytest.mark.parametrize("dialect", DIALECTS)
def test_recall_returns_metadata_and_search_does_not_fetch_it(dialect):
    store = make_store(dialect)
    cursor = RecordingCursor(batches=[[("d1", "汇率_", '{"unit_id":"mem1"}')]])
    bind_cursor(store, cursor)
    hit = store.recall(SCOPE, TextQuery(text="汇率", top_k=5), output_fields=["metadata"])[0]
    assert hit.id == "d1" and hit.metadata == {"unit_id": "mem1"}
    assert "select id, tokens_text, metadata from" in cursor.calls[0][0]

    cursor = RecordingCursor(batches=[[("d1", "汇率_")]])
    bind_cursor(store, cursor)
    assert store.search(SCOPE, TextQuery(text="汇率", top_k=5)) != []
    assert "select id, tokens_text from" in cursor.calls[0][0]


@pytest.mark.parametrize(
    ("dialect", "expected"),
    [
        # 数值范围两方言同形；布尔与数组包含按方言分派。
        ("mysql", "CAST(%s AS JSON) MEMBER OF (JSON_EXTRACT(metadata, %s))"),
        ("mariadb", "JSON_TABLE(JSON_EXTRACT(metadata, %s), '$[*]'"),
    ],
)
def test_contains_sql_shape_is_dialect_specific(dialect, expected):
    store = make_store(dialect)
    cursor = RecordingCursor(batches=[[]])
    bind_cursor(store, cursor)
    store.search(
        SCOPE, TextQuery(text="汇率", top_k=5, filters=FilterClause("tags", FilterOp.CONTAINS, "a"))
    )
    select_sql = cursor.calls[0][0]
    assert expected.lower() in select_sql
    assert "= 'array'" in select_sql


@pytest.mark.parametrize("dialect", DIALECTS)
def test_numeric_range_uses_json_native_types(dialect):
    """类型白名单两方言一致，且覆盖 MySQL 的 'UNSIGNED INTEGER'；比较形式按方言分派。"""
    store = make_store(dialect)
    cursor = RecordingCursor(batches=[[]])
    bind_cursor(store, cursor)
    store.search(
        SCOPE,
        TextQuery(text="汇率", top_k=5, filters=FilterClause("score", FilterOp.GT, 8)),
    )
    select_sql = cursor.calls[0][0]
    assert "json_type(json_extract(metadata, %s)) in" in select_sql
    # epoch 毫秒在 MySQL 上被 JSON_TYPE 报成 UNSIGNED INTEGER；漏掉该名会静默丢谓词。
    assert "'unsigned integer'" in select_sql
    if dialect == "mysql":
        # MySQL 的原生数值参数比较走 JSON 类型系统，逐位精确。
        assert "json_extract(metadata, %s) > %s" in select_sql
        assert "json_normalize" not in select_sql
    else:
        # MariaDB 会把 JSON 数字与数值参数一起降级成 double（2^53+1 命中 2^53），
        # 范围比较必须走 JSON_NORMALIZE 的指数/尾数逐位比较。
        assert "json_normalize" in select_sql
        assert "json_extract(metadata, %s) > %s" not in select_sql


@pytest.mark.parametrize(
    ("dialect", "expected"),
    [
        ("mysql", "json_extract(metadata, %s) = %s"),
        ("mariadb", "json_equals(json_extract(metadata, %s), %s)"),
    ],
)
def test_numeric_equality_form_is_dialect_specific(dialect, expected):
    """MariaDB 的等值不能绑原生数值（会降级成 double），MySQL 则必须绑原生数值。"""
    store = make_store(dialect)
    cursor = RecordingCursor(batches=[[]])
    bind_cursor(store, cursor)
    store.search(
        SCOPE,
        TextQuery(text="汇率", top_k=5, filters=FilterClause("score", FilterOp.EQ, 2**53 + 1)),
    )
    select_sql, params = cursor.calls[0]
    assert expected in select_sql
    if dialect == "mysql":
        assert 2**53 + 1 in params
    else:
        assert str(2**53 + 1) in params


# -- 点查 / 删除 / 单元反查 ----------------------------------------------------------- #


@pytest.mark.parametrize("dialect", DIALECTS)
def test_get_decodes_metadata_json(dialect):
    store = make_store(dialect)
    cursor = RecordingCursor(batches=[[("d1", "汇率", '{"unit_id":"mem1"}')]])
    bind_cursor(store, cursor)
    got = store.get(SCOPE, ["d1"])
    assert got == [Document(id="d1", text="汇率", metadata={"unit_id": "mem1"})]
    select_sql, params = calls(cursor, "select id, text, metadata")[0]
    assert "id in (%s)" in select_sql and params == (*SCOPE_PARAMS, "d1")


@pytest.mark.parametrize("dialect", DIALECTS)
def test_delete_is_scoped(dialect):
    store = make_store(dialect)
    cursor = RecordingCursor()
    bind_cursor(store, cursor)
    store.delete(SCOPE, ["d1", "d2"])
    delete_sql, params = calls(cursor, "delete from")[0]
    assert "id in (%s, %s)" in delete_sql and params == (*SCOPE_PARAMS, "d1", "d2")


@pytest.mark.parametrize("dialect", DIALECTS)
def test_record_ids_for_units_groups_by_unit_id(dialect):
    store = make_store(dialect)
    cursor = RecordingCursor(batches=[[("r1", "unit-9"), ("r2", "unit-9")]])
    bind_cursor(store, cursor)
    assert store.record_ids_for_units(SCOPE, ["unit-9"]) == {"unit-9": ["r1", "r2"]}
    select_sql, params = calls(cursor, "select id,")[0]
    # 键名与值都走绑定参数，不内联进 SQL 文本（同向量端口的注入面约定）。
    assert "json_extract(metadata" in select_sql and "unit_id" not in select_sql
    assert params.count('$."unit_id"') == 3
    assert params[-1] == "unit-9" and params[1:6] == SCOPE_PARAMS
