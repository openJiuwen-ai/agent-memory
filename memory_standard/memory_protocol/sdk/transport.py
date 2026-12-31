from __future__ import annotations

import http.client
import json
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from .codec import BindingError, SessionInvalidError, TransportError


@dataclass
class TransportResponse:
    body: dict[str, Any]
    session_id: str | None = None
    http_status: int = 200
    headers: dict[str, str] = field(default_factory=dict)


class HttpTransport:
    """HTTPS binding transport. Certificate and hostname verification stay on."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        ssl_context: ssl.SSLContext | None = None,
        timeout: float = 10.0,
        audience: str = "memory-reference-host",
    ) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme != "https":
            raise ValueError("HTTPS 绑定必须使用 https:// 基址")
        if not parsed.hostname or parsed.query or parsed.fragment:
            raise ValueError("HTTPS 基址不合法（不能含 query 或 fragment）")
        if not token:
            raise ValueError("Bearer token 不能为空")
        context = ssl_context or ssl.create_default_context()
        if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
            raise ValueError("禁止关闭证书或主机名校验")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.ssl_context = context
        self.timeout = timeout
        self.audience = audience
        path = parsed.path.rstrip("/")
        self.rpc_path = f"{path}/rpc" if path else "/rpc"
        self.hostname = parsed.hostname
        self.port = parsed.port or 443

    def exchange(
        self,
        method: str,
        params: dict[str, Any],
        request_id: int | str,
        session_id: str | None = None,
    ) -> TransportResponse:
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {self.token}",
        }
        if session_id is not None:
            headers["Memory-Session-Id"] = session_id
        connection = http.client.HTTPSConnection(
            self.hostname,
            self.port,
            context=self.ssl_context,
            timeout=self.timeout,
        )
        try:
            connection.request("POST", self.rpc_path, body=body, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            response_headers = {key.lower(): value for key, value in response.getheaders()}
            status = response.status
        except (OSError, http.client.HTTPException, ssl.SSLError) as error:
            raise TransportError(f"HTTPS 请求失败: {type(error).__name__}: {error}") from error
        finally:
            connection.close()
        if status in {401, 403, 405, 415}:
            error_class = SessionInvalidError if status == 403 else BindingError
            raise error_class(
                status,
                f"HTTPS 绑定返回 {status}",
                headers=response_headers,
                body=raw.decode("utf-8", "replace"),
            )
        if status != 200:
            raise TransportError(f"HTTPS 绑定返回非预期状态 {status}")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise TransportError("HTTPS 响应不是合法的 UTF-8 JSON") from error
        return TransportResponse(
            body=payload,
            session_id=response_headers.get("memory-session-id"),
            http_status=status,
            headers=response_headers,
        )

class InProcessTransport:
    """Transport adapter for tests/Inspector, not a protocol binding by itself."""

    def __init__(
        self,
        exchange: Callable[
            [str, dict[str, Any], int | str, str | None], TransportResponse
        ],
    ) -> None:
        self._exchange = exchange

    def exchange(
        self,
        method: str,
        params: dict[str, Any],
        request_id: int | str,
        session_id: str | None = None,
    ) -> TransportResponse:
        return self._exchange(method, params, request_id, session_id)
