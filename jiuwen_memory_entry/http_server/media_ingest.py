"""Provider-authenticated multimodal upload and native add protocol.

Four routes under ``/v1/media`` give non-browser callers (the Jiuwen Swarm
memory Provider) the same trusted pipelines the Portal browser session uses:

- ``POST /v1/media/capabilities`` — authenticated capability report that
  reflects the server's actually assembled image / audio / video pipelines,
  upload limits, and the protocol version. A 404 here means an older server
  without the protocol; the client must treat that as "multimodal disabled"
  while ordinary text memory keeps working.
- ``POST /v1/media/uploads`` — reserve an upload slot. The server binds the
  reference (upload ID) to the authenticated actor, the full target scope,
  the declared filename / size, an expiry, and — for video — a video library
  resource reserved with the same checks the Portal applies.
- ``PUT /v1/media/uploads/<upload_id>`` — one bounded raw
  ``application/octet-stream`` transfer. Video bytes stream straight into the
  video library's managed storage (ffprobe validation, sha256, disk budget);
  image and audio bytes land in a bounded in-memory registry.
- ``POST /v1/media/add`` — submit the reference to the native
  ``POST /v1/add → MemoryAPI.add → Engine.write`` orchestration and wait for
  the real memory IDs. Upload references are not credentials: every request
  re-authenticates and re-checks actor, scope, state, and expiry.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

from jiuwen_memory.api import (
    AuthenticationError,
    PermissionDeniedError,
    UnsupportedCapabilityError,
    ValidationError,
    VideoResourceError,
)
from jiuwen_memory.api import Scope as ApiScope
from jiuwen_memory_entry.core.auth_middleware import authenticated, credentials_from_headers
from jiuwen_memory_entry.core.error_response import error_response

PREFIX = "/v1/media"
PROTOCOL_VERSION = 1
IMAGE_MAX_BYTES = 20000000
AUDIO_MAX_BYTES = 33554432
UPLOAD_TTL_SECONDS = 1800.0
MAX_PENDING_PER_ACTOR = 8
MAX_PENDING_BUFFER_BYTES = 268435456
JSON_MAX_BYTES = 65536
_MODALITIES = ("image", "audio", "video")
_SCOPE_AXES = ("org", "space", "user", "agent", "session")


class _UploadExpiredError(Exception):
    """The controlled reference is gone; the client must upload again."""


@dataclass(eq=False)
class _MediaRecord:
    upload_id: str
    modality: str
    actor: tuple[str, str]
    scope: dict[str, str]
    filename: str
    size: int
    project: str
    created_at: float
    expires_at: float
    sha256: str = ""
    state: str = "reserved"
    data: bytes | None = None
    video_resource_id: str = ""
    add_done: bool = False
    add_receipt: dict[str, Any] | None = field(default=None, repr=False)
    add_lock: Any = field(default_factory=threading.Lock, repr=False)


class MediaUploads:
    """Bounded registry of provider upload references (server lifetime)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, _MediaRecord] = {}

    def _prune_locked(self, now: float) -> None:
        expired = [key for key, item in self._items.items() if item.expires_at <= now]
        for key in expired:
            record = self._items.pop(key)
            if record.video_resource_id and not record.add_done:
                # The video library keeps its own reservation state; the
                # reference itself simply stops being claimable here.
                pass

    def reserve(
        self, *, modality: str, actor: tuple[str, str], scope: dict[str, str],
        filename: str, size: int, project: str,
    ) -> _MediaRecord:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            # Finished receipts stay replayable until the TTL, but only
            # unfinished reservations occupy the per-actor pending budget.
            pending = [
                item for item in self._items.values()
                if item.actor == actor and not item.add_done
            ]
            if len(pending) >= MAX_PENDING_PER_ACTOR:
                raise ValidationError("too many pending media uploads for this identity")
            buffered = sum(item.size for item in pending if item.modality != "video")
            if modality != "video" and buffered + size > MAX_PENDING_BUFFER_BYTES:
                raise ValidationError("pending media upload buffer exceeds the byte budget")
            record = _MediaRecord(
                upload_id=uuid.uuid4().hex,
                modality=modality,
                actor=actor,
                scope=scope,
                filename=filename,
                size=size,
                project=project,
                created_at=now,
                expires_at=now + UPLOAD_TTL_SECONDS,
            )
            self._items[record.upload_id] = record
            return record

    def attach_video(self, record: _MediaRecord, resource_id: str) -> None:
        with self._lock:
            if self._items.get(record.upload_id) is not record:
                raise ValidationError("media upload reservation is no longer valid")
            record.video_resource_id = resource_id

    def claim(self, upload_id: str, actor: tuple[str, str]) -> _MediaRecord:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            record = self._items.get(upload_id)
        if record is None:
            raise _UploadExpiredError("unknown or expired media upload")
        if record.actor != actor:
            # A reference is not a credential: another authenticated identity
            # must never be able to consume it.
            raise PermissionDeniedError("media upload belongs to another identity")
        if record.expires_at <= now:
            raise _UploadExpiredError("media upload reference expired")
        return record

    def mark_ready(self, record: _MediaRecord, *, sha256: str, data: bytes | None) -> None:
        with self._lock:
            if self._items.get(record.upload_id) is not record or record.state != "reserved":
                raise ValidationError("media upload is not in the reserved state")
            record.state = "ready"
            record.sha256 = sha256
            if data is not None:
                record.data = data

    def mark_video_ready(self, record: _MediaRecord, *, sha256: str) -> None:
        with self._lock:
            if self._items.get(record.upload_id) is not record or record.state != "reserved":
                raise ValidationError("media upload is not in the reserved state")
            record.state = "ready"
            record.sha256 = sha256

    def finish(self, record: _MediaRecord, receipt: dict[str, Any]) -> None:
        """Store the completed add result so repeated adds stay idempotent."""
        with self._lock:
            if self._items.get(record.upload_id) is not record:
                return
            record.add_done = True
            record.add_receipt = receipt
            record.data = None

    def drop(self, record: _MediaRecord) -> None:
        with self._lock:
            self._items.pop(record.upload_id, None)


