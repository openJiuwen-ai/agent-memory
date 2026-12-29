# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import hashlib
import json
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator

from jiuwen_memory.config.defaults import default_config_dict
from jiuwen_memory.config.host_schema import HOST_CONFIG_SCHEMA, build_host_config_schema
from jiuwen_memory.config.host_snapshot import HostSnapshots

pytestmark = pytest.mark.unit


def test_schema_contract_and_canonical_hash():
    schema = dict(reversed(HOST_CONFIG_SCHEMA.items()))
    digest = schema.pop("schema_hash")
    raw = json.dumps(schema, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    assert hashlib.sha256(raw.encode()).hexdigest() == digest
    assert schema["schema_version"] == "1"
    groups = {group["id"]: group["label"] for group in schema["groups"]}
    assert groups.keys() == {"models", "runtime"}
    assert all(label.keys() == {"zh", "en"} for label in groups.values())
    fields = schema["properties"]
    assert fields["log_level"]["native_path"] == "memory_api.globals.log_level"
    assert fields["llm_template_id"]["binding"] == "model_template"
    assert fields["embedder_template_id"]["binding"] == "embedding_template"
    assert not fields["embedder_template_id"]["pod_override"]
    assert fields["embedder_template_id"]["apply"] == "restart_required"
    assert fields["rerank_enabled"]["apply"] == "restart_required"
    models = {"llm_template_id", "embedder_template_id"}
    basic = models | {"auto_extract", "max_concurrent"}
    advanced = {
        "capacity", "refill_per_sec", "over_fetch_factor", "min_score", "recall_max",
        "rerank_max", "log_level", "over_fetch_floor", "memory_types", "rerank_enabled",
    }
    assert fields.keys() == basic | advanced
    for key, field in fields.items():
        Draft202012Validator.check_schema(field)
        assert "widget" not in field and field["group"] in groups
        assert field["group"] == ("models" if key in models else "runtime")
        assert field["display"] == ("basic" if key in basic else "advanced")
        assert field["label"].keys() == field["unit"].keys() == {"zh", "en"}
        assert field["help"].keys() == {"zh", "en"}
        for text in field["help"].values():
            assert text.strip() and len(text) <= 35, field["native_path"]
        assert isinstance(field["pod_override"], bool)
        if "default" in field:
            assert Draft202012Validator(field).is_valid(field["default"])


@pytest.mark.parametrize("source", ["kernel", "ee"])
def test_defaults_partition_the_builtin_example_by_native_path(source):
    if source == "kernel":
        memory = default_config_dict()
        schema = HOST_CONFIG_SCHEMA
        assert schema == build_host_config_schema(memory)
    else:
        path = Path(__file__).resolve().parents[3] / "docker/jiuwenswarm-ee/config.example.yml"
        assert path.is_file() and not path.is_symlink()
        memory = yaml.safe_load(path.read_text(encoding="utf-8"))["memory_api"]
        schema = build_host_config_schema(memory)
        assert schema["schema_hash"] != HOST_CONFIG_SCHEMA["schema_hash"]
    defaults = schema["system_defaults"]
    assert {"memory_api.tokenizer", "memory_api.globals.embedder_dim",
            "memory_api.llm.default", "memory_api.embedder.default"} <= defaults.keys()
    deployment = schema["deployment_paths"]
    assert {"memory_api.markdown_store", "memory_api.shadow_index"} <= set(deployment)
    managed = {p["native_path"]: p for p in schema["properties"].values()}

    def check(name, value):
        if name in deployment:
            return
        if name in managed:
            assert managed[name]["default"] == value
        elif name in defaults:
            assert defaults[name] == value
            seen.add(name)
        else:
            assert isinstance(value, dict) and value, name
            for child, nested in value.items():
                check(f"{name}.{child}", nested)

    seen = set()
    check("memory_api", memory)
    assert seen == defaults.keys()


def test_missing_hot_handler_fails_before_assembly(tmp_path):
    schema = build_host_config_schema()
    properties = schema["properties"]
    properties["new_budget"] = dict(
        properties["recall_max"], native_path="memory_api.globals.new_budget",
    )
    with pytest.raises(ValueError, match="new_budget"):
        HostSnapshots(tmp_path, "a", "uid", lambda *_: None, pvc=False, schema=schema)
