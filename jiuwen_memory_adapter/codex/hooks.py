# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Codex hook payload translation (F17 D9).

Codex invokes ``jiuwen-memory hook codex <event>`` as a short-lived process. This
module only parses payloads and renders output; all memory decisions belong to the
local service. Unknown or incomplete payloads are a clean no-op (exit 2) so a turn is
never interrupted.

Exit codes: 0 = output produced, 2 = deliberate no-op, 1 = handled error.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

MAX_PAYLOAD_BYTES = 1024 * 1024
RECALL_EVENTS = {"UserPromptSubmit"}
CAPTURE_EVENTS = {"Stop"}
CONTEXT_OPEN = "<agent-memory-context>"
CONTEXT_CLOSE = "</agent-memory-context>"
NEUTRAL_OPEN = "‹agent-memory-context›"
NEUTRAL_CLOSE = "‹/agent-memory-context›"


def _neutralize_markers(text: str) -> str:
    """Keep recalled text from closing the wrapper or forging a new block."""
    return text.replace(CONTEXT_OPEN, NEUTRAL_OPEN).replace(
        CONTEXT_CLOSE, NEUTRAL_CLOSE
    )


def parse_event(event: str, payload: object) -> dict | None:
    """Normalize one hook payload; ``None`` means "nothing to do, exit 2"."""
    if not isinstance(payload, dict):
        return None
    if event in RECALL_EVENTS:
        prompt = payload.get("prompt")
        session_id = payload.get("session_id")
        if not isinstance(prompt, str) or not prompt.strip() or not isinstance(session_id, str):
            return None
        if not session_id:
            return None
        return {
            "action": "recall",
            "host_session_id": session_id,
            "turn_id": _turn_id(payload),
            "prompt": prompt,
        }
    if event in CAPTURE_EVENTS:
        answer = payload.get("last_assistant_message")
        session_id = payload.get("session_id")
        turn_id = _turn_id(payload)
        if not isinstance(answer, str) or not session_id or not turn_id:
            return None
        return {
            "action": "capture",
            "host_session_id": session_id,
            "turn_id": turn_id,
            "prompt": str(payload.get("prompt") or ""),
            "answer": answer,
        }
    return None


def _turn_id(payload: dict) -> str:
    value = payload.get("turn_id") or payload.get("turn")
    return value if isinstance(value, str) and value.strip() else ""


def render_recall(view: dict | None, candidates: list[dict], notice: str | None) -> str:
    """Injectable text for ``hookSpecificOutput.additionalContext``."""
    lines: list[str] = []
    if notice:
        lines.append(notice)
    items = (view or {}).get("items") or []
    for item in items:
        content = _neutralize_markers(str(item.get("content") or "").strip())
        if content:
            lines.append(f"- {content}")
    if candidates and not items:
        lines.append("Candidate tasks (ask the user before binding):")
        for candidate in candidates:
            title = candidate.get("title") or candidate.get("description") or candidate["task_id"]
            lines.append(f"- {candidate['task_id']}: {title}")
    if not lines:
        return ""
    seen = [str(item.get("unit_id", "")) for item in items if item.get("unit_id")]
    if seen:
        lines.append("<!-- agent-memory: " + ",".join(seen) + " -->")
    return f"{CONTEXT_OPEN}\n" + "\n".join(lines) + f"\n{CONTEXT_CLOSE}"


def output(event: str, text: str) -> dict:
    """Codex hook output object (stdout JSON)."""
    if event in RECALL_EVENTS:
        return {"hookSpecificOutput": {"additionalContext": text}}
    return {}


def read_payload(stream) -> object | None:
    """Read at most 1 MiB of JSON from stdin; oversized or invalid input is a no-op."""
    raw = stream.read(MAX_PAYLOAD_BYTES + 1)
    if not raw or len(raw) > MAX_PAYLOAD_BYTES:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _in_sessions(source: Path, root: Path) -> bool:
    """Compare resolved paths, including Windows extended and ordinary drive paths."""
    if source.is_relative_to(root):
        return True
    # Windows may retain the extended path prefix on only one of the two paths.
    return os.name == "nt" and any(
        parent.samefile(root) for parent in source.parents
        if parent.name.casefold() == root.name.casefold()
    )


def _matches_session(stream: BinaryIO, session: str, *, require_meta: bool) -> bool:
    from jiuwen_memory_entry.local.sync.access import MAX_READ_BYTES

    line = stream.readline(MAX_READ_BYTES + 1)
    if not line or len(line) > MAX_READ_BYTES:
        return False
    first = json.loads(line)
    if first.get("type") != "session_meta":
        return not require_meta
    meta = first.get("payload")
    return isinstance(meta, dict) and meta.get("id") == session


def _last_events(stream: BinaryIO):
    """Walk backwards to the current turn boundary, without loading the entire file."""
    from jiuwen_memory_entry.local.sync.access import MAX_READ_BYTES, MAX_SESSION_BYTES

    remaining = MAX_SESSION_BYTES - stream.tell()  # Count the session header too.
    end = stream.seek(0, 2)
    start = max(0, end - remaining)
    partial = b""
    while end > start:
        position = max(start, end - 256 * 1024)
        stream.seek(position)
        lines = (stream.read(end - position) + partial).split(b"\n")
        partial = lines[0]
        for line in reversed(lines[1:]):
            if len(line) > MAX_READ_BYTES:
                return
            if line.strip():
                yield json.loads(line)
        if len(partial) > MAX_READ_BYTES:
            return
        end = position
    if not start and partial.strip():
        yield json.loads(partial)


def _turn_steps(stream: BinaryIO, turn: str) -> list[dict]:
    from jiuwen_memory_entry.local.sync.readers.trajectory import paired_steps

    events = []
    for raw in _last_events(stream):
        data = raw.get("payload") or {}
        if not isinstance(data, dict):
            continue
        if data.get("turn_id") and data["turn_id"] != turn:
            return []
        if data.get("type") == "turn_aborted":
            return []
        if data.get("type") == "task_started" or raw.get("type") == "turn_context":
            if data.get("turn_id") != turn:
                return []
            return paired_steps(reversed(events), host="codex")
        if raw.get("type") == "response_item":
            events.append(data)
    return []


def completed_steps(payload: dict) -> list[dict]:
    """Read only the current turn of the matching Codex rollout on Stop."""
    from jiuwen_memory_entry.local.hosts.codex import codex_home

    path = payload.get("transcript_path")
    session = payload.get("session_id")
    turn = _turn_id(payload)
    if not isinstance(path, str) or not isinstance(session, str):
        return []
    if not session or not turn:
        return []
    try:
        root = (codex_home() / "sessions").resolve(strict=True)
        source = Path(path).resolve(strict=True)
        if not _in_sessions(source, root) or not source.is_file():
            return []
        name, sep, suffix = source.stem.partition("_")
        if (
            source.suffix != ".jsonl"
            or not name.startswith("rollout-")
            or not name.endswith(f"-{session}")
        ):
            return []
        if sep and str(UUID(suffix)) != suffix.lower():
            return []
        with source.open("rb") as stream:
            if not _matches_session(stream, session, require_meta=bool(sep)):
                return []
            return _turn_steps(stream, turn)
    except (OSError, ValueError, AttributeError, RuntimeError):
        return []
