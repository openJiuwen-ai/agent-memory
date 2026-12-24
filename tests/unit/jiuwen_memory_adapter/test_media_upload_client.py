# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""HTTP client media upload protocol — capability parsing and trusted transfer.

Covers the client half of ``/v1/media``: capability response parsing (ok,
pre-protocol 404, denied, failed), the reserve → transfer → add request
sequence with digest headers, and the local media-root gate that decides
which ``file:///`` paths may ever leave the machine.
"""

from __future__ import annotations

import hashlib
import json
import time
from types import SimpleNamespace

import pytest

from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import (
    AgentMemoryMemoryProvider,
    _HttpClient,
)

pytestmark = pytest.mark.unit
_SCOPE = SimpleNamespace(org="acme", space="", user="alice", agent="", session="")


@pytest.fixture
def anyio_backend():
    """Use CI's AnyIO plugin with the asyncio backend, without pytest-asyncio."""
    return "asyncio"


def _client(**kwargs) -> _HttpClient:
    return _HttpClient("http://memory.test", identity_org="acme",
                       identity_user="alice", **kwargs)


def _seed_capabilities(client: _HttpClient, *, expired=False, **flags) -> None:
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    client._capabilities = {"image": True, "audio": True, "video": True, **flags}
    client._capabilities_at = 0 if expired else time.monotonic()


# ---- capability response parsing ---- #


@pytest.mark.parametrize("status,expected_error", [
    (404, "memory server predates the media upload protocol"),
    (401, "media capability discovery denied: HTTP 401"),
    (403, "media capability discovery denied: HTTP 403"),
    (500, "media capability discovery failed: HTTP 500"),
])
def test_capability_error_statuses_degrade_closed(status, expected_error):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    import httpx

    client = _client()
    response = httpx.Response(status, json={"error": "X"})
    assert client._parse_capability_response(response) is False
    assert client._capabilities_error == expected_error
    assert not any(client._capabilities.values())


def test_capability_response_maps_modalities_independently():
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    import httpx

    client = _client()
    response = httpx.Response(200, json={
        "protocol": 1,
        "media": {
            "image": {"available": True, "max_bytes": 20},
            "audio": {"available": False},
            "video": {"available": True, "max_bytes": 512},
        },
    })
    assert client._parse_capability_response(response) is True
    assert client._capabilities == {"image": True, "audio": False, "video": True}
    assert client._capabilities_error == ""


@pytest.mark.parametrize("payload,expected", [
    ({"media": None}, False),
    ({"protocol": 1}, False),
    # A valid envelope with a malformed entry closes just that modality.
    ({"protocol": 1, "media": {"image": "yes"}}, True),
    ({"protocol": 2, "media": {"image": {"available": True}}}, False),
    ({"media": {"image": {"available": True}}}, False),
    ({"protocol": True, "media": {"image": {"available": True}}}, False),
])
def test_capability_invalid_payloads_degrade_closed(payload, expected):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    import httpx

    client = _client()
    response = httpx.Response(200, json=payload)
    assert client._parse_capability_response(response) is expected
    if expected:
        assert not any(client._capabilities.values())
    else:
        assert client._capabilities_error == "invalid media capability response"


@pytest.mark.parametrize("status,payload", [(403, {}), (404, {}), (200, {"protocol": 2})])
def test_failed_refresh_clears_previously_enabled_modalities(status, payload):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    import httpx

    client = _client()
    _seed_capabilities(client)
    assert not client._parse_capability_response(httpx.Response(status, json=payload))
    assert client._capabilities == {"image": False, "audio": False, "video": False}


# ---- trusted local media path gate ---- #


def test_local_media_path_requires_file_scheme(tmp_path):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    client = _client(media_roots=[{
        "scope": {"org": "acme", "space": "", "user": "alice", "agent": "", "session": ""},
        "root": str(tmp_path),
    }])
    payload = client._scope_payload(_SCOPE)
    with pytest.raises(Exception):
        client._local_media_path("https://example.com/pic.png", payload, "image")


def test_local_media_path_rejects_unbound_scope(tmp_path):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    client = _client(media_roots=[{
        "scope": {"org": "acme", "space": "", "user": "bob", "agent": "", "session": ""},
        "root": str(tmp_path),
    }])
    payload = client._scope_payload(_SCOPE)
    target = tmp_path / "pic.png"
    target.write_bytes(b"data")
    with pytest.raises(Exception):
        client._local_media_path(target.as_uri(), payload, "image")


