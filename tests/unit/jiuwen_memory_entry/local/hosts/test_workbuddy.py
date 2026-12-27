"""WorkBuddy MCP configuration is maintained per user-level edition."""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import replace
from pathlib import Path

import json5
import pytest

from jiuwen_memory.api import ValidationError
from jiuwen_memory_entry.local.hosts import (
    HostConfigConflict,
    HostInstall,
    LegacyHostConfigConflict,
)
from jiuwen_memory_entry.local.hosts.registry import HOSTS
from jiuwen_memory_entry.local.hosts.skill import MemorySkillWriter
from jiuwen_memory_entry.local.hosts.workbuddy import (
    WorkBuddyMcpWriter,
    detect_workbuddy,
)

pytestmark = pytest.mark.unit


def _server_name(install_id: str) -> str:
    return "jiuwen-memory-" + hashlib.sha256(install_id.encode("utf-8")).hexdigest()[:8]


def _install(edition: str = "community", install_id: str = "abcdef123456") -> HostInstall:
    return HostInstall(
        install_id, "workbuddy", "c", "p", edition=edition,
    )


def _both_homes(tmp_path, monkeypatch, *, create=True) -> tuple[Path, Path]:
    community = tmp_path / "workbuddy"
    enterprise = tmp_path / "codebuddy"
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(community))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(enterprise))
    if create:
        community.mkdir()
        enterprise.mkdir()
    return community, enterprise


def test_merge_writes_only_the_selected_edition(tmp_path, monkeypatch):
    community, enterprise = _both_homes(tmp_path, monkeypatch)
    install = _install()
    writer = WorkBuddyMcpWriter()

    entries = writer.merge(install)

    assert [entry.path for entry in entries] == [community / "mcp.json"]
    assert all(entry.created_file for entry in entries)
    assert writer.verify(install)
    servers = json.loads((community / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    assert list(servers) == [_server_name(install.install_id)]
    assert not (enterprise / "mcp.json").exists()


def test_merge_preserves_other_servers_in_the_selected_file(tmp_path, monkeypatch):
    community, enterprise = _both_homes(tmp_path, monkeypatch)
    for home in (community, enterprise):
        (home / "mcp.json").write_text(
            '{"mcpServers": {"other": {"command": "keep"}}}', encoding="utf-8"
        )
    install = _install()

    WorkBuddyMcpWriter().merge(install)

    servers = json.loads((community / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    assert servers["other"] == {"command": "keep"}
    assert _server_name(install.install_id) in servers
    assert json.loads((enterprise / "mcp.json").read_text(encoding="utf-8")) == {
        "mcpServers": {"other": {"command": "keep"}}
    }


def test_merge_and_rollback_preserve_jsonc_text(tmp_path, monkeypatch):
    community, enterprise = _both_homes(tmp_path, monkeypatch)
    path = community / "mcp.json"
    original = (
        "{\n"
        "  // keep this comment\n"
        '  "mcpServers": {\n'
        '    "other": {"command": "keep"}, // neighbor comment\n'
        "  },\n"
        '  "theme": "light",\n'
        "}\n"
    )
    path.write_text(original, encoding="utf-8")
    install = _install()
    writer = WorkBuddyMcpWriter()

    entries = writer.merge(install)

    text = path.read_text(encoding="utf-8")
    assert "// keep this comment" in text
    assert "// neighbor comment" in text
    assert _server_name(install.install_id) in json5.loads(text)["mcpServers"]
    assert writer.rollback(install, entries) == []
    assert "// keep this comment" in path.read_text(encoding="utf-8")
    assert "// neighbor comment" in path.read_text(encoding="utf-8")
    assert json5.loads(path.read_text(encoding="utf-8"))["mcpServers"] == {
        "other": {"command": "keep"}
    }


def test_merge_refuses_to_overwrite_a_user_modified_server(tmp_path, monkeypatch):
    community, _enterprise = _both_homes(tmp_path, monkeypatch)
    install = _install()
    name = _server_name(install.install_id)
    path = community / "mcp.json"
    path.write_text(
        json.dumps({"mcpServers": {name: {"command": "user-edited"}}}),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="was modified"):
        WorkBuddyMcpWriter().merge(install)

    assert json.loads(path.read_text(encoding="utf-8"))["mcpServers"][name] == {
        "command": "user-edited"
    }


def test_verify_requires_the_entry_in_the_selected_directory(tmp_path, monkeypatch):
    community, enterprise = _both_homes(tmp_path, monkeypatch)
    install = _install()
    writer = WorkBuddyMcpWriter()
    writer.merge(install)
    path = community / "mcp.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["mcpServers"].pop(_server_name(install.install_id))
    path.write_text(json.dumps(data), encoding="utf-8")

    assert not writer.verify(install)
    assert not (enterprise / "mcp.json").exists()


def test_rollback_removes_the_selected_edition_and_keeps_user_changes(tmp_path, monkeypatch):
    community, enterprise = _both_homes(tmp_path, monkeypatch)
    install = _install()
    writer = WorkBuddyMcpWriter()
    entries = writer.merge(install)
    path = community / "mcp.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["mcpServers"][_server_name(install.install_id)]["command"] = "user-edited"
    path.write_text(json.dumps(data), encoding="utf-8")

    kept = writer.rollback(install, entries)

    assert len(kept) == 1 and kept[0].path == path
    assert path.exists()
    assert not (enterprise / "mcp.json").exists()


def test_merge_accepts_host_written_mcp_defaults(tmp_path, monkeypatch):
    community, _enterprise = _both_homes(tmp_path, monkeypatch)
    install = _install()
    writer = WorkBuddyMcpWriter()
    name = _server_name(install.install_id)
    path = community / "mcp.json"
    path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    name: {
                        **install.mcp_server(),
                        "disabled": False,
                        "enabled": True,
                        "transport": "stdio",
                    },
                    "other": {"command": "keep"},
                }
            }
        ),
        encoding="utf-8",
    )

    entries = writer.merge(install)

    assert [entry.path for entry in entries] == [path]
    assert writer.verify(install)
    assert json.loads(path.read_text(encoding="utf-8"))["mcpServers"] == {
        name: install.mcp_server(),
        "other": {"command": "keep"},
    }