def _actor_pair(security) -> tuple[str, str]:
    actor = security.auth.actor
    return actor.org, actor.user


def _scope_dict(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict) or set(raw) - set(_SCOPE_AXES):
        raise ValidationError("media scope must be an object with scope axes only")
    scope = {}
    for axis in _SCOPE_AXES:
        value = raw.get(axis)
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise ValidationError("media scope axes must be strings")
        scope[axis] = value
    return scope


def _require_actor_scope(scope: dict[str, str], security) -> None:
    actor = security.auth.actor
    if not actor.org or not actor.user:
        raise AuthenticationError("media uploads require an authenticated identity")
    if (scope["org"], scope["user"]) != (actor.org, actor.user):
        raise PermissionDeniedError("media scope must match the authenticated identity")


def _authorize_media_scope(server, security, scope, project=None):
    authorize = getattr(server, "authorize_media_scope", None)
    if authorize is not None:
        scope, security = authorize(security, scope, project)
    if scope is not None:
        _require_actor_scope(scope, security)
    return scope, security


def _to_api_scope(scope: dict[str, str]) -> ApiScope:
    return ApiScope(**{axis: scope[axis] for axis in _SCOPE_AXES})


def _media_capabilities(server, scope: dict[str, str] | None) -> dict[str, Any]:
    api = server.api
    resources = api.media_resources
    capabilities = resources.capabilities() if resources is not None else None
    image = capabilities is not None and capabilities.image
    audio = capabilities is not None and capabilities.audio
    direct_video = capabilities is not None and capabilities.video
    video = False
    video_max = 0
    video_extensions: list[str] = []
    library = getattr(server, "video_library", None)
    if library is not None:
        caps = library.capabilities(api)
        video_max = int(caps.get("max_bytes", 0))
        video_extensions = list(caps.get("extensions", []))
        scope_bound = True
        if scope is not None:
            bindings = getattr(library, "bindings", None)
            scope_bound = bindings is not None and _scope_key(_to_api_scope(scope)) in bindings
        video = (
            direct_video
            and bool(caps.get("upload_enabled"))
            and scope_bound
        )
    return {
        "protocol": PROTOCOL_VERSION,
        "media": {
            "image": {"available": image, "max_bytes": IMAGE_MAX_BYTES},
            "audio": {"available": audio, "max_bytes": AUDIO_MAX_BYTES},
            "video": {
                "available": video,
                "direct_available": direct_video,
                "max_bytes": video_max,
                "extensions": video_extensions,
            },
        },
    }


