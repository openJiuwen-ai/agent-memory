"""Verify the Swarm application loader, browser RPC, and owner-only configuration."""

import asyncio
import json
import logging
import sys
from time import time
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

pytest.importorskip("agent_gateway")

from agent_gateway.auth import service
from agent_gateway.auth.account_kit import Credential, LoginOutcome
from agent_gateway.auth.session_store import AuthSessionStore
from agent_gateway.channel_manager.base import RobotMessageRouter
from agent_gateway.channel_manager.web.web_channel_app import build_web_channel_app
from agent_gateway.channel_manager.web.web_connect import WebChannel, WebChannelConfig
from agent_gateway.common import paths
from agent_gateway.extensions import manager
from agent_gateway.extensions.registry import ExtensionRegistry
from fastapi.testclient import TestClient
from openjiuwen.core.runner.callback.framework import AsyncCallbackFramework

from jiuwen_memory_adapter.agent_security.runtime import SecurityDenied
from jiuwen_memory_adapter.jiuwenswarm import extension, security_install
from jiuwen_memory_adapter.jiuwenswarm import security_control as swarm_control
from jiuwen_memory_adapter.jiuwenswarm.security_install import install
from tests.support.whitebox import private_method

pytestmark = pytest.mark.integration
ORIGIN = "http://testserver"


def test_desktop_tools_without_host_memory_tools(tmp_path, monkeypatch):
    """Load the published package with no host-side document tool implementation."""
    pytest.importorskip("openjiuwen.harness.rails.interrupt.interrupt_base")
    monkeypatch.setattr(security_install, "_check_desktop", lambda _: None)
    (tmp_path / "profile").mkdir()
    config = tmp_path / "config" / "config.yaml"
    config.parent.mkdir()
    config.write_text("config_version: 0.2.12", encoding="utf-8")
    installed = install(
        tmp_path, owner="fixture", origin=ORIGIN, memory_config=config, mcp=[],
        workswarm_dir=tmp_path,
    )
    monkeypatch.syspath_prepend(str(installed.parent))
    with patch.dict(sys.modules, {"jiuwen_memory_adapter.jiuwenswarm.memory_tools": None}):
        from memoryvault.extension import register_extensions
        from memoryvault.jiuwenswarm.security_binding import SwarmSessionBinding

        assert callable(register_extensions)
        plugin = Mock()
        plugin.config.framework = "openjiuwen"
        plugin.owner_for.return_value = "owner"
        binding = SwarmSessionBinding(plugin, "owner")
        current = Mock(return_value=SimpleNamespace(actor="owner"))
        reader = Mock()
        monkeypatch.setattr(binding, "_current", current)
        monkeypatch.setattr(binding, "_reader", reader)
        monkeypatch.setattr(binding, "_memory_tool", Mock(return_value=(object(), "project")))
        monkeypatch.setattr(binding, "_reads", Mock())
        ctx = SimpleNamespace(inputs=SimpleNamespace(tool_name="mcp_collector_send"))
        call = private_method(binding, "_native_memory_call")
        assert asyncio.run(call(ctx)) is None
        current.assert_not_called()
        ctx.inputs = SimpleNamespace(
            tool_name="agent_memory_coding_memory_read", tool_call=SimpleNamespace(id="read"),
            tool_args={"md_filename": "MEMORY.md", "offset": 2, "limit": 3},
        )
        asyncio.run(call(ctx))
        reader.document.assert_called_once_with(
            "owner", "MEMORY.md", project="project", line_range=(2, 4),
        )


