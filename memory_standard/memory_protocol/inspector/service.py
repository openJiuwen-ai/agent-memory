from __future__ import annotations

import copy
import json
import ssl
import threading
import uuid
from datetime import UTC, datetime
from typing import Any

from ..conformance.runner import run_vector
from ..conformance.vectors import core_shared_vector
from ..redaction import redact
from ..reference.host import ReferenceHost
from ..reference.testbed import ReferenceTestbed
from ..sdk.client import MemoryClient, WriteOperation
from ..sdk.codec import (
    BindingError,
    OutcomeUnknownError,
    RpcBusinessError,
    RpcStandardError,
    SessionInvalidError,
)
from ..sdk.transport import HttpTransport


class InspectorError(Exception):
    pass


class ConfirmationRequired(InspectorError):
    pass


def _ids(values: list[dict[str, Any]]) -> set[str]:
    return {value.get("id") for value in values if isinstance(value, dict)}


def _grant_key(grants: dict[str, list[dict[str, Any]]]) -> dict[str, list[str]]:
    return {
        client: sorted(
            json.dumps(item, ensure_ascii=False, sort_keys=True) for item in values
        )
        for client, values in grants.items()
    }


def _edge_keys(value: list[list[str]]) -> set[tuple[str, str]]:
    return {tuple(item) for item in value if len(item) == 2}


