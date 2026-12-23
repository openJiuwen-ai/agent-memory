"""connect/disconnect: idempotent steps, merge-only host writes, revocation (F17 D5)."""

from __future__ import annotations

# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
import hashlib
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
from tomllib import loads as load_toml

import pytest
import yaml

from jiuwen_memory.api import ConflictError, LocalTokenStore, Scope, ValidationError, token_digest
from jiuwen_memory_entry.local import cli
from jiuwen_memory_entry.local import discovery as discovery_module
from jiuwen_memory_entry.local import install as install_module
from jiuwen_memory_entry.local import maintenance as maintenance_module
from jiuwen_memory_entry.local import scan as scan_module
from jiuwen_memory_entry.local._swarm_connections import _set_restore, _suspend_clients
from jiuwen_memory_entry.local.discovery import _SWARM_SESSION
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.hosts import EntryRef, ReplacementItem
from jiuwen_memory_entry.local.hosts.codex import CodexHookWriter, CodexMcpWriter
from jiuwen_memory_entry.local.hosts.dsh import DshHookWriter
from jiuwen_memory_entry.local.hosts.registry import HOSTS
from jiuwen_memory_entry.local.install import (
    _load_install,
    _settings,
    _token_db,
    _update_record,
    connect,
    disconnect,
    set_hooks,
)
from jiuwen_memory_entry.local.locks import file_lock
from jiuwen_memory_entry.local.scan import (
    SCAN_IGNORE_RESTORE_FAILED,
    ScanIgnoreSnapshot,
    instance_key,
    load_scan_grant,
)

pytestmark = pytest.mark.unit

MODEL = ModelSettings(llm_base_url="https://api.deepseek.com", llm_model="m")
_REAL_CODEX_MCP_VERIFY = CodexMcpWriter.verify
_REAL_CODEX_HOOK_VERIFY = CodexHookWriter.verify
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
        if path == "/local/ensure-membership":
            key = (payload["org"], payload["space"])
            member = payload["member"]
            bucket = self.spaces.setdefault(key, [])
            if member not in bucket:
                bucket.append(member)
            return 200, {"state": "complete", "space": payload["space"]}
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


@pytest.fixture(name="home")
def _home_fixture(tmp_path, monkeypatch, request) -> MemoryHome:
    memory_home = MemoryHome(tmp_path / getattr(request, "param", "home"))
    init_home(memory_home, document_root=tmp_path / "docs", model=MODEL)
    monkeypatch.setattr(install_module, "ServiceClient", FakeClient)
    monkeypatch.setattr(maintenance_module, "ServiceClient", FakeClient)
    monkeypatch.setattr(install_module, "check_bridge", lambda *_: None)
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
    FakeClient.calls = []
    FakeClient.status_nonce = "nonce"
    FakeClient.allow_list = True
    FakeClient.reloads = 0
    yield memory_home


def _hooks(tmp_path) -> dict:
    return json.loads((tmp_path / "codex" / "hooks.json").read_text(encoding="utf-8"))


def _worker_lock(home):
    ticket = home.run_dir / _SWARM_SESSION
    ticket.write_text('{"generation":"current"}', encoding="utf-8")
    return file_lock(home.run_dir / "swarm-worker.lock")


def test_worker_finishes_independent_install_only_after_confirmation(home, monkeypatch):
    def unavailable(*_args):
        raise OSError("bridge is offline")

    with monkeypatch.context() as failed:
        failed.setattr(install_module, "check_bridge", unavailable)
        first = connect(home, "codex", hooks=False)
    key = first.install_id
    original = _load_install(home, key)
    assert first.state == "incomplete" and not original.worker_scoped and not original.entries
    token = home.installs_dir / key / "token"
    before = token.read_bytes()
    with _worker_lock(home):
        assert connect(home, "codex", hooks=False, confirm=lambda _: False).state == "aborted"
        assert _load_install(home, key) == original and token.read_bytes() == before
        result = connect(home, "codex", hooks=False, confirm=lambda _: True)
        assert result.state == "complete" and result.install_id == key
        current = _load_install(home, key)
        assert current.worker_scoped and current.bridge_interpreter == sys.executable
        assert current.entries and token.read_bytes() != before
        _set_restore(home, key, True)
    assert not _suspend_clients(home)
    paused = _load_install(home, key)
    assert paused.swarm_pending == "paused" and paused.swarm_restore and not paused.entries


def test_worker_does_not_adopt_partial_host_entries(home):
    first = connect(home, "codex", hooks=False)
    record = _load_install(home, first.install_id)
    assert record.entries and not record.worker_scoped
    partial = _update_record(home, record, state="installing")
    with _worker_lock(home):
        result = connect(home, "codex", hooks=False)
        assert result.state == "incomplete" and "independent service" in result.message
    assert not _suspend_clients(home)
    assert _load_install(home, first.install_id) == partial


def test_cancelled_worker_install_retries_failed_revocation(home, monkeypatch):
    def blocked(*_args):
        raise OSError("token store busy")

    with _worker_lock(home), monkeypatch.context() as failed:
        failed.setattr(install_module, "_revoke_install_token", blocked)
        result = connect(home, "codex", hooks=False, confirm=lambda _: False)
    assert result.state == "incomplete" and "token store busy" in result.message
    key = result.install_id
    assert _load_install(home, key).swarm_pending == "cleanup"
    assert not _suspend_clients(home, before_start=True)
    assert _load_install(home, key).state == "disconnected"
    token = (home.installs_dir / key / "token").read_text(encoding="utf-8").strip()
    store = LocalTokenStore(_token_db(home, _settings(home)))
    try:
        assert store.resolve(token) is None
    finally:
        store.close()


def test_hook_confirmation_cannot_outlive_worker(home, monkeypatch):
    monkeypatch.setattr(CodexHookWriter, "preflight", lambda *_: ["confirm"], raising=False)
    monkeypatch.setattr(CodexHookWriter, "merge", lambda *_: pytest.fail("late host write"))

    def stop(_prompt):
        (home.run_dir / _SWARM_SESSION).unlink()
        return True

    with _worker_lock(home):
        key = connect(home, "codex", hooks=False).install_id
        result = set_hooks(home, key, True, confirm=stop)
    assert result.state == "incomplete" and "no longer accepting" in result.message
    record = _load_install(home, key)
    assert not record.hooks
    _update_record(home, record, swarm_pending="cleanup")
    with pytest.raises(ConflictError, match="cleanup"):
        set_hooks(home, key, False)


@pytest.mark.parametrize("host", ["codex", "dsh", "hermes"])
def test_ambiguous_legacy_config_reports_a_specific_migration_issue(
    home, tmp_path, monkeypatch, host
):
    import tomlkit

    from jiuwen_memory_entry.local.portal_catalog import client_cards

    host_home = tmp_path / host
    host_home.mkdir()
    monkeypatch.setenv(f"JIUWEN_{host.upper()}_HOME", str(host_home))
    old_id = f"{host}-0000000000000000"
    entry = {
        "command": sys.executable if host in {"codex", "dsh"} else "python",
        "args": ["-m", "jiuwen_memory_adapter.continuity.mcp"],
        "env": {"JIUWEN_MEMORY_INSTALL": old_id},
    }
    if host == "dsh":
        config = host_home / "profiles" / "desktop" / "cordis.patch.yml"
        config.parent.mkdir(parents=True)
        payload = [
            {
                "insert": [
                    {
                        "id": f"jiuwen-memory-{old_id[:8]}",
                        "name": "@deepseek-ai/dsh-mcp-client",
                        "config": {
                            "serverName": "jiuwen-memory",
                            "transport": "stdio",
                            **entry,
                        },
                    }
                ]
            }
        ]
        config.write_text(yaml.safe_dump(payload), encoding="utf-8")
    else:
        config = host_home / ("config.toml" if host == "codex" else "config.yaml")
        data = {"mcp_servers": {"jiuwen-memory": entry}}
        config.write_text(
            tomlkit.dumps(data) if host == "codex" else yaml.safe_dump(data), encoding="utf-8",
        )
    before = config.read_bytes()

    result = connect(home, host, hooks=False, profile="desktop" if host == "dsh" else "")

    assert result.state == "incomplete" and result.issue == "legacy_host_config"
    assert "JIUWEN_MEMORY_HOME" in result.message
    assert config.read_bytes() == before
    stored = install_module.select_install(home, host, install_id=result.install_id)
    assert stored.mcp_check == "legacy_host_config"
    snapshot = {"instances": [{"host": host, "instance": asdict(stored.instance)}]}
    cards = [card for card in client_cards(snapshot, [stored]) if card["host"] == host]
    assert any(card["status"] == "failed" and card["issue"] == result.issue for card in cards)


def test_swarm_cli_defaults_to_plugin_controlled_capture(home, monkeypatch):
    monkeypatch.delenv("JIUWEN_SWARM_CONFIG", raising=False)

    assert cli.main(["connect", "jiuwenswarm", "--home", str(home.root), "--yes"]) == 0

    install = install_module._find_install(home, "jiuwenswarm")
    assert install.capture == "all"
    record = home.installs_dir / install.install_id / "install.json"
    assert "capture" not in json.loads(record.read_text(encoding="utf-8"))


def test_connect_skips_status_from_old_runtime_when_reload_is_deferred(home, monkeypatch):
    monkeypatch.setattr(install_module, "step_reload", lambda *_args: True)

    def fail_status(*_args):
        raise AssertionError("old runtime status must not be checked")

    monkeypatch.setattr(install_module, "step_status", fail_status)

    result = connect(home, "codex", hooks=False)

    assert result.state == "complete"


def test_confirmed_replacement_retires_superseded_records(home, tmp_path):
    codex = tmp_path / "codex"
    codex.mkdir()
    config = codex / "config.toml"
    config.write_text(
        '[mcp_servers.jiuwen-memory]\nurl = "http://old.example/mcp"\n',
        encoding="utf-8",
    )
    instance = install_module.InstanceRef("codex", config_root=str(codex.resolve()))
    for install_id, created_at, entries in (
        ("codex-old", 1.0, []),
        ("codex-mixed", 2.0, [
            {"path": str(config), "layer": "mcp", "value": {}},
            {"path": str(codex / "skills" / "jiuwen-memory" / "SKILL.md"),
             "layer": "skill", "value": {}},
        ]),
        ("codex-current", 3.0, []),
    ):
        install_module._write_record(
            home,
            install_module.Installation(
                install_id,
                "codex",
                install_id,
                Scope(org="local", agent="codex"),
                "default",
                state=install_module.STATE_DISCONNECTED,
                instance=instance,
                created_at=created_at,
                entries=entries,
            ),
        )
    checked = install_module.replacement_check(home, "codex", instance)
    assert checked is not None and not checked.known_residual

    result = connect(
        home,
        "codex",
        hooks=False,
        replacements=checked.items,
        replacement_token=checked.token,
    )

    assert result.state == "complete", result.message
    assert result.install_id == "codex-current"
    stored = install_module._load_install(home, result.install_id)
    assert stored is not None
    assert install_module._load_install(home, "codex-old") is None
    assert not (home.installs_dir / "codex-old").exists()
    mixed = install_module._load_install(home, "codex-mixed")
    assert mixed is None
    assert not (home.installs_dir / "codex-mixed").exists()
    install_module._write_record(
        home,
        replace(stored, state=install_module.STATE_DISCONNECTED),
    )

    resumed = install_module.replacement_check(home, "codex", instance)

    assert resumed is not None and resumed.known_residual is True


def test_confirmed_replacement_cleans_mcp_skill_and_hook_in_one_transaction(
    home, tmp_path
):
    codex = tmp_path / "codex"
    codex.mkdir()
    config = codex / "config.toml"
    skill = codex / "skills" / "jiuwen-memory" / "SKILL.md"
    hooks = codex / "hooks.json"
    skill.parent.mkdir(parents=True)
    config.write_text(
        '[mcp_servers.jiuwen-memory]\nurl = "http://old.example/mcp"\n',
        encoding="utf-8",
    )
    skill.write_text("user-owned skill\n", encoding="utf-8")
    old_hook = {
        "type": "command",
        "command": "jiuwen-memory hook codex Stop --install codex-0000000000000000",
    }
    hooks.write_text(
        json.dumps({"hooks": {"Stop": [old_hook]}}, indent=2) + "\n",
        encoding="utf-8",
    )
    instance = install_module.InstanceRef("codex", config_root=str(codex.resolve()))
    for install_id, created_at in (
        ("codex-0000000000000000", 1.0),
        ("codex-1111111111111111", 2.0),
    ):
        install_module._write_record(
            home,
            install_module.Installation(
                install_id,
                "codex",
                install_id,
                Scope(org="local", agent=install_id),
                "default",
                state=install_module.STATE_DISCONNECTED,
                instance=instance,
                created_at=created_at,
            ),
        )

    checked = install_module.replacement_check(home, "codex", instance)

    assert checked is not None and not checked.known_residual
    assert {item.layer for item in checked.items} == {"mcp", "skill", "hook"}
    result = connect(
        home,
        "codex",
        replacements=checked.items,
        replacement_token=checked.token,
        confirm=lambda _text: True,
    )

    assert result.state == "complete", result.message
    assert "http://old.example/mcp" not in config.read_text(encoding="utf-8")
    assert "user-owned skill" not in skill.read_text(encoding="utf-8")
    hook_values = json.loads(hooks.read_text(encoding="utf-8"))["hooks"]["Stop"]
    commands = [item["command"] for group in hook_values for item in group["hooks"]]
    assert old_hook["command"] not in commands
    assert any(result.install_id in command for command in commands)
    assert result.install_id == "codex-1111111111111111"
    assert not (home.installs_dir / "codex-0000000000000000").exists()
    assert (home.installs_dir / result.install_id).is_dir()


