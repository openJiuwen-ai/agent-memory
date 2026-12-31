from __future__ import annotations

import http.client
import json
import ssl
from typing import Any
from urllib.parse import urlsplit


class Client2:
    """Second independent Client implementation with its own codec/transport."""

    def __init__(
        self,
        base_url: str,
        token: str,
        ca_file: str,
    ) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("Client2 requires https")
        self.host = parsed.hostname
        self.port = parsed.port or 443
        self.path = parsed.path.rstrip("/") + "/rpc"
        self.token = token
        self.context = ssl.create_default_context(cafile=ca_file)
        self.session: str | None = None
        self.next_id = 0

    def _request(
        self, method: str, params: dict[str, Any], *, with_session: bool = True
    ) -> dict[str, Any]:
        self.next_id += 1
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": self.next_id,
                "method": method,
                "params": params,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.token}",
        }
        if with_session and self.session:
            headers["Memory-Session-Id"] = self.session
        connection = http.client.HTTPSConnection(
            self.host, self.port, context=self.context, timeout=10
        )
        try:
            connection.request("POST", self.path, body=body, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            status = response.status
            response_session = response.getheader("Memory-Session-Id")
        finally:
            connection.close()
        if status != 200:
            return {
                "jsonrpc": "2.0",
                "id": self.next_id,
                "error": {"code": -status, "message": f"HTTP {status}"},
                "_http_status": status,
            }
        value = json.loads(raw)
        if (
            method == "memory/initialize"
            and isinstance(value, dict)
            and "result" in value
            and response_session
        ):
            self.session = response_session
        return value

    def initialize(
        self,
        supported_versions: list[str] | None = None,
    ) -> dict[str, Any]:
        versions = supported_versions or ["2026-12-25"]
        for version in versions:
            response = self._request(
                "memory/initialize",
                {"protocol_version": version},
                with_session=False,
            )
            if "result" in response:
                return response
            error = response.get("error", {})
            if error.get("data", {}).get("reason") != "unsupported_version":
                return response
        return response

    def write(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._request("memory/write", params)

    def recall(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._request("memory/recall", params)

    def forget(self, ids: list[str]) -> dict[str, Any]:
        return self._request("memory/forget", {"ids": ids})
