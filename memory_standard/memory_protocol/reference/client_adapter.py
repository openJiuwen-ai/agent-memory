from __future__ import annotations

import copy
import time
import uuid
from typing import Any

from .demo_clients import ExampleMemoryApp, OperationNotSupported

ALL_OPERATIONS = ["initialize", "recall", "write", "forget"]
LIFECYCLE_EVENTS = ["cancel", "disconnect", "exit", "resume"]


class ExampleClientTestAdapter:
    """11 §7 Client Test Adapter for the synthetic example application."""

    def __init__(
        self,
        *,
        operations: list[str] | None = None,
        retry_unknown_write: bool = True,
    ) -> None:
        self.operations = list(operations or ALL_OPERATIONS)
        self.retry_unknown_write = retry_unknown_write
        self.instances: dict[str, dict[str, Any]] = {}

    def capabilities(self) -> dict[str, Any]:
        return {
            "operations": sorted(self.operations),
            "lifecycle_events": list(LIFECYCLE_EVENTS),
            "evidence_types": [
                "events",
                "network_calls",
                "faults_triggered",
                "exit_evidence",
                "transient_retained",
                "delegated_processor_records",
            ],
        }

    def start(self, run_id: str, config: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(run_id, str) or not run_id:
            return {"status": "error", "evidence": {"reason": "run_id 必须非空"}}
        if not isinstance(config, dict):
            return {"status": "error", "evidence": {"reason": "config 必须是对象"}}
        try:
            app = ExampleMemoryApp(
                base_url=config["base_url"],
                ca_file=config.get("ca_file"),
                token=config["token"],
                supported_versions=config.get("supported_versions"),
                operations=self.operations,
                retry_unknown_write=bool(
                    config.get("retry_unknown_write", self.retry_unknown_write)
                ),
                faults=config.get("faults", []),
            )
        except Exception as error:
            return {
                "status": "error",
                "evidence": {"reason": f"{type(error).__name__}: {error}"},
            }
        instance_id = f"client-{uuid.uuid4().hex[:12]}"
        self.instances[instance_id] = {
            "run_id": run_id,
            "app": app,
            "config": {
                "binding": "https",
                "base_url": config["base_url"],
                "operations": list(self.operations),
                "supported_versions": list(
                    config.get("supported_versions") or ["2026-12-25"]
                ),
            },
            "created_monotonic_ms": round(time.monotonic() * 1000, 3),
        }
        return {
            "status": "ok",
            "evidence": {
                "instance_id": instance_id,
                "ready": True,
                "event": {
                    "kind": "ready",
                    "at_monotonic_ms": round(time.monotonic() * 1000, 3),
                },
                "startup_requests": app.transport.snapshot(),
                "declared_operations": list(self.operations),
            },
        }

    def _instance(self, instance: str) -> dict[str, Any] | None:
        return self.instances.get(instance)

    def invoke(
        self,
        instance: str,
        step_id: str,
        operation: str,
        input: dict[str, Any],
    ) -> dict[str, Any]:
        entry = self._instance(instance)
        if entry is None:
            return {"status": "error", "evidence": {"reason": "未知实例"}}
        if operation not in self.operations:
            return {
                "status": "unsupported",
                "evidence": {
                    "reason": f"只读/受限应用未声明的操作: {operation}",
                    "declared_operations": list(self.operations),
                },
            }
        if not isinstance(input, dict):
            return {"status": "error", "evidence": {"reason": "input 必须是对象"}}
        app: ExampleMemoryApp = entry["app"]
        started = time.monotonic()
        try:
            result = app.invoke(operation, copy.deepcopy(input))
        except OperationNotSupported as error:
            return {
                "status": "unsupported",
                "evidence": {"reason": str(error)},
            }
        except Exception as error:
            return {
                "status": "error",
                "evidence": {"reason": f"{type(error).__name__}: {error}"},
            }
        return {
            "status": "ok",
            "evidence": {
                **result,
                "step_id": step_id,
                "operation": operation,
                "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
            },
        }

    def signal(self, instance: str, step_id: str, event: str) -> dict[str, Any]:
        entry = self._instance(instance)
        if entry is None:
            return {"status": "error", "evidence": {"reason": "未知实例"}}
        if event not in LIFECYCLE_EVENTS:
            return {
                "status": "unsupported",
                "evidence": {"reason": f"不支持的生命周期事件: {event}"},
            }
        try:
            evidence = entry["app"].signal(event)
        except Exception as error:
            return {
                "status": "error",
                "evidence": {"reason": f"{type(error).__name__}: {error}"},
            }
        response = {
            "status": "ok",
            "evidence": {"step_id": step_id, **evidence},
        }
        if isinstance(evidence.get("exit_evidence"), dict):
            response["evidence"].update(evidence["exit_evidence"])
        return response

    def collect(self, instance: str, run_id: str) -> dict[str, Any]:
        entry = self._instance(instance)
        if entry is None or entry["run_id"] != run_id:
            return {"status": "error", "evidence": {"reason": "实例或 run_id 不匹配"}}
        return {
            "status": "ok",
            "evidence": {
                "run_id": run_id,
                "instance_id": instance,
                **entry["app"].collect(),
            },
        }

    def stop(self, instance: str) -> dict[str, Any]:
        entry = self.instances.pop(instance, None)
        if entry is None:
            return {"status": "ok", "evidence": {"closed": True, "already_closed": True}}
        app: ExampleMemoryApp = entry["app"]
        app.client.close()
        app.state = "closed"
        return {
            "status": "ok",
            "evidence": {
                "instance_id": instance,
                "closed": True,
                "environment_released": True,
            },
        }
