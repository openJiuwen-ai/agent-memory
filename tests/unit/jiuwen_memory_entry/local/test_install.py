"""connect/disconnect: idempotent steps, merge-only host writes, revocation (F17 D5)."""

from __future__ import annotations

# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace

import pytest
import yaml

from jiuwen_memory.api import LocalTokenStore, Scope, token_digest
from jiuwen_memory_entry.local import discovery as discovery_module
from jiuwen_memory_entry.local import install as install_module
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.hosts.codex import CodexHookWriter, CodexMcpWriter
from jiuwen_memory_entry.local.install import connect, disconnect

pytestmark = pytest.mark.unit

MODEL = ModelSettings(llm_base_url="https://api.deepseek.com", llm_model="m")
DISCOVERY = discovery_module.Discovery(
    pid=1,
    port=1,
    protocol=1,
    instance_nonce="nonce",
    home="/home",
    started_at=0.0,
)


class FakeClient:
    """Minimal service double: space registry plus status/reload bookkeeping."""

    spaces: dict[tuple[str, str], list[dict]] = {}
    provisions: list[tuple[str, str, str]] = []
    calls: list[tuple[str, dict]] = []
    status_nonce = "nonce"
    allow_list = True
    reloads = 0

    def __init__(self, discovery, token: str) -> None:
        self.token = token

    def post(self, path: str, payload: dict, **kwargs):
        self.calls.append((path, payload))
        if path == "/v1/get_space":
            key = (payload["org"], payload["space"])
            return (200, {}) if key in self.spaces else (404, {"error": "NotFoundError"})
        if path == "/v1/create_space":
            spec = payload["spec"]
            key = (spec["org"], spec["space"])
            if key in self.spaces:
                return 409, {"error": "ConflictError"}
            self.spaces[key] = [{"scope": spec["owner"]}]
            return 200, {}
        if path == "/v1/list_space_members":
            if not self.allow_list:
                return 403, {"error": "PermissionDeniedError"}
            key = (payload["org"], payload["space"])
            return 200, {"members": self.spaces.get(key, [])}
        if path == "/v1/add_space_member":
            key = (payload["org"], payload["space"])
            member = payload["member"]
            bucket = self.spaces.setdefault(key, [])
            if member not in bucket:
                bucket.append(member)
            return 200, {}
        if path == "/local/status":
            return 200, {"instance_nonce": self.status_nonce, "reloading": False}
        return 200, {}

    @staticmethod
    def egress():
        return [
            {"component": "embedder.default", "destination": "https://e.example",
             "sends": ["query"]},
            {"component": "llm.default", "destination": "local", "sends": []},
        ]

    def status(self):
        return {"instance_nonce": self.status_nonce, "reloading": False}

    @staticmethod
    def reload():
        FakeClient.reloads += 1


@pytest.fixture
def home(tmp_path, monkeypatch) -> MemoryHome:
    memory_home = MemoryHome(tmp_path / "home")
    init_home(memory_home, document_root=tmp_path / "docs", model=MODEL)
    monkeypatch.setattr(install_module, "ServiceClient", FakeClient)

    def local_provision(_home, actor: Scope, space: str, _discovery):
        key = (actor.org, space)
        members = FakeClient.spaces.setdefault(key, [])
        if not any(
            (member.get("scope") or {}).get("agent") == actor.agent
            for member in members
        ):
            members.append({"scope": asdict(actor)})
        FakeClient.provisions.append((actor.org, space, actor.agent))

    monkeypatch.setattr(install_module, "ensure_membership", local_provision)
    monkeypatch.setattr(
        install_module.discovery_module, "ensure_service", lambda *a, **k: DISCOVERY
    )
    monkeypatch.setattr(
        install_module.discovery_module, "live_discovery", lambda *a, **k: DISCOVERY
    )
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr(CodexMcpWriter, "verify", lambda self, install: True)
    monkeypatch.setattr(CodexHookWriter, "verify", lambda self, install: True)
    FakeClient.spaces = {}
    FakeClient.provisions = []
    FakeClient.calls = []
    FakeClient.status_nonce = "nonce"
    FakeClient.allow_list = True
    FakeClient.reloads = 0
    yield memory_home


