"""SDK/shared Portal video transport, dispatched through the owning runtime."""

import base64
import io
from urllib.parse import urlsplit

from jiuwen_memory.api import AgentMemoryError, PermissionDeniedError, ValidationError

from .video_transport import VideoError, resource_query

# Base64 plus the IPC envelope must fit the shared transport's 64 MiB budget.
MAX_SDK_UPLOAD_BYTES = 32 * 1024**2


def _resume(library, scope, api, security):
    try:
        library.schedule_expiry(scope, api, security)
        library.kick_native(scope, api, security)
    except (AgentMemoryError, RuntimeError):
        # Image scheduling cannot undo an already committed add result.
        pass


def dispatch_video(api, payload, scope, security):
    actor = security.auth.actor
    if not actor.org or not actor.user or (scope.org, scope.user) != (actor.org, actor.user):
        raise PermissionDeniedError(message="video scope is outside the authenticated user")
    media = api.media_resources
    library = media.video.archive if media is not None else None
    path = payload.get("path", "")
    method = payload.get("method", "GET")
    parts = urlsplit(path)
    route = parts.path.removeprefix("/v1/portal-videos/").split("/")
    if library is None:
        if route == ["capabilities"]:
            return {"available": False}
        raise ValidationError("video archive is not configured")
    if method == "GET" and route == ["capabilities"]:
        capabilities = library.capabilities(api)
        return {**capabilities, "max_bytes": min(
            capabilities["max_bytes"], MAX_SDK_UPLOAD_BYTES,
        )}
    if route == ["settings"]:
        raise ValidationError("video settings are managed by the SDK host")
    if parts.query and not (method == "GET" and route == ["resources"]):
        raise ValidationError("unexpected video query")
    if method == "POST" and route == ["resources"]:
        body = payload.get("body")
        if not isinstance(body, dict) or type(body.get("size")) is not int:
            raise ValidationError("video size is required")
        if not 0 < body["size"] <= MAX_SDK_UPLOAD_BYTES:
            raise VideoError(413, "video exceeds SDK Portal upload limit")
        result = library.create(body, scope, api, security)
        _resume(library, scope, api, security)
        return result
    if method == "GET" and route == ["resources"]:
        offset, limit, filters = resource_query(parts.query, default_limit=6)
        _resume(library, scope, api, security)
        return library.list(scope, api, security, offset, limit, **filters)

    if len(route) < 2 or route[0] != "resources":
        raise ValidationError("invalid video resource route")
    resource_id = route[1]
    if method == "PUT" and route[2:] == ["content"]:
        encoded = payload.get("content_base64")
        length = payload.get("content_length")
        if type(length) is not int or not 0 < length <= MAX_SDK_UPLOAD_BYTES:
            raise VideoError(413, "video exceeds SDK Portal upload limit")
        if not isinstance(encoded, str) or len(encoded) != 4 * ((length + 2) // 3):
            raise ValidationError("invalid video content length")
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError:
            raise ValidationError("invalid video content encoding") from None
        if len(data) != length:
            raise ValidationError("invalid video content length")
        return library.upload(
            resource_id, scope, api, security, io.BytesIO(data), length, lambda _timeout: None,
        )
    if method == "GET" and len(route) == 2:
        return library.detail(resource_id, scope, api, security)
    if method == "POST" and route[2:] == ["category"]:
        return library.save_category(resource_id, payload.get("body"), scope, api, security)
    if method == "GET" and len(route) in (4, 5) and route[2] == "media":
        if route[3] not in {"frame", "poster", "sprite"}:
            raise ValidationError("only archived pictures are available")
        file, mime = library.media(
            resource_id,
            route[3],
            scope,
            api,
            security,
            version=route[4] if len(route) == 5 else None,
        )
        with file:
            data = file.read(2 * 1024**2 + 1)
        if len(data) > 2 * 1024**2:
            raise ValidationError("video picture exceeds transport limit")
        return {"media_base64": base64.b64encode(data).decode("ascii"), "mime": mime}
    if method == "POST" and len(route) == 3 and payload.get("body") == {}:
        if route[2] == "ingest":
            result = library.submit(resource_id, scope, api, security)
            _resume(library, scope, api, security)
            return result
        if route[2] == "forget":
            return library.forget(resource_id, scope, api, security)
        if route[2] in {"storyboard", "preview", "sprite-preview"}:
            return library.retry_storyboard(resource_id, scope, api, security)
    raise ValidationError("unsupported video resource operation")