def test_local_media_path_accepts_bound_root(tmp_path):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    client = _client(media_roots=[{
        "scope": {"org": "acme", "space": "", "user": "alice", "agent": "", "session": ""},
        "root": str(tmp_path),
    }])
    payload = client._scope_payload(_SCOPE)
    target = tmp_path / "pic.png"
    target.write_bytes(b"data")
    resolved = client._local_media_path(target.as_uri(), payload, "image")
    assert resolved == target.resolve()


def test_local_media_path_empty_axes_are_wildcards(tmp_path):
    # The binding pins org/user only; the caller's agent/session stay free.
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    client = _client(media_roots=[{
        "scope": {"org": "acme", "space": "", "user": "alice", "agent": "", "session": ""},
        "root": str(tmp_path),
    }])
    payload = client._scope_payload(
        SimpleNamespace(org="acme", space="", user="alice", agent="swarm", session="s1"),
    )
    target = tmp_path / "pic.png"
    target.write_bytes(b"data")
    assert client._local_media_path(target.as_uri(), payload, "image") == target.resolve()


# ---- reserve → transfer → add over the wire ---- #


@pytest.mark.anyio
async def test_image_submit_uploads_bytes_and_waits_for_ids(tmp_path):
    import httpx

    image = tmp_path / "menu.jpg"
    image.write_bytes(b"jpeg-bytes")
    digest = hashlib.sha256(b"jpeg-bytes").hexdigest()
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v1/media/uploads" and request.method == "POST":
            body = json.loads(request.content)
            assert body["modality"] == "image"
            assert body["size"] == len(b"jpeg-bytes")
            assert body["filename"] == "menu.jpg"
            return httpx.Response(200, json={
                "upload_id": "a" * 32, "modality": "image", "expires_at": 1.0,
            })
        if request.url.path == f"/v1/media/uploads/{'a' * 32}" and request.method == "PUT":
            assert request.headers["content-type"] == "application/octet-stream"
            assert request.headers["x-upload-sha256"] == digest
            assert request.content == b"jpeg-bytes"
            return httpx.Response(200, json={
                "upload_id": "a" * 32, "state": "ready", "sha256": digest,
                "size": len(b"jpeg-bytes"),
            })
        if request.url.path == "/v1/media/add" and request.method == "POST":
            body = json.loads(request.content)
            assert body["upload_id"] == "a" * 32
            assert body["scope"]["org"] == "acme"
            assert body["scope"]["user"] == "alice"
            return httpx.Response(200, json={
                "success": True, "status": "succeeded", "written": 1,
                "unit_ids": ["image-unit-1"],
            })
        raise AssertionError(f"unexpected request {request.method} {request.url.path}")

    client = _client(media_roots=[{
        "scope": {"org": "acme", "space": "", "user": "alice", "agent": "", "session": ""},
        "root": str(tmp_path),
    }])
    _seed_capabilities(client)
    async with httpx.AsyncClient(
        base_url="http://memory.test", transport=httpx.MockTransport(respond),
    ) as http:
        client._http, client._is_initialized = http, True
        result = await client.submit_image(image.as_uri(), _SCOPE, project="demo")
    assert result == {
        "success": True, "status": "succeeded", "written": 1,
        "unit_ids": ["image-unit-1"],
    }
    assert [request.method for request in requests] == ["POST", "PUT", "POST"]
    reserve_body = json.loads(requests[0].content)
    assert reserve_body["project"] == "demo"


@pytest.mark.anyio
async def test_video_submit_streams_chunks(tmp_path):
    import httpx

    video = tmp_path / "clip.mp4"
    payload = b"v" * (1024 * 1024 + 17)
    video.write_bytes(payload)
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST" and request.url.path == "/v1/media/uploads":
            return httpx.Response(200, json={
                "upload_id": "b" * 32, "modality": "video",
                "video_resource_id": "r1", "expires_at": 1.0,
            })
        if request.method == "PUT":
            assert request.headers["content-type"] == "application/octet-stream"
            assert request.content == payload
            return httpx.Response(200, json={
                "upload_id": "b" * 32, "state": "ready",
                "sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload),
            })
        if request.method == "POST" and request.url.path == "/v1/media/add":
            return httpx.Response(200, json={
                "success": True, "status": "succeeded", "written": 2,
                "unit_ids": ["v1", "v2"],
            })
        raise AssertionError(f"unexpected request {request.method} {request.url.path}")

    client = _client(media_roots=[{
        "scope": {"org": "acme", "space": "", "user": "alice", "agent": "", "session": ""},
        "root": str(tmp_path),
    }])
    _seed_capabilities(client)
    async with httpx.AsyncClient(
        base_url="http://memory.test", transport=httpx.MockTransport(respond),
    ) as http:
        client._http, client._is_initialized = http, True
        result = await client.submit_video(video.as_uri(), _SCOPE, project="demo")
    assert result["success"] is True
    assert result["unit_ids"] == ["v1", "v2"]
    # No digest header for video: the server computes it after ffprobe.
    assert "x-upload-sha256" not in requests[1].headers
    # The video PUT must carry an explicit Content-Length: httpx switches to
    # Transfer-Encoding: chunked for generator content otherwise, which the
    # media protocol (single Content-Length, no chunked framing) rejects.
    assert requests[1].headers["content-length"] == str(len(payload))
    assert "transfer-encoding" not in requests[1].headers