@pytest.mark.parametrize("host", ("codex", "hermes", "dsh", "workbuddy"))
def test_confirmed_replacement_prunes_only_matching_record_entries(host, tmp_path):
    config = tmp_path / f"{host}-config"
    skill = tmp_path / "skills" / "jiuwen-memory" / "SKILL.md"
    unrelated = EntryRef(tmp_path / "other", "other.section", {"keep": True})
    entries = [unrelated]
    replacements: list[ReplacementItem] = []

    if host == "codex":
        hooks = tmp_path / "hooks.json"
        old_hook = {
            "type": "command",
            "command": "jiuwen-memory hook codex Stop --install codex-old",
        }
        keep_hook = {
            "type": "command",
            "command": "jiuwen-memory hook codex Start --install codex-other",
        }
        entries.extend(
            [
                EntryRef(
                    config,
                    "mcp_servers.jiuwen-memory",
                    {"install_id": "codex-old", "entry": {"url": "http://old"}},
                    raw="codex-old",
                ),
                EntryRef(
                    skill,
                    "skills.jiuwen-memory",
                    {"install_id": "codex-old", "digest": "old"},
                    raw="old",
                    layer="skill",
                ),
                EntryRef(
                    hooks,
                    "hooks.Stop",
                    old_hook,
                    raw=old_hook["command"],
                    layer="hook",
                ),
                EntryRef(
                    hooks,
                    "hooks.Start",
                    keep_hook,
                    raw=keep_hook["command"],
                    layer="hook",
                ),
            ]
        )
        replacements.extend(
            [
                ReplacementItem("mcp", str(config), "jiuwen-memory", {"url": "new"}),
                ReplacementItem("skill", str(skill), "jiuwen-memory", {"digest": "new"}),
                ReplacementItem(
                    "hook",
                    str(hooks),
                    "Stop:codex-old",
                    {"event": "Stop", "entry": old_hook, "install_id": "codex-old"},
                ),
            ]
        )
        expected = [unrelated, entries[4]]
    elif host == "hermes":
        plugin = tmp_path / "plugins" / "jiuwen_memory"
        entries.extend(
            [
                EntryRef(
                    config,
                    "mcp_servers.jiuwen-memory",
                    {"install_id": "hermes-old", "entry": {"url": "http://old"}},
                    raw="hermes-old",
                ),
                EntryRef(
                    skill,
                    "skills.jiuwen-memory",
                    {"install_id": "hermes-old", "digest": "old"},
                    raw="old",
                    layer="skill",
                ),
                EntryRef(
                    config,
                    "memory.provider",
                    {"provider": "jiuwen_memory", "install_id": "hermes-old"},
                    raw="jiuwen_memory",
                    layer="hook",
                ),
                EntryRef(
                    plugin,
                    "plugin",
                    {"managed": True},
                    raw="jiuwen_memory",
                    layer="hook",
                ),
            ]
        )
        replacements.extend(
            [
                ReplacementItem("mcp", str(config), "jiuwen-memory", {"url": "new"}),
                ReplacementItem("skill", str(skill), "jiuwen-memory", {"digest": "new"}),
                ReplacementItem("hook", str(config), "memory.provider", {"managed": True}),
                ReplacementItem("hook", str(plugin), "jiuwen_memory", {"managed": True}),
            ]
        )
        expected = [unrelated]
    elif host == "dsh":
        record = {
            "install_id": "dsh-old",
            "package": "@jiuwen/dsh-memory",
            "profiles": ["web"],
            "added_profiles": ["web"],
            "service": "local",
        }
        entries.extend(
            [
                EntryRef(
                    config,
                    "dsh-mcp-client.old-memory",
                    {"id": "old-memory", "install_id": "dsh-old", "entry": {}},
                    raw="dsh-old",
                ),
                EntryRef(
                    skill,
                    "skills.jiuwen-memory",
                    {"install_id": "dsh-old", "digest": "old"},
                    raw="old",
                    layer="skill",
                ),
                EntryRef(
                    tmp_path / "jiuwen-memory.json",
                    "plugin",
                    record,
                    raw="@jiuwen/dsh-memory",
                    layer="hook",
                ),
            ]
        )
        replacements.extend(
            [
                ReplacementItem("mcp", str(config), "old-memory", {}),
                ReplacementItem("skill", str(skill), "jiuwen-memory", {"digest": "new"}),
                ReplacementItem(
                    "hook",
                    str(tmp_path / "jiuwen-memory.json"),
                    "@jiuwen/dsh-memory:dsh-old",
                    {"install_id": "dsh-old", "record": record},
                ),
            ]
        )
        expected = [unrelated]
    else:
        name = "jiuwen-memory-11111111"
        entries.extend(
            [
                EntryRef(
                    config,
                    f"mcpServers.{name}",
                    {"name": name, "install_id": "wb-old", "entry": {}},
                    raw=name,
                ),
                EntryRef(
                    skill,
                    "skills.jiuwen-memory",
                    {"install_id": "wb-old", "digest": "old"},
                    raw="old",
                    layer="skill",
                ),
            ]
        )
        replacements.extend(
            [
                ReplacementItem("mcp", str(config), name, {}),
                ReplacementItem("skill", str(skill), "jiuwen-memory", {"digest": "new"}),
            ]
        )
        expected = [unrelated]

    kept = install_module._without_replaced_entries(
        host, entries, tuple(replacements)
    )

    assert kept == expected


def test_dsh_confirmed_replacement_drops_old_entries_from_reused_record(
    home, tmp_path, monkeypatch
):
    from jiuwen_memory_entry.local.hosts import dsh as dsh_module

    root = tmp_path / "dsh"
    profile = root / "profiles" / "web"
    profile.mkdir(parents=True)
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(root))
    monkeypatch.setattr(dsh_module, "_plugin_removed", lambda *_args: True)

    patch = profile / "cordis.patch.yml"
    patch.write_text(
        yaml.safe_dump(
            [{
                "insert": [
                    {
                        "id": "old-memory",
                        "name": "@deepseek-ai/dsh-mcp-client",
                        "config": {
                            "serverName": "jiuwen-memory",
                            "transport": "http",
                            "url": "http://old.example/mcp",
                        },
                    },
                    {"id": "keep-me", "name": "other-plugin"},
                ]
            }],
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    skill = root / "skills" / "jiuwen-memory" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("user-owned dsh skill\n", encoding="utf-8")
    plugin = {
        "install_id": "dsh-0000000000000002",
        "package": "@jiuwen/dsh-memory",
        "profiles": ["web"],
        "added_profiles": ["web"],
        "service": "local",
    }
    (root / "jiuwen-memory.json").write_text(
        json.dumps({"installations": {plugin["install_id"]: plugin}}) + "\n",
        encoding="utf-8",
    )
    instance = install_module.InstanceRef("dsh", str(root.resolve()), profile="web")
    old_mcp = {
        "path": str(patch),
        "section": "dsh-mcp-client.old-memory",
        "layer": "mcp",
        "raw": "dsh-0000000000000002",
        "value": {
            "profile": "web",
            "install_id": plugin["install_id"],
            "id": "old-memory",
            "entry": yaml.safe_load(patch.read_text(encoding="utf-8"))[0]["insert"][0],
            "created_profile": False,
        },
    }
    old_skill = {
        "path": str(skill),
        "section": "skills.jiuwen-memory",
        "layer": "skill",
        "raw": hashlib.sha256(skill.read_bytes()).hexdigest(),
        "value": {
            "install_id": plugin["install_id"],
            "digest": hashlib.sha256(skill.read_bytes()).hexdigest(),
        },
    }
    old_hook = {
        "path": str(root / "jiuwen-memory.json"),
        "section": "plugin",
        "layer": "hook",
        "raw": "@jiuwen/dsh-memory",
        "value": plugin,
    }
    for install_id, created_at, entries in (
        ("dsh-0000000000000001", 1.0, [old_mcp]),
        ("dsh-0000000000000002", 2.0, [old_mcp, old_skill, old_hook]),
    ):
        install_module._write_record(
            home,
            install_module.Installation(
                install_id,
                "dsh",
                install_id,
                Scope(org="local", agent=install_id),
                "default",
                state=install_module.STATE_DISCONNECTED,
                entries=entries,
                created_at=created_at,
                profile="web",
                instance=instance,
                disconnected_profiles=("web",),
            ),
        )

    checked = install_module.replacement_check(home, "dsh", instance)

    assert checked is not None and not checked.known_residual
    assert checked.record_ids == (
        "dsh-0000000000000001",
        "dsh-0000000000000002",
    )
    assert {item.layer for item in checked.items} == {"mcp", "skill", "hook"}
    observed_states = []
    original_step_hosts = install_module.step_hosts

    def observe_step_hosts(home_arg, install_arg, **kwargs):
        observed_states.append(
            install_module.dsh_profile_status(home_arg, instance).state
        )
        return original_step_hosts(home_arg, install_arg, **kwargs)

    monkeypatch.setattr(install_module, "step_hosts", observe_step_hosts)
    result = connect(
        home,
        "dsh",
        profile="web",
        replacements=checked.items,
        replacement_token=checked.token,
        confirm=lambda _text: True,
    )

    assert result.state == "complete", result.message
    assert observed_states == ["installing"]
    stored = install_module._load_install(home, result.install_id)
    assert stored is not None
    assert (stored.state, stored.profile) == (install_module.STATE_CONNECTED, "web")
    assert stored.replacement_record_ids == ()
    assert not any(
        entry.get("section") == "dsh-mcp-client.old-memory"
        for entry in stored.entries
    )
    assert any(
        entry.get("layer") == "mcp"
        and str(entry.get("section", "")).startswith("dsh-mcp-client.jiuwen-memory-")
        for entry in stored.entries
    )
    assert not (home.installs_dir / "dsh-0000000000000001").exists()


def test_dsh_installing_replacement_keeps_disconnected_records_out_of_ownership(tmp_path):
    root = tmp_path / "dsh"
    instance = install_module.InstanceRef("dsh", str(root), profile="web")
    current = install_module.Installation(
        "dsh-current",
        "dsh",
        "dsh-current",
        Scope(org="local", agent="dsh-current"),
        "default",
        state=install_module.STATE_INSTALLING,
        instance=instance,
        replacement_record_ids=("dsh-planned",),
    )
    planned = install_module.Installation(
        "dsh-planned",
        "dsh",
        "dsh-planned",
        Scope(org="local", agent="dsh-planned"),
        "default",
        state=install_module.STATE_DISCONNECTED,
        entries=[{"path": str(root / "profiles/web/cordis.patch.yml")}],
        instance=instance,
    )

    status = install_module.dsh_profile_ownership([current, planned], instance)

    assert (status.state, status.install_ids) == ("installing", ("dsh-current",))

    unexpected = install_module.Installation(
        "dsh-unexpected",
        "dsh",
        "dsh-unexpected",
        Scope(org="local", agent="dsh-unexpected"),
        "default",
        state=install_module.STATE_DISCONNECTED,
        entries=[{"path": str(root / "profiles/web/cordis.patch.yml")}],
        instance=instance,
    )

    status = install_module.dsh_profile_ownership(
        [current, planned, unexpected], instance
    )

    assert (status.state, status.install_ids) == ("installing", ("dsh-current",))


def test_failed_full_replacement_restores_every_layer_and_keeps_old_records(
    home, tmp_path, monkeypatch
):
    codex = tmp_path / "codex"
    codex.mkdir()
    config = codex / "config.toml"
    skill = codex / "skills" / "jiuwen-memory" / "SKILL.md"
    hooks = codex / "hooks.json"
    skill.parent.mkdir(parents=True)
    config.write_text(
        '[mcp_servers.jiuwen-memory]\nurl = "http://old.example/mcp"\n',
        encoding="utf-8",
    )
    skill.write_text("user-owned skill\n", encoding="utf-8")
    hooks.write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [{
                        "type": "command",
                        "command": (
                            "jiuwen-memory hook codex Stop --install "
                            "codex-0000000000000000"
                        ),
                    }]
                }
            }
        )
        + "\n",
        encoding="utf-8",
    )
    old_id = "codex-0000000000000000"
    instance = install_module.InstanceRef("codex", config_root=str(codex.resolve()))
    install_module._write_record(
        home,
        install_module.Installation(
            old_id,
            "codex",
            old_id,
            Scope(org="local", agent=old_id),
            "default",
            state=install_module.STATE_DISCONNECTED,
            instance=instance,
        ),
    )
    checked = install_module.replacement_check(home, "codex", instance)
    assert checked is not None
    before = {path: path.read_bytes() for path in (config, skill, hooks)}
    monkeypatch.setattr(CodexHookWriter, "verify", lambda self, install: False)

    result = connect(
        home,
        "codex",
        replacements=checked.items,
        replacement_token=checked.token,
        confirm=lambda _text: True,
    )

    assert result.state == "incomplete"
    assert {path: path.read_bytes() for path in before} == before
    assert install_module._load_install(home, old_id) is not None


def test_replacement_does_not_resolve_multiple_active_installations(home, tmp_path):
    codex = tmp_path / "codex"
    codex.mkdir()
    (codex / "config.toml").write_text(
        '[mcp_servers.jiuwen-memory]\nurl = "http://old.example/mcp"\n',
        encoding="utf-8",
    )
    instance = install_module.InstanceRef("codex", config_root=str(codex.resolve()))
    for install_id in (
        "codex-0000000000000000",
        "codex-1111111111111111",
    ):
        install_module._write_record(
            home,
            install_module.Installation(
                install_id,
                "codex",
                install_id,
                Scope(org="local", agent=install_id),
                "default",
                state=install_module.STATE_CONNECTED,
                instance=instance,
            ),
        )

    with pytest.raises(install_module.HostConfigConflict, match="multiple active"):
        install_module.replacement_check(home, "codex", instance)


def test_connect_stops_before_host_write_when_service_instance_changes(home, monkeypatch):
    def fail_reload(*_args):
        raise ValidationError("service instance changed during connect")

    monkeypatch.setattr(install_module, "step_reload", fail_reload)

    result = connect(home, "codex", hooks=False)

    assert result.state == "incomplete"
    assert result.message == "service instance changed during connect"
    assert not (Path(os.environ["JIUWEN_CODEX_HOME"]) / "config.toml").exists()


def test_new_host_selects_capture_and_install_identity_through_registry(home, monkeypatch):
    host = "registered-host"
    monkeypatch.setitem(HOSTS, host, replace(
        HOSTS["codex"], name=host, fixed_capture="all", capture_switch="its memory switch",
        install_actor_axis="user",
    ))
    result = connect(home, host, write_host_config=False)
    assert result.state == "complete", result.message
    record = json.loads((home.installs_dir / result.install_id / "install.json").read_text(
        encoding="utf-8",
    ))
    assert "capture" not in record
    assert record["actor"]["user"].startswith(f"{host}-")
    assert not record["actor"]["agent"]
    assert connect(
        home, host, capture="task", write_host_config=False,
    ).state == "incomplete"


def test_connected_dsh_profile_rejects_policy_change_without_rewriting(
    home, tmp_path, monkeypatch
):
    root = tmp_path / "dsh"
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(root))
    install_id = "dsh-0123456789abcdef"
    install_module._write_record(
        home,
        install_module.Installation(
            install_id=install_id,
            host="dsh",
            connector_id=install_id,
            actor=Scope(org="local", agent=install_id),
            project="default",
            state=install_module.STATE_CONNECTED,
            capture="task",
            instance=install_module.InstanceRef("dsh", str(root), profile="desktop"),
        ),
    )

    result = connect(home, "dsh", profile="desktop", capture="off")

    assert result.state == "incomplete"
    assert "requested capture not applied" in result.message
    assert install_module._load_install(home, install_id).capture == "task"
    assert FakeClient.calls == []


