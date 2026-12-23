"""Startup refresh updates only skills still owned by this service."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import Scope
from jiuwen_memory_entry.local import host_refresh, portal_agents
from jiuwen_memory_entry.local.home import MemoryHome
from jiuwen_memory_entry.local.host_refresh import refresh_installed_hosts
from jiuwen_memory_entry.local.hosts import HostInstall
from jiuwen_memory_entry.local.hosts import skill as skill_module
from jiuwen_memory_entry.local.hosts.codex import CodexMcpWriter
from jiuwen_memory_entry.local.hosts.hermes import HermesMcpWriter
from jiuwen_memory_entry.local.hosts.registry import HOSTS
from jiuwen_memory_entry.local.hosts.skill import MemorySkillWriter, _digest
from jiuwen_memory_entry.local.http_agents import HttpAgentTarget
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    STATE_DISCONNECTED,
    Installation,
    InstanceRef,
    _entry_record,
    _load_install,
    _write_record,
)
from jiuwen_memory_entry.local.mcp_check import BridgeCheckError, expected_contract_digest
from jiuwen_memory_entry.local.portal_agents import PortalAgentConnections
from jiuwen_memory_entry.local.scan import ScanGrant, save_scan_grant

pytestmark = pytest.mark.unit
INSTALL_ID = "codex-0123456789abcdef"


def _install_old_skill(tmp_path, monkeypatch, *, second_id: str = "", http_url: str = ""):
    host_home = tmp_path / "codex"
    host_home.mkdir()
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(host_home))
    source = tmp_path / "old-skill.md"
    source.write_text("old managed skill\n", encoding="utf-8")
    monkeypatch.setattr(skill_module, "_source_path", lambda: source)
    state = MemoryHome(tmp_path / "state")
    host = HostInstall(
        INSTALL_ID, "codex", INSTALL_ID, "default",
        memory_home=str(state.root), http_url=http_url,
    )
    entries = MemorySkillWriter().merge(host)
    mcp_entries = CodexMcpWriter.merge(host)
    if second_id:
        MemorySkillWriter().merge(HostInstall(
            second_id, "codex", second_id, "default",
            memory_home=str(state.root),
        ))
    install = Installation(
        INSTALL_ID, "codex", INSTALL_ID, Scope(org="local", user=INSTALL_ID),
        "default", state=STATE_CONNECTED,
        entries=[_entry_record(entry) for entry in (*entries, *mcp_entries)],
        hooks=False, instance=InstanceRef("codex", str(host_home.resolve())),
        mcp_check="verified",
    )
    _write_record(state, install)
    monkeypatch.setattr(
        host_refresh,
        "check_bridge",
        lambda managed, _directory: expected_contract_digest(managed),
    )
    return state, entries[0].path


def _new_template(tmp_path, monkeypatch):
    source = tmp_path / "new-skill.md"
    source.write_text("new managed skill\n", encoding="utf-8")
    monkeypatch.setattr(skill_module, "_source_path", lambda: source)
    return source


def test_refresh_updates_owned_skill_and_record_once(tmp_path, monkeypatch):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    source = _new_template(tmp_path, monkeypatch)

    first = refresh_installed_hosts(state)
    second = refresh_installed_hosts(state)

    assert [(item.host, item.status) for item in first] == [("codex", "updated")]
    assert [(item.host, item.status) for item in second] == [("codex", "unchanged")]
    assert skill.read_bytes() == source.read_bytes()
    manifest = json.loads(
        skill.with_name(".jiuwen-memory.json").read_text(encoding="utf-8")
    )
    assert manifest["content_digest"] == _digest(source.read_bytes())
    install = _load_install(state, INSTALL_ID)
    assert install is not None and install.entries[0]["raw"] == _digest(source.read_bytes())


def test_refresh_reuses_successful_contract_without_probing_again(tmp_path, monkeypatch):
    state, _skill = _install_old_skill(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(
        host_refresh,
        "check_bridge",
        lambda managed, _directory: (
            calls.append(managed.install_id),
            expected_contract_digest(managed),
        )[1],
    )

    first = refresh_installed_hosts(state)
    second = refresh_installed_hosts(state)

    assert first[0].status == "updated"
    assert second[0].status == "unchanged"
    assert calls == [INSTALL_ID]


def test_refresh_keeps_old_skill_when_bridge_contract_fails(tmp_path, monkeypatch):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    original = skill.read_bytes()
    _new_template(tmp_path, monkeypatch)

    def fail(*_args):
        raise BridgeCheckError("mcp_handshake_failed")

    monkeypatch.setattr(host_refresh, "check_bridge", fail)
    result = refresh_installed_hosts(state)

    assert result[0].status == "failed"
    assert result[0].reason == "mcp_handshake_failed"
    assert skill.read_bytes() == original
    assert _load_install(state, INSTALL_ID).mcp_check == "mcp_handshake_failed"


def test_refresh_keeps_http_skill_when_bridge_contract_fails(tmp_path, monkeypatch):
    url = "http://127.0.0.1:8137/portal/agent-mcp"
    state, skill = _install_old_skill(tmp_path, monkeypatch, http_url=url)
    original = skill.read_bytes()
    _new_template(tmp_path, monkeypatch)

    def fail(*_args):
        raise BridgeCheckError("mcp_handshake_failed")

    monkeypatch.setattr(host_refresh, "check_bridge", fail)

    result = refresh_installed_hosts(state, http_url=url)

    assert result[0].status == "failed"
    assert skill.read_bytes() == original
    assert _load_install(state, INSTALL_ID).mcp_check == "mcp_handshake_failed"


def test_refresh_worker_uses_saved_host_home_without_environment(tmp_path, monkeypatch):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    source = _new_template(tmp_path, monkeypatch)
    monkeypatch.delenv("JIUWEN_CODEX_HOME", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    save_scan_grant(
        state,
        ScanGrant(allowed=True, host_homes={"JIUWEN_CODEX_HOME": str(skill.parents[2])}),
    )

    result = portal_agents.run_action(state, "refresh", "")

    assert result["issues"] == []
    assert skill.read_bytes() == source.read_bytes()


def test_refresh_worker_reports_host_directory_mismatch(tmp_path, monkeypatch):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    original = skill.read_bytes()
    _new_template(tmp_path, monkeypatch)
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "different-codex-home"))
    save_scan_grant(state, ScanGrant(allowed=True))

    result = portal_agents.run_action(state, "refresh", "")

    assert result["issues"] == ["host_refresh:codex:skipped:host directory changed"]
    assert skill.read_bytes() == original


def test_refresh_hook_dispatches_through_host_registry(monkeypatch):
    calls = []
    install = SimpleNamespace(host="fake", hooks=True)
    host_install = HostInstall("fake-0123456789abcdef", "fake", "fake", "default")

    def refresher(record, managed, known_ids):
        calls.append((record, managed, known_ids))
        return "updated", ""

    spec = replace(HOSTS["codex"], name="fake", hook_refresher=refresher)
    monkeypatch.setitem(host_refresh.HOSTS, "fake", spec)
    monkeypatch.setattr(host_refresh, "_host_install", lambda _home, _record: host_install)

    assert host_refresh._refresh_hook(None, install, frozenset({"fake-id"})) == ("updated", "")
    assert calls == [(install, host_install, frozenset({"fake-id"}))]

    monkeypatch.setitem(
        host_refresh.HOSTS, "fake", replace(spec, hook_refresher=None),
    )
    assert host_refresh._refresh_hook(None, install, frozenset()) == ("unchanged", "")


def test_refresh_recovers_skill_written_before_manifest_update(tmp_path, monkeypatch):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    source = _new_template(tmp_path, monkeypatch)
    skill.write_bytes(source.read_bytes())

    result = refresh_installed_hosts(state)

    assert result[0].status == "updated"
    manifest = json.loads(
        skill.with_name(".jiuwen-memory.json").read_text(encoding="utf-8")
    )
    assert manifest["content_digest"] == _digest(source.read_bytes())
    install = _load_install(state, INSTALL_ID)
    assert install is not None and install.entries[0]["raw"] == _digest(source.read_bytes())


def test_refresh_reuses_new_skill_after_install_record_write_failure(tmp_path, monkeypatch):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    source = _new_template(tmp_path, monkeypatch)
    original_write = host_refresh._write_record

    def fail_record(*_args):
        raise OSError("record write failed")

    monkeypatch.setattr(host_refresh, "_write_record", fail_record)
    failed = refresh_installed_hosts(state)

    assert failed[0].status == "failed"
    assert skill.read_bytes() == source.read_bytes()

    monkeypatch.setattr(host_refresh, "_write_record", original_write)
    retried = refresh_installed_hosts(state)

    assert retried[0].status == "updated"
    install = _load_install(state, INSTALL_ID)
    assert install is not None and install.entries[0]["raw"] == _digest(source.read_bytes())


def test_refresh_continues_after_one_bridge_fails(tmp_path, monkeypatch):
    state, _codex_skill = _install_old_skill(tmp_path, monkeypatch)
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(hermes_home))
    hermes_id = "hermes-fedcba9876543210"
    host = HostInstall(
        hermes_id, "hermes", hermes_id, "default",
        memory_home=str(state.root), profile="work",
    )
    entries = [*MemorySkillWriter().merge(host), *HermesMcpWriter().merge(host)]
    _write_record(state, Installation(
        hermes_id, "hermes", hermes_id, Scope(org="local", user=hermes_id),
        "default", state=STATE_CONNECTED,
        entries=[_entry_record(entry) for entry in entries],
        hooks=False,
        instance=InstanceRef("hermes", str(hermes_home.resolve()), profile="work"),
        mcp_check="verified",
    ))
    source = _new_template(tmp_path, monkeypatch)

    def check(managed, _directory):
        if managed.install_id == INSTALL_ID:
            raise BridgeCheckError("mcp_handshake_failed")
        return expected_contract_digest(managed)

    monkeypatch.setattr(host_refresh, "check_bridge", check)
    results = {result.host: result for result in refresh_installed_hosts(state)}

    assert results["codex"].status == "failed"
    assert results["hermes"].status == "updated"
    hermes_skill = (
        hermes_home / "profiles/work/skills/jiuwen-memory/SKILL.md"
    )
    assert hermes_skill.read_bytes() == source.read_bytes()


def test_refresh_does_not_write_after_disconnect_during_probe(tmp_path, monkeypatch):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    original = skill.read_bytes()
    _new_template(tmp_path, monkeypatch)

    def disconnect_during_probe(managed, _directory):
        install = _load_install(state, INSTALL_ID)
        _write_record(state, replace(install, state=STATE_DISCONNECTED))
        return expected_contract_digest(managed)

    monkeypatch.setattr(host_refresh, "check_bridge", disconnect_during_probe)
    result = refresh_installed_hosts(state)

    assert result[0].status == "skipped"
    assert skill.read_bytes() == original
    assert _load_install(state, INSTALL_ID).state == STATE_DISCONNECTED


def test_refresh_marks_remaining_install_unchecked_at_budget(tmp_path, monkeypatch):
    state = MemoryHome(tmp_path / "state")
    instance = InstanceRef("codex", str((tmp_path / "codex").resolve()))
    for install_id in ("codex-0000000000000000", "codex-1111111111111111"):
        _write_record(state, Installation(
            install_id, "codex", install_id, Scope(org="local", user=install_id),
            "default", state=STATE_CONNECTED, instance=instance,
        ))
    now = [0.0]
    checked = []

    def refresh_one(_home, install, _known_ids, _http_url):
        checked.append(install.install_id)
        now[0] += host_refresh.REFRESH_BUDGET_SECONDS + 1
        return host_refresh.HostRefreshResult(install.install_id, install.host, "updated")

    monkeypatch.setattr(host_refresh, "monotonic", lambda: now[0])
    monkeypatch.setattr(host_refresh, "_refresh_one", refresh_one)
    results = refresh_installed_hosts(state)

    assert checked == ["codex-0000000000000000"]
    assert [(result.status, result.reason) for result in results] == [
        ("updated", ""),
        ("unchecked", "refresh budget exhausted"),
    ]


def test_refresh_keeps_user_modified_skill(tmp_path, monkeypatch):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    _new_template(tmp_path, monkeypatch)
    skill.write_text("edited by user\n", encoding="utf-8")

    result = refresh_installed_hosts(state)

    assert result[0].status == "blocked"
    assert result[0].reason == "skill was modified"
    assert skill.read_text(encoding="utf-8") == "edited by user\n"


def test_refresh_does_not_recreate_deleted_skill(tmp_path, monkeypatch):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    _new_template(tmp_path, monkeypatch)
    skill.unlink()

    result = refresh_installed_hosts(state)

    assert result[0].status == "blocked"
    assert result[0].reason == "skill file is missing"
    assert not skill.exists()


def test_refresh_restores_skill_if_manifest_write_fails(tmp_path, monkeypatch):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    original = skill.read_bytes()
    _new_template(tmp_path, monkeypatch)

    def fail_manifest(*_args):
        raise OSError("manifest write failed")

    monkeypatch.setattr(skill_module, "atomic_host_text", fail_manifest)
    result = refresh_installed_hosts(state)

    assert result[0].status == "failed"
    assert skill.read_bytes() == original


def test_refresh_does_not_overwrite_skill_shared_with_another_service(
    tmp_path, monkeypatch,
):
    state, skill = _install_old_skill(
        tmp_path, monkeypatch, second_id="codex-fedcba9876543210",
    )
    source = _new_template(tmp_path, monkeypatch)

    result = refresh_installed_hosts(state)

    assert result[0].status == "blocked"
    assert result[0].reason == "skill is shared with another service"
    assert skill.read_bytes() != source.read_bytes()


@pytest.mark.parametrize("entry", ["local", "http"])
def test_portal_startup_runs_refresh_worker(tmp_path, monkeypatch, entry):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    target = (
        HttpAgentTarget(8137, Scope(org="local", user="tester"))
        if entry == "http"
        else None
    )
    if entry == "local":
        monkeypatch.delenv("CODEX_HOME", raising=False)
        operator_homes = state.run_dir / "portal-operator"
        operator_homes.mkdir(parents=True)
        (operator_homes / "host-homes.json").write_text(
            json.dumps({"JIUWEN_CODEX_HOME": str(skill.parents[2])}),
            encoding="utf-8",
        )
        monkeypatch.delenv("JIUWEN_CODEX_HOME", raising=False)
    captured = []

    def run(command, **kwargs):
        captured.append((command, kwargs["env"]))
        kwargs["stdout"].write(json.dumps({"issues": []}).encode())
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(portal_agents.subprocess, "run", run)
    connections = PortalAgentConnections(
        state, lambda *_: True, operator_homes=entry == "local", http=target,
    )
    connections.start_host_refresh()
    connections.stop_host_refresh()

    assert len(captured) == 1
    command, env = captured[0]
    assert command[command.index("refresh"):] == (
        ["refresh", "", "8137", json.dumps({"org": "local", "space": "", "user": "tester",
                                             "agent": "", "session": ""}), "127.0.0.1"]
        if entry == "http" else ["refresh", ""]
    )
    if entry == "local":
        assert env["JIUWEN_CODEX_HOME"] == str(skill.parents[2])


@pytest.mark.parametrize("damage", ["missing", "invalid"])
def test_strict_host_refresh_skips_without_default_directory_fallback(
    tmp_path, monkeypatch, damage,
):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    original = skill.read_bytes()
    operator_homes = state.run_dir / "portal-operator"
    operator_homes.mkdir(parents=True)
    if damage == "invalid":
        (operator_homes / "host-homes.json").write_text("{", encoding="utf-8")
    monkeypatch.delenv("JIUWEN_CODEX_HOME", raising=False)
    calls = []
    monkeypatch.setattr(portal_agents.subprocess, "run", lambda *a, **k: calls.append(a))
    connections = PortalAgentConnections(
        state, lambda *_: True, operator_homes=True,
    )

    connections.start_host_refresh()
    connections.stop_host_refresh()

    assert calls == []
    assert skill.read_bytes() == original
    status = connections.request({"action": "status"}, object())
    assert "operator_homes_unavailable" in status["issues"]