def test_rollback_removes_entry_with_host_written_mcp_defaults(tmp_path, monkeypatch):
    community, _enterprise = _both_homes(tmp_path, monkeypatch)
    install = _install()
    writer = WorkBuddyMcpWriter()
    entries = writer.merge(install)
    path = community / "mcp.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["mcpServers"][_server_name(install.install_id)].update(
        {"disabled": False, "enabled": True, "transport": "stdio"}
    )
    data["mcpServers"]["other"] = {"command": "keep"}
    path.write_text(json.dumps(data), encoding="utf-8")

    assert writer.rollback(install, entries) == []
    assert json.loads(path.read_text(encoding="utf-8"))["mcpServers"] == {
        "other": {"command": "keep"}
    }


@pytest.mark.parametrize(
    "change",
    [
        {"disabled": True},
        {"enabled": False},
        {"transport": "http"},
        {"timeout": 30},
        {"disabled": 0},
    ],
)
def test_rollback_keeps_non_default_mcp_edits(tmp_path, monkeypatch, change):
    community, _enterprise = _both_homes(tmp_path, monkeypatch)
    install = _install()
    writer = WorkBuddyMcpWriter()
    entries = writer.merge(install)
    path = community / "mcp.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["mcpServers"][_server_name(install.install_id)].update(change)
    path.write_text(json.dumps(data), encoding="utf-8")
    before = path.read_bytes()

    kept = writer.rollback(install, entries)

    assert len(kept) == 1 and kept[0].path == path
    assert path.read_bytes() == before


def test_rollback_treats_missing_server_as_cleaned(tmp_path, monkeypatch):
    community, _enterprise = _both_homes(tmp_path, monkeypatch)
    install = _install()
    writer = WorkBuddyMcpWriter()
    entries = writer.merge(install)
    path = community / "mcp.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["mcpServers"].pop(_server_name(install.install_id))
    data["mcpServers"]["other"] = {"command": "keep"}
    path.write_text(json.dumps(data), encoding="utf-8")
    before = path.read_bytes()

    assert writer.rollback(install, entries) == []
    assert path.read_bytes() == before


def test_broken_target_is_never_overwritten(tmp_path, monkeypatch):
    community, enterprise = _both_homes(tmp_path, monkeypatch)
    path = community / "mcp.json"
    broken = '{"mcpServers": {'
    path.write_text(broken, encoding="utf-8")

    with pytest.raises(ValueError, match="invalid JSONC"):
        WorkBuddyMcpWriter().merge(
            _install()
        )

    assert path.read_text(encoding="utf-8") == broken
    assert not (enterprise / "mcp.json").exists()


