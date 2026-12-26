# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""JSON contracts for MemoryAPI calls and HTTP configuration management.

HTTP and CLI expose every public ``MemoryAPI`` method under the same name.
This module derives accepted fields, defaults and Python target types from the
``MemoryAPI`` signature so the transport cannot silently grow a second API.
Authenticated ``security`` is the sole parameter that never comes from JSON.
HTTP configuration calls use the running instance's configuration service.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import inspect
import json
import types
import typing
from collections.abc import Awaitable, Callable, Mapping, Sequence, Set
from datetime import datetime
from enum import Enum
from functools import cache
from typing import Any, get_args, get_origin, get_type_hints

from jiuwen_memory.api import (
    TRACE_OVERRIDE_KEY,
    ManagedConfiguration,
    MemoryAPI,
    RequestSecurityContext,
    TraceLevel,
    ValidationError,
    begin_api_trace,
    end_trace,
    parse_trace_spec,
    trace_event,
)

CONFIG_VERBS = frozenset({"read_config", "save_config", "test_config"})

_RESERVED_SECURITY_FIELDS = {
    "security",
    "identity",
    "actor",
    "acting_user",
    "principal",
    "authenticated_user",
}
_COORDS_WRITE_METHODS = frozenset({"add", "add_async", "batch_add", "batch_add_async"})


@dataclasses.dataclass(frozen=True)
class MethodContract:
    """One transport method contract derived from ``MemoryAPI``."""

    name: str
    signature: inspect.Signature
    type_hints: Mapping[str, Any]
    is_async: bool

    @property
    def contract_parameters(self) -> Mapping[str, inspect.Parameter]:
        """Return every JSON-supplied parameter, including transport-hidden keys.

        Agent tool surfaces (MCP) expose the full ``MemoryAPI`` contract; HTTP and
        CLI use :attr:`request_parameters`, which drops the keys that must not
        become transport parameters.
        """
        return {
            name: parameter
            for name, parameter in self.signature.parameters.items()
            if name not in {"self", "security"}
        }

    @property
    def request_parameters(self) -> Mapping[str, inspect.Parameter]:
        """Return the HTTP/CLI JSON parameters, excluding internal-only keys."""
        excluded = _INTERNAL_TRANSPORT_PARAMETERS.get(self.name, frozenset())
        return {
            name: parameter
            for name, parameter in self.contract_parameters.items()
            if name not in excluded
        }


_INTERNAL_TRANSPORT_PARAMETERS = {
    "add": frozenset({"operation_id"}),
    "add_async": frozenset({"operation_id"}),
    "batch_add": frozenset({"operation_id"}),
    "batch_add_async": frozenset({"operation_id"}),
}


def api_method_names() -> frozenset[str]:
    """Return the public abstract methods exposed by HTTP and CLI.

    Only abstract ``MemoryAPI`` methods are transport verbs. Declared optional
    capabilities (``supports_operation_receipt`` and its family) are non-abstract
    defaults, so they never become transport verbs; the receipt probe is an
    in-process port and must not be reachable from a remote caller.
    """
    return frozenset(MemoryAPI.__abstractmethods__)


def is_known_verb(verb: str) -> bool:
    """Return whether ``verb`` names a public ``MemoryAPI`` method."""
    return verb in api_method_names()


@cache
def method_contract(verb: str) -> MethodContract:
    """Build the transport contract for one public ``MemoryAPI`` method."""
    if not is_known_verb(verb):
        raise ValidationError(f"unknown MemoryAPI method: {verb!r}")
    method = getattr(MemoryAPI, verb)
    return MethodContract(
        name=verb,
        signature=inspect.signature(method),
        type_hints=get_type_hints(method),
        is_async=inspect.iscoroutinefunction(method),
    )


