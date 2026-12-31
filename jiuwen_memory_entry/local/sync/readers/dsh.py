"""DSH sessions: only known v4 event streams, decompressed read-only."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import zstandard

from jiuwen_memory_entry.local.hosts.dsh import dsh_home
from jiuwen_memory_entry.local.sync.access import MAX_SESSION_BYTES, AccessDenied
from jiuwen_memory_entry.local.sync.model import ImportItem, SourceFile
from jiuwen_memory_entry.local.sync.readers import _source, finish_scan, older_than
from jiuwen_memory_entry.local.sync.readers.sessions import jsonl_events, session_items
from jiuwen_memory_entry.local.trajectory import explicit_failure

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


def _event_time(event: dict) -> datetime | None:
    """Read the epoch-millisecond time used by DSH v4 session events."""
    value = event.get("time")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(value / 1000, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _turns(raw: bytes) -> Iterator[tuple[str, datetime | None]]:
    user = ""
    assistant = ""
    user_at = None
    assistant_at = None
    for line in raw.decode("utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        payload = event.get("payload")
        if not isinstance(payload, dict):
            data = event.get("data")
            payload = data if isinstance(data, dict) else event
        if kind == "user/message":
            source = payload.get("source") or event.get("source")
            if isinstance(source, dict):
                source = source.get("kind")
            if isinstance(source, str) and source.lower() in {"user", "human", "external"}:
                user = _text(payload)
                assistant = ""
                user_at = _event_time(event)
                assistant_at = None
        elif kind in ("assistant/message", "assistant/final", "assistant"):
            text = _text(payload)
            if text:
                assistant = text
                assistant_at = _event_time(event) or assistant_at
        elif kind == "turn/end":
            if user and assistant:
                yield f"user: {user}\nassistant: {assistant}", assistant_at or user_at
            user = ""
            assistant = ""
            user_at = None
            assistant_at = None
    if user and assistant:
        yield f"user: {user}\nassistant: {assistant}", assistant_at or user_at


def _tool_output(data: dict, message: dict):
    """Only a structured foreground result can attest to a DSH command's exit."""
    parts = (data.get("value"), data.get("result"), message, data)
    text = _text(message)
    if not text:
        for part in parts:
            output = part.get("output") if isinstance(part, dict) else part
            if isinstance(output, str) and output.strip():
                text = output
                break
    for part in parts:
        if not isinstance(part, dict) or part.get("kind", "foreground") != "foreground":
            continue
        if "exitCode" in part or "exit_code" in part:
            return {**part, "output": text}
    return text or data.get("result") or data.get("output")


def _session_events(raw: bytes, *, tools: bool):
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
        elif tools and kind == "tool/call":
            yield {"type": kind, "callId": data.get("callId"), "name": data.get("name"),
                   "arguments": data.get("arguments")}
        elif tools and kind == "tool/result":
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
        collection = source.path.as_posix()
        return [
            ImportItem(
                kind="session_turn",
                text=text,
                source_key=f"dsh:{collection}#turn:{turn}",
                locator=f"{collection}#{turn + 1}",
                occurred_at=occurred_at,
            )
            for turn, (text, occurred_at) in enumerate(_turns(raw))
        ]

    @staticmethod
    def scan(access, *, types, since, limit):
        return _scan_dsh(access, types=types, since=since, limit=limit)


def _scan_dsh(access, *, types, since, limit):
    from jiuwen_memory_entry.local.sync.model import ItemId, RangeKey, ScanResult

    result = ScanResult()
    if not types & {"session_turn", "trajectory"}:
        return result
    kind = "session_turn" if "session_turn" in types else "trajectory"
    decompressor = zstandard.ZstdDecompressor()
    count = 0
    for root in access.roots:
        for path in sorted((root / "sessions").glob("*/session-*/session.v*.jsonl.zstd")):
            key = RangeKey(str(root), kind)
            result.complete.setdefault(key, True)
            if limit is not None and count >= limit:
                result.complete[key] = False
                continue
            match = _VERSION.search(path.name)
            if match is None or match.group(1) != "4":
                result.complete[key] = False
                result.skipped.append((str(path), "unsupported DSH session version"))
                continue
            try:
                if older_than(path.stat().st_mtime, since):
                    result.complete[key] = False
                    continue
                truncated_before = len(access.truncated)
                data = access.open_bytes(path, kind=kind)
                if len(access.truncated) != truncated_before:
                    result.complete[key] = False
                    continue
            except AccessDenied:
                result.complete[key] = False
                continue
            except OSError:
                result.complete[key] = False
                result.skipped.append((str(path), "session file unreadable"))
                continue
            try:
                raw = _decompress_session(decompressor, data)
            except ValueError as exc:
                result.complete[key] = False
                result.skipped.append((str(path), str(exc)))
                continue
            except zstandard.ZstdError:
                result.complete[key] = False
                result.skipped.append((str(path), "cannot decompress"))
                continue
            # Identity must come from the file itself: a global counter renumbers later
            # sessions when an earlier one changes, which rewrites and deletes the
            # wrong turns. ``collection`` keeps same-named files in other session
            # directories apart.
            collection = path.relative_to(root).as_posix()
            turns = _turns(raw) if "session_turn" in types else ()
            for turn, (text, occurred_at) in enumerate(turns):
                if limit is not None and count >= limit:
                    result.complete[key] = False
                    break
                result.items.append(
                    ImportItem(
                        item_id=ItemId("session_turn", collection, f"turn:{turn}"),
                        text=text,
                        occurred_at=occurred_at,
                        locator=f"{collection}#{turn + 1}",
                        root=str(root),
                    )
                )
                count += 1
            if "trajectory" in types:
                events = _session_events(raw, tools=True)
                for item in session_items(events, "dsh", collection, str(root), types):
                    if limit is not None and count >= limit:
                        result.complete[key] = False
                        break
                    result.items.append(item)
                    count += 1
    return finish_scan(access, result)