def test_enterprise_merge_does_not_touch_community(tmp_path, monkeypatch):
    community, enterprise = _both_homes(tmp_path, monkeypatch)
    install = _install("enterprise")

    entries = WorkBuddyMcpWriter().merge(install)

    assert [entry.path for entry in entries] == [enterprise / "mcp.json"]
    assert not (community / "mcp.json").exists()
    assert WorkBuddyMcpWriter().verify(install)


def test_merge_writes_only_the_existing_workbuddy_home(tmp_path, monkeypatch):
    community, enterprise = _both_homes(tmp_path, monkeypatch, create=False)
    community.mkdir()
    install = _install("community")

    entries = WorkBuddyMcpWriter().merge(install)

    assert [entry.path for entry in entries] == [community / "mcp.json"]
    assert not enterprise.exists()
    assert WorkBuddyMcpWriter().verify(install)


def test_merge_writes_only_the_existing_codebuddy_home(tmp_path, monkeypatch):
    community, enterprise = _both_homes(tmp_path, monkeypatch, create=False)
    enterprise.mkdir()
    install = _install("enterprise")

    entries = WorkBuddyMcpWriter().merge(install)

    assert [entry.path for entry in entries] == [enterprise / "mcp.json"]
    assert not community.exists()
    assert WorkBuddyMcpWriter().verify(install)


def test_merge_refuses_to_create_a_missing_workbuddy_home(tmp_path, monkeypatch):
    community, enterprise = _both_homes(tmp_path, monkeypatch, create=False)

    with pytest.raises(ValidationError, match="user directory not found"):
        WorkBuddyMcpWriter().merge(
            _install()
        )

    assert not community.exists() and not enterprise.exists()


