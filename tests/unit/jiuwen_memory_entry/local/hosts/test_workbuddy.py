"""WorkBuddy MCP configuration is maintained in both user-level directories."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from jiuwen_memory_entry.local.hosts import HostInstall
from jiuwen_memory_entry.local.hosts.registry import HOSTS
from jiuwen_memory_entry.local.hosts.workbuddy import (
    WorkBuddyMcpWriter,
    detect_workbuddy,
)

pytestmark = pytest.mark.unit


def _server_name(install_id: str) -> str:
    return "jiuwen-memory-" + hashlib.sha256(install_id.encode("utf-8")).hexdigest()[:8]


def _both_homes(tmp_path, monkeypatch) -> tuple[Path, Path]:
    community = tmp_path / "workbuddy"
    enterprise = tmp_path / "codebuddy"
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(community))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(enterprise))
    return community, enterprise


def test_merge_creates_and_writes_both_user_mcp_files(tmp_path, monkeypatch):
    community, enterprise = _both_homes(tmp_path, monkeypatch)
    install = HostInstall("abcdef123456", "workbuddy", "c", "p")
    writer = WorkBuddyMcpWriter()

    entries = writer.merge(install)

    assert {entry.path for entry in entries} == {
        community / "mcp.json",
        enterprise / "mcp.json",
    }
    assert all(entry.created_file for entry in entries)
    assert writer.verify(install)
    for path in (community / "mcp.json", enterprise / "mcp.json"):
        servers = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
        assert list(servers) == [_server_name(install.install_id)]


def test_merge_preserves_other_servers_in_both_files(tmp_path, monkeypatch):
    community, enterprise = _both_homes(tmp_path, monkeypatch)
    for home in (community, enterprise):
        home.mkdir()
        (home / "mcp.json").write_text(
            '{"mcpServers": {"other": {"command": "keep"}}}', encoding="utf-8"
        )
    install = HostInstall("abcdef123456", "workbuddy", "c", "p")

    WorkBuddyMcpWriter().merge(install)

    for home in (community, enterprise):
        servers = json.loads((home / "mcp.json").read_text(encoding="utf-8"))[
            "mcpServers"
        ]
        assert servers["other"] == {"command": "keep"}
        assert _server_name(install.install_id) in servers


def test_verify_requires_the_entry_in_both_directories(tmp_path, monkeypatch):
    community, enterprise = _both_homes(tmp_path, monkeypatch)
    install = HostInstall("abcdef123456", "workbuddy", "c", "p")
    writer = WorkBuddyMcpWriter()
    writer.merge(install)
    path = enterprise / "mcp.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["mcpServers"].pop(_server_name(install.install_id))
    path.write_text(json.dumps(data), encoding="utf-8")

    assert not writer.verify(install)


def test_rollback_removes_both_and_keeps_a_user_modified_entry(tmp_path, monkeypatch):
    community, enterprise = _both_homes(tmp_path, monkeypatch)
    install = HostInstall("abcdef123456", "workbuddy", "c", "p")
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


def test_broken_target_is_never_overwritten(tmp_path, monkeypatch):
    community, enterprise = _both_homes(tmp_path, monkeypatch)
    community.mkdir()
    path = community / "mcp.json"
    broken = '{"mcpServers": {'
    path.write_text(broken, encoding="utf-8")

    with pytest.raises(ValueError, match="invalid JSONC"):
        WorkBuddyMcpWriter().merge(
            HostInstall("abcdef123456", "workbuddy", "c", "p")
        )

    assert path.read_text(encoding="utf-8") == broken
    assert not (enterprise / "mcp.json").exists()


def test_second_target_failure_rolls_back_the_first_target(tmp_path, monkeypatch):
    community, enterprise = _both_homes(tmp_path, monkeypatch)
    enterprise.mkdir()
    broken = '{"mcpServers": {'
    (enterprise / "mcp.json").write_text(broken, encoding="utf-8")

    with pytest.raises(ValueError, match="invalid JSONC"):
        WorkBuddyMcpWriter().merge(
            HostInstall("abcdef123456", "workbuddy", "c", "p")
        )

    assert not (community / "mcp.json").exists()
    assert (enterprise / "mcp.json").read_text(encoding="utf-8") == broken


def test_detect_workbuddy_still_identifies_installations_for_sync(
    tmp_path, monkeypatch
):
    community, enterprise = _both_homes(tmp_path, monkeypatch)
    community.mkdir()
    enterprise.mkdir()
    (community / "mcp.json").write_text("{}", encoding="utf-8")
    (enterprise / "USER.md").write_text("profile\n", encoding="utf-8")

    assert detect_workbuddy(edition="community").edition == "community"
    assert detect_workbuddy(edition="enterprise").edition == "enterprise"


def test_registry_instance_represents_both_user_directories(tmp_path, monkeypatch):
    community, enterprise = _both_homes(tmp_path, monkeypatch)

    instance = HOSTS["workbuddy"].instance()

    roots = json.loads(instance["config_root"])
    assert roots == {
        "community": str(community.resolve()),
        "enterprise": str(enterprise.resolve()),
    }
    assert instance["edition"] == ""
    assert instance["scope"] == "user"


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