def _scope_key(scope: ApiScope) -> str:
    return json.dumps(
        {axis: getattr(scope, axis) for axis in _SCOPE_AXES},
        sort_keys=True, separators=(",", ":"),
    )


def _json_body(handler, limit: int = JSON_MAX_BYTES) -> dict[str, Any]:
    if handler.headers.get("Transfer-Encoding"):
        raise ValidationError("transfer encoding is not supported")
    lengths = handler.headers.get_all("Content-Length", [])
    if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
        raise ValidationError("valid Content-Length required")
    length = int(lengths[0])
    if length > limit:
        raise ValidationError("media JSON body exceeds the budget")
    if handler.headers.get_content_type() != "application/json":
        raise ValidationError("JSON content type required")
    raw = handler.rfile.read(length) if length else b""
    if len(raw) != length:
        raise ValidationError("incomplete media request body")
    try:
        body = json.loads(raw) if raw else {}
    except ValueError:
        raise ValidationError("invalid media JSON body") from None
    if not isinstance(body, dict):
        raise ValidationError("media JSON body must be an object")
    return body


def _octet_length(handler, max_bytes: int) -> int:
    if handler.headers.get("Transfer-Encoding"):
        raise ValidationError("transfer encoding is not supported")
    lengths = handler.headers.get_all("Content-Length", [])
    if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
        raise ValidationError("valid Content-Length required")
    length = int(lengths[0])
    if not 0 < length <= max_bytes:
        raise ValidationError("media upload exceeds the byte budget")
    if handler.headers.get_content_type() != "application/octet-stream":
        raise ValidationError("octet-stream content type required")
    return length


def _reserved_upload(server, security, body: dict[str, Any]) -> dict[str, Any]:
    modality = body.get("modality")
    if modality not in _MODALITIES:
        raise ValidationError("media upload modality must be image, audio or video")
    scope = _scope_dict(body.get("scope"))
    _, security = _authorize_media_scope(server, security, scope, body.get("project", ""))
    filename = body.get("filename")
    size = body.get("size")
    project = body.get("project", "")
    if not isinstance(filename, str) or not filename or len(filename) > 255:
        raise ValidationError("media upload filename is invalid")
    if any(ord(char) < 32 for char in filename):
        raise ValidationError("media upload filename is invalid")
    if not isinstance(project, str) or len(project) > 128:
        raise ValidationError("media upload project is invalid")
    if isinstance(size, bool) or not isinstance(size, int):
        raise ValidationError("media upload size must be an integer")
    api = server.api
    resources = api.media_resources
    if resources is None:
        raise UnsupportedCapabilityError("media_upload", modality, "MemoryAPI")
    capabilities = resources.capabilities()
    if modality == "image":
        if not capabilities.image:
            raise UnsupportedCapabilityError("media_upload", "image", "MemoryAPI")
        if not 0 < size <= IMAGE_MAX_BYTES:
            raise ValidationError("media upload exceeds the image byte budget")
    elif modality == "audio":
        if not capabilities.audio:
            raise UnsupportedCapabilityError("media_upload", "audio", "MemoryAPI")
        if not 0 < size <= AUDIO_MAX_BYTES:
            raise ValidationError("media upload exceeds the audio byte budget")
    else:
        library = getattr(server, "video_library", None)
        if library is None:
            raise UnsupportedCapabilityError("media_upload", "video", "HttpServer")
        if not capabilities.video:
            raise UnsupportedCapabilityError("media_upload", "video", "MemoryAPI")
        api_scope = _to_api_scope(scope)
        record = server.media_uploads.reserve(
            modality=modality, actor=_actor_pair(security), scope=scope,
            filename=filename, size=size, project=project,
        )
        try:
            dto = library.create(
                {"name": filename, "size": size, "project": project, "tags": []},
                api_scope, api, security,
            )
        except BaseException:
            # The library refused the reservation (quota, concurrent upload,
            # codec gate): drop the reference so the failure does not consume
            # the caller's pending budget.
            server.media_uploads.drop(record)
            raise
        server.media_uploads.attach_video(record, dto["id"])
        return {
            "upload_id": record.upload_id,
            "modality": modality,
            "expires_at": record.expires_at,
            "video_resource_id": dto["id"],
        }
    record = server.media_uploads.reserve(
        modality=modality, actor=_actor_pair(security), scope=scope,
        filename=filename, size=size, project=project,
    )
    return {
        "upload_id": record.upload_id,
        "modality": modality,
        "expires_at": record.expires_at,
    }


