# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Minimal standard-library client for the local service's ``/local/*`` endpoints."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from http.client import HTTPException
from time import monotonic

from jiuwen_memory_entry.local.discovery import Discovery, ServiceUnavailable

SYNC_REQUEST_TIMEOUT = 120.0
_VALIDATION_BACKOFF = 5.0
_REJECTED_TOKEN_BACKOFF = 60.0


class LeaseUnauthorized(ServiceUnavailable):
    """The service rejected the installation before granting a lease."""


def is_connection_refused(error: BaseException) -> bool:
    """Return whether an error chain represents a refused connection attempt."""
    while isinstance(error, BaseException):
        if isinstance(error, ConnectionRefusedError):
            return True
        error = getattr(error, "reason", None) or error.__cause__
    return False


class ServiceClient:
    """Bearer-token client bound to one discovery entry."""

    def __init__(self, discovery: Discovery, token: str, *, timeout: float = 10.0) -> None:
        self._discovery = discovery
        self._token = token
        self._timeout = timeout
        self._base = f"http://127.0.0.1:{discovery.port}"
        self._failed_candidate = None
        self._last_denied = False
        self._retry_after = 0.0

    @property
    def discovery(self) -> Discovery:
        return self._discovery

    def post(
        self, path: str, payload: dict, *, timeout: float | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        if not headers:
            return self._call("POST", path, payload, timeout=timeout)
        return self._call("POST", path, payload, timeout=timeout, extra_headers=headers)

    def status_response(self) -> tuple[int, dict]:
        """Return the HTTP status and body so callers can distinguish a rejected token."""
        return self._call("GET", "/local/status")

    def status(self) -> dict:
        status, body = self.status_response()
        if status != 200:
            raise ServiceUnavailable(f"status failed: HTTP {status}")
        return body

    def authenticates_installation(self, connector_id: str) -> bool:
        """Tell a rejected installation credential from a service failure."""
        status, body = self.status_response()
        if status == 401:
            return False
        if status != 200 or body.get("instance_nonce") != self._discovery.instance_nonce:
            raise ServiceUnavailable(f"installation status check failed: HTTP {status}")
        return body.get("connector_id") == connector_id

    def same_instance(self, live: Discovery) -> bool:
        """A port change alone does not replace a Local service."""
        original = self._discovery
        return (
            live.pid == original.pid and live.instance_nonce == original.instance_nonce
            and live.home == original.home
        )

    def matches_installation(self, status: dict, install_id: str, identity: dict) -> bool:
        """Verify that a candidate belongs to this service and the original connected install."""
        return (
            isinstance(status, dict)
            and status.get("instance_nonce") == self._discovery.instance_nonce
            and status.get("install_id") == install_id
            and all(identity.get(key) and status.get(key) == identity[key]
                    for key in ("actor", "connector_id", "project"))
        )

    def rotated_token(self, home, install_id: str, identity: dict) -> str | None:
        """Accept a replacement only for the same live service and installation scope."""
        try:
            path = home.installs_dir / install_id / "token"
            token = path.read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            return None
        if not token or token == self._token or not all(identity.values()):
            return None
        # The adapter serializes rotations. Coalesce failures too, without delaying
        # a different token written while the service is reloading.
        if token == self._failed_candidate and monotonic() < self._retry_after:
            return None
        code, status = self._replacement_status(home, token)
        if code == 200 and self.matches_installation(status, install_id, identity):
            return token
        # step_token publishes the file before the registry. Allow another check
        # before the next lease tick, then slow down repeated denials of the same token.
        repeated = code == 401 and self._last_denied and self._failed_candidate == token
        self._failed_candidate = token
        self._last_denied = code == 401
        self._retry_after = monotonic() + (
            _REJECTED_TOKEN_BACKOFF if repeated else _VALIDATION_BACKOFF
        )
        return None

    def _replacement_status(self, home, token: str) -> tuple[int, dict]:
        from jiuwen_memory_entry.local.discovery import live_discovery

        try:
            live = live_discovery(home)
            if live is None or not self.same_instance(live) or live.port != self._discovery.port:
                return 503, {}
            candidate = ServiceClient(live, token, timeout=self._timeout)
            return candidate.status_response()
        except (OSError, ValueError, ServiceUnavailable, HTTPException):
            # Keep the original authentication failure, including during a partial rotation.
            return 503, {}

    def health(self) -> dict:
        status, body = self._call("GET", "/local/health", authenticated=False)
        if status != 200:
            raise ServiceUnavailable(f"health failed: HTTP {status}")
        return body

    def portal_url(self) -> str:
        status, body = self.post("/portal/api/launch", {})
        if status != 200 or not isinstance(body.get("portal_url"), str):
            raise ServiceUnavailable(f"could not open Portal: HTTP {status}")
        return body["portal_url"]

    def update_model_defaults(self, changes: dict[str, str]) -> dict:
        """Publish the connected Swarm host's default model to the Local service."""
        status, body = self.post("/local/swarm/model-defaults", {"changes": changes})
        if status != 200:
            raise ServiceUnavailable(f"model configuration update failed: HTTP {status}")
        return body

    def update_media_defaults(self, models: dict) -> None:
        status, _ = self.post("/local/swarm/model-defaults", {"media": models})
        if status != 200:
            raise ServiceUnavailable(f"media configuration update failed: HTTP {status}")

    def egress(self) -> list[dict]:
        status, body = self._call("GET", "/local/egress")
        if status != 200:
            raise ServiceUnavailable(f"egress failed: HTTP {status}")
        return list(body.get("components") or [])

    def lease(self, client_id: str) -> None:
        status, body = self._call("POST", "/local/lease", {"client_id": client_id})
        if status == 401:
            raise LeaseUnauthorized("lease failed: HTTP 401")
        if status != 200:
            raise ServiceUnavailable(f"lease failed: HTTP {status} {body.get('error', '')}")

    def release(self, client_id: str) -> None:
        status, _body = self._call("DELETE", "/local/lease", {"client_id": client_id})
        if status not in (200, 204, 404):
            raise ServiceUnavailable(f"lease release failed: HTTP {status}")

    def reload(self) -> dict:
        status, body = self._call("POST", "/local/reload", {})
        if status not in (200, 202):
            raise ServiceUnavailable(f"reload failed: HTTP {status} {body.get('error', '')}")
        return body

    def _call(
        self,
        method: str,
        path: str,
        payload: dict | None = None,
        *,
        timeout: float | None = None,
        authenticated: bool = True,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        data = None
        headers = {"Accept": "application/json", **(extra_headers or {})}
        if path == "/portal/api/launch":
            headers["Origin"] = self._base
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if authenticated:
            headers["Authorization"] = f"Bearer {self._token}"
        request = urllib.request.Request(
            self._base + path, data=data, headers=headers, method=method
        )
        request_timeout = self._timeout if timeout is None else timeout
        try:
            with urllib.request.urlopen(request, timeout=request_timeout) as response:
                raw = response.read()
                return response.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                body = {}
            return exc.code, body
        except (OSError, ValueError) as exc:
            if isinstance(getattr(exc, "reason", exc), TimeoutError):
                message = f"memory service request timed out after {request_timeout:g}s"
                if (
                    path in {"/local/sync", "/local/sync/recover"}
                    and not (payload or {}).get("dry_run")
                ):
                    message += (
                        "; sync may still be running; a timeout does not mean "
                        "no data was written"
                    )
                    task_id = (payload or {}).get("task_id")
                    if path == "/local/sync" and task_id:
                        message += (
                            f". Query task {task_id} with "
                            "`jiuwen-memory sync task <host> <task-id>` before retrying"
                        )
                    else:
                        message += ". Check `jiuwen-memory sync status` before retrying"
                raise ServiceUnavailable(message) from exc
            raise ServiceUnavailable(f"memory service is unreachable: {exc}") from exc
