from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..redaction import redact

_ALIAS = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


class ScenarioError(Exception):
    pass


def resolve_aliases(value: Any, aliases: dict[str, Any]) -> Any:
    if isinstance(value, str):
        match = _ALIAS.fullmatch(value)
        if match:
            name = match.group(1)
            if name not in aliases:
                raise ScenarioError(f"未捕获的别名: {name}")
            return copy.deepcopy(aliases[name])
        return _ALIAS.sub(
            lambda item: str(aliases[item.group(1)])
            if item.group(1) in aliases
            else item.group(0),
            value,
        )
    if isinstance(value, list):
        return [resolve_aliases(item, aliases) for item in value]
    if isinstance(value, dict):
        return {
            key: resolve_aliases(item, aliases)
            for key, item in value.items()
        }
    return copy.deepcopy(value)


def _unresolved_aliases(value: Any) -> bool:
    if isinstance(value, str):
        return bool(_ALIAS.search(value))
    if isinstance(value, list):
        return any(_unresolved_aliases(item) for item in value)
    if isinstance(value, dict):
        return any(_unresolved_aliases(item) for item in value.values())
    return False


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


@dataclass
class VectorRun:
    case_id: str
    status: str
    reason: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    aliases: dict[str, Any] = field(default_factory=dict)
    assertions: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "status": self.status,
            "reason": self.reason,
            "step_count": len(self.steps),
            "steps": self.steps,
            "aliases": {
                name: value
                for name, value in self.aliases.items()
                if name.startswith("alias:") or len(str(value)) < 200
            },
            "assertions": self.assertions,
        }


def _record_assertion(
    assertions: list[dict[str, Any]],
    *,
    field: str,
    expected: Any,
    actual: Any,
    passed: bool,
    step_id: str,
) -> None:
    if "content" in field:
        expected_to_store: Any = "[REDACTED_CONTENT]"
        actual_to_store: Any = "[REDACTED_CONTENT]"
    else:
        expected_to_store = redact(expected)
        actual_to_store = redact(actual)
    assertions.append(
        {
            "step_id": step_id,
            "field": field,
            "expected": expected_to_store,
            "actual": actual_to_store,
            "passed": passed,
            "expected_type": _json_type(expected),
            "actual_type": _json_type(actual),
        }
    )


def _assert_equal(
    assertions: list[dict[str, Any]],
    *,
    step_id: str,
    field: str,
    expected: Any,
    actual: Any,
    ordered: bool = True,
) -> bool:
    if isinstance(expected, list) and not ordered:
        passed = sorted(map(_canonical, expected)) == sorted(map(_canonical, actual))
    else:
        passed = expected == actual
    _record_assertion(
        assertions,
        field=field,
        expected=expected,
        actual=actual,
        passed=passed,
        step_id=step_id,
    )
    return passed


def _capture_ids(
    step: dict[str, Any],
    response: dict[str, Any],
    aliases: dict[str, Any],
) -> None:
    capture = step.get("capture")
    if capture is None:
        return
    if isinstance(capture, str):
        capture = {capture: 0}
    result = response.get("result")
    items = result.get("items") if isinstance(result, dict) else None
    if not isinstance(items, list):
        raise ScenarioError("capture 只能用于 write 响应")
    for alias, index in capture.items():
        if not isinstance(index, int) or index < 0 or index >= len(items):
            raise ScenarioError(f"capture 索引不存在: {alias}")
        item = items[index]
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise ScenarioError(f"capture 目标没有 id: {alias}")
        aliases[alias] = item["id"]


