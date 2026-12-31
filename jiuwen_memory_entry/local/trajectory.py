# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Normalize paired tool evidence for hooks, MCP and historical imports."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

from jiuwen_memory.api import ValidationError, _is_verification_command, _scrub_trajectory_messages
from jiuwen_memory_entry.local.capture_filter import strip_context_blocks

# Leave room for the dialogue and the request envelope in the 1 MiB Local endpoint.
_STEP_BYTES = 640 * 1024
_HOOK_STEPS = 1024


def trajectory_id(text: str) -> str:
    """Keep the same evidence id across MCP, hooks and historical turns."""
    data = _object(text)
    if not isinstance(data.get("messages"), list) or not isinstance(data.get("context"), dict):
        raise ValidationError("invalid experience content")
    if "retrieved" in data:
        experience_references(data.pop("retrieved"))
    data["context"]["turn"] = 1
    canonical = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def experience_metadata(host: str, text: str, tool_count: int) -> dict[str, str]:
    return {
        "memory_type": "experience", "infer": "true", "source_app": host,
        "trajectory_id": trajectory_id(text), "tool_call_count": str(tool_count),
    }


def _hook_step(step: dict) -> dict:
    wire = dict(step)
    evidence = wire.pop("command_result", None)
    if evidence:
        wire["result"] = json.dumps(
            {"kind": "foreground", **evidence, "output": wire["result"]}, ensure_ascii=False,
        )
    return wire


