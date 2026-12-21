# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import pytest

from jiuwen_memory.common.type_def import FilterClause, FilterGroup, FilterLogic, FilterOp
from jiuwen_memory.storage.types import VectorQuery
from jiuwen_memory.storage.vector_impl._mariadb_filter import compile_mariadb_filter

pytestmark = pytest.mark.unit


def compile_query_filter(expr):
    return compile_mariadb_filter(VectorQuery(vector=[1.0], filters=expr).filters)


@pytest.mark.parametrize(("op", "value"), [(FilterOp.EQ, True), (FilterOp.IN, [False, True])])
def test_credential_filter_uses_canonical_index_value(op, value):
    _, params = compile_query_filter(FilterClause("system_metadata.is_credential", op, value))
    path = '$."system_metadata.is_credential"'
    assert params == [path, path, "true"]


def test_filter_keys_with_quotes_are_parameterized_not_inlined():
    """带引号的过滤键经规范化后仍作为参数绑定。"""
    sql, params = compile_query_filter(FilterClause("o'brien", FilterOp.EQ, "x"))
    assert "'$." not in sql
    assert "JSON_EXTRACT(metadata, %s)" in sql
    assert params[0] == '$."user_metadata.o\'brien"'  # normalize 命名空间后仍走绑定参数


def test_filter_compiles_typed_scalars_with_coalesce():
    sql, params = compile_query_filter(None)
    assert sql == "" and params == []

    eq_string, p1 = compile_query_filter(FilterClause("type", FilterOp.EQ, "fact"))
    # normalize 把裸字段名扩成 user_metadata 命名空间；路径走绑定参数（注入面护栏）。
    assert "JSON_EXTRACT(metadata, %s)" in eq_string
    assert "IN ('STRING')" in eq_string
    assert "JSON_UNQUOTE" in eq_string
    assert p1 == ['$."user_metadata.type"', '$."user_metadata.type"', "fact"]

    eq_bool, p2 = compile_query_filter(FilterClause("pinned", FilterOp.EQ, True))
    assert "IN ('BOOLEAN')" in eq_bool
    assert p2 == ['$."user_metadata.pinned"', '$."user_metadata.pinned"', "true"]

    ne_number, p3 = compile_query_filter(FilterClause("score", FilterOp.NE, 3))
    assert ne_number.startswith("(NOT (") and ne_number.count("COALESCE") == 1
    assert "JSON_EQUALS" in ne_number
    assert p3 == ['$."user_metadata.score"', "3"]

    contains, p4 = compile_query_filter(FilterClause("tags", FilterOp.CONTAINS, "a"))
    assert "= 'ARRAY'" in contains
    assert "JSON_TABLE" in contains and "JSON_EQUALS" in contains
    # normalize 对 tags 的命名空间映射是共享代码的既有行为，这里只锁"走绑定参数"。
    assert p4 == ['$."tags"', '$."tags"', '"a"']

    group, _ = compile_query_filter(
        FilterGroup(
            logic=FilterLogic.AND,
            children=[FilterClause("a", FilterOp.EQ, "x"), FilterClause("b", FilterOp.EQ, 1)],
        )
    )
    assert group.count("COALESCE") == 2 and " and " in group.lower()


@pytest.mark.parametrize(
    ("op", "value", "expected_snippet"),
    [
        (FilterOp.GT, 0, "> '0'"),
        (FilterOp.LTE, 0, "<= '0'"),
        (FilterOp.GTE, 10, "THEN FALSE ELSE"),
        (FilterOp.LT, 10, "THEN TRUE ELSE"),
        (FilterOp.GT, -5, "THEN TRUE ELSE"),
        (FilterOp.LTE, -5, "THEN FALSE ELSE"),
    ],
)
def test_numeric_range_compiles_zero_positive_and_negative_bounds(op, value, expected_snippet):
    sql, params = compile_query_filter(FilterClause("rank", op, value))
    assert "JSON_NORMALIZE(JSON_EXTRACT(metadata, %s))" in sql
    assert expected_snippet in sql
    if value == 0:
        assert params == ['$."user_metadata.rank"', '$."user_metadata.rank"']
    else:
        assert params[-2:] == [str(value), str(value)]
        if value < 0 and op is FilterOp.GT:
            assert ") < (" in sql


def test_in_not_in_and_or_not_groups_compile_cleanly():
    in_sql, in_params = compile_query_filter(FilterClause("color", FilterOp.IN, ["red", "blue"]))
    assert " OR " in in_sql and not in_sql.startswith("(NOT ")
    assert in_params.count("red") == 1 and in_params.count("blue") == 1

    not_in_sql, not_in_params = compile_query_filter(
        FilterClause("color", FilterOp.NOT_IN, ["green"])
    )
    assert not_in_sql.startswith("(NOT (")
    assert not_in_params[-1] == "green"

    nested, _ = compile_query_filter(
        FilterGroup(
            logic=FilterLogic.OR,
            children=[
                FilterClause("a", FilterOp.EQ, 1),
                FilterGroup(logic=FilterLogic.NOT, children=[FilterClause("b", FilterOp.EQ, True)]),
            ],
        )
    )
    assert " OR " in nested and "(NOT (" in nested