def _protocol_assertions(
    step: dict[str, Any],
    exchange: Any,
    aliases: dict[str, Any],
    previous_results: dict[str, Any],
    assertions: list[dict[str, Any]],
) -> list[str]:
    failures: list[str] = []
    step_id = str(step["id"])
    expect = step.get("expect", {})
    if any(key in expect for key in ("error_reason", "error_code")):
        if "error_reason" in expect:
            error = exchange.response.get("error") if isinstance(exchange.response, dict) else None
            actual_reason = (
                error.get("message")
                if isinstance(error, dict)
                else None
            )
            data = error.get("data") if isinstance(error, dict) else None
            if isinstance(data, dict) and isinstance(data.get("reason"), str):
                actual_reason = data["reason"]
            if not _assert_equal(
                assertions,
                step_id=step_id,
                field="error.reason",
                expected=resolve_aliases(expect["error_reason"], aliases),
                actual=actual_reason,
            ):
                failures.append(f"错误原因不符: {actual_reason!r}")
        if "error_code" in expect:
            error = exchange.response.get("error") if isinstance(exchange.response, dict) else None
            actual_code = error.get("code") if isinstance(error, dict) else None
            if not _assert_equal(
                assertions,
                step_id=step_id,
                field="error.code",
                expected=expect["error_code"],
                actual=actual_code,
            ):
                failures.append(f"错误码不符: {actual_code!r}")
        return failures
    if not isinstance(exchange.response, dict):
        failures.append("响应不是 JSON 对象")
        _record_assertion(
            assertions,
            field="response",
            expected="object",
            actual=exchange.response,
            passed=False,
            step_id=step_id,
        )
        return failures
    if "error" in exchange.response:
        error = exchange.response["error"]
        failures.append(
            f"未预期 JSON-RPC 错误: {error.get('message') if isinstance(error, dict) else error}"
        )
        _record_assertion(
            assertions,
            field="error",
            expected=None,
            actual=error,
            passed=False,
            step_id=step_id,
        )
        return failures
    result = exchange.response.get("result")
    if not isinstance(result, dict):
        failures.append("result 不是对象")
        return failures

    if "item_count" in expect:
        items = result.get("items")
        if not _assert_equal(
            assertions,
            step_id=step_id,
            field="result.items.length",
            expected=expect["item_count"],
            actual=len(items) if isinstance(items, list) else None,
        ):
            failures.append("write 结果条数不符")
    if "item_errors" in expect:
        items = result.get("items")
        for index_text, reason in expect["item_errors"].items():
            index = int(index_text)
            item = items[index] if isinstance(items, list) and index < len(items) else None
            actual_reason = item.get("error") if isinstance(item, dict) else None
            if not _assert_equal(
                assertions,
                step_id=step_id,
                field=f"result.items[{index}].error",
                expected=resolve_aliases(reason, aliases),
                actual=actual_reason,
            ):
                failures.append(f"item {index} 错误不符")
    if "items_successful" in expect:
        items = result.get("items")
        for index in expect["items_successful"]:
            item = items[index] if isinstance(items, list) and index < len(items) else None
            ok = isinstance(item, dict) and isinstance(item.get("id"), str)
            _record_assertion(
                assertions,
                step_id=step_id,
                field=f"result.items[{index}].id",
                expected="present",
                actual=item,
                passed=ok,
            )
            if not ok:
                failures.append(f"item {index} 应成功但没有 id")
    if "ids" in expect:
        actual_ids = [
            item.get("id")
            for item in result.get("memories", [])
            if isinstance(item, dict)
        ]
        if not _assert_equal(
            assertions,
            step_id=step_id,
            field="result.memories[].id",
            expected=resolve_aliases(expect["ids"], aliases),
            actual=actual_ids,
        ):
            failures.append("recall ID 结果不符")
    if "contents" in expect:
        actual_contents = [
            item.get("content")
            for item in result.get("memories", [])
            if isinstance(item, dict)
        ]
        if not _assert_equal(
            assertions,
            step_id=step_id,
            field="result.memories[].content",
            expected=resolve_aliases(expect["contents"], aliases),
            actual=actual_contents,
        ):
            failures.append("recall 内容结果不符")
    if "empty" in expect:
        empty = result.get("memories") == [] and result.get("next_cursor") is None
        _record_assertion(
            assertions,
            step_id=step_id,
            field="result.empty",
            expected=bool(expect["empty"]),
            actual=empty,
            passed=empty == bool(expect["empty"]),
        )
        if empty != bool(expect["empty"]):
            failures.append("recall 空结果断言不符")
    if "next_cursor" in expect:
        present = result.get("next_cursor") is not None
        _record_assertion(
            assertions,
            step_id=step_id,
            field="result.next_cursor.present",
            expected=bool(expect["next_cursor"]),
            actual=present,
            passed=present == bool(expect["next_cursor"]),
        )
        if present != bool(expect["next_cursor"]):
            failures.append("next_cursor 断言不符")
    if "forgotten" in expect and not _assert_equal(
        assertions,
        step_id=step_id,
        field="result.forgotten",
        expected=expect["forgotten"],
        actual=result.get("forgotten"),
    ):
        failures.append("forgotten 计数不符")
    if "grants" in expect and not _assert_equal(
        assertions,
        step_id=step_id,
        field="result.grants",
        expected=resolve_aliases(expect["grants"], aliases),
        actual=result.get("grants"),
        ordered=False,
    ):
        failures.append("initialize grants 不符")
    if "grants_count" in expect and not _assert_equal(
        assertions,
        step_id=step_id,
        field="result.grants.length",
        expected=expect["grants_count"],
        actual=len(result.get("grants", []))
        if isinstance(result.get("grants"), list)
        else None,
    ):
        failures.append("initialize grants 数量不符")
    if "same_result_as" in expect:
        previous = previous_results.get(str(expect["same_result_as"]))
        if not _assert_equal(
            assertions,
            step_id=step_id,
            field=f"result.same_as.{expect['same_result_as']}",
            expected=previous,
            actual=result,
        ):
            failures.append("与参照步骤的业务结果不同")
    return failures


