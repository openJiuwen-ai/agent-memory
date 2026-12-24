"""Local installations use the authenticated upload protocol, not host paths."""

import asyncio
import json
from dataclasses import asdict
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import LocalTokenStore, Role, Scope, issue_token, token_digest
from jiuwen_memory.common.security.authentication.authentication_impl.local_token_authenticator import (  # noqa: E501
    LocalTokenAuthenticator,
)
from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import (
    AgentMemoryMemoryProvider,
    _LocalClient,
)
from jiuwen_memory_entry.core.profiles import OFFLINE, load_config
from jiuwen_memory_entry.http_server.__main__ import HttpServer
from jiuwen_memory_entry.local.home import MemoryHome
from jiuwen_memory_entry.local.service import LocalService, _LocalHttpServer
from tests.unit.jiuwen_memory_entry.test_media_ingest import (
    _enable_upload,
    _enable_video,
    _request,
    _start_http_thread,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def local_media(tmp_path, monkeypatch):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    home = MemoryHome(tmp_path / "home")
    install_dir = home.installs_dir / "swarm-media"
    install_dir.mkdir(parents=True)
    record = install_dir / "install.json"
    record.write_text(json.dumps({
        "host": "jiuwenswarm", "project": "installed", "state": "connected",
    }), encoding="utf-8")
    token = issue_token()
    (install_dir / "token").write_text(token, encoding="utf-8")
    home.data_dir.mkdir()
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    actor = Scope(org="local", user="installation-user")
    store.register("swarm-media", token_digest(token), actor, Role.USER)
    security = SimpleNamespace(authenticator=LocalTokenAuthenticator(store), audit=None,
                               rate_limiter=None, workload_guard=None)
    config = load_config([OFFLINE])
    base = HttpServer.build(config, security_runtime=security)
    service = LocalService(home)
    server = _LocalHttpServer(config, base._runtime, security, service=service,
                              portal_sessions=base.portal_sessions)
    service._server = server
    scope = asdict(Scope(org="local", space="installed", user=actor.user, agent="jiuwenswarm",
                         session="__default__"))
    calls = {kind: _enable_upload(server, monkeypatch, kind) for kind in ("image", "audio")}
    library = _enable_video(server, monkeypatch, scope)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.handler_cls())
    thread = _start_http_thread(httpd)
    monkeypatch.setattr("jiuwen_memory_entry.local.home.resolve_home", lambda: home)
    monkeypatch.setattr("jiuwen_memory_entry.local.discovery.ensure_service",
                        lambda _home: SimpleNamespace(port=httpd.server_port))
    try:
        yield SimpleNamespace(
            url=f"http://127.0.0.1:{httpd.server_port}", token=token, scope=scope,
            record=record, store=store, calls=calls, library=library,
        )
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()
        server.close(wait=True)
        base.portal_sessions.close()
        service._sync_tasks.close()
        store.close()


@pytest.mark.parametrize("modality,extension", [("image", "png"), ("audio", "wav"),
                                               ("video", "mp4")])
def test_local_schema_before_initialize_and_binary_add(local_media, tmp_path, modality, extension):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    media = tmp_path / "uploads"
    media.mkdir()
    source = media / f"attached.{extension}"
    source.write_bytes(b"bounded-host-attachment")
    provider = AgentMemoryMemoryProvider(
        connection="local", install_id="swarm-media", local_scene=True,
        media_roots=[{"scope": {"org": "local", "user": "developer"}, "root": str(media)}],
    )
    names = {schema["name"] for schema in provider.get_tool_schemas()}
    assert {f"agent_memory_{kind}_submit" for kind in ("video", "image", "audio")} <= names
    assert "agent_memory_continuity_task" in names
    client = provider._client
    assert isinstance(client, _LocalClient)
    assert client._capability_payload() == {"scope": local_media.scope}

    async def submit():
        # White-box fault injection and assertions of internal state.
        # pylint: disable=protected-access,huawei-protected-access
        await client.initialize()
        provider._initialized = True
        try:
            return json.loads(await provider.handle_tool_call(
                f"agent_memory_{modality}_submit", {"uri": source.as_uri()},
            ))
        finally:
            await client.close()

    result = asyncio.run(submit())
    assert result["success"] is True, result
    assert result["unit_ids"]
    if modality == "video":
        assert list(local_media.library.blobs.values()) == [source.read_bytes()]
        assert local_media.library.submit_calls[0][1] == local_media.scope
        assert local_media.library.archive_scopes == [local_media.scope]
        assert local_media.library.expiry_scopes == [local_media.scope]
    else:
        call, = local_media.calls[modality]
        assert call["scope"] == local_media.scope
        assert call["project"] == "installed"
        assert call["size"] == source.stat().st_size


