"""DSH sessions: only known v4 event streams, decompressed read-only."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from datetime import datetime
from itertools import tee
from pathlib import Path

import zstandard

from jiuwen_memory_entry.local.hosts.dsh import dsh_home
from jiuwen_memory_entry.local.sync.access import MAX_SESSION_BYTES, AccessDenied
from jiuwen_memory_entry.local.sync.model import ImportItem, ScanResult, SourceFile
from jiuwen_memory_entry.local.sync.readers import (
    _source,
    dialogue_items,
    finish_scan,
    jsonl_events,
    scan_jsonl_sessions,
)

_VERSION = re.compile(r"session\.v(\d+)\.jsonl\.zstd$")
_MAX_SESSION_BYTES = MAX_SESSION_BYTES
_COMPRESSED_CHUNK_BYTES = 256


def _decompress_session(decompressor, data: bytes) -> bytes:
    # DSH appends independent frames after the header. Check the end of each
    # frame so a partially written tail cannot count as a complete scan.
    raw = bytearray()
    frame = decompressor.decompressobj()
    for offset in range(0, len(data), _COMPRESSED_CHUNK_BYTES):
        # Small inputs bound how much output can accumulate between checks.
        chunk = data[offset:offset + _COMPRESSED_CHUNK_BYTES]
        while chunk:
            if frame.eof:
                frame = decompressor.decompressobj()
            raw.extend(frame.decompress(chunk))
            if len(raw) > _MAX_SESSION_BYTES:
                raise ValueError("decompressed DSH session exceeds 16 MiB")
            chunk = frame.unused_data
    if not frame.eof:
        raise ValueError("incomplete DSH compression frame")
    return bytes(raw)


def _text(payload: dict) -> str:
    for key in ("text", "content", "message"):
        value = payload.get(key)
        if isinstance(value, dict):
            value = value.get("text") or value.get("content")
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, list):
            parts = []
            for item in value:
                if not isinstance(item, dict) or item.get("type", "text") != "text":
                    continue
                part = item.get("text")
                if isinstance(part, str) and part.strip():
                    parts.append(part)
            text = "\n".join(parts).strip()
            if text:
                return text
    return ""


def _dialogues(events) -> Iterator[str]:
    """Preserve ordinary turn numbering, including the final open dialogue."""
    user = assistant = ""
    for event in events:
        if event.get("role") == "user":
            user = event["content"]
            assistant = ""
        elif event.get("role") == "assistant":
            assistant = event["content"] or assistant
        elif event.get("type") in ("task_complete", "turn_aborted"):
            if user and assistant:
                yield f"user: {user}\nassistant: {assistant}"
            user = assistant = ""
    if user and assistant:
        yield f"user: {user}\nassistant: {assistant}"


def _tool_output(data: dict, message: dict):
    """Only a structured foreground result can attest to a DSH command's exit."""
    text = _text(message)
    for part in (data.get("value"), data.get("result"), message, data):
        if not isinstance(part, dict) or part.get("kind", "foreground") != "foreground":
            continue
        if "exitCode" in part or "exit_code" in part:
            return {**part, "output": text}
    return text or data.get("result", data.get("output"))


def _trajectory_events(raw: bytes):
    from .trajectory import explicit_failure

    for event in jsonl_events(raw.decode("utf8", errors="replace").splitlines()):
        if not event:
            yield {}
            continue
        kind = event.get("type")
        data = event.get("payload")
        if not isinstance(data, dict):
            data = event.get("data", event)
        if not isinstance(data, dict):
            continue
        if kind == "session":
            yield {"type": "session", "id": event.get("id")}
        elif kind == "turn/start":
            yield {"type": "task_started"}
        elif kind == "user/message":
            source = data.get("source") or event.get("source")
            if isinstance(source, dict):
                source = source.get("kind")
            if isinstance(source, str) and source.lower() in ("user", "human", "external"):
                yield {"type": "message", "role": "user", "content": _text(data)}
        elif kind == "tool/call":
            yield {"type": kind, "callId": data.get("callId"), "name": data.get("name"),
                   "arguments": data.get("arguments")}
        elif kind == "tool/result":
            msg = data.get("message", data)
            if isinstance(msg, dict):
                yield {"type": kind, "callId": msg.get("toolCallId") or data.get("callId"),
                       "output": _tool_output(data, msg),
                       "is_error": explicit_failure(msg) or explicit_failure(data)}
        elif kind in ("assistant/message", "assistant/final", "assistant"):
            yield {"type": "message", "role": "assistant", "content": _text(data)}
        elif kind == "turn/end":
            reason = data.get("reason")
            if isinstance(reason, dict):
                reason = reason.get("kind")
            yield {"type": "task_complete" if reason in (None, "completed") else "turn_aborted"}


class DshReader:
    host = "dsh"

    @staticmethod
    def default_root() -> Path | None:
        return dsh_home()

    @staticmethod
    def discover(root: Path, *, sessions: bool) -> list[SourceFile]:
        if not sessions:
            return []
        return [
            _source(path, "session_turn")
            for path in sorted((root / "sessions").glob("*/session-*/session.v*.jsonl.zstd"))
            if path.is_file()
        ]

    @staticmethod
    def read(source: SourceFile, *, since: datetime | None = None
    ) -> Iterable[ImportItem]:
        match = _VERSION.search(source.path.name)
        if match is None or match.group(1) != "4":
            version = match.group(1) if match else "unknown"
            raise ValueError(f"unsupported DSH session format v{version}")
        raw = _decompress_session(zstandard.ZstdDecompressor(), source.path.read_bytes())
        turns = _dialogues(_trajectory_events(raw))
        return list(dialogue_items(turns, "dsh", source.path.as_posix()))

    @staticmethod
    def scan(access, *, types, since, limit):
        return _scan_dsh(access, types=types, since=since, limit=limit)


def _session_items(raw, collection, root, types):
    from .trajectory import session_items

    events = _trajectory_events(raw)
    if "trajectory" in types:
        events, evidence = tee(events) if "session_turn" in types else ((), events)
        yield from session_items(evidence, "dsh", collection, root, types)
    if "session_turn" in types:
        yield from dialogue_items(_dialogues(events), "dsh", collection, root)


def _scan_dsh(access, *, types, since, limit):
    result = ScanResult()
    if not types & {"session_turn", "trajectory"}:
        return result
    decompressor = zstandard.ZstdDecompressor()

    def load(path, *, kind):
        match = _VERSION.search(path.name)
        if match is None or match.group(1) != "4":
            raise ValueError("unsupported DSH session version")
        before = len(access.truncated)
        data = access.open_bytes(path, kind=kind)
        if len(access.truncated) != before:
            raise AccessDenied("truncated DSH session")
        try:
            return _decompress_session(decompressor, data)
        except zstandard.ZstdError as exc:
            raise ValueError("cannot decompress") from exc

    for root in access.roots:
        scan_jsonl_sessions(
            access, root, (root / "sessions").glob("*/session-*/session.v*.jsonl.zstd"),
            result=result, types=types, since=since, limit=limit, load=load, read=_session_items,
        )
    return finish_scan(access, result)
