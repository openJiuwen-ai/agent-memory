# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""OpenAPI 3.1 契约——从 ``MemoryAPI`` 签名机械派生（C3-lite / F12）。

单一事实来源与 :mod:`api_contract` 相同：``MemoryAPI`` 抽象方法签名 +
``get_type_hints``（外加两个配置动词）。本模块**不得引入第二套业务语义**：
HTTP 新增能力时先改 MemoryAPI/配置门面，契约随之机械更新，并有单测锁定
「方法集 ↔ 路径集」一一对应。

映射范围与 :func:`api_contract._decode` 的解码分支一一对应（Literal/Union/
list/tuple/set/dict/Enum/datetime/dataclass/标量）。已知限制（S12 记录）：

- ``Any`` 注解与未知类注解降级为 free-form（空 schema）——对应实现侧
  ``api_contract._decode`` 的兜底分支，该兜底本就只有运行时校验无 schema 可派生；
- ``dict`` 的键类型恒按字符串处理（OpenAPI 对象键语义）；非字符串键的解码行为
  仍以实现为准；
- **响应面刻意宽松**：``to_jsonable`` 的过滤语义（跳 ``_`` 前缀与异常字段、set
  按 repr 排序）无法从返回类型反推，200 响应给空 schema，错误 envelope 统一描述。
