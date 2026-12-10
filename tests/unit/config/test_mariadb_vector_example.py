# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate the MariaDB vector example after the entry point expands its environment."""

from pathlib import Path

import pytest

from jiuwen_memory.config.context import AssemblyContext
from jiuwen_memory.config.defaults import default_context
from jiuwen_memory_entry.core.config_loader import load_layer

pytestmark = pytest.mark.unit
_ROOT = Path(__file__).resolve().parents[3]


def test_all_named_vector_ports_use_separate_persistent_tables(monkeypatch):
    dsn = "mariadb://service@database/agent_memory"
    monkeypatch.setenv("MARIADB_DSN", dsn)
    layer = load_layer(str(_ROOT / "examples/mariadb-vector.yml"))
    existing = default_context().merged(AssemblyContext.from_dict({
        "kv_store": {"default": {"target": "postgres", "params": {"dsn": "postgresql://db/mem"}}}
    }))
    context = existing.merged(AssemblyContext.from_dict(layer["memory_api"]))

    assert context.globals["vector_enabled"] is True
    kv = context.lookup("kv_store", "default")
    assert (kv.target, kv.params["dsn"]) == ("postgres", "postgresql://db/mem")
    vectors = [
        context.lookup("vector_store", name)
        for name in ("default", "layers_l0", "layers_l1", "schema_entities")
    ]
    assert {(spec.target, spec.params["dsn"]) for spec in vectors} == {("mariadb", dsn)}
    assert {spec.params["dim"] for spec in vectors} == {context.globals["embedder_dim"]}
    tables = {spec.params["table"] for spec in vectors}
    assert len(tables) == len(vectors)
    ddl = (_ROOT / "scripts/mariadb_vector_schema.sql").read_text()
    for table in tables:
        assert f"CREATE TABLE IF NOT EXISTS {table} " in ddl
