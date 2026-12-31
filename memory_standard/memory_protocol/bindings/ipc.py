from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from ..reference.host import InvalidSessionError, ReferenceHost
from ..sdk.codec import (
    BindingError,
    OutcomeUnknownError,
    SessionInvalidError,
    TransportError,
)
from ..sdk.transport import TransportResponse


class IpcStatusError(Exception):
    def __init__(self, status: str, message: str = "") -> None:
        super().__init__(message or status)
        self.status = status


class LocalIpcBinding:
    """Protocol-neutral simulation of the BD-19 IPC logical signature.

    The operating system's authenticated caller handle is supplied out-of-band;
    no identity is read from the JSON-RPC body. A native platform adapter must
    replace ``caller_directory`` with its verified app-signature provider.
    """

    def __init__(
        self,
        host: ReferenceHost,
        caller_directory: dict[str, str] | Callable[[str], str | None],
    ) -> None:
        self.host = host
        self._directory = caller_directory

    def _resolve(self, caller_handle: str) -> str | None:
        if callable(self._directory):
            return self._directory(caller_handle)
        return self._directory.get(caller_handle)

    def invoke(
        self,
        request: bytes,
        session: str | None,
        *,
        caller_handle: str,
    ) -> tuple[bytes, str | None]:
        client_id = self._resolve(caller_handle)
        if not client_id or client_id not in self.host.clients:
            raise IpcStatusError("unauthenticated", "OS caller signature is not registered")
        try:
            reply = self.host.receive_json(
                request, client_id=client_id, session_id=session
            )
        except InvalidSessionError as error:
            raise IpcStatusError("invalid_session", str(error)) from error
        except (ConnectionError, TimeoutError) as error:
            raise IpcStatusError("unavailable", str(error)) from error
        payload = json.dumps(
            reply.envelope, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        return payload, reply.session_id or session


class IpcTransport:
    """SDK transport over the BD-19 logical invoke signature."""

    def __init__(
        self,
        binding: LocalIpcBinding,
        *,
        caller_handle: str,
        drop_response_once: bool = False,
    ) -> None:
        self.binding = binding
        self.caller_handle = caller_handle
        self.drop_response_once = drop_response_once
        self.last_session: str | None = None

    def exchange(
        self,
        method: str,
        params: dict[str, Any],
        request_id: int | str,
        session_id: str | None = None,
    ) -> TransportResponse:
        raw = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        try:
            response, returned_session = self.binding.invoke(
                raw, session_id, caller_handle=self.caller_handle
            )
        except IpcStatusError as error:
            if error.status == "unauthenticated":
                raise BindingError(401, str(error), headers={}) from error
            if error.status == "invalid_session":
                raise SessionInvalidError(403, str(error), headers={}) from error
            if error.status == "outcome_unknown":
                raise OutcomeUnknownError(str(error)) from error
            raise TransportError(str(error)) from error
        if self.drop_response_once:
            self.drop_response_once = False
            raise TransportError("response lost after IPC invoke")
        body = json.loads(response.decode("utf-8"))
        return TransportResponse(
            body=body,
            session_id=returned_session,
            http_status=200 if "result" in body or "error" in body else 500,
            headers={},
        )
