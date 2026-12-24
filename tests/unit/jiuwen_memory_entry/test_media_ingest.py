# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Provider media upload protocol — /v1/media routes.

The routes are exercised over a real in-process ``HttpServer`` (offline
profile) with the ``MemoryAPI`` media methods and the video library as
deterministic test doubles; the protocol under test is the HTTP boundary:
authentication, browser-session rejection, capability reporting, the
reserve → transfer → add reference lifecycle, and the failure contracts
(expiry, cross-identity claims, digest/size mismatch, idempotent replay).
"""

from __future__ import annotations

import hashlib
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from jiuwen_memory.api import Scope
from jiuwen_memory.common.errors import AuthenticationError
from jiuwen_memory.common.security.authentication.base import Authenticator
from jiuwen_memory.common.security.types import AuthContext, Role
from jiuwen_memory_entry.core.profiles import OFFLINE, load_config
from jiuwen_memory_entry.http_server.__main__ import HttpServer
from jiuwen_memory_entry.http_server.media_ingest import PREFIX
from jiuwen_memory_entry.portal.sessions import BROWSER_HEADER

pytestmark = pytest.mark.unit
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_ALICE = Scope(org="acme", user="alice")
_BOB = Scope(org="acme", user="bob")
_ACTOR_SCOPE = {"org": "acme", "space": "", "user": "alice", "agent": "swarm", "session": "s1"}


class _Authenticator(Authenticator):
    def __init__(self, actor: Scope) -> None:
        self.actor = actor

    def authenticate(self, credentials) -> AuthContext:
        key = credentials.api_key
        if key == "alice-key":
            return AuthContext(actor=_ALICE, role=Role.USER, auth_method="test")
        if key == "bob-key":
            return AuthContext(actor=_BOB, role=Role.USER, auth_method="test")
        raise AuthenticationError("authentication failed")

    @staticmethod
    def mode() -> str:
        return "test"

    @staticmethod
    def health() -> None:
        return None


class _StubLibrary:
    """Deterministic video library double bound to one scope key."""

    def __init__(self, bound_scope: dict[str, str]) -> None:
        self.bindings = {_scope_key(bound_scope)}
        self.created: dict[str, dict[str, Any]] = {}
        self.blobs: dict[str, bytes] = {}
        self.submitted: list[str] = []
        self.archive_scopes = []
        self.expiry_scopes = []
        self.create_calls: list[dict[str, Any]] = []
        self.upload_calls: list[dict[str, Any]] = []
        self.submit_calls: list[tuple[str, dict[str, str]]] = []

    @staticmethod
    def capabilities(_api) -> dict[str, Any]:
        return {
            "available": True,
            "upload_enabled": True,
            "parse_enabled": True,
            "missing": [],
            "max_bytes": 1024 * 1024,
            "max_duration": 600,
            "extensions": [".mp4", ".webm"],
        }

    def create(self, dto, scope, api, security) -> dict[str, Any]:
        api.check_write(scope, security)
        self.create_calls.append({"dto": dict(dto), "scope": _scope_of(scope)})
        resource_id = uuid4().hex
        self.created[resource_id] = dict(dto)
        return {"id": resource_id, "name": dto["name"], "size": dto["size"]}

    def upload(self, resource_id, scope, api, security, rfile, length, _settimeout):
        api.check_write(scope, security)
        data = rfile.read(length)
        self.upload_calls.append({"id": resource_id, "size": length})
        self.blobs[resource_id] = data
        return {
            "id": resource_id,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": length,
        }

    def kick_native(self, scope, api, security):
        api.check_write(scope, security)
        self.archive_scopes.append(_scope_of(scope))

    def schedule_expiry(self, scope, api, security):
        api.check_write(scope, security)
        self.expiry_scopes.append(_scope_of(scope))

    def submit(self, resource_id, scope, api, security) -> dict[str, Any]:
        api.check_write(scope, security)
        self.submit_calls.append((resource_id, _scope_of(scope)))
        self.submitted.append(resource_id)
        return {"status": "succeeded", "written": 2, "unit_ids": ["video-unit-1", "video-unit-2"]}

    @staticmethod
    def close() -> None:
        return None


def _scope_of(scope) -> dict[str, str]:
    return {axis: getattr(scope, axis) for axis in ("org", "space", "user", "agent", "session")}


def _scope_key(scope_dict: dict[str, str]) -> str:
    return json.dumps(scope_dict, sort_keys=True, separators=(",", ":"))


def _start_http_thread(httpd: ThreadingHTTPServer) -> threading.Thread:
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True,
    )
    thread.start()
    return thread


@pytest.fixture(name="media_server")
def media_server_fixture(monkeypatch):
    runtime = SimpleNamespace(authenticator=_Authenticator(_ALICE), rate_limiter=None,
                              workload_guard=None, audit=None)
    server = HttpServer.build(load_config([OFFLINE]), security_runtime=runtime)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler_cls())
    thread = _start_http_thread(httpd)
    try:
        yield f"http://127.0.0.1:{httpd.server_port}", server, monkeypatch
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
        server.close(wait=True)


def _enable_upload(server, monkeypatch, kind, units=None):
    if units is None:
        units = (f"{kind}-unit-1",)
    calls: list[dict[str, Any]] = []

    def add_upload(data, scope, *, security, upload_id, project=""):
        server.api.check_write(scope, security, system_metadata={"project": project})
        calls.append({
            "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "scope": _scope_of(scope), "upload_id": upload_id, "project": project,
            "actor": (security.auth.actor.org, security.auth.actor.user),
        })
        return [SimpleNamespace(id=unit) for unit in units]

    service = getattr(server.api.media_resources, kind)
    monkeypatch.setattr(service, "supports_ingest", lambda: True)
    monkeypatch.setattr(service, "upload", add_upload)
    return calls


def _enable_video(server, monkeypatch, bound_scope=None):
    library = _StubLibrary(_ACTOR_SCOPE if bound_scope is None else bound_scope)
    monkeypatch.setattr(server, "video_library", library)
    monkeypatch.setattr(server.api.media_resources.video, "supports_ingest", lambda: True)
    return library


def _request(base: str, path: str, *, method: str, payload: Any = None,
             headers: dict[str, str] | None = None, raw: bytes | None = None):
    body = raw
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(base + path, data=body, method=method)
    request.add_header("Content-Type",
                       "application/octet-stream" if raw is not None else "application/json")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with _NO_PROXY_OPENER.open(request, timeout=5) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


def _auth(actor: str = "alice") -> dict[str, str]:
    return {"Authorization": f"Bearer {actor}-key"}


# ---- capabilities ---- #


def test_media_capabilities_require_authentication(media_server):
    base, _server, _monkeypatch = media_server
    status, body = _request(base, f"{PREFIX}/capabilities", method="POST", payload={})
    assert status == 401
    assert body["error"] == "AuthenticationError"


def test_media_capabilities_reject_browser_sessions(media_server):
    base, _server, _monkeypatch = media_server
    status, body = _request(
        base, f"{PREFIX}/capabilities", method="POST", payload={},
        headers={**_auth(), BROWSER_HEADER: "1"},
    )
    assert status == 401
    assert body["error"] == "AuthenticationError"


def test_media_capabilities_report_per_modality(media_server):
    base, server, monkeypatch = media_server
    _enable_upload(server, monkeypatch, "image")
    # Audio and video stay unavailable on the offline profile.
    status, body = _request(
        base, f"{PREFIX}/capabilities", method="POST", payload={}, headers=_auth(),
    )
    assert status == 200
    assert body["protocol"] == 1
    assert body["media"]["image"]["available"] is True
    assert body["media"]["image"]["max_bytes"] > 0
    assert body["media"]["audio"]["available"] is False
    assert body["media"]["video"]["available"] is False


def test_media_capabilities_scope_must_match_actor(media_server):
    base, _server, _monkeypatch = media_server
    scope = dict(_ACTOR_SCOPE, user="bob")
    status, body = _request(
        base, f"{PREFIX}/capabilities", method="POST",
        payload={"scope": scope}, headers=_auth(),
    )
    assert status == 403
    assert body["error"] == "PermissionDeniedError"


def test_media_capabilities_video_requires_bound_scope(media_server):
    base, server, monkeypatch = media_server
    library = _enable_video(server, monkeypatch, bound_scope=dict(_ACTOR_SCOPE, session="other"))
    status, body = _request(
        base, f"{PREFIX}/capabilities", method="POST",
        payload={"scope": _ACTOR_SCOPE}, headers=_auth(),
    )
    assert status == 200
    # The library exists and supports ingest, but the caller's scope is not bound.
    assert body["media"]["video"]["available"] is False
    assert body["media"]["video"]["direct_available"] is True
    assert library.create_calls == []


# ---- reserve → transfer → add lifecycle ---- #


def test_image_upload_round_trip(media_server):
    base, server, monkeypatch = media_server
    calls = _enable_upload(server, monkeypatch, "image")
    data = b"fake-image-bytes"
    status, reserved = _request(
        base, f"{PREFIX}/uploads", method="POST",
        payload={
            "modality": "image", "filename": "photo.png", "size": len(data),
            "scope": _ACTOR_SCOPE, "project": "demo",
        },
        headers=_auth(),
    )
    assert status == 200
    assert reserved["modality"] == "image"
    upload_id = reserved["upload_id"]
    assert upload_id

    status, received = _request(
        base, f"{PREFIX}/uploads/{upload_id}", method="PUT", raw=data,
        headers={**_auth(), "X-Upload-Sha256": hashlib.sha256(data).hexdigest()},
    )
    assert status == 200
    assert received["state"] == "ready"
    assert received["sha256"] == hashlib.sha256(data).hexdigest()

    status, receipt = _request(
        base, f"{PREFIX}/add", method="POST",
        payload={"upload_id": upload_id, "scope": _ACTOR_SCOPE, "project": "demo"},
        headers=_auth(),
    )
    assert status == 200
    assert receipt["success"] is True
    assert receipt["status"] == "succeeded"
    assert receipt["unit_ids"] == ["image-unit-1"]
    assert receipt["written"] == 1
    assert calls == [{
        "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
        "scope": _ACTOR_SCOPE, "upload_id": upload_id, "project": "demo",
        "actor": ("acme", "alice"),
    }]


def test_audio_upload_round_trip(media_server):
    base, server, monkeypatch = media_server
    calls = _enable_upload(server, monkeypatch, "audio", units=("audio-unit-1", "audio-unit-2"))
    data = b"fake-audio-bytes"
    status, reserved = _request(
        base, f"{PREFIX}/uploads", method="POST",
        payload={
            "modality": "audio", "filename": "note.wav", "size": len(data),
            "scope": _ACTOR_SCOPE,
        },
        headers=_auth(),
    )
    assert status == 200
    upload_id = reserved["upload_id"]

    status, received = _request(
        base, f"{PREFIX}/uploads/{upload_id}", method="PUT", raw=data, headers=_auth(),
    )
    assert status == 200
    assert received["state"] == "ready"

    status, receipt = _request(
        base, f"{PREFIX}/add", method="POST", payload={"upload_id": upload_id},
        headers=_auth(),
    )
    assert status == 200
    assert receipt["unit_ids"] == ["audio-unit-1", "audio-unit-2"]
    assert calls and calls[0]["project"] == ""


@pytest.mark.parametrize("archive_failure", [False, True])
def test_video_upload_round_trip(media_server, archive_failure):
    base, server, monkeypatch = media_server
    library = _enable_video(server, monkeypatch)
    if archive_failure:
        def unavailable(scope, api, security):
            library.archive_scopes.append(_scope_of(scope))
            raise RuntimeError("archive worker unavailable")

        monkeypatch.setattr(library, "kick_native", unavailable)

    data = b"fake-video-bytes"
    status, reserved = _request(
        base, f"{PREFIX}/uploads", method="POST",
        payload={
            "modality": "video", "filename": "clip.mp4", "size": len(data),
            "scope": _ACTOR_SCOPE, "project": "demo",
        },
        headers=_auth(),
    )
    assert status == 200
    assert reserved["video_resource_id"]
    upload_id = reserved["upload_id"]

    status, received = _request(
        base, f"{PREFIX}/uploads/{upload_id}", method="PUT", raw=data, headers=_auth(),
    )
    assert status == 200
    assert received["state"] == "ready"
    assert received["sha256"] == hashlib.sha256(data).hexdigest()
    assert library.blobs[reserved["video_resource_id"]] == data

    status, receipt = _request(
        base, f"{PREFIX}/add", method="POST",
        payload={"upload_id": upload_id, "scope": _ACTOR_SCOPE, "project": "demo"},
        headers=_auth(),
    )
    assert status == 200
    assert receipt["unit_ids"] == ["video-unit-1", "video-unit-2"]
    assert receipt["written"] == 2
    status, repeated = _request(
        base, f"{PREFIX}/add", method="POST",
        payload={"upload_id": upload_id}, headers=_auth(),
    )
    assert status == 200 and repeated == receipt
    assert library.submit_calls == [(reserved["video_resource_id"], _ACTOR_SCOPE)]
    assert library.archive_scopes == [_ACTOR_SCOPE]
    assert library.expiry_scopes == ([] if archive_failure else [_ACTOR_SCOPE])


def test_duplicate_add_replays_receipt_without_second_write(media_server):
    base, server, monkeypatch = media_server
    calls = _enable_upload(server, monkeypatch, "image")
    data = b"once-only"
    _, reserved = _request(
        base, f"{PREFIX}/uploads", method="POST",
        payload={"modality": "image", "filename": "a.png", "size": len(data),
                 "scope": _ACTOR_SCOPE},
        headers=_auth(),
    )
    upload_id = reserved["upload_id"]
    _request(base, f"{PREFIX}/uploads/{upload_id}", method="PUT", raw=data, headers=_auth())

    first = _request(
        base, f"{PREFIX}/add", method="POST", payload={"upload_id": upload_id},
        headers=_auth(),
    )
    second = _request(
        base, f"{PREFIX}/add", method="POST", payload={"upload_id": upload_id},
        headers=_auth(),
    )
    assert first[0] == 200 and second[0] == 200
    assert first[1] == second[1]
    assert len(calls) == 1


@pytest.mark.parametrize("completed", [False, True])
@pytest.mark.parametrize("override", [{"project": "other"},
                                     {"scope": {**_ACTOR_SCOPE, "agent": "other"}}])
def test_media_add_cannot_change_reserved_destination(media_server, completed, override):
    base, server, monkeypatch = media_server
    calls = _enable_upload(server, monkeypatch, "image")
    _, reserved = _request(base, f"{PREFIX}/uploads", method="POST", payload={
        "modality": "image", "filename": "a.png", "size": 1,
        "scope": _ACTOR_SCOPE, "project": "original",
    }, headers=_auth())
    upload_id = reserved["upload_id"]
    assert _request(base, f"{PREFIX}/uploads/{upload_id}", method="PUT", raw=b"x",
                    headers=_auth())[0] == 200
    if completed:
        assert _request(base, f"{PREFIX}/add", method="POST", payload={"upload_id": upload_id},
                        headers=_auth())[0] == 200
    status, _ = _request(base, f"{PREFIX}/add", method="POST",
                         payload={"upload_id": upload_id, **override}, headers=_auth())
    assert status == 403
    assert len(calls) == int(completed)


# ---- reference safety ---- #


def test_upload_reference_is_not_a_credential(media_server):
    base, server, monkeypatch = media_server
    _enable_upload(server, monkeypatch, "image")
    data = b"stolen-bytes"
    _, reserved = _request(
        base, f"{PREFIX}/uploads", method="POST",
        payload={"modality": "image", "filename": "a.png", "size": len(data),
                 "scope": _ACTOR_SCOPE},
        headers=_auth(),
    )
    upload_id = reserved["upload_id"]
    # Another authenticated identity presents the same reference.
    status, body = _request(
        base, f"{PREFIX}/uploads/{upload_id}", method="PUT", raw=data, headers=_auth("bob"),
    )
    assert status == 403
    assert body["error"] == "PermissionDeniedError"
    status, body = _request(
        base, f"{PREFIX}/add", method="POST", payload={"upload_id": upload_id},
        headers=_auth("bob"),
    )
    assert status == 403


def test_expired_upload_reference_returns_410(media_server):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    base, server, monkeypatch = media_server
    _enable_upload(server, monkeypatch, "image")
    data = b"late-bytes"
    _, reserved = _request(
        base, f"{PREFIX}/uploads", method="POST",
        payload={"modality": "image", "filename": "a.png", "size": len(data),
                 "scope": _ACTOR_SCOPE},
        headers=_auth(),
    )
    upload_id = reserved["upload_id"]
    record = server.media_uploads._items[upload_id]
    record.expires_at = record.created_at - 1.0
    status, body = _request(
        base, f"{PREFIX}/uploads/{upload_id}", method="PUT", raw=data, headers=_auth(),
    )
    assert status == 410
    status, body = _request(
        base, f"{PREFIX}/add", method="POST", payload={"upload_id": upload_id},
        headers=_auth(),
    )
    assert status == 410


def test_media_add_scope_must_match_reservation(media_server):
    base, server, monkeypatch = media_server
    _enable_upload(server, monkeypatch, "image")
    data = b"moved-bytes"
    _, reserved = _request(
        base, f"{PREFIX}/uploads", method="POST",
        payload={"modality": "image", "filename": "a.png", "size": len(data),
                 "scope": _ACTOR_SCOPE},
        headers=_auth(),
    )
    upload_id = reserved["upload_id"]
    _request(base, f"{PREFIX}/uploads/{upload_id}", method="PUT", raw=data, headers=_auth())
    status, body = _request(
        base, f"{PREFIX}/add", method="POST",
        payload={"upload_id": upload_id, "scope": dict(_ACTOR_SCOPE, agent="other")},
        headers=_auth(),
    )
    assert status == 403


# ---- transfer validation ---- #


def test_transfer_rejects_length_mismatch(media_server):
    base, server, monkeypatch = media_server
    _enable_upload(server, monkeypatch, "image")
    _, reserved = _request(
        base, f"{PREFIX}/uploads", method="POST",
        payload={"modality": "image", "filename": "a.png", "size": 16,
                 "scope": _ACTOR_SCOPE},
        headers=_auth(),
    )
    upload_id = reserved["upload_id"]
    status, body = _request(
        base, f"{PREFIX}/uploads/{upload_id}", method="PUT", raw=b"x" * 8, headers=_auth(),
    )
    assert status == 400
    assert body["error"] == "ValidationError"


def test_transfer_rejects_digest_mismatch(media_server):
    base, server, monkeypatch = media_server
    _enable_upload(server, monkeypatch, "image")
    data = b"digest-bytes"
    _, reserved = _request(
        base, f"{PREFIX}/uploads", method="POST",
        payload={"modality": "image", "filename": "a.png", "size": len(data),
                 "scope": _ACTOR_SCOPE},
        headers=_auth(),
    )
    upload_id = reserved["upload_id"]
    status, body = _request(
        base, f"{PREFIX}/uploads/{upload_id}", method="PUT", raw=data,
        headers={**_auth(), "X-Upload-Sha256": "0" * 64},
    )
    assert status == 400
    assert body["error"] == "ValidationError"


def test_transfer_rejects_json_content_type(media_server):
    base, server, monkeypatch = media_server
    _enable_upload(server, monkeypatch, "image")
    data = b"json-bytes"
    _, reserved = _request(
        base, f"{PREFIX}/uploads", method="POST",
        payload={"modality": "image", "filename": "a.png", "size": len(data),
                 "scope": _ACTOR_SCOPE},
        headers=_auth(),
    )
    upload_id = reserved["upload_id"]
    request = urllib.request.Request(
        base + f"{PREFIX}/uploads/{upload_id}", data=json.dumps({}).encode(), method="PUT",
    )
    request.add_header("Content-Type", "application/json")
    request.add_header("Authorization", "Bearer alice-key")
    try:
        with _NO_PROXY_OPENER.open(request, timeout=5) as response:
            status, _body = response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        status, _body = error.code, json.loads(error.read() or b"{}")
    assert status == 400


def test_transfer_is_single_shot(media_server):
    base, server, monkeypatch = media_server
    _enable_upload(server, monkeypatch, "image")
    data = b"single-shot"
    _, reserved = _request(
        base, f"{PREFIX}/uploads", method="POST",
        payload={"modality": "image", "filename": "a.png", "size": len(data),
                 "scope": _ACTOR_SCOPE},
        headers=_auth(),
    )
    upload_id = reserved["upload_id"]
    status, _body = _request(
        base, f"{PREFIX}/uploads/{upload_id}", method="PUT", raw=data, headers=_auth(),
    )
    assert status == 200
    status, body = _request(
        base, f"{PREFIX}/uploads/{upload_id}", method="PUT", raw=data, headers=_auth(),
    )
    assert status == 400


# ---- reservation validation ---- #


def test_reservation_rejects_unavailable_modality(media_server):
    base, _server, _monkeypatch = media_server
    status, body = _request(
        base, f"{PREFIX}/uploads", method="POST",
        payload={"modality": "image", "filename": "a.png", "size": 10,
                 "scope": _ACTOR_SCOPE},
        headers=_auth(),
    )
    # Offline profile: the image pipeline is not assembled, so the modality
    # reports unavailable at reservation time instead of failing mid-transfer.
    assert status in (400, 409, 501)


def test_reservation_rejects_unknown_modality(media_server):
    base, _server, _monkeypatch = media_server
    status, body = _request(
        base, f"{PREFIX}/uploads", method="POST",
        payload={"modality": "document", "filename": "a.txt", "size": 10,
                 "scope": _ACTOR_SCOPE},
        headers=_auth(),
    )
    assert status == 400


def test_reservation_scope_must_match_actor(media_server):
    base, server, monkeypatch = media_server
    _enable_upload(server, monkeypatch, "image")
    status, body = _request(
        base, f"{PREFIX}/uploads", method="POST",
        payload={"modality": "image", "filename": "a.png", "size": 10,
                 "scope": dict(_ACTOR_SCOPE, org="other")},
        headers=_auth(),
    )
    assert status == 403


def test_reservation_rejects_oversize_declaration(media_server):
    base, server, monkeypatch = media_server
    _enable_upload(server, monkeypatch, "image")
    status, body = _request(
        base, f"{PREFIX}/uploads", method="POST",
        payload={"modality": "image", "filename": "a.png", "size": 10 ** 9,
                 "scope": _ACTOR_SCOPE},
        headers=_auth(),
    )
    assert status == 400


def test_unknown_media_reference_is_rejected(media_server):
    base, _server, _monkeypatch = media_server
    status, body = _request(
        base, f"{PREFIX}/uploads/deadbeef", method="PUT", raw=b"x", headers=_auth(),
    )
    assert status == 410
    status, body = _request(
        base, f"{PREFIX}/add", method="POST", payload={"upload_id": "deadbeef"},
        headers=_auth(),
    )
    assert status == 410


def test_media_routes_reject_get(media_server):
    base, _server, _monkeypatch = media_server
    request = urllib.request.Request(base + f"{PREFIX}/capabilities", method="GET")
    request.add_header("Authorization", "Bearer alice-key")
    try:
        with _NO_PROXY_OPENER.open(request, timeout=5) as response:
            status = response.status
    except urllib.error.HTTPError as error:
        status = error.code
    # The media handler only claims POST/PUT; other methods fall through to the
    # server's method routing (405 for unknown routes, never a media response).
    assert status in (404, 405)


def test_concurrent_add_cannot_start_a_second_pipeline(media_server):
    from concurrent.futures import ThreadPoolExecutor

    base, server, monkeypatch = media_server
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def add_image(data, scope, **kwargs):
        calls.append(data)
        entered.set()
        assert release.wait(3), "test did not release the active add"
        return [SimpleNamespace(id="one")]

    monkeypatch.setattr(server.api.media_resources.image, "supports_ingest", lambda: True)
    monkeypatch.setattr(server.api.media_resources.image, "upload", add_image)
    _, reserved = _request(base, f"{PREFIX}/uploads", method="POST", payload={
        "modality": "image", "filename": "a.png", "size": 1, "scope": _ACTOR_SCOPE,
    }, headers=_auth())
    upload_id = reserved["upload_id"]
    assert _request(base, f"{PREFIX}/uploads/{upload_id}", method="PUT", raw=b"x",
                    headers=_auth())[0] == 200

    def add():
        return _request(base, f"{PREFIX}/add", method="POST", payload={"upload_id": upload_id},
                        headers=_auth())

    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(add)
        try:
            assert entered.wait(3), "first add never reached the pipeline"
            status, body = add()
            assert status == 400
            assert "already in progress" in body["message"]
            assert len(calls) == 1
        finally:
            release.set()
        assert first.result(timeout=3)[0] == 200
    assert add()[0] == 200
    assert calls == [b"x"]
