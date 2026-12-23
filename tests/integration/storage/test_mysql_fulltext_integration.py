# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MySQL/MariaDB fulltext 真库契约。

用 ``MARIADB_TEST_DSN`` 指向 MariaDB 隔离库、``MYSQL_TEST_DSN`` 指向 MySQL 隔离库；
两者都未设置时整组跳过（同其它 MySQL/MariaDB 集成测试的门控口径）。两个方言共用
同一组断言：除建表排序规则外行为必须一致。
"""

from __future__ import annotations

import os
import uuid
from contextlib import closing
from dataclasses import replace
from urllib.parse import urlsplit, urlunsplit

import pytest

from jiuwen_memory.common.errors import NotFoundError, ValidationError
from jiuwen_memory.common.type_def import FilterClause, FilterGroup, FilterLogic, FilterOp
from jiuwen_memory.storage.fulltext_impl.mysql_fulltext import MySQLFulltextStore
from jiuwen_memory.storage.types import Document, TextQuery
from tests.integration.storage.mysql_it_common import SCOPE

MYSQL_DSN = os.environ.get("MYSQL_TEST_DSN", "")
MARIADB_DSN = os.environ.get("MARIADB_TEST_DSN", "")
MARIADB_ADMIN_DSN = os.environ.get("MARIADB_TEST_ADMIN_DSN", "")
CASES = [
    (dialect, dsn)
    for dialect, dsn in (("mysql", MYSQL_DSN), ("mariadb", MARIADB_DSN))
    if dsn
]
pytestmark = pytest.mark.integration
# 两个 DSN 都未设置时不必展开参数化，直接在模块级跳过并给出原因。
requires_dsn = pytest.mark.skipif(
    not CASES, reason="MYSQL_TEST_DSN / MARIADB_TEST_DSN 均未设置，跳过多方言 fulltext 真库验证"
)


class WhitespaceTokenizer:
    """Deterministic stand-in for jieba: splits on whitespace only."""

    @staticmethod
    def tokenize(text: str) -> list[str]:
        return text.split()


@pytest.fixture(name="server", params=CASES, ids=[case[0] for case in CASES])
def server_fixture(request):
    return request.param


@pytest.fixture(name="table")
def table_fixture():
    return "it_ft_" + uuid.uuid4().hex


@pytest.fixture
def store(server, table):
    dialect, dsn = server
    instance = MySQLFulltextStore(
        dsn=dsn, dialect=dialect, tokenizer=WhitespaceTokenizer(), table=table
    )
    try:
        instance.health()
        yield instance
    finally:
        try:
            with instance.transaction() as cursor:
                cursor.execute(f"DROP TABLE IF EXISTS `{table}`")
        finally:
            instance.close()


def document(doc_id: str, text: str, lifecycle: str = "ACTIVE", **metadata) -> Document:
    """构造与索引构建器同形的 metadata：扁平键、带命名空间、顶层带 lifecycle。"""
    fields = {"unit_id": f"u-{doc_id}", "lifecycle": lifecycle}
    fields.update({f"user_metadata.{key}": value for key, value in metadata.items()})
    return Document(id=doc_id, text=text, metadata=fields)


@requires_dsn
def test_chinese_two_character_words_round_trip(store):
    """两字中文词经 _pad 规范化后可被索引和召回——这是预分词列存在的理由。"""
    store.insert(SCOPE, [document("d1", "汇率 上升 存款"), document("d2", "利率 下降 债券")])
    hits = store.search(SCOPE, TextQuery(text="汇率", top_k=10))
    assert [hit.id for hit in hits] == ["d1"]


@requires_dsn
def test_search_ranks_by_token_overlap(store):
    store.insert(
        SCOPE,
        [
            document("d1", "汇率 上升 存款"),  # 1/3
            document("d2", "汇率 汇率 汇率"),  # 3/3
            document("d3", "债券 到期"),  # 0，不出现
        ],
    )
    hits = store.search(SCOPE, TextQuery(text="汇率", top_k=10))
    assert [(hit.id, round(hit.score, 4)) for hit in hits] == [("d2", 1.0), ("d1", round(1 / 3, 4))]


@requires_dsn
@pytest.mark.parametrize("candidate_limit", [1, 2])
def test_parent_scope_ties_return_consistent_metadata(store, server, table, candidate_limit):
    dialect, dsn = server
    for session in ("b", "a"):
        store.insert(replace(SCOPE, session=session), [
            document("shared", "汇率", session=session),
        ])
    store.insert(SCOPE, [document("other", "存款")])
    with closing(MySQLFulltextStore(
        dsn=dsn, dialect=dialect, table=table, tokenizer=WhitespaceTokenizer(),
        auto_create_schema=False, candidate_limit=candidate_limit,
    )) as reader:
        hits = reader.recall(
            replace(SCOPE, session=""), TextQuery(text="汇率", top_k=1), output_fields=["metadata"]
        )
    assert [(hit.id, hit.metadata["user_metadata.session"]) for hit in hits] == [("shared", "a")]


@requires_dsn
def test_recall_returns_metadata_in_the_same_request(store):
    store.insert(SCOPE, [document("d1", "汇率 上升", score=5)])
    hits = store.recall(SCOPE, TextQuery(text="汇率", top_k=10), output_fields=["metadata"])
    assert hits[0].metadata["unit_id"] == "u-d1"
    assert hits[0].metadata["user_metadata.score"] == 5


@requires_dsn
@pytest.mark.parametrize("query", ["50%", "3.5%", "3.5"])
def test_percent_bearing_tokens_are_searchable(store, query):
    """
    ``%`` 不是 InnoDB 词字符：不切段时 ``MATCH('50%')`` 实测零召回。

    写入与查询两侧都先按词字符切段再补 ``_``，``50%`` → ``50_`` 才真正进索引。
    """
    store.insert(SCOPE, [document("growth", "增长 50% 以上，毛利率 3.5%")])
    assert [hit.id for hit in store.search(SCOPE, TextQuery(text=query, top_k=10))] == ["growth"]


@requires_dsn
def test_tokens_with_mail_style_at_sign_do_not_break_the_query(store):
    """带 ``@`` 的原始 token 在布尔模式下是语法错误（1064）；切段后应为普通词。"""
    store.insert(SCOPE, [document("mail", "联系我 a@b.com")])
    assert [hit.id for hit in store.search(SCOPE, TextQuery(text="汇率 a@b.com", top_k=10))] == [
        "mail"
    ]


@requires_dsn
def test_composite_fulltext_index_is_rejected_at_assembly(store, server, table):
    """MATCH(tokens_text) requires a single-column full-text index."""
    dialect, dsn = server
    with store.transaction() as cursor:
        cursor.execute(f"ALTER TABLE `{table}` DROP INDEX ft_tokens_text")
        cursor.execute(f"ALTER TABLE `{table}` ADD FULLTEXT KEY ft_both (tokens_text, text)")
    with closing(
        MySQLFulltextStore(
            dsn=dsn, dialect=dialect, tokenizer=WhitespaceTokenizer(),
            table=table, auto_create_schema=False,
        )
    ) as existing:
        with pytest.raises(ValidationError, match="1191"):
            existing.health()


@requires_dsn
def test_scope_isolation(store):
    other = replace(SCOPE, org="other")
    store.insert(SCOPE, [document("d1", "汇率 上升")])
    store.insert(other, [document("d1", "汇率 下跌")])
    assert [hit.id for hit in store.search(other, TextQuery(text="下跌", top_k=10))] == ["d1"]
    assert [hit.id for hit in store.search(SCOPE, TextQuery(text="下跌", top_k=10))] == []


@requires_dsn
def test_lifecycle_and_epoch_millisecond_predicates(store, table):
    """生产路径的系统谓词：lifecycle 等值集合 + t_event 毫秒（含 2^53 边界）。"""
    store.insert(
        SCOPE,
        [
            document("active", "汇率 上升"),
            document("forgotten", "汇率 下跌", lifecycle="FORGOTTEN"),
            document("big", "汇率 平稳"),
        ],
    )
    # 覆盖 epoch 毫秒谓词：MySQL 报 UNSIGNED INTEGER，MariaDB 报 INTEGER。
    statement = (
        f"UPDATE `{table}` "
        "SET metadata = JSON_SET(metadata, '$.\"system_metadata.t_event\"', %s) "
        "WHERE id = %s"
    )
    with store.transaction() as cursor:
        for doc_id, value in (("active", 1700000000000), ("big", 9007199254740993)):
            cursor.execute(statement, (value, doc_id))

    def ids(filters):
        return sorted(
            hit.id for hit in store.search(SCOPE, TextQuery(text="汇率", top_k=10, filters=filters))
        )

    active = FilterClause("lifecycle", FilterOp.EQ, "ACTIVE")
    assert ids(active) == ["active", "big"]
    window = FilterGroup(
        FilterLogic.AND,
        [
            active,
            FilterClause("system_metadata.t_event", FilterOp.GTE, 1700000000000),
        ],
    )
    assert ids(window) == ["active", "big"]
    # 2^53 以上整数仍精确比较（不走 double 截断）。
    beyond = FilterClause("system_metadata.t_event", FilterOp.GT, 9007199254740992)
    assert ids(beyond) == ["big"]


@requires_dsn
def test_subnormal_numbers_do_not_collapse_to_zero(store, table):
    """
    次正规数在 MariaDB 裸比较下会与 0 相等，等值必须走方言分派后仍能区分。

    实测（MariaDB 11.8.8）：直接 ``JSON 值 = 0`` 会同时命中 ``1e-320`` 与 ``0`` 两行。
    等值编译改走 ``JSON_EQUALS`` 后两值可分；本用例锁住该行为，防止回退。
    """
    store.insert(
        SCOPE,
        [
            document("tiny", "汇率 微小"),
            document("zero", "汇率 归零"),
            document("big53", "汇率 大数"),
        ],
    )
    statement = (
        f"UPDATE `{table}` "
        "SET metadata = JSON_SET(metadata, '$.\"system_metadata.t_event\"', %s) "
        "WHERE id = %s"
    )
    with store.transaction() as cursor:
        for doc_id, value in (("tiny", 1e-320), ("zero", 0), ("big53", 9007199254740993)):
            cursor.execute(statement, (value, doc_id))

    def hit_ids(value):
        query = TextQuery(
            text="汇率",
            top_k=10,
            filters=FilterClause("system_metadata.t_event", FilterOp.EQ, value),
        )
        return sorted(hit.id for hit in store.search(SCOPE, query))

    assert hit_ids(0) == ["zero"], "0 不应命中次正规数（MariaDB 裸比较会误命中）"
    assert hit_ids(1e-320) == ["tiny"]
    assert hit_ids(9007199254740993) == ["big53"]
    # 2^53 与 2^53+1 必须可分。
    assert hit_ids(9007199254740992) == []


@requires_dsn
def test_update_rewrites_and_get_round_trips(store):
    store.insert(SCOPE, [document("d1", "汇率 上升")])
    store.update(SCOPE, [document("d1", "汇率 下跌")])
    assert [hit.id for hit in store.search(SCOPE, TextQuery(text="下跌", top_k=10))] == ["d1"]
    assert [hit.id for hit in store.search(SCOPE, TextQuery(text="上升", top_k=10))] == []
    assert store.get(SCOPE, ["d1"])[0].text == "汇率 下跌"


@requires_dsn
def test_delete_is_scoped_and_idempotent(store):
    store.insert(SCOPE, [document("d1", "汇率 上升"), document("d2", "利率 下降")])
    store.delete(SCOPE, ["d1"])
    store.delete(SCOPE, ["d1"])
    assert [hit.id for hit in store.search(SCOPE, TextQuery(text="汇率", top_k=10))] == []
    assert store.get(SCOPE, ["d1"]) == []


@requires_dsn
def test_record_ids_for_units_groups_by_unit_id(store):
    store.insert(SCOPE, [document("d1", "汇率 上升"), document("d2", "汇率 下跌")])
    found = store.record_ids_for_units(SCOPE, ["u-d1", "u-d2", "u-missing"])
    assert found == {"u-d1": ["d1"], "u-d2": ["d2"]}


@requires_dsn
def test_insert_duplicate_id_is_conflict(store):
    store.insert(SCOPE, [document("d1", "汇率 上升")])
    from jiuwen_memory.common.errors import ConflictError

    with pytest.raises(ConflictError):
        store.insert(SCOPE, [document("d1", "汇率 下跌")])


@requires_dsn
def test_preexisting_table_without_fulltext_index_is_rejected(store, server, table):
    dialect, dsn = server
    with store.transaction() as cursor:
        cursor.execute(f"ALTER TABLE `{table}` DROP INDEX ft_tokens_text")
    with closing(
        MySQLFulltextStore(
            dsn=dsn, dialect=dialect, tokenizer=WhitespaceTokenizer(),
            table=table, auto_create_schema=False,
        )
    ) as existing:
        with pytest.raises(ValidationError, match="1191"):
            existing.health()


@pytest.mark.skipif(not MARIADB_DSN, reason="requires an isolated MariaDB server")
def test_mariadb_metadata_check_must_belong_to_the_target_table():
    table = "it_ft_meta_" + uuid.uuid4().hex
    other = "it_ft_other_" + uuid.uuid4().hex
    options = {"dsn": MARIADB_DSN, "dialect": "mariadb", "tokenizer": WhitespaceTokenizer()}
    with closing(MySQLFulltextStore(table=table, **options)) as provisioner:
        try:
            with provisioner.transaction() as cursor:
                cursor.execute(f"CREATE TABLE `{other}` (metadata JSON NOT NULL)")
                cursor.execute(f"ALTER TABLE `{table}` MODIFY metadata LONGTEXT NOT NULL")
                cursor.execute(
                    f"ALTER TABLE `{table}` ADD CONSTRAINT metadata CHECK (LENGTH(metadata) > 0)"
                )

            with closing(
                MySQLFulltextStore(table=table, auto_create_schema=False, **options)
            ) as existing:
                with pytest.raises(ValidationError, match="json_valid"):
                    existing.health()
        finally:
            with provisioner.transaction() as cursor:
                cursor.execute(f"DROP TABLE IF EXISTS `{table}`, `{other}`")


@requires_dsn
def test_scope_limits_recall_and_point_operations(store):
    doc = document("same-id", "汇率 上升")
    store.insert(SCOPE, [doc])
    query = TextQuery(text="汇率", top_k=10)
    for dimension in ("org", "space", "user", "agent", "session"):
        other = replace(SCOPE, **{dimension: getattr(SCOPE, dimension) + " "})
        assert store.recall(other, query, output_fields=["metadata"]) == []
        assert store.get(other, [doc.id]) == []
        assert store.record_ids_for_units(other, ["u-same-id"]) == {}
        with pytest.raises(NotFoundError):
            store.update(other, [doc])
        store.delete(other, [doc.id])
        store.insert(other, [document(doc.id, "债券 到期", dimension=dimension)])

    parent = replace(SCOPE, session="")
    assert [hit.id for hit in store.recall(parent, query, output_fields=["metadata"])] == [doc.id]
    assert store.get(parent, [doc.id]) == []
    assert store.search(replace(SCOPE, space=""), query) == []
    assert store.get(SCOPE, [doc.id]) == [doc]


@requires_dsn
def test_typed_scalar_filters_and_nested_negation(store):
    store.insert(SCOPE, [
        document("true", "汇率", flag=True, label="Ab"),
        document("false", "汇率", flag=False, label="ab"),
        document("one", "汇率", flag=1, label="Ab "),
        document("zero", "汇率", flag=0, label=None),
        document("missing", "汇率"),
    ])

    def ids(expr):
        return {h.id for h in store.search(SCOPE, TextQuery(text="汇率", filters=expr))}

    flag = "user_metadata.flag"
    label = "user_metadata.label"
    enabled = FilterClause(flag, FilterOp.EQ, True)
    exact = FilterClause(label, FilterOp.EQ, "Ab")
    assert ids(enabled) == {"true"}
    assert ids(FilterClause(flag, FilterOp.NE, False)) == {"true", "one", "zero", "missing"}
    assert ids(FilterClause(flag, FilterOp.IN, [True, False])) == {"true", "false"}
    assert ids(FilterClause(flag, FilterOp.IN, [0, 1])) == {"zero", "one"}
    assert ids(exact) == {"true"}
    assert ids(FilterClause(label, FilterOp.NE, "Ab")) == {"false", "one", "zero", "missing"}
    assert ids(FilterClause(label, FilterOp.NOT_IN, ["Ab", "ab"])) == {"one", "zero", "missing"}
    either = FilterGroup(FilterLogic.OR, [enabled, FilterClause(label, FilterOp.EQ, "ab")])
    assert ids(FilterGroup(FilterLogic.NOT, [either])) == {"one", "zero", "missing"}


@requires_dsn
def test_numeric_ranges_across_zero(store):
    values = [-2, -0.75, -0.5, -0.05, 0, 0.05, 0.5, 0.75, 2]
    store.insert(SCOPE, [document(str(n), "汇率", n=n) for n in values])

    def ids(op, bound):
        clause = FilterClause("user_metadata.n", op, bound)
        return {h.id for h in store.search(SCOPE, TextQuery(text="汇率", filters=clause))}

    assert ids(FilterOp.LT, -0.5) == {"-2", "-0.75"}
    assert ids(FilterOp.GTE, -0.5) == {str(n) for n in values if n >= -0.5}
    assert ids(FilterOp.GT, 0) == {"0.05", "0.5", "0.75", "2"}
    assert ids(FilterOp.LTE, 0.5) == {str(n) for n in values if n <= 0.5}


@pytest.mark.skipif(not MARIADB_DSN, reason="requires an isolated MariaDB server")
def test_mariadb_rejects_latin1_metadata_with_valid_json_check():
    table = "it_ft_meta_" + uuid.uuid4().hex
    options = dict(dsn=MARIADB_DSN, dialect="mariadb", tokenizer=WhitespaceTokenizer(), table=table)
    with closing(MySQLFulltextStore(**options)) as admin:
        try:
            with admin.transaction() as cursor:
                cursor.execute(
                    f"ALTER TABLE `{table}` MODIFY metadata LONGTEXT CHARACTER SET latin1 "
                    "NOT NULL CHECK (json_valid(metadata))"
                )
            with closing(MySQLFulltextStore(auto_create_schema=False, **options)) as existing:
                with pytest.raises(ValidationError, match="metadata must use utf8mb4"):
                    existing.health()
        finally:
            with admin.transaction() as cursor:
                cursor.execute(f"DROP TABLE IF EXISTS `{table}`")


@requires_dsn
def test_contains_matches_only_top_level_array_members(store):
    store.insert(
        SCOPE,
        [
            document("direct", "汇率", tags=["finance"]),
            document("nested", "汇率", tags=[["finance"]]),
            document("scalar", "汇率", tags="finance"),
        ],
    )
    query = TextQuery(
        text="汇率",
        top_k=10,
        filters=FilterClause("user_metadata.tags", FilterOp.CONTAINS, "finance"),
    )
    assert [hit.id for hit in store.search(SCOPE, query)] == ["direct"]


@pytest.mark.skipif(not MARIADB_ADMIN_DSN, reason="requires MariaDB test admin DSN")
def test_mariadb_prebuilt_table_accepts_table_dml_account():
    name = "amft_" + uuid.uuid4().hex[:20]
    password = uuid.uuid4().hex
    options = {"dialect": "mariadb", "tokenizer": WhitespaceTokenizer(), "table": name}
    dsn = urlsplit(MARIADB_ADMIN_DSN)
    host_port = dsn.netloc.rpartition("@")[2]
    restricted_dsn = urlunsplit(dsn._replace(netloc=f"{name}:{password}@{host_port}"))
    with closing(MySQLFulltextStore(dsn=MARIADB_ADMIN_DSN, **options)) as admin:
        admin.health()
        with admin.transaction() as cursor:
            cursor.execute("SELECT DATABASE()")
            database = cursor.fetchone()[0].replace("`", "``")
            cursor.execute("CREATE USER %s@'%%' IDENTIFIED BY %s", (name, password))
        try:
            with admin.transaction() as cursor:
                cursor.execute(
                    f"GRANT SELECT, INSERT, UPDATE, DELETE ON `{database}`.`{name}` TO %s@'%%'",
                    (name,),
                )
            with closing(
                MySQLFulltextStore(dsn=restricted_dsn, auto_create_schema=False, **options)
            ) as restricted:
                restricted.health()
                restricted.insert(SCOPE, [document("record", "汇率")])
                assert [hit.id for hit in restricted.search(SCOPE, TextQuery(text="汇率"))] == [
                    "record"
                ]
        finally:
            with admin.transaction() as cursor:
                cursor.execute("DROP USER %s@'%%'", (name,))
                cursor.execute(f"DROP TABLE IF EXISTS `{name}`")


@requires_dsn
@pytest.mark.parametrize("dialect,dsn", CASES, ids=[case[0] for case in CASES])
def test_prebuilt_tokens_column_requires_mediumtext_capacity(dialect, dsn):
    table = "it_ft_width_" + uuid.uuid4().hex
    options = {"dsn": dsn, "dialect": dialect, "tokenizer": WhitespaceTokenizer(), "table": table}
    with closing(MySQLFulltextStore(**options)) as admin:
        try:
            with admin.transaction() as cursor:
                cursor.execute(f"ALTER TABLE `{table}` MODIFY tokens_text TEXT NOT NULL")
            with closing(MySQLFulltextStore(auto_create_schema=False, **options)) as existing:
                with pytest.raises(ValidationError, match="tokens_text.*MEDIUMTEXT"):
                    existing.health()
        finally:
            with admin.transaction() as cursor:
                cursor.execute(f"DROP TABLE IF EXISTS `{table}`")


@requires_dsn
@pytest.mark.parametrize("dialect,dsn", CASES, ids=[case[0] for case in CASES])
def test_configured_token_size_cannot_be_below_innodb_minimum(dialect, dsn):
    table = "it_ft_min_" + uuid.uuid4().hex
    options = {"dsn": dsn, "dialect": dialect, "tokenizer": WhitespaceTokenizer(), "table": table}
    with closing(MySQLFulltextStore(**options)) as admin:
        try:
            with admin.transaction() as cursor:
                cursor.execute("SELECT @@innodb_ft_min_token_size")
                server_min = cursor.fetchone()[0]
            if server_min <= 1:
                pytest.skip("server minimum must be at least two for a smaller valid setting")
            with closing(
                MySQLFulltextStore(
                    min_token_size=server_min - 1, auto_create_schema=False, **options
                )
            ) as existing:
                with pytest.raises(ValidationError, match="innodb_ft_min_token_size"):
                    existing.health()
        finally:
            with admin.transaction() as cursor:
                cursor.execute(f"DROP TABLE IF EXISTS `{table}`")


@requires_dsn
@pytest.mark.parametrize(
    ("definition", "error"),
    [
        ("text LONGTEXT CHARACTER SET latin1 NOT NULL", "text.*utf8mb4"),
        ("tokens_text MEDIUMTEXT CHARACTER SET latin1 NOT NULL", "tokens_text.*utf8mb4"),
        # CHAR strips trailing spaces on read even when the charset is correct.
        ("text CHAR(30) CHARACTER SET utf8mb4 NOT NULL", "text must be LONGTEXT NOT NULL"),
    ],
)
def test_prebuilt_fulltext_rejects_incompatible_columns(store, server, table, definition, error):
    dialect, dsn = server
    with store.transaction() as cursor:
        cursor.execute(f"ALTER TABLE `{table}` MODIFY {definition}")
    with closing(MySQLFulltextStore(
        dsn=dsn, dialect=dialect, table=table, tokenizer=WhitespaceTokenizer(),
        auto_create_schema=False,
    )) as existing:
        with pytest.raises(ValidationError, match=error):
            existing.health()


@requires_dsn
def test_fulltext_token_at_server_maximum_is_searchable(store):
    with store.transaction() as cursor:
        cursor.execute("SELECT @@innodb_ft_max_token_size")
        server_max = cursor.fetchone()[0]
    terms = ["a" * (server_max - 1), "b" * server_max, "c" * (server_max + 1)]
    store.insert(SCOPE, [document(str(i), term) for i, term in enumerate(terms)])
    for term, expected in zip(terms, [["0"], ["1"], []], strict=True):
        assert [hit.id for hit in store.search(SCOPE, TextQuery(text=term))] == expected


@requires_dsn
def test_padding_at_and_above_server_maximum(store, server, table):
    dialect, dsn = server
    with store.transaction() as cursor:
        cursor.execute("SELECT @@innodb_ft_max_token_size")
        server_max = cursor.fetchone()[0]
    if server_max >= 16:
        pytest.skip("start the test server with --innodb-ft-max-token-size=10")
    options = {
        "dsn": dsn, "dialect": dialect, "table": table, "tokenizer": WhitespaceTokenizer(),
        "auto_create_schema": False,
    }
    with closing(MySQLFulltextStore(min_token_size=server_max, **options)) as existing:
        existing.insert(SCOPE, [document("match", "汇率"), document("other", "存款")])
        assert [hit.id for hit in existing.search(SCOPE, TextQuery(text="汇率"))] == ["match"]
    with closing(MySQLFulltextStore(min_token_size=server_max + 1, **options)) as existing:
        with pytest.raises(ValidationError, match="innodb_ft_max_token_size"):
            existing.health()


@requires_dsn
def test_search_and_recall_filter_scopes_and_preserve_duplicate_ids(store):
    parent = replace(SCOPE, space="", session="")
    s1, s2 = (replace(parent, session=name) for name in ("s1", "s2"))
    for key, scope in [("one", s1), ("two", s2), ("shared", s1), ("shared", s2)]:
        store.insert(scope, [document(key, "zephyr", session=scope.session)])
    for key in ("org", "space", "user", "agent"):
        store.insert(replace(s1, **{key: "foreign"}), [document(key, "zephyr")])
    query = TextQuery(text="zephyr", top_k=20)
    expected = ["one", "shared", "shared", "two"]
    assert [r.id for r in store.search(parent, query)] == expected
    for fields in ([], ["metadata"]):
        hits = store.recall(parent, query, output_fields=fields)
        assert [r.id for r in hits] == expected
        if fields:
            assert [r.metadata["user_metadata.session"] for r in hits] == ["s1", "s1", "s2", "s2"]
        else:
            assert all(r.metadata == {} for r in hits)
    assert {r.id for r in store.search(s2, query)} == {"two", "shared"}
    assert "agent" in {r.id for r in store.search(replace(parent, agent=""), query)}
