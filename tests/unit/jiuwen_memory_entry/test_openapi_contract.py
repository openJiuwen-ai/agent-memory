# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Contract verification for static OpenAPI from the delivered profiles."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from jiuwen_memory.api import MemoryAPI, ValidationError
from jiuwen_memory_entry.core import openapi_contract, profiles
from jiuwen_memory_entry.core.config_loader import load_layer

pytestmark = pytest.mark.unit
_ROOT = Path(__file__).resolve().parents[3]


def _document():
    path = _ROOT / "deploy/docker/online/config.yml"
    return openapi_contract.build_document(profiles.load_config([load_layer(str(path))]))


def test_document_is_openapi_3_1_with_info() -> None:
    doc = _document()
    assert doc["openapi"].startswith("3.1")
    assert doc["info"]["title"]
    assert doc["info"]["version"]


def test_every_public_method_has_post_path() -> None:
    doc = _document()
    verbs = set(MemoryAPI.__abstractmethods__) | {
        "read_config", "save_config", "test_config", "audio_evidence",
    }
    for verb in verbs:
        path = doc["paths"].get(f"/v1/{verb}")
        assert path is not None, f"缺少 /v1/{verb}"
        assert "post" in path
        assert path["post"]["operationId"] == verb
    documented = {
        path.removeprefix("/v1/")
        for path in doc["paths"]
        if path.startswith("/v1/") and not path.startswith("/v1/admin/")
    }
    assert documented == verbs


def test_add_request_schema_maps_fields_and_types() -> None:
    doc = _document()
    schema = doc["paths"]["/v1/add"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert schema["type"] == "object"
    assert schema["required"] == sorted(["content", "scope"])
    assert schema["properties"]["content"]["type"] == "string"
    tags = schema["properties"]["tags"]
    assert tags["anyOf"][0] == {"type": "array", "items": {"type": "string"}}
    assert {"type": "null"} in tags["anyOf"]  # list[str] | None
    assert schema["properties"]["scope"]["type"] == "object"


def test_search_top_k_maps_integer() -> None:
    doc = _document()
    schema = doc["paths"]["/v1/search"]["post"]["requestBody"]["content"]["application/json"][
        "schema"
    ]
    assert schema["properties"]["top_k"]["type"] == "integer"
    assert "query" in schema["required"]


def test_security_never_appears_in_request_schemas() -> None:
    """受保留身份字段（security/actor_*/identity…）是认证边界注入，绝不进契约。"""
    doc = _document()
    reserved = {"security", "identity", "actor", "acting_user", "principal", "authenticated_user"}
    for path, item in doc["paths"].items():
        post = item.get("post")
        if post is None or path.startswith("/v1/admin"):
            # 管理端点的 actor 是载荷中的目标主体声明，不属于保留身份注入面。
            continue
        schema = (
            post.get("requestBody", {})
            .get("content", {})
            .get("application/json", {})
            .get("schema", {})
        )
        leaked = reserved & set(schema.get("properties", {}))
        assert not leaked, f"{path} 泄漏受保留字段: {leaked}"


def test_enum_literal_and_datetime_map() -> None:
    doc = _document()
    schema = doc["paths"]["/v1/evolve"]["post"]["requestBody"]["content"]["application/json"][
        "schema"
    ]
    mode = schema["properties"]["mode"]
    assert "enum" in mode, "Literal 分支必须映射为 enum"


def test_error_envelope_component() -> None:
    doc = _document()
    error_schema = doc["components"]["schemas"]["ErrorEnvelope"]
    assert error_schema["required"] == ["error", "message", "retryable"]
    assert error_schema["properties"]["retryable"]["type"] == "boolean"
    add_post = doc["paths"]["/v1/add"]["post"]
    assert add_post["responses"]["default"]["$ref"] == "#/components/responses/Error"


def test_liveness_and_api_key_security():
    doc = _document()
    assert doc["paths"]["/healthz"]["get"]["security"] == []
    excluded = {"/readyz", "/openapi.json", "/v1/admin/keys", "/v1/admin/keys/revoke"}
    assert excluded.isdisjoint(doc["paths"])
    assert doc["security"] == [{"BearerAuth": []}, {"ApiKeyAuth": []}]
    for item in doc["paths"].values():
        for operation in item.values():
            assert all(
                response.get("description") or "$ref" in response
                for response in operation["responses"].values()
            )


def test_success_response_described_loosely() -> None:
    """响应面宽松是记录在案的决策：200 schema 不从返回值反推。"""
    doc = _document()
    schema = doc["paths"]["/v1/search"]["post"]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]
    assert schema == {}


def test_http_only_parameters_and_retry_publication() -> None:
    add = openapi_contract.request_schema("add")
    assert not add["additionalProperties"]
    metadata = add["properties"]["system_metadata"]["anyOf"][0]
    assert metadata["properties"]["coords"]["additionalProperties"] == {"type": "string"}
    assert metadata["properties"]["sources"]["type"] == "array"
    assert "trace" in add["properties"]["extensions"]["properties"]
    save = _document()["paths"]["/v1/save_config"]["post"]["requestBody"]
    update, retry = save["content"]["application/json"]["schema"]["oneOf"]
    assert update["required"] == ["version"]
    assert retry["properties"]["retry"] == {"const": True}


def test_test_config_request_schema() -> None:
    schema = _document()["paths"]["/v1/test_config"]["post"]["requestBody"][
        "content"
    ]["application/json"]["schema"]
    assert schema["required"] == ["model"]
    assert set(schema["properties"]) == {"model", "changes", "restore"}
    assert schema["properties"]["changes"] == {"type": "object"}
    assert schema["properties"]["restore"] == {
        "type": "array", "items": {"type": "string"},
    }


@pytest.mark.parametrize("profile", ["local", "online", "postgres"])
def test_regenerates_each_delivered_profile(profile):
    path = _ROOT / f"deploy/docker/{profile}/config.yml"
    cmd = [
        sys.executable, "-m", "jiuwen_memory_entry.core.openapi_contract", "--profile", profile,
        "--config", str(path),
    ]
    env = dict(os.environ, JIUWEN_MEMORY_HTTP_AUTH_MODE="required")
    doc = json.loads(subprocess.check_output(cmd, cwd=_ROOT, env=env))
    regenerated = json.loads(subprocess.check_output(cmd, cwd=_ROOT, env=env))
    assert doc == regenerated
    assert doc["x-delivery-profile"] == profile
    assert doc["x-authentication-mode"] == "api_key"
    assert doc["info"]["version"]
    assert doc["paths"] == _document()["paths"]


@pytest.mark.parametrize("target", ["dev", "trusted", "local_token"])
def test_rejects_unsupported_authentication(target):
    layer = {"memory_api": {
        "security": {"default": {"target": "standard", "params": {"authenticator": "issuer"}}},
        "authenticator": {"issuer": {"target": target}},
    }}
    with pytest.raises(ValidationError, match="API-key profiles"):
        openapi_contract.build_document(profiles.load_config([layer]))