def _control_assertions(
    step: dict[str, Any],
    evidence: dict[str, Any],
    aliases: dict[str, Any],
    assertions: list[dict[str, Any]],
) -> list[str]:
    failures: list[str] = []
    expect = step.get("expect", {})
    step_id = str(step["id"])
    if "tombstones_include" in expect:
        expected = resolve_aliases(expect["tombstones_include"], aliases)
        actual = evidence.get("tombstones", [])
        passed = set(expected) <= set(actual)
        _record_assertion(
            assertions,
            step_id=step_id,
            field="evidence.tombstones",
            expected=expected,
            actual=actual,
            passed=passed,
        )
        if not passed:
            failures.append("墓碑证据未包含预期 ID")
    if "history_ids_include" in expect:
        expected = resolve_aliases(expect["history_ids_include"], aliases)
        actual = evidence.get("history_ids", [])
        passed = set(expected) <= set(actual)
        _record_assertion(
            assertions,
            step_id=step_id,
            field="evidence.history_ids",
            expected=expected,
            actual=actual,
            passed=passed,
        )
        if not passed:
            failures.append("历史证据未包含预期 ID")
    if "now" in expect and not _assert_equal(
        assertions,
        step_id=step_id,
        field="evidence.now",
        expected=expect["now"],
        actual=evidence.get("now"),
    ):
        failures.append("时钟结果不符")
    if "grants" in expect:
        expected = resolve_aliases(expect["grants"], aliases)
        actual = evidence.get("grants", [])
        if not _assert_equal(
            assertions,
            step_id=step_id,
            field="evidence.grants",
            expected=expected,
            actual=actual,
            ordered=False,
        ):
            failures.append("授权集合不符")
    return failures