def test_connected_dsh_reconnect_repairs_missing_mcp_with_same_token(
    home, tmp_path, monkeypatch
):
    root = tmp_path / "dsh"
    (root / "profiles" / "desktop").mkdir(parents=True)
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(root))

    first = connect(home, "dsh", profile="desktop", confirm=lambda _text: True)

    assert first.state == "complete", first.message
    patch = root / "profiles" / "desktop" / "cordis.patch.yml"
    token_path = home.installs_dir / first.install_id / "token"
    token = token_path.read_bytes()
    assert patch.is_file()
    current = install_module._load_install(home, first.install_id)
    install_module._update_record(home, current, mcp_check="mcp_missing")
    patch.unlink()

    second = connect(home, "dsh", profile="desktop", confirm=lambda _text: True)

    assert second.state == "complete", second.message
    assert second.install_id == first.install_id
    assert patch.is_file()
    assert token_path.read_bytes() == token
    assert len(list(home.installs_dir.glob("*/install.json"))) == 1
    assert install_module._load_install(home, first.install_id).mcp_check == "verified"


def test_dsh_reconnect_replaces_removed_local_install_and_transfers_skill(
    home, tmp_path, monkeypatch
):
    root = tmp_path / "dsh"
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(root))
    patch = root / "profiles" / "desktop" / "cordis.patch.yml"
    patch.parent.mkdir(parents=True)
    user_patch = {"id": "user", "name": "user-plugin"}
    patch.write_text(yaml.safe_dump([user_patch]), encoding="utf-8")
    skill = root / "skills" / "jiuwen-memory" / "SKILL.md"
    first = connect(home, "dsh", profile="desktop", confirm=lambda _: True)
    assert first.state == "complete", first.message
    assert skill.is_file()
    (home.installs_dir / first.install_id).rename(tmp_path / "old-install")

    second = connect(home, "dsh", profile="desktop", confirm=lambda _: True)

    assert second.state == "complete", second.message
    assert second.install_id != first.install_id
    existing, managed = yaml.safe_load(patch.read_bytes())
    assert existing == user_patch
    (plugin,) = managed["insert"]
    assert plugin["config"]["env"]["JIUWEN_MEMORY_INSTALL"] == second.install_id
    assert not disconnect(home, second.install_id)
    assert yaml.safe_load(patch.read_bytes()) == [user_patch]
    assert not skill.exists()
    assert not skill.with_name(".jiuwen-memory.json").exists()


def _connect_dsh(home, *, hooks=True):
    return connect(home, "dsh", profile="desktop", hooks=hooks, confirm=lambda _: True)


def test_dsh_missing_launcher_blocks_only_explicit_hook_before_writes(
    home, dsh, monkeypatch,
):
    from jiuwen_memory_entry.local.hosts import registry

    monkeypatch.setattr(registry, "agent_executable", lambda *_names: None)

    result = connect(
        home, "dsh", profile="desktop", hooks=True, confirm=lambda _: True,
    )

    assert result.state == "incomplete"
    assert result.issue == "launcher_unavailable"
    assert not (dsh.root / "profiles/desktop/cordis.patch.yml").exists()
    assert not dsh.marker.exists()


def test_dsh_missing_launcher_keeps_mcp_and_skill_available(home, dsh, monkeypatch):
    from jiuwen_memory_entry.local.hosts import registry

    monkeypatch.setattr(registry, "agent_executable", lambda *_names: None)

    result = connect(
        home, "dsh", profile="desktop", confirm=lambda _: True,
    )

    assert result.state == "complete"
    stored = _load_install(home, result.install_id)
    assert stored is not None
    assert stored.hooks is False
    assert {entry["layer"] for entry in stored.entries} == {"mcp", "skill"}


def test_registered_hook_writers_declare_unavailable_reason(home, monkeypatch):
    from jiuwen_memory_entry.local.hosts import HostInstall as InstalledHost
    from jiuwen_memory_entry.local.hosts import LauncherUnavailableError, registry

    monkeypatch.setattr(registry, "agent_executable", lambda *_names: None)
    install = InstalledHost("contract", "dsh", "contract", "default")
    for host, spec in HOSTS.items():
        if spec.hook_writer is not None:
            writer = spec.hook_writer()
            assert isinstance(writer.unavailable_code, str)
            unavailable = install_module._hook_unavailable_error(writer, install)
            if host == "dsh":
                assert isinstance(unavailable, LauncherUnavailableError)
            elif host == "workbuddy":
                assert isinstance(unavailable, ValidationError)
            else:
                assert unavailable is None


def test_workbuddy_hook_unavailable_is_not_reported_as_launcher_missing(
    home, tmp_path, monkeypatch,
):
    community = tmp_path / "workbuddy"
    community.mkdir()
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(community))

    rejected = connect(
        home,
        "workbuddy",
        edition="community",
        hooks=True,
        confirm=lambda _: True,
    )

    assert rejected.state == "incomplete"
    assert rejected.issue != "launcher_unavailable"
    assert rejected.message == "workbuddy hook is not available"
    assert not (community / "mcp.json").exists()

    installed = connect(
        home,
        "workbuddy",
        edition="community",
        hooks=False,
        confirm=lambda _: True,
    )
    assert installed.state == "complete", installed.message
    before = (community / "mcp.json").read_bytes()

    disabled = set_hooks(
        home,
        installed.install_id,
        True,
        confirm=lambda _: True,
    )

    assert disabled.state == "incomplete"
    assert disabled.issue != "launcher_unavailable"
    assert disabled.message == "workbuddy hook is not available"
    assert (community / "mcp.json").read_bytes() == before


def test_unsupported_host_does_not_read_launcher_overrides(home, monkeypatch):
    monkeypatch.setattr(
        scan_module,
        "load_scan_grant",
        lambda _home: pytest.fail("unsupported host must not read launcher overrides"),
    )

    result = install_module._install_launcher_override(
        home,
        install_module.InstanceRef("workbuddy", str(home.root.parent)),
    )

    assert result == ""


def test_dsh_hook_preflight_receives_candidate_launcher_override(
    home, dsh, tmp_path, monkeypatch,
):
    from jiuwen_memory_entry.local.hosts import registry

    launcher = tmp_path / "bin" / "dsh"
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launcher.chmod(0o755)
    key = instance_key(
        "dsh",
        {"config_root": str(dsh.root.resolve()), "profile": "desktop"},
    )
    scan_module.save_scan_grant(
        home,
        scan_module.ScanGrant(
            allowed=True,
            launcher_overrides={key: str(launcher)},
        ),
    )
    monkeypatch.setattr(registry, "agent_executable", lambda *_names: None)
    seen = []

    def unavailable(install):
        seen.append(install.launcher_override)
        return False

    monkeypatch.setattr(DshHookWriter, "available", staticmethod(unavailable))

    result = connect(
        home, "dsh", profile="desktop", hooks=True, confirm=lambda _: True,
    )

    assert result.state == "incomplete"
    assert result.issue == "launcher_unavailable"
    assert seen == [str(launcher.resolve())]
    assert not (dsh.root / "profiles/desktop/cordis.patch.yml").exists()
    assert not dsh.marker.exists()


def test_host_install_binds_dsh_launcher_to_the_exact_instance(home, dsh, tmp_path):
    launcher = tmp_path / "bin" / "dsh"
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launcher.chmod(0o755)
    key = instance_key(
        "dsh",
        {"config_root": str(dsh.root.resolve()), "profile": "desktop"},
    )
    scan_module.save_scan_grant(
        home,
        scan_module.ScanGrant(
            allowed=True,
            launcher_overrides={key: str(launcher)},
        ),
    )
    install = install_module.Installation(
        "dsh-bound-launcher",
        "dsh",
        "dsh-bound-launcher",
        Scope(org="local", agent="dsh-bound-launcher"),
        "default",
        profile="desktop",
        instance=install_module.InstanceRef(
            "dsh",
            str(dsh.root.resolve()),
            profile="desktop",
        ),
    )

    host_install = install_module._host_install(home, install)

    assert host_install.launcher_override == str(launcher.resolve())


def _retire_dsh(home, tmp_path):
    first = _connect_dsh(home)
    assert first.state == "complete", first.message
    (home.installs_dir / first.install_id).rename(tmp_path / "old-install")
    return first.install_id


def _assert_dsh_owner(home, dsh, install_id):
    stored = install_module._load_install(home, install_id)
    assert stored.state == install_module.STATE_CONNECTED
    assert {e["layer"] for e in stored.entries} == {"mcp", "skill", "hook"}
    launch = install_module._host_install(home, stored)
    assert HOSTS["dsh"].mcp_writer().verify(launch)
    assert HOSTS["dsh"].skill_writer().verify(launch)
    assert DshHookWriter.verify(launch)
    manifest = dsh.root / "skills/jiuwen-memory/.jiuwen-memory.json"
    assert json.loads(manifest.read_bytes())["install_ids"] == [install_id]
    assert set(json.loads(dsh.marker.read_bytes())["installations"]) == {install_id}


def test_dsh_connect_competing_service_homes_keep_one_owner(home, tmp_path, monkeypatch, dsh):
    other = MemoryHome(tmp_path / "other")
    init_home(other, document_root=tmp_path / "other-docs", model=MODEL)
    ready = threading.Barrier(2)
    monkeypatch.setattr(install_module, "check_bridge", lambda *_: ready.wait(timeout=5))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_connect_dsh, (home, other)))

    assert sorted(r.state for r in results) == ["complete", "incomplete"], results
    (winner, ok), (loser, failed) = sorted(
        zip((home, other), results, strict=True), key=lambda pair: pair[1].state
    )
    assert failed.issue == "host_config_conflict"
    assert not install_module._load_install(loser, failed.install_id).entries
    assert not disconnect(loser, failed.install_id)
    _assert_dsh_owner(winner, dsh, ok.install_id)


def test_dsh_failed_desktop_handover_preserves_concurrent_web_connect(
    home, tmp_path, monkeypatch, dsh
):
    old_id = _retire_dsh(home, tmp_path)
    (dsh.root / "profiles/web").mkdir()
    written, release = threading.Event(), threading.Event()
    verify = DshHookWriter.verify

    def verify_hook(install):
        if install.profile == "web":
            return verify(install)
        written.set()
        assert release.wait(timeout=5)
        return False

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(DshHookWriter, "verify", staticmethod(verify_hook))
        desktop = pool.submit(_connect_dsh, home)
        try:
            assert written.wait(timeout=5)
            web = connect(home, "dsh", profile="web", hooks=True, confirm=lambda _: True)
        finally:
            release.set()
        failed = desktop.result(timeout=5)

    assert web.state == "complete", web.message
    assert failed.state == "incomplete" and "did not verify" in failed.message
    stored = install_module._load_install(home, failed.install_id)
    assert {e["layer"] for e in stored.entries} == {"mcp", "skill"}
    assert set(json.loads(dsh.marker.read_bytes())["installations"]) == {old_id, web.install_id}
    assert not dsh.removed
    retried = _connect_dsh(home)
    assert retried.state == "complete" and retried.install_id == failed.install_id
    assert not disconnect(home, retried.install_id)
    assert dsh.removed == ["desktop"]
    _assert_dsh_owner(home, dsh, web.install_id)


def test_dsh_hook_reconnect_hands_over_removed_local_install(home, tmp_path, dsh):
    first_id = _retire_dsh(home, tmp_path)
    assert dsh.installed["desktop"] is True

    second = _connect_dsh(home)

    assert second.state == "complete", second.message
    assert second.install_id != first_id
    records = json.loads(dsh.marker.read_bytes())["installations"]
    assert set(records) == {second.install_id}
    assert records.get(second.install_id, {}).get("added_profiles") == ["desktop"]
    assert not disconnect(home, second.install_id)
    assert dsh.installed["desktop"] is False
    assert not dsh.marker.exists()


def test_dsh_default_reconnect_cleans_retired_hook_for_later_enable(home, tmp_path, dsh):
    _retire_dsh(home, tmp_path)

    second = _connect_dsh(home, hooks=False)
    assert second.state == "complete", second.message
    assert dsh.installed["desktop"] is False
    assert not dsh.marker.exists()

    assert not disconnect(home, second.install_id)
    third = _connect_dsh(home)
    assert third.state == "complete", third.message
    assert dsh.installed["desktop"] is True


@pytest.fixture(name="failed_cleanup")
def _failed_cleanup_fixture(home, tmp_path, dsh):
    _retire_dsh(home, tmp_path)

    dsh.allow_remove = False
    failed = _connect_dsh(home, hooks=False)
    assert failed.state == "incomplete"
    assert "could not remove retired dsh hook configuration" in failed.message
    assert dsh.installed["desktop"] is True
    assert dsh.marker.is_file()
    return failed.install_id


def test_dsh_reconnect_retries_retired_cleanup(home, dsh, failed_cleanup):
    dsh.allow_remove = True
    retried = _connect_dsh(home, hooks=False)
    assert retried.state == "complete", retried.message
    assert retried.install_id == failed_cleanup
    assert dsh.installed["desktop"] is False
    assert not dsh.marker.exists()


def test_dsh_default_reconnect_cleanup_failure_then_disconnect(home, dsh, failed_cleanup, capsys):
    code = cli.main(["disconnect", failed_cleanup, "--home", str(home.root)])
    out = capsys.readouterr().out
    assert code == 1
    assert "cleanup incomplete" in out
    assert "modified by user" not in out
    assert os.path.normcase(str(dsh.marker)) in out
    assert dsh.marker.is_file()

    dsh.allow_remove = True
    assert cli.main(["disconnect", failed_cleanup, "--home", str(home.root)]) == 0
    assert dsh.installed["desktop"] is False
    assert not dsh.marker.exists()

    reconnected = _connect_dsh(home)
    assert reconnected.state == "complete", reconnected.message
    assert dsh.installed["desktop"] is True


@pytest.mark.parametrize("action", ["disconnect", "disable"])
def test_dsh_cleans_retired_hook_in_recorded_config_root(
    home, monkeypatch, dsh, failed_cleanup, action
):
    other_root = dsh.root.with_name("other-dsh")
    (other_root / "profiles" / "desktop").mkdir(parents=True)
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(other_root))
    dsh.allow_remove = True

    if action == "disconnect":
        assert not disconnect(home, failed_cleanup)
    else:
        assert install_module.set_hooks(home, failed_cleanup, False).state == "complete"
    assert dsh.installed["desktop"] is False
    assert not dsh.marker.exists()

    monkeypatch.setenv("JIUWEN_DSH_HOME", str(dsh.root))
    reconnected = _connect_dsh(home)
    assert reconnected.state == "complete", reconnected.message


