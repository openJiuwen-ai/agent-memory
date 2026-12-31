# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared history scanning and conversion to sync items. No live writes."""

from __future__ import annotations

import json
from dataclasses import dataclass

from jiuwen_memory_entry.local.sync.model import ImportItem, ItemId
from jiuwen_memory_entry.local.trajectory import ToolTurn


def jsonl_events(lines):
    for raw_line in lines:
        try:
            event = raw_line if isinstance(raw_line, dict) else json.loads(raw_line)
        except (ValueError, RecursionError):
            yield {}
            continue
        yield event if isinstance(event, dict) else {}


def _text(value) -> str:
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    return value[:4096] if isinstance(value, str) else ""


def _message(event):
    parts = event.get("content")
    if not isinstance(parts, list):
        return _text(parts or event.get("text"))
    text_types = ("text", "input_text", "output_text")
    texts = []
    for part in parts:
        if not isinstance(part, dict) or part.get("type") not in text_types:
            continue
        text = part.get("text")
        if isinstance(text, str):
            texts.append(text)
    return "\n".join(texts)[:4096]


def _turn_items(turn: ToolTurn, host, collection, root, types, session_id):
    if not turn.prompt or not turn.answer:
        return
    if host == "workbuddy" and "session_turn" in types:
        yield ImportItem(
            item_id=ItemId("session_turn", collection, f"turn:{turn.number}"),
            root=root, text=f"user: {turn.prompt}\nassistant: {turn.answer}",
        )
    trajectory = turn.build(host) if "trajectory" in types else None
    if trajectory:
        text, count = trajectory
        yield ImportItem(
            item_id=ItemId("trajectory", collection, f"turn:{turn.number}"),
            root=root, text=text, tool_call_count=count, host_session_id=session_id,
        )


@dataclass
class SessionTurns:
    """Pair calls within one turn without retaining the raw history file."""

    host: str
    collection: str
    root: str
    types: set[str] | frozenset[str]
    session_id: str = ""
    number: int = 0
    turn: ToolTurn | None = None

    def items(self):
        if self.turn:
            yield from _turn_items(
                self.turn, self.host, self.collection, self.root, self.types, self.session_id,
            )

    def feed(self, raw):
        host, types = self.host, self.types
        if not raw:
            self.turn = None
            return
        event = raw if host == "workbuddy" else raw.get("payload", raw.get("data", raw))
        if not isinstance(event, dict):
            return
        if (host, raw.get("type")) in (("codex", "session_meta"), ("dsh", "session")):
            identity = event.get("id") or event.get("session_id")
            if isinstance(identity, str):
                self.session_id = identity
            return
        kind = event.get("type")
        role = event.get("role") if kind == "message" else None
        if role == "user":
            if self.turn and host in ("workbuddy", "hermes"):
                yield from self.items()
            self.number += 1
            self.turn = ToolTurn(_message(event), self.number)
        elif self.turn is None:
            return
        elif kind in ("turn_aborted", "turn/abort", "task_started"):
            self.turn = None
        elif kind == "task_complete":
            self.turn.answer = _text(event.get("last_agent_message")) or self.turn.answer
            yield from self.items()
            self.turn = None
        elif role == "assistant":
            self.turn.answer = _message(event)
        else:
            if host == "workbuddy" and kind in ("function_call", "custom_tool_call", "tool/call"):
                # WorkBuddy has no turn/end. Text preceding a tool call is a progress update.
                self.turn.answer = ""
            if "trajectory" in types:
                self.turn.tool(event, kind, host)


def session_items(lines, host, collection, root, types):
    session = SessionTurns(host, collection, root, types)
    if host == "hermes":
        session.session_id = collection.removeprefix("hermes:")
    for raw in jsonl_events(lines):
        yield from session.feed(raw)
    if host in ("workbuddy", "hermes"):
        yield from session.items()
