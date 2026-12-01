# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""OpenAPI 3.1 description of the service's public JSON endpoints."""

from __future__ import annotations

import dataclasses
import enum
import importlib.metadata
import inspect
import types
import typing
from collections.abc import Mapping, Set
from datetime import datetime
from typing import Any, get_args, get_origin

from jiuwen_memory.api import TRACE_OVERRIDE_KEY, CredentialRequirements, MemoryAPI
from jiuwen_memory_entry.core.api_contract import (
    api_method_names,
    method_contract,
    transient_metadata_fields,
)

_ERROR_SCHEMA = {
    "type": "object",
    "properties": {
        "error": {"type": "string", "description": "稳定错误名（见 F07 错误语义）"},
        "message": {"type": "string"},
        "retryable": {"type": "boolean"},
        "request_id": {"type": "string"},
        "trace": {"type": "object"},
    },
    "required": ["error", "message", "retryable"],
}


def _version() -> str:
    try:
        return importlib.metadata.version("JiuwenMemory")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0"


def _schema_for(annotation: Any, stack: tuple[type, ...] = ()) -> dict[str, Any]:
    """类型注解 → JSON Schema；分支与 ``api_contract._decode`` 一一对应。

    ``stack`` 携带展开中的 dataclass 链——内核存在自引用类型（如记忆树节点），
    环形引用处降级 free-form 并终止展开（S12 已知限制）。
    """
    if annotation is Any or annotation is inspect.Parameter.empty:
        return {}
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is typing.Literal:
        return {"enum": list(args)}
    if origin in {types.UnionType, typing.Union}:
        non_none = [item for item in args if item is not type(None)]
        schemas = [_schema_for(item, stack) for item in non_none]
        if len(non_none) != len(args):
            schemas.append({"type": "null"})
        if len(schemas) == 1:
            return schemas[0]
        return {"anyOf": schemas}
    if origin is list:
        item_type = args[0] if args else Any
        return {"type": "array", "items": _schema_for(item_type, stack)}
    if origin is tuple:
        schema: dict[str, Any] = {"type": "array"}
        if args and args[-1] is not Ellipsis:
            schema["prefixItems"] = [_schema_for(item, stack) for item in args]
            schema["maxItems"] = len(args)
            schema["minItems"] = len(args)
        elif len(args) == 2:
            schema["items"] = _schema_for(args[0], stack)
        return schema
    if origin in {set, frozenset, Set}:
        schema = {"type": "array"}
        if args:
            schema["items"] = _schema_for(args[0], stack)
        return schema
    if origin in {dict, Mapping}:
        value_schema = _schema_for(args[1], stack) if len(args) == 2 else {}
        # OpenAPI 对象键恒为 string；非字符串键的解码行为以实现为准（S12 已知限制）。
        return {"type": "object", "additionalProperties": value_schema}
    if inspect.isclass(annotation) and issubclass(annotation, enum.Enum):
        return {"enum": [item.value for item in annotation]}
    if annotation is datetime:
        return {"type": "string", "description": "ISO 8601 date or datetime"}
    if annotation is bool:
        return {"type": "boolean"}
    if annotation is int:
        return {"type": "integer"}
    if annotation is float:
        return {"type": "number"}
    if annotation is str:
        return {"type": "string"}
    if inspect.isclass(annotation) and dataclasses.is_dataclass(annotation):
        if annotation in stack:
            # 自引用 dataclass：环形展开点降级 free-form（文档保持有限）。
            return {}
        try:
            hints = typing.get_type_hints(annotation)
        except (NameError, TypeError, RecursionError):
            # 自引用类型别名使 get_type_hints 无限展开（如记忆树节点）——无法静态
            # 展开，整个类型降级 free-form（S12 已知限制）。
            return {}
        properties: dict[str, Any] = {}
        required: list[str] = []
        for field in dataclasses.fields(annotation):
            if not field.init or field.name.startswith("_"):
                continue
            properties[field.name] = _schema_for(hints.get(field.name, Any), stack + (annotation,))
            if field.default is dataclasses.MISSING and (
                field.default_factory is dataclasses.MISSING
            ):
                required.append(field.name)
        schema = {"type": "object", "properties": properties, "additionalProperties": False}
        if required:
            schema["required"] = sorted(required)
        return schema
    # 兜底：未知类注解降级 free-form（与 _decode 的 isinstance 兜底分支对应）。
    return {}


def request_schema(verb: str) -> dict[str, Any]:
    """一个公开方法的请求体 schema；受保留身份字段绝不进入。"""
    contract = method_contract(verb)
    properties: dict[str, Any] = {}
    required: list[str] = []
    for name, parameter in contract.request_parameters.items():
        properties[name] = _schema_for(contract.type_hints.get(name, Any))
        if parameter.default is inspect.Parameter.empty:
            required.append(name)
    trace_schema = {"type": "string", "description": "Per-request trace target and optional level"}
    if "extensions" not in properties:
        properties["extensions"] = _object({TRACE_OVERRIDE_KEY: trace_schema}, [TRACE_OVERRIDE_KEY])
    else:
        for branch in properties["extensions"].get("anyOf", [properties["extensions"]]):
            if branch.get("type") == "object":
                branch["properties"] = {TRACE_OVERRIDE_KEY: trace_schema}
    fields = transient_metadata_fields(verb)
    if fields:
        for branch in properties["system_metadata"].get("anyOf", [properties["system_metadata"]]):
            if branch.get("type") == "object":
                branch["properties"] = {key: _schema_for(hint) for key, hint in fields.items()}
    return _object(properties, sorted(required))


