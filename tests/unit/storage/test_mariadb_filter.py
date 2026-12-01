# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import pytest

from jiuwen_memory.common.type_def import FilterClause, FilterGroup, FilterLogic, FilterOp
from jiuwen_memory.storage.vector_impl._mariadb_filter import compile_mariadb_filter

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(("op", "value"), [(FilterOp.EQ, True), (FilterOp.IN, [False, True])])
def test_credential_filter_uses_canonical_index_value(op, value):
    _, params = compile_mariadb_filter(FilterClause("system_metadata.is_credential", op, value))
    path = '$."system_metadata.is_credential"'
    assert params == [path, path, "true"]


def test_filter_keys_with_quotes_are_parameterized_not_inlined():
    """过滤键经 normalize 后可含任意字符（如 o'brien）：路径必须走绑定参数，
    不得内联进 SQL 字面量（否则打断语句，且构成注入面）。"""
    sql, params = compile_mariadb_filter(FilterClause("o'brien", FilterOp.EQ, "x"))
    assert "'$." not in sql
    assert "JSON_EXTRACT(metadata, %s)" in sql
    assert params[0] == '$."user_metadata.o\'brien"'  # normalize 命名空间后仍走绑定参数


def test_filter_compiles_typed_scalars_with_coalesce():
    sql, params = compile_mariadb_filter(None)
    assert sql == "" and params == []

    eq_string, p1 = compile_mariadb_filter(FilterClause("type", FilterOp.EQ, "fact"))
    # normalize 把裸字段名扩成 user_metadata 命名空间；路径走绑定参数（注入面护栏）。
    assert "JSON_EXTRACT(metadata, %s)" in eq_string
    assert "IN ('STRING')" in eq_string
    assert "JSON_UNQUOTE" in eq_string
    assert p1 == ['$."user_metadata.type"', '$."user_metadata.type"', "fact"]

    eq_bool, p2 = compile_mariadb_filter(FilterClause("pinned", FilterOp.EQ, True))
    assert "IN ('BOOLEAN')" in eq_bool
    assert p2 == ['$."user_metadata.pinned"', '$."user_metadata.pinned"', "true"]

    ne_number, p3 = compile_mariadb_filter(FilterClause("score", FilterOp.NE, 3))
    assert "NOT COALESCE" in ne_number
    assert "JSON_EQUALS" in ne_number
    assert p3 == ['$."user_metadata.score"', "3"]

    contains, p4 = compile_mariadb_filter(FilterClause("tags", FilterOp.CONTAINS, "a"))
    assert "= 'ARRAY'" in contains
    assert "JSON_CONTAINS" in contains
    # normalize 对 tags 的命名空间映射是共享代码的既有行为，这里只锁"走绑定参数"。
    assert p4 == ['$."tags"', '$."tags"', '"a"']

    group, _ = compile_mariadb_filter(
        FilterGroup(
            logic=FilterLogic.AND,
            children=[FilterClause("a", FilterOp.EQ, "x"), FilterClause("b", FilterOp.EQ, 1)],
        )
    )
    assert group.count("COALESCE") == 2 and " and " in group.lower()