def run_vector(
    vector: dict[str, Any],
    driver: Any,
    adapter: Any,
    *,
    protocol_version: str = "2026-12-25",
    run_id: str = "run",
    state_probe: Any = None,
) -> VectorRun:
    case_id = vector.get("id")
    if not isinstance(case_id, str) or not case_id:
        raise ScenarioError("向量缺少 id")
    if vector.get("protocol_version") != protocol_version:
        return VectorRun(
            case_id,
            "unverified",
            f"向量协议版本 {vector.get('protocol_version')} 与目标 {protocol_version} 不一致",
        )
    provided = set(adapter.capabilities())
    requires = set(vector.get("requires", []))
    missing = sorted(requires - provided)
    if missing:
        return VectorRun(
            case_id,
            "unverified",
            f"环境缺少控制适配器动作: {', '.join(missing)}",
        )
    steps = vector.get("steps", [])
    if not isinstance(steps, list) or not steps:
        return VectorRun(case_id, "unverified", "向量没有步骤")
    step_ids = [step.get("id") for step in steps]
    if any(not isinstance(item, str) or not item for item in step_ids):
        return VectorRun(case_id, "unverified", "每个步骤必须有非空 id")
    if len(step_ids) != len(set(step_ids)):
        return VectorRun(case_id, "unverified", "步骤 id 必须唯一")

    aliases: dict[str, Any] = {}
    previous_results: dict[str, Any] = {}
    run_evidence: list[dict[str, Any]] = []
    all_assertions: list[dict[str, Any]] = []
    for index, step in enumerate(steps):
        step = copy.deepcopy(step)
        step_id = str(step.get("id", f"step-{index + 1}"))
        kind = step.get("kind", "protocol")
        action = step.get("action")
        timeout_ms = step.get("timeout_ms", vector.get("timeout_ms", 5000))
        if kind == "control":
            try:
                params = resolve_aliases(step.get("params", {}), aliases)
                if _unresolved_aliases(params):
                    raise ScenarioError("控制动作仍含未捕获别名")
                result = adapter.execute(
                    f"{run_id}:{case_id}", step_id, str(action), params, timeout_ms
                )
            except Exception as error:
                return VectorRun(
                    case_id,
                    "unverified",
                    f"控制动作环境错误: {type(error).__name__}: {error}",
                    steps=run_evidence,
                    aliases=aliases,
                    assertions=all_assertions,
                )
            status = result.get("status") if isinstance(result, dict) else None
            evidence = result.get("evidence", {}) if isinstance(result, dict) else {}
            run_evidence.append(
                {
                    "step_id": step_id,
                    "kind": kind,
                    "action": action,
                    "status": status,
                    "params": redact(params),
                    "evidence": redact(evidence),
                }
            )
            if status == "unsupported":
                return VectorRun(
                    case_id,
                    "unverified",
                    f"环境不支持控制动作 {action}: {evidence.get('reason', '')}",
                    steps=run_evidence,
                    aliases=aliases,
                    assertions=all_assertions,
                )
            if status != "ok":
                return VectorRun(
                    case_id,
                    "unverified",
                    f"控制动作 {action} {status}: {evidence.get('reason', '')}",
                    steps=run_evidence,
                    aliases=aliases,
                    assertions=all_assertions,
                )
            if action == "reset" and hasattr(driver, "reset_sessions"):
                driver.reset_sessions()
            failures = _control_assertions(step, evidence, aliases, all_assertions)
            if failures:
                return VectorRun(
                    case_id,
                    "fail",
                    f"{step_id}: " + "; ".join(failures),
                    steps=run_evidence,
                    aliases=aliases,
                    assertions=all_assertions,
                )
            if state_probe is not None:
                run_evidence[-1]["state"] = redact(
                    state_probe(
                        {
                            "step_id": step_id,
                            "action": action,
                            "kind": kind,
                            "status": "ok",
                        }
                    )
                )
            continue

        client = step.get("client")
        if not isinstance(client, str) or not client:
            return VectorRun(
                case_id,
                "unverified",
                f"步骤 {step_id} 缺少 client",
                steps=run_evidence,
                aliases=aliases,
                assertions=all_assertions,
            )
        try:
            if action == "initialize":
                params = step.get("params", {})
                if "protocol_version" not in params:
                    params = {
                        **params,
                        "protocol_version": vector["protocol_version"],
                    }
                exchange = driver.initialize(client, **{
                    key: value
                    for key, value in params.items()
                    if key in {"protocol_version", "shared_extensions"}
                })
            elif action == "write":
                params = {
                    "idempotency_key": step.get("idempotency_key"),
                    "items": step.get("items", []),
                }
                params = resolve_aliases(params, aliases)
                if _unresolved_aliases(params):
                    raise ScenarioError("write 参数仍含未捕获别名")
                exchange = driver.write(client, params)
            elif action == "recall":
                params = (step.get("params") or step.get("recall") or {})
                params = resolve_aliases(params, aliases)
                if _unresolved_aliases(params):
                    raise ScenarioError("recall 参数仍含未捕获别名")
                exchange = driver.recall(client, params)
            elif action == "forget":
                params = {"ids": step.get("ids", [])}
                params = resolve_aliases(params, aliases)
                if _unresolved_aliases(params):
                    raise ScenarioError("forget 参数仍含未捕获别名")
                exchange = driver.forget(client, params)
            elif action == "request":
                params = resolve_aliases(step.get("params", {}), aliases)
                if _unresolved_aliases(params):
                    raise ScenarioError("请求参数仍含未捕获别名")
                kwargs: dict[str, Any] = {}
                if "request_id" in step:
                    kwargs["request_id"] = step["request_id"]
                if "session" in step:
                    kwargs["session"] = step["session"]
                exchange = driver.request(
                    client,
                    str(step["method"]),
                    params,
                    **kwargs,
                )
            else:
                raise ScenarioError(f"未知协议动作: {action}")
        except ScenarioError as error:
            return VectorRun(
                case_id,
                "unverified",
                f"场景错误 {step_id}: {error}",
                steps=run_evidence,
                aliases=aliases,
                assertions=all_assertions,
            )
        if hasattr(exchange, "http_status"):
            expected_status = step.get("expect", {}).get("http_status", 200)
            status_ok = exchange.http_status == expected_status
            _record_assertion(
                all_assertions,
                step_id=step_id,
                field="http_status",
                expected=expected_status,
                actual=exchange.http_status,
                passed=status_ok,
            )
            if not status_ok:
                run_evidence.append(
                    {
                        "step_id": step_id,
                        "kind": "protocol",
                        "action": action,
                        "client": client,
                        "status": "fail",
                        "http_status": exchange.http_status,
                        "headers": redact(exchange.headers),
                        "response": redact(exchange.response),
                        "failure": "HTTP 状态不符",
                    }
                )
                return VectorRun(
                    case_id,
                    "fail",
                    f"{step_id}: HTTP 状态 {exchange.http_status}，预期 {expected_status}",
                    steps=run_evidence,
                    aliases=aliases,
                    assertions=all_assertions,
                )
        if getattr(exchange, "parse_error", None):
            return VectorRun(
                case_id,
                "fail",
                f"{step_id}: 响应 JSON 无法解析: {exchange.parse_error}",
                steps=run_evidence,
                aliases=aliases,
                assertions=all_assertions,
            )
        if isinstance(exchange.response, dict) and "result" in exchange.response:
            try:
                _capture_ids(step, exchange.response, aliases)
                if step.get("capture_session"):
                    aliases[step["capture_session"]] = driver.sessions.get(client)
            except ScenarioError as error:
                return VectorRun(
                    case_id,
                    "unverified",
                    f"场景错误 {step_id}: {error}",
                    steps=run_evidence,
                    aliases=aliases,
                    assertions=all_assertions,
                )
        failures = _protocol_assertions(
            step, exchange, aliases, previous_results, all_assertions
        )
        if isinstance(exchange.response, dict) and "result" in exchange.response:
            previous_results[step_id] = copy.deepcopy(exchange.response["result"])
        try:
            parsed_request = json.loads(exchange.raw_request.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed_request = {"raw": "[UNPARSEABLE_REQUEST]"}
        step_evidence = {
            "step_id": step_id,
            "kind": "protocol",
            "action": action,
            "client": client,
            "request": redact(parsed_request),
            "response": redact(exchange.response),
            "headers": redact(exchange.headers),
            "status": "fail" if failures else "pass",
        }
        if failures:
            step_evidence["failure"] = failures
            run_evidence.append(step_evidence)
            return VectorRun(
                case_id,
                "fail",
                f"{step_id}: " + "; ".join(failures),
                steps=run_evidence,
                aliases=aliases,
                assertions=all_assertions,
            )
        # Keep only an opaque request/response fingerprint for compact evidence.
        step_evidence["request_sha256"] = hashlib.sha256(exchange.raw_request).hexdigest()
        step_evidence["response_sha256"] = hashlib.sha256(
            exchange.raw_response
        ).hexdigest()
        run_evidence.append(step_evidence)
        if state_probe is not None:
            run_evidence[-1]["state"] = redact(
                state_probe(
                    {
                        "step_id": step_id,
                        "action": action,
                        "kind": kind,
                        "status": "pass",
                    }
                )
            )
    return VectorRun(
        case_id,
        "pass",
        f"全部 {len(steps)} 步及断言通过",
        steps=run_evidence,
        aliases=aliases,
        assertions=all_assertions,
    )


def vector_run_to_results(
    vector: dict[str, Any],
    run: VectorRun,
    *,
    evidence_path: str,
) -> list[dict[str, Any]]:
    clauses = vector.get("clauses") or []
    obligations = vector.get("obligations") or []
    if not obligations:
        return []
    rows = []
    for obligation in obligations:
        prefix = obligation.split("-")
        derived_clause = (
            f"{prefix[0]}-{prefix[1]}".upper()
            if len(prefix) >= 2 and prefix[1].isdigit()
            else (clauses[0] if clauses else obligation.upper())
        )
        rows.append(
            {
                "case_id": vector["id"],
                "clause": derived_clause,
                "obligation": obligation,
                "status": run.status,
                "input_ref": evidence_path,
                "expected": vector.get("expected")
                or "向量声明的可观察结果（见 input_ref 步骤）",
                "actual": (
                    run.reason
                    if run.status != "pass"
                    else f"{len(run.steps)} 步全部通过"
                ),
                "evidence": [evidence_path],
                "reason": run.reason,
                "vector_id": vector["id"],
            }
        )
    return rows


def vector_digest(vectors: list[dict[str, Any]]) -> str:
    return hashlib.sha256(
        json.dumps(
            vectors, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()


def load_vector_file(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


__all__ = [
    "ScenarioError",
    "VectorRun",
    "load_vector_file",
    "resolve_aliases",
    "run_vector",
    "vector_digest",
    "vector_run_to_results",
]
