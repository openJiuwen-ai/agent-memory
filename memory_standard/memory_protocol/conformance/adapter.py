from __future__ import annotations

import copy
import json
import time
from collections.abc import Callable
from typing import Any

VALID_STATUSES = {"ok", "unsupported", "timeout", "error"}


class ControlActionUnsupported(Exception):
    pass


class CachingControlAdapter:
    """Test-harness adapter with the 11 §7 execute contract.

    Subclasses register actions through ``self.actions``. One adapter instance
    is scoped to one isolated run environment and may be reused for several
    runs; (run_id, step_id) is the idempotency key.
    """

    def __init__(self) -> None:
        self.actions: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {}
        self._results: dict[tuple[str, str], tuple[str, str, dict[str, Any]]] = {}

    def capabilities(self) -> list[str]:
        return sorted(self.actions)

    def execute(
        self,
        run_id: str,
        step_id: str,
        action: str,
        params: dict[str, Any],
        timeout_ms: int,
    ) -> dict[str, Any]:
        if not isinstance(run_id, str) or not run_id or not isinstance(step_id, str) or not step_id:
            return {
                "status": "error",
                "evidence": {"reason": "run_id 和 step_id 必须是非空字符串"},
            }
        if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or timeout_ms <= 0:
            return {
                "status": "error",
                "evidence": {"reason": "timeout_ms 必须是正整数"},
            }
        if action not in self.actions:
            return {
                "status": "unsupported",
                "evidence": {"action": action, "reason": "adapter 未声明此动作"},
            }
        fingerprint = json.dumps(
            {"action": action, "params": params},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        key = (run_id, step_id)
        cached = self._results.get(key)
        if cached is not None:
            old_fingerprint, _status, _evidence = cached
            if old_fingerprint != fingerprint:
                return {
                    "status": "error",
                    "evidence": {
                        "reason": "相同 run_id/step_id 被用于不同动作或参数",
                        "run_id": run_id,
                        "step_id": step_id,
                        "action": action,
                    },
                }
            return {
                "status": cached[1],
                "evidence": copy.deepcopy(cached[2]),
            }
        started = time.monotonic()
        try:
            evidence = self.actions[action](params)
            elapsed = time.monotonic() - started
            status = "timeout" if elapsed * 1000 > timeout_ms else "ok"
            if not isinstance(evidence, dict):
                evidence = {"value": evidence}
            evidence = {**copy.deepcopy(evidence), "elapsed_ms": round(elapsed * 1000, 3)}
        except ControlActionUnsupported as error:
            status = "unsupported"
            evidence = {"reason": str(error)}
        except Exception as error:  # adapter/environment error is not a product failure
            status = "error"
            evidence = {"reason": f"{type(error).__name__}: {error}"}
        self._results[key] = (fingerprint, status, copy.deepcopy(evidence))
        return {"status": status, "evidence": evidence}

    @staticmethod
    def validate_result(result: Any) -> bool:
        return (
            isinstance(result, dict)
            and result.get("status") in VALID_STATUSES
            and isinstance(result.get("evidence"), dict)
        )