def test_merge_creates_a_first_launch_community_home(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import windows_desktop

    community, enterprise = _both_homes(tmp_path, monkeypatch, create=False)
    executable = tmp_path / "Program Files" / "WorkBuddy" / "WorkBuddy.exe"
    monkeypatch.setattr(
        windows_desktop,
        "first_launch_executable",
        lambda host, home: executable,
    )

    entries = WorkBuddyMcpWriter().merge(_install())

    assert [entry.path for entry in entries] == [community / "mcp.json"]
    assert community.is_dir()
    assert WorkBuddyMcpWriter().verify(_install())
    assert not enterprise.exists()


def test_detect_workbuddy_still_identifies_installations_for_sync(
    tmp_path, monkeypatch
):
    community, enterprise = _both_homes(tmp_path, monkeypatch)
    (community / "mcp.json").write_text("{}", encoding="utf-8")
    (enterprise / "USER.md").write_text("profile\n", encoding="utf-8")

    assert detect_workbuddy(edition="community").edition == "community"
    assert detect_workbuddy(edition="enterprise").edition == "enterprise"


def test_registry_instance_requires_an_edition_when_both_exist(tmp_path, monkeypatch):
    community, enterprise = _both_homes(tmp_path, monkeypatch)

    with pytest.raises(ValidationError, match="multiple WorkBuddy editions"):
        HOSTS["workbuddy"].instance()

    assert HOSTS["workbuddy"].instance(edition="community")["config_root"] == str(
        community.resolve()
    )
    assert HOSTS["workbuddy"].instance(edition="enterprise")["config_root"] == str(
        enterprise.resolve()
    )


def test_registry_instance_defaults_to_the_only_existing_edition(
    tmp_path, monkeypatch
):
    community, enterprise = _both_homes(tmp_path, monkeypatch, create=False)
    community.mkdir()

    instance = HOSTS["workbuddy"].instance()

    assert instance["config_root"] == str(community.resolve())
    assert instance["edition"] == "community"
    assert not enterprise.exists()


def test_project_scope_writes_the_project_mcp_file(tmp_path, monkeypatch):
    community, _enterprise = _both_homes(tmp_path, monkeypatch, create=False)
    community.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    install = HostInstall(
        "abcdef123456",
        "workbuddy",
        "c",
        "p",
        edition="community",
        scope="project",
        project_root=str(project),
    )

    entries = WorkBuddyMcpWriter().merge(install)

    assert [entry.path for entry in entries] == [project / ".mcp.json"]
    assert WorkBuddyMcpWriter().verify(install)
    assert not (community / "mcp.json").exists()


def test_registry_instance_keeps_project_scope_separate(tmp_path, monkeypatch):
    community, _enterprise = _both_homes(tmp_path, monkeypatch, create=False)
    community.mkdir()
    project = tmp_path / "project"
    project.mkdir()

    instance = HOSTS["workbuddy"].instance(
        edition="community", scope="project", project_root=str(project),
    )

    assert instance == {
        "config_root": str(community.resolve()),
        "edition": "community",
        "scope": "project",
        "project_root": str(project.resolve()),
    }


def test_enterprise_legacy_config_file_is_not_an_installation_directory(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("JIUWEN_CODEBUDDY_HOME", raising=False)
    monkeypatch.delenv("JIUWEN_WORKBUDDY_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    legacy = tmp_path / ".codebuddy.json"
    legacy.write_text('{"mcpServers": {"other": {"command": "keep"}}}', encoding="utf-8")

    detection = detect_workbuddy(edition="enterprise")

    assert detection.state == "absent"
    assert detection.home is None


def test_merge_cleans_orphaned_same_home_server_and_preserves_jsonc(tmp_path, monkeypatch):
    community, _enterprise = _both_homes(tmp_path, monkeypatch)
    service = tmp_path / "service"
    (service / "installs").mkdir(parents=True)
    old = HostInstall(
        "workbuddy-0000000000000000", "workbuddy", "c", "p",
        edition="community", interpreter=sys.executable, memory_home=str(service),
    )
    current = replace(old, install_id="workbuddy-2222222222222222")
    path = community / "mcp.json"
    path.write_text(
        "{\n"
        "  // keep comment\n"
        '  "mcpServers": {\n'
        f'    "{_server_name(old.install_id)}": {json.dumps(old.mcp_server())},\n'
        '    "other": {"command": "keep"}, // neighbor\n'
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    writer = WorkBuddyMcpWriter()
    entries = writer.merge(current)

    text = path.read_text(encoding="utf-8")
    assert "// keep comment" in text and "// neighbor" in text
    servers = json5.loads(text)["mcpServers"]
    assert set(servers) == {_server_name(current.install_id), "other"}
    assert entries[0].value["previous_install_id"] == old.install_id
    assert writer.rollback(current, entries) == []
    assert json5.loads(path.read_text(encoding="utf-8"))["mcpServers"] == {
        "other": {"command": "keep"}
    }


def test_merge_cleans_orphaned_server_with_host_defaults_and_releases_skill(
    tmp_path, monkeypatch
):
    community, _enterprise = _both_homes(tmp_path, monkeypatch)
    service = tmp_path / "service"
    (service / "installs").mkdir(parents=True)
    old = HostInstall(
        "workbuddy-0000000000000000", "workbuddy", "c", "p",
        edition="community", interpreter=sys.executable, memory_home=str(service),
    )
    current = replace(old, install_id="workbuddy-2222222222222222")
    sibling = replace(old, install_id="workbuddy-3333333333333333")
    skill_writer = MemorySkillWriter()
    old_skill = skill_writer.merge(old)
    sibling_skill = skill_writer.merge(sibling)
    entry = {
        **old.mcp_server(),
        "disabled": False,
        "enabled": True,
        "transport": "stdio",
    }
    path = community / "mcp.json"
    path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    _server_name(old.install_id): entry,
                    "other": {"command": "keep"},
                }
            }
        ),
        encoding="utf-8",
    )

    entries = WorkBuddyMcpWriter().merge(current)

    servers = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
    assert set(servers) == {_server_name(current.install_id), "other"}
    assert entries[0].value["previous_install_id"] == old.install_id

    recovered = replace(
        current, previous_install_id=entries[0].value["previous_install_id"]
    )
    skill_entries = skill_writer.merge(recovered)
    manifest_path = old_skill[0].path.with_name(".jiuwen-memory.json")
    owners = json.loads(manifest_path.read_text(encoding="utf-8"))["install_ids"]
    assert set(owners) == {current.install_id, sibling.install_id}
    assert skill_writer.verify(sibling)
    assert skill_writer.rollback(sibling, sibling_skill) == []
    assert skill_writer.rollback(current, skill_entries) == []


