# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compile hierarchical scope and typed metadata predicates for MariaDB vector queries."""

from __future__ import annotations

import json
from typing import Any

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def import (
    FilterClause,
    FilterExpr,
    FilterGroup,
    FilterLogic,
    FilterOp,
    Scope,
    normalize,
)
from jiuwen_memory.common.type_def.memory_filter import normalize_is_credential_clause_value
from jiuwen_memory.storage._mariadb import scope_clause

_RANGE_OPS = {FilterOp.GT: ">", FilterOp.GTE: ">=", FilterOp.LT: "<", FilterOp.LTE: "<="}
_NUMERIC_JSON_TYPES = ("INTEGER", "UNSIGNED", "DOUBLE", "SHORT")


def json_text(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ValidationError("MariaDB metadata must be finite JSON data") from exc


def json_path(key: str) -> str:
    """metadata 键 → JSON 路径字面量（键内特殊字符一律双引号包裹）。"""
    if not isinstance(key, str) or not key:
        raise ValidationError("metadata filter key must be a non-empty string")
    return "$." + json.dumps(key, ensure_ascii=False)


def _scalar_clause(key: str, value: Any) -> tuple[str, list[Any]]:
    """过滤键（metadata JSON 路径）一律作为绑定参数——normalize 后的键可含任意
    字符（引号、反斜杠），内联进 SQL 字面量既会打断语句也构成注入面。"""
    path = json_path(key)
    if isinstance(value, bool):
        # JSON 里的布尔与 1/0 严格区分（同 PG jsonb 的类型化语义）。
        return (
            "(COALESCE(JSON_TYPE(JSON_EXTRACT(metadata, %s)) IN ('BOOLEAN') "
            "AND JSON_EXTRACT(metadata, %s) = %s, FALSE))",
            [path, path, json_text(value)],
        )
    if isinstance(value, str):
        return (
            "(COALESCE(JSON_TYPE(JSON_EXTRACT(metadata, %s)) IN ('STRING') "
            "AND BINARY JSON_UNQUOTE(JSON_EXTRACT(metadata, %s)) = %s, FALSE))",
            [path, path, value],
        )
    if isinstance(value, (int, float)):
        return (
            "(COALESCE(JSON_EQUALS(JSON_EXTRACT(metadata, %s), %s), FALSE))",
            [path, json_text(value)],
        )
    raise ValidationError(f"unsupported MariaDB filter literal: {value!r}")


def _numeric_range(path: str, op: FilterOp, value: int | float) -> tuple[str, list[Any]]:
    # JSON_NORMALIZE renders every finite JSON number as [-]d.dddEexp. Comparing
    # exponents and then canonical mantissas preserves digits beyond double precision.
    number = "JSON_NORMALIZE(JSON_EXTRACT(metadata, %s))"
    literal = json_text(value)
    operator = _RANGE_OPS[op]
    types = ", ".join(f"'{kind}'" for kind in _NUMERIC_JSON_TYPES)
    numeric = f"JSON_TYPE(JSON_EXTRACT(metadata, %s)) IN ({types})"
    first_char = f"BINARY LEFT({number}, 1)"
    if value == 0:
        # '-' sorts below '0'; all positive mantissas start with '1'..'9'.
        return f"(COALESCE({numeric} AND {first_char} {operator} '0', FALSE))", [path, path]
    negative = value < 0
    opposite_sign = f"{first_char} != '-'" if negative else f"{first_char} <= '0'"
    smaller = op in (FilterOp.LT, FilterOp.LTE)
    opposite_result = "TRUE" if smaller != negative else "FALSE"
    if negative:
        operator = {"<": ">", "<=": ">=", ">": "<", ">=": "<="}[operator]

    def magnitude(expr: str) -> str:
        return (
            f"(CAST(SUBSTRING_INDEX({expr}, 'E', -1) AS SIGNED), "
            f"BINARY TRIM(LEADING '-' FROM SUBSTRING_INDEX({expr}, 'E', 1)))"
        )

    compare = f"{magnitude(number)} {operator} {magnitude('JSON_NORMALIZE(%s)')}"
    sql = f"{numeric} AND CASE WHEN {opposite_sign} THEN {opposite_result} ELSE {compare} END"
    return f"(COALESCE({sql}, FALSE))", [path, path, path, path, literal, literal]


def compile_mariadb_filter(expr: FilterExpr | None) -> tuple[str, list[Any]]:
    """把规范化的 ``FilterExpr`` 编译为参数化 JSON SQL；缺失键统一视为 FALSE。"""
    expr = normalize(expr)
    if expr is None:
        return "", []
    if isinstance(expr, FilterClause):
        key, op = expr.field, expr.op
        value = normalize_is_credential_clause_value(key, op, expr.value)
        if op in (FilterOp.EQ, FilterOp.NE, FilterOp.IN, FilterOp.NOT_IN):
            values = value if op in (FilterOp.IN, FilterOp.NOT_IN) else [value]
            parts, params = [], []
            for item in values:
                part, part_params = _scalar_clause(key, item)
                parts.append(part)
                params.extend(part_params)
            sql = "(" + " OR ".join(parts) + ")"
            if op in (FilterOp.NE, FilterOp.NOT_IN):
                return f"(NOT COALESCE({sql}, FALSE))", params
            return sql, params
        if op is FilterOp.CONTAINS:
            path = json_path(key)
            # JSON_CONTAINS compares numbers approximately and also searches
            # nested arrays. Keep the JSON value of each immediate array member.
            return (
                "(COALESCE(JSON_TYPE(JSON_EXTRACT(metadata, %s)) = 'ARRAY' "
                "AND EXISTS (SELECT 1 FROM JSON_TABLE(JSON_EXTRACT(metadata, %s), "
                "'$[*]' COLUMNS (member_value JSON PATH '$')) AS members "
                "WHERE JSON_EQUALS(members.member_value, %s)), FALSE))",
                [path, path, json_text(value)],
            )
        if op in _RANGE_OPS:
            return _numeric_range(json_path(key), op, value)
        raise ValidationError(f"unsupported MariaDB filter operator: {op}")
    if not isinstance(expr, FilterGroup):
        raise ValidationError("invalid MariaDB filter expression")
    children = [compile_mariadb_filter(child) for child in expr.children]
    params = [v for _, values in children for v in values]
    if expr.logic is FilterLogic.NOT:
        return f"(NOT COALESCE({children[0][0]}, FALSE))", params
    separator = " AND " if expr.logic is FilterLogic.AND else " OR "
    return "(" + separator.join(sql for sql, _ in children) + ")", params


def search_where(scope: Scope, filters: FilterExpr | None) -> tuple[str, list[Any]]:
    scope_sql, scope_params = scope_clause(scope, exact=False)
    filter_sql, filter_params = compile_mariadb_filter(filters)
    return " AND ".join(p for p in (scope_sql, filter_sql) if p) or "TRUE", [
        *scope_params,
        *filter_params,
    ]