def parse_request(
    verb: str, raw: Any, *, allow_internal: bool = False
) -> dict[str, Any]:
    """Validate and decode one JSON object into same-named ``MemoryAPI`` arguments.

    ``allow_internal`` is for agent tool surfaces such as MCP: they expose the full
    API contract, including keys that HTTP/CLI deliberately hide.
    """
    if not isinstance(raw, dict):
        raise ValidationError("request body must be a JSON object")
    contract = method_contract(verb)
    parameters = (
        contract.contract_parameters if allow_internal else contract.request_parameters
    )

    for name in raw:
        if name in _RESERVED_SECURITY_FIELDS or name.startswith("actor_"):
            raise ValidationError(f"field {name!r} is supplied by authentication")
        if name not in parameters:
            raise ValidationError(f"unknown field for MemoryAPI.{verb}: {name!r}")

    missing = [
        name
        for name, parameter in parameters.items()
        if parameter.default is inspect.Parameter.empty and name not in raw
    ]
    if missing:
        joined = ", ".join(repr(name) for name in missing)
        raise ValidationError(f"missing required field(s) for MemoryAPI.{verb}: {joined}")

    decoded: dict[str, Any] = {}
    for name, value in raw.items():
        annotation = contract.type_hints.get(name, Any)
        decoded[name] = _decode_argument(verb, name, value, annotation)
    return decoded


def transient_metadata_fields(verb: str) -> dict[str, Any]:
    """Write-only transport inputs accepted alongside stored metadata values."""
    if verb not in _COORDS_WRITE_METHODS:
        return {}
    fields = {"coords": dict[str, str]}
    if verb in {"add", "add_async"}:
        fields["sources"] = list[dict[str, str]]
    return fields


def _decode_argument(verb: str, name: str, value: Any, annotation: Any) -> Any:
    if name == "system_metadata" and isinstance(value, dict) and verb in _COORDS_WRITE_METHODS:
        metadata = dict(value)
        transient = {
            key: _decode(metadata.pop(key), hint, path=f"{name}.{key}")
            for key, hint in transient_metadata_fields(verb).items()
            if key in metadata
        }
        return {**_decode(metadata, annotation, path=name), **transient}
    return _decode(value, annotation, path=name)


def video_payload_id(project: str, uri: str) -> str:
    """Identify a Work video by project and URI within the authorized scope."""
    identity = json.dumps(["video", project, uri], ensure_ascii=False)
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _prepare_work_video(api: Any, arguments: dict[str, Any], security: Any) -> None:
    # Generic background imports own their IDs and perform admission in the worker.
    metadata = arguments.get("system_metadata") or {}
    uri = arguments["content"]
    if metadata.get("pipeline") != "video" or not uri.startswith("file:///"):
        return
    project = str(metadata.get("project") or "")
    wire_id = video_payload_id(project, uri)
    identifiers = (arguments["payload_id"], arguments["source_ref"], metadata.get("payload_id"))
    if any(value != wire_id for value in identifiers):
        return

    canonical = api.prepare_video_ingest(
        uri, arguments["scope"], security=security, project=project,
    )
    payload_id = video_payload_id(project, canonical)
    arguments.update(
        content=canonical, payload_id=payload_id, source_ref=payload_id,
        system_metadata={**metadata, "payload_id": payload_id},
    )


async def _await_api_result(result: Awaitable[Any]) -> Any:
    return await result


def invoke_api(
    api: Any, verb: str, payload: Any, security: Any, *, allow_internal: bool = False,
    check_request: Callable[[str, dict[str, Any]], None] | None = None,
) -> Any:
    """Call the same-named MemoryAPI method and serialize its original result.

    横切 trace：一次调用即一个 trace 作用域（begin/end）。请求级覆盖
    ``payload["extensions"]["trace"] = "<target>[:<level>]"`` 在参数校验前剥离，
    不进入 MemoryAPI 签名校验。
    收集到的调用树填进响应 ``trace`` 键：dict 结果直接加键，其余结果（如 ``add``
    的列表）包成 ``{"result": ..., "trace": ...}``——仅在有 trace 时变形。
    异常时调用树挂在异常上，由各 surface 经 :func:`error_trace` 取出放进错误体。
    ``trace`` verb 是血缘回溯接口，语义不同，不叠加。
    """
    payload, target, level = pop_trace_target(payload)
    token = begin_api_trace(api, target, level=level)
    try:
        trace_event("Access", "request", {
            "method": verb, "fields": sorted(payload) if isinstance(payload, dict) else [],
        }, level=TraceLevel.DEBUG)
        arguments = parse_request(verb, payload, allow_internal=allow_internal)
        if check_request is not None:
            check_request(verb, arguments)
        if verb == "submit_ingest" and arguments["source"] == "video":
            _prepare_work_video(api, arguments, security)
        result = getattr(api, verb)(**arguments, security=security)
        if method_contract(verb).is_async:
            if not inspect.isawaitable(result):
                raise TypeError(f"MemoryAPI.{verb} did not return an awaitable")
            result = asyncio.run(_await_api_result(result))
        result = to_jsonable(result)
        trace_event("Access", "response", {"method": verb, "type": type(result).__name__},
                    level=TraceLevel.DEBUG)
    except BaseException as exc:
        snapshot = end_trace(token)
        if snapshot and verb != "trace":
            setattr(exc, _ERROR_TRACE_ATTR, snapshot)
        raise
    snapshot = end_trace(token)
    if not snapshot or verb == "trace":
        return result
    if isinstance(result, dict):
        return {**result, "trace": snapshot}
    return {"result": result, "trace": snapshot}


