"""Authenticated original-audio media response; KV refs never grant access."""

from urllib.parse import parse_qs, unquote, urlsplit

from jiuwen_memory.api import AgentMemoryError, Scope, UnsupportedCapabilityError, ValidationError
from jiuwen_memory_entry.core.error_response import error_response

PREFIX = "/v1/audio/original/"


def parse_audio_range(header, size):
    if not header:
        return 0, size - 1, 200
    try:
        if not header.startswith("bytes=") or "," in header:
            raise ValueError
        left, right = header[6:].split("-", 1)
        if not left:
            suffix = int(right)
            if suffix <= 0:
                raise ValueError
            start, end = max(0, size - suffix), size - 1
        else:
            start = int(left)
            end = min(int(right), size - 1) if right else size - 1
        if not 0 <= start <= end < size:
            raise ValueError
        return start, end, 206
    except (ValueError, TypeError):
        return 0, size - 1, 416


def handle_audio_request(handler, server):
    parts = urlsplit(handler.path)
    if not parts.path.startswith(PREFIX):
        return False
    if getattr(handler, "command", "GET") != "GET":
        handler.send(405, {"error": "MethodNotAllowed", "message": "audio originals require GET"})
        return True
    started = False
    try:
        uid = unquote(parts.path.removeprefix(PREFIX))
        if not uid or "/" in uid:
            raise ValidationError("invalid audio memory id")
        query = parse_qs(parts.query, keep_blank_values=True, strict_parsing=True)
        if set(query) - {"org", "space", "user", "agent", "session"} or any(
            len(v) != 1 for v in query.values()
        ):
            raise ValidationError("invalid audio scope")
        scope = Scope(**{k: v[0] for k, v in query.items()})
        with handler.human_primary_auth() as security:
            resources = server.api.media_resources
            if resources is None:
                raise UnsupportedCapabilityError("audio_original", "audio", "MemoryAPI")
            raw, mime = resources.audio.original(uid, scope, security=security)
        start, end, status = parse_audio_range(handler.headers.get("Range"), len(raw))
        started = True
        handler.send_response(status)
        handler.send_header("Content-Type", mime)
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Accept-Ranges", "bytes")
        if status == 416:
            handler.send_header("Content-Range", f"bytes */{len(raw)}")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
        else:
            if status == 206:
                handler.send_header("Content-Range", f"bytes {start}-{end}/{len(raw)}")
            body = raw[start:end + 1]
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)
    except (AgentMemoryError, ValueError) as exc:
        if started:
            handler.close_connection = True
            return True
        if isinstance(exc, ValueError):
            exc = ValidationError("invalid audio query")
        status, body, _ = error_response(exc)
        handler.send(status, body)
    return True
