from __future__ import annotations

import json
from typing import Any


class MemoryProtocolError(Exception):
    """Base class for SDK failures."""


class RpcStandardError(MemoryProtocolError):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"JSON-RPC error {code}: {message}")
        self.code = code
        self.message = message
        self.data = data


class RpcBusinessError(RpcStandardError):
    def __init__(self, reason: str, data: dict[str, Any] | None = None) -> None:
        self.reason = reason
        self.business_data = data or {}
        super().__init__(-32000, reason, self.business_data)


class UnsupportedVersionError(RpcBusinessError):
    def __init__(self, data: dict[str, Any] | None = None) -> None:
        super().__init__("unsupported_version", data)
        self.supported_versions = list(self.business_data.get("supported_versions", []))


class BindingError(MemoryProtocolError):
    def __init__(
        self,
        status: int,
        message: str,
        *,
        headers: dict[str, str],
        body: str = "",
    ) -> None:
        super().__init__(message)
        self.status = status
        self.headers = headers
        self.body = body


class SessionInvalidError(BindingError):
    pass


class TransportError(MemoryProtocolError):
    pass


class OutcomeUnknownError(TransportError):
    """A request may have reached the Host; no automatic retry is performed."""


def canonical_json(value: Any) -> str:
    """Deterministic JSON for the protocol value set (RFC 8785 subset)."""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key: {key}")
        result[key] = value
    return result


def strict_json_loads(text: str) -> Any:
    return json.loads(
        text,
        object_pairs_hook=_unique_object,
        parse_constant=lambda value: (_ for _ in ()).throw(
            ValueError(f"invalid JSON constant: {value}")
        ),
    )


def request_envelope(
    method: str,
    params: dict[str, Any],
    *,
    request_id: int | str,
) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": method,
        "params": params,
    }


def validate_response_envelope(response: Any, request_id: int | str) -> dict[str, Any]:
    if not isinstance(response, dict):
        raise MemoryProtocolError("响应必须是 JSON 对象")
    if response.get("jsonrpc") != "2.0":
        raise MemoryProtocolError("响应的 jsonrpc 必须为 2.0")
    if response.get("id") != request_id:
        raise MemoryProtocolError(
            f"响应 id {response.get('id')!r} 与请求 id {request_id!r} 不一致"
        )
    has_result = "result" in response
    has_error = "error" in response
    if has_result == has_error:
        raise MemoryProtocolError("响应必须且只能包含 result 或 error 之一")
    return response
