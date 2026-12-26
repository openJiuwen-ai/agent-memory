"""SDK/shared Portal video transport, dispatched through the owning runtime."""

import base64
from urllib.parse import urlsplit

from jiuwen_memory.api import PermissionDeniedError, ValidationError

from .video_transport import resource_query


def dispatch_video(api, payload, scope, security):
    actor = security.auth.actor
    if not actor.org or not actor.user or (scope.org, scope.user) != (actor.org, actor.user):
        raise PermissionDeniedError(message="video scope is outside the authenticated user")
    library = api.video_resources
    path = payload.get("path", "")
    method = payload.get("method", "GET")
    parts = urlsplit(path)
    route = parts.path.removeprefix("/v1/portal-videos/").split("/")
    if library is None:
        if route == ["capabilities"]:
            return {"available": False}
        raise ValidationError("video archive is not configured")
    if method == "GET" and route == ["capabilities"]:
        return {**library.capabilities(api), "upload_enabled": False, "sdk_ingest": True}
    if route == ["settings"]:
        if path != "/v1/portal-videos/settings" or library.models is None:
            raise ValidationError("video settings are managed by the SDK host")
        if method == "GET":
            return library.models.read(security)
        if method == "POST":
            return library.models.save(payload.get("body"), security)
        raise ValidationError("unsupported video settings operation")
    if method == "GET" and route == ["resources"]:
        offset, limit, filters = resource_query(parts.query, default_limit=6)
        try:
            library.kick_native(scope, api, security)
        except PermissionDeniedError:
            pass
        return library.list(scope, api, security, offset, limit, **filters)

    if len(route) < 2 or route[0] != "resources":
        raise ValidationError("invalid video resource route")
    resource_id = route[1]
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
        if route[2] == "forget":
            return library.forget(resource_id, scope, api, security)
        if route[2] in {"storyboard", "preview", "sprite-preview"}:
            return library.retry_storyboard(resource_id, scope, api, security)
    raise ValidationError("unsupported video resource operation")