@pytest.mark.parametrize("retry", ["connect", "disconnect"])
def test_dsh_cleanup_after_failed_hook_verification(home, tmp_path, monkeypatch, dsh, retry):
    _retire_dsh(home, tmp_path)
    dsh.installed["desktop"] = False
    dsh.allow_remove = False
    with monkeypatch.context() as patch:
        patch.setattr(DshHookWriter, "verify", staticmethod(lambda _inst: False))
        failed = _connect_dsh(home)
    assert failed.state == "incomplete"
    assert dsh.installed["desktop"] is True
    assert set(json.loads(dsh.marker.read_bytes())["installations"]) == {failed.install_id}
    if retry == "connect":
        assert _connect_dsh(home, hooks=False).state == "incomplete"
        dsh.allow_remove = True
        retried = _connect_dsh(home, hooks=False)
        assert retried.state == "complete", retried.message
    else:
        dsh.allow_remove = True
        assert not disconnect(home, failed.install_id)
    assert dsh.installed["desktop"] is False
    assert not dsh.marker.exists()
    if retry == "disconnect":
        assert _connect_dsh(home).state == "complete"


@pytest.mark.parametrize("home", ["my memory home"], indirect=True)
def test_dsh_hook_disable_and_cli_retry_with_spaced_home(home, tmp_path, monkeypatch, dsh, capsys):
    _retire_dsh(home, tmp_path)
    taken = _connect_dsh(home)
    assert taken.state == "complete", taken.message

    dsh.allow_remove = False
    disabled = install_module.set_hooks(home, taken.install_id, False)
    assert disabled.state == "incomplete"
    assert install_module.select_install(home, "dsh", install_id=taken.install_id).hooks

    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(home.root))
    code = cli.main(["disconnect", taken.install_id])
    out = capsys.readouterr().out
    assert code == 1
    assert "cleanup incomplete" in out
    assert "modified by user" not in out
    assert f"--home '{home.root}'" in out or f'--home "{home.root}"' in out

    dsh.allow_remove = True
    assert cli.main(["disconnect", taken.install_id, "--home", str(home.root)]) == 0
    assert not dsh.marker.exists()


def test_dsh_missing_marker_retries_without_uninstalling(home, dsh):
    from jiuwen_memory_entry.local.portal_agents import PortalAgentConnections, run_action

    first = _connect_dsh(home)
    assert first.state == "complete"
    dsh.marker.unlink()

    result = run_action(home, "disconnect", first.install_id)
    assert result["issues"] == ["cleanup_incomplete"]
    assert dsh.removed == []
    manager = PortalAgentConnections(home, lambda *_: True)
    cards = manager.request({"action": "status"}, None)["clients"]
    card = next(c for c in cards if c["host"] == "dsh" and c["variant"] == "desktop")
    assert not card.get("conflict") and card["target"]
    command = ["jiuwen-memory", "disconnect", first.install_id, "--home", str(home.root)]

    dsh.installed["desktop"] = None  # Plugin query failed.
    assert cli.main(command[1:]) == 1
    dsh.installed["desktop"] = False  # Removed in DSH.
    assert cli.main(command[1:]) == 0
    assert dsh.removed == []
    retry = _connect_dsh(home)
    assert retry.state == "complete" and dsh.installed["desktop"]


def test_dsh_connected_card_ignores_old_disconnected_records(home, dsh):
    from jiuwen_memory_entry.local.portal_catalog import client_cards

    current = _connect_dsh(home)
    stored = install_module._load_install(home, current.install_id)
    old = replace(
        stored,
        install_id="dsh-0000000000000000",
        state=install_module.STATE_DISCONNECTED,
        entries=stored.entries[:1],
        created_at=1.0,
        replacement_record_ids=(),
    )
    install_module._write_record(home, old)
    cards = client_cards({}, [stored, old])
    card = next(item for item in cards if item.get("target") == current.install_id)
    assert card["status"] == "connected"
    assert card["target"] == current.install_id
    assert "cleanup_target" not in card and "cleanup_count" not in card


def test_dsh_record_cleanup_uses_recorded_disabled_hook_policy(home, dsh):
    current = _connect_dsh(home, hooks=False)
    assert current.state == "complete", current.message
    stored = install_module._load_install(home, current.install_id)
    old = replace(
        stored,
        install_id="dsh-0000000000000000",
        state=install_module.STATE_DISCONNECTED,
        entries=stored.entries[:1],
        created_at=1.0,
        replacement_record_ids=(),
    )
    install_module._write_record(home, old)

    planned = install_module.dsh_record_cleanup_plan(home, current.install_id)

    assert planned is not None
    failed = install_module.cleanup_dsh_records(
        home,
        current.install_id,
        planned.record_ids,
        planned.token,
    )
    assert failed == ()
    assert not (home.installs_dir / old.install_id).exists()
    assert install_module._load_install(home, current.install_id).state == (
        install_module.STATE_CONNECTED
    )


def test_cli_dsh_record_cleanup_requires_interactive_confirmation(home, dsh, monkeypatch):
    current = _connect_dsh(home)
    stored = install_module._load_install(home, current.install_id)
    old = replace(
        stored,
        install_id="dsh-0000000000000001",
        state=install_module.STATE_DISCONNECTED,
        entries=stored.entries[:1],
        created_at=1.0,
        replacement_record_ids=(),
    )
    install_module._write_record(home, old)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")

    assert cli.main(["cleanup", current.install_id, "--home", str(home.root)]) == 1
    assert (home.installs_dir / old.install_id).exists()

    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    assert cli.main(["cleanup", current.install_id, "--home", str(home.root)]) == 0
    assert not (home.installs_dir / old.install_id).exists()
    assert install_module._load_install(home, current.install_id).state == (
        install_module.STATE_CONNECTED
    )


@pytest.mark.parametrize("preinstalled", [False, True])
def test_dsh_clean_reinstall_can_disconnect_and_reconnect(home, tmp_path, dsh, preinstalled):
    dsh.installed["desktop"] = preinstalled
    first = _connect_dsh(home)
    assert first.state == "complete"
    dsh.root.rename(tmp_path / "previous-dsh")
    kept = disconnect(home, first.install_id)
    assert [e.cleanup_status for e in kept] == ([] if preinstalled else ["incomplete"])
    assert not dsh.root.exists()
    stored = install_module._load_install(home, first.install_id)
    assert stored.state == install_module.STATE_DISCONNECTED
    (dsh.root / "profiles" / "desktop").mkdir(parents=True)
    dsh.installed["desktop"] = False
    assert not disconnect(home, first.install_id)
    assert not dsh.removed
    assert _connect_dsh(home).state == "complete"


@pytest.mark.parametrize("layer", ["hook", "mcp"])
def test_dsh_disconnect_retries_only_the_locked_layer(home, dsh, monkeypatch, layer):
    first = _connect_dsh(home)
    assert first.state == "complete"
    lock = "jiuwen-memory.json.lock" if layer == "hook" else "jiuwen-memory-mcp.lock"
    monkeypatch.setattr(
        "jiuwen_memory_entry.local.hosts.dsh.file_lock", lambda path, **_kw: file_lock(path)
    )
    with file_lock(dsh.root / lock):
        kept = disconnect(home, first.install_id)
    assert [(e.layer, e.cleanup_status) for e in kept] == [(layer, "incomplete")]
    stored = install_module._load_install(home, first.install_id)
    assert stored.state == install_module.STATE_DISCONNECTED
    assert (dsh.root / "profiles/desktop/cordis.patch.yml").exists() == (layer == "mcp")
    assert not disconnect(home, first.install_id)
    assert dsh.removed == ["desktop"]


def test_dsh_corrupt_plugin_record_does_not_abort_disconnect(home, dsh, failed_cleanup):
    dsh.marker.write_text("{corrupt", encoding="utf-8")
    kept = disconnect(home, failed_cleanup)
    assert len(kept) == 1 and kept[0].path == dsh.marker
    stored = install_module._load_install(home, failed_cleanup)
    assert stored.state == install_module.STATE_DISCONNECTED

    dsh.marker.unlink()
    dsh.allow_remove = True
    assert not disconnect(home, failed_cleanup)
    assert not dsh.marker.exists()


def test_dsh_unreadable_record_retry_preserves_preinstalled_plugin(
    home, tmp_path, dsh
):
    dsh.installed["desktop"] = True
    _retire_dsh(home, tmp_path)
    record_file = dsh.marker
    original_record = record_file.read_bytes()

    record_file.write_text("{corrupt", encoding="utf-8")
    failed = _connect_dsh(home, hooks=False)
    assert failed.state == "incomplete"
    kept = disconnect(home, failed.install_id)
    assert len(kept) == 1 and kept[0].path == record_file

    record_file.write_bytes(original_record)
    assert not disconnect(home, failed.install_id)
    assert dsh.removed == []
    assert dsh.installed["desktop"] is True
    assert not record_file.exists()


def test_dsh_takeover_disconnect_retry_preserves_current_record_when_unreadable(
    home, tmp_path, dsh, capsys
):
    _retire_dsh(home, tmp_path)

    taken = _connect_dsh(home)
    assert taken.state == "complete", taken.message
    record_file = dsh.marker
    saved_record = record_file.read_bytes()

    record_file.write_text("{corrupt", encoding="utf-8")
    dsh.allow_remove = False
    assert cli.main(["disconnect", taken.install_id, "--home", str(home.root)]) == 1
    assert capsys.readouterr().out.count("jiuwen-memory disconnect") == 1
    stored = install_module._load_install(home, taken.install_id)
    sections = {entry.get("section") for entry in stored.entries if entry.get("layer") == "hook"}
    assert sections == {"plugin", "retired_plugin"}

    record_file.write_bytes(saved_record)
    dsh.allow_remove = True
    assert cli.main(["disconnect", taken.install_id, "--home", str(home.root)]) == 0
    assert dsh.installed["desktop"] is False
    assert not record_file.exists()


def test_set_hooks_repeat_enable_partial_write_error_keeps_and_cleans_side_effect(
    home, dsh
):
    (dsh.root / "profiles" / "web").mkdir(parents=True)
    dsh.installed["desktop"] = True
    dsh.installed["web"] = False

    first = _connect_dsh(home)
    assert first.state == "complete", first.message
    dsh.installed["desktop"] = False
    dsh.allow_remove = False

    dsh.allow_web_add = False
    # Force merge across both profiles to trigger PartialHostWriteError on repeat enable.
    stored = install_module._load_install(home, first.install_id)  # pylint: disable=protected-access
    multi_instance = replace(stored.instance, profile="") if stored.instance else None
    install_module._write_record(  # pylint: disable=protected-access
        home, replace(stored, profile="", instance=multi_instance)
    )

    result = install_module.set_hooks(home, first.install_id, True, confirm=lambda _: True)
    assert result.state == "incomplete"
    assert dsh.installed["desktop"] is True
    records = json.loads(dsh.marker.read_bytes())["installations"]
    assert "desktop" in records.get(first.install_id, {}).get("added_profiles", [])

    dsh.allow_remove = True
    assert not disconnect(home, first.install_id)
    assert dsh.installed["desktop"] is False
    assert not dsh.marker.exists()


def test_custom_host_retired_cleaner_port_and_cli_without_host_branches(
    home, tmp_path, monkeypatch, capsys
):
    from unittest.mock import Mock

    from jiuwen_memory_entry.local.hosts.registry import HostSpec

    marker = tmp_path / "custom-host" / "retired.json"
    marker.parent.mkdir()
    marker.write_text("{}", encoding="utf-8")
    writer = Mock()
    writer.merge.return_value = [EntryRef(marker.with_name("mcp.json"), "mcp", {})]
    writer.verify.return_value = True
    writer.rollback.return_value = []
    pending = EntryRef(
        marker, "retired_plugin", {}, layer="hook", cleanup_status="incomplete"
    )
    cleaner = Mock()
    cleaner.cleanup_retired.return_value = [pending]

    def cleanup(_install, _entries, *, root):
        assert root == marker.parent
        if not cleaner.cleanup_retired.return_value:
            marker.unlink()
        return cleaner.cleanup_retired.return_value

    cleaner.cleanup_on_disconnect.side_effect = cleanup
    plain = HostSpec(
        "plainhost", HOSTS["dsh"].capabilities, lambda: writer,
        instance=lambda **_kw: {"config_root": str(marker.parent)},
    )
    custom = replace(
        plain, name="customhost", hook_writer=lambda: writer, retired_cleaner=lambda: cleaner,
    )
    monkeypatch.setitem(HOSTS, plain.name, plain)
    monkeypatch.setitem(HOSTS, custom.name, custom)

    plain_ok = connect(home, "plainhost", hooks=False, confirm=lambda _: True)
    assert plain_ok.state == "complete", plain_ok.message
    assert cli.main(["disconnect", plain_ok.install_id, "--home", str(home.root)]) == 0

    failed = connect(home, "customhost", hooks=False, confirm=lambda _: True)
    assert failed.state == "incomplete"
    cleaner.cleanup_retired.assert_called_once()

    assert cli.main(["disconnect", failed.install_id, "--home", str(home.root)]) == 1
    out = capsys.readouterr().out
    assert "cleanup incomplete" in out
    assert "modified by user" not in out

    cleaner.cleanup_retired.return_value = []
    assert cli.main(["disconnect", failed.install_id, "--home", str(home.root)]) == 0
    assert not marker.exists()


def test_dsh_repeat_enable_verify_and_remove_failure_stays_synced(
    home, monkeypatch, dsh
):
    dsh.installed["desktop"] = True
    first = _connect_dsh(home)
    assert first.state == "complete", first.message
    dsh.installed["desktop"] = False
    dsh.allow_remove = False

    monkeypatch.setattr(DshHookWriter, "verify", staticmethod(lambda _inst: False))
    result = install_module.set_hooks(home, first.install_id, True, confirm=lambda _: True)
    assert result.state == "incomplete"

    dsh.allow_remove = True
    assert not disconnect(home, first.install_id)
    assert dsh.installed["desktop"] is False
    assert not dsh.marker.exists()


def test_jiuwenswarm_repeat_connect_preserves_original_previous_on_disconnect(
    home, tmp_path, monkeypatch
):
    config = tmp_path / "swarm.yaml"
    previous = dict(connection="local", install_id="user-prev-id", project="user-prev-project")
    original = {"memory": {"builtin": {"jiuwen": previous}}}
    config.write_text(yaml.safe_dump(original), encoding="utf-8")
    monkeypatch.setenv("JIUWEN_SWARM_CONFIG", str(config))

    first = connect(home, "jiuwenswarm", confirm=lambda _: True)
    assert first.state == "complete", first.message
    second = connect(home, "jiuwenswarm", confirm=lambda _: True)
    assert second.state == "complete", second.message
    assert second.install_id == first.install_id

    assert not disconnect(home, first.install_id)
    assert yaml.safe_load(config.read_text(encoding="utf-8")) == original


