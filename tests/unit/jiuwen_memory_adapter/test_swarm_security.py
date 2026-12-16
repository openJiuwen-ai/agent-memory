"""Pure memoryVault configuration, policy and control tests."""

import asyncio
import json
import sqlite3
from contextlib import closing

import pytest

from jiuwen_memory_adapter.agent_security.runtime import SecurityDenied
from jiuwen_memory_adapter.jiuwenswarm import security_control as swarm_control
from jiuwen_memory_adapter.jiuwenswarm import security_policy, security_worker
from jiuwen_memory_adapter.jiuwenswarm.security_install import install, read_installation
from jiuwen_memory_adapter.jiuwenswarm.security_policy import SwarmPolicySettings

pytestmark = pytest.mark.unit


def test_swarm_worker_recovers_from_contention_and_sqlite_error(tmp_path, monkeypatch):
    store = swarm_control.SwarmProtectionStore(tmp_path / "control.sqlite3")
    store.set_enabled(True, 0)
    store.publish("previous-worker", (True, 1))
    runtime = swarm_control.SwarmProtectionRuntime(store)
    monkeypatch.setattr(swarm_control, "_HEARTBEAT_SECONDS", 0.01)
    publish = store.publish
    fail = False

    def publish_snapshot(worker, snapshot):
        if fail:
            raise sqlite3.OperationalError("test storage unavailable")
        publish(worker, snapshot)

    monkeypatch.setattr(store, "publish", publish_snapshot)

    def enabled():
        try:
            return runtime.enabled
        except SecurityDenied:
            return None

    async def wait_for_state(expected):
        async with asyncio.timeout(3):
            while enabled() is not expected:
                await asyncio.sleep(0.01)

    async def check():
        nonlocal fail
        await runtime.start(lambda: True)
        try:
            with pytest.raises(SecurityDenied, match="保护状态不可用"):
                runtime.enabled
            store.release("previous-worker")
            await wait_for_state(True)
            fail = True
            store.set_enabled(False, 1)
            await wait_for_state(None)
            assert store.public()["status"] == "pending"
            fail = False
            await wait_for_state(False)
            assert store.public()["status"] == "disabled"
        finally:
            await runtime.aclose()
        assert store.public()["status"] == "unavailable"

    asyncio.run(check())


def test_swarm_detector_skips_disabled_categories_and_uses_configured_level():
    settings = SwarmPolicySettings.defaults().mapping()
    settings["categories"]["pii.phone_cn"]["enabled"] = False
    settings["categories"]["pii.email"]["level"] = "S3"
    inspector = SwarmPolicySettings.parse(settings).inspector()
    inspected = inspector.inspect("电话 13800138000，邮箱 test@example.com")
    assert inspected.categories == ("pii.email",) and inspected.level_id == "S3"
    assert "13800138000" in inspected.redacted and "test@example.com" not in inspected.redacted


def test_swarm_defaults_allow_only_s2_and_preserve_explicit_settings(tmp_path):
    store = swarm_control.SwarmProtectionStore(tmp_path / "control.sqlite3")
    settings = store.public()["policy"]
    categories = settings["categories"]
    s3 = [entry for entry in categories.values() if entry["level"] == "S3"]
    assert s3 and categories["credential.labeled"]["enabled"]
    assert store.snapshot()[2].original_levels == {"S2"} and settings["credential_use"]
    assert categories["pii.email"] == {"enabled": True, "level": "S2"}

    text = "密码：SwarmFixtureOnly_42"
    initial = store.snapshot()[2].inspector().inspect(text)
    assert initial.categories == ("credential.labeled",) and initial.redacted != text

    categories["credential.labeled"]["enabled"] = False
    settings["credential_use"] = False
    store.set_policy(settings, 0)
    reopened = swarm_control.SwarmProtectionStore(tmp_path / "control.sqlite3")
    assert not reopened.snapshot()[2].credential_use
    configured = reopened.snapshot()[2].inspector().inspect(text)
    assert configured.categories == () and configured.redacted == text


def test_upgrade_preserves_swarm_policy_without_legacy_write_exemption(tmp_path):
    path = tmp_path / "control.sqlite3"
    categories = SwarmPolicySettings.defaults().mapping()["categories"]
    for entry in categories.values():
        if entry["level"] == "S3":
            entry["enabled"] = False
    legacy = {"model": True, "tools": False, "agents": False, "categories": categories}
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript("""
            CREATE TABLE desired (id INTEGER PRIMARY KEY, enabled INTEGER, revision INTEGER);
            INSERT INTO desired VALUES (1, 1, 7);
            CREATE TABLE policy_settings (id INTEGER PRIMARY KEY, value TEXT);
            CREATE TABLE credential_write_compatibility (
                id INTEGER PRIMARY KEY, enabled INTEGER, revision INTEGER
            );
            INSERT INTO credential_write_compatibility VALUES (1, 1, 2);
        """)
        conn.execute("INSERT INTO policy_settings VALUES (1, ?)", (json.dumps(legacy),))

    store = swarm_control.SwarmProtectionStore(path)
    enabled, revision, policy = store.snapshot()
    assert enabled and revision == 7
    assert policy.mapping() == dict(
        legacy, read_enabled=False, read_s2=False, read_s3=False, credential_use=False,
        responses=True, **dict.fromkeys(security_policy.STRATEGIES, "ask"),
    )
    assert "credential_write_compatibility" not in store.public()
    store.set_policy(policy.mapping(), revision)
    assert swarm_control.SwarmProtectionStore(path).snapshot() == (True, 8, policy)


