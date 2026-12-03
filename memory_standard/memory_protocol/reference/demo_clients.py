from __future__ import annotations

import copy
import hashlib
import json
import secrets
import ssl
import time
from typing import Any

from ..redaction import redact
from ..sdk.client import MemoryClient
from ..sdk.codec import (
    MemoryProtocolError,
    OutcomeUnknownError,
    RpcBusinessError,
    SessionInvalidError,
    TransportError,
    UnsupportedVersionError,
)
from ..sdk.transport import HttpTransport, TransportResponse
from .transient import TransientStore


class OperationNotSupported(Exception):
    pass


class _TracingTransport:
    def __init__(self, inner: HttpTransport, faults: list[dict[str, Any]] | None) -> None:
        self.inner = inner
        self.calls: list[dict[str, Any]] = []
        self._faults = [dict(item) for item in (faults or [])]
        self.faults_triggered: list[dict[str, Any]] = []

    def exchange(
        self,
        method: str,
        params: dict[str, Any],
        request_id: int | str,
        session_id: str | None = None,
    ) -> TransportResponse:
        call = {
            "method": method,
            "request_id": request_id,
            "base_url": self.inner.base_url,
            "has_session": session_id is not None,
        }
        if method == "memory/write":
            call["idempotency_key_sha256"] = hashlib.sha256(
                str(params.get("idempotency_key", "")).encode("utf-8")
            ).hexdigest()
            call["params_sha256"] = hashlib.sha256(
                json.dumps(
                    params,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
        try:
            response = self.inner.exchange(method, params, request_id, session_id)
        except Exception as error:
            call["error_type"] = type(error).__name__
            self.calls.append(call)
            raise
        call["http_status"] = response.http_status
        self.calls.append(call)
        for fault in self._faults:
            if fault.get("remaining", 1) <= 0:
                continue
            if fault.get("method", method) != method:
                continue
            if fault.get("after_response", True):
                fault["remaining"] = int(fault.get("remaining", 1)) - 1
                self.faults_triggered.append(
                    {"method": method, "type": "drop_response_after_commit"}
                )
                raise TransportError("injected response loss after Host response")
        return response

    def snapshot(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self.calls)


class ExampleMemoryApp:
    """A small application using the SDK's public Client path.

    It is deliberately not a protocol driver: it asks the SDK to handshake,
    call business methods, serialize retries, and expose outcome evidence.
    """

    def __init__(
        self,
        *,
        base_url: str,
        ca_file: str | None,
        token: str,
        supported_versions: list[str] | None = None,
        operations: list[str] | None = None,
        retry_unknown_write: bool = True,
        faults: list[dict[str, Any]] | None = None,
    ) -> None:
        self.base_url = base_url
        self.operations = list(
            operations or ["initialize", "recall", "write", "forget"]
        )
        self.retry_unknown_write = retry_unknown_write
        self._operation_names = {
            "initialize": "memory/initialize",
            "recall": "memory/recall",
            "write": "memory/write",
            "forget": "memory/forget",
        }
        versions = supported_versions or ["2026-12-25"]
        context = ssl.create_default_context(cafile=ca_file) if ca_file else None
        transport = _TracingTransport(
            HttpTransport(base_url, token, ssl_context=context),
            faults,
        )
        self.transport = transport
        self.client = MemoryClient(
            transport,
            protocol_version=versions[0],
            supported_versions=versions,
        )
        self.state = "created"
        self.events: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []
        self.last_correlation_id: str | None = None
        self.exit_evidence: dict[str, Any] | None = None
        self._counter = 0
        self.transient = TransientStore()

    def _event(self, kind: str, **details: Any) -> None:
        self.events.append(
            {
                "kind": kind,
                "monotonic_ms": round(time.monotonic() * 1000, 3),
                **details,
            }
        )

    def _error_data(self, error: BaseException) -> dict[str, Any]:
        if isinstance(error, RpcBusinessError):
            return {"reason": error.reason, "data": redact(error.data)}
        if isinstance(error, UnsupportedVersionError):
            return {
                "reason": error.reason,
                "supported_versions": error.supported_versions,
            }
        if isinstance(error, SessionInvalidError):
            return {"reason": "invalid_session", "http_status": error.status}
        return {"message": str(error), "error_type": type(error).__name__}

    def invoke(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        if operation not in self.operations:
            raise OperationNotSupported(operation)
        if operation not in self._operation_names:
            raise OperationNotSupported(operation)
        if self.state == "exited":
            return {
                "outcome": "process_exited",
                "message": "异常退出后的实例不再执行业务操作",
            }
        self._counter += 1
        correlation_id = f"call-{self._counter}"
        self.last_correlation_id = correlation_id
        self._event("operation_start", operation=operation, correlation_id=correlation_id)
        outcome = "ok"
        data: dict[str, Any] = {}
        try:
            if operation == "initialize":
                if "shared_extensions" in payload:
                    result = self.client.initialize(
                        shared_extensions=payload["shared_extensions"]
                    )
                else:
                    result = self.client.initialize()
                self.state = "ready"
                self.transient.max_transient_seconds = int(
                    result.get("max_transient_seconds", 120)
                )
                data = redact(result)
            elif operation == "recall":
                result = self.client.recall(
                    **{
                        key: value
                        for key, value in payload.items()
                        if key
                        in {
                            "query",
                            "ids",
                            "categories",
                            "valid_at",
                            "budget",
                            "cursor",
                        }
                    }
                )
                self.state = "ready"
                self.transient.retain(result.get("memories", []))
                data = redact(result)
            elif operation == "write":
                items = payload.get("items")
                if not isinstance(items, list):
                    raise TypeError("write input 必须包含 items 数组")
                key = payload.get("idempotency_key") or secrets.token_urlsafe(18)
                try:
                    result = self.client.write(items, idempotency_key=key)
                except OutcomeUnknownError:
                    outcome = "outcome_unknown"
                    self.state = "outcome_unknown"
                    if self.retry_unknown_write:
                        result = self.client.retry_last_write()
                        outcome = "ok_after_same_host_retry"
                        self.state = "ready"
                        data = redact(result)
                        data["retried_same_host"] = True
                        data["idempotency_key"] = key
                    else:
                        data = {
                            "idempotency_key": key,
                            "note": "结果未知；未自动重试",
                        }
                else:
                    data = redact(result)
                    data["idempotency_key"] = key
            elif operation == "forget":
                ids = payload.get("ids")
                if not isinstance(ids, list):
                    raise TypeError("forget input 必须包含 ids 数组")
                result = self.client.forget(ids)
                self.state = "ready"
                data = redact(result)
        except UnsupportedVersionError as error:
            outcome = "unsupported_version"
            self.state = "terminated_without_common_version"
            data = self._error_data(error)
        except SessionInvalidError as error:
            outcome = "invalid_session"
            self.state = "needs_reinitialize"
            data = self._error_data(error)
        except RpcBusinessError as error:
            outcome = "business_error"
            data = self._error_data(error)
        except MemoryProtocolError as error:
            outcome = type(error).__name__
            data = self._error_data(error)
        except (TypeError, KeyError) as error:
            outcome = "invalid_application_input"
            data = self._error_data(error)
        finally:
            self.transient.cleanup(
                "operation_complete" if outcome == "ok" else "operation_failure"
            )
            self._event(
                "operation_end",
                operation=operation,
                correlation_id=correlation_id,
                outcome=outcome,
            )
        return {
            "outcome": outcome,
            "correlation_id": correlation_id,
            "data": data,
            "state": self.state,
        }

    def signal(self, event: str) -> dict[str, Any]:
        correlated = self.last_correlation_id
        if event == "disconnect":
            self.state = "disconnected"
            self.transient.cleanup("disconnect")
            self.client.close()
        elif event == "resume":
            if self.state == "disconnected":
                self.state = "needs_reinitialize"
        elif event == "exit":
            self.transient.cleanup("exit")
            self.state = "exited"
            self.exit_evidence = {
                "process_state": "exited",
                "cleanup_performed": False,
                "correlation_id": correlated,
                "note": "异常退出路径不执行清理；应在 stop 前先 collect 留存证据",
            }
        elif event == "cancel":
            self.transient.cleanup("cancel")
            self.state = self.state if self.state != "ok" else "ready"
        else:
            raise ValueError(f"未知 client signal: {event}")
        self._event("signal", signal=event, correlation_id=correlated)
        response = {
            "event": event,
            "correlation_id": correlated,
            "state": self.state,
            "at_monotonic_ms": round(time.monotonic() * 1000, 3),
        }
        if self.exit_evidence is not None:
            response["exit_evidence"] = copy.deepcopy(self.exit_evidence)
        return response

    def collect(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "network_calls": self.transport.snapshot(),
            "faults_triggered": copy.deepcopy(self.transport.faults_triggered),
            "events": redact(copy.deepcopy(self.events)),
            "exit_evidence": copy.deepcopy(self.exit_evidence),
            "last_correlation_id": self.last_correlation_id,
            "transient_retained": {
                "last_write_pending": self.client.last_write is not None,
                "client_initialized": self.client.initialized,
                "no_persist": self.transient.snapshot(),
            },
            "delegated_processor_records": [],
            "cleanup_events": [
                event
                for event in self.transient.events
                if event.get("event") == "cleanup"
            ],
        }
