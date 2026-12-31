from __future__ import annotations

import copy
import secrets
from dataclasses import dataclass, field
from typing import Any

from .codec import (
    MemoryProtocolError,
    OutcomeUnknownError,
    RpcBusinessError,
    RpcStandardError,
    SessionInvalidError,
    TransportError,
    UnsupportedVersionError,
    validate_response_envelope,
)
from .transport import TransportResponse

PROTOCOL_VERSION = "2026-12-25"
_UNSET = object()


@dataclass
class WriteOperation:
    idempotency_key: str
    params: dict[str, Any] = field(default_factory=dict)


class MemoryClient:
    """Typed convenience API over a Client transport.

    The Client owns request ids, version negotiation, session propagation and
    safe retry bookkeeping. It never manufactures a user confirmation and never
    switches Hosts automatically after an unknown write outcome.
    """

    def __init__(
        self,
        transport: Any,
        *,
        protocol_version: str = PROTOCOL_VERSION,
        supported_versions: list[str] | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        self.transport = transport
        self.protocol_version = protocol_version
        self.supported_versions = list(supported_versions or [protocol_version])
        self.timeout_seconds = timeout_seconds
        self.session_id: str | None = None
        self.initialized = False
        self.initialize_result: dict[str, Any] | None = None
        self.last_write: WriteOperation | None = None
        self._next_id = 0

    def _new_request_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _exchange(
        self,
        method: str,
        params: dict[str, Any],
    ) -> tuple[TransportResponse, dict[str, Any]]:
        request_id = self._new_request_id()
        try:
            response = self.transport.exchange(
                method, params, request_id, self.session_id
            )
        except SessionInvalidError:
            self.session_id = None
            self.initialized = False
            raise
        except TransportError as error:
            if method == "memory/write":
                raise OutcomeUnknownError(
                    f"写入结果未知，保留原 Host 与原幂等键重试: {error}"
                ) from error
            raise
        if response.http_status != 200:
            raise TransportError(f"非预期 HTTP 状态 {response.http_status}")
        body = validate_response_envelope(response.body, request_id)
        if "error" in body:
            error_value = body["error"]
            if not isinstance(error_value, dict):
                raise MemoryProtocolError("error 必须是对象")
            code = error_value.get("code")
            message = error_value.get("message")
            data = error_value.get("data")
            if code == -32000 and isinstance(data, dict) and isinstance(
                data.get("reason"), str
            ):
                reason = data["reason"]
                if reason == "unsupported_version":
                    raise UnsupportedVersionError(data)
                raise RpcBusinessError(reason, data)
            raise RpcStandardError(
                int(code) if isinstance(code, int) else -32603,
                str(message or "Unknown JSON-RPC error"),
                data,
            )
        result = body.get("result")
        if not isinstance(result, dict):
            raise MemoryProtocolError("result 必须是对象")
        return response, result

    def initialize(
        self,
        *,
        shared_extensions: Any = _UNSET,
    ) -> dict[str, Any]:
        candidate_index = 0
        self.session_id = None
        self.initialized = False
        self.initialize_result = None
        while candidate_index < len(self.supported_versions):
            version = self.supported_versions[candidate_index]
            params: dict[str, Any] = {"protocol_version": version}
            if shared_extensions is not _UNSET:
                params["shared_extensions"] = shared_extensions
            try:
                response, result = self._exchange("memory/initialize", params)
            except UnsupportedVersionError as error:
                candidate_index += 1
                if candidate_index >= len(self.supported_versions):
                    raise
                if error.supported_versions:
                    common = [
                        item
                        for item in self.supported_versions[candidate_index:]
                        if item in error.supported_versions
                    ]
                    if not common:
                        raise UnsupportedVersionError(error.business_data) from error
                    candidate_index = self.supported_versions.index(common[0])
                continue
            if not response.session_id:
                raise MemoryProtocolError("initialize 成功但绑定未返回 Memory-Session-Id")
            self.session_id = response.session_id
            self.protocol_version = str(result.get("protocol_version", version))
            self.initialize_result = result
            self.initialized = True
            return result
        raise UnsupportedVersionError({"supported_versions": []})

    def close(self) -> None:
        self.session_id = None
        self.initialized = False
        self.last_write = None

    def _require_initialized(self) -> None:
        if not self.initialized or not self.session_id:
            raise MemoryProtocolError("必须先完成 memory/initialize")

    def write(
        self,
        items: list[dict[str, Any]],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_initialized()
        key = idempotency_key or secrets.token_urlsafe(18)
        if not key:
            raise ValueError("idempotency_key 不能为空")
        operation = WriteOperation(
            idempotency_key=key,
            params={"idempotency_key": key, "items": copy.deepcopy(items)},
        )
        return self._send_write(operation)

    def _send_write(self, operation: WriteOperation) -> dict[str, Any]:
        self._require_initialized()
        try:
            _, result = self._exchange("memory/write", copy.deepcopy(operation.params))
        except RpcBusinessError as error:
            if error.reason == "in_progress":
                self.last_write = operation
            else:
                self.last_write = None
            raise
        except OutcomeUnknownError:
            self.last_write = operation
            raise
        self.last_write = None
        return result

    def retry_last_write(self) -> dict[str, Any]:
        """Retry the exact same Host, request scope, idempotency key and params."""
        if self.last_write is None:
            raise MemoryProtocolError("没有可重试的未决写入")
        return self._send_write(self.last_write)

    def remember(
        self,
        content: str,
        category: str,
        *,
        origin: str = "stated",
        **fields: Any,
    ) -> dict[str, Any]:
        item: dict[str, Any] = {
            "category": category,
            "content": content,
            "provenance": {"origin": origin},
            **fields,
        }
        return self.write([item])

    def recall(
        self,
        *,
        query: str | None = None,
        ids: list[str] | None = None,
        categories: list[str] | None = None,
        valid_at: str | None = None,
        budget: dict[str, int] | None = None,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        self._require_initialized()
        params: dict[str, Any] = {}
        if cursor is not None:
            if any(
                value is not None
                for value in (query, ids, categories, valid_at)
            ):
                raise ValueError("续页只能传 cursor 和可选 budget")
            params["cursor"] = cursor
        else:
            if query is not None:
                params["query"] = query
            if ids is not None:
                params["ids"] = list(ids)
            if categories is not None:
                params["categories"] = list(categories)
            if valid_at is not None:
                params["valid_at"] = valid_at
        if budget is not None:
            params["budget"] = dict(budget)
        _, result = self._exchange("memory/recall", params)
        return result

    def recall_all(
        self,
        *,
        query: str | None = None,
        ids: list[str] | None = None,
        categories: list[str] | None = None,
        valid_at: str | None = None,
        budget: dict[str, int] | None = None,
    ) -> list[dict[str, Any]]:
        first = self.recall(
            query=query,
            ids=ids,
            categories=categories,
            valid_at=valid_at,
            budget=budget,
        )
        memories = list(first["memories"])
        cursor = first.get("next_cursor")
        while cursor:
            page = self.recall(cursor=cursor, budget=budget)
            memories.extend(page["memories"])
            cursor = page.get("next_cursor")
        return memories

    def forget(self, ids: list[str]) -> dict[str, Any]:
        self._require_initialized()
        _, result = self._exchange("memory/forget", {"ids": list(ids)})
        return result
