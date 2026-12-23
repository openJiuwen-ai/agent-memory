"""HTTP transport shared by import scripts and product MCP bridges."""

from __future__ import annotations

import ipaddress
from urllib.parse import urljoin, urlsplit

import httpx

VERBS = frozenset(
    {
        "continuity_task",
        "continuity_relation",
        "continuity_recover",
        "batch_add",
        "add",
        "search",
        "get",
    }
)


def _replayable_401(response: httpx.Response, path: str) -> bool:
    """Only retry reads or a Local authentication failure before dispatch."""
    if response.status_code != 401:
        return False
    if path in {"/v1/search", "/v1/get"}:
        return True
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("before_dispatch") is True


class _AuthenticationRejected(Exception):
    """Carry the original error result to the local bridge without exposing headers."""

    def __init__(self, result: dict) -> None:
        super().__init__("HTTP 401")
        self.result = result


class ContinuityClient:
    _verbs = VERBS
    _prefix = "/v1"
    _local_mcp = False

    def __init__(self, base_url: str, api_key: str, *, transport=None, trust_env=True):
        url = urlsplit(base_url)
        try:
            loopback = ipaddress.ip_address(url.hostname or "").is_loopback
        except ValueError:
            loopback = url.hostname == "localhost"
        if (url.scheme != "https" and not (url.scheme == "http" and loopback)) or url.username:
            raise ValueError("continuity requires HTTPS (HTTP allowed only on loopback)")
        if not api_key:
            raise ValueError("a server-issued credential is required")
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=httpx.Timeout(60, connect=5),
            transport=transport,
            follow_redirects=False,
            trust_env=trust_env,
        )

    def call(
        self, verb: str, payload: dict, *, raise_on_connect_error: bool = False,
        raise_on_auth_error: bool = False,
    ):
        if verb not in self._verbs:
            raise ValueError("unsupported continuity operation")
        try:
            options = {}
            if self._local_mcp and verb == "add":
                if payload.keys() == {"content", "scope", "system_metadata"}:
                    options["headers"] = {"X-Jiuwen-Local-MCP": "add"}
            if self._local_mcp and verb == "continuity_task":
                options["headers"] = {"X-Jiuwen-Local-MCP": "continuity_task"}
            endpoint = urljoin(f"{self._prefix}/", verb)
            response = self._http.post(endpoint, json=payload, **options)
            if raise_on_auth_error and _replayable_401(response, endpoint):
                raise _AuthenticationRejected(_error_result(response))
            if response.status_code >= 400:
                return _error_result(response)
            response.raise_for_status()
            return response.json()
        except (httpx.ConnectError, httpx.ConnectTimeout):
            if raise_on_connect_error:
                raise
            return {"status": "unknown", "error": "transport_unavailable"}
        except (httpx.HTTPError, ValueError):
            return {"status": "unknown", "error": "transport_unavailable"}

    def close(self):
        self._http.close()


class _LocalAgentClient(ContinuityClient):
    """Mark requests that need the Local service's installed-bridge context."""

    _local_mcp = True


class PortalAgentClient(ContinuityClient):
    """The core memory and task operations exposed by an HTTP Portal to installed clients."""

    _verbs = frozenset({"status", "add", "search", "continuity_task"})
    _prefix = ""

    def verify(self) -> None:
        if self.call("status", {}) != {"status": "ok"}:
            raise RuntimeError("HTTP Portal rejected the Agent installation")


def _error_result(response) -> dict:
    """Preserve a 409 write receipt instead of flattening it to "rejected" (F17 D8)."""
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    result = {"error": f"http_{response.status_code}"}
    if body.get("message"):
        result["message"] = body["message"]
    if response.status_code >= 500:
        result["status"] = "unknown"
        return result
    receipt_status = body.get("status")
    if response.status_code == 409 and receipt_status in {"partial", "unknown"}:
        result["status"] = receipt_status
        for key in ("operation_id", "refs", "retry_action"):
            if key in body:
                result[key] = body[key]
        return result
    result["status"] = "rejected"
    return result
