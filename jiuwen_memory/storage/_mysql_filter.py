# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compile hierarchical scope and typed metadata predicates for MySQL/MariaDB.

字符串谓词在两个方言上写法一致；数值、布尔和数组包含必须按 ``dialect`` 分派：

====================  =========================  ==========================
能力                  MySQL 8.4                  MariaDB 11.8
====================  =========================  ==========================
字符串等值            ``BINARY JSON_UNQUOTE``    同左
数值等值              ``JSON 值 = 原生数值参数``   ``JSON_EQUALS(..., '3')``
数值范围              ``JSON 值 > 原生数值参数``   ``JSON_NORMALIZE`` 指数/尾数逐位比较
布尔等值              ``= CAST(%s AS JSON)``     ``JSON_EQUALS(..., 'true')``
数组包含              ``CAST(%s AS JSON) MEMBER OF (...)``  ``JSON_TABLE + JSON_EQUALS``
``CAST(x AS JSON)``   支持                        不支持（语法错误）
``JSON_EQUALS()``     不存在                      支持
``JSON_NORMALIZE()``  不存在                      支持
====================  =========================  ==========================

**数值比较为什么必须分派。** MySQL 把 JSON 数字与原生数值参数比较时走 JSON 类型
系统（实测 2^53+1 与 2^53 不等、1e-320 与 0 不等）。MariaDB 的裸比较实测把
1e-320 与 0 判为相等：JSON 数字与**整数**字面量比较时被折成整数参与比较，绝对值
小于 1 的正数（含 2.2e-308 这样的常规 double，不限于次正规数）全部截成 0，
于是 ``= 0``、``<= 0`` 误命中、``> 0`` 漏掉这些值；与浮点字面量比较则精确。
JSON 值本身没有降精度（``JSON_TYPE`` 与 ``JSON_EQUALS`` 均能区分）。
因此 MariaDB 侧等值改走 ``JSON_EQUALS``（JSON 值语义），范围改走
``JSON_NORMALIZE`` 的指数/尾数字符串比较，两者都不经过数值参数。