def _object(properties, required=()):
    schema = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    return schema


def _operation(operation_id, summary, *, body=None, public=False, extra_responses=None):
    response = {"description": "JSON response", "content": {"application/json": {"schema": {}}}}
    operation = {
        "operationId": operation_id,
        "summary": summary,
        "responses": {
            "200": response,
            "default": {"$ref": "#/components/responses/Error"},
            **(extra_responses or {}),
        },
    }
    if public:
        operation["security"] = []
    if body is not None:
        operation["requestBody"] = {
            "required": True,
            "content": {"application/json": {"schema": body}},
        }
    return operation


def _admin_paths(*, key_listing: bool) -> dict[str, Any]:
    principal = {"type": "string", "minLength": 1}
    actor = _object(
        {
            "org": principal,
            "user": {"type": "string"},
            "agent": {"type": "string"},
        },
        ["org"],
    )
    actor["oneOf"] = [
        {"required": ["user"], "properties": {"user": principal, "agent": {"const": ""}}},
        {"required": ["agent"], "properties": {"agent": principal, "user": {"const": ""}}},
    ]
    issue = _object({"actor": actor, "role": {"enum": ["user", "admin"]}}, ["actor", "role"])
    revoke = _object({"key_fp": {"type": "string", "pattern": "^[0-9a-f]{64}$"}}, ["key_fp"])
    keys = {
        "post": _operation("admin_issue_key", "ROOT 签发主体凭据，明文返回一次", body=issue),
    }
    if key_listing:
        keys["get"] = _operation("admin_list_keys", "ROOT 枚举凭据元数据")
    revoke_path = {
        "post": _operation("admin_revoke_key", "ROOT 按指纹撤销凭据", body=revoke),
    }
    return {"/v1/admin/keys": keys, "/v1/admin/keys/revoke": revoke_path}


def _describe_credentials(document: dict, requirements: CredentialRequirements | None) -> None:
    if requirements is None:
        document["info"]["description"] = (
            "此实例未发布凭据要求。业务调用的认证方式请参阅部署配置。"
        )
        document["x-credential-requirements-declared"] = False
        return
    schemes = {
        header: {"type": "apiKey", "in": "header", "name": header}
        for header in requirements.headers
    }
    required_headers = {header: [] for header in requirements.headers}
    alternatives = [required_headers] if required_headers else []
    if requirements.api_key:
        schemes.update({
            "BearerAuth": {"type": "http", "scheme": "bearer"},
            "ApiKeyAuth": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
        })
        alternatives = [
            {**required_headers, name: []} for name in ("BearerAuth", "ApiKeyAuth")
        ]
    document["security"] = alternatives
    document["components"]["securitySchemes"] = schemes


def build_document(
    *, key_management: bool, key_listing: bool, requirements: CredentialRequirements | None
) -> dict[str, Any]:
    """Describe the RPC, probe and API-key management surfaces."""
    paths = {}
    for verb in sorted(api_method_names()):
        method = getattr(MemoryAPI, verb)
        summary = (inspect.getdoc(method) or verb).splitlines()[0]
        paths[f"/v1/{verb}"] = {"post": _operation(verb, summary, body=request_schema(verb))}
    paths["/v1/read_config"] = {"post": _operation("read_config", "读取配置", body=_object({}))}
    save = _object(
        {
            "version": {"type": "integer", "minimum": 0},
            "changes": {"type": "object"},
            "restore": {"type": "array", "items": {"type": "string"}},
        },
        ["version"],
    )
    retry = _object({"retry": {"const": True}}, ["retry"])
    paths["/v1/save_config"] = {
        "post": _operation("save_config", "保存配置或重试发布", body={"oneOf": [save, retry]}),
    }
    for path, verb, summary in [
        ("/healthz", "healthz", "进程存活状态"),
        ("/openapi.json", "openapi", "OpenAPI 3.1 服务契约"),
    ]:
        paths[path] = {"get": _operation(verb, summary, public=True)}
    paths["/readyz"] = {
        "get": _operation(
            "readyz", "服务就绪状态", public=True,
            extra_responses={"503": {"description": "Service is not ready"}},
        ),
    }

    if key_management:
        paths.update(_admin_paths(key_listing=key_listing))

    document = {
        "openapi": "3.1.0",
        "info": {"title": "agent-memory HTTP API", "version": _version()},
        "paths": paths,
        "components": {
            "schemas": {"ErrorEnvelope": _ERROR_SCHEMA},
            "responses": {
                "Error": {
                    "description": "服务请求错误",
                    "content": {
                        "application/json": {
                            "schema": {
                                "$ref": "#/components/schemas/ErrorEnvelope",
                            }
                        }
                    },
                }
            },
        },
    }
    _describe_credentials(document, requirements)
    return document