def _excerpt(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    # Keep both the command header and the end of test output. Never reconstruct JSON.
    half = (limit - 5) // 2
    return text[:half] + " ... " + text[-half:]


def _bounded_steps(steps: list[dict]) -> list[dict]:
    """Keep full steps when possible. Shorten large fields before dropping whole pairs."""
    priority = sorted(
        range(len(steps)), reverse=True,
        key=lambda i: (bool(steps[i]["error"] or steps[i].get("command_result")), i),
    )[:_HOOK_STEPS]
    for limit in (None, 16384, 4096, 1024, 256):
        remaining = _STEP_BYTES
        selected = {}
        for index in priority:
            step = steps[index]
            if limit:
                step = {
                    **step, "result": _excerpt(step["result"], limit),
                    # Preserve the verification guard against arguments longer than 1024.
                    "input": _excerpt(step["input"], max(1025, limit)),
                }
            size = len(json.dumps(_hook_step(step))) + 2
            if size <= remaining:
                selected[index] = step
                remaining -= size
            elif limit != 256:
                break
        else:
            return [entry for _, entry in sorted(selected.items())]
    return []


def _clip(value, limit=None):
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    return value[:limit] if isinstance(value, str) else ""


def explicit_failure(data: dict) -> bool:
    """Use explicit metadata only. Tool output may itself contain error messages."""
    if data.get("is_error") is True or data.get("isError") is True or data.get("success") is False:
        return True
    code = data.get("exit_code")
    if code is None:
        code = data.get("exitCode")
    if type(code) is int and code != 0:
        return True
    status = data.get("status")
    if isinstance(status, str) and status.strip().lower() in {"failed", "error", "failure"}:
        return True
    error = data.get("error")
    if isinstance(error, str):
        return error.strip().lower() not in {"", "false", "null", "0"}
    return error is True or (isinstance(error, dict) and bool(error))


def _decode_result(value):
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            pass
    return value


def _object(value) -> dict:
    value = _decode_result(value)
    return value if isinstance(value, dict) else {}


_EXEC_HEADER = re.compile(
    r"^(?:Chunk ID: [\da-f]+\r?\n)?Wall time: [\d.]+ seconds\r?\n"
    r"Process exited with code (-?\d+)\r?\n"
)
_SHELL_HEADER = re.compile(r"^Exit code: (-?\d+)\r?\nWall time: [\d.]+ seconds\r?\n")


def _codex_result(tool, output) -> tuple[bool, dict]:
    """One desktop cell can carry several results. Only a single one can verify a call."""
    decoded = _decode_result(output)
    data = decoded if isinstance(decoded, dict) else {}
    if tool in {"exec", "wait"}:
        if explicit_failure(data):
            return True, {}
        parts = decoded if isinstance(decoded, list) else [decoded]
        result = {}
        for part in parts:
            chunk = _object(part.get("text", part) if isinstance(part, dict) else part)
            if "chunk_id" in chunk and "wall_time_seconds" in chunk:
                if explicit_failure(chunk):
                    return True, {}
                result = chunk
        if "command" in data:  # Already paired by the hook.
            return False, data
        if len(parts) != 1 or _incomplete(data):
            return False, {}
        return False, result
    if tool not in {"exec_command", "write_stdin", "shell_command", "shell"}:
        return False, {}
    if isinstance(output, str):
        header = _EXEC_HEADER.match(output) or _SHELL_HEADER.match(output)
        if header:  # Never search stdout for an exit code.
            return bool(header[1].lstrip("-0")), {"exit_code": 0} if header[1] == "0" else {}
    return explicit_failure(data), data


def _tool_result(host, tool, output) -> tuple[bool, dict]:
    """Decode each host envelope once, before clipping. An empty mapping cannot verify a command."""
    if host == "codex":
        return _codex_result(tool, output)
    if host == "hermes":
        if isinstance(output, str):
            output = output.partition("\n\n[Tool loop warning:")[0]
        data = _object(output)
    elif host == "dsh" and tool == "bash" and isinstance(output, dict):
        data = output
    elif host == "workbuddy" and tool == "Bash":
        data = _object(output)
        text = data.get("text", output)
        if isinstance(text, str) and text.startswith("Command:"):
            body, _, footer = text.rpartition("\nExit Code: ")
            failed = "\nStderr:" in body and bool(re.match(r"-?[1-9]\d*\r?\nSignal:", footer))
            return failed or explicit_failure(data), {**data, "text": text}
    else:
        return False, {}
    return explicit_failure(data), data


# A desktop exec cell is arbitrary JavaScript. Only accept a single literal command
# forwarded unchanged. Never evaluate the cell or pair a later wait by proximity.
_DIRECT_EXEC = re.compile(
    r'\s*text\(\s*await\s+tools\.exec_command\(\s*\{\s*"?cmd"?\s*:\s*'
    r'("(?:[^"\\]|\\.)*")'
    r'(?:\s*,\s*"?(?:yield_time_ms|max_output_tokens)"?\s*:\s*\d+)*'
    r'\s*\}\s*\)\s*\);?\s*'
)


def _command_input(host: str, tool: str, arguments: str) -> str:
    if host == "codex" and tool == "exec":
        match = _DIRECT_EXEC.fullmatch(arguments)
        return _decode_literal(match[1]) if match else ""
    args = _object(arguments)
    if args.get("background") or args.get("run_in_background") or args.get("runInBackground"):
        return ""
    command = args.get("command")
    if host == "codex":
        if tool == "exec_command":
            command = args.get("cmd")
            if "command" in args and args["command"] != command:
                return ""
        elif tool == "shell" and isinstance(command, list):
            if len(command) != 3 or command[:2] not in (["bash", "-lc"], ["sh", "-c"]):
                return ""
            command = command[2]
    return command.strip() if isinstance(command, str) else ""


def _decode_literal(text: str) -> str:
    try:
        return json.loads(text).strip()
    except ValueError:
        return ""


def _incomplete(data: dict, *, event=False) -> bool:
    status = data.get("status")
    if status not in (None, "", "ok", "success", "completed", "finished", "done"):
        return True
    if data.get("kind") in ("background", "promoted") or data.get("executed") is False:
        return True
    # The parent event can have a conversation ID, distinct from a running process ID.
    if not event and (data.get("session_id") or data.get("sessionId")):
        return True
    flags = (
        "background", "run_in_background", "runInBackground", "timed_out", "timedOut",
        "aborted", "interrupted", "signal", "cancelled", "truncated",
    )
    return any(data.get(key) for key in flags)


def _workbuddy_completed(command: str, text: str) -> bool:
    header, separator, body = text.replace("\r\n", "\n").partition("\nStdout:")
    if not separator or not header.startswith("Command:") or header[8:].strip() != command:
        return False
    return "\nStderr:" in body and body.rstrip().endswith("\nExit Code: 0\nSignal: (none)")


def _completed_command(host, tool, arguments, data) -> str:
    if not data or _incomplete(data) or explicit_failure(data):
        return ""
    command = _command_input(host, tool, arguments)
    if not command or not _is_verification_command(host, tool, command):
        return ""
    if host == "workbuddy":
        text = data.get("text")
        if isinstance(text, str) and text.startswith("Command:"):
            return command if _workbuddy_completed(command, text) else ""
        if data.get("command") != command:
            return ""
    if any(data[key] != command for key in ("command", "cmd") if key in data):
        return ""
    code = data.get("exit_code", data.get("exitCode"))
    return command if type(code) is int and code == 0 else ""


def _step(host, tool, arguments, output, *, failed=False, event=None, verify=True):
    result_failed, data = _tool_result(host, tool, output)
    failed = failed or result_failed
    event = event or {}
    content = output
    if isinstance(output, dict) and "output" in output:
        if host == "dsh" or output.get("kind") == "foreground":
            content = output["output"] or ("error" if failed else event.get("status"))
    result = _clip(content) or ("error" if failed else _clip(event.get("status"), 64))
    step = {"tool": tool, "input": _clip(arguments), "result": result, "error": failed}
    if not verify or failed or len(arguments) > 1024:
        return step
    if _incomplete(event, event=True):
        return step
    command = _completed_command(host, tool, arguments, data)
    if command:
        step["command_result"] = {"command": command, "exit_code": 0}
        if not result:
            step["result"] = json.dumps(step["command_result"], ensure_ascii=False)
    return step


@dataclass
class ToolTurn:
    prompt: str
    number: int
    answer: str = ""
    calls: dict = field(default_factory=dict)
    steps: list = field(default_factory=list)
    seen_ids: set[str] = field(default_factory=set)
    ambiguous: bool = False

    def tool(self, event, kind, host):
        key = event.get("call_id") or event.get("callId") or event.get("tool_call_id")
        if not isinstance(key, str) or not key:
            return
        if kind in ("function_call", "custom_tool_call", "tool/call"):
            name = _clip(event.get("name"), 100)
            if not name or "agent_memory_" in name:
                return
            if key in self.seen_ids:
                self.ambiguous = True
            self.seen_ids.add(key)
            self.calls[key] = {
                "tool": name,
                "input": _clip(event.get("arguments", event.get("input"))),
            }
        elif kind in ("function_call_output", "custom_tool_call_output",
                      "function_call_result", "tool/result"):
            call = self.calls.pop(key, None)
            if not call and key in self.seen_ids:
                self.ambiguous = True
            if call:
                output = event.get("output", event.get("result"))
                step = _step(host, call["tool"], call["input"], output,
                             failed=explicit_failure(event), event=event)
                if step["result"]:
                    self.steps.append(step)
                    self.answer = ""

    def completed_steps(self):
        if self.calls:
            return []
        steps = _bounded_steps(self.steps)
        if self.ambiguous:
            for step in steps:
                step.pop("command_result", None)
        return steps

    def build(self, host: str, *, retrieved=None) -> tuple[str, int] | None:
        """Encode one completed turn, independently of the caller's transport."""
        if not self.prompt or not self.answer:
            return None
        steps = self.completed_steps()
        if not steps:
            return None
        messages = [{"role": "user", "content": strip_context_blocks(self.prompt)}]
        for i, step in enumerate(steps):
            call_id = f"call-{i}"
            evidence = step.get("command_result")
            # Normalize JSON only after verification, before hashing the same turn
            # across hosts that serialize arguments with different spacing/key order.
            arguments = _decode_result(step["input"])
            if evidence and host == "codex":
                arguments = _object(arguments) or {"input": step["input"]}
                arguments["command"] = evidence["command"]
            if not isinstance(arguments, str):
                arguments = json.dumps(arguments, ensure_ascii=False, sort_keys=True,
                                       separators=(",", ":"))
            messages.append({
                "role": "assistant", "content": "",
                "tool_calls": [{"id": call_id, "type": "function", "function": {
                    "name": step["tool"], "arguments": arguments,
                }}],
            })
            messages.append({
                "role": "tool", "tool_call_id": call_id,
                "content": step["result"], "is_error": step["error"],
                **({"command_result": evidence} if evidence else {}),
            })
        messages.append({"role": "assistant", "content": strip_context_blocks(self.answer)})
        payload = {
            "messages": _scrub_trajectory_messages(messages),
            "context": {"framework": host, "turn": self.number},
        }
        if retrieved:
            payload["retrieved"] = retrieved
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")), len(steps)


def experience_references(raw: object) -> list[dict[str, str]]:
    """Allow only bounded retrieval references. Attribution belongs to the appraiser."""
    if not isinstance(raw, list) or len(raw) > 64:
        raise ValidationError("expected at most 64 retrieved experiences")
    refs: dict[str, str] = {}
    for item in raw:
        if not isinstance(item, dict) or item.keys() != {"id", "ref"}:
            raise ValidationError("expected retrieved experience id and ref")
        entry_id, ref = item["id"], item["ref"]
        if not isinstance(entry_id, str) or not re.fullmatch(r"[\w.:-]{1,128}", entry_id):
            raise ValidationError("invalid retrieved experience id")
        if not isinstance(ref, str) or not re.fullmatch(r"[0-9]{1,8}\.[en]", ref):
            raise ValidationError("invalid experience usage reference")
        refs.setdefault(entry_id, ref)
    return [{"id": key, "ref": value} for key, value in refs.items()]


def experience_write(host: str, payload: dict, *, from_hook: bool = False) -> dict:
    """Build the same bounded, scrubbed trajectory for MCP and capture hooks."""
    if not host or not isinstance(payload, dict):
        raise ValidationError("invalid experience submission")
    required = {"prompt", "answer", "steps"}
    if payload.keys() - {"retrieved"} != required:
        raise ValidationError("expected prompt, answer and completed tool steps")
    retrieved = experience_references(payload.get("retrieved", []))
    prompt, answer = payload["prompt"], payload["answer"]
    steps = payload["steps"]
    if not all(isinstance(v, str) and v.strip() and len(v) <= 4096 for v in (prompt, answer)):
        raise ValidationError("invalid task prompt or answer")
    field_limit = _STEP_BYTES if from_hook else 4096
    limit = _HOOK_STEPS if from_hook else 64
    if not isinstance(steps, list) or not 1 <= len(steps) <= limit:
        raise ValidationError(f"expected 1 to {limit} completed tool steps")
    turn = ToolTurn(prompt, 1, answer)
    for step in steps:
        if not isinstance(step, dict) or step.keys() - {"tool", "input", "result", "error"}:
            raise ValidationError("invalid tool step")
        if not isinstance(step.get("error", False), bool):
            raise ValidationError("invalid tool step")
        for key, size in (("tool", 100), ("input", field_limit), ("result", field_limit)):
            value = step.get(key, "")
            if not isinstance(value, str) or len(value) > size:
                raise ValidationError("invalid tool step")
            if key != "input" and not value.strip():
                raise ValidationError("invalid tool step")
        if "agent_memory_" in step["tool"]:
            raise ValidationError("memory operations cannot serve as tool evidence")
        result = step["result"]
        verify = True
        dsh_bash = host == "dsh" and step["tool"] == "bash"
        if dsh_bash or (from_hook and host in ("hermes", "codex")):
            envelope = _object(result)
            verify = envelope.get("kind") == "foreground"
            if verify:
                result = envelope
        turn.steps.append(_step(
            host, step["tool"], step.get("input", ""), result,
            failed=step.get("error", False), verify=verify,
        ))
    trajectory = turn.build(host, retrieved=retrieved)
    if trajectory is None:
        raise ValidationError("no completed tool steps")
    text, count = trajectory
    return {"content": text, "system_metadata": experience_metadata(host, text, count)}


def paired_steps(events, *, host=""):
    """Take only completed calls from the last user turn, excluding reasoning."""
    turn = ToolTurn("", 1)
    for raw in events:
        if not isinstance(raw, dict):
            return []
        event = raw.get("payload", raw)
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind in ("task_started", "turn_aborted") or event.get("role") == "user":
            turn = ToolTurn("", 1)
        else:
            turn.tool(event, kind, host)
    return [_hook_step(step) for step in turn.completed_steps()]


def chat_events(messages):
    """Translate OpenAI-style assistant calls and tool replies, including Hermes rows."""
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "tool":
            yield {"type": "function_call_output", "call_id": message.get("tool_call_id"),
                   "output": message.get("content"), "is_error": explicit_failure(message)}
            continue
        if role not in ("user", "assistant"):
            continue
        yield {"type": "message", "role": role, "content": message.get("content")}
        calls = message.get("tool_calls")
        if role != "assistant" or not calls:
            continue
        if isinstance(calls, str):
            try:
                calls = json.loads(calls)
            except (ValueError, RecursionError):
                yield {}
                continue
        for call in calls if isinstance(calls, list) else []:
            fn = call.get("function") if isinstance(call, dict) else None
            if isinstance(fn, dict):
                yield {"type": "function_call", "call_id": call.get("id"),
                       "name": fn.get("name"), "arguments": fn.get("arguments")}