def test_dsh_hook_verify_failure_keeps_inherited_plugin(home, tmp_path, monkeypatch, dsh):
    _retire_dsh(home, tmp_path)
    before_json = dsh.marker.read_bytes()

    monkeypatch.setattr(DshHookWriter, "verify", staticmethod(lambda _inst: False))
    second = _connect_dsh(home)

    assert second.state == "incomplete"
    assert dsh.removed == []
    assert dsh.installed["desktop"] is True
    assert dsh.marker.read_bytes() == before_json


def test_set_hooks_repeat_enable_verify_failure_keeps_existing_record(
    home, monkeypatch, dsh
):
    first = _connect_dsh(home)
    assert first.state == "complete", first.message
    record_file = dsh.marker
    before_json = record_file.read_bytes()
    dsh.installed["desktop"] = False

    monkeypatch.setattr(DshHookWriter, "verify", staticmethod(lambda _inst: False))
    result = install_module.set_hooks(home, first.install_id, True, confirm=lambda _: True)

    assert result.state == "incomplete"
    assert dsh.removed == ["desktop"]
    assert dsh.installed["desktop"] is False
    assert record_file.read_bytes() == before_json


@pytest.fixture(name="workbuddy_stale_env")
def _workbuddy_stale_env_fixture(home, tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import HostInstall
    from jiuwen_memory_entry.local.hosts.skill import MemorySkillWriter
    from jiuwen_memory_entry.local.hosts.workbuddy import WorkBuddyMcpWriter

    root = tmp_path / "workbuddy"
    root.mkdir()
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(root))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(tmp_path / "codebuddy"))
    interpreter = home.interpreter_file.read_text(encoding="utf-8").strip()
    writer = WorkBuddyMcpWriter()
    skill_writer = MemorySkillWriter()

    old_ids = ("workbuddy-0000000000000000", "workbuddy-1111111111111111")
    for old_id in old_ids:
        (home.installs_dir / old_id).mkdir(parents=True)
        old = HostInstall(
            old_id, "workbuddy", old_id, "default",
            edition="community", interpreter=interpreter,
            memory_home=str(home.root.resolve()),
        )
        writer.merge(old)
        skill_writer.merge(old)
    for old_id in old_ids:
        (home.installs_dir / old_id).rmdir()
    return root, old_ids, writer


def test_workbuddy_disconnect_restores_only_the_selected_edition(home, tmp_path, monkeypatch):
    community = tmp_path / "workbuddy"
    enterprise = tmp_path / "codebuddy"
    community.mkdir()
    enterprise.mkdir()
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(community))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(enterprise))
    (community / "USER.md").touch()
    hidden_config = enterprise / ".mcp.json"
    original = b'{"mcpServers": {"other": {"command": "keep"}}}'
    hidden_config.write_bytes(original)
    config = enterprise / "mcp.json"
    before = b'{\n  "mcpServers": {"fallback": {"command": "keep"}}\n}\n'
    config.write_bytes(before)

    first = connect(home, "workbuddy", edition="community", confirm=lambda _: True)
    second = connect(home, "workbuddy", edition="enterprise", confirm=lambda _: True)
    assert first.state == second.state == "complete"
    assert first.install_id != second.install_id
    assert first.install_id in (community / "mcp.json").read_text(encoding="utf-8")
    assert second.install_id in config.read_text(encoding="utf-8")
    assert hidden_config.read_bytes() == original

    assert not disconnect(home, first.install_id)
    assert _load_install(home, first.install_id).state == "disconnected"
    assert _load_install(home, second.install_id).state == "connected"
    assert not (community / "mcp.json").exists()
    assert second.install_id in config.read_text(encoding="utf-8")
    assert not disconnect(home, second.install_id)
    assert hidden_config.read_bytes() == original
    assert config.read_bytes() == before


def test_workbuddy_reconnect_cleans_multiple_removed_installs_and_transfers_skill(
    home, workbuddy_stale_env
):
    root, _old_ids, _writer = workbuddy_stale_env
    mcp_path = root / "mcp.json"
    assert len(json.loads(mcp_path.read_text(encoding="utf-8"))["mcpServers"]) == 2
    current = connect(home, "workbuddy", edition="community", confirm=lambda _: True)

    assert current.state == "complete", current.message
    _assert_workbuddy_recovery(home, root, current.install_id)


def _assert_workbuddy_recovery(home, root, install_id):
    mcp_path = root / "mcp.json"
    skill = root / "skills" / "jiuwen-memory" / "SKILL.md"
    servers = json.loads(mcp_path.read_text(encoding="utf-8"))["mcpServers"]
    assert len(servers) == 1
    (server_entry,) = servers.values()
    assert server_entry["env"]["JIUWEN_MEMORY_INSTALL"] == install_id
    manifest = json.loads(skill.with_name(".jiuwen-memory.json").read_text(encoding="utf-8"))
    assert manifest["install_ids"] == [install_id]

    assert not disconnect(home, install_id)
    assert json.loads(mcp_path.read_text(encoding="utf-8"))["mcpServers"] == {}
    assert not skill.exists()
    assert not skill.with_name(".jiuwen-memory.json").exists()


def test_workbuddy_retry_merges_retired_install_ids_for_skill_cleanup(
    home, workbuddy_stale_env
):
    root, (_first_id, second_id), writer = workbuddy_stale_env
    skill = root / "skills" / "jiuwen-memory" / "SKILL.md"
    mcp_path = root / "mcp.json"
    second_key = writer._server_name_for_id(second_id)  # pylint: disable=protected-access
    mcp_data = json.loads(mcp_path.read_text(encoding="utf-8"))
    second = mcp_data["mcpServers"].get(second_key)
    assert second is not None
    del second["env"]["JIUWEN_MEMORY_HOME"]
    mcp_path.write_text(json.dumps(mcp_data), encoding="utf-8")
    original_skill = skill.read_bytes()
    skill.write_bytes(b"user edited\n")

    first_try = connect(home, "workbuddy", edition="community", confirm=lambda _: True)
    assert first_try.state == "incomplete" and first_try.issue == "skill_config_conflict"

    skill.write_bytes(original_skill)
    mcp_data = json.loads(mcp_path.read_text(encoding="utf-8"))
    second = mcp_data["mcpServers"].get(second_key)
    assert second is not None
    second["env"]["JIUWEN_MEMORY_HOME"] = str(home.root.resolve())
    mcp_path.write_text(json.dumps(mcp_data), encoding="utf-8")

    retried = connect(home, "workbuddy", edition="community", confirm=lambda _: True)
    assert retried.state == "complete", retried.message
    manifest = json.loads(skill.with_name(".jiuwen-memory.json").read_text(encoding="utf-8"))
    assert manifest["install_ids"] == [retried.install_id]
    assert not disconnect(home, retried.install_id)
    assert not skill.exists()
    assert not skill.with_name(".jiuwen-memory.json").exists()


def test_workbuddy_reconnect_cleans_removed_local_install_and_transfers_skill(
    home, tmp_path, monkeypatch
):
    root = tmp_path / "workbuddy"
    root.mkdir()
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(root))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(tmp_path / "codebuddy"))
    skill = root / "skills" / "jiuwen-memory" / "SKILL.md"

    first = connect(home, "workbuddy", edition="community", confirm=lambda _: True)
    assert first.state == "complete", first.message
    assert skill.is_file()
    (home.installs_dir / first.install_id).rename(tmp_path / "old-workbuddy")

    second = connect(home, "workbuddy", edition="community", confirm=lambda _: True)

    assert second.state == "complete", second.message
    assert second.install_id != first.install_id
    _assert_workbuddy_recovery(home, root, second.install_id)


def test_workbuddy_confirmed_replacement_keeps_dead_registration_out_of_plan(
    home, tmp_path, monkeypatch
):
    from jiuwen_memory_entry.local.hosts import HostInstall
    from jiuwen_memory_entry.local.hosts.workbuddy import WorkBuddyMcpWriter

    root = tmp_path / "workbuddy"
    root.mkdir()
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(root))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(tmp_path / "codebuddy"))
    local_app_data = tmp_path / "localappdata"
    if os.name == "nt":
        monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
        legacy_home = local_app_data / "jiuwen-memory"
    else:
        monkeypatch.setenv("HOME", str(tmp_path))
        legacy_home = tmp_path / ".jiuwen-memory"
    legacy_home.mkdir(parents=True)
    old = HostInstall(
        "workbuddy-0000000000000000",
        "workbuddy",
        "connector",
        "project",
        interpreter=sys.executable,
        memory_home=str(legacy_home),
        edition="community",
        scope="user",
    )
    writer = WorkBuddyMcpWriter()
    writer.merge(old)
    path = root / "mcp.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    dead_name = next(name for name in data["mcpServers"] if name.startswith("jiuwen-memory-"))
    data["mcpServers"]["jiuwen-memory"] = {"url": "http://old.example/mcp"}
    data["mcpServers"]["other"] = {"command": "keep"}
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    instance = install_module.InstanceRef(
        "workbuddy",
        config_root=str(root.resolve()),
        edition="community",
        scope="user",
    )

    checked = install_module.replacement_check(home, "workbuddy", instance)

    assert checked is not None and not checked.known_residual
    assert [(item.layer, item.name) for item in checked.items] == [
        ("mcp", "jiuwen-memory")
    ]
    result = connect(
        home,
        "workbuddy",
        edition="community",
        scope="user",
        replacements=checked.items,
        replacement_token=checked.token,
        confirm=lambda _: True,
    )
    assert result.state == "complete", result.message
    servers = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
    assert servers["other"] == {"command": "keep"}
    assert "jiuwen-memory" not in servers and dead_name not in servers
    launch = servers[writer._server_name_for_id(result.install_id)]  # pylint: disable=protected-access
    assert launch["env"]["JIUWEN_MEMORY_INSTALL"] == result.install_id


@pytest.mark.parametrize(
    ("field", "value", "replacement_expected"),
    [
        ("enabled", True, False),
        ("disabled", False, False),
        ("transport", "stdio", False),
        ("enabled", False, True),
    ],
)
def test_workbuddy_replacement_check_ignores_host_defaults(
    home, tmp_path, monkeypatch, field, value, replacement_expected
):
    root = tmp_path / "workbuddy"
    root.mkdir()
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(root))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(tmp_path / "codebuddy"))

    first = connect(home, "workbuddy", edition="community", confirm=lambda _: True)
    assert first.state == "complete", first.message
    config = root / "mcp.json"
    data = json.loads(config.read_text(encoding="utf-8"))
    (entry,) = data["mcpServers"].values()
    entry[field] = value
    config.write_text(json.dumps(data), encoding="utf-8")
    stored = install_module._load_install(home, first.install_id)
    instance = install_module.install_instance_ref(stored)

    checked = install_module.replacement_check(home, "workbuddy", instance)

    assert (checked is not None) is replacement_expected
    if checked is not None:
        assert not checked.known_residual


def test_connected_dsh_reconnect_reports_modified_mcp_without_rewriting(
    home, tmp_path, monkeypatch
):
    root = tmp_path / "dsh"
    (root / "profiles" / "desktop").mkdir(parents=True)
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(root))
    first = connect(home, "dsh", profile="desktop", confirm=lambda _text: True)
    patch = root / "profiles" / "desktop" / "cordis.patch.yml"
    data = yaml.safe_load(patch.read_text(encoding="utf-8"))
    data[0]["insert"][0]["config"]["args"] = ["-m", "other_module"]
    patch.write_text(yaml.safe_dump(data), encoding="utf-8")
    before = patch.read_bytes()
    token = (home.installs_dir / first.install_id / "token").read_bytes()

    second = connect(home, "dsh", profile="desktop", confirm=lambda _text: True)

    assert second.state == "incomplete"
    assert second.issue == "host_config_conflict"
    assert patch.read_bytes() == before
    assert (home.installs_dir / first.install_id / "token").read_bytes() == token
    assert len(list(home.installs_dir.glob("*/install.json"))) == 1


def _legacy_shared_dsh(home, root, monkeypatch):
    from jiuwen_memory_entry.local.hosts.dsh import DshMcpWriter

    for profile in ("desktop", "web"):
        (root / "profiles" / profile).mkdir(parents=True)
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(root))
    install_id = "dsh-0123456789abcdef"
    legacy = install_module.Installation(
        install_id=install_id,
        host="dsh",
        connector_id=install_id,
        actor=Scope(org="local", agent=install_id),
        project="default",
        state=install_module.STATE_CONNECTED,
        mcp_check="verified",
        hooks=False,
        profile="default",
    )
    install_module._write_record(home, legacy)
    written = DshMcpWriter().merge(install_module._host_install(home, legacy))
    legacy = install_module._update_record(
        home, legacy, entries=[install_module._entry_record(entry) for entry in written]
    )
    install_module.step_token(home, legacy)
    install_module.step_connector(home, legacy)
    return legacy


def test_connect_rejects_active_legacy_shared_dsh_without_migrating(
    home, tmp_path, monkeypatch
):
    legacy = _legacy_shared_dsh(home, tmp_path / "dsh", monkeypatch)
    before = install_module._record_path(home, legacy.install_id).read_bytes()
    token_path = home.installs_dir / legacy.install_id / "token"
    token = token_path.read_bytes()

    result = connect(home, "dsh", profile="desktop", confirm=lambda _text: True)

    assert result.state == "incomplete"
    assert "conflicting DSH installations" in result.message
    assert len(list(home.installs_dir.glob("*/install.json"))) == 1
    assert install_module._record_path(home, legacy.install_id).read_bytes() == before
    assert token_path.read_bytes() == token


def test_disconnected_legacy_shared_dsh_does_not_block_profile_reconnect(
    home, tmp_path, monkeypatch
):
    legacy = _legacy_shared_dsh(home, tmp_path / "dsh", monkeypatch)
    disconnect(home, legacy.install_id)
    stored = install_module._load_install(home, legacy.install_id)
    assert stored.state == install_module.STATE_DISCONNECTED
    assert stored.entries == []
    assert set(stored.disconnected_profiles) == {"desktop", "web"}

    desktop = connect(home, "dsh", profile="desktop", confirm=lambda _text: True)
    web = connect(home, "dsh", profile="web", confirm=lambda _text: True)

    assert desktop.state == web.state == "complete"
    assert len({legacy.install_id, desktop.install_id, web.install_id}) == 3
    assert len(list(home.installs_dir.glob("*/install.json"))) == 3
    retained = install_module._load_install(home, legacy.install_id)
    assert retained.state == install_module.STATE_DISCONNECTED
    assert retained.entries == []

    root = tmp_path / "dsh"
    for profile, install_id in (
        ("desktop", desktop.install_id),
        ("web", web.install_id),
    ):
        patch = root / "profiles" / profile / "cordis.patch.yml"
        assert install_id in patch.read_text(encoding="utf-8")