@pytest.mark.anyio
async def test_submit_outside_media_roots_is_refused(tmp_path):
    import httpx

    outside = tmp_path / "outside" / "pic.png"
    outside.parent.mkdir()
    outside.write_bytes(b"secret")
    calls: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={})

    client = _client(media_roots=[{
        "scope": {"org": "acme", "space": "", "user": "alice", "agent": "", "session": ""},
        "root": str(tmp_path / "allowed"),
    }])
    (tmp_path / "allowed").mkdir()
    _seed_capabilities(client)
    async with httpx.AsyncClient(
        base_url="http://memory.test", transport=httpx.MockTransport(respond),
    ) as http:
        client._http, client._is_initialized = http, True
        result = await client.submit_image(outside.as_uri(), _SCOPE, project="demo")
    assert result["success"] is False
    assert "No authorized media root" in result["error"]
    assert calls == []


@pytest.mark.anyio
async def test_unavailable_modality_short_circuits(tmp_path):
    import httpx

    client = _client(media_roots=[{
        "scope": {"org": "acme", "space": "", "user": "alice", "agent": "", "session": ""},
        "root": str(tmp_path),
    }])
    _seed_capabilities(client, image=False)
    image = tmp_path / "pic.png"
    image.write_bytes(b"data")
    async with httpx.AsyncClient(
        base_url="http://memory.test",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
    ) as http:
        client._http, client._is_initialized = http, True
        result = await client.submit_image(image.as_uri(), _SCOPE, project="demo")
    assert result["success"] is False
    assert result["error_type"] == "UnsupportedCapabilityError"


@pytest.mark.anyio
async def test_add_failure_maps_server_error(tmp_path):
    import httpx

    image = tmp_path / "pic.png"
    image.write_bytes(b"data")

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/media/uploads":
            return httpx.Response(200, json={"upload_id": "c" * 32, "expires_at": 1.0})
        if request.method == "PUT":
            return httpx.Response(200, json={"upload_id": "c" * 32, "state": "ready"})
        return httpx.Response(409, json={
            "error": "WriteIncompleteError", "message": "incomplete",
            "unit_ids": ["u1"], "partial_write": True,
            "retry_requires_reconciliation": True,
        })

    client = _client(media_roots=[{
        "scope": {"org": "acme", "space": "", "user": "alice", "agent": "", "session": ""},
        "root": str(tmp_path),
    }])
    _seed_capabilities(client)
    async with httpx.AsyncClient(
        base_url="http://memory.test", transport=httpx.MockTransport(respond),
    ) as http:
        client._http, client._is_initialized = http, True
        result = await client.submit_image(image.as_uri(), _SCOPE, project="demo")
    assert result["success"] is False
    assert result["error_type"] == "WriteIncompleteError"
    assert result["unit_ids"] == ["u1"]
    assert result["partial_write"] is True
    assert result["retry_requires_reconciliation"] is True


@pytest.mark.anyio
@pytest.mark.parametrize("local", [False, True])
async def test_expired_discovery_does_not_block_async_submission(monkeypatch, local):
    import asyncio
    import threading

    from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import _LocalClient

    client = _LocalClient("review-test") if local else _client()
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    started = asyncio.Event()
    release = threading.Event()
    calls = []

    def probe():
        assert threading.get_ident() != loop_thread, "synchronous I/O ran on the event loop"
        calls.append("probe")
        loop.call_soon_threadsafe(started.set)
        assert release.wait(2), "independent async work did not advance"
        return {"image": True}

    if local:
        monkeypatch.setattr(client, "_discover_media_connection", probe)
        monkeypatch.setattr(_HttpClient, "_ensure_capabilities", lambda self: {"image": True})
    else:
        monkeypatch.setattr(client, "_ensure_capabilities", probe)

    async def uploaded(*args, **kwargs):
        calls.append("upload")
        return {"success": True}

    monkeypatch.setattr(client, "_submit_media_upload", uploaded)
    task = asyncio.create_task(client.submit_image("file:///test.png", _SCOPE, project=""))
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert not task.done(), "the blocking probe should still be waiting on a worker"
        # Running here while discovery is blocked proves the loop serves other work.
        calls.append("concurrent-work")
    finally:
        release.set()
    assert (await task)["success"] is True
    assert calls == ["probe", "concurrent-work", "upload"]


