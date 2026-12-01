"""DSH MCP writer inserts the client and preserves other patch operations."""

from __future__ import annotations

import pytest
import yaml

from jiuwen_memory_entry.local.hosts import HostInstall
from jiuwen_memory_entry.local.hosts.dsh import DshMcpWriter

pytestmark = pytest.mark.unit


def test_mcp_entry_is_scoped_and_preserves_user_plugins(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path))
    for name in ("desktop", "dsh-tui"):
        (tmp_path / "profiles" / name).mkdir(parents=True)
    desktop = tmp_path / "profiles/desktop/cordis.patch.yml"
    user_insert = {"id": "user-insert", "name": "user-insert-plugin"}
    legacy = {
        "id": "jiuwen-memory-abcdef12",
        "name": "@deepseek-ai/dsh-mcp-client",
    }
    desktop.write_text(
        yaml.safe_dump(
            [
                {"id": "user", "name": "user-plugin"},
                {"insert": [user_insert]},
                legacy,
            ]
        ),
        encoding="utf-8",
    )
    writer = DshMcpWriter()
    install = HostInstall("abcdef123456", "dsh", "c", "p", profile="desktop")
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


def test_unrelated_targeted_insert_is_not_accepted_as_our_entry(tmp_path, monkeypatch):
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
    writer.merge(install)

    data = yaml.safe_load(path.read_text())
    assert len(data) == 1
    assert set(data[0]) == {"insert"}
    assert data[0]["insert"][0]["id"] == "jiuwen-memory-abcdef12"
    assert writer.verify(install)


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


def test_default_merge_covers_every_existing_supported_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path))
    for name in ("desktop", "dsh-tui", "web"):
        (tmp_path / "profiles" / name).mkdir(parents=True)
    writer = DshMcpWriter()
    install = HostInstall("1234567890abcdef", "dsh", "c", "p")

    entries = writer.merge(install)

    assert {entry.value["profile"] for entry in entries} == {
        "desktop",
        "dsh-tui",
        "web",
    }
    assert writer.verify(install)
    for name in ("desktop", "dsh-tui", "web"):
        data = yaml.safe_load(
            (tmp_path / "profiles" / name / "cordis.patch.yml").read_text()
        )
        assert data[0]["insert"][0]["id"] == "jiuwen-memory-12345678"