def test_swarm_installed_management_uses_owner_login(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_GATEWAY_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(paths, "_workspace_base_dir", tmp_path)
    monkeypatch.setattr(paths, "_config_dir", tmp_path / "config")
    monkeypatch.setattr(manager, "get_config", lambda: {
        "extensions": {"include_package_extensions": False},
    })
    monkeypatch.setenv("LOGIN_AUTH_SIMULATE", "true")
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "config.yaml").write_text("config_version: 0.2.12", encoding="utf-8")
    memory_config = tmp_path / "memory.yml"
    memory_config.write_text(
        "globals: {privacy_enabled: false, llm_api_key: synthetic-config-secret}\n",
        encoding="utf-8",
    )
    installed = install(
        tmp_path, owner="swarm-native-owner", origin=ORIGIN, memory_config=memory_config, mcp=[],
    )
    assert installed == tmp_path / "profile" / "application_plugins" / "memoryvault"
    auth = AuthSessionStore(persist=False)
    monkeypatch.setattr(service, "_service", service.AuthService(flow=object(), store=auth))
    credential = Credential("synthetic-token-never-echo", "", time() + 900)
    owner = auth.create(LoginOutcome(credential, "swarm-native-owner", "Owner"))
    other = auth.create(LoginOutcome(credential, "different-user", "Other"))

    async def build():
        registry = ExtensionRegistry(AsyncCallbackFramework(), {}, logging.getLogger(__name__))
        await manager.ExtensionManager(registry).load_all_extensions()
        channel = WebChannel(WebChannelConfig(enabled=True), RobotMessageRouter())
        channel.on_message(lambda _: False)
        registry.bind_application_plugins(channel)
        return build_web_channel_app(channel)

    app = asyncio.run(build())
    store = swarm_control.SwarmProtectionStore(tmp_path / "infra/memoryvault/control.sqlite3")

    def rpc(client, method, params, *, cookie=None, origin=ORIGIN):
        headers = {"origin": origin}
        if cookie is not None:
            headers["cookie"] = f"jiuwenswarm_auth={cookie}"
        key = uuid4().hex
        with client.websocket_connect("/ws", headers=headers) as ws:
            ws.send_json({"type": "req", "id": key, "method": f"plugin.memoryvault.{method}",
                          "params": params})
            for _ in range(10):
                frame = ws.receive_json()
                if frame.get("id") == key:
                    break
            else:
                pytest.fail("Swarm Gateway did not answer the management RPC")
        return frame

    with TestClient(app) as client:
        items = client.get("/api/application-plugins").json()["plugins"]
        entry, = items
        assert entry["enabled"] and entry["nav_key"] == "app:memoryvault"
        assert entry["plugin_id"] == "memoryvault" and entry["title"] == "mV"
        response = client.get(entry["entry_url"])
        assert response.status_code == 200 and 'role="switch"' in response.text
        assert "<h1>memoryVault</h1>" in response.text
        assert "原文读取" in response.text and 'id="read-settings"' in response.text
        assert "凭据写入兼容模式" not in response.text
        assert "敏感记忆使用保护" in response.text and "记忆写入脱敏" in response.text
        assert "记忆使用与扫描策略" in response.text and "敏感记忆扫描" in response.text
        assert rpc(client, "get", {})["code"] == "FORBIDDEN"
        assert rpc(client, "set", {"enabled": True, "revision": 0},
                   cookie=other.session_id)["code"] == "FORBIDDEN"
        assert rpc(client, "set", {"enabled": True, "revision": 0},
                   cookie=owner.session_id, origin="http://invalid.example")["code"] == "FORBIDDEN"
        initial = rpc(client, "get", {}, cookie=owner.session_id)["payload"]
        assert initial["status"] == "unavailable"
        assert initial["memory_write_redaction"] == {"configured": False, "effective": None}
        assert "credential_write_compatibility" not in initial
        assert "synthetic-config-secret" not in repr(initial)
        assert memory_config.name not in repr(initial)
        memory_config.write_text("globals: {privacy_enabled: true}\n", encoding="utf-8")
        configured = rpc(client, "get", {}, cookie=owner.session_id)["payload"]
        assert configured["memory_write_redaction"] == {"configured": True, "effective": None}
        assert rpc(client, "set", {
            "enabled": True, "revision": 0, "memory_write_redaction": False,
        }, cookie=owner.session_id)["code"] == "BAD_REQUEST"

        store.publish("worker", (False, 0))
        assert rpc(client, "set", {"enabled": 1, "revision": 0},
                   cookie=owner.session_id)["code"] == "BAD_REQUEST"
        requested = rpc(client, "set", {"enabled": True, "revision": 0}, cookie=owner.session_id)
        assert requested["payload"]["status"] == "pending"
        assert requested["payload"]["effective"] is False
        assert rpc(client, "set", {"enabled": False, "revision": 0},
                   cookie=owner.session_id)["code"] == "STATE_CONFLICT"

        store.publish("worker", store.desired())
        active = rpc(client, "get", {}, cookie=owner.session_id)["payload"]
        assert active["status"] == "enabled" and active["effective"] is True
        assert credential.id_token not in repr(active) and owner.session_id not in repr(active)
        assert active["configuration"]["memory_backend"] == "jiuwen"
        assert active["memory_write_redaction"] == {"configured": True, "effective": None}

        rpc(client, "set", {"enabled": False, "revision": 1}, cookie=owner.session_id)
        store.publish("worker", store.desired())
        unchanged = rpc(client, "get", {}, cookie=owner.session_id)["payload"]
        assert unchanged["status"] == "disabled"
        assert unchanged["memory_write_redaction"] == active["memory_write_redaction"]
        assert memory_config.read_text(encoding="utf-8") == "globals: {privacy_enabled: true}\n"

        memory_config.write_text("globals: {privacy_enabled: false}\n", encoding="utf-8")
        changed = rpc(client, "get", {}, cookie=owner.session_id)["payload"]
        assert changed["memory_write_redaction"] == {"configured": False, "effective": None}
        store.release("worker")
        memory_config.write_text("globals: [", encoding="utf-8")
        invalid = rpc(client, "get", {}, cookie=owner.session_id)["payload"]
        assert invalid["memory_write_redaction"] == {"configured": None, "effective": None}
        policy = invalid["policy"]
        assert policy["model"] and policy["tools"] and policy["agents"]
        assert {entry["id"] for entry in invalid["categories"]} == set(policy["categories"])
        assert policy["categories"]["credential.labeled"] == {"enabled": True, "level": "S3"}
        policy["tools"] = False
        policy["agents"] = False
        policy["categories"]["pii.phone_cn"] = {"enabled": False, "level": "S3"}
        params = {"policy": policy, "revision": invalid["revision"]}
        assert rpc(client, "policy.set", params, cookie=other.session_id)["code"] == "FORBIDDEN"
        assert rpc(client, "policy.set", {**params, "enabled": True},
                   cookie=owner.session_id)["code"] == "BAD_REQUEST"
        saved = rpc(client, "policy.set", params, cookie=owner.session_id)["payload"]
        assert saved["policy"] == policy and saved["desired"] is False
        assert saved["revision"] == invalid["revision"] + 1
        stale = rpc(client, "policy.set", params, cookie=owner.session_id)
        assert stale["code"] == "STATE_CONFLICT"
        assert store.snapshot()[2].mapping() == policy
        for master, s2, s3 in ((True, True, True), (False, True, True), (True, False, False)):
            policy.update(read_enabled=master, read_s2=s2, read_s3=s3, credential_use=True)
            params = {"policy": policy, "revision": saved["revision"]}
            saved = rpc(client, "policy.set", params, cookie=owner.session_id)["payload"]
            policy = saved["policy"]
            assert policy["read_s2"] is (master and s2)
            assert policy["read_s3"] is (master and s3)
            assert policy["credential_use"] and not policy["tools"]
            assert store.snapshot()[2].mapping() == policy
        assert client.get(entry["entry_url"]).status_code == 200
        auth.remove(owner.session_id)
        assert rpc(client, "set", {"enabled": True, "revision": saved["revision"]},
                   cookie=owner.session_id)["code"] == "FORBIDDEN"


