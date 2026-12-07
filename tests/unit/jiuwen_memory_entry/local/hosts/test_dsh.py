"""DSH MCP writer only touches the selected profile and preserves other entries."""

from __future__ import annotations

import pytest
import yaml

from jiuwen_memory_entry.local.hosts import HostInstall
from jiuwen_memory_entry.local.hosts.dsh import MCP_PLUGIN, DshMcpWriter

pytestmark = pytest.mark.unit


def test_mcp_entry_is_scoped_and_preserves_user_plugins(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path))
    for name in ("desktop", "dsh-tui"):
        (tmp_path / "profiles" / name).mkdir(parents=True)
    desktop = tmp_path / "profiles/desktop/cordis.patch.yml"
    desktop.write_text(yaml.safe_dump([{"id": "user", "name": "user-plugin"}]), encoding="utf-8")
    writer = DshMcpWriter()
    install = HostInstall("abcdef123456", "dsh", "c", "p", profile="desktop")
    entries = writer.merge(install)
    data = yaml.safe_load(desktop.read_text())
    assert data[0]["id"] == "user"
    assert data[1]["insert"][0]["id"] == "jiuwen-memory-abcdef12"
    assert not (tmp_path / "profiles/dsh-tui/cordis.patch.yml").exists()
    assert writer.verify(install)
    writer.rollback(install, entries)
    assert yaml.safe_load(desktop.read_text())[0]["id"] == "user"


def test_flat_plugin_is_replaced_once_and_neighboring_plugins_survive(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path))
    desktop = tmp_path / "profiles" / "desktop" / "cordis.patch.yml"
    desktop.parent.mkdir(parents=True)
    writer = DshMcpWriter()
    install = HostInstall("12345678", "dsh", "connector", "p", profile="desktop")
    old = {
        "id": "jiuwen-memory-12345678",
        "name": MCP_PLUGIN,
        "config": {"serverName": "jiuwen-memory", "transport": "stdio", **install.mcp_server()},
    }
    desktop.write_text(yaml.safe_dump([old]), encoding="utf-8")
    assert not writer.verify(install)
    writer.merge(install)
    entries = writer.merge(install)
    assert yaml.safe_load(desktop.read_bytes()) == [{"insert": [old]}]

    other = {"id": "editor", "name": "editor-tools"}
    desktop.write_text(yaml.safe_dump([{"insert": [old, other]}]), encoding="utf-8")
    assert writer.rollback(install, entries) == []
    assert yaml.safe_load(desktop.read_bytes()) == [{"insert": [other]}]
