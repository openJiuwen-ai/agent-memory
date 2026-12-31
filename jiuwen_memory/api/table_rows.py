from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from jiuwen_memory.api import (
    BatchWriteItem,
    BatchWriteOutcome,
    MemoryAPI,
    RequestSecurityContext,
    Scope,
)
from jiuwen_memory.common.type_def import MetadataValueType

__all__ = [
    "TableSource",
    "TableColumn",
    "TableRow",
    "TableRowResult",
    "write_table_rows",
]

_VALID_KINDS = frozenset({str, int, float, bool})


@dataclass(frozen=True, slots=True)
class TableSource:
    """表格来源定位信息。"""

    form_id: str
    version: str
    sheet: str

    def __post_init__(self) -> None:
        for name in ("form_id", "version", "sheet"):
            v = getattr(self, name)
            if not isinstance(v, str) or not v.strip():
                raise ValueError(f"{name} 必须是非空字符串")

    def filters(self, *, number: int | None = None) -> dict[str, MetadataValueType]:
        """生成用于 api.list 的 user_metadata 过滤条件。"""
        if number is not None and (type(number) is not int or number <= 0):
            raise ValueError("number 必须是正整数")
        result: dict[str, MetadataValueType] = {
            "user_metadata.table_form_id": self.form_id,
            "user_metadata.table_version": self.version,
            "user_metadata.table_sheet": self.sheet,
        }
        if number is not None:
            result["user_metadata.table_row"] = number
        return result


@dataclass(frozen=True, slots=True)
class TableColumn:
    """表格列定义。"""

    column: str
    field: str
    kind: type

    def __post_init__(self) -> None:
        if not isinstance(self.column, str) or not self.column.strip():
            raise ValueError("column 必须是非空字符串")
        if (
            not isinstance(self.field, str)
            or not self.field.isascii()
            or not self.field.isidentifier()
        ):
            raise ValueError("field 必须是独立 ASCII 标识符")
        if self.kind not in _VALID_KINDS:
            raise ValueError("kind 必须是 str/int/float/bool 之一")


@dataclass(frozen=True, slots=True)
class TableRow:
    """一行原始数据。"""

    number: int
    values: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class TableRowResult:
    """单行写入结果。"""

    index: int
    number: int
    outcome: BatchWriteOutcome | None = None
    error: str = ""


def write_table_rows(
    api: MemoryAPI,
    rows: Sequence[TableRow],
    *,
    source: TableSource,
    columns: Sequence[TableColumn],
    scope: Scope,
    security: RequestSecurityContext,
) -> list[TableRowResult]:
    """将表格行批量写入记忆系统，返回与输入下标对齐的结果列表。"""

    def _fail(results: list[TableRowResult], index: int, number: int, msg: str) -> None:
        results[index] = TableRowResult(index=index, number=number, error=msg)

    if not isinstance(source, TableSource):
        raise ValueError("source 不可为空")
    if not columns:
        raise ValueError("columns 不可为空")
    col_names = [c.column for c in columns]
    if len(set(col_names)) != len(col_names) or any(not c.strip() for c in col_names):
        raise ValueError("列名必须非空且唯一")
    fields = [c.field for c in columns]
    if len(set(fields)) != len(fields):
        raise ValueError("field 必须唯一")
    if scope is None or security is None:
        raise ValueError("scope 与 security 不可为空")

    results: list[TableRowResult] = [
        TableRowResult(index=i, number=row.number) for i, row in enumerate(rows)
    ]
    numbers: list[int] = []
    for i, row in enumerate(rows):
        if type(row.number) is not int or row.number <= 0:
            _fail(results, i, row.number, "行号必须是正整数")
        else:
            numbers.append(row.number)
    duplicate_numbers = {num for num, cnt in Counter(numbers).items() if cnt > 1}

    valid_index_map: list[int] = []
    valid_items: list[BatchWriteItem] = []

    for i, row in enumerate(rows):
        if results[i].error:
            continue
        if row.number in duplicate_numbers:
            _fail(results, i, row.number, "物理行号重复")
            continue
        if not isinstance(row.values, Mapping):
            _fail(results, i, row.number, "行数据必须是 Mapping")
            continue
        record: dict[str, MetadataValueType] = {
            "table_form_id": source.form_id,
            "table_version": source.version,
            "table_sheet": source.sheet,
            "table_row": row.number,
        }
        for col in columns:
            raw = row.values.get(col.column)
            if raw is None:
                _fail(results, i, row.number, f"列 {col.column} 缺失或为 None")
                break
            raw_type = type(raw)
            # 不能只检查 isinstance：bool 是 int 的子类，子类值也会被放过
            if raw_type is not col.kind:
                _fail(results, i, row.number, f"列 {col.column} 类型不匹配")
                break
            if isinstance(raw, str) and raw.strip() == "":
                _fail(results, i, row.number, f"列 {col.column} 为空")
                break
            if isinstance(raw, float) and not math.isfinite(raw):
                _fail(results, i, row.number, f"列 {col.column} 数值非有限")
                break
            record[f"cell_{col.field}"] = raw
        if results[i].error:
            continue
        try:
            content = json.dumps(record, ensure_ascii=False, sort_keys=True)
        except (ValueError, TypeError):
            _fail(results, i, row.number, "行序列化失败")
            continue
        valid_index_map.append(i)
        valid_items.append(BatchWriteItem(content=content, user_metadata=record))

    if not valid_items:
        return results

    outcomes = api.batch_add(
        valid_items,
        scope=scope,
        security=security,
        system_metadata={"infer": False},
        continue_on_error=True,
    ).outcomes

    if len(outcomes) != len(valid_items):
        raise RuntimeError(
            f"批量写入返回结果数量异常: 期望 {len(valid_items)}, 实际 {len(outcomes)}"
        )
    for i, outcome in enumerate(outcomes):
        if outcome.index != i:
            raise RuntimeError(f"批量写入返回结果下标异常: 期望 {i}, 实际 {outcome.index}")
        original_index = valid_index_map[outcome.index]
        results[original_index] = TableRowResult(
            index=original_index,
            number=rows[original_index].number,
            outcome=outcome,
            error=outcome.error or "",
        )
    return results