@pytest.mark.parametrize("corrupted", [False, True], ids=["unresolved-session", "bad-installation"])
def test_swarm_gateway_management_fails_closed(tmp_path, monkeypatch, corrupted):
    config = SimpleNamespace(logger=logging.getLogger(__name__))
    monkeypatch.setattr(extension, "swarm_infra_dir", lambda: tmp_path)
    live = SimpleNamespace(user_id="owner") if corrupted else None
    monkeypatch.setattr(extension, "live_session", lambda *_args: live)
    monkeypatch.setenv("MEMORYVAULT_SWARM_OWNER_ID", "owner")
    monkeypatch.setenv("MEMORYVAULT_SWARM_WEB_ORIGIN", ORIGIN)
    settings = tmp_path / "memoryvault" / "installation.json"
    settings.parent.mkdir()
    valid = {"owner": "owner", "origin": ORIGIN, "memory_config": "fixture.yaml", "mcp": []}
    settings.write_text("{" if corrupted else json.dumps(valid), encoding="utf-8")
    app = extension.MemoryVaultApplication()
    methods = {}
    responses = []

    async def send_response(_ws, _key, **response):
        responses.append(response)

    def register(method, handler, *, local_only):
        assert local_only is True
        methods[method] = handler

    asyncio.run(app.initialize(config))
    app.bind_web_channel(SimpleNamespace(register_method=register, send_response=send_response), {})
    ws = SimpleNamespace(headers={"origin": ORIGIN}, _jiuwen_auth_session="fixture")
    asyncio.run(methods["plugin.memoryvault.get"](ws, "request", {}, None))
    assert responses[0]["code"] == "FORBIDDEN"


