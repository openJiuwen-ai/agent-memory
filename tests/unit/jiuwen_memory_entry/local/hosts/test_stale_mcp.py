"""Recover only bridges with explicit ownership and guide ambiguous legacy entries."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import replace
from tomllib import loads as load_toml

import pytest
import tomlkit
import yaml

from jiuwen_memory_entry.local.hosts import (
    HostConfigConflict,
    HostInstall,
    LegacyHostConfigConflict,
)
from jiuwen_memory_entry.local.hosts.codex import CodexHookWriter, CodexMcpWriter
from jiuwen_memory_entry.local.hosts.hermes import HermesMcpWriter
from jiuwen_memory_entry.local.hosts.skill import MemorySkillWriter

pytestmark = pytest.mark.unit


@pytest.fixture(params=["codex", "hermes"])
def bridge_case(request, tmp_path, monkeypatch):
    host = request.param
    service = tmp_path / "service"
    (service / "installs").mkdir(parents=True)
    host_home = tmp_path / host
    host_home.mkdir()
    monkeypatch.setenv(f"JIUWEN_{host.upper()}_HOME", str(host_home))
    current = HostInstall(
        f"{host}-1111111111111111", host, "connector", "project",
        interpreter=sys.executable, memory_home=str(service),
    )
    old = replace(current, install_id=f"{host}-0000000000000000")
    writer = CodexMcpWriter() if host == "codex" else HermesMcpWriter()
    path = host_home / ("config.toml" if host == "codex" else "config.yaml")
    return current, old, writer, path


def _write_servers(path, host, entry):
    data = {"mcp_servers": {"jiuwen-memory": entry, "other": {"command": "keep"}}}
    text = tomlkit.dumps(data) if host == "codex" else yaml.safe_dump(data)
    path.write_text(text, encoding="utf-8")


def _servers(path, host):
    text = path.read_text(encoding="utf-8")
    data = load_toml(text) if host == "codex" else yaml.safe_load(text)
    return data["mcp_servers"]


def test_explicit_same_home_orphan_can_reconnect_and_disconnect(bridge_case):
    current, old, writer, path = bridge_case
    _write_servers(path, current.host, old.mcp_server())

    entries = writer.merge(current)

    assert writer.verify(current)
    assert entries[0].value["previous_install_id"] == old.install_id
    assert _servers(path, current.host)["jiuwen-memory"] == current.mcp_server()
    assert writer.rollback(current, entries) == []
    assert _servers(path, current.host) == {"other": {"command": "keep"}}


def test_legacy_without_home_has_guidance_and_keeps_config(bridge_case):
    current, old, writer, path = bridge_case
    entry = old.mcp_server()
    entry["env"] = {"JIUWEN_MEMORY_INSTALL": old.install_id}
    _write_servers(path, current.host, entry)
    before = path.read_bytes()

    with pytest.raises(LegacyHostConfigConflict) as failure:
        writer.merge(current)

    assert failure.value.code == "legacy_host_config"
    assert "Back up" in str(failure.value)
    assert "JIUWEN_MEMORY_HOME" in str(failure.value)
    assert "other services" in str(failure.value)
    assert path.read_bytes() == before


def test_recovered_mcp_rollback_keeps_user_edits(bridge_case):
    current, old, writer, path = bridge_case
    _write_servers(path, current.host, old.mcp_server())
    entries = writer.merge(current)
    edited = current.mcp_server()
    edited["env"]["CUSTOM_ENV"] = "keep"
    _write_servers(path, current.host, edited)
    before = path.read_bytes()

    assert writer.rollback(current, entries) == entries
    assert path.read_bytes() == before


def test_hermes_legacy_bare_python_requires_manual_home_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path))
    service = tmp_path / "service"
    service.mkdir()
    current = HostInstall(
        "hermes-1111111111111111", "hermes", "connector", "project",
        interpreter=sys.executable, memory_home=str(service),
    )
    old_id = "hermes-0000000000000000"
    path = tmp_path / "config.yaml"
    entry = {
        "command": "python",
        "args": ["-m", "jiuwen_memory_adapter.continuity.mcp"],
        "env": {"JIUWEN_MEMORY_INSTALL": old_id},
    }
    _write_servers(path, "hermes", entry)
    before = path.read_bytes()

    with pytest.raises(LegacyHostConfigConflict):
        HermesMcpWriter.merge(current)
    assert path.read_bytes() == before

    # Model the user's explicit edits after verifying the original service directory.
    entry["env"]["JIUWEN_MEMORY_HOME"] = str(service)
    entry["command"] = sys.executable
    _write_servers(path, "hermes", entry)
    entries = HermesMcpWriter.merge(current)
    assert HermesMcpWriter.verify(current)
    assert entries[0].value["previous_install_id"] == old_id


@pytest.mark.parametrize("case", ["live_old", "other_home", "http", "custom", "args"])
def test_recovery_rejects_active_foreign_and_edited_entries(bridge_case, tmp_path, case):
    current, old, writer, path = bridge_case
    if case == "live_old":
        (tmp_path / "service" / "installs" / old.install_id).mkdir()
    elif case == "other_home":
        other_home = tmp_path / "other-service"
        other_home.mkdir()
        old = replace(old, memory_home=str(other_home))
    elif case == "http":
        old = replace(old, http_url="http://127.0.0.1:8137/portal/agent-mcp")
    entry = old.mcp_server()
    if case == "custom":
        entry["enabled"] = False
    elif case == "args":
        entry["args"].append("--custom")
    _write_servers(path, current.host, entry)
    before = path.read_bytes()

    with pytest.raises(HostConfigConflict):
        writer.merge(current)

    assert path.read_bytes() == before


def test_recovered_skill_releases_only_the_old_owner(bridge_case):
    current, old, _writer, _path = bridge_case
    skill_writer = MemorySkillWriter()
    old_entries = skill_writer.merge(old)
    sibling = replace(current, install_id=f"{current.host}-2222222222222222")
    sibling_entries = skill_writer.merge(sibling)
    recovered = replace(current, previous_install_id=old.install_id)

    current_entries = skill_writer.merge(recovered)

    manifest_path = old_entries[0].path.with_name(".jiuwen-memory.json")
    owners = json.loads(manifest_path.read_text(encoding="utf-8"))["install_ids"]
    assert set(owners) == {current.install_id, sibling.install_id}
    assert skill_writer.rollback(current, current_entries) == []
    assert skill_writer.verify(sibling)
    assert skill_writer.rollback(sibling, sibling_entries) == []
    assert not old_entries[0].path.exists()


def test_recovered_codex_hooks_keep_custom_and_other_install_commands(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path))
    service = tmp_path / "service"
    service.mkdir()
    current = HostInstall(
        "codex-1111111111111111", "codex", "connector", "project",
        memory_home=str(service), previous_install_id="codex-0000000000000000",
    )
    old = replace(current, install_id=current.previous_install_id, previous_install_id="")
    sibling = replace(current, install_id="codex-2222222222222222", previous_install_id="")
    CodexHookWriter.merge(old)
    CodexHookWriter.merge(sibling)
    hooks_path = tmp_path / "hooks.json"
    hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
    custom = {"type": "command", "command": "custom-memory-hook"}
    edited = {
        "type": "command",
        "command": f"jiuwen-memory hook codex Stop --install {old.install_id} --custom",
    }
    hooks["hooks"]["Stop"].extend([custom, edited])
    hooks_path.write_text(json.dumps(hooks), encoding="utf-8")

    CodexHookWriter.merge(current)

    hooks = json.loads(hooks_path.read_text(encoding="utf-8"))["hooks"]
    for event in ("UserPromptSubmit", "Stop"):
        commands = [cmd["command"] for group in hooks[event] for cmd in group.get("hooks", [])]
        assert len(commands) == 2
        assert all(old.install_id not in command for command in commands)
        for install in (current, sibling):
            assert any(f"hook codex {event} --install {install.install_id}" in c for c in commands)
    assert custom in hooks["Stop"] and edited in hooks["Stop"]


def test_dead_bridge_from_legacy_default_home_recovers(bridge_case, tmp_path, monkeypatch):
    current, old, writer, path = bridge_case
    if os.name == "nt":
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        legacy_home = tmp_path / "jiuwen-memory"
    else:
        monkeypatch.setenv("HOME", str(tmp_path))
        legacy_home = tmp_path / ".jiuwen-memory"
    legacy_home.mkdir()
    (legacy_home / "installs" / f"{old.host}-2222222222222222").mkdir(parents=True)
    (legacy_home / "data").mkdir()
    (legacy_home / "data" / "tokens.db").write_bytes(b"")
    (legacy_home / "service.yaml").write_text("legacy\n", encoding="utf-8")
    old = replace(old, memory_home=str(legacy_home))
    _write_servers(path, current.host, old.mcp_server())

    entries = writer.merge(current)

    assert writer.verify(current)
    assert entries[0].value["previous_install_id"] == old.install_id
    assert _servers(path, current.host)["jiuwen-memory"] == current.mcp_server()


def test_live_install_in_legacy_default_home_is_preserved(bridge_case, tmp_path, monkeypatch):
    current, old, writer, path = bridge_case
    if os.name == "nt":
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        legacy_home = tmp_path / "jiuwen-memory"
    else:
        monkeypatch.setenv("HOME", str(tmp_path))
        legacy_home = tmp_path / ".jiuwen-memory"
    (legacy_home / "installs" / old.install_id).mkdir(parents=True)
    old = replace(old, memory_home=str(legacy_home))
    _write_servers(path, current.host, old.mcp_server())
    before = path.read_bytes()

    with pytest.raises(HostConfigConflict):
        writer.merge(current)

    assert path.read_bytes() == before


def test_unresolvable_legacy_default_home_keeps_conflict(bridge_case, tmp_path, monkeypatch):
    from jiuwen_memory.api import ValidationError
    from jiuwen_memory_entry.local import home as local_home

    current, old, writer, path = bridge_case
    legacy_home = tmp_path / "legacy"
    legacy_home.mkdir()
    old = replace(old, memory_home=str(legacy_home))
    _write_servers(path, current.host, old.mcp_server())
    before = path.read_bytes()

    def unavailable(env=None):
        raise ValidationError(
            "LOCALAPPDATA is unavailable; set JIUWEN_MEMORY_HOME to a data directory"
        )

    monkeypatch.setattr(local_home, "default_home", unavailable)

    with pytest.raises(HostConfigConflict):
        writer.merge(current)

    assert path.read_bytes() == before


def test_confirmed_replacement_removes_all_jiuwen_hooks_even_when_new_hooks_are_off(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path))
    path = tmp_path / "hooks.json"
    old = {
        "type": "command",
        "command": "jiuwen-memory hook codex Stop --install codex-0000000000000000",
    }
    custom = {"type": "command", "command": "custom-hook"}
    path.write_text(
        json.dumps({"hooks": {"Stop": [old, custom]}}, indent=2) + "\n",
        encoding="utf-8",
    )
    writer = CodexHookWriter()
    preview = HostInstall("", "codex", "", "")
    planned = writer.replacement_conflicts(preview)
    install = HostInstall(
        "codex-1111111111111111",
        "codex",
        "connector",
        "default",
        hooks_enabled=False,
        replacements=planned,
        require_replacement_confirmation=True,
    )

    writer.merge(install)

    hooks = json.loads(path.read_text(encoding="utf-8"))["hooks"]["Stop"]
    assert hooks == [custom]
    assert writer.verify(install)