"""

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

from jiuwen_memory.api import MemoryAPI
from jiuwen_memory_entry.core.api_contract import method_contract

_RESERVED_SECURITY_FIELDS = frozenset(
    {"security", "identity", "actor", "acting_user", "principal", "authenticated_user"}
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

_ADMIN_NOTE = (
    "key 管理面：仅 Role.ROOT 可达（统一认证边界 + ROOT 角色门槛），动作入审计。"
    "POST 签发返回一次性明文；GET 枚举只回指纹/主体/角色/撤销状态；"
    "POST /v1/admin/keys/revoke 按指纹吊销（幂等）。"
)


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
        schemas = [_schema_for(item) for item in non_none]
        if len(non_none) != len(args):
            schemas.append({"type": "null"})
        if len(schemas) == 1:
            return schemas[0]
        return {"anyOf": schemas}
    if origin is list:
        item_type = args[0] if args else Any
        return {"type": "array", "items": _schema_for(item_type)}
    if origin is tuple:
        # 可变长 tuple 的定长前缀语义弱于实现的 _decode 校验，宽松表达为 array。
        schema: dict[str, Any] = {"type": "array"}
        if args and args[-1] is not Ellipsis:
            schema["prefixItems"] = [_schema_for(item) for item in args]
            schema["maxItems"] = len(args)
            schema["minItems"] = len(args)
        return schema
    if origin in {set, frozenset, Set}:
        schema = {"type": "array", "uniqueItems": True}
        if args:
            schema["items"] = _schema_for(args[0])
        return schema
    if origin in {dict, Mapping}:
        value_schema = _schema_for(args[1]) if len(args) == 2 else {}
        # OpenAPI 对象键恒为 string；非字符串键的解码行为以实现为准（S12 已知限制）。
        return {"type": "object", "additionalProperties": value_schema}
    if inspect.isclass(annotation) and issubclass(annotation, enum.Enum):
        return {"type": "string", "enum": [item.value for item in annotation]}
    if annotation is datetime:
        return {"type": "string", "format": "date-time"}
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
        except Exception:
            # 自引用类型别名使 get_type_hints 无限展开（如记忆树节点）——无法静态
            # 展开，整个类型降级 free-form（S12 已知限制）。
            return {}
        properties: dict[str, Any] = {}
        required: list[str] = []
        for field in dataclasses.fields(annotation):
            if field.name.startswith("_"):
                continue
            properties[field.name] = _schema_for(
                hints.get(field.name, Any), stack + (annotation,)
            )
            if field.default is dataclasses.MISSING and (
                field.default_factory is dataclasses.MISSING
            ):
                required.append(field.name)
        schema = {"type": "object", "properties": properties}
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
        assert name not in _RESERVED_SECURITY_FIELDS, name
        assert not name.startswith("actor_"), name
        properties[name] = _schema_for(contract.type_hints.get(name, Any))
        if parameter.default is inspect.Parameter.empty:
            required.append(name)
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = sorted(required)
    return schema


def _method_description(verb: str) -> str:
    doc = (getattr(MemoryAPI, verb, None) or {}).__doc__ or ""
    first_line = doc.strip().splitlines()[0] if doc.strip() else ""
    return first_line or f"MemoryAPI.{verb}"


def _post_operation(verb: str) -> dict[str, Any]:
    return {
        "operationId": verb,
        "summary": _method_description(verb),
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": request_schema(verb)}},
        },
        "responses": {
            "200": {
                "description": "该方法返回值的 JSON 表达（原样序列化，无响应外壳）",
                "content": {"application/json": {"schema": {}}},
            },
            "default": {"$ref": "#/components/responses/Error"},
        },
    }


def build_document() -> dict[str, Any]:
    """构建完整 OpenAPI 文档；每次调用重建（HTTP 侧缓存于 server 实例）。"""
    paths: dict[str, Any] = {}
    for verb in sorted(MemoryAPI.__abstractmethods__):
        paths[f"/v1/{verb}"] = {"post": _post_operation(verb)}
    # 配置动词不经 method_contract（它们不是 MemoryAPI 方法，无签名可派生）；
    # 字段集取自 invoke_configuration 的显式校验，类型宽松（changes 为部署自定义树）。
    paths["/v1/read_config"] = {
        "post": {
            "operationId": "read_config",
            "summary": "读取运行配置（无字段；body 留空）",
            "responses": {
                "200": {"content": {"application/json": {"schema": {}}}},
                "default": {"$ref": "#/components/responses/Error"},
            },
        }
    }
    paths["/v1/save_config"] = {
        "post": {
            "operationId": "save_config",
            "summary": "保存运行配置（版本化发布，受配置门面授权约束）",
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "version": {},
                                "changes": {"type": "object"},
                                "restore": {"type": "array"},
                            },
                        }
                    }
                }
            },
            "responses": {
                "200": {"content": {"application/json": {"schema": {}}}},
                "default": {"$ref": "#/components/responses/Error"},
            },
        }
    }

    paths["/healthz"] = {
        "get": {
            "operationId": "healthz",
            "summary": "进程存活探针（不探后端；就绪判定用 /readyz）",
            "responses": {"200": {"content": {"application/json": {"schema": {}}}}},
        }
    }
    paths["/readyz"] = {
        "get": {
            "operationId": "readyz",
            "summary": "就绪探针：聚合认证器与存储端口 health()，无认证零明细",
            "responses": {
                "200": {"content": {"application/json": {"schema": {}}}},
                "503": {"content": {"application/json": {"schema": {}}}},
            },
        }
    }
    paths["/openapi.json"] = {
        "get": {
            "operationId": "openapi",
            "summary": "本文档（由 MemoryAPI 签名机械派生，非手工维护）",
            "responses": {"200": {"content": {"application/json": {"schema": {}}}}},
        }
    }
    paths["/v1/admin/keys"] = {
        "post": {
            "operationId": "admin_issue_key",
            "summary": "签发主体 API Key（明文一次性返回）",
            "description": _ADMIN_NOTE,
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "actor": {
                                    "type": "object",
                                    "properties": {
                                        "org": {"type": "string"},
                                        "user": {"type": "string"},
                                        "agent": {"type": "string"},
                                    },
                                },
                                "role": {
                                    "type": "string",
                                    "enum": ["user", "admin"],
                                },
                            },
                            "required": ["actor", "role"],
                        }
                    }
                },
            },
            "responses": {
                "200": {"content": {"application/json": {"schema": {}}}},
                "default": {"$ref": "#/components/responses/Error"},
            },
        },
        "get": {
            "operationId": "admin_list_keys",
            "summary": "枚举已登记凭据（不含明文与哈希）",
            "description": _ADMIN_NOTE,
            "responses": {
                "200": {"content": {"application/json": {"schema": {}}}},
                "default": {"$ref": "#/components/responses/Error"},
            },
        },
    }
    paths["/v1/admin/keys/revoke"] = {
        "post": {
            "operationId": "admin_revoke_key",
            "summary": "按指纹吊销主体 API Key（幂等）",
            "description": _ADMIN_NOTE,
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {"key_fp": {"type": "string"}},
                            "required": ["key_fp"],
                        }
                    }
                },
            },
            "responses": {
                "200": {"content": {"application/json": {"schema": {}}}},
                "default": {"$ref": "#/components/responses/Error"},
            },
        }
    }

    return {
        "openapi": "3.1.0",
        "info": {
            "title": "agent-memory HTTP API",
            "version": _version(),
            "description": (
                "HTTP 面与 MemoryAPI 公开方法一一对齐（POST /v1/<method_name>）。"
                "请求 schema 由方法签名机械派生；security 由认证边界注入，永不来自"
                "请求体。版本承诺见 S12：/v1 冻结至 1.0，N-1 自弃用公告起维持 ≥6 个月。"
            ),
        },
        "paths": paths,
        "components": {
            "schemas": {"ErrorEnvelope": _ERROR_SCHEMA},
            "responses": {
                "Error": {
                    "description": "稳定错误 envelope（error/message/retryable/request_id）",
                    "content": {
                        "application/json": {
                            "schema": {
                                "$ref": "#/components/schemas/ErrorEnvelope"
                            }
                        }
                    },
                }
            },
            "securitySchemes": {
                "ApiKeyAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": "Authorization: Bearer <api key>（或 X-API-Key 头）",
                }
            },
        },
    }