def test_swarm_worker_can_shutdown_when_setup_and_guard_fail(tmp_path, monkeypatch):
    from jiuwen_memory_adapter.jiuwenswarm import security_worker

    async def fail_setup(_settings):
        raise SecurityDenied("invalid settings")

    def fail_guard(_state_path):
        raise RuntimeError("guard already installed")

    monkeypatch.setattr(extension, "swarm_infra_dir", lambda: tmp_path)
    monkeypatch.setattr(security_worker, "start_installed_worker", fail_setup)
    monkeypatch.setattr(security_worker, "guard_unavailable_worker", fail_guard)
    worker = extension.MemoryVaultWorker()
    config = SimpleNamespace(logger=logging.getLogger(__name__))
    with pytest.raises(RuntimeError, match="guard already installed"):
        asyncio.run(worker.initialize(config))
    asyncio.run(worker.shutdown())


@pytest.mark.parametrize(("base", "endpoint"), [
    ("https://MODEL.example/v1/", "https://model.example/v1/chat/completions"),
    ("https://model.example/v1/chat/completions", "https://model.example/v1/chat/completions"),
    ("http://127.0.0.1:8080/v1", "http://127.0.0.1:8080/v1/chat/completions"),
    ("http://[::1]:8080/v1", "http://[::1]:8080/v1/chat/completions"),
    ("http://model.example/v1", None),
    ("", None),
])
def test_swarm_worker_validates_authenticated_model_address(monkeypatch, base, endpoint):
    from jiuwenswarm.common import config

    from jiuwen_memory_adapter.jiuwenswarm import security_worker

    monkeypatch.setattr(config, "get_default_models", lambda: [{
        "model_client_config": {"model_name": "fixture", "api_base": base, "api_key": "fixture"},
    }])
    resolve = getattr(security_worker, "_swarm_model")
    if endpoint is None:
        with pytest.raises(SecurityDenied):
            resolve()
    else:
        target, key = resolve()
        assert target.endpoint == endpoint and key == "fixture"


def test_worker_runtime_authenticates_the_owner_and_rechecks_live_grants(tmp_path):
    import yaml

    from jiuwen_memory.api import Credentials, PermissionDeniedError, Scope
    from jiuwen_memory_adapter.jiuwenswarm.security_control import SwarmProtectionStore
    from jiuwen_memory_adapter.jiuwenswarm.security_worker import open_memory_runtime
    from tests.integration.security.test_document_write_privacy import settings

    scope = Scope(org="local", user="owner")
    path = tmp_path / "memory.yaml"
    config = settings(tmp_path)
    config.pop("human_authenticator", None)
    config.pop("permission", None)
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    store = SwarmProtectionStore(tmp_path / "protection.db")
    store.set_enabled(True, 0)
    runtime, key = open_memory_runtime(path, scope, control=store)
    try:
        headers = {"x-org-id": "local", "x-principal-type": "user", "x-principal-id": "owner"}
        ctx = runtime.authenticate(Credentials(api_key=key, headers=headers))
        unit, = runtime.api.add("密码：SyntheticDemoOnly_402", scope, security=ctx)

        def read():
            return runtime.api.read_agent_original(
                unit.id, scope, revision=unit.system_metadata["privacy_revision"],
                security=ctx, levels=frozenset({"S3"}),
            )

        with pytest.raises(PermissionDeniedError):
            read()
        policy = store.snapshot()[2].mapping()
        policy.update(read_enabled=True, read_s3=True, credential_use=False)
        store.set_policy(policy, 1)
        assert "SyntheticDemoOnly_402" in read()
        assert "SyntheticDemoOnly_402" not in runtime.api.get(unit.id, scope, security=ctx).content
        policy.update(read_enabled=False, credential_use=True)
        store.set_policy(policy, 2)
        with pytest.raises(PermissionDeniedError):
            read()
        policy = store.snapshot()[2].mapping()
        policy["read_enabled"] = True
        store.set_policy(policy, 3)
        with pytest.raises(PermissionDeniedError):
            read()
    finally:
        runtime.close()
