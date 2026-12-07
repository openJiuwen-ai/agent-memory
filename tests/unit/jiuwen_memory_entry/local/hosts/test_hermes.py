"""Hermes profile isolation and provider restoration."""

from __future__ import annotations

import pytest
import yaml

from jiuwen_memory_entry.local.hosts import HostInstall
from jiuwen_memory_entry.local.hosts.hermes import HermesHookWriter, HermesMcpWriter

pytestmark = pytest.mark.unit


def test_profiles_have_independent_mcp_entries(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path))
    writer = HermesMcpWriter()
    one = HostInstall("install-one", "hermes", "c", "p", profile="work")
    two = HostInstall("install-two", "hermes", "c", "p", profile="life")
    writer.merge(one)
    writer.merge(two)
    first = yaml.safe_load((tmp_path / "profiles/work/config.yaml").read_text())
    second = yaml.safe_load((tmp_path / "profiles/life/config.yaml").read_text())
    assert first["mcp_servers"]["jiuwen-memory"]["env"]["JIUWEN_MEMORY_INSTALL"] == "install-one"
    assert second["mcp_servers"]["jiuwen-memory"]["env"]["JIUWEN_MEMORY_INSTALL"] == "install-two"


def test_hook_replaces_and_restores_previous_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path))
    path = tmp_path / "profiles/work/config.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("memory:\n  provider: mem0\n", encoding="utf-8")
    writer = HermesHookWriter()
    install = HostInstall("install-one", "hermes", "c", "p", profile="work")
    assert "mem0" in "\n".join(writer.preflight(install))
    entries = writer.merge(install)
    assert writer.verify(install)
    assert yaml.safe_load(path.read_text())["memory"]["provider"] == "jiuwen_memory"
    writer.rollback(install, entries)
    assert yaml.safe_load(path.read_text())["memory"]["provider"] == "mem0"
    assert not (tmp_path / "plugins" / "jiuwen_memory").exists()


def test_mcp_rollback_keeps_servers_under_the_other_key(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path))
    writer = HermesMcpWriter()
    install = HostInstall("test", "hermes", "c", "p")
    entries = writer.merge(install)
    path = tmp_path / "config.yaml"
    with path.open("a", encoding="utf-8") as config:
        config.write("mcpServers: {other: {command: keep}}\n")

    assert writer.rollback(install, entries) == []
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["mcp_servers"] == {}
    assert data["mcpServers"] == {"other": {"command": "keep"}}


def test_hook_rollback_removes_config_it_created(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path))
    writer = HermesHookWriter()
    install = HostInstall("test", "hermes", "c", "p")
    entries = writer.merge(install)
    assert writer.verify(install)
    assert writer.rollback(install, entries) == []
    assert not (tmp_path / "config.yaml").exists()


def test_null_provider_fields_survive_hook_enable_and_rollback(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path))
    config = tmp_path / "config.yaml"
    memory = dict.fromkeys(("provider", "install_id", "profile"))
    config.write_text(yaml.safe_dump({"memory": memory}), encoding="utf-8")
    install = HostInstall("h", "hermes", "h", "default")
    writer = HermesHookWriter()
    assert not any("None" in notice for notice in writer.preflight(install))
    entries = writer.merge(install)
    assert writer.rollback(install, entries) == []
    assert yaml.safe_load(config.read_text(encoding="utf-8"))["memory"] == memory


def test_hook_installation_failure_leaves_user_profile_intact(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import hermes

    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path))
    path = tmp_path / "config.yaml"
    original = b"memory: {provider: original}\n"
    path.write_bytes(original)
    monkeypatch.setattr(hermes, "_plugin_source", lambda: tmp_path / "missing-package")
    with pytest.raises(OSError):
        HermesHookWriter.merge(HostInstall("test", "hermes", "c", "p"))
    assert path.read_bytes() == original and not (tmp_path / "plugins/jiuwen_memory").exists()


def test_manually_installed_hermes_plugin_is_kept(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path))
    plugin = tmp_path / "plugins/jiuwen_memory"
    plugin.mkdir(parents=True)
    (plugin / "local.py").write_text("my_plugin = True", encoding="utf-8")
    writer = HermesHookWriter()
    install = HostInstall("test", "hermes", "c", "p")
    entries = writer.merge(install)
    assert writer.rollback(install, entries) == []
    assert (plugin / "local.py").read_text() == "my_plugin = True"


def test_managed_plugin_updates_until_user_edits_it(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import hermes

    source = tmp_path / "package"
    source.mkdir()
    package = source / "provider.py"
    monkeypatch.setattr(hermes, "_plugin_source", lambda: source)
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path))
    install = HostInstall("i", "hermes", "c", "p")
    writer = HermesHookWriter()
    path = tmp_path / "plugins/jiuwen_memory/provider.py"
    package.write_text("version = 1")
    entries = writer.merge(install)
    package.write_text("version = 2")
    writer.merge(install)
    assert path.read_text() == "version = 2"
    path.write_text("locally_edited = True")
    writer.merge(install)
    assert writer.rollback(install, entries) and path.read_text() == "locally_edited = True"
