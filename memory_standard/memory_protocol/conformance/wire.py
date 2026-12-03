from __future__ import annotations

import http.client
import json
import ssl
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

_AUTO = object()
_UNSET = object()


@dataclass
class RawExchange:
    method: str | None
    request_id: Any
    raw_request: bytes
    http_status: int
    headers: dict[str, str]
    raw_response: bytes
    response: Any
    parse_error: str | None = None


def strict_json_loads(raw: bytes | str) -> Any:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        value: dict[str, Any] = {}
        for key, item in pairs:
            if key in value:
                raise ValueError(f"duplicate JSON key: {key}")
            value[key] = item
        return value

    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    return json.loads(
        text,
        object_pairs_hook=unique,
        parse_constant=lambda token: (_ for _ in ()).throw(
            ValueError(f"invalid JSON constant: {token}")
        ),
    )


class RawHttpsDriver:
    """Independent raw JSON-RPC driver for the HTTPS binding.

    This module deliberately uses only the standard library and its own JSON
    encoding/decoding. It does not import the SDK or Reference Host.
    """

    def __init__(
        self,
        base_url: str,
        tokens: dict[str, str],
        *,
        ca_file: str,
        timeout: float = 10.0,
        audience_header: str | None = None,
    ) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("raw HTTPS driver requires an https:// base URL")
        if parsed.query or parsed.fragment:
            raise ValueError("base URL must not carry query or fragment")
        self.base_url = base_url.rstrip("/")
        self.tokens = dict(tokens)
        self.ca_file = ca_file
        self.timeout = timeout
        self.ssl_context = ssl.create_default_context(cafile=ca_file)
        self.hostname = parsed.hostname
        self.port = parsed.port or 443
        path = parsed.path.rstrip("/")
        self.rpc_path = f"{path}/rpc" if path else "/rpc"
        self.sessions: dict[str, str] = {}
        self._request_ids = iter(range(1, 1_000_000))
        self._audience_header = audience_header

    def post(
        self,
        raw_body: bytes,
        *,
        client: str | None,
        token_override: str | None = None,
        session: Any = _AUTO,
        extra_headers: dict[str, str] | None = None,
        content_type: str = "application/json",
    ) -> RawExchange:
        headers = {
            "Content-Type": content_type,
            "Accept": "application/json",
        }
        token = token_override if token_override is not None else (
            self.tokens.get(client) if client else None
        )
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if session is _AUTO:
            if client is not None and client in self.sessions:
                headers["Memory-Session-Id"] = self.sessions[client]
        elif session is not None:
            headers["Memory-Session-Id"] = str(session)
        if extra_headers:
            headers.update(extra_headers)
        connection = http.client.HTTPSConnection(
            self.hostname,
            self.port,
            context=self.ssl_context,
            timeout=self.timeout,
        )
        try:
            connection.request("POST", self.rpc_path, body=raw_body, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            response_headers = {
                key.lower(): value for key, value in response.getheaders()
            }
            status = response.status
        finally:
            connection.close()
        parsed = None
        parse_error = None
        if raw:
            try:
                parsed = strict_json_loads(raw)
            except (ValueError, UnicodeDecodeError) as error:
                parse_error = str(error)
        method = None
        request_id = None
        try:
            request = strict_json_loads(raw_body)
            if isinstance(request, dict):
                method = request.get("method")
                request_id = request.get("id")
        except (ValueError, UnicodeDecodeError):
            pass
        return RawExchange(
            method=method,
            request_id=request_id,
            raw_request=raw_body,
            http_status=status,
            headers=response_headers,
            raw_response=raw,
            response=parsed,
            parse_error=parse_error,
        )

    def request(
        self,
        client: str,
        method: str,
        params: dict[str, Any],
        *,
        request_id: Any = _AUTO,
        session: Any = _AUTO,
        token_override: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> RawExchange:
        if request_id is _AUTO:
            request_id = next(self._request_ids)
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
        exchange = self.post(
            body,
            client=client,
            token_override=token_override,
            session=session,
            extra_headers=extra_headers,
        )
        if (
            method == "memory/initialize"
            and exchange.http_status == 200
            and isinstance(exchange.response, dict)
            and "result" in exchange.response
        ):
            session_id = exchange.headers.get("memory-session-id")
            if session_id:
                self.sessions[client] = session_id
        return exchange

    def initialize(
        self,
        client: str,
        *,
        protocol_version: str = "2026-12-25",
        shared_extensions: Any = _UNSET,
    ) -> RawExchange:
        params: dict[str, Any] = {"protocol_version": protocol_version}
        if shared_extensions is not _UNSET:
            params["shared_extensions"] = shared_extensions
        return self.request(client, "memory/initialize", params)

    def write(self, client: str, params: dict[str, Any]) -> RawExchange:
        return self.request(client, "memory/write", params)

    def recall(self, client: str, params: dict[str, Any]) -> RawExchange:
        return self.request(client, "memory/recall", params)

    def forget(self, client: str, params: dict[str, Any]) -> RawExchange:
        return self.request(client, "memory/forget", params)

    def reset_sessions(self) -> None:
        self.sessions.clear()
