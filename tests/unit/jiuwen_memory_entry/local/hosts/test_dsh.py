"""DSH MCP writer inserts the client and preserves other patch operations."""

from __future__ import annotations

import pytest
import yaml

from jiuwen_memory_entry.local.hosts import HostConfigConflict, HostInstall
from jiuwen_memory_entry.local.hosts import dsh as dsh_module
from jiuwen_memory_entry.local.hosts.dsh import MCP_PLUGIN, DshMcpWriter, dsh_home
from jiuwen_memory_entry.local.hosts.skill import MemorySkillWriter

pytestmark = pytest.mark.unit


def test_dsh_home_uses_native_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("JIUWEN_DSH_HOME", raising=False)
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "native"))

    assert dsh_home() == tmp_path / "native"


def test_mcp_entry_is_scoped_and_preserves_user_plugins(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path))
    for name in ("desktop", "dsh-tui"):
        (tmp_path / "profiles" / name).mkdir(parents=True)
    desktop = tmp_path / "profiles/desktop/cordis.patch.yml"
    user_insert = {"id": "user-insert", "name": "user-insert-plugin"}
    writer = DshMcpWriter()
    install = HostInstall("abcdef123456", "dsh", "c", "p", profile="desktop")
    previous = {
        "id": "jiuwen-memory-abcdef12",
        "name": MCP_PLUGIN,
        "config": {
            "serverName": "jiuwen-memory",
            "transport": "stdio",
            **install.mcp_server(),
        },
    }
    desktop.write_text(
        yaml.safe_dump(
            [
                {"id": "user", "name": "user-plugin"},
                {"insert": [user_insert]},
                previous,
            ]
        ),
        encoding="utf-8",
    )
    assert not writer.verify(install)

    entries = writer.merge(install)
    data = yaml.safe_load(desktop.read_text())
    assert data[0]["id"] == "user"
    assert data[1]["insert"] == [user_insert]
    assert data[2]["insert"][0]["id"] == "jiuwen-memory-abcdef12"
    assert all(item.get("id") != "jiuwen-memory-abcdef12" for item in data)
    assert not (tmp_path / "profiles/dsh-tui/cordis.patch.yml").exists()
    assert writer.verify(install)

    writer.rollback(install, entries)
    restored = yaml.safe_load(desktop.read_text())
    assert restored == [
        {"id": "user", "name": "user-plugin"},
        {"insert": [user_insert]},
    ]


def test_unrelated_targeted_insert_with_same_id_is_a_conflict(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path))
    profile = tmp_path / "profiles" / "web"
    profile.mkdir(parents=True)
    writer = DshMcpWriter()
    install = HostInstall("abcdef123456", "dsh", "c", "p", profile="web")
    path = profile / "cordis.patch.yml"
    targeted = {
        "id": "other-section",
        "insert": [
            {
                "id": "jiuwen-memory-abcdef12",
                "name": "@deepseek-ai/dsh-mcp-client",
                "config": {"env": {"JIUWEN_MEMORY_INSTALL": install.install_id}},
            }
        ],
    }
    path.write_text(yaml.safe_dump([targeted]), encoding="utf-8")

    assert not writer.verify(install)
    with pytest.raises(HostConfigConflict, match="already exists or was edited"):
        writer.merge(install)
    assert yaml.safe_load(path.read_text()) == [targeted]


def test_another_installation_mcp_is_a_conflict_without_rewriting(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path))
    profile = tmp_path / "profiles" / "web"
    profile.mkdir(parents=True)
    writer = DshMcpWriter()
    existing = HostInstall("first-installation", "dsh", "c", "p", profile="web")
    entries = writer.merge(existing)
    path = profile / "cordis.patch.yml"
    before = path.read_bytes()
    second = HostInstall("second-installation", "dsh", "c", "p", profile="web")

    with pytest.raises(HostConfigConflict, match="another Jiuwen Memory entry"):
        writer.merge(second)

    assert path.read_bytes() == before
    assert writer.verify(existing)
    writer.rollback(existing, entries)


def test_same_installation_merge_remains_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path))
    profile = tmp_path / "profiles" / "web"
    profile.mkdir(parents=True)
    writer = DshMcpWriter()
    install = HostInstall("same-installation", "dsh", "c", "p", profile="web")

    first = writer.merge(install)
    path = profile / "cordis.patch.yml"
    first_bytes = path.read_bytes()
    second = writer.merge(install)

    assert path.read_bytes() == first_bytes
    assert len(yaml.safe_load(path.read_bytes())[0]["insert"]) == 1
    assert first[0].value["entry"] == second[0].value["entry"]


