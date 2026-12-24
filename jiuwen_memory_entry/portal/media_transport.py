"""Authenticated Portal media transport for HTTP and SDK hosts."""

import base64
import uuid
from urllib.parse import parse_qs, urlsplit

from jiuwen_memory.api import PermissionDeniedError, ValidationError
from jiuwen_memory_entry.core.api_contract import to_jsonable

_LIMITS = {"image": 20_000_000, "audio": 33_554_432}
_PREFIXES = {f"/v1/portal-{kind}s/": kind for kind in _LIMITS}


def dispatch_images(api, payload, scope, security):
    return _dispatch(api, payload, scope, security, "image")


def dispatch_audios(api, payload, scope, security):
    return _dispatch(api, payload, scope, security, "audio")


def _dispatch(api, payload, scope, security, kind):
    actor = security.auth.actor
    if not actor.org or not actor.user or (scope.org, scope.user) != (actor.org, actor.user):
        raise PermissionDeniedError(f"{kind} scope")
    parts = urlsplit(payload["path"])
    prefix = f"/v1/portal-{kind}s/"
    if not parts.path.startswith(prefix):
        raise ValidationError("invalid media route")
    route = parts.path.removeprefix(prefix).split("/")
    method = payload["method"]
    resources = api.media_resources
    available = resources is not None and getattr(resources.capabilities(), kind)
    if method == "GET" and route == ["capabilities"]:
        return {"available": available, "max_bytes": _LIMITS[kind]}
    if not available:
        raise ValidationError(f"{kind} pipeline is not configured")
    if method == "PUT":
        if parts.query or len(route) != 2 or route[0] != "uploads":
            raise ValidationError("unsupported media operation")
        data = _decode_upload(payload, kind)
        service = getattr(resources, kind)
        units = service.upload(data, scope, upload_id=route[1], security=security)
        return {"items": [to_jsonable(unit) for unit in units]}
    if method == "GET" and route == ["memories"]:
        return _list_memories(api, parts.query, scope, security, kind)
    if method != "GET" or parts.query:
        raise ValidationError("unsupported media operation")
    if kind == "image" and len(route) == 3 and route[0] == "preview":
        unit = api.get(route[1], scope, security=security)
        data = resources.image.preview(
            unit.source_ref, scope, media_revision=route[2], security=security
        )
        return {"media_base64": base64.b64encode(data).decode("ascii"), "mime": "image/jpeg"}
    if kind == "audio" and len(route) == 2:
        if route[0] == "evidence":
            return resources.audio.evidence(route[1], scope, security=security)
        if route[0] == "original":
            data, mime = resources.audio.original(route[1], scope, security=security)
            if len(data) > _LIMITS[kind]:
                raise ValidationError("audio playback exceeds Portal byte budget")
            return {"media_base64": base64.b64encode(data).decode("ascii"), "mime": mime}
    raise ValidationError("unsupported media operation")


def _decode_upload(payload, kind):
    length = payload.get("content_length")
    encoded = payload.get("content_base64")
    invalid_request = (
        type(length) is not int or not 0 < length <= _LIMITS[kind]
        or not isinstance(encoded, str) or len(encoded) != 4 * ((length + 2) // 3)
    )
    if invalid_request:
        raise ValidationError(f"invalid {kind} upload length")
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise ValidationError(f"invalid {kind} upload encoding") from None
    if len(data) != length:
        raise ValidationError(f"incomplete {kind} upload")
    return data


def _list_memories(api, raw_query, scope, security, kind):
    query = parse_qs(raw_query, keep_blank_values=True)
    if set(query) - {"offset", "limit", "text"} or any(
        len(value) != 1 for value in query.values()
    ):
        raise ValidationError(f"invalid {kind} list query")
    try:
        offset = int(query.get("offset", ["0"])[0])
        limit = int(query.get("limit", ["12"])[0])
    except ValueError:
        raise ValidationError(f"invalid {kind} pagination") from None
    if offset < 0 or not 1 <= limit <= 50:
        raise ValidationError(f"invalid {kind} pagination")
    filters = {"system_metadata.pipeline": kind, "lifecycle": "active"}
    text = query.get("text", [""])[0].strip()
    if len(text) > 1000:
        raise ValidationError(f"{kind} search text exceeds budget")
    if text:
        candidates = api.list(scope, security=security, offset=0, limit=1000, filters=filters)
        if candidates.count > 1000:
            raise ValidationError(f"{kind} text filter exceeds 1000 candidates; narrow scope")
        query = text.casefold()
        matching = [unit for unit in candidates.items
                    if query in "\n".join([unit.content, *unit.tags]).casefold()]
        return {"items": [to_jsonable(unit) for unit in matching[offset:offset + limit]],
                "count": len(matching)}
    result = api.list(scope, security=security, offset=offset, limit=limit, filters=filters)
    return {"items": [to_jsonable(unit) for unit in result.items], "count": result.count}


def read_upload(handler, kind):
    lengths = handler.headers.get_all("Content-Length", [])
    invalid_request = (
        handler.headers.get("Transfer-Encoding") or len(lengths) != 1
        or not lengths[0].isascii() or not lengths[0].isdecimal()
        or handler.headers.get_content_type() != "application/octet-stream"
    )
    if invalid_request:
        raise ValidationError(f"invalid {kind} content request")
    length = int(lengths[0])
    if not 0 < length <= _LIMITS[kind]:
        raise ValidationError(f"{kind} upload exceeds byte budget")
    data = handler.rfile.read(length)
    if len(data) != length:
        raise ValidationError(f"incomplete {kind} upload")
    return {"content_base64": base64.b64encode(data).decode("ascii"), "content_length": length}


def handle_portal_media_request(handler, server):
    kind = next((k for prefix, k in _PREFIXES.items() if handler.path.startswith(prefix)), None)
    if kind is None:
        return False
    from jiuwen_memory_entry.portal.hosting import request_error

    request_id = uuid.uuid4().hex
    started = False
    try:
        with handler.portal_video_context(request_id, writing=handler.command == "PUT") as (
            security,
            scope,
        ):
            payload = {"path": handler.path, "method": handler.command}
            if handler.command == "PUT":
                payload.update(read_upload(handler, kind))
            result = _dispatch(server.api, payload, scope, security, kind)
        # Binary media use a separate response; no Base64 crosses the browser boundary.
        if "media_base64" in result:
            data = base64.b64decode(result["media_base64"], validate=True)
            started = True
            handler.send_response(200)
            for key, value in {
                "Content-Type": result["mime"],
                "Content-Length": str(len(data)),
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            }.items():
                handler.send_header(key, value)
            handler.end_headers()
            handler.wfile.write(data)
        else:
            started = True
            handler.send(200, result, request_id=request_id)
    except (BrokenPipeError, ConnectionResetError):
        handler.close_connection = True
    except Exception as error:
        if started:
            handler.close_connection = True
        else:
            status, body = request_error(error)
            handler.send(status, body, request_id=request_id)
    return True