def _hooks(tmp_path) -> dict:
    return json.loads((tmp_path / "codex" / "hooks.json").read_text(encoding="utf-8"))


def test_connect_merges_host_entries_and_registers_connector(home, tmp_path):
    result = connect(home, "codex", confirm=lambda _text: True)
    assert result.state == "complete", result.message
    skill = tmp_path / "codex" / "skills" / "jiuwen-memory" / "SKILL.md"
    assert skill.is_file()
    hooks = _hooks(tmp_path)
    commands = {
        item["command"] for item in hooks["hooks"]["UserPromptSubmit"]
    }
    assert any(result.install_id in command for command in commands)
    settings = install_module._settings(home)
    connectors = settings["memory_api"]["globals"]["continuity_connectors"]
    assert result.install_id in connectors
    actor = connectors[result.install_id]["actor"]
    # 主体名取 install id 的摘要而不是前缀：不同安装不能复用彼此的关系
    digest = hashlib.sha256(result.install_id.encode("utf-8")).hexdigest()[:16]
    assert actor["agent"] == f"codex-{digest}"
    assert connectors[result.install_id]["projects"] == ["default"]


def test_connect_persists_mcp_before_skill_failure_and_disconnect_cleans_it(
    home, tmp_path
):
    skill = tmp_path / "codex" / "skills" / "jiuwen-memory" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("user-owned skill\n", encoding="utf-8")

    result = connect(home, "codex", confirm=lambda _text: True)

    assert result.state == "incomplete"
    install = install_module._load_install(home, result.install_id)
    assert install is not None
    assert [item["layer"] for item in install.entries] == ["mcp"]
    assert (tmp_path / "codex" / "config.toml").exists()

    assert disconnect(home, result.install_id) == []
    assert not (tmp_path / "codex" / "config.toml").exists()
    assert skill.read_text(encoding="utf-8") == "user-owned skill\n"


def test_connect_is_resumable_and_idempotent(home, tmp_path):
    first = connect(home, "codex", confirm=lambda _text: True)
    second = connect(home, "codex", confirm=lambda _text: True)
    assert first.install_id == second.install_id
    hooks = _hooks(tmp_path)
    assert len(hooks["hooks"]["UserPromptSubmit"]) == 1, "duplicate hook entries"
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    token = (home.installs_dir / first.install_id / "token").read_text(encoding="utf-8").strip()
    assert store.digest_for(first.install_id) == token_digest(token)
    store.close()
    connectors = install_module._settings(home)["memory_api"]["globals"][
        "continuity_connectors"
    ]
    assert list(connectors) == [first.install_id]


def test_connect_workbuddy_writes_both_user_directories(home, tmp_path, monkeypatch):
    community = tmp_path / "workbuddy"
    enterprise = tmp_path / "codebuddy"
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(community))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(enterprise))

    result = connect(home, "workbuddy", hooks=False, confirm=lambda _text: True)

    assert result.state == "complete", result.message
    for target in (community, enterprise):
        assert (target / "mcp.json").is_file()
        assert (target / "skills" / "jiuwen-memory" / "SKILL.md").is_file()

    assert disconnect(home, result.install_id) == []
    for target in (community, enterprise):
        assert not (target / "mcp.json").exists()
        assert not (target / "skills" / "jiuwen-memory" / "SKILL.md").exists()


def test_connect_uses_config_root_as_part_of_install_identity(home, tmp_path, monkeypatch):
    first = connect(home, "codex", confirm=lambda _text: True)
    first_hooks = tmp_path / "codex" / "hooks.json"
    assert first_hooks.exists()

    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex-b"))
    second = connect(home, "codex", confirm=lambda _text: True)

    assert second.install_id != first.install_id
    assert (tmp_path / "codex-b" / "hooks.json").exists()
    install_module.disconnect(home, second.install_id)
    remaining = json.loads(first_hooks.read_text(encoding="utf-8"))
    assert any(
        first.install_id in item.get("command", "")
        for item in remaining["hooks"]["UserPromptSubmit"]
    ), "disconnecting the second config root must not touch the first"