def _receive_upload(server, security, upload_id: str, handler) -> dict[str, Any]:
    if not upload_id or any(char not in "0123456789abcdef" for char in upload_id):
        raise ValidationError("invalid media upload reference")
    record = server.media_uploads.claim(upload_id, _actor_pair(security))
    _, security = _authorize_media_scope(server, security, record.scope, record.project)
    if record.state != "reserved":
        raise ValidationError("media upload was already received")
    length = _octet_length(handler, record.size)
    if length != record.size:
        raise ValidationError("media upload length does not match the reservation")
    expected_digest = handler.headers.get("X-Upload-Sha256", "").strip().lower()
    if record.modality == "video":
        library = server.video_library
        dto = library.upload(
            record.video_resource_id, _to_api_scope(record.scope), server.api, security,
            handler.rfile, length, handler.connection.settimeout,
        )
        digest = str(dto.get("sha256") or "")
        if expected_digest and digest != expected_digest:
            raise ValidationError("media upload digest mismatch")
        server.media_uploads.mark_video_ready(record, sha256=digest)
        return {"upload_id": record.upload_id, "state": "ready", "sha256": digest,
                "size": length}
    data = handler.rfile.read(length)
    if len(data) != length:
        raise ValidationError("incomplete media upload")
    digest = hashlib.sha256(data).hexdigest()
    if expected_digest and digest != expected_digest:
        raise ValidationError("media upload digest mismatch")
    server.media_uploads.mark_ready(record, sha256=digest, data=data)
    return {"upload_id": record.upload_id, "state": "ready", "sha256": digest,
            "size": length}


def _media_add(server, security, body: dict[str, Any]) -> dict[str, Any]:
    upload_id = body.get("upload_id")
    if not isinstance(upload_id, str) or not upload_id:
        raise ValidationError("media add requires an upload_id")
    allowed = {"upload_id", "scope", "project"}
    if set(body) - allowed:
        raise ValidationError("invalid media add fields")
    record = server.media_uploads.claim(upload_id, _actor_pair(security))
    _, security = _authorize_media_scope(server, security, record.scope, record.project)
    scope = _scope_dict(body.get("scope", record.scope))
    if scope != record.scope:
        raise PermissionDeniedError("media add scope must match the reservation")
    project = body.get("project", record.project)
    if not isinstance(project, str) or len(project) > 128:
        raise ValidationError("media add project is invalid")
    if project != record.project:
        raise PermissionDeniedError("media add project must match the reservation")
    if not record.add_lock.acquire(blocking=False):
        raise ValidationError("media add is already in progress; reconcile before retrying")
    try:
        if record.add_done and record.add_receipt is not None:
            # Idempotent replay still requires the original scope and project.
            return dict(record.add_receipt)
        if record.state != "ready":
            raise ValidationError("media upload has not completed")
        return _publish_media_add(server, security, record)
    finally:
        record.add_lock.release()