def test_swarm_unknown_category_identified_during_control_setup(tmp_path, monkeypatch):
    monkeypatch.setattr(security_policy, "_CATEGORIES", ("secret.example",))
    with pytest.raises(ValueError, match=r"unconfigured .* category: secret\.example"):
        swarm_control.SwarmProtectionStore(tmp_path / "control.sqlite3")


def test_swarm_setting_revision_and_receipt_owner(tmp_path, monkeypatch):
    now = 100.0
    monkeypatch.setattr(swarm_control, "time", lambda: now)
    store = swarm_control.SwarmProtectionStore(tmp_path / "control.sqlite3")
    store.set_enabled(True, 0)
    with pytest.raises(swarm_control.StateConflict):
        store.set_policy(SwarmPolicySettings.defaults().mapping(), 0)
    assert store.desired() == (True, 1)

    store.publish("old", store.desired())
    with pytest.raises(swarm_control.StateConflict):
        store.publish("new", store.desired())
    store.release("new")
    assert store.public()["status"] == "enabled"
    now += 11
    assert store.public()["status"] == "unavailable"
    store.publish("new", store.desired())
    store.release("old")
    assert store.public()["status"] == "enabled"


@pytest.mark.parametrize("url", ["https://service.example/mcp", "http://127.0.0.1:8080/mcp",
                                 "http://[::1]:8080/mcp"])
def test_swarm_allows_https_and_loopback_mcp(url):
    entries = [{"name": "lookup", "url": url}, {"name": "unselected", "url": "stdio"}]
    assert security_worker.resolve_mcp_endpoints(["lookup"], entries) == {"lookup": url}


@pytest.mark.parametrize("entry", [
    {"url": "http://service.example/mcp"},
    {"url": "https://user@service.example/mcp"},
    {"url": "https://service.example/mcp?token=synthetic"},
    {"url": "https://service.example/mcp#fragment"},
    {"url": "https://service.example/mcp", "headers": {"X-Test": "synthetic"}},
    {"url": "https://service.example/mcp", "enabled": False},
    {},
])
def test_swarm_rejects_unusable_mcp_address(entry):
    with pytest.raises(SecurityDenied):
        security_worker.resolve_mcp_endpoints(["lookup"], [{"name": "lookup", **entry}])


@pytest.mark.parametrize("overrides", [
    {"owner": ""},
    {"origin": "http://localhost:invalid"},
    {"origin": "https://swarm.example/application"},
    {"origin": "https://user@swarm.example"},
    {"mcp": ["wrong/name"]},
    {"mcp": "lookup"},
])
def test_swarm_install_validates_input_before_loading_gateway(tmp_path, monkeypatch, overrides):
    def unexpected_gateway():
        pytest.fail("invalid inputs should be rejected before importing the Swarm host")

    from jiuwen_memory_adapter.jiuwenswarm import security_install

    monkeypatch.setattr(security_install, "_gateway_paths", unexpected_gateway)
    config = tmp_path / "memory.yaml"
    config.write_text("{}", encoding="utf-8")
    params = {"owner": "owner", "origin": "https://swarm.example", "mcp": [], **overrides}
    with pytest.raises(ValueError):
        install(tmp_path, memory_config=config, **params)


@pytest.mark.parametrize("value", ["{", "null", "{}"])
def test_swarm_installation_rejects_corrupted_settings(tmp_path, value):
    assert read_installation(tmp_path) == {}
    settings = tmp_path / "memoryvault" / "installation.json"
    settings.parent.mkdir()
    settings.write_text(value, encoding="utf-8")
    with pytest.raises(ValueError):
        read_installation(tmp_path)


@pytest.mark.parametrize("section", [
    "security", "authenticator", "key_store", "authorizer", "grant_store", "delegation_store",
])
def test_swarm_memory_rejects_existing_security_sections(tmp_path, section):
    config = tmp_path / "memory.yaml"
    config.write_text(
        "globals: {privacy_enabled: true}\nprivacy: {default: {target: regex}}\n"
        f"{section}: {{}}\n", encoding="utf-8",
    )
    with pytest.raises(SecurityDenied, match=section):
        security_worker.open_memory_runtime(config, None)


@pytest.mark.parametrize("settings", [
    "null", "globals: null", "globals: {privacy_enabled: true}\nprivacy: {default: null}",
])
def test_swarm_memory_rejects_invalid_privacy_configuration(tmp_path, settings):
    config = tmp_path / "memory.yaml"
    config.write_text(settings, encoding="utf-8")
    with pytest.raises(SecurityDenied):
        security_worker.open_memory_runtime(config, None)


def test_read_and_use_permissions_are_independent():
    from jiuwen_memory_adapter.agent_security.hooks import Hook

    raw = SwarmPolicySettings.defaults().mapping()
    raw.update(read_enabled=True, read_s2=True, read_s3=True, model=False, credential_use=False)
    policy = SwarmPolicySettings.parse(raw)
    assert policy.original_levels == {"S2", "S3"}
    assert not policy.permits_use(Hook.BEFORE_LLM_CALL, "S2")
    assert policy.permits_use(Hook.BEFORE_TOOL_CALL, "S2")
    # A masked S3 source is not an instruction to inject a credential.
    assert policy.permits_use(Hook.BEFORE_TOOL_CALL, "S3") and not policy.credential_use
    raw.update(read_enabled=False, model=True, credential_use=True)
    policy = SwarmPolicySettings.parse(raw)
    assert not policy.original_levels
    assert policy.permits_use(Hook.BEFORE_TOOL_CALL, "S3")
    assert policy.permits_use(Hook.BEFORE_LLM_CALL, "S2")
    raw.update(tools=False)
    assert not SwarmPolicySettings.parse(raw).permits_use(Hook.BEFORE_TOOL_CALL, "S3")
