"""connect/disconnect: idempotent steps, merge-only host writes, revocation (F17 D5)."""

from __future__ import annotations

# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
import hashlib
import json
import os
import shlex
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path

import pytest
import yaml

from jiuwen_memory.api import LocalTokenStore, Scope, ValidationError, token_digest
from jiuwen_memory_entry.local import cli
from jiuwen_memory_entry.local import discovery as discovery_module
from jiuwen_memory_entry.local import install as install_module
from jiuwen_memory_entry.local import maintenance as maintenance_module
from jiuwen_memory_entry.local import scan as scan_module
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.hosts.codex import CodexHookWriter, CodexMcpWriter
from jiuwen_memory_entry.local.hosts.dsh import DshHookWriter
from jiuwen_memory_entry.local.hosts.registry import HOSTS
from jiuwen_memory_entry.local.install import connect, disconnect
from jiuwen_memory_entry.local.locks import file_lock
from jiuwen_memory_entry.local.scan import (
    SCAN_IGNORE_RESTORE_FAILED,
    ScanIgnoreSnapshot,
    instance_key,
    load_scan_grant,
)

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


@pytest.mark.parametrize("host", ["codex", "dsh", "hermes"])
def test_ambiguous_legacy_config_reports_a_specific_migration_issue(
    home, tmp_path, monkeypatch, host
):
    import sys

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
    assert str(dsh.marker) in out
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
    card = next(c for c in cards if c.get("install_ids") == [first.install_id])
    assert card["conflict"] and card["target"] is None
    command = shlex.split(card["cleanup_command"])
    assert command == ["jiuwen-memory", "disconnect", first.install_id, "--home", str(home.root)]

    dsh.installed["desktop"] = None  # Plugin query failed.
    assert cli.main(command[1:]) == 1
    dsh.installed["desktop"] = False  # Removed in DSH.
    assert cli.main(command[1:]) == 0
    assert dsh.removed == []
    retry = _connect_dsh(home)
    assert retry.state == "complete" and dsh.installed["desktop"]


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

    from jiuwen_memory_entry.local.hosts import EntryRef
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
        item["command"] for item in hooks["hooks"]["UserPromptSubmit"]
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
        for item in remaining["hooks"]["UserPromptSubmit"]
    ), "disconnecting the second config root must not touch the first"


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


def test_hermes_reconnect_keeps_modified_skill_and_rechecks_mcp(home, tmp_path, monkeypatch):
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
    skill_before, manifest_before = skill.read_bytes(), manifest.read_bytes()

    def configured_server():
        config_path = hermes / "config.yaml"
        if not config_path.exists():
            return None
        config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        return (config.get("mcp_servers") or {}).get("jiuwen-memory")

    kept = disconnect(home, first.install_id)

    assert len(kept) == 1 and kept[0].layer == "skill"
    assert configured_server() is None
    assert skill.read_bytes() == skill_before
    assert manifest.read_bytes() == manifest_before
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    assert store.resolve(old_token) is None
    store.close()

    second = connect(home, "hermes", hooks=False, preserve_modified_skill=True)

    assert second.state == "complete", second.message
    assert second.install_id == first.install_id
    assert second.preserved_modified_skill
    assert configured_server()["env"]["JIUWEN_MEMORY_INSTALL"] == (
        first.install_id
    )
    new_token = (home.installs_dir / second.install_id / "token").read_text().strip()
    assert new_token != old_token
    assert skill.read_bytes() == skill_before
    assert manifest.read_bytes() == manifest_before
    assert bridge_checks == [first.install_id, first.install_id]

    kept = disconnect(home, second.install_id)

    assert len(kept) == 1 and kept[0].layer == "skill"
    assert configured_server() is None
    assert skill.read_bytes() == skill_before
    assert manifest.read_bytes() == manifest_before

    (hermes / "config.yaml").write_text(
        yaml.safe_dump({"mcp_servers": {"jiuwen-memory": {"command": "other-server"}}}),
        encoding="utf-8",
    )
    failed = connect(home, "hermes", hooks=False, preserve_modified_skill=True)

    assert failed.state == "incomplete"
    assert failed.issue == "host_config_conflict"
    assert skill.read_bytes() == skill_before
    assert manifest.read_bytes() == manifest_before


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