@pytest.mark.anyio
async def test_async_schema_capability_read_uses_cache_without_sync_probe(monkeypatch):
    client = _client()
    _seed_capabilities(client, expired=True)
    monkeypatch.setattr(client, "_ensure_capabilities",
                        lambda: pytest.fail("schema must not perform blocking discovery"))
    assert client.supports_image_ingest()


@pytest.mark.anyio
async def test_cold_async_schema_preserves_tools_until_awaited_discovery(monkeypatch):
    client = _client()
    monkeypatch.setattr(client, "_ensure_capabilities",
                        lambda: pytest.fail("cold schema must not block"))
    assert client.media_tool_schema_available("audio")
    assert client.media_tool_schema_available("image")
    assert client.supports_audio_ingest() is False
    _seed_capabilities(client, audio=False)
    assert client.media_tool_schema_available("audio") is False
    assert client.media_tool_schema_available("image") is True


@pytest.mark.parametrize("managed", [False, True])
def test_video_direct_add_does_not_authorize_upload(managed, monkeypatch):
    import httpx

    client = _HttpClient("http://memory.test", managed_http=managed)
    response = httpx.Response(200, json={
        "protocol": 1, "media": {"video": {"available": False, "direct_available": True}},
    })
    requests = []

    def discover(self, url, **kwargs):
        requests.append(url)
        return response

    monkeypatch.setattr(httpx.Client, "post", discover)
    assert client.supports_video_ingest() is managed
    assert requests == ["/v1/media/capabilities"]


@pytest.mark.anyio
@pytest.mark.parametrize("connection", ["local", "managed", "remote"])
async def test_async_media_tools_before_first_discovery(connection, monkeypatch):
    options = (
        {"connection": "local", "install_id": "test-swarm", "local_scene": True}
        if connection == "local"
        else {"base_url": "http://memory.test", "managed_http": connection == "managed"}
    )
    provider = AgentMemoryMemoryProvider(**options)

    def unexpected_probe(*args):
        pytest.fail("cold schema reads must not block the event loop")

    monkeypatch.setattr(_HttpClient, "_ensure_capabilities", unexpected_probe)
    names = {schema["name"] for schema in provider.get_tool_schemas()}
    assert {f"agent_memory_{kind}_submit" for kind in ("video", "image", "audio")} <= names
    result = json.loads(await provider.handle_tool_call(
        "agent_memory_video_submit", {"uri": "file:///untrusted.mp4"},
    ))
    assert not result["success"] and "not initialized" in result["error"]


@pytest.mark.parametrize("managed", [True, False])
def test_video_discovery_tracks_the_writing_scope(managed, monkeypatch):
    import httpx

    scopes = []

    def discover(self, url, **kwargs):
        scope = kwargs["json"]["scope"]
        scopes.append(scope)
        enabled = scope["agent"] == "bound"
        return httpx.Response(200, json={
            "protocol": 1, "media": {"video": {
                "available": enabled, "direct_available": enabled,
            }},
        })

    monkeypatch.setattr(httpx.Client, "post", discover)
    client = _client(managed_http=managed)
    for agent in ("bound", "other"):
        client.bind_media_scope(SimpleNamespace(
            org="caller", user="owner", space="project", agent=agent, session="turn",
        ))
        assert client.supports_video_ingest() is (agent == "bound")
    assert scopes == [
        {"org": "acme", "user": "alice", "space": "project", "agent": agent,
         "session": "turn" if managed else "owner"}
        for agent in ("bound", "other")
    ]


@pytest.mark.anyio
async def test_async_discovery_failure_disables_previously_available_media(monkeypatch):
    import httpx

    def respond(request):
        if request.url.path == "/healthz":
            return httpx.Response(200, json={})
        raise httpx.ConnectError("unavailable")

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(respond), **kwargs),
    )
    client = _client()
    _seed_capabilities(client)
    try:
        await client.initialize()
        for kind in ("image", "audio", "video"):
            assert not client.media_tool_schema_available(kind)
    finally:
        await client.close()
