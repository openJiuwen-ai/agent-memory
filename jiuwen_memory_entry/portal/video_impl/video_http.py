"""HTTP-only media transport over authenticated Portal sessions."""

import json
import os
import uuid
from urllib.parse import urlsplit

from jiuwen_memory.api import VIDEO_RESOURCE_PREFIX, AgentMemoryError, ValidationError

from .video_transport import VideoError, parse_range, resource_query

PREFIX = VIDEO_RESOURCE_PREFIX


def _resume_archive(library, scope, api, security):
    try:
        library.schedule_expiry(scope, api, security)
        library.kick_native(scope, api, security)
    except (AgentMemoryError, RuntimeError):
        # A committed write remains committed if background work cannot be admitted.
        pass


def _media_route(route):
    if len(route) == 4:
        return route[2] == "media" and route[3] != "sprite"
    if len(route) == 5:
        return route[2] == "media" and route[3] in {"sprite", "frame"}
    return False


def _json(handler):
    if handler.headers.get_content_type() != "application/json":
        raise VideoError(400, "JSON body required")
    length = _length(handler)
    if length > 65536:
        raise VideoError(413, "JSON body too large")
    try:
        return json.loads(handler.rfile.read(length))
    except ValueError:
        raise VideoError(400, "invalid JSON body") from None


def _length(handler):
    if handler.headers.get("Transfer-Encoding"):
        raise VideoError(400, "transfer encoding is not supported")
    value = handler.headers.get("Content-Length")
    if len(handler.headers.get_all("Content-Length", [])) != 1:
        raise VideoError(400, "one Content-Length header required")
    if not value or not value.isascii() or not value.isdecimal():
        raise VideoError(400, "valid Content-Length required")
    return int(value)


def handle_video_request(handler, server):
    parts = urlsplit(handler.path)
    if parts.path != PREFIX and not parts.path.startswith(PREFIX + "/"):
        return False
    request_id = uuid.uuid4().hex
    response_started = False
    try:
        writing = handler.command in {"POST", "PUT"}
        if handler.command not in {"GET", "POST", "PUT"}:
            raise VideoError(405, "method not allowed")
        with handler.portal_video_context(request_id, writing=writing) as (security, scope):
            library = server.video_library
            route = parts.path.removeprefix(PREFIX).split("/")[1:]
            recovery = getattr(server, "video_settings_recovery", None)
            if library is None and not (route == ["settings"] and recovery is not None):
                if handler.command == "GET" and route == ["capabilities"]:
                    response_started = True
                    handler.send(200, {"available": False}, request_id=request_id)
                    return True
                raise VideoError(404, "video uploads are not configured")
            method = handler.command
            if parts.query and not (method == "GET" and route == ["resources"]):
                raise VideoError(400, "unexpected video query")
            status = 200
            if method == "GET" and route == ["capabilities"]:
                result = library.capabilities(server.api)
            elif route == ["settings"]:
                models = recovery or library.models
                if models is None:
                    raise VideoError(404, "video model settings are not configured by the host")
                if method == "GET":
                    result = models.read(security)
                elif method == "POST":
                    result = models.save(_json(handler), security)
                else:
                    raise VideoError(405, "method not allowed")
            elif method == "POST" and route == ["resources"]:
                result = library.create(_json(handler), scope, server.api, security)
                _resume_archive(library, scope, server.api, security)
                status = 201
            elif method == "GET" and route == ["resources"]:
                offset, limit, filters = resource_query(parts.query)
                result = library.list(scope, server.api, security, offset, limit, **filters)
                _resume_archive(library, scope, server.api, security)
            elif len(route) >= 2 and route[0] == "resources":
                resource_id = route[1]
                if method == "GET" and len(route) == 2:
                    result = library.detail(resource_id, scope, server.api, security)
                elif method == "POST" and route[2:] == ["category"]:
                    result = library.save_category(
                        resource_id, _json(handler), scope, server.api, security
                    )
                elif method == "PUT" and route[2:] == ["content"]:
                    result = library.upload(
                        resource_id,
                        scope,
                        server.api,
                        security,
                        handler.rfile,
                        _length(handler),
                        handler.connection.settimeout,
                    )
                elif method == "POST" and route[2:] in (
                    ["ingest"],
                    ["forget"],
                    ["preview"],
                    ["sprite-preview"],
                    ["storyboard"],
                ):
                    if _json(handler) != {}:
                        raise VideoError(400, "empty JSON body required")
                    if route[2] == "ingest":
                        result = library.submit(resource_id, scope, server.api, security)
                        status = 200
                    elif route[2] == "storyboard":
                        result = library.retry_storyboard(resource_id, scope, server.api, security)
                        status = 202
                    elif route[2] == "preview":
                        result = library.retry_poster(resource_id, scope, server.api, security)
                        status = 202
                    elif route[2] == "sprite-preview":
                        result = library.retry_sprite(resource_id, scope, server.api, security)
                        status = 202
                    else:
                        result = library.forget(resource_id, scope, server.api, security)
                    _resume_archive(library, scope, server.api, security)
                elif method == "GET" and _media_route(route):
                    media_file, mime = library.media(
                        resource_id,
                        route[3],
                        scope,
                        server.api,
                        security,
                        version=route[4] if len(route) == 5 else None,
                    )
                    with media_file as file:
                        size = os.fstat(file.fileno()).st_size
                        try:
                            start, end, ranged = parse_range(handler.headers.get("Range"), size)
                        except VideoError:
                            response_started = True
                            handler.send_response(416)
                            handler.send_header("Content-Range", f"bytes */{size}")
                            handler.send_header("Content-Length", "0")
                            handler.send_header("Cache-Control", "no-store")
                            handler.end_headers()
                            return True
                        response_started = True
                        handler.send_response(206 if ranged else 200)
                        handler.send_header("Content-Type", mime)
                        handler.send_header("Content-Length", str(end - start + 1))
                        handler.send_header("Accept-Ranges", "bytes")
                        handler.send_header("Cache-Control", "no-store")
                        handler.send_header("X-Content-Type-Options", "nosniff")
                        if ranged:
                            handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                        handler.end_headers()
                        file.seek(start)
                        remaining = end - start + 1
                        while remaining:
                            data = file.read(min(262144, remaining))
                            if not data:
                                handler.close_connection = True
                                return True
                            handler.wfile.write(data)
                            remaining -= len(data)
                    return True
                else:
                    raise VideoError(404, "video route not found")
            else:
                raise VideoError(404, "video route not found")
            response_started = True
            handler.send(status, result, request_id=request_id)
    except VideoError as error:
        handler.close_connection = True
        if response_started:
            return True
        handler.send(
            error.status, {"error": "VideoError", "message": str(error)}, request_id=request_id
        )
    except ValidationError as error:
        handler.close_connection = True
        if response_started:
            return True
        handler.send_api_error(error, str(error), request_id=request_id)
    except AgentMemoryError as error:
        handler.close_connection = True
        if response_started:
            return True
        handler.send_api_error(
            error,
            "video request rejected; check permissions and configuration",
            request_id=request_id,
        )
    except OSError:
        handler.close_connection = True
    except Exception:
        handler.close_connection = True
        if response_started:
            return True
        handler.send_api_error("InternalError", request_id=request_id)
    return True
