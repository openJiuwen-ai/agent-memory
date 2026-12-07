"""WorkBuddy detection and effective-entry verification."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import json5
import pytest

from jiuwen_memory_entry.local.hosts import HostInstall
from jiuwen_memory_entry.local.hosts.registry import HOSTS
from jiuwen_memory_entry.local.hosts.workbuddy import (
    WorkBuddyMcpWriter,
    detect_workbuddy,
    effective_server,
)

pytestmark = pytest.mark.unit


def _server_name(install_id: str) -> str:
    return "jiuwen-memory-" + hashlib.sha256(install_id.encode("utf-8")).hexdigest()[:8]


def _both_editions(tmp_path, monkeypatch) -> tuple[Path, Path]:
    community = tmp_path / "workbuddy"
    enterprise = tmp_path / "codebuddy"
    community.mkdir()
    enterprise.mkdir()
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(community))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(enterprise))
    return community, enterprise


def test_absent_does_not_create_files(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(tmp_path / "missing"))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(tmp_path / "missing2"))
    with pytest.raises(ValueError, match="not detected"):
        WorkBuddyMcpWriter().merge(HostInstall("abcdef123", "workbuddy", "c", "p"))
    assert list(tmp_path.iterdir()) == []


def test_community_creates_then_rolls_back_file(tmp_path, monkeypatch):
    home = tmp_path / "workbuddy"
    home.mkdir()
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(home))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(tmp_path / "none"))
    assert detect_workbuddy().state == "no_config"
    writer = WorkBuddyMcpWriter()
    install = HostInstall("abcdef123456", "workbuddy", "c", "p")
    entries = writer.merge(install)
    assert writer.verify(install)
    assert entries[0].created_file
    servers = json.loads((home / "mcp.json").read_text())["mcpServers"]
    assert list(servers) == [_server_name("abcdef123456")]
    writer.rollback(install, entries)
    assert not (home / "mcp.json").exists()


def test_enterprise_project_entry_overrides_user_and_verify_fails(tmp_path, monkeypatch):
    user = tmp_path / "codebuddy"
    user.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(user))
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(tmp_path / "none"))
    install = HostInstall(
        "abcdef123456", "workbuddy", "c", "p", edition="enterprise", scope="user",
        project_root=str(project),
    )
    writer = WorkBuddyMcpWriter()
    entries = writer.merge(install)
    detection = detect_workbuddy(project)
    name = _server_name("abcdef123456")
    (project / ".mcp.json").write_text(
        json.dumps({"mcpServers": {name: {
            "command": "other", "env": {"JIUWEN_MEMORY_INSTALL": "other"}
        }}}),
        encoding="utf-8",
    )
    assert effective_server(detection, name)[0] == "project"
    assert not writer.verify(install)
    writer.rollback(install, entries)


def test_removed_workbuddy_config_is_already_clean(tmp_path, monkeypatch):
    community, _ = _both_editions(tmp_path, monkeypatch)
    install = HostInstall("wb", "workbuddy", "c", "p", edition="community")
    writer = WorkBuddyMcpWriter()
    entries = writer.merge(install)
    (community / "mcp.json").unlink()
    assert writer.rollback(install, entries) == []
    assert not (community / "mcp.json").exists()


@pytest.mark.parametrize("broken", ['{"mcpServers": {', "[]"])
def test_broken_mcp_json_is_never_overwritten(tmp_path, monkeypatch, broken):
    home = tmp_path / "workbuddy"
    home.mkdir()
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(home))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(tmp_path / "none"))
    path = home / "mcp.json"
    path.write_text(broken, encoding="utf-8")
    writer = WorkBuddyMcpWriter()
    install = HostInstall("abcdef123456", "workbuddy", "c", "p")
    with pytest.raises(ValueError, match="invalid JSONC|must be an object"):
        writer.merge(install)
    assert path.read_text(encoding="utf-8") == broken


def test_detect_workbuddy_honors_requested_edition(tmp_path, monkeypatch):
    community, enterprise = _both_editions(tmp_path, monkeypatch)
    project = tmp_path / "project"
    project.mkdir()
    (community / "mcp.json").write_text("{}", encoding="utf-8")

    detection = detect_workbuddy(project, edition="enterprise")
    assert detection.edition == "enterprise", (
        "a requested edition wins over the community edition found first"
    )
    assert detection.home == enterprise.resolve(), "the home belongs to the requested edition"
    assert detection.state == "no_config", (
        "the community config must not count as the enterprise edition being configured"
    )
    assert detection.mcp_paths == {
        "user": enterprise / ".mcp.json",
        "project": (project / ".mcp.json").resolve(),
    }, "config paths are looked up under the requested edition only"

    assert detect_workbuddy(edition="unknown").state == "absent"
    assert detect_workbuddy(edition="community").edition == "community"
    assert detect_workbuddy(edition="community").state == "configured"
    assert detect_workbuddy().edition == "community", (
        "without a request the community edition keeps its priority"
    )

    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(tmp_path / "missing"))
    absent = detect_workbuddy(edition="enterprise")
    assert absent.state == "absent", "a requested edition is never replaced by the other one"
    assert absent.edition == "" and absent.home is None, f"absent carries no home: {absent}"
    assert detect_workbuddy().edition == "community", (
        "without a request the remaining edition is still detected"
    )


def test_requested_edition_selects_config_directory(tmp_path, monkeypatch):
    community, enterprise = _both_editions(tmp_path, monkeypatch)
    install = HostInstall("abcdef123456", "workbuddy", "c", "p", edition="enterprise")

    instance = HOSTS["workbuddy"].instance(edition="enterprise")
    assert instance["config_root"] == str(enterprise.resolve()), (
        "the registry must not hand an enterprise install the community directory"
    )
    writer = WorkBuddyMcpWriter()
    entries = writer.merge(install)
    assert [entry.path for entry in entries] == [enterprise / ".mcp.json"], (
        "the enterprise install is written into the enterprise config"
    )
    assert not (community / "mcp.json").exists(), "the community edition stays untouched"
    assert writer.verify(install), "verification looks at the requested edition"
    writer.rollback(install, entries)
    assert not (enterprise / ".mcp.json").exists()

    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(tmp_path / "missing"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    instance = HOSTS["workbuddy"].instance(edition="enterprise")
    assert instance["edition"] == "enterprise", (
        "an undetected edition is reported as requested, never replaced by the other one"
    )
    with pytest.raises(ValueError, match="not detected"):
        WorkBuddyMcpWriter().merge(install)


def test_enterprise_user_merges_mcp_json_and_preserves_other_servers(tmp_path, monkeypatch):
    home = tmp_path / "codebuddy"
    home.mkdir()
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(home))
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(tmp_path / "missing"))
    path = home / "mcp.json"
    path.write_text(
        '{\n  // existing user tool\n  "mcpServers": {\n'
        '    "other": {"command": "keep"},\n  },\n}\n',
        encoding="utf-8",
    )
    install = HostInstall(
        "abcdef123456", "workbuddy", "c", "p", edition="enterprise"
    )

    entries = WorkBuddyMcpWriter().merge(install)

    assert [entry.path for entry in entries] == [path]
    assert "// existing user tool" in path.read_text(encoding="utf-8")
    servers = json5.loads(path.read_text(encoding="utf-8"))["mcpServers"]
    assert servers["other"] == {"command": "keep"}
    assert _server_name(install.install_id) in servers
    assert not (home / ".mcp.json").exists()


def test_enterprise_project_scope_uses_project_root_mcp_json(tmp_path, monkeypatch):
    home = tmp_path / "codebuddy"
    home.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(home))
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(tmp_path / "missing"))
    install = HostInstall(
        "abcdef123456",
        "workbuddy",
        "c",
        "p",
        edition="enterprise",
        scope="project",
        project_root=str(project),
    )

    entries = WorkBuddyMcpWriter().merge(install)

    assert [entry.path for entry in entries] == [project / ".mcp.json"]
    assert WorkBuddyMcpWriter().verify(install)
    assert not (project / ".codebuddy" / ".mcp.json").exists()


def test_enterprise_verify_observes_root_project_override(tmp_path, monkeypatch):
    home = tmp_path / "codebuddy"
    home.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(home))
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(tmp_path / "missing"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    install = HostInstall(
        "abcdef123456",
        "workbuddy",
        "c",
        "p",
        edition="enterprise",
        scope="user",
        project_root=str(project),
    )
    entries = WorkBuddyMcpWriter().merge(install)
    name = _server_name(install.install_id)
    override = tmp_path / ".codebuddy.json"
    override.write_text(
        json.dumps(
            {
                "projects": {
                    str(project.resolve()): {
                        "mcpServers": {
                            name: {
                                "command": "other",
                                "env": {"JIUWEN_MEMORY_INSTALL": "other"},
                            }
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    assert not WorkBuddyMcpWriter().verify(install)
    WorkBuddyMcpWriter().rollback(install, entries)


@pytest.mark.parametrize("existing_directory", [False, True])
def test_enterprise_legacy_config_file_is_detected_and_merged(
    tmp_path, monkeypatch, existing_directory
):
    monkeypatch.delenv("JIUWEN_CODEBUDDY_HOME", raising=False)
    monkeypatch.delenv("JIUWEN_WORKBUDDY_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    if existing_directory:
        (tmp_path / ".codebuddy").mkdir()
    legacy = tmp_path / ".codebuddy.json"
    legacy.write_text('{"mcpServers": {"other": {"command": "keep"}}}', encoding="utf-8")

    detection = detect_workbuddy(edition="enterprise")
    install = HostInstall(
        "abcdef123456", "workbuddy", "c", "p", edition="enterprise"
    )
    entries = WorkBuddyMcpWriter().merge(install)

    assert detection.state == "configured"
    assert detection.home == legacy.resolve()
    assert [entry.path for entry in entries] == [legacy]
    assert "other" in json.loads(legacy.read_text(encoding="utf-8"))["mcpServers"]


def test_rollback_keeps_a_user_modified_entry(tmp_path, monkeypatch):
    home = tmp_path / "workbuddy"
    home.mkdir()
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(home))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(tmp_path / "missing"))
    install = HostInstall("abcdef123456", "workbuddy", "c", "p")
    writer = WorkBuddyMcpWriter()
    entries = writer.merge(install)
    path = home / "mcp.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["mcpServers"][_server_name(install.install_id)]["command"] = "user-edited"
    path.write_text(json.dumps(data), encoding="utf-8")

    kept = writer.rollback(install, entries)

    assert kept == entries
    assert (
        json.loads(path.read_text(encoding="utf-8"))["mcpServers"][
            _server_name(install.install_id)
        ]["command"]
        == "user-edited"
    )


@pytest.mark.parametrize("edited", [False, True])
def test_disconnect_recognizes_legacy_entry_and_keeps_jsonc(tmp_path, monkeypatch, edited):
    home, _ = _both_editions(tmp_path, monkeypatch)
    path = home / "mcp.json"
    install = HostInstall(
        "old-workbuddy",
        "workbuddy",
        "c",
        "p",
        interpreter="legacy-python",
        edition="community",
        memory_home=str(tmp_path),
    )
    writer = WorkBuddyMcpWriter()
    (entry,) = writer.merge(install)
    name = entry.raw
    legacy = replace(install, memory_home="").mcp_server()
    if edited:
        legacy["args"] = ["custom"]
    prefix = "{ // top\n mcpServers: { other: {command:'keep'}, /* neighbor */ "
    suffix = " /* keep this note */ }, theme: 'light', }\n"
    original = prefix + json.dumps(name) + ":" + json.dumps(legacy) + suffix
    path.write_bytes(original.encode())
    record = replace(
        entry,
        value={
            "name": name,
            "install_id": install.install_id,
            "scope": "user",
            "edition": "community",
        },
        created_file=False,
    )
    kept = writer.rollback(install, [record])
    after = path.read_text(encoding="utf-8")
    if edited:
        assert kept == [record] and after == original
    else:
        assert kept == [] and json5.loads(after)["mcpServers"] == {"other": {"command": "keep"}}
        assert "/* neighbor */" in after and "/* keep this note */" in after and "// top" in after


def test_disconnect_restores_jsonc_that_never_had_mcp_servers(tmp_path, monkeypatch):
    home, _ = _both_editions(tmp_path, monkeypatch)
    path = home / "mcp.json"
    original = b"{\r\n // preferences\r\n theme:'light',\r\n}\r\n"
    path.write_bytes(original)
    install = HostInstall("new", "workbuddy", "c", "p", edition="community")
    writer = WorkBuddyMcpWriter()
    entries = writer.merge(install)
    assert writer.verify(install)
    assert writer.rollback(install, entries) == []
    assert path.read_bytes() == original