def test_repeated_hook_enable_keeps_entries_and_disable_removes_them(home, tmp_path):
    connected = connect(home, "codex", confirm=lambda _text: True)

    assert install_module.set_hooks(home, connected.install_id, True).state == "complete"
    assert install_module.set_hooks(home, connected.install_id, True).state == "complete"
    assert install_module.set_hooks(home, connected.install_id, False).state == "complete"

    hooks = _hooks(tmp_path)
    commands = [
        item.get("command", "")
        for bucket in hooks.get("hooks", {}).values()
        for item in bucket
    ]
    assert not any(connected.install_id in command for command in commands)


def test_first_connect_uses_local_provisioning_without_admin_token(home):
    result = connect(home, "codex", confirm=lambda _text: True)
    assert result.state == "complete", result.message
    assert ("local", "default") in FakeClient.spaces
    actor = install_module._load_install(home, result.install_id).actor
    assert FakeClient.provisions == [("local", "default", actor.agent)]
    assert "/v1/create_space" not in [path for path, _payload in FakeClient.calls]
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    principal = store.principal_for_install(result.install_id)
    store.close()
    assert principal is not None and principal.role.value == "user"
    conn = sqlite3.connect(str(home.data_dir / "tokens.db"))
    try:
        admins = conn.execute(
            "SELECT install_id FROM install_tokens WHERE revoked = 0 AND role = 'admin'"
        ).fetchall()
    finally:
        conn.close()
    assert admins == [], "an active ADMIN token was left behind"


def test_host_config_not_written_before_status_confirmation(home, tmp_path):
    FakeClient.status_nonce = "different"
    result = connect(home, "codex", confirm=lambda _text: True)
    assert result.state == "incomplete"
    assert not (tmp_path / "codex" / "hooks.json").exists()


def test_disconnect_revokes_token_and_rolls_back_entries(home, tmp_path):
    result = connect(home, "codex", confirm=lambda _text: True)
    assert result.state == "complete", result.message
    FakeClient.reloads = 0
    kept = disconnect(home, result.install_id)
    assert kept == []
    assert FakeClient.reloads == 1, "disconnect must reload with its own still-valid token"
    assert not (tmp_path / "codex" / "skills" / "jiuwen-memory" / "SKILL.md").exists()
    hooks = _hooks(tmp_path)
    assert hooks["hooks"]["UserPromptSubmit"] == [], "hook entry was not rolled back"
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    assert store.principal_for_install(result.install_id).revoked is True
    store.close()
    connectors = install_module._settings(home)["memory_api"]["globals"].get(
        "continuity_connectors", {}
    )
    assert result.install_id not in connectors


def test_concurrent_connects_keep_both_connections(home, tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts.dsh import DshHookWriter, DshMcpWriter

    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path / "dsh"))
    monkeypatch.setattr(DshHookWriter, "merge", lambda self, install: [])
    monkeypatch.setattr(DshHookWriter, "verify", lambda self, install: True)
    monkeypatch.setattr(DshMcpWriter, "merge", lambda self, install: [])
    monkeypatch.setattr(DshMcpWriter, "verify", lambda self, install: True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda host: connect(home, host, confirm=lambda _text: True),
                ("codex", "dsh"),
            )
        )
    assert [result.state for result in results] == ["complete", "complete"], results
    connectors = install_module._settings(home)["memory_api"]["globals"][
        "continuity_connectors"
    ]
    assert {result.install_id for result in results} <= set(connectors)
    assert len(connectors) == 2


