"""Startup refresh updates only skills still owned by this service."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import Scope
from jiuwen_memory_adapter.codex.hooks import HOOK_PROBE_OUTPUT
from jiuwen_memory_entry.local import host_refresh, portal_agents
from jiuwen_memory_entry.local.home import MemoryHome
from jiuwen_memory_entry.local.host_refresh import refresh_installed_hosts
from jiuwen_memory_entry.local.hosts import HostInstall
from jiuwen_memory_entry.local.hosts import hermes as hermes_module
from jiuwen_memory_entry.local.hosts import skill as skill_module
from jiuwen_memory_entry.local.hosts.codex import CodexHookWriter, CodexMcpWriter
from jiuwen_memory_entry.local.hosts.hermes import HermesHookWriter, HermesMcpWriter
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
    _update_record,
    _write_record,
    finish_disconnect,
    set_sync_grant,
    set_sync_policy,
)
from jiuwen_memory_entry.local.mcp_check import BridgeCheckError, expected_contract_digest
from jiuwen_memory_entry.local.portal_agents import PortalAgentConnections
from jiuwen_memory_entry.local.scan import ScanGrant, save_scan_grant
from jiuwen_memory_entry.local.sync.grant import SyncGrant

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


def _hermes_refresh_state(tmp_path, monkeypatch, *, seed_existing: bool = False):
    hermes_home = tmp_path / "hermes"
    package = tmp_path / "package"
    package.mkdir()
    (package / "provider.py").write_text("version = 1", encoding="utf-8")
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(hermes_home))
    monkeypatch.setattr(hermes_module, "_plugin_source", lambda: package)
    skill_source = tmp_path / "skill.md"
    skill_source.write_text("current skill\n", encoding="utf-8")
    monkeypatch.setattr(skill_module, "_source_path", lambda: skill_source)
    if seed_existing:
        HermesHookWriter.merge(HostInstall(
            "hermes-0000000000000000", "hermes", "hermes-0000000000000000", "default",
            profile="work",
        ))
    state = MemoryHome(tmp_path / "state")
    install_id = "hermes-0123456789abcdef"
    host = HostInstall(
        install_id, "hermes", install_id, "default",
        memory_home=str(state.root), profile="work",
    )
    entries = [
        *MemorySkillWriter().merge(host),
        *HermesMcpWriter().merge(host),
        *HermesHookWriter().merge(host),
    ]
    install = Installation(
        install_id, "hermes", install_id, Scope(org="local", user=install_id),
        "default", state=STATE_CONNECTED, profile="work", hooks=True,
        entries=[_entry_record(entry) for entry in entries],
        instance=InstanceRef("hermes", str(hermes_home.resolve()), profile="work"),
        mcp_check="verified",
    )
    _write_record(state, install)
    monkeypatch.setattr(
        host_refresh,
        "check_bridge",
        lambda managed, _directory: expected_contract_digest(managed),
    )
    return state, install_id, hermes_home, package


def _observed_hermes_identity(state, install_id):
    host = HostInstall(
        install_id, "hermes", install_id, "default",
        memory_home=str(state.root), profile="work",
    )
    status, _reason, identity = HermesHookWriter.refresh(
        host, frozenset({install_id}),
    )
    assert status == "unchanged"
    assert isinstance(identity, tuple)
    return identity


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


def test_refresh_does_not_probe_a_bridge_recorded_for_another_home(tmp_path, monkeypatch):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    install = _load_install(state, INSTALL_ID)
    assert install is not None
    copied = MemoryHome(tmp_path / "copied-state")
    _write_record(copied, install)
    original = skill.read_bytes()
    calls = []
    monkeypatch.setattr(
        host_refresh,
        "check_bridge",
        lambda *_args: calls.append("probe"),
    )

    result = refresh_installed_hosts(copied)

    assert [(item.host, item.status, item.reason) for item in result] == [
        ("codex", "failed", "mcp_config_changed"),
    ]
    assert calls == []
    assert skill.read_bytes() == original
    refreshed = _load_install(copied, INSTALL_ID)
    assert refreshed is not None
    assert refreshed.entries == install.entries
    assert refreshed.mcp_check == "mcp_config_changed"


def test_refresh_drops_an_observed_digest_when_the_probed_entry_changes(tmp_path, monkeypatch):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    _new_template(tmp_path, monkeypatch)
    install = _load_install(state, INSTALL_ID)
    assert install is not None
    original = skill.read_bytes()
    config_path = tmp_path / "codex" / "config.toml"
    mcp_record = next(
        record for record in install.entries if record.get("layer") == "mcp"
    )
    old_command = mcp_record["value"]["entry"]["command"]
    new_command = str(tmp_path / "other-runtime" / "python")

    def change_bridge(managed, _directory):
        entries = []
        for record in install.entries:
            if record.get("layer") != "mcp":
                entries.append(record)
                continue
            value = record["value"]
            updated = {**value, "entry": {**value["entry"], "command": new_command}}
            entries.append({**record, "value": updated})
        config_path.write_text(
            config_path.read_text(encoding="utf-8").replace(
                json.dumps(old_command), json.dumps(new_command),
            ),
            encoding="utf-8",
        )
        _write_record(state, replace(install, entries=entries))
        return expected_contract_digest(managed)

    monkeypatch.setattr(host_refresh, "check_bridge", change_bridge)

    result = refresh_installed_hosts(state)

    assert [(item.host, item.status, item.reason) for item in result] == [
        ("codex", "failed", "mcp_config_changed"),
    ]
    assert skill.read_bytes() == original
    refreshed = _load_install(state, INSTALL_ID)
    assert refreshed is not None
    entry = next(record for record in refreshed.entries if record.get("layer") == "mcp")
    assert entry["value"]["entry"]["command"] == new_command
    assert not entry["value"].get("contract_digest")
    assert refreshed.mcp_check == "mcp_config_changed"


def test_refresh_probes_the_recorded_codex_hook_after_runtime_changes(tmp_path, monkeypatch):
    state, _skill = _install_old_skill(tmp_path, monkeypatch)
    _new_template(tmp_path, monkeypatch)
    install = _load_install(state, INSTALL_ID)
    assert install is not None
    original = HostInstall(
        INSTALL_ID, "codex", INSTALL_ID, "default",
        interpreter=str(tmp_path / "old-runtime" / "python"),
        memory_home=str(state.root),
    )
    hooks = CodexHookWriter.merge(original)
    _write_record(state, replace(
        install,
        hooks=True,
        entries=[*install.entries, *(_entry_record(entry) for entry in hooks)],
    ))
    calls = []

    def run(command, **_kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout=HOOK_PROBE_OUTPUT)

    monkeypatch.setattr("jiuwen_memory_entry.local.hosts.codex.subprocess.run", run)

    result = refresh_installed_hosts(state)

    assert [(item.host, item.status, item.reason) for item in result] == [
        ("codex", "updated", ""),
    ]
    assert calls
    assert {command[0] for command in calls} == {original.interpreter}
    assert all(command[-1] == "--probe" for command in calls)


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


def test_refresh_worker_prefers_explicit_host_home_over_saved_grant(tmp_path, monkeypatch):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    original = skill.read_bytes()
    _new_template(tmp_path, monkeypatch)
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "explicit-codex-home"))
    save_scan_grant(
        state,
        ScanGrant(allowed=True, host_homes={"JIUWEN_CODEX_HOME": str(skill.parents[2])}),
    )

    result = portal_agents.run_action(state, "refresh", "")

    assert result["issues"] == ["host_refresh:codex:skipped:host directory changed"]
    assert skill.read_bytes() == original


def test_refresh_hook_dispatches_through_host_registry(monkeypatch):
    calls = []
    install = SimpleNamespace(host="fake", hooks=True)
    host_install = HostInstall("fake-0123456789abcdef", "fake", "fake", "default")

    def refresher(record, managed, known_ids):
        calls.append((record, managed, known_ids))
        return "updated", "", None

    spec = replace(HOSTS["codex"], name="fake", hook_refresher=refresher)
    monkeypatch.setitem(host_refresh.HOSTS, "fake", spec)
    monkeypatch.setattr(host_refresh, "_host_install", lambda _home, _record: host_install)
    refresh_hook = getattr(host_refresh, "_refresh_hook")

    assert refresh_hook(None, install, frozenset({"fake-id"})) == ("updated", "", None)
    assert calls == [(install, host_install, frozenset({"fake-id"}))]

    monkeypatch.setitem(
        host_refresh.HOSTS, "fake", replace(spec, hook_refresher=None),
    )
    assert refresh_hook(None, install, frozenset()) == ("unchanged", "", None)


def test_hermes_refresh_updates_plugin_identity_and_disconnect_removes_it(
    tmp_path, monkeypatch,
):
    state, install_id, hermes_home, package = _hermes_refresh_state(tmp_path, monkeypatch)
    (package / "provider.py").write_text("version = 2", encoding="utf-8")

    result = refresh_installed_hosts(state)

    assert [(item.host, item.status) for item in result] == [("hermes", "updated")]
    refreshed = _load_install(state, install_id)
    assert refreshed is not None
    plugin_entry = next(
        entry for entry in refreshed.entries
        if entry.get("layer") == "hook" and entry.get("section") == "plugin"
    )
    identity = _observed_hermes_identity(state, install_id)
    assert plugin_entry["value"]["digest"] == identity[2]
    assert plugin_entry["value"]["receipt"] == identity[3]
    assert not any(key.startswith("_transaction_") for key in plugin_entry["value"])

    kept = finish_disconnect(state, refreshed)

    assert not any(entry.section == "plugin" for entry in kept)
    assert not (hermes_home / "plugins/jiuwen_memory").exists()


def test_hermes_refresh_preserves_a_preexisting_plugin_on_disconnect(tmp_path, monkeypatch):
    state, install_id, hermes_home, _package = _hermes_refresh_state(
        tmp_path, monkeypatch, seed_existing=True,
    )
    before = _load_install(state, install_id)
    assert before is not None
    before_plugin = next(
        entry for entry in before.entries
        if entry.get("layer") == "hook" and entry.get("section") == "plugin"
    )
    identity = _observed_hermes_identity(state, install_id)
    before_plugin["value"].update(
        _transaction_identity=list(identity),
        _transaction_published=False,
    )
    _write_record(state, before)

    refresh_installed_hosts(state)

    refreshed = _load_install(state, install_id)
    assert refreshed is not None
    plugin_entry = next(
        entry for entry in refreshed.entries
        if entry.get("layer") == "hook" and entry.get("section") == "plugin"
    )
    assert plugin_entry["value"]["_transaction_published"] is False
    finish_disconnect(state, refreshed)
    assert (hermes_home / "plugins/jiuwen_memory").exists()


def test_hermes_refresh_repairs_identity_after_record_write_failure(tmp_path, monkeypatch):
    state, install_id, hermes_home, package = _hermes_refresh_state(tmp_path, monkeypatch)
    (package / "provider.py").write_text("version = 2", encoding="utf-8")
    write_record = getattr(host_refresh, "_write_record")
    calls = 0

    def fail_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("disk full")
        return write_record(*args, **kwargs)

    monkeypatch.setattr(host_refresh, "_write_record", fail_once)

    first = refresh_installed_hosts(state)
    assert first[0].status == "failed"
    second = refresh_installed_hosts(state)
    assert second[0].status == "updated"
    repaired = _load_install(state, install_id)
    assert repaired is not None
    plugin_entry = next(
        entry for entry in repaired.entries
        if entry.get("layer") == "hook" and entry.get("section") == "plugin"
    )
    identity = _observed_hermes_identity(state, install_id)
    assert plugin_entry["value"]["digest"] == identity[2]
    assert plugin_entry["value"]["receipt"] == identity[3]
    assert not any(key.startswith("_transaction_") for key in plugin_entry["value"])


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

    def fail_record(*_args):
        raise OSError("record write failed")

    with monkeypatch.context() as patched:
        patched.setattr(host_refresh, "_write_record", fail_record)
        failed = refresh_installed_hosts(state)

    assert failed[0].status == "failed"
    assert skill.read_bytes() == source.read_bytes()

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


def test_refresh_preserves_concurrent_sync_policy_and_takeover(tmp_path, monkeypatch):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    source = _new_template(tmp_path, monkeypatch)
    original_refresh = skill_module.MemorySkillWriter.refresh
    state.data_dir.mkdir(parents=True, exist_ok=True)

    def refresh_while_updating(host_install, *, known_install_ids):
        set_sync_policy(state, INSTALL_ID, allowed=False, interval=17)
        current = _load_install(state, INSTALL_ID)
        _update_record(
            state,
            current,
            takeover={"entry": {"section": "memory.provider", "value": {"enabled": False}}},
        )
        return original_refresh(host_install, known_install_ids=known_install_ids)

    monkeypatch.setattr(
        skill_module.MemorySkillWriter,
        "refresh",
        staticmethod(refresh_while_updating),
    )

    result = refresh_installed_hosts(state)

    assert result[0].status == "updated"
    stored = _load_install(state, INSTALL_ID)
    assert stored is not None
    assert stored.sync["allowed"] is False
    assert stored.sync["interval"] == 17
    assert stored.takeover["entry"]["value"] == {"enabled": False}
    assert stored.entries[0]["raw"] == _digest(source.read_bytes())
    assert skill.read_bytes() == source.read_bytes()


def test_refresh_preserves_concurrent_sync_grant(tmp_path, monkeypatch):
    state, _skill = _install_old_skill(tmp_path, monkeypatch)
    _new_template(tmp_path, monkeypatch)
    original_refresh = skill_module.MemorySkillWriter.refresh
    grant = SyncGrant(
        grant_id="grant-refresh",
        version=3,
        roots=(str(tmp_path / "source"),),
        types=frozenset({"fact"}),
        target_space="default",
        revoked=True,
    )

    def refresh_while_granting(host_install, *, known_install_ids):
        set_sync_grant(state, INSTALL_ID, grant)
        return original_refresh(host_install, known_install_ids=known_install_ids)

    monkeypatch.setattr(
        skill_module.MemorySkillWriter,
        "refresh",
        staticmethod(refresh_while_granting),
    )

    result = refresh_installed_hosts(state)

    assert result[0].status == "updated"
    stored = _load_install(state, INSTALL_ID)
    assert stored is not None
    assert stored.sync == grant.as_dict()


def test_refresh_skips_record_write_when_target_changes_during_host_write(
    tmp_path, monkeypatch,
):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    source = _new_template(tmp_path, monkeypatch)
    original_refresh = skill_module.MemorySkillWriter.refresh

    def refresh_then_disconnect(host_install, *, known_install_ids):
        result = original_refresh(host_install, known_install_ids=known_install_ids)
        current = _load_install(state, INSTALL_ID)
        _update_record(state, current, state=STATE_DISCONNECTED)
        return result

    monkeypatch.setattr(
        skill_module.MemorySkillWriter,
        "refresh",
        staticmethod(refresh_then_disconnect),
    )

    result = refresh_installed_hosts(state)

    assert (result[0].status, result[0].reason) == (
        "skipped", "installation changed during refresh",
    )
    stored = _load_install(state, INSTALL_ID)
    assert stored is not None and stored.state == STATE_DISCONNECTED
    assert stored.entries[0]["raw"] != _digest(source.read_bytes())
    assert skill.read_bytes() == source.read_bytes()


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

    def refresh_one(_home, install, _known_ids, _http_url, _deadline):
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


def test_refresh_checks_budget_before_starting_host_writes(tmp_path, monkeypatch):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    original = skill.read_bytes()
    _new_template(tmp_path, monkeypatch)
    install = _load_install(state, INSTALL_ID)
    assert install is not None
    monkeypatch.setattr(host_refresh, "monotonic", lambda: 1.0)

    result = getattr(host_refresh, "_refresh_one")(
        state, install, frozenset({INSTALL_ID}), "", 0.0,
    )

    assert (result.status, result.reason) == ("unchecked", "refresh budget exhausted")
    assert skill.read_bytes() == original
    assert _load_install(state, INSTALL_ID).entries == install.entries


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
        monkeypatch.delenv("JIUWEN_CODEX_HOME", raising=False)
        save_scan_grant(
            state,
            ScanGrant(
                allowed=True,
                host_homes={"JIUWEN_CODEX_HOME": str(skill.parents[2])},
            ),
        )
    captured = []

    def popen(command, **kwargs):
        captured.append((command, kwargs["env"]))
        kwargs["stdout"].write(json.dumps({"issues": []}).encode())
        return SimpleNamespace(wait=lambda timeout=None: 0, poll=lambda: 0)

    monkeypatch.setattr(portal_agents.subprocess, "Popen", popen)
    connections = PortalAgentConnections(
        state, lambda *_: True, operator_homes=entry == "local", http=target,
    )
    assert connections.start_host_refresh() is True
    connections.stop_host_refresh()

    assert len(captured) == 1
    command, env = captured[0]
    assert command[command.index("refresh"):] == (
        ["refresh", "", "8137", json.dumps({"org": "local", "space": "", "user": "tester",
                                             "agent": "", "session": ""}), "127.0.0.1"]
        if entry == "http" else ["refresh", ""]
    )
    if entry == "local":
        assert "JIUWEN_CODEX_HOME" not in env


@pytest.mark.parametrize("variable", ["JIUWEN_CODEX_HOME", "CODEX_HOME"])
def test_local_refresh_prefers_explicit_environment_over_saved_home(
    tmp_path, monkeypatch, variable,
):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    save_scan_grant(
        state,
        ScanGrant(
            allowed=True,
            host_homes={"JIUWEN_CODEX_HOME": str(skill.parents[2])},
        ),
    )
    explicit = tmp_path / "explicit-codex-home"
    if variable == "CODEX_HOME":
        monkeypatch.delenv("JIUWEN_CODEX_HOME", raising=False)
    monkeypatch.setenv(variable, str(explicit))
    captured = []

    def popen(command, **kwargs):
        captured.append(kwargs["env"])
        kwargs["stdout"].write(json.dumps({"issues": []}).encode())
        return SimpleNamespace(wait=lambda timeout=None: 0, poll=lambda: 0)

    monkeypatch.setattr(portal_agents.subprocess, "Popen", popen)
    connections = PortalAgentConnections(state, lambda *_: True, operator_homes=True)
    assert connections.start_host_refresh() is True
    connections.stop_host_refresh()

    assert len(captured) == 1
    assert captured[0][variable] == str(explicit)


@pytest.mark.parametrize("damage", ["missing", "invalid"])
def test_local_refresh_does_not_require_portal_host_home_snapshot(
    tmp_path, monkeypatch, damage,
):
    state, skill = _install_old_skill(tmp_path, monkeypatch)
    save_scan_grant(
        state,
        ScanGrant(
            allowed=True,
            host_homes={"JIUWEN_CODEX_HOME": str(skill.parents[2])},
        ),
    )
    operator_homes = state.run_dir / "portal-operator"
    operator_homes.mkdir(parents=True)
    if damage == "invalid":
        (operator_homes / "host-homes.json").write_text("{", encoding="utf-8")
    monkeypatch.delenv("JIUWEN_CODEX_HOME", raising=False)
    calls = []

    def popen(command, **kwargs):
        calls.append((command, kwargs["env"]))
        kwargs["stdout"].write(json.dumps({"issues": []}).encode())
        return SimpleNamespace(wait=lambda timeout=None: 0, poll=lambda: 0)

    monkeypatch.setattr(portal_agents.subprocess, "Popen", popen)
    connections = PortalAgentConnections(
        state, lambda *_: True, operator_homes=True,
    )

    assert connections.start_host_refresh() is True
    connections.stop_host_refresh()

    assert len(calls) == 1
    assert "JIUWEN_CODEX_HOME" not in calls[0][1]
    status = connections.request({"action": "status"}, object())
    assert "operator_homes_unavailable" not in status["issues"]


def test_start_host_refresh_reports_when_no_install_exists(tmp_path):
    state = MemoryHome(tmp_path / "state")
    connections = PortalAgentConnections(state, lambda *_: True, operator_homes=True)

    assert connections.start_host_refresh() is False


def test_stop_host_refresh_terminates_a_blocking_worker(tmp_path, monkeypatch):
    state, _skill = _install_old_skill(tmp_path, monkeypatch)
    created = threading.Event()
    processes = []
    real_popen = subprocess.Popen

    def blocking(_command, **kwargs):
        process = real_popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=kwargs["stdin"],
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
            creationflags=kwargs.get("creationflags", 0),
        )
        processes.append(process)
        created.set()
        return process

    monkeypatch.setattr(portal_agents.subprocess, "Popen", blocking)
    connections = PortalAgentConnections(state, lambda *_: True)
    assert connections.start_host_refresh() is True

    assert created.wait(timeout=5)
    connections.stop_host_refresh()

    assert len(processes) == 1
    assert processes[0].poll() is not None