def _publish_media_add(server, security, record: _MediaRecord) -> dict[str, Any]:
    api_scope = _to_api_scope(record.scope)
    api = server.api
    if record.modality == "video":
        library = server.video_library
        dto = library.submit(record.video_resource_id, api_scope, api, security)
        receipt = {
            "success": True,
            "status": "succeeded",
            "written": int(dto.get("written", 0)),
            "unit_ids": [str(item) for item in dto.get("unit_ids", [])],
        }
        server.media_uploads.finish(record, receipt)
        # The managed upload already owns its resource. Native add therefore
        # skips creating a second resource and cannot start its archive here.
        try:
            library.kick_native(api_scope, api, security)
            library.schedule_expiry(api_scope, api, security)
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Committed video archive scheduling failed: %s", type(exc).__name__,
            )
        return receipt
    if record.data is None:
        raise ValidationError("media upload bytes are no longer available")
    resources = api.media_resources
    if resources is None:
        raise UnsupportedCapabilityError("media_upload", record.modality, "MemoryAPI")
    if record.modality == "image":
        units = resources.image.upload(
            record.data, api_scope, security=security, upload_id=record.upload_id,
            project=record.project,
        )
    else:
        # The audio API requires the dashed canonical UUID form; the protocol
        # reference is the hex form used in URLs.
        units = resources.audio.upload(
            record.data, api_scope, security=security,
            upload_id=str(uuid.UUID(record.upload_id)),
            project=record.project,
        )
    receipt = {
        "success": True,
        "status": "succeeded",
        "written": len(units),
        "unit_ids": [unit.id for unit in units],
    }
    server.media_uploads.finish(record, receipt)
    return receipt


def handle_media_request(handler, server) -> bool:
    if handler.command not in {"POST", "PUT"}:
        return False
    parts = urlsplit(handler.path)
    if parts.path != PREFIX and not parts.path.startswith(PREFIX + "/"):
        return False
    request_id = uuid.uuid4().hex
    response_started = False
    try:
        if handler.uses_portal_session():
            # Browser sessions never reach the provider media protocol; the
            # Portal keeps its own upload surfaces.
            raise AuthenticationError("media routes require provider credentials")
        runtime = server.security_runtime
        if runtime is None:
            raise AuthenticationError("primary authentication unavailable")
        peer = handler.client_address[0] if handler.client_address else ""
        from jiuwen_memory.api import Surface

        with authenticated(
            runtime.authenticator,
            credentials_from_headers(handler.headers, peer_address=peer),
            audit=getattr(runtime, "audit", None) or server.audit,
            limiter=getattr(runtime, "rate_limiter", None),
            workload_guard=getattr(runtime, "workload_guard", None),
            surface=Surface.HTTP,
            request_id=request_id,
        ) as security:
            route = parts.path.removeprefix(PREFIX).strip("/").split("/")
            method = handler.command
            if method == "POST" and route == ["capabilities"]:
                body = _json_body(handler)
                if set(body) - {"scope"}:
                    raise ValidationError("media capabilities accepts only a scope")
                scope = _scope_dict(body["scope"]) if "scope" in body else None
                scope, _ = _authorize_media_scope(server, security, scope)
                result = _media_capabilities(server, scope)
            elif method == "POST" and route == ["uploads"]:
                result = _reserved_upload(server, security, _json_body(handler))
            elif method == "PUT" and len(route) == 2 and route[0] == "uploads":
                if parts.query:
                    query = parse_qs(parts.query, keep_blank_values=True)
                    if set(query) - {"project"} or any(
                        len(value) != 1 for value in query.values()
                    ):
                        raise ValidationError("unexpected media upload query")
                result = _receive_upload(server, security, route[1], handler)
            elif method == "POST" and route == ["add"]:
                result = _media_add(server, security, _json_body(handler))
            else:
                raise ValidationError("unsupported media operation")
        response_started = True
        handler.send(200, result, request_id=request_id)
    except _UploadExpiredError as error:
        handler.close_connection = True
        if response_started:
            return True
        _status, body, _retry = error_response(ValidationError(str(error)), str(error))
        body["request_id"] = request_id
        handler.send(410, body, request_id=request_id)
    except VideoResourceError as error:
        handler.close_connection = True
        if response_started:
            return True
        body = {"error": "VideoError", "message": str(error), "request_id": request_id}
        handler.send(error.status, body, request_id=request_id)
    except (BrokenPipeError, ConnectionResetError):
        handler.close_connection = True
    except Exception as error:
        handler.close_connection = True
        if response_started:
            return True
        status, body, _retry = error_response(error, safe_message(error))
        body["request_id"] = request_id
        handler.send(status, body, request_id=request_id)
    return True


def safe_message(error: BaseException) -> str:
    """Best-effort client-safe detail for the error envelope (never empty)."""
    text = str(error).strip()
    return text if text else type(error).__name__