def test_created_patch_file_is_removed_on_rollback(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path))
    profile = tmp_path / "profiles" / "web"
    profile.mkdir(parents=True)
    writer = DshMcpWriter()
    install = HostInstall(
        "fedcba987654",
        "dsh",
        "c",
        "p",
        interpreter="/opt/test/python",
        profile="web",
    )

    entries = writer.merge(install)

    path = profile / "cordis.patch.yml"
    assert yaml.safe_load(path.read_text()) == [
        {
            "insert": [
                {
                    "id": "jiuwen-memory-fedcba98",
                    "name": "@deepseek-ai/dsh-mcp-client",
                    "config": {
                        "serverName": "jiuwen-memory",
                        "transport": "stdio",
                        "command": install.interpreter,
                        "args": ["-m", "jiuwen_memory_adapter.continuity.mcp"],
                        "env": {"JIUWEN_MEMORY_INSTALL": install.install_id},
                    },
                }
            ]
        }
    ]
    assert writer.verify(install)

    writer.rollback(install, entries)

    assert not path.exists()


@pytest.mark.parametrize("profile", ("", "default", "desktop"))
def test_first_launch_creates_desktop_and_installs_mcp_and_skill(
    tmp_path, monkeypatch, profile
):
    home = tmp_path / "dsh"
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(home))
    executable = tmp_path / "Program Files" / "DSH" / "DSH.exe"
    monkeypatch.setattr(dsh_module, "desktop_first_launch", lambda _home: executable)
    install = HostInstall(
        "firstlaunch1234", "dsh", "c", "p", interpreter="/opt/test/python",
        profile=profile,
    )

    mcp_entries = DshMcpWriter().merge(install)

    profile_dir = home / "profiles" / "desktop"
    patch = profile_dir / "cordis.patch.yml"
    assert profile_dir.is_dir()
    assert patch.is_file()
    assert mcp_entries[0].value["created_profile"] is True
    assert mcp_entries[0].value["profile"] == "desktop"
    assert DshMcpWriter().verify(install)

    skill_entries = MemorySkillWriter().merge(install)
    skill = home / "skills" / "jiuwen-memory" / "SKILL.md"
    assert skill_entries[0].path == skill
    assert skill.is_file()
    assert MemorySkillWriter().verify(install)

    assert MemorySkillWriter().rollback(install, skill_entries) == []
    assert DshMcpWriter().rollback(install, mcp_entries) == []
    assert not patch.exists()
    assert not profile_dir.exists(), "an empty first-launch profile must be removed"


def test_first_launch_keeps_the_profile_after_the_client_adds_files(
    tmp_path, monkeypatch
):
    home = tmp_path / "dsh"
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(home))
    monkeypatch.setattr(
        dsh_module,
        "desktop_first_launch",
        lambda _home: tmp_path / "Program Files" / "DSH" / "DSH.exe",
    )
    install = HostInstall("firstlaunch5678", "dsh", "c", "p", profile="desktop")
    entries = DshMcpWriter().merge(install)
    profile = home / "profiles" / "desktop"
    marker = profile / "cordis.yml"
    marker.write_text("[]\n", encoding="utf-8")

    assert DshMcpWriter().rollback(install, entries) == []

    assert profile.is_dir()
    assert marker.read_text(encoding="utf-8") == "[]\n"


def test_default_merge_covers_every_existing_supported_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path))
    for name in ("desktop", "dsh-tui", "web"):
        (tmp_path / "profiles" / name).mkdir(parents=True)
    writer = DshMcpWriter()
    install = HostInstall("1234567890abcdef", "dsh", "c", "p")

    entries = writer.merge(install)

    assert {entry.value["profile"] for entry in entries} == {
        "desktop",
        "web",
    }
    assert writer.verify(install)
    assert not (tmp_path / "profiles/dsh-tui/cordis.patch.yml").exists()
    for name in ("desktop", "web"):
        data = yaml.safe_load(
            (tmp_path / "profiles" / name / "cordis.patch.yml").read_text()
        )
        assert data[0]["insert"][0]["id"] == "jiuwen-memory-12345678"


@pytest.mark.parametrize("existing", (False, True))
def test_second_profile_failure_restores_the_first_profile(
    tmp_path, monkeypatch, existing
):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path))
    for name in ("desktop", "web"):
        (tmp_path / "profiles" / name).mkdir(parents=True)
    desktop = tmp_path / "profiles/desktop/cordis.patch.yml"
    if existing:
        original = yaml.safe_dump([{"id": "user", "name": "user-plugin"}])
        desktop.write_text(original, encoding="utf-8")
    (tmp_path / "profiles/web/cordis.patch.yml").write_text(
        "- insert: [\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="invalid YAML"):
        DshMcpWriter().merge(
            HostInstall("abcdef123456", "dsh", "c", "p")
        )

    if existing:
        assert desktop.read_text(encoding="utf-8") == original
    else:
        assert not desktop.exists()
