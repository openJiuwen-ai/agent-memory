from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .codec import MemoryProtocolError, RpcBusinessError, strict_json_loads


@dataclass(frozen=True)
class HostCallContext:
    """Trusted binding context; never copied from the request body."""

    account_id: str
    client_id: str
    binding: str
    session_id: str | None = None


class RpcFailure(Exception):
    def __init__(
        self,
        reason: str,
        *,
        data: dict[str, Any] | None = None,
        code: int = -32000,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.data = data
        self.code = code


class HostDispatcher:
    """Reusable JSON-RPC envelope/parameter dispatcher for Host implementations.

    Authentication, grants and semantic validation belong to the supplied
    handler. The dispatcher validates the public JSON-RPC envelope and keeps
    responses in the protocol-defined error layers.
    """

    def __init__(
        self,
        handler: Callable[[str, dict[str, Any], HostCallContext], dict[str, Any]],
        *,
        supported_versions: list[str] | None = None,
    ) -> None:
        self.handler = handler
        self.supported_versions = supported_versions or ["2026-12-25"]

    def handle_message(
        self,
        message: dict[str, Any],
        context: HostCallContext,
    ) -> dict[str, Any]:
        request_id = message.get("id")
        if (
            not isinstance(message, dict)
            or message.get("jsonrpc") != "2.0"
            or "id" not in message
            or not isinstance(message.get("method"), str)
        ):
            return self._error(None, -32600, "Invalid Request")
        if message["method"] not in {
            "memory/initialize",
            "memory/write",
            "memory/recall",
            "memory/forget",
        }:
            return self._error(request_id, -32601, "Method not found")
        params = message.get("params")
        if not isinstance(params, dict):
            return self._error(request_id, -32602, "Invalid params")
        try:
            result = self.handler(message["method"], params, context)
        except RpcFailure as error:
            if error.code == -32000:
                data = {"reason": error.reason, **(error.data or {})}
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {
                        "code": -32000,
                        "message": error.reason,
                        "data": data,
                    },
                }
            return self._error(request_id, error.code, error.reason, error.data)
        except RpcBusinessError as error:
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {
                    "code": -32000,
                    "message": error.reason,
                    "data": error.business_data,
                },
            }
        if not isinstance(result, dict):
            return self._error(request_id, -32603, "Internal error")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def handle_json(
        self,
        raw: str | bytes,
        context: HostCallContext,
    ) -> dict[str, Any]:
        try:
            text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
            message = strict_json_loads(text)
        except (UnicodeDecodeError, ValueError):
            return self._error(None, -32700, "Parse error")
        if not isinstance(message, dict):
            return self._error(None, -32600, "Invalid Request")
        return self.handle_message(message, context)

    @staticmethod
    def _error(
        request_id: Any,
        code: int,
        message: str,
        data: Any = None,
    ) -> dict[str, Any]:
        error: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        return {"jsonrpc": "2.0", "id": request_id, "error": error}


__all__ = [
    "HostCallContext",
    "HostDispatcher",
    "MemoryProtocolError",
    "RpcFailure",
]