def test_connector_update_is_serialized_by_a_file_lock(home, monkeypatch):
    from jiuwen_memory.api import ConflictError

    monkeypatch.setattr(install_module, "SETTINGS_LOCK_TIMEOUT", 0.2)
    install = install_module.step_install_id(
        home, "codex", capture="task", project=None, org="local"
    )
    handle = install_module._settings_lock(home)
    lock = handle.__enter__()
    try:
        with pytest.raises(ConflictError):
            install_module.step_connector(home, install)
    finally:
        handle.__exit__(None, None, None)
        del lock


def test_concurrent_connects_for_the_same_host_create_one_install(home):
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _: connect(home, "codex", confirm=lambda _text: True), range(2)
            )
        )
    assert {result.install_id for result in results} == {results[0].install_id}
    records = list(home.installs_dir.glob("*/install.json"))
    assert len(records) == 1


def test_egress_is_shown_before_host_configuration(home, tmp_path):
    seen = {"egress": False, "hooks_existed": None}

    def confirm(text):
        if "outbound data destinations" in text:
            seen["egress"] = True
            seen["hooks_existed"] = (tmp_path / "codex" / "hooks.json").exists()
            seen["reloads_before"] = FakeClient.reloads
        return True

    result = connect(home, "codex", confirm=confirm)
    assert result.state == "complete", result.message
    assert seen["egress"] is True
    assert seen["hooks_existed"] is False, "host config was written before the egress review"
    assert seen["reloads_before"] == 0, "the service reloaded before the egress review"
    assert FakeClient.reloads >= 1


def test_declining_the_final_confirmation_aborts_and_cleans_up(home, tmp_path):
    def confirm(text):
        return "continue and write host configuration" not in text

    result = connect(home, "codex", confirm=confirm)
    assert result.state == "aborted"
    assert FakeClient.spaces == {}, "space provisioning happened before confirmation"
    assert not (tmp_path / "codex" / "hooks.json").exists()
    assert not (tmp_path / "codex" / "config.toml").exists()
    connectors = install_module._settings(home)["memory_api"]["globals"].get(
        "continuity_connectors", {}
    )
    assert result.install_id not in connectors
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    assert store.principal_for_install(result.install_id).revoked is True
    store.close()
    record = json.loads(
        (home.installs_dir / result.install_id / "install.json").read_text(encoding="utf-8")
    )
    assert record["state"] == "disconnected"


def test_codex_mcp_config_uses_the_recorded_interpreter(home, tmp_path):
    import tomllib

    result = connect(home, "codex", confirm=lambda _text: True)
    assert result.state == "complete", result.message
    data = tomllib.loads((tmp_path / "codex" / "config.toml").read_text(encoding="utf-8"))
    recorded = home.interpreter_file.read_text(encoding="utf-8").strip()
    assert data["mcp_servers"]["jiuwen-memory"]["command"] == recorded


def test_actor_is_stable_per_install_and_distinct_between_installs():
    from jiuwen_memory_entry.local.install import _actor

    first = _actor("jiuwenswarm", "jiuwenswarm-aaaaaaaaaaaaaaaa", "local")
    same = _actor("jiuwenswarm", "jiuwenswarm-aaaaaaaaaaaaaaaa", "local")
    other = _actor("jiuwenswarm", "jiuwenswarm-bbbbbbbbbbbbbbbb", "local")
    assert first == same
    assert first.agent != other.agent
    assert first.agent.startswith("jiuwenswarm-") and len(first.agent) > len("jiuwenswarm-")


def test_host_verify_failure_rolls_back_the_written_entries(home, monkeypatch):
    from pathlib import Path

    from jiuwen_memory_entry.local.hosts import EntryRef

    install = install_module.step_install_id(
        home, "codex", capture="task", project="proj", org="local"
    )
    install_module.step_token(home, install)
    entry = EntryRef(path=Path("/tmp/fake"), section="hooks", value={"install_id": "x"})
    calls = []
    monkeypatch.setattr(CodexMcpWriter, "merge", lambda self, host: [entry])
    monkeypatch.setattr(CodexMcpWriter, "verify", lambda self, host: True)
    monkeypatch.setattr(CodexHookWriter, "merge", lambda self, host: [entry])
    monkeypatch.setattr(CodexHookWriter, "verify", lambda self, host: False)
    monkeypatch.setattr(
        CodexHookWriter, "rollback", lambda self, host, entries: calls.append(entries) or []
    )
    with pytest.raises(Exception, match="did not verify"):
        install_module.step_hosts(home, install)
    assert calls == [[entry]]