@pytest.mark.parametrize(
    "case", ["live_old", "other_home", "http", "legacy_no_home", "edited", "wrong_key"],
)
def test_merge_keeps_non_stale_workbuddy_servers(tmp_path, monkeypatch, case):
    community, _enterprise = _both_homes(tmp_path, monkeypatch)
    service = tmp_path / "service"
    (service / "installs").mkdir(parents=True)
    old = HostInstall(
        "workbuddy-0000000000000000", "workbuddy", "c", "p",
        edition="community", interpreter=sys.executable, memory_home=str(service),
    )
    current = replace(old, install_id="workbuddy-2222222222222222")
    if case == "live_old":
        (service / "installs" / old.install_id).mkdir()
    elif case == "other_home":
        other = tmp_path / "other-service"
        other.mkdir()
        old = replace(old, memory_home=str(other))
    elif case == "http":
        old = replace(old, http_url="http://127.0.0.1:8137/portal/agent-mcp")
    entry = old.mcp_server()
    if case == "legacy_no_home":
        entry["env"] = {"JIUWEN_MEMORY_INSTALL": old.install_id}
    elif case == "edited":
        entry["args"].append("--custom")
    old_key = "jiuwen-memory-custom00" if case == "wrong_key" else _server_name(old.install_id)
    path = community / "mcp.json"
    path.write_text(json.dumps({"mcpServers": {old_key: entry}}), encoding="utf-8")

    entries = WorkBuddyMcpWriter().merge(current)

    servers = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
    assert servers.get(old_key) == entry
    assert servers.get(_server_name(current.install_id)) == current.mcp_server()
    assert "previous_install_id" not in entries[0].value


def test_merge_reports_legacy_conflict_when_same_key_lacks_home(tmp_path, monkeypatch):
    community, _enterprise = _both_homes(tmp_path, monkeypatch)
    service = tmp_path / "service"
    (service / "installs").mkdir(parents=True)
    current = HostInstall(
        "workbuddy-2222222222222222", "workbuddy", "c", "p",
        edition="community", interpreter=sys.executable, memory_home=str(service),
    )
    legacy = {
        "command": sys.executable,
        "args": ["-m", "jiuwen_memory_adapter.continuity.mcp"],
        "env": {"JIUWEN_MEMORY_INSTALL": "workbuddy-0000000000000000"},
    }
    path = community / "mcp.json"
    path.write_text(
        json.dumps({"mcpServers": {_server_name(current.install_id): legacy}}),
        encoding="utf-8",
    )
    before = path.read_bytes()

    with pytest.raises(LegacyHostConfigConflict):
        WorkBuddyMcpWriter().merge(current)

    assert path.read_bytes() == before


def test_merge_reports_legacy_conflict_for_host_defaults_without_home(
    tmp_path, monkeypatch
):
    community, _enterprise = _both_homes(tmp_path, monkeypatch)
    service = tmp_path / "service"
    (service / "installs").mkdir(parents=True)
    current = HostInstall(
        "workbuddy-2222222222222222", "workbuddy", "c", "p",
        edition="community", interpreter=sys.executable, memory_home=str(service),
    )
    legacy = {
        "command": sys.executable,
        "args": ["-m", "jiuwen_memory_adapter.continuity.mcp"],
        "env": {"JIUWEN_MEMORY_INSTALL": "workbuddy-0000000000000000"},
        "disabled": False,
        "enabled": True,
        "transport": "stdio",
    }
    path = community / "mcp.json"
    path.write_text(
        json.dumps({"mcpServers": {_server_name(current.install_id): legacy}}),
        encoding="utf-8",
    )
    before = path.read_bytes()

    with pytest.raises(LegacyHostConfigConflict):
        WorkBuddyMcpWriter().merge(current)

    assert path.read_bytes() == before


def test_merge_rejects_same_key_pointing_to_other_stale_install(tmp_path, monkeypatch):
    community, _enterprise = _both_homes(tmp_path, monkeypatch)
    service = tmp_path / "service"
    (service / "installs").mkdir(parents=True)
    old = HostInstall(
        "workbuddy-0000000000000000", "workbuddy", "c", "p",
        edition="community", interpreter=sys.executable, memory_home=str(service),
    )
    current = replace(old, install_id="workbuddy-2222222222222222")
    path = community / "mcp.json"
    path.write_text(
        json.dumps({"mcpServers": {_server_name(current.install_id): old.mcp_server()}}),
        encoding="utf-8",
    )
    before = path.read_bytes()

    with pytest.raises(HostConfigConflict, match="was modified"):
        WorkBuddyMcpWriter().merge(current)

    assert path.read_bytes() == before
