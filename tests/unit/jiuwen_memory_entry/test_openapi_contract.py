# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""OpenAPI 契约验收（C3-lite / F12）：/openapi.json 由 MemoryAPI 签名机械派生。

规格：
- 覆盖全部 MemoryAPI 抽象方法 + 两个配置动词（POST /v1/<verb>），单一事实来源是
  签名（api_contract.method_contract），不得存在第二套手工维护的契约；
- 请求 schema 按 api_contract._decode 支持的类型分支一一映射；``security`` 及全部
  受保留身份字段绝不出现在请求 schema；
- 响应面宽松（to_jsonable 过滤语义不可从 dataclass 反推）；错误 envelope 统一描述；
- 运维端点 /healthz /readyz /openapi.json 与 key 管理端点 /v1/admin/keys 入档。
"""

from __future__ import annotations

import importlib
import json
import os
import sys
import threading
import urllib.request

import pytest

pytestmark = pytest.mark.unit

_BOOT_DIR = "jiuwen_memory_entry/http_server"
_CORE_DIR = os.path.join("jiuwen_memory_entry", "core")
for _p in (_BOOT_DIR, _CORE_DIR, "."):
    if _p not in sys.path:
        sys.path.append(_p)

_mod = importlib.import_module("jiuwen_memory_entry.http_server.__main__")  # noqa: E402
openapi_contract = importlib.import_module(  # noqa: E402
    "jiuwen_memory_entry.core.openapi_contract"
)
from jiuwen_memory.api import CredentialRequirements, MemoryAPI  # noqa: E402


def _document():
    return openapi_contract.build_document(
        key_management=True, key_listing=True, requirements=CredentialRequirements(api_key=True)
    )


def test_document_is_openapi_3_1_with_info() -> None:
    doc = _document()
    assert doc["openapi"].startswith("3.1")
    assert doc["info"]["title"]
    assert doc["info"]["version"]


def test_every_public_method_has_post_path() -> None:
    doc = _document()
    verbs = set(MemoryAPI.__abstractmethods__) | {"read_config", "save_config"}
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


def test_ops_and_admin_endpoints_documented() -> None:
    doc = _document()
    assert "get" in doc["paths"]["/healthz"]
    assert "get" in doc["paths"]["/readyz"]
    assert "get" in doc["paths"]["/openapi.json"]
    assert "post" in doc["paths"]["/v1/admin/keys"]
    assert "ROOT" in doc["paths"]["/v1/admin/keys"]["post"]["summary"]
    assert doc["security"] == [{"BearerAuth": []}, {"ApiKeyAuth": []}]
    for path in ("/healthz", "/readyz", "/openapi.json"):
        assert doc["paths"][path]["get"]["security"] == []
    for item in doc["paths"].values():
        for operation in item.values():
            for response in operation["responses"].values():
                assert response.get("description") or "$ref" in response


def test_success_response_described_loosely() -> None:
    """响应面宽松是记录在案的决策：200 schema 不从返回值反推。"""
    doc = _document()
    schema = doc["paths"]["/v1/search"]["post"]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]
    assert schema == {}


def test_endpoint_serves_cached_document() -> None:
    profiles = importlib.import_module("profiles")
    config = _mod.with_local_dev_security(profiles.load_config([profiles.OFFLINE]))
    srv = _mod.HttpServer.build(config)

    httpd = srv.open_listener("127.0.0.1", 0)
    httpd.daemon_threads = True
    port = httpd.server_address[1]
    worker = threading.Thread(target=httpd.serve_forever, daemon=True)
    worker.start()
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/openapi.json", timeout=20
        ) as response:
            assert response.headers.get_content_type() == "application/json"
            payload = json.load(response)
        assert payload["security"] == []
        assert payload["openapi"].startswith("3.1")
        assert "/v1/add" in payload["paths"]
        assert "/v1/admin/keys" not in payload["paths"]
    finally:
        httpd.shutdown()
        worker.join()
        httpd.server_close()
        srv.close()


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


_TRUSTED_HEADERS = ("x-org-id", "x-principal-type", "x-principal-id")


@pytest.mark.parametrize(
    "target,params,required_headers,needs_key",
    [
        ("dev", {"identities": {"selector": {"actor": {"org": "o", "user": "u"}}}}, (), True),
        ("api_key", {}, (), True),
        ("local_token", {}, (), True),
        ("trusted", {"gateway_key": "test-gateway"}, _TRUSTED_HEADERS, True),
        ("trusted", {"allow_no_gateway_key": True}, _TRUSTED_HEADERS, False),
    ],
)
def test_configured_instance_describes_credential_inputs(
    target, params, required_headers, needs_key, tmp_path
) -> None:
    profiles = importlib.import_module("profiles")
    if target == "local_token":
        params = {"db_path": str(tmp_path / "tokens.db")}
    layer = {"memory_api": {
        "security": {"default": {"target": "standard", "params": {"authenticator": "configured"}}},
        "authenticator": {"configured": {"target": target, "params": params}},
    }}
    srv = _mod.HttpServer.build(profiles.load_config([profiles.OFFLINE, layer]))
    try:
        doc = srv.openapi_document()
        headers = {name: [] for name in required_headers}
        expected = [headers]
        if needs_key:
            expected = [{**headers, key: []} for key in ("BearerAuth", "ApiKeyAuth")]
        assert doc["security"] == expected
        schemes = doc["components"]["securitySchemes"]
        for name in required_headers:
            assert schemes[name] == {"type": "apiKey", "in": "header", "name": name}
        assert "test-gateway" not in json.dumps(doc)
    finally:
        srv.close()


def test_undeclared_authentication_identified_in_document() -> None:
    doc = openapi_contract.build_document(
        key_management=False, key_listing=False, requirements=None
    )
    assert doc["x-credential-requirements-declared"] is False
    assert "security" not in doc
    assert doc["paths"]["/readyz"]["get"]["security"] == []