def test_default_connect_rejects_legacy_shared_dsh_without_migrating(
    home, tmp_path, monkeypatch
):
    from jiuwen_memory_entry.local.hosts.dsh import DshMcpWriter

    legacy = _legacy_shared_dsh(home, tmp_path / "dsh", monkeypatch)
    token_path = home.installs_dir / legacy.install_id / "token"
    token = token_path.read_bytes()
    assert {ref.profile for ref in install_module.covered_instances(legacy)} == {
        "desktop",
        "web",
    }

    assert cli.main(["connect", "dsh", "--yes", "--home", str(home.root)]) == 1

    records = list(home.installs_dir.glob("*/install.json"))
    assert len(records) == 1
    stored = install_module._load_install(home, legacy.install_id)
    assert install_module.install_instance_ref(stored).profile == "default"
    assert {ref.profile for ref in install_module.covered_instances(stored)} == {
        "desktop",
        "web",
    }
    assert token_path.read_bytes() == token
    host_install = install_module._host_install(home, stored)
    for profile in ("desktop", "web"):
        assert DshMcpWriter().verify(replace(host_install, profile=profile))


def test_dsh_conflicting_records_fail_before_install_side_effects(home, tmp_path, monkeypatch):
    root = tmp_path / "dsh"
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(root))
    for install_id in ("dsh-first", "dsh-second"):
        install_module._write_record(
            home,
            install_module.Installation(
                install_id=install_id,
                host="dsh",
                connector_id=install_id,
                actor=Scope(org="local", agent=install_id),
                project="default",
                state=install_module.STATE_CONNECTED,
                instance=install_module.InstanceRef("dsh", str(root), profile="web"),
            ),
        )
    assert install_module.dsh_profile_status(
        home, install_module.InstanceRef("dsh", str(root), profile="web")
    ).state == "conflict"

    result = connect(home, "dsh", profile="web")

    assert result.state == "incomplete"
    assert "conflicting DSH installations" in result.message
    assert FakeClient.calls == []
    assert len(list(home.installs_dir.glob("*/install.json"))) == 2


def test_dsh_host_directory_accepts_a_path_alias(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("symlink creation is privilege-dependent on Windows")
    real = tmp_path / "real-dsh"
    real.mkdir()
    alias = tmp_path / "alias-dsh"
    alias.symlink_to(real, target_is_directory=True)
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(real))

    assert install_module.host_directory_matches(
        install_module.InstanceRef("dsh", str(alias), profile="desktop")
    )


@pytest.mark.parametrize("capture", ["off", "task"])
def test_swarm_rejects_unsupported_capture_before_changing_an_install(home, capture):
    failed = connect(home, "jiuwenswarm", capture=capture, write_host_config=False)
    assert failed.state == "incomplete"
    assert "use the Swarm memory plugin switch" in failed.message
    assert install_module._find_install(home, "jiuwenswarm") is None
    assert FakeClient.calls == []

    accepted = connect(home, "jiuwenswarm", capture="all", write_host_config=False)
    assert accepted.state == "complete", accepted.message
    install = install_module._find_install(home, "jiuwenswarm")
    with pytest.raises(ValidationError, match="use the Swarm memory plugin switch"):
        install_module.step_policy(home, install, capture=capture, project="other")
    assert install_module._find_install(home, "jiuwenswarm") == install


def test_connect_rejects_legacy_dsh_terminal_profile(home, tmp_path, monkeypatch):
    dsh_home = tmp_path / "dsh"
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(dsh_home))
    terminal = dsh_home / "profiles" / "dsh-tui"
    terminal.mkdir(parents=True)

    result = connect(home, "dsh", profile="dsh-tui", confirm=lambda _: True)

    assert result.state == "incomplete" and not result.install_id
    assert "desktop and web" in result.message
    assert not (terminal / "cordis.patch.yml").exists()


def test_connect_merges_host_entries_and_registers_connector(home, tmp_path):
    result = connect(home, "codex", confirm=lambda _text: True)
    assert result.state == "complete", result.message
    assert install_module._find_install(home, "codex").capture == "task"
    hooks = _hooks(tmp_path)
    commands = {
        item["command"] for group in hooks["hooks"]["UserPromptSubmit"] for item in group["hooks"]
    }
    assert any(result.install_id in command for command in commands)
    settings = install_module._settings(home)
    connectors = settings["memory_api"]["globals"]["continuity_connectors"]
    assert result.install_id in connectors
    actor = connectors[result.install_id]["actor"]
    # 主体名取 install id 的摘要而不是前缀：同宿主重装不能复用上一次的成员关系
    digest = hashlib.sha256(result.install_id.encode("utf-8")).hexdigest()[:16]
    assert actor["agent"] == f"codex-{digest}"
    assert connectors[result.install_id]["projects"] == ["default"]
    assert connectors[result.install_id]["source_app"] == "codex"


def test_bridge_failure_leaves_host_untouched_and_retry_reuses_id(home, tmp_path, monkeypatch):
    def no_sdk(*_):
        raise install_module.BridgeCheckError("mcp_missing")

    monkeypatch.setattr(install_module, "check_bridge", no_sdk)
    failed = connect(home, "codex")
    assert (failed.state, failed.issue) == ("incomplete", "mcp_missing")
    assert not (tmp_path / "codex" / "config.toml").exists()
    assert not (tmp_path / "codex" / "hooks.json").exists()
    assert install_module._load_install(home, failed.install_id).mcp_check == failed.issue
    monkeypatch.setattr(install_module, "check_bridge", lambda *_: None)
    retried = connect(home, "codex")
    assert (retried.state, retried.install_id) == ("complete", failed.install_id)
    assert install_module._load_install(home, retried.install_id).mcp_check == "verified"


@pytest.mark.skipif(os.name != "nt", reason="Windows readers briefly deny atomic replacement")
def test_verified_install_is_published_while_portal_is_reading(home):
    record = install_module.Installation("legacy", "dsh", "legacy", Scope(org="local"), "default")
    install_module._write_record(home, record)
    path = install_module._record_path(home, record.install_id)
    with path.open("rb") as reader:
        release = threading.Timer(0.1, reader.close)
        release.start()
        try:
            install_module._write_record(home, replace(record, mcp_check="verified"))
        finally:
            release.join()
    assert install_module._load_install(home, record.install_id).mcp_check == "verified"
    assert not list(path.parent.glob("*.tmp"))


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


def test_swarm_repair_rotates_rejected_token_and_writes_config(home, tmp_path, monkeypatch):
    config = tmp_path / "swarm.yaml"
    config.write_text("unrelated: keep\n", encoding="utf-8")
    monkeypatch.setenv("JIUWEN_SWARM_CONFIG", str(config))
    first = connect(home, "jiuwenswarm")
    assert first.state == "complete", first.message
    path = home.installs_dir / first.install_id / "token"
    old_token = path.read_text(encoding="utf-8")
    monkeypatch.setattr(FakeClient, "authenticates_installation", lambda *_: False, raising=False)

    repaired = connect(home, "jiuwenswarm", repair_token=True)

    assert repaired.state == "complete", repaired.message
    assert repaired.install_id == first.install_id
    new_token = path.read_text(encoding="utf-8")
    assert new_token != old_token
    with_store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    try:
        assert with_store.digest_for(repaired.install_id) == token_digest(new_token.strip())
    finally:
        with_store.close()
    saved = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert saved["unrelated"] == "keep"
    assert saved["memory"]["builtin"]["jiuwen"] == {
        "connection": "local", "project": "default", "install_id": repaired.install_id,
    }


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
        for group in remaining["hooks"]["UserPromptSubmit"] for item in group["hooks"]
    ), "disconnecting the second config root must not touch the first"


def test_codex_replacement_check_skips_current_hook_in_user_group(home, tmp_path):
    connected = connect(home, "codex", hooks=True)
    assert connected.state == "complete", connected.message
    path = tmp_path / "codex" / "hooks.json"
    data = _hooks(tmp_path)
    (group,) = data["hooks"]["Stop"]
    group["hooks"].append({"type": "command", "command": "my-tool"})
    original = json.dumps(data).encode()
    path.write_bytes(original)
    instance = install_module.InstanceRef("codex", config_root=str(path.parent.resolve()))

    assert install_module.replacement_check(home, "codex", instance) is None
    assert path.read_bytes() == original


def test_codex_reenable_updates_only_recorded_hooks_after_interpreter_change(home, tmp_path):
    first = connect(home, "codex", hooks=True)
    assert first.state == "complete", first.message
    path = tmp_path / "codex" / "hooks.json"
    data = _hooks(tmp_path)
    user = {"type": "command", "command": "user-tool"}
    data["hooks"]["Stop"].append(user)
    path.write_text(json.dumps(data), encoding="utf-8")
    interpreter = tmp_path / "new runtime" / "python.exe"
    home.interpreter_file.write_text(str(interpreter), encoding="utf-8")

    result = set_hooks(home, first.install_id, True)
    assert result.state == "complete", result.message
    updated = _hooks(tmp_path)["hooks"]
    assert updated["Stop"][1:] == [user]
    record = _load_install(home, first.install_id)
    entries = [item for item in record.entries if item["layer"] == "hook"]
    assert len(entries) == 2
    for item in entries:
        event = item["section"].removeprefix("hooks.")
        assert item["value"] == updated[event][0]
        assert item["raw"] == item["value"]["hooks"][0]["command"]
        assert str(interpreter) in item["raw"]
    assert set_hooks(home, first.install_id, False).state == "complete"
    assert _hooks(tmp_path)["hooks"]["Stop"] == [user]


def test_codex_interpreter_change_preserves_user_edits(home, tmp_path):
    first = connect(home, "codex", hooks=True)
    assert first.state == "complete", first.message
    path = tmp_path / "codex" / "hooks.json"
    data = _hooks(tmp_path)
    data["hooks"]["Stop"][0]["hooks"][0]["command"] += " --custom"
    edited = json.dumps(data).encode()
    path.write_bytes(edited)
    home.interpreter_file.write_text(str(tmp_path / "new-python.exe"), encoding="utf-8")

    result = set_hooks(home, first.install_id, True)

    assert result.state == "incomplete" and "Stop memory hook was edited" in result.message
    assert path.read_bytes() == edited


def test_codex_reconnect_upgrades_flat_hooks_and_disconnects_cleanly(home, tmp_path):
    first = connect(home, "codex", hooks=True)
    assert first.state == "complete"
    record = install_module._load_install(home, first.install_id)
    path = tmp_path / "codex" / "hooks.json"
    legacy = {}
    for entry in record.entries:
        if entry["layer"] == "hook":
            event = entry["section"].removeprefix("hooks.")
            command = f"jiuwen-memory hook codex {event} --install {first.install_id}"
            entry["raw"] = command
            entry["value"] = {"type": "command", "command": command}
            legacy[event] = [entry["value"]]
    install_module._write_record(home, record)
    path.write_text(json.dumps({"hooks": legacy}), encoding="utf-8")

    again = connect(home, "codex", hooks=True)
    assert again.state == "complete" and again.install_id == first.install_id
    for event in ("UserPromptSubmit", "Stop"):
        (group,) = _hooks(tmp_path)["hooks"][event]
        (hook,) = group["hooks"]
        assert f"-m jiuwen_memory_entry.local.cli hook codex {event}" in hook["command"]
        assert "--home" in hook["command"] and str(home.root.resolve()) in hook["command"]
    assert disconnect(home, first.install_id) == []
    assert not path.exists()


def test_repeated_hook_enable_keeps_entries_and_disable_removes_them(home, tmp_path):
    connected = connect(home, "codex", confirm=lambda _text: True)

    assert install_module.set_hooks(home, connected.install_id, True).state == "complete"
    assert install_module.set_hooks(home, connected.install_id, True).state == "complete"
    assert install_module.set_hooks(home, connected.install_id, False).state == "complete"

    assert not (tmp_path / "codex" / "hooks.json").exists()
    assert (tmp_path / "codex" / "config.toml").exists()


def test_first_connect_uses_the_local_maintenance_grant(home):
    result = connect(home, "codex", confirm=lambda _text: True)
    assert result.state == "complete", result.message
    assert ("local", "default") in FakeClient.spaces
    maintenance_calls = [
        payload for path, payload in FakeClient.calls if path == "/local/ensure-membership"
    ]
    assert maintenance_calls, "local space provisioning was not used"
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    principal = store.principal_for_install(result.install_id)
    store.close()
    assert principal is not None and principal.role.value == "user"


def test_host_config_not_written_before_status_confirmation(home, tmp_path):
    FakeClient.status_nonce = "different"
    result = connect(home, "codex", confirm=lambda _text: True)
    assert result.state == "incomplete"
    assert not (tmp_path / "codex" / "hooks.json").exists()


def test_disconnect_revokes_token_and_rolls_back_entries(home, tmp_path):
    result = connect(home, "codex", confirm=lambda _text: True)
    assert result.state == "complete", result.message
    kept = disconnect(home, result.install_id)
    assert kept == []
    assert not (tmp_path / "codex" / "hooks.json").exists()
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    assert store.principal_for_install(result.install_id).revoked is True
    store.close()
    connectors = install_module._settings(home)["memory_api"]["globals"].get(
        "continuity_connectors", {}
    )
    assert result.install_id not in connectors


def test_connect_and_disconnect_preserve_latest_sync_policy(home, monkeypatch):
    original_step_hosts = install_module.step_hosts
    original_rollback = CodexMcpWriter.rollback

    def install_while_updating_sync(home_dir, install):
        entries = original_step_hosts(home_dir, install)
        install_module.set_sync_policy(home_dir, install.install_id, interval=60)
        return entries

    def rollback_while_updating_sync(install, entries):
        kept = original_rollback(install, entries)
        install_module.set_sync_policy(home, install.install_id, interval=120)
        return kept

    monkeypatch.setattr(install_module, "step_hosts", install_while_updating_sync)
    result = connect(home, "codex")
    assert result.state == "complete", result.message
    path = home.installs_dir / result.install_id / "install.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["sync"]["interval"] == 60

    monkeypatch.setattr(CodexMcpWriter, "rollback", staticmethod(rollback_while_updating_sync))
    assert disconnect(home, result.install_id) == []
    record = json.loads(path.read_text(encoding="utf-8"))
    assert (record["state"], record["sync"]["interval"]) == ("disconnected", 120)