def test_reconnect_applies_an_explicit_capture_off(home, tmp_path):
    assert connect(home, "codex", capture="task", confirm=lambda _text: True).state == "complete"
    result = connect(
        home, "codex", capture="off", project="other", confirm=lambda _text: True
    )
    assert result.state == "complete", result.message
    install = install_module._find_install(home, "codex")
    assert install is not None
    assert install.capture == "off"
    assert install.project == "other"
    settings = yaml.safe_load(home.service_config.read_text(encoding="utf-8"))
    assert settings["memory_api"]["globals"]["continuity_connectors"][
        install.connector_id
    ]["projects"] == ["other"]


def test_manual_reconnect_reuses_instance_actor_and_rotates_token(home):
    first = connect(home, "codex", confirm=lambda _text: True)
    assert first.state == "complete", first.message
    token_path = home.installs_dir / first.install_id / "token"
    old_token = token_path.read_text(encoding="utf-8").strip()
    old_actor = install_module._load_install(home, first.install_id).actor

    disconnect(home, first.install_id)
    second = connect(home, "codex", confirm=lambda _text: True)

    assert second.state == "complete", second.message
    assert second.install_id == first.install_id
    new_token = token_path.read_text(encoding="utf-8").strip()
    assert new_token != old_token, "manual reconnect must rotate the revoked token"
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    try:
        assert store.resolve(old_token) is None
        principal = store.principal_for_install(first.install_id)
    finally:
        store.close()
    assert principal is not None and principal.revoked is False
    assert principal.actor == old_actor


def test_reconnect_selects_latest_installing_then_prefers_connected(home):
    instance = install_module.InstanceRef("hermes", config_root="/tmp/hermes")
    first = install_module.step_install_id(
        home,
        "hermes",
        capture="task",
        project="default",
        org="local",
        instance=instance,
    )
    second = replace(
        first,
        install_id="hermes-newer",
        connector_id="hermes-newer",
        actor=install_module._actor("hermes", "hermes-newer", "local"),
        created_at=first.created_at + 1,
    )
    install_module._write_record(home, second)

    selected = install_module.select_installation(
        home, "hermes", instance=instance, allow_disconnected=True
    )

    assert selected is not None and selected.install_id == second.install_id
    install_module._write_record(
        home, replace(first, state=install_module.STATE_CONNECTED)
    )

    selected = install_module.select_installation(
        home, "hermes", instance=instance, allow_disconnected=True
    )

    assert selected is not None and selected.install_id == first.install_id


def test_legacy_install_without_config_root_is_reused_and_backfilled(home):
    record_dir = home.installs_dir / "hermes-old"
    record_dir.mkdir(parents=True)
    actor = install_module._actor("hermes", "hermes-old", "local")
    legacy = {
        "install_id": "hermes-old",
        "host": "hermes",
        "connector_id": "hermes-old",
        "actor": asdict(actor),
        "project": "default",
        "capture": "task",
        "state": install_module.STATE_CONNECTED,
        "entries": [],
        "created_at": 1.0,
        "hooks": False,
        "sync": {},
        "profile": "default",
        "edition": "",
        "takeover": {},
    }
    (record_dir / "install.json").write_text(json.dumps(legacy), encoding="utf-8")
    instance = install_module.InstanceRef("hermes", config_root="/tmp/hermes")

    selected = install_module.step_install_id(
        home,
        "hermes",
        capture=None,
        project=None,
        org="local",
        profile="default",
        instance=instance,
    )

    assert selected.install_id == "hermes-old"
    assert install_module._load_install(home, "hermes-old").instance == instance