_ERROR_TRACE_ATTR = "_memory_trace"


def error_trace(exc: BaseException) -> dict[str, Any] | None:
    """取 :func:`invoke_api` 失败时挂在异常上的调用树（无则 None）。"""
    snapshot = getattr(exc, _ERROR_TRACE_ATTR, None)
    return snapshot if isinstance(snapshot, dict) else None


def pop_trace_target(payload: Any) -> tuple[Any, str | None, TraceLevel | None]:
    """剥离请求级 trace 覆盖（仅诊断开关，不参与鉴权/路由）；非法值 fail-fast。

    返回 ``(剥离后的 payload 副本, target, level)``，不改调用方对象；``extensions``
    剥空时整键移除，其余键原样留给 :func:`parse_request` 校验。覆盖值形如
    ``"memory"`` / ``"memory:debug"`` / ``":debug"``（空 target 沿用默认实现）。
    """
    if not isinstance(payload, Mapping):
        return payload, None, None
    extensions = payload.get("extensions")
    if not isinstance(extensions, Mapping) or TRACE_OVERRIDE_KEY not in extensions:
        return payload, None, None
    spec = extensions[TRACE_OVERRIDE_KEY]
    if not isinstance(spec, str):
        raise ValidationError(
            f"extensions.{TRACE_OVERRIDE_KEY} must be a string '<target>[:<level>]'"
        )
    target, level = parse_trace_spec(spec)
    rest = {k: v for k, v in extensions.items() if k != TRACE_OVERRIDE_KEY}
    stripped = {k: v for k, v in payload.items() if k != "extensions"}
    if rest:
        stripped["extensions"] = rest
    return stripped, target, level


def invoke_configuration(
    configuration: ManagedConfiguration | None,
    verb: str,
    payload: Any,
    security: RequestSecurityContext,
) -> dict[str, Any]:
    """Validate a configuration request and delegate to the instance."""
    if not isinstance(payload, dict):
        raise ValidationError("request body must be a JSON object")
    if verb == "read_config":
        if payload:
            raise ValidationError("read_config does not accept fields")
        if configuration is None:
            return {"available": False}
        return {"available": True, **configuration.read(security=security)}

    if configuration is None:
        raise ValidationError("configuration management is unavailable")
    if verb == "test_config":
        if payload.keys() - {"model", "changes", "restore"}:
            raise ValidationError("invalid configuration test fields")
        return configuration.test_model(
            payload.get("model"), payload.get("changes", {}),
            restore=payload.get("restore", []), security=security,
        )
    if payload.keys() == {"retry"} and payload["retry"] is True:
        return configuration.retry_publication(security=security)
    if payload.keys() - {"version", "changes", "restore"}:
        raise ValidationError("invalid configuration request fields")
    return configuration.save(
        payload.get("version"), payload.get("changes", {}),
        restore=payload.get("restore", []), security=security,
    )