def test_hermes_modified_skill_is_replaced_only_after_confirmation(
    home, tmp_path, monkeypatch
):
    hermes = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(hermes))
    bridge_checks = []
    monkeypatch.setattr(
        install_module,
        "check_bridge",
        lambda host_install, _run_dir: bridge_checks.append(host_install.install_id),
    )
    first = connect(home, "hermes", hooks=False)
    assert first.state == "complete", first.message
    old_token = (home.installs_dir / first.install_id / "token").read_text().strip()
    skill = hermes / "skills" / "jiuwen-memory" / "SKILL.md"
    manifest = skill.with_name(".jiuwen-memory.json")
    skill.write_bytes(skill.read_bytes() + b"\ncurator note\n")

    def configured_server():
        config_path = hermes / "config.yaml"
        if not config_path.exists():
            return None
        config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        return (config.get("mcp_servers") or {}).get("jiuwen-memory")

    kept = disconnect(home, first.install_id)

    assert len(kept) == 1 and kept[0].layer == "skill"
    assert configured_server() is None
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    assert store.resolve(old_token) is None
    store.close()

    instance = install_module.InstanceRef(
        "hermes",
        config_root=str(hermes.resolve()),
        profile="default",
    )
    checked = install_module.replacement_check(home, "hermes", instance)
    assert checked is not None and not checked.known_residual
    assert [item.layer for item in checked.items] == ["skill"]
    second = connect(
        home,
        "hermes",
        hooks=False,
        replacements=checked.items,
        replacement_token=checked.token,
    )

    assert second.state == "complete", second.message
    assert second.install_id == first.install_id
    assert configured_server()["env"]["JIUWEN_MEMORY_INSTALL"] == (
        first.install_id
    )
    new_token = (home.installs_dir / second.install_id / "token").read_text().strip()
    assert new_token != old_token
    assert "curator note" not in skill.read_text(encoding="utf-8")
    assert skill.is_file() and manifest.is_file()
    assert bridge_checks == [first.install_id, first.install_id]

    kept = disconnect(home, second.install_id)

    assert kept == []
    assert configured_server() is None
    assert not skill.exists()


def test_hermes_failed_commit_restores_replaced_plugin(home, tmp_path, monkeypatch):
    import shutil

    hermes = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(hermes))
    monkeypatch.setattr(install_module, "check_bridge", lambda *_: None)
    first = connect(home, "hermes", hooks=True)
    assert first.state == "complete", first.message
    plugin = hermes / "plugins/jiuwen_memory"
    saved = tmp_path / "saved-plugin"
    shutil.copytree(plugin, saved)
    original = {
        path.relative_to(saved): path.read_bytes()
        for path in saved.rglob("*")
        if path.is_file()
    }
    assert disconnect(home, first.install_id) == []
    shutil.copytree(saved, plugin)
    config = hermes / "config.yaml"
    old_config = {
        "memory": {
            "provider": "jiuwen_memory",
            "install_id": first.install_id,
            "profile": "default",
        },
    }
    config.write_text(yaml.safe_dump(old_config), encoding="utf-8")
    instance = install_module.InstanceRef(
        "hermes", config_root=str(hermes.resolve()), profile="default",
    )
    checked = install_module.replacement_check(home, "hermes", instance)
    assert checked is not None and {item.layer for item in checked.items} == {"hook"}
    write_record = install_module._write_record

    def fail_final_record(target_home, record):
        if record.install_id == first.install_id and record.state == install_module.STATE_CONNECTED:
            raise OSError("simulated final record failure")
        return write_record(target_home, record)

    monkeypatch.setattr(install_module, "_write_record", fail_final_record)
    result = connect(
        home,
        "hermes",
        hooks=True,
        replacements=checked.items,
        replacement_token=checked.token,
        confirm=lambda _: True,
    )

    assert result.state == "incomplete"
    assert {
        path.relative_to(plugin): path.read_bytes()
        for path in plugin.rglob("*")
        if path.is_file()
    } == original
    assert yaml.safe_load(config.read_text(encoding="utf-8")) == old_config
    assert not list(hermes.glob(".jiuwen-memory-plugin-*"))
    assert (
        install_module._load_install(home, first.install_id).state
        != install_module.STATE_CONNECTED
    )


def test_hermes_cleanup_backup_failure_restores_all_layers(home, tmp_path, monkeypatch):
    import shutil

    from jiuwen_memory_entry.local.hosts import hermes as hermes_module

    hermes = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(hermes))
    first = connect(home, "hermes", hooks=True)
    assert first.state == "complete", first.message
    config = hermes / "config.yaml"
    original_config = config.read_bytes()
    plugin = hermes / "plugins/jiuwen_memory"
    saved = tmp_path / "saved-plugin"
    shutil.copytree(plugin, saved)
    original_plugin = {
        path.relative_to(saved): path.read_bytes()
        for path in saved.rglob("*")
        if path.is_file()
    }
    skill = hermes / "skills" / "jiuwen-memory"
    assert disconnect(home, first.install_id) == []
    shutil.copytree(saved, plugin)
    config.write_bytes(original_config)
    original_skill = {
        path.relative_to(skill): path.read_bytes()
        for path in skill.rglob("*")
        if path.is_file()
    }
    instance = install_module.InstanceRef(
        "hermes", config_root=str(hermes.resolve()), profile="default",
    )
    checked = install_module.replacement_check(home, "hermes", instance)
    assert checked is not None and {item.layer for item in checked.items} == {"mcp", "hook"}

    def fail_backup(_target):
        raise PermissionError("plugin directory is in use")

    monkeypatch.setattr(hermes_module, "_backup_plugin", fail_backup)
    result = connect(
        home,
        "hermes",
        hooks=False,
        replacements=checked.items,
        replacement_token=checked.token,
        confirm=lambda _: True,
    )

    assert result.state == "incomplete"
    assert config.read_bytes() == original_config
    assert {
        path.relative_to(plugin): path.read_bytes()
        for path in plugin.rglob("*")
        if path.is_file()
    } == original_plugin
    assert {
        path.relative_to(skill): path.read_bytes()
        for path in skill.rglob("*")
        if path.is_file()
    } == original_skill
    old = install_module._load_install(home, first.install_id)
    assert old is not None and old.state != install_module.STATE_CONNECTED


def test_hermes_successful_replacement_releases_plugin_backup(home, tmp_path, monkeypatch):
    import shutil

    from jiuwen_memory_entry.local.hosts import hermes as hermes_module

    hermes = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(hermes))
    first = connect(home, "hermes", hooks=True)
    assert first.state == "complete", first.message
    config = hermes / "config.yaml"
    original_config = config.read_bytes()
    plugin = hermes / "plugins/jiuwen_memory"
    saved = tmp_path / "saved-plugin"
    shutil.copytree(plugin, saved)
    assert disconnect(home, first.install_id) == []
    shutil.copytree(saved, plugin)
    config.write_bytes(original_config)
    instance = install_module.InstanceRef(
        "hermes", config_root=str(hermes.resolve()), profile="default",
    )
    checked = install_module.replacement_check(home, "hermes", instance)
    assert checked is not None
    backups = []
    original_backup = hermes_module._backup_plugin

    def observe_backup(target):
        backup = original_backup(target)
        backups.append(Path(backup))
        return backup

    monkeypatch.setattr(hermes_module, "_backup_plugin", observe_backup)
    result = connect(
        home,
        "hermes",
        hooks=False,
        replacements=checked.items,
        replacement_token=checked.token,
        confirm=lambda _: True,
    )

    assert result.state == "complete", result.message
    assert backups and not any(path.exists() for path in backups)
    assert not list(hermes.glob(".jiuwen-memory-plugin-*"))
    stored = install_module._load_install(home, result.install_id)
    assert stored is not None and stored.state == install_module.STATE_CONNECTED
    for entry in stored.entries:
        value = entry.get("value")
        if not isinstance(value, dict):
            continue
        for name in value:
            assert not name.startswith("_transaction_")


@pytest.mark.parametrize("modified", [False, True])
def test_hermes_only_unmodified_plugin_matches_recorded_residual(
    home, tmp_path, monkeypatch, modified
):
    hermes = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(hermes))
    first = connect(home, "hermes", hooks=True)
    assert first.state == "complete", first.message
    stored = install_module._load_install(home, first.install_id)
    assert stored is not None
    plugin_entry = next(entry for entry in stored.entries if entry["section"] == "plugin")
    assert plugin_entry["value"].get("digest")
    assert plugin_entry["value"].get("receipt")
    if modified:
        provider = hermes / "plugins/jiuwen_memory/provider.py"
        provider.write_text(provider.read_text() + "\n# user edit\n", encoding="utf-8")
    install_module._write_record(
        home,
        replace(stored, state=install_module.STATE_DISCONNECTED),
    )
    instance = install_module.InstanceRef(
        "hermes", config_root=str(hermes.resolve()), profile="default",
    )

    checked = install_module.replacement_check(home, "hermes", instance)

    assert checked is not None
    assert checked.known_residual is (not modified)
    assert all(set(item.public()) == {"layer", "path", "name", "action"}
               for item in checked.items)


def test_concurrent_connects_keep_both_connections(home, tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts.dsh import DshMcpWriter

    dsh_home = tmp_path / "dsh"
    (dsh_home / "profiles" / "desktop").mkdir(parents=True)
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(dsh_home))
    monkeypatch.setattr(DshHookWriter, "merge", lambda self, install: [])
    monkeypatch.setattr(DshHookWriter, "verify", lambda self, install: True)
    monkeypatch.setattr(DshMcpWriter, "merge", lambda self, install: [])
    monkeypatch.setattr(DshMcpWriter, "verify", lambda self, install: True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda host: connect(
                    home,
                    host,
                    profile="desktop" if host == "dsh" else "",
                    confirm=lambda _text: True,
                ),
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
    assert first.user != other.user
    assert first.user.startswith("jiuwenswarm-") and len(first.user) > len("jiuwenswarm-")
    assert first.agent == other.agent == ""
    assert _actor("codex", "codex-aaaaaaaaaaaaaaaa", "local").agent.startswith("codex-")


def test_hook_verify_failure_keeps_the_verified_mcp_layer(home, monkeypatch):
    install = install_module.step_install_id(
        home, "codex", capture="task", project="p", org="local"
    )
    monkeypatch.setattr(CodexHookWriter, "verify", lambda *_: False)
    with pytest.raises(Exception, match="did not verify"):
        install_module.step_hosts(home, install)
    from jiuwen_memory_entry.local.hosts.codex import codex_home

    assert not (codex_home() / "hooks.json").exists()
    assert (codex_home() / "config.toml").exists()
    entries = install_module._load_install(home, install.install_id).entries
    assert [entry["layer"] for entry in entries] == ["mcp", "skill"]


def test_mcp_verify_failure_restores_the_pre_merge_config(home, tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts.workbuddy import WorkBuddyMcpWriter

    workbuddy = tmp_path / "workbuddy"
    workbuddy.mkdir()
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(workbuddy))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(tmp_path / "codebuddy"))
    install = install_module.step_install_id(
        home, "workbuddy", capture="task", project="p", org="local"
    )
    install_module.step_hosts(home, install)
    stored = install_module._load_install(home, install.install_id)
    assert stored is not None
    mcp_entry = next(entry for entry in stored.entries if entry["layer"] == "mcp")
    path = Path(mcp_entry["path"])
    name = mcp_entry["value"]["name"]
    launch = mcp_entry["value"]["entry"]
    legacy = {
        **launch,
        "env": {"JIUWEN_MEMORY_INSTALL": install.install_id},
    }
    before = json.dumps({"mcpServers": {name: legacy}}, indent=2) + "\n"
    path.write_text(before, encoding="utf-8")
    monkeypatch.setattr(WorkBuddyMcpWriter, "verify", lambda *_: False)

    with pytest.raises(Exception, match="configuration"):
        install_module.step_hosts(home, stored)

    assert path.read_text(encoding="utf-8") == before


def test_status_retries_a_transient_reload_disconnect(home, monkeypatch):
    install = install_module.step_install_id(
        home, "codex", capture="task", project="p", org="local"
    )
    calls = []

    def status(_self):
        calls.append("status")
        if len(calls) == 1:
            raise install_module.ServiceUnavailable("connection reset")
        return {"instance_nonce": DISCOVERY.instance_nonce, "reloading": False}

    monkeypatch.setattr(FakeClient, "status", status)

    result = install_module.step_status(home, install, "token", DISCOVERY)

    assert result["instance_nonce"] == DISCOVERY.instance_nonce
    assert calls == ["status", "status"]


def test_space_probe_waits_for_reload_to_rebind():
    calls = []

    class Client:
        @staticmethod
        def post(path, payload):
            calls.append((path, payload))
            if len(calls) == 1:
                raise install_module.ServiceUnavailable("connection reset")
            if len(calls) == 2:
                return 503, {"error": "Reloading"}
            return 200, {"space": "project"}

    status, body = install_module._post_when_ready(
        Client(), "/v1/get_space", {"org": "local", "space": "project"}
    )

    assert (status, body) == (200, {"space": "project"})
    assert len(calls) == 3


def test_failed_hook_merge_preserves_existing_mcp_on_retry(home, tmp_path, monkeypatch):
    first = connect(home, "codex", hooks=False)
    assert first.state == "complete"
    config = tmp_path / "codex" / "config.toml"
    before = config.read_bytes()
    hooks = config.with_name("hooks.json")
    hooks.write_text("invalid JSON", encoding="utf-8")
    retry = connect(home, "codex", hooks=True)
    assert retry.state == "incomplete" and retry.install_id == first.install_id
    assert install_module._load_install(home, first.install_id).mcp_check == "verified"
    assert config.read_bytes() == before
    assert disconnect(home, first.install_id) == [] and not config.exists()
    assert hooks.read_text(encoding="utf-8") == "invalid JSON"


def test_create_space_permission_error_has_stable_issue(home, monkeypatch):
    original = FakeClient.post

    def post(client, path, payload, **kwargs):
        if path == "/local/ensure-membership":
            return 403, {"error": "PermissionDeniedError"}
        return original(client, path, payload, **kwargs)

    monkeypatch.setattr(FakeClient, "post", post)
    assert connect(home, "codex").issue == "project_space_denied"


def test_connect_rejects_a_directory_changed_since_the_scan(home, tmp_path):
    result = connect(home, "codex", expected_root=str(tmp_path / "old-location"))
    assert result.state == "incomplete" and not result.install_id
    assert not list(home.installs_dir.glob("*/install.json"))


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
    assert connect(home, "codex", confirm=lambda _text: True).state == "complete"
    assert install_module._find_install(home, "codex").capture == "off"


