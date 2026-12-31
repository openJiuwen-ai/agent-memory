import json
from math import nan
from unittest.mock import MagicMock

import pytest

from jiuwen_memory.api import BatchWriteItem, BatchWriteOutcome, BatchWriteResult, Scope
from jiuwen_memory.api.memory_api_impl.assembly import _build_kernel
from jiuwen_memory.api.table_rows import (
    TableColumn,
    TableRow,
    TableRowResult,
    TableSource,
    write_table_rows,
)
from jiuwen_memory.common.security import internal_context
from jiuwen_memory.config import Config
from tests.support.scoped_authenticator import ScopedAuthenticator

pytestmark = pytest.mark.unit


def test_table_rows_round_trip() -> None:
    api = _build_kernel().api
    s = Scope(org="acme", user="alice")
    ctx = internal_context(ScopedAuthenticator(s))
    cols = [
        TableColumn("品名", "sku", str),
        TableColumn("价格", "price", int),
        TableColumn("单位", "unit", str),
        TableColumn("编码", "code", str),
    ]
    src_jia = TableSource("甲单", "v1", "明细")
    src_yi = TableSource("乙单", "v1", "明细")
    rows_jia = [
        TableRow(2, {"品名": "A", "价格": 20, "单位": "件", "编码": "001"}),
        TableRow(3, {"品名": "B", "价格": 100, "单位": "件", "编码": "002"}),
    ]
    rows_yi = [
        TableRow(2, {"编码": "003", "单位": "件", "价格": 100, "品名": "A"}),
        TableRow(3, {"品名": "B", "价格": 20, "单位": "件", "编码": "004"}),
        TableRow(4, {"品名": "A", "价格": 100, "单位": "箱", "编码": "005", "备注": "每箱"}),
    ]
    out_jia = write_table_rows(api, rows_jia, source=src_jia, columns=cols, scope=s, security=ctx)
    out_yi = write_table_rows(api, rows_yi, source=src_yi, columns=cols, scope=s, security=ctx)
    for out, rows in ((out_jia, rows_jia), (out_yi, rows_yi)):
        assert len(out) == len(rows)
        for i, item in enumerate(out):
            assert item.index == i and item.number == rows[i].number
            assert isinstance(item.outcome, BatchWriteOutcome) and not item.error
    filters = {
        "user_metadata.cell_sku": "A",
        "user_metadata.cell_price": 100,
        "user_metadata.cell_unit": "件",
    }
    page = api.list(s, security=ctx, filters=filters, offset=0, limit=1)
    assert page.count == 1 and len(page.items) == 1
    meta = page.items[0].user_metadata
    assert (meta["cell_sku"], meta["cell_price"], meta["cell_unit"]) == ("A", 100, "件")
    assert (meta["table_row"], meta["table_form_id"], meta["cell_code"]) == (2, "乙单", "003")
    assert "cell_备注" not in meta


def test_table_version_and_chunks() -> None:
    api = _build_kernel().api
    s = Scope(org="acme", user="alice")
    ctx = internal_context(ScopedAuthenticator(s))
    v1 = TableSource("form", "v1", "sheet")
    v2 = TableSource("form", "v2", "sheet")
    col = TableColumn("text", "note", str)
    rows1 = [TableRow(7, {"text": "long " * 340})]
    out1 = write_table_rows(api, rows1, source=v1, columns=[col], scope=s, security=ctx)
    total = len(out1[0].outcome.units)
    assert total > 0
    for i in range(total):
        page = api.list(s, security=ctx, offset=i, limit=1, filters=v1.filters(number=7))
        assert page.count == total
        meta = page.items[0].user_metadata
        assert meta["table_version"] == "v1"
        assert meta["table_row"] == 7
    rows2 = [TableRow(7, {"text": "short"})]
    write_table_rows(api, rows2, source=v2, columns=[col], scope=s, security=ctx)
    page2 = api.list(s, security=ctx, offset=0, limit=1, filters=v2.filters(number=7))
    assert page2.items[0].user_metadata["cell_note"] == "short"


def test_table_rows_respects_scope() -> None:
    api = _build_kernel(config=Config.from_dict({"permission": {"default": "sqlite"}})).api
    owner = Scope(org="acme", user="owner")
    reader = Scope(org="acme", user="reader")
    row = TableRow(7, {"name": "sample"})
    columns = [TableColumn("name", "name", str)]
    source = TableSource("form", "v1", "sheet")
    auth = internal_context(ScopedAuthenticator(reader))
    denied = write_table_rows(
        api, [row], source=source, columns=columns, scope=owner, security=auth
    )
    assert denied[0].outcome.error_type == "PermissionDeniedError"
    ok = write_table_rows(api, [row], source=source, columns=columns, scope=reader, security=auth)
    assert ok[0].outcome.units


def _ctx():
    return Scope(org="acme", user="alice"), MagicMock()


