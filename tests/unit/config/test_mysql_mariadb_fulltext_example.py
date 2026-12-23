# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Load the standalone full-text example for both SQL dialects."""

from pathlib import Path

import pytest

from jiuwen_memory.config.context import AssemblyContext
from jiuwen_memory_entry.core.config_loader import load_layer

pytestmark = pytest.mark.unit
_ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("dialect", ["mysql", "mariadb"])
def test_fulltext_example_uses_precreated_tables(monkeypatch, dialect):
    dsn = f"{dialect}://service@database/agent_memory"
    monkeypatch.setenv("FULLTEXT_DSN", dsn)
    if dialect == "mysql":
        monkeypatch.delenv("FULLTEXT_TARGET", raising=False)
    else:
        monkeypatch.setenv("FULLTEXT_TARGET", dialect)

    layer = load_layer(str(_ROOT / "examples/mysql-mariadb-fulltext.yml"))["memory_api"]
    assert set(layer) == {"fulltext_store"}
    tables = {
        "default": "agent_memory_fulltext",
        "layers_l0": "agent_memory_fulltext_l0",
        "layers_l1": "agent_memory_fulltext_l1",
    }
    assert set(layer["fulltext_store"]) == tables.keys()
    context = AssemblyContext.from_dict(layer)
    ddl = (_ROOT / f"scripts/{dialect}_fulltext_schema.sql").read_text()
    for name, table in tables.items():
        spec = context.lookup("fulltext_store", name)
        assert spec.target == dialect
        assert spec.params["dsn"] == dsn
        assert spec.params["table"] == table
        assert spec.params["auto_create_schema"] is False
        assert f"CREATE TABLE IF NOT EXISTS {table} " in ddl