@pytest.mark.parametrize("axis", ["org", "space", "user"])
def test_local_rejects_scope_override(local_media, axis):
    scope = {**local_media.scope, axis: "other"}
    status, _ = _request(local_media.url, "/v1/media/uploads", method="POST", payload={
        "modality": "image", "filename": "a.png", "size": 1, "scope": scope,
    }, headers={"Authorization": f"Bearer {local_media.token}"})
    assert status == 403


def test_local_scene_scope_change_refreshes_media_capabilities(local_media):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    provider = AgentMemoryMemoryProvider(connection="local", install_id="swarm-media")
    assert "agent_memory_video_submit" in {s["name"] for s in provider.get_tool_schemas()}
    provider._session_id = "unbound-session"
    names = {s["name"] for s in provider.get_tool_schemas()}
    assert "agent_memory_video_submit" not in names
    assert {"agent_memory_audio_submit", "agent_memory_image_submit"} <= names


@pytest.mark.parametrize("axis,expected_status", [("agent", 401), ("session", 403)])
def test_local_cannot_change_installation_fixed_axes(local_media, axis, expected_status):
    actor = Scope(org="local", user=local_media.scope["user"], **{axis: "fixed"})
    local_media.store.register(
        "swarm-media", token_digest(local_media.token), actor, Role.USER, allow_scope=True,
    )
    status, _ = _request(local_media.url, "/v1/media/uploads", method="POST", payload={
        "modality": "image", "filename": "a.png", "size": 1,
        "scope": {**local_media.scope, axis: "other"},
    }, headers={"Authorization": f"Bearer {local_media.token}"})
    # Composite user+agent actors fail global authentication first; migrated
    # session-scoped user actors reach the installation's scope check.
    assert status == expected_status


@pytest.mark.parametrize("change", ["disconnect", "project", "host", "revoke"])
@pytest.mark.parametrize("stage", ["transfer", "add"])
def test_local_rechecks_installation_at_each_stage(local_media, change, stage):
    headers = {"Authorization": f"Bearer {local_media.token}"}
    status, reserved = _request(local_media.url, "/v1/media/uploads", method="POST", payload={
        "modality": "image", "filename": "a.png", "size": 1,
        "scope": local_media.scope, "project": "installed",
    }, headers=headers)
    assert status == 200, reserved
    upload = f"/v1/media/uploads/{reserved['upload_id']}"
    if stage == "add":
        assert _request(local_media.url, upload, method="PUT", raw=b"x", headers=headers)[0] == 200
    record = json.loads(local_media.record.read_text(encoding="utf-8"))
    if change == "revoke":
        local_media.store.revoke("swarm-media")
    else:
        key, value = {"disconnect": ("state", "disconnected"),
                      "project": ("project", "other"), "host": ("host", "codex")}[change]
        local_media.record.write_text(json.dumps({**record, key: value}), encoding="utf-8")
    if stage == "add":
        status, _ = _request(local_media.url, "/v1/media/add", method="POST",
                             payload={"upload_id": reserved["upload_id"]}, headers=headers)
    else:
        status, _ = _request(local_media.url, upload, method="PUT", raw=b"x", headers=headers)
    assert status == (401 if change == "revoke" else 403)
    assert not local_media.calls["image"]


def test_local_root_binding_cannot_be_used_before_discovery_or_for_other_identity(tmp_path):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    source = tmp_path / "a.png"
    source.write_bytes(b"x")
    client = _LocalClient("swarm-media", media_roots=[{"scope": {}, "root": str(tmp_path)}])
    assert not list(client._authorized_media_roots({}))
    client._actor = asdict(Scope(org="local", user="installed-user"))
    client._project = "installed"
    scope = client._capability_payload()["scope"]
    assert client._local_media_path(source.as_uri(), scope, "image") == source.resolve()
    assert not list(client._authorized_media_roots({**scope, "user": "other"}))
    outside = tmp_path.parent / "outside.png"
    outside.write_bytes(b"x")
    from jiuwen_memory.api import PermissionDeniedError

    with pytest.raises(PermissionDeniedError):
        client._local_media_path(outside.as_uri(), scope, "image")