def test_write_table_rows_mixed_results_and_context() -> None:
    scope, security = _ctx()
    source = TableSource("form_1", "v2", "sheet_A")
    columns = [TableColumn("sku", "sku", str), TableColumn("price", "price", int)]
    rows = [
        TableRow(9, {"sku": "001", "price": 10, "extra_col": "drop"}),
        TableRow(12, {"sku": "x"}),
        TableRow(14, {"sku": "y", "price": 30}),
    ]
    api = MagicMock()
    api.batch_add.return_value = BatchWriteResult(
        outcomes=[
            BatchWriteOutcome(index=0, item=BatchWriteItem(content="")),
            BatchWriteOutcome(index=1, error="timeout", item=BatchWriteItem(content="y")),
        ]
    )
    results = write_table_rows(
        api, rows, source=source, columns=columns, scope=scope, security=security
    )
    assert len(results) == 3
    assert results[0] == TableRowResult(index=0, number=9, outcome=results[0].outcome, error="")
    assert results[1].outcome is None and "price" in results[1].error
    assert results[2].outcome.error == "timeout"
    assert results[2].number == 14
    api.batch_add.assert_called_once()
    args, kwargs = api.batch_add.call_args
    assert kwargs["scope"] is scope and kwargs["security"] is security
    assert kwargs["system_metadata"] == {"infer": False}
    assert kwargs.get("continue_on_error") is True
    assert kwargs.get("source_ref") is None and "operation_id" not in kwargs
    items = args[0]
    assert len(items) == 2
    content = json.loads(items[0].content)
    assert content["cell_sku"] == "001" and "extra_col" not in content
    assert items[0].user_metadata == content
    assert all(item.source_ref == "" for item in items)


@pytest.mark.parametrize(
    "cases",
    [
        (
            (TableSource("f", "v", "s"), [TableColumn("a", "a", int), TableColumn("b", "a", int)]),
            (TableSource("f", "v", "s"), [TableColumn("a", "a", str), TableColumn("a", "b", int)]),
        ),
    ],
    ids=["dup_field_dup_column"],
)
def test_validation_raises_before_batch(cases) -> None:
    scope, security = _ctx()
    api = MagicMock()
    with pytest.raises(ValueError):
        TableSource(" ", "v", "s")
    with pytest.raises(ValueError):
        TableColumn("", "a", str)
    for source, columns in cases:
        with pytest.raises(ValueError):
            write_table_rows(
                api,
                [TableRow(1, {"a": "x"})],
                source=source,
                columns=columns,
                scope=scope,
                security=security,
            )
    api.batch_add.assert_not_called()


@pytest.mark.parametrize(
    "rows,kind",
    [
        ([TableRow(1, {"a": True})], int),
        ([TableRow(1, {"a": " "})], str),
        ([TableRow(1, {"a": nan})], float),
        ([TableRow(0, {"a": "x"})], str),
        ([TableRow(-1, {"a": "x"})], str),
        ([TableRow(1, {"a": "x"}), TableRow(1, {"a": "y"})], str),
    ],
    ids=["bool_as_int", "blank_str", "nan_value", "zero_row", "negative_row", "dup_rows"],
)
def test_row_level_errors_do_not_raise(rows, kind) -> None:
    scope, security = _ctx()
    api = MagicMock()
    results = write_table_rows(
        api,
        rows,
        source=TableSource("f", "v", "s"),
        columns=[TableColumn("a", "a", kind)],
        scope=scope,
        security=security,
    )
    assert all(r.error and r.outcome is None for r in results)
    assert sum(1 for r in results if r.error) == len(rows)
    api.batch_add.assert_not_called()


def test_batch_error_propagates() -> None:
    scope, security = _ctx()
    api = MagicMock()
    api.batch_add.side_effect = RuntimeError("batch failure")
    with pytest.raises(RuntimeError, match="batch failure"):
        write_table_rows(
            api,
            [TableRow(1, {"a": "x"})],
            source=TableSource("f", "v", "s"),
            columns=[TableColumn("a", "a", str)],
            scope=scope,
            security=security,
        )


def test_receipt_index_mismatch_raises_runtime_error() -> None:
    scope, security = _ctx()
    api = MagicMock()
    api.batch_add.return_value = BatchWriteResult(
        outcomes=[BatchWriteOutcome(index=99, item=BatchWriteItem(content=""))]
    )
    with pytest.raises(RuntimeError):
        write_table_rows(
            api,
            [TableRow(1, {"a": "x"})],
            source=TableSource("f", "v", "s"),
            columns=[TableColumn("a", "a", str)],
            scope=scope,
            security=security,
        )


def test_table_source_filters() -> None:
    source = TableSource("f", "v", "s")
    assert source.filters() == {
        "user_metadata.table_form_id": "f",
        "user_metadata.table_version": "v",
        "user_metadata.table_sheet": "s",
    }
    assert source.filters(number=9) == {
        "user_metadata.table_form_id": "f",
        "user_metadata.table_version": "v",
        "user_metadata.table_sheet": "s",
        "user_metadata.table_row": 9,
    }