**``JSON_TYPE`` 类型名不一致。** MySQL 把超出有符号 32 位范围的正整数报告为
``UNSIGNED INTEGER``，MariaDB 一律报 ``INTEGER``。数值白名单必须同时收录两者，
否则 epoch 毫秒一类的谓词会被静默过滤掉。
"""

from __future__ import annotations

import json
from typing import Any

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def import (
    FilterClause,
    FilterExpr,
    FilterLogic,
    FilterOp,
    Scope,
)
from jiuwen_memory.common.type_def.memory_filter import normalize_is_credential_clause_value
from jiuwen_memory.storage._mysql import scope_clause

_RANGE_OPS = {FilterOp.GT: ">", FilterOp.GTE: ">=", FilterOp.LT: "<", FilterOp.LTE: "<="}
# MySQL 报 'UNSIGNED INTEGER'，MariaDB 报 'INTEGER'，两者都要收。
_NUMERIC_JSON_TYPES = ("INTEGER", "UNSIGNED", "UNSIGNED INTEGER", "DOUBLE", "SHORT")


def json_text(value: Any) -> str:
    """Python 值 → 紧凑 JSON 文本（绑定到 JSON 值参数时使用）。"""
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ValidationError("MySQL/MariaDB metadata must be finite JSON data") from exc


def json_path(key: str) -> str:
    """metadata 键 → JSON 路径字面量（键内特殊字符一律双引号包裹）。"""
    return "$." + json.dumps(key, ensure_ascii=False)


def _numeric_types_sql() -> str:
    return ", ".join(f"'{kind}'" for kind in _NUMERIC_JSON_TYPES)


def _scalar_clause(dialect: str, key: str, value: Any) -> tuple[str, list[Any]]:
    """将 metadata 键作为绑定参数传入，以支持含引号或反斜杠的路径。"""
    path = json_path(key)
    if isinstance(value, bool):
        if dialect == "mysql":
            # MySQL 没有 JSON_EQUALS；布尔按 JSON 值比较，且须先锁定 JSON_TYPE='BOOLEAN'，
            # 否则 1/0 会被当作数值命中。
            return (
                "(COALESCE(JSON_TYPE(JSON_EXTRACT(metadata, %s)) = 'BOOLEAN' "
                "AND JSON_EXTRACT(metadata, %s) = CAST(%s AS JSON), FALSE))",
                [path, path, json_text(value)],
            )
        return (
            "(COALESCE(JSON_TYPE(JSON_EXTRACT(metadata, %s)) = 'BOOLEAN' "
            "AND JSON_EQUALS(JSON_EXTRACT(metadata, %s), %s), FALSE))",
            [path, path, json_text(value)],
        )
    if isinstance(value, str):
        # 字符串走 binary 精确等值（大小写敏感，与 scope 列排序规则一致）。
        return (
            "(COALESCE(JSON_TYPE(JSON_EXTRACT(metadata, %s)) = 'STRING' "
            "AND BINARY JSON_UNQUOTE(JSON_EXTRACT(metadata, %s)) = %s, FALSE))",
            [path, path, value],
        )
    if isinstance(value, (int, float)):
        if dialect == "mysql":
            # MySQL 用原生数值参数与 JSON 数字比较时走 JSON 类型系统，逐位精确。
            return (
                "(COALESCE(JSON_TYPE(JSON_EXTRACT(metadata, %s)) IN "
                f"({_numeric_types_sql()}) "
                "AND JSON_EXTRACT(metadata, %s) = %s, FALSE))",
                [path, path, value],
            )
        # MariaDB 裸比较会把次正规数判为零；JSON_EQUALS 比较两个 JSON 值。
        return (
            "(COALESCE(JSON_TYPE(JSON_EXTRACT(metadata, %s)) IN "
            f"({_numeric_types_sql()}) "
            "AND JSON_EQUALS(JSON_EXTRACT(metadata, %s), %s), FALSE))",
            [path, path, json_text(value)],
        )
    raise ValidationError(f"unsupported {dialect} filter literal: {value!r}")


def _mysql_numeric_range(path: str, op: FilterOp, value: int | float) -> tuple[str, list[Any]]:
    return (
        "(COALESCE(JSON_TYPE(JSON_EXTRACT(metadata, %s)) IN "
        f"({_numeric_types_sql()}) "
        f"AND JSON_EXTRACT(metadata, %s) {_RANGE_OPS[op]} %s, FALSE))",
        [path, path, value],
    )


def _mariadb_numeric_range(path: str, op: FilterOp, value: int | float) -> tuple[str, list[Any]]:
    """
    MariaDB 的范围比较：按 JSON 规范化的指数与尾数逐位比，不经数值参数。

    MariaDB 的裸比较会把 JSON 数字与整数字面量比较时的小正数截成 0
    （1e-320 与 0 判为相等，2.2e-308 亦然），范围谓词比较 JSON 数字的规范形。
    ``JSON_NORMALIZE`` 把每个有限 JSON 数字渲染成 ``[-]d.dddEexp``：先比符号，
    再比指数，最后比尾数，全程不经过数值参数。
    """
    number = "JSON_NORMALIZE(JSON_EXTRACT(metadata, %s))"
    literal = json_text(value)
    operator = _RANGE_OPS[op]
    numeric = (
        f"JSON_TYPE(JSON_EXTRACT(metadata, %s)) IN ({_numeric_types_sql()})"
    )
    first_char = f"BINARY LEFT({number}, 1)"
    if value == 0:
        # '-' 排在 '0' 之前；正数尾数一律以 '1'..'9' 开头。
        return f"(COALESCE({numeric} AND {first_char} {operator} '0', FALSE))", [path, path]
    negative = value < 0
    opposite_sign = f"{first_char} != '-'" if negative else f"{first_char} <= '0'"
    smaller = op in (FilterOp.LT, FilterOp.LTE)
    opposite_result = "TRUE" if smaller != negative else "FALSE"
    if negative:
        # 负数的大小比较与指数方向相反。
        operator = {"<": ">", "<=": ">=", ">": "<", ">=": "<="}[operator]

    def magnitude(expr: str) -> str:
        return (
            f"(CAST(SUBSTRING_INDEX({expr}, 'E', -1) AS SIGNED), "
            f"BINARY TRIM(LEADING '-' FROM SUBSTRING_INDEX({expr}, 'E', 1)))"
        )

    compare = f"{magnitude(number)} {operator} {magnitude('JSON_NORMALIZE(%s)')}"
    sql = f"{numeric} AND CASE WHEN {opposite_sign} THEN {opposite_result} ELSE {compare} END"
    return f"(COALESCE({sql}, FALSE))", [path, path, path, path, literal, literal]


def _array_contains_clause(dialect: str, key: str, value: Any) -> tuple[str, list[Any]]:
    path = json_path(key)
    if dialect == "mysql":
        # JSON_CONTAINS also matches values inside nested arrays.
        return (
            "(COALESCE(JSON_TYPE(JSON_EXTRACT(metadata, %s)) = 'ARRAY' "
            "AND CAST(%s AS JSON) MEMBER OF (JSON_EXTRACT(metadata, %s)), FALSE))",
            [path, json_text(value), path],
        )
    # MariaDB 用 JSON_TABLE 展开顶层数组，再用 JSON_EQUALS 比较各成员。
    return (
        "(COALESCE(JSON_TYPE(JSON_EXTRACT(metadata, %s)) = 'ARRAY' "
        "AND EXISTS (SELECT 1 FROM JSON_TABLE(JSON_EXTRACT(metadata, %s), "
        "'$[*]' COLUMNS (member_value JSON PATH '$')) AS members "
        "WHERE JSON_EQUALS(members.member_value, %s)), FALSE))",
        [path, path, json_text(value)],
    )


def _compile_expr(expr: FilterExpr, dialect: str) -> tuple[str, list[Any]]:
    if isinstance(expr, FilterClause):
        key, op = expr.field, expr.op
        value = normalize_is_credential_clause_value(key, op, expr.value)
        if op in (FilterOp.EQ, FilterOp.NE, FilterOp.IN, FilterOp.NOT_IN):
            values = value if op in (FilterOp.IN, FilterOp.NOT_IN) else [value]
            parts, params = [], []
            for item in values:
                part, part_params = _scalar_clause(dialect, key, item)
                parts.append(part)
                params.extend(part_params)
            sql = "(" + " OR ".join(parts) + ")"
            if op in (FilterOp.NE, FilterOp.NOT_IN):
                return f"(NOT COALESCE({sql}, FALSE))", params
            return sql, params
        if op is FilterOp.CONTAINS:
            return _array_contains_clause(dialect, key, value)
        if op in _RANGE_OPS:
            path = json_path(key)
            if dialect == "mysql":
                return _mysql_numeric_range(path, op, value)
            return _mariadb_numeric_range(path, op, value)
        raise ValidationError(f"unsupported {dialect} filter operator: {op}")
    children = [_compile_expr(child, dialect) for child in expr.children]
    params = [v for _, values in children for v in values]
    if expr.logic is FilterLogic.NOT:
        return f"(NOT COALESCE({children[0][0]}, FALSE))", params
    separator = " AND " if expr.logic is FilterLogic.AND else " OR "
    return "(" + separator.join(sql for sql, _ in children) + ")", params


def search_where(
    scope: Scope, filters: FilterExpr | None, *, dialect: str
) -> tuple[str, list[Any]]:
    """将 Scope 和 TextQuery 已规范化的过滤树合成为参数化 WHERE。"""
    scope_sql, scope_params = scope_clause(scope, exact=False)
    if filters is None:
        return scope_sql or "TRUE", list(scope_params)
    filter_sql, filter_params = _compile_expr(filters, dialect)
    return " AND ".join(p for p in (scope_sql, filter_sql) if p) or "TRUE", [
        *scope_params,
        *filter_params,
    ]