def to_jsonable(value: Any) -> Any:
    """Convert a ``MemoryAPI`` return value to its mechanical JSON representation."""
    if isinstance(value, Enum):
        return to_jsonable(value.value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        serialized = {}
        for field in dataclasses.fields(value):
            if field.name.startswith("_"):
                continue
            item = getattr(value, field.name)
            if isinstance(item, BaseException):
                # 内部诊断字段（如 error_obj）不是 API 对外返回的数据。
                continue
            serialized[field.name] = to_jsonable(item)
        return serialized
    if isinstance(value, Mapping):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        converted = [to_jsonable(item) for item in value]
        return sorted(converted, key=repr)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [to_jsonable(item) for item in value]
    raise TypeError(f"unsupported MemoryAPI return type: {type(value).__name__}")


def _decode(value: Any, annotation: Any, *, path: str) -> Any:
    if annotation is Any or annotation is inspect.Parameter.empty:
        return value

    origin = get_origin(annotation)
    args = get_args(annotation)

    if origin is typing.Literal:
        if not any(type(value) is type(choice) and value == choice for choice in args):
            raise ValidationError(f"{path} must be one of {args!r}")
        return value

    if origin in {types.UnionType, typing.Union}:
        if value is None and type(None) in args:
            return None
        errors: list[str] = []
        for candidate in args:
            if candidate is type(None):
                continue
            try:
                return _decode(value, candidate, path=path)
            except ValidationError as exc:
                errors.append(str(exc))
        detail = errors[-1] if errors else "no compatible type"
        raise ValidationError(f"{path} does not match the API type: {detail}")

    if value is None:
        raise ValidationError(f"{path} must not be null")
    if origin is list:
        if not isinstance(value, list):
            raise ValidationError(f"{path} must be an array")
        item_type = args[0] if args else Any
        return [
            _decode(item, item_type, path=f"{path}[{index}]") for index, item in enumerate(value)
        ]

    if origin is tuple:
        if not isinstance(value, list):
            raise ValidationError(f"{path} must be an array")
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(
                _decode(item, args[0], path=f"{path}[{index}]") for index, item in enumerate(value)
            )
        if args and len(value) != len(args):
            raise ValidationError(f"{path} must contain {len(args)} items")
        return tuple(
            _decode(item, args[index] if args else Any, path=f"{path}[{index}]")
            for index, item in enumerate(value)
        )

    if origin in {set, frozenset, Set}:
        if not isinstance(value, list):
            raise ValidationError(f"{path} must be an array")
        item_type = args[0] if args else Any
        decoded = {
            _decode(item, item_type, path=f"{path}[{index}]") for index, item in enumerate(value)
        }
        return frozenset(decoded) if origin is frozenset else decoded

    if origin in {dict, Mapping}:
        if not isinstance(value, dict):
            raise ValidationError(f"{path} must be an object")
        key_type, value_type = args if len(args) == 2 else (Any, Any)
        return {
            _decode(key, key_type, path=f"{path}.<key>"): _decode(
                item, value_type, path=f"{path}.{key}"
            )
            for key, item in value.items()
        }

    if inspect.isclass(annotation) and issubclass(annotation, Enum):
        try:
            return annotation(value)
        except (TypeError, ValueError):
            allowed = ", ".join(repr(item.value) for item in annotation)
            raise ValidationError(f"{path} must be one of: {allowed}") from None

    if annotation is datetime:
        if not isinstance(value, str):
            raise ValidationError(f"{path} must be an ISO 8601 datetime string")
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            raise ValidationError(f"{path} must be an ISO 8601 datetime string") from None

    if inspect.isclass(annotation) and dataclasses.is_dataclass(annotation):
        return _decode_dataclass(value, annotation, path=path)

    if annotation is bool:
        if not isinstance(value, bool):
            raise ValidationError(f"{path} must be a boolean")
        return value
    if annotation is int:
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValidationError(f"{path} must be an integer")
        return value
    if annotation is float:
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValidationError(f"{path} must be a number")
        return float(value)
    if annotation is str:
        if not isinstance(value, str):
            raise ValidationError(f"{path} must be a string")
        return value

    if inspect.isclass(annotation) and isinstance(value, annotation):
        return value
    raise ValidationError(f"{path} has unsupported API type {annotation!r}")


def _decode_dataclass(value: Any, cls: type, *, path: str) -> Any:
    if not isinstance(value, dict):
        raise ValidationError(f"{path} must be an object")

    fields = {field.name: field for field in dataclasses.fields(cls) if field.init}
    unknown = [name for name in value if name not in fields or name.startswith("_")]
    if unknown:
        joined = ", ".join(repr(name) for name in unknown)
        raise ValidationError(f"unknown field(s) for {path}: {joined}")

    missing: list[str] = []
    for name, field in fields.items():
        if name in value:
            continue
        if field.default is not dataclasses.MISSING:
            continue
        if field.default_factory is not dataclasses.MISSING:
            continue
        missing.append(name)
    if missing:
        joined = ", ".join(repr(name) for name in missing)
        raise ValidationError(f"missing required field(s) for {path}: {joined}")

    hints = get_type_hints(cls)
    kwargs = {
        name: _decode(item, hints.get(name, Any), path=f"{path}.{name}")
        for name, item in value.items()
    }
    try:
        return cls(**kwargs)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"invalid {path}: {exc}") from None