def test_reconnect_with_hooks_off_removes_previous_hook_layer(home, tmp_path):
    first = connect(home, "codex", hooks=True)
    assert first.state == "complete"
    retried = connect(home, "codex", hooks=False)
    assert retried.state == "complete" and retried.install_id == first.install_id
    assert not (tmp_path / "codex/hooks.json").exists()
    assert (tmp_path / "codex/config.toml").exists()
    assert disconnect(home, first.install_id) == []


def test_cli_reconnect_restores_the_disconnected_instance(home, tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path / "hermes"))
    assert cli.main(["connect", "hermes", "--home", str(home.root), "--yes"]) == 0
    first = install_module._find_install(home, "hermes")
    assert first is not None
    install_module.disconnect(home, first.install_id)
    key = instance_key("hermes", asdict(install_module.install_instance_ref(first)))
    assert load_scan_grant(home).dismissed == (key,)

    assert cli.main(["connect", "hermes", "--home", str(home.root), "--yes"]) == 0

    stored = install_module._find_install(home, "hermes")
    assert stored is not None and stored.state == "connected"
    grant = load_scan_grant(home)
    assert grant.dismissed == ()
    assert key in grant.included


def test_cli_reconnect_recovers_dead_legacy_default_home_registration(
    home, tmp_path, monkeypatch
):
    from jiuwen_memory_entry.local.hosts import HostInstall
    from jiuwen_memory_entry.local.hosts.skill import MemorySkillWriter

    if os.name == "nt":
        local_app_data = tmp_path / "localappdata"
        monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
        legacy_home = local_app_data / "jiuwen-memory"
    else:
        monkeypatch.setenv("HOME", str(tmp_path))
        legacy_home = tmp_path / ".jiuwen-memory"
    (legacy_home / "installs" / "codex-2222222222222222").mkdir(parents=True)
    (legacy_home / "data").mkdir()
    (legacy_home / "data" / "tokens.db").write_bytes(b"")
    (legacy_home / "service.yaml").write_text("legacy\n", encoding="utf-8")
    old_id = "codex-0000000000000000"
    old = HostInstall(
        old_id,
        "codex",
        "connector",
        "project",
        interpreter=sys.executable,
        memory_home=str(legacy_home),
    )
    CodexMcpWriter().merge(old)
    CodexHookWriter().merge(old)
    MemorySkillWriter().merge(old)
    host_home = tmp_path / "codex"
    instance = install_module.InstanceRef("codex", config_root=str(host_home.resolve()))

    checked = install_module.replacement_check(home, "codex", instance)

    assert checked is None
    assert cli.main(["connect", "codex", "--home", str(home.root), "--yes"]) == 0
    stored = install_module._find_install(home, "codex")
    assert stored is not None and stored.state == "connected"
    config = load_toml((host_home / "config.toml").read_text(encoding="utf-8"))
    launch = config["mcp_servers"]["jiuwen-memory"]
    assert launch["env"]["JIUWEN_MEMORY_INSTALL"] == stored.install_id
    assert launch["env"]["JIUWEN_MEMORY_HOME"] == str(home.root.resolve())
    hooks = json.loads((host_home / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    commands = []
    for bucket in hooks.values():
        for group in bucket:
            for item in group["hooks"]:
                commands.append(item["command"])
    assert all(old_id not in command for command in commands)
    assert all(
        any(
            stored.install_id in item["command"]
            for group in bucket
            for item in group["hooks"]
        )
        for bucket in hooks.values()
    )
    skill_manifest = json.loads(
        (host_home / "skills" / "jiuwen-memory" / ".jiuwen-memory.json").read_text(
            encoding="utf-8"
        )
    )
    assert skill_manifest["install_ids"] == [stored.install_id]
    assert (legacy_home / "installs" / "codex-2222222222222222").is_dir()


@pytest.mark.parametrize("case", ["live", "custom"])
def test_legacy_dead_registration_preflight_keeps_entries_needing_confirmation(
    home, tmp_path, monkeypatch, case
):
    import tomlkit

    from jiuwen_memory_entry.local.hosts import HostInstall

    if os.name == "nt":
        local_app_data = tmp_path / "localappdata"
        monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
        legacy_home = local_app_data / "jiuwen-memory"
    else:
        monkeypatch.setenv("HOME", str(tmp_path))
        legacy_home = tmp_path / ".jiuwen-memory"
    legacy_home.mkdir(parents=True)
    old_id = "codex-0000000000000000"
    old = HostInstall(
        old_id,
        "codex",
        "connector",
        "project",
        interpreter=sys.executable,
        memory_home=str(legacy_home),
    )
    CodexMcpWriter().merge(old)
    host_home = tmp_path / "codex"
    config = host_home / "config.toml"
    if case == "live":
        (legacy_home / "installs" / old_id).mkdir(parents=True)
    else:
        document = tomlkit.parse(config.read_text(encoding="utf-8"))
        document["mcp_servers"]["jiuwen-memory"]["enabled"] = False
        config.write_text(tomlkit.dumps(document), encoding="utf-8")
    before = config.read_bytes()
    instance = install_module.InstanceRef("codex", config_root=str(host_home.resolve()))

    checked = install_module.replacement_check(home, "codex", instance)

    assert checked is not None and not checked.known_residual
    assert any(item.layer == "mcp" and item.name == "jiuwen-memory" for item in checked.items)
    assert cli.main(["connect", "codex", "--home", str(home.root), "--yes"]) == 1
    assert config.read_bytes() == before


def test_no_hooks_reconnect_cleans_dead_legacy_codex_hooks(home, tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import HostInstall

    local_app_data = tmp_path / "localappdata"
    if os.name == "nt":
        monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
        legacy_home = local_app_data / "jiuwen-memory"
    else:
        monkeypatch.setenv("HOME", str(tmp_path))
        legacy_home = tmp_path / ".jiuwen-memory"
    legacy_home.mkdir(parents=True)
    old = HostInstall(
        "codex-0000000000000000",
        "codex",
        "connector",
        "project",
        interpreter=sys.executable,
        memory_home=str(legacy_home),
    )
    CodexMcpWriter().merge(old)
    CodexHookWriter().merge(old)

    result = cli.main(
        ["connect", "codex", "--home", str(home.root), "--no-hooks", "--yes"]
    )

    assert result == 0
    hooks = (tmp_path / "codex" / "hooks.json").read_text(encoding="utf-8")
    assert old.install_id not in hooks
    stored = install_module._find_install(home, "codex")
    assert stored is not None and stored.state == "connected"


def test_no_hooks_reconnect_without_codex_hooks_file_succeeds(home, tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import HostInstall

    monkeypatch.setattr(CodexMcpWriter, "verify", staticmethod(_REAL_CODEX_MCP_VERIFY))
    monkeypatch.setattr(CodexHookWriter, "verify", staticmethod(_REAL_CODEX_HOOK_VERIFY))
    local_app_data = tmp_path / "localappdata"
    if os.name == "nt":
        monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
        legacy_home = local_app_data / "jiuwen-memory"
    else:
        monkeypatch.setenv("HOME", str(tmp_path))
        legacy_home = tmp_path / ".jiuwen-memory"
    legacy_home.mkdir(parents=True)
    old = HostInstall(
        "codex-0000000000000000",
        "codex",
        "connector",
        "project",
        interpreter=sys.executable,
        memory_home=str(legacy_home),
    )
    CodexMcpWriter().merge(old)

    result = cli.main(
        ["connect", "codex", "--home", str(home.root), "--no-hooks", "--yes"]
    )

    assert result == 0
    stored = install_module._find_install(home, "codex")
    assert stored is not None and stored.state == "connected"
    assert not (tmp_path / "codex" / "hooks.json").exists()
    launch = load_toml(
        (tmp_path / "codex" / "config.toml").read_text(encoding="utf-8")
    )["mcp_servers"]["jiuwen-memory"]
    assert launch["env"]["JIUWEN_MEMORY_INSTALL"] == stored.install_id


def test_default_hermes_reconnect_cleans_dead_legacy_hook(home, tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import HostInstall
    from jiuwen_memory_entry.local.hosts.hermes import HermesHookWriter, HermesMcpWriter

    hermes_home = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(hermes_home))
    if os.name == "nt":
        local_app_data = tmp_path / "localappdata"
        monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
        legacy_home = local_app_data / "jiuwen-memory"
    else:
        monkeypatch.setenv("HOME", str(tmp_path))
        legacy_home = tmp_path / ".jiuwen-memory"
    legacy_home.mkdir(parents=True)
    old = HostInstall(
        "hermes-0000000000000000",
        "hermes",
        "connector",
        "project",
        interpreter=sys.executable,
        memory_home=str(legacy_home),
    )
    HermesMcpWriter().merge(old)
    HermesHookWriter.merge(old)

    result = install_module.connect(home, "hermes", hooks=False, confirm=lambda _: True)

    assert result.state == "complete", result.message
    config = yaml.safe_load((hermes_home / "config.yaml").read_text(encoding="utf-8"))
    assert "memory" not in config
    assert not (hermes_home / "plugins" / "jiuwen_memory").exists()


def test_scan_state_restore_failure_is_reported_after_host_connect(
    home, tmp_path, monkeypatch
):
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path / "hermes"))
    connected = connect(home, "hermes", confirm=lambda _: True)
    assert connected.state == "complete"
    first = install_module._load_install(home, connected.install_id)
    assert first is not None
    install_module.disconnect(home, first.install_id)
    key = instance_key("hermes", asdict(install_module.install_instance_ref(first)))
    assert load_scan_grant(home).dismissed == (key,)

    def fail(*_args, **_kwargs):
        raise OSError("scan.json is not writable")

    monkeypatch.setattr(scan_module, "restore_after_connect", fail)

    result = connect(home, "hermes", confirm=lambda _: True, restore_scan=True)

    assert (result.state, result.issue) == ("partial", SCAN_IGNORE_RESTORE_FAILED)
    assert "scan state could not be restored" in result.message
    assert "scan include" in result.message
    stored = install_module._load_install(home, first.install_id)
    assert stored is not None and stored.state == "connected"
    assert load_scan_grant(home).dismissed == (key,)


def test_connect_reuses_the_provided_scan_snapshot(home, tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path / "hermes"))
    connected = connect(home, "hermes", confirm=lambda _: True)
    assert connected.state == "complete"
    first = install_module._load_install(home, connected.install_id)
    assert first is not None
    install_module.disconnect(home, first.install_id)
    key = instance_key("hermes", asdict(install_module.install_instance_ref(first)))
    assert load_scan_grant(home).dismissed == (key,)

    def fail(*_args, **_kwargs):
        raise AssertionError("connect must not take a second scan snapshot")

    monkeypatch.setattr(scan_module, "scan_ignore_snapshot", fail)

    result = connect(
        home,
        "hermes",
        confirm=lambda _: True,
        restore_scan=True,
        ignored_before=ScanIgnoreSnapshot(),
    )

    assert result.state == "complete"
    assert load_scan_grant(home).dismissed == (key,), "the caller snapshot decides what to restore"


def test_disconnect_waits_for_connect_restore_and_wins(home, tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path / "hermes"))
    connected = connect(home, "hermes", confirm=lambda _: True)
    assert connected.state == "complete"
    first = install_module._load_install(home, connected.install_id)
    assert first is not None
    install_module.disconnect(home, first.install_id)
    key = instance_key("hermes", asdict(install_module.install_instance_ref(first)))
    assert load_scan_grant(home).dismissed == (key,)

    restore_started = threading.Event()
    release = threading.Event()
    original = scan_module.restore_after_connect

    def blocked(_home, install, **kwargs):
        restore_started.set()
        assert release.wait(10)
        original(_home, install, **kwargs)

    monkeypatch.setattr(scan_module, "restore_after_connect", blocked)
    result = {}

    def reconnect():
        result["connect"] = cli.main(
            ["connect", "hermes", "--home", str(home.root), "--yes"]
        )

    worker = threading.Thread(target=reconnect)
    worker.start()
    assert restore_started.wait(10)
    disconnector = threading.Thread(
        target=install_module.disconnect, args=(home, first.install_id)
    )
    disconnector.start()
    disconnector.join(0.3)
    assert disconnector.is_alive(), "disconnect must wait for the connect instance lock"
    release.set()
    worker.join(10)
    disconnector.join(10)

    assert not worker.is_alive() and not disconnector.is_alive()
    assert result.get("connect") == 0
    stored = install_module._load_install(home, first.install_id)
    assert stored is not None and stored.state == "disconnected"
    assert load_scan_grant(home).dismissed == (key,)


def _recorded_codex_bridge(tmp_path, monkeypatch, recorded_home):
    host_home = tmp_path / "codex"
    host_home.mkdir()
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(host_home))
    home = MemoryHome(tmp_path / "state")
    install_id = "codex-1234567890abcdef"
    launch = install_module.HostInstall(
        install_id,
        "codex",
        install_id,
        "default",
        interpreter=str(tmp_path / "runtime" / "python"),
        memory_home=recorded_home,
    )
    entries = CodexMcpWriter.merge(launch)
    install = install_module.Installation(
        install_id,
        "codex",
        install_id,
        Scope(org="local", user=install_id),
        "default",
        state=install_module.STATE_CONNECTED,
        entries=[install_module._entry_record(entry) for entry in entries],
        instance=install_module.InstanceRef("codex", str(host_home.resolve())),
    )
    install_module._write_record(home, install)
    return home, install, launch


def test_recorded_bridge_accepts_current_home_after_path_normalization(
    tmp_path, monkeypatch,
):
    home = MemoryHome(tmp_path / "state")
    recorded_home = str(home.root / ".." / home.root.name)
    state, install, launch = _recorded_codex_bridge(tmp_path, monkeypatch, recorded_home)

    managed = install_module.recorded_bridge(state, install)

    assert managed.mcp_server() == launch.mcp_server()
    assert managed.memory_home == recorded_home


def test_recorded_bridge_rejects_an_entry_for_another_local_home(tmp_path, monkeypatch):
    other_home = MemoryHome(tmp_path / "old-state")
    state, install, _launch = _recorded_codex_bridge(
        tmp_path, monkeypatch, str(other_home.root.resolve()),
    )

    with pytest.raises(install_module.BridgeCheckError) as raised:
        install_module.recorded_bridge(state, install)

    assert raised.value.code == "mcp_config_changed"


def test_recorded_bridge_accepts_an_implicit_home_only_when_it_resolves_here(
    tmp_path, monkeypatch,
):
    state, install, _launch = _recorded_codex_bridge(tmp_path, monkeypatch, "")
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(state.root))

    assert install_module.recorded_bridge(state, install).memory_home == ""

    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(tmp_path / "another-home"))
    with pytest.raises(install_module.BridgeCheckError) as raised:
        install_module.recorded_bridge(state, install)
    assert raised.value.code == "mcp_config_changed"