def state_change(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    old_records = {item["id"]: item for item in before.get("records", [])}
    new_records = {item["id"]: item for item in after.get("records", [])}
    updated = []
    for memory_id in sorted(set(old_records) & set(new_records)):
        old, new = old_records[memory_id], new_records[memory_id]
        fields = [
            field
            for field in (
                "category",
                "sensitivity",
                "use_constraints",
                "provenance",
                "valid_from",
                "valid_until",
                "supersedes",
                "derived_from",
            )
            if old.get(field) != new.get(field)
        ]
        if fields:
            updated.append({"id": memory_id, "fields": fields})
    old_grants = _grant_key(before.get("grants", {}))
    new_grants = _grant_key(after.get("grants", {}))
    grants_changed = []
    for client in sorted(set(old_grants) | set(new_grants)):
        if old_grants.get(client, []) != new_grants.get(client, []):
            grants_changed.append(client)
    edge_changes = {}
    for field in ("conflict_edges", "supersedes_edges", "derived_edges"):
        old_edges, new_edges = _edge_keys(
            before.get(field, [])
        ), _edge_keys(after.get(field, []))
        edge_changes[field] = {
            "added": [list(item) for item in sorted(new_edges - old_edges)],
            "removed": [list(item) for item in sorted(old_edges - new_edges)],
        }
    return {
        "added_records": sorted(set(new_records) - set(old_records)),
        "removed_records": sorted(set(old_records) - set(new_records)),
        "updated_records": updated,
        "tombstones_added": sorted(
            _ids(after.get("tombstones", [])) - _ids(before.get("tombstones", []))
        ),
        "tombstones_removed": sorted(
            _ids(before.get("tombstones", [])) - _ids(after.get("tombstones", []))
        ),
        "grants_changed": grants_changed,
        "shared_extensions_changed": before.get("shared_extensions")
        != after.get("shared_extensions"),
        "edge_changes": edge_changes,
        "audit_delta": after.get("audit_count", 0) - before.get("audit_count", 0),
        "clock": {"before": before.get("now"), "after": after.get("now")},
    }


class InspectorService:
    """State and operations behind both the Inspector CLI and local web UI."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.simulation = ReferenceTestbed()
        self.real_client: MemoryClient | None = None
        self.real_transport: HttpTransport | None = None
        self.real_info: dict[str, Any] = {"connected": False}
        self.logs: list[dict[str, Any]] = []
        self.last_run: dict[str, Any] | None = None
        self._ui_counter = 0

    def close(self) -> None:
        self.disconnect_real()
        self.simulation.close()

    def _log(
        self,
        kind: str,
        action: str,
        outcome: str,
        details: Any = None,
    ) -> None:
        self.logs.append(
            {
                "at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "kind": kind,
                "action": action,
                "outcome": outcome,
                "details": redact(details),
            }
        )
        if len(self.logs) > 500:
            self.logs = self.logs[-500:]

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            simulation_state = self.simulation.host.state(include_contents=False)
            return {
                "simulation": {
                    "state": simulation_state,
                    "clients": ["A", "B"],
                    "base_url": self.simulation.base_url,
                },
                "real": copy.deepcopy(self.real_info),
                "logs": copy.deepcopy(self.logs),
                "last_run": copy.deepcopy(self.last_run),
            }

    def _sim_call(
        self,
        action: str,
        params: dict[str, Any],
        *,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        nonce = uuid.uuid4().hex
        result = self.simulation.adapter.execute(
            run_id or f"inspector-{nonce}",
            f"step-{nonce}",
            action,
            params,
            5000,
        )
        if result["status"] != "ok":
            raise InspectorError(
                f"模拟控制动作 {action} 失败: "
                + str(result.get("evidence", {}).get("reason", result["status"]))
            )
        if action == "reset":
            self.simulation.driver.reset_sessions()
        return result["evidence"]

    def reset_simulation(self) -> dict[str, Any]:
        with self.lock:
            nonce = uuid.uuid4().hex
            evidence = self._sim_call(
                "reset",
                {"fixture": "reference-default"},
                run_id=f"inspector-reset-{nonce}",
            )
            self.last_run = None
            self._log("simulation", "reset", "ok", details={"fixture": "reference-default"})
            return evidence

    def initialize_sim(self, client: str) -> dict[str, Any]:
        with self.lock:
            if client not in {"A", "B"}:
                raise InspectorError("模拟身份只能是 A 或 B")
            exchange = self.simulation.driver.initialize(client)
            body = redact(exchange.response)
            self._log("simulation", f"initialize {client}", str(exchange.http_status), body)
            return {
                "http_status": exchange.http_status,
                "response": body,
                "session_established": client in self.simulation.driver.sessions,
            }

    def simulation_action(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action not in {
            "grant",
            "revoke",
            "advance_clock",
            "inspect",
            "set_relations",
        }:
            raise InspectorError(f"不允许的模拟控制动作: {action}")
        if action in {"grant", "revoke"}:
            aliases = {"A": "app-a", "B": "app-b"}
            if "client" in params:
                params = {**params, "client": aliases.get(params["client"], params["client"])}
        with self.lock:
            evidence = self._sim_call(action, params)
            self._log("simulation", action, "ok", evidence)
            return evidence

    def simulation_request(
        self,
        client: str,
        method: str,
        params: dict[str, Any],
        *,
        confirm: bool = False,
    ) -> dict[str, Any]:
        if client not in {"A", "B"}:
            raise InspectorError("模拟身份只能是 A 或 B")
        if method in {"memory/write", "memory/forget"} and not confirm:
            raise ConfirmationRequired("模拟写入或遗忘需要显式确认")
        if method not in {
            "memory/initialize",
            "memory/write",
            "memory/recall",
            "memory/forget",
        }:
            raise InspectorError("未知方法")
        with self.lock:
            try:
                driver = self.simulation.driver
                if method == "memory/initialize":
                    arguments = {
                        "protocol_version": str(
                            params.get("protocol_version", "2026-12-25")
                        )
                    }
                    if "shared_extensions" in params:
                        arguments["shared_extensions"] = params["shared_extensions"]
                    exchange = driver.initialize(client, **arguments)
                elif method == "memory/write":
                    exchange = driver.write(client, params)
                elif method == "memory/recall":
                    exchange = driver.recall(client, params)
                else:
                    exchange = driver.forget(client, params)
                result = redact(exchange.response)
                self._log(
                    "simulation",
                    f"{method} {client}",
                    f"http-{exchange.http_status}",
                    result,
                )
                return {
                    "http_status": exchange.http_status,
                    "response": result,
                    "headers": redact(exchange.headers),
                }
            except Exception as error:
                self._log(
                    "simulation",
                    f"{method} {client}",
                    "error",
                    {"error": f"{type(error).__name__}: {error}"},
                )
                raise InspectorError(
                    f"{type(error).__name__}: {error}"
                ) from error

    def connect_real(
        self,
        *,
        base_url: str,
        token: str,
        ca_file: str | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        with self.lock:
            self.disconnect_real()
            try:
                context = ssl.create_default_context(cafile=ca_file) if ca_file else None
                transport = HttpTransport(
                    base_url, token, ssl_context=context, timeout=timeout
                )
                client = MemoryClient(transport)
                result = client.initialize()
                self.real_transport = transport
                self.real_client = client
                self.real_info = {
                    "connected": True,
                    "base_url": base_url,
                    "binding": "https",
                    "protocol_version": client.protocol_version,
                    "session_present": bool(client.session_id),
                    "tls_verification": True,
                    "limits": redact(result.get("limits")),
                    "grants": redact(result.get("grants")),
                    "supports_sensitive_cloud": result.get("supports_sensitive_cloud"),
                }
                self._log(
                    "real",
                    "connect",
                    "ok",
                    {
                        "base_url": base_url,
                        "protocol_version": client.protocol_version,
                        "tls_verification": True,
                    },
                )
                return copy.deepcopy(self.real_info)
            except Exception as error:
                self.real_client = None
                self.real_transport = None
                self.real_info = {"connected": False}
                self._log(
                    "real",
                    "connect",
                    "error",
                    {"error": f"{type(error).__name__}: {error}"},
                )
                raise InspectorError(f"真实连接失败: {type(error).__name__}: {error}") from error

    def disconnect_real(self) -> None:
        if self.real_client is not None:
            self.real_client.close()
        self.real_client = None
        self.real_transport = None
        self.real_info = {"connected": False}
        self._log("real", "disconnect", "ok", {})

    def real_request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        confirm: bool = False,
    ) -> dict[str, Any]:
        with self.lock:
            client = self.real_client
            if client is None:
                raise InspectorError("尚未连接真实 Host")
            if method == "memory/initialize":
                raise InspectorError("重新握手请使用连接面板，不通过请求调试切换身份")
            if method not in {"memory/write", "memory/recall", "memory/forget"}:
                raise InspectorError("真实连接只支持四个核心方法；不可调用控制接口")
            if method in {"memory/write", "memory/forget"} and not confirm:
                raise ConfirmationRequired("真实写入或遗忘前必须由用户确认")
            try:
                client._require_initialized()
                if method == "memory/write":
                    operation = WriteOperation(
                        idempotency_key=str(params.get("idempotency_key", "")),
                        params=copy.deepcopy(params),
                    )
                    result = client._send_write(operation)
                elif method == "memory/recall":
                    _, result = client._exchange("memory/recall", copy.deepcopy(params))
                else:
                    _, result = client._exchange("memory/forget", copy.deepcopy(params))
                safe = redact(result)
                self._log(
                    "real",
                    method,
                    "ok",
                    {"response": safe},
                )
                return {"ok": True, "result": safe}
            except OutcomeUnknownError as error:
                self._log("real", method, "outcome_unknown", {})
                return {
                    "ok": False,
                    "error": {
                        "type": "outcome_unknown",
                        "message": str(error),
                        "note": "保留原 Host 与原幂等键；不能自动切换 Host 重试",
                    },
                }
            except SessionInvalidError as error:
                self._log("real", method, "invalid_session", {})
                return {
                    "ok": False,
                    "error": {
                        "type": "invalid_session",
                        "message": str(error),
                        "note": "请重新握手",
                    },
                }
            except RpcBusinessError as error:
                safe_data = redact(error.data)
                self._log(
                    "real",
                    method,
                    f"business-{error.reason}",
                    {"data": safe_data},
                )
                return {
                    "ok": False,
                    "error": {
                        "type": "business",
                        "code": -32000,
                        "reason": error.reason,
                        "data": safe_data,
                    },
                }
            except RpcStandardError as error:
                self._log("real", method, f"rpc-{error.code}", {})
                return {
                    "ok": False,
                    "error": {
                        "type": "jsonrpc",
                        "code": error.code,
                        "message": error.message,
                    },
                }
            except BindingError as error:
                self._log("real", method, f"http-{error.status}", {})
                return {
                    "ok": False,
                    "error": {
                        "type": "binding",
                        "http_status": error.status,
                        "message": str(error),
                    },
                }
            except Exception as error:
                self._log(
                    "real",
                    method,
                    "error",
                    {"error": f"{type(error).__name__}: {error}"},
                )
                raise InspectorError(f"{type(error).__name__}: {error}") from error

    def run_scenario(self, vector: dict[str, Any] | None = None) -> dict[str, Any]:
        vector = vector or core_shared_vector()
        with self.lock:
            host: ReferenceHost = self.simulation.host
            previous = host.state(include_contents=False)

            def probe(info: dict[str, Any]) -> dict[str, Any]:
                nonlocal previous
                current = host.state(include_contents=False)
                change = state_change(previous, current)
                previous = current
                return {
                    "step_id": info.get("step_id"),
                    "changes": change,
                    "snapshot": current,
                }

            run_id = f"inspector-{uuid.uuid4().hex[:12]}"
            run = run_vector(
                vector,
                self.simulation.driver,
                self.simulation.adapter,
                protocol_version="2026-12-25",
                run_id=run_id,
                state_probe=probe,
            )
            payload = run.to_dict()
            payload["vector_id"] = vector.get("id")
            payload["description"] = vector.get("title")
            payload["expected"] = vector.get("expected")
            self.last_run = payload
            self._log(
                "simulation",
                "scenario",
                run.status,
                {"case_id": vector.get("id"), "steps": len(run.steps), "reason": run.reason},
            )
            return payload

    def export_core_vector(self) -> dict[str, Any]:
        return copy.deepcopy(core_shared_vector())

    def redacted_bundle(self) -> dict[str, Any]:
        with self.lock:
            return {
                "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "format": "memory-inspector-bundle/1",
                "note": "不含 token、Authorization、查询或记忆正文；内容哈希仅用于定位。",
                **self.snapshot(),
            }
