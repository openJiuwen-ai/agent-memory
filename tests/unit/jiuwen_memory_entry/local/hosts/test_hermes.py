"""Hermes profile isolation and provider restoration."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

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


def test_mcp_rollback_keeps_entry_with_explicit_default_field(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path))
    writer = HermesMcpWriter()
    install = HostInstall("test", "hermes", "c", "p")
    entries = writer.merge(install)
    path = tmp_path / "config.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["mcp_servers"]["jiuwen-memory"]["enabled"] = True
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    before = path.read_bytes()

    kept = writer.rollback(install, entries)

    assert len(kept) == 1 and kept[0].path == path
    assert path.read_bytes() == before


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


def test_confirmed_replacement_removes_old_provider_and_managed_plugin(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path))
    path = tmp_path / "profiles/work/config.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(
        "memory:\n"
        "  provider: jiuwen_memory\n"
        "  install_id: hermes-0000000000000000\n"
        "  profile: work\n",
        encoding="utf-8",
    )
    plugin = tmp_path / "plugins" / "jiuwen_memory"
    plugin.mkdir(parents=True)
    (plugin / ".jiuwen-memory-managed").write_text("0" * 64, encoding="ascii")
    writer = HermesHookWriter()
    preview = HostInstall(
        "",
        "hermes",
        "",
        "",
        profile="work",
    )
    planned = writer.replacement_conflicts(preview)
    install = HostInstall(
        "hermes-1111111111111111",
        "hermes",
        "connector",
        "default",
        profile="work",
        hooks_enabled=False,
        replacements=planned,
        require_replacement_confirmation=True,
    )

    writer.merge(install)

    assert "memory" not in yaml.safe_load(path.read_text(encoding="utf-8"))
    assert not plugin.exists()
    assert writer.verify(install)
    assert writer.replacement_conflicts(preview) == ()


def test_confirmed_provider_replacement_is_not_restored_on_disconnect(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path))
    path = tmp_path / "profiles/work/config.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(
        "memory:\n"
        "  provider: jiuwen_memory\n"
        "  install_id: hermes-0000000000000000\n"
        "  profile: work\n",
        encoding="utf-8",
    )
    writer = HermesHookWriter()
    planned = writer.replacement_conflicts(
        HostInstall("", "hermes", "", "", profile="work")
    )
    install = HostInstall(
        "hermes-1111111111111111",
        "hermes",
        "connector",
        "default",
        profile="work",
        replacements=planned,
        require_replacement_confirmation=True,
    )

    entries = writer.merge(install)
    writer.rollback(install, entries)

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    memory = data.get("memory") or {}
    assert "provider" not in memory
    assert "install_id" not in memory and "profile" not in memory


@pytest.mark.parametrize("hooks_enabled", [False, True])
def test_replacement_rollback_restores_old_plugin_bytes(tmp_path, monkeypatch, hooks_enabled):
    from jiuwen_memory_entry.local.hosts import hermes
    from jiuwen_memory_entry.local.hosts.transaction import restore_snapshots

    source = tmp_path / "package"
    source.mkdir()
    (source / "provider.py").write_text("version = old", encoding="utf-8")
    monkeypatch.setattr(hermes, "_plugin_source", lambda: source)
    home = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(home))
    writer = HermesHookWriter()
    writer.merge(HostInstall(
        "hermes-0000000000000000",
        "hermes",
        "connector",
        "default",
        profile="work",
    ))
    source.joinpath("provider.py").write_text("version = new", encoding="utf-8")
    path = home / "profiles/work/config.yaml"
    path.write_text(
        "memory:\n"
        "  provider: jiuwen_memory\n"
        "  install_id: hermes-0000000000000000\n"
        "  profile: work\n",
        encoding="utf-8",
    )
    plugin = home / "plugins/jiuwen_memory"
    original = {
        item.relative_to(plugin): item.read_bytes()
        for item in plugin.rglob("*")
        if item.is_file()
    }
    preview = HostInstall("", "hermes", "", "", profile="work")
    planned = writer.replacement_conflicts(preview)
    install = HostInstall(
        "hermes-1111111111111111",
        "hermes",
        "connector",
        "default",
        profile="work",
        replacements=planned,
        hooks_enabled=hooks_enabled,
        require_replacement_confirmation=True,
    )

    entries = writer.merge(install)
    snapshots = []
    for entry in entries:
        snapshots.extend(entry.snapshots)
    assert restore_snapshots(snapshots) == ()
    writer.rollback(install, entries)

    assert {
        item.relative_to(plugin): item.read_bytes()
        for item in plugin.rglob("*") if item.is_file()
    } == original
    memory = yaml.safe_load(path.read_text(encoding="utf-8"))["memory"]
    assert memory == {
        "provider": "jiuwen_memory",
        "install_id": "hermes-0000000000000000",
        "profile": "work",
    }


def test_successful_finalize_removes_plugin_backup(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import ReplacementItem, hermes

    source = tmp_path / "package"
    source.mkdir()
    (source / "provider.py").write_text("version = new", encoding="utf-8")
    monkeypatch.setattr(hermes, "_plugin_source", lambda: source)
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path))
    writer = HermesHookWriter()
    install = HostInstall(
        "hermes-1111111111111111",
        "hermes",
        "c",
        "p",
        replacements=(
            ReplacementItem("mcp", str(tmp_path / "config.yaml"), "jiuwen-memory", {}),
        ),
    )
    entries = writer.merge(install)
    backups = [
        Path(entry.value["_transaction_backup"])
        for entry in entries
        if (entry.value or {}).get("_transaction_backup")
    ]

    writer.finalize(entries)

    assert backups and not any(path.exists() for path in backups)
    assert (tmp_path / "plugins/jiuwen_memory/provider.py").read_text() == "version = new"


def test_plugin_plan_change_after_confirmation_is_rejected(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import HostConfigConflict, hermes

    source = tmp_path / "package"
    source.mkdir()
    (source / "provider.py").write_text("version = 1", encoding="utf-8")
    monkeypatch.setattr(hermes, "_plugin_source", lambda: source)
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path))
    writer = HermesHookWriter()
    writer.merge(HostInstall("hermes-0000000000000000", "hermes", "c", "p"))
    plugin = tmp_path / "plugins/jiuwen_memory"
    (plugin / "provider.py").write_text("version = confirmed", encoding="utf-8")
    planned = writer.replacement_conflicts(HostInstall("", "hermes", "", ""))
    assert any(
        item.name == "jiuwen_memory"
        and item.value.get("digest")
        and item.value.get("receipt")
        for item in planned
    )
    install = HostInstall(
        "hermes-1111111111111111",
        "hermes",
        "c",
        "p",
        hooks_enabled=False,
        replacements=planned,
        require_replacement_confirmation=True,
    )
    (plugin / "provider.py").write_text("version = changed", encoding="utf-8")

    with pytest.raises(HostConfigConflict, match="changed"):
        writer.merge(install)

    assert (plugin / "provider.py").read_text() == "version = changed"
    assert not list(tmp_path.glob(".jiuwen-memory-plugin-*"))


def test_modified_managed_plugin_does_not_gain_recorded_digest(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import hermes

    source = tmp_path / "package"
    source.mkdir()
    (source / "provider.py").write_text("version = 1", encoding="utf-8")
    monkeypatch.setattr(hermes, "_plugin_source", lambda: source)
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path))
    writer = HermesHookWriter()
    writer.merge(HostInstall("hermes-0000000000000000", "hermes", "c", "p"))
    plugin = tmp_path / "plugins/jiuwen_memory/provider.py"
    plugin.write_text("version = user edit", encoding="utf-8")
    planned = writer.replacement_conflicts(HostInstall("", "hermes", "", ""))
    install = HostInstall(
        "hermes-1111111111111111",
        "hermes",
        "c",
        "p",
        replacements=planned,
        require_replacement_confirmation=True,
    )

    entries = writer.merge(install)

    recorded = next(
        entry.value for entry in entries if entry.section == "plugin"
    )
    assert recorded["managed"] is True and recorded["preexisting"] is True
    assert "digest" not in recorded and "receipt" not in recorded
    assert plugin.read_text() == "version = user edit"


def test_confirmed_hook_plan_cannot_disappear_before_writer_runs(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import HostConfigConflict

    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path))
    writer = HermesHookWriter()
    writer.merge(HostInstall("hermes-0000000000000000", "hermes", "c", "p"))
    planned = writer.replacement_conflicts(HostInstall("", "hermes", "", ""))
    install = HostInstall(
        "hermes-1111111111111111",
        "hermes",
        "c",
        "p",
        hooks_enabled=False,
        replacements=planned,
        require_replacement_confirmation=True,
    )
    (tmp_path / "config.yaml").unlink()
    (tmp_path / "plugins/jiuwen_memory").rename(tmp_path / "removed-plugin")

    with pytest.raises(HostConfigConflict, match="changed"):
        writer.merge(install)

    assert (tmp_path / "removed-plugin").is_dir()


@pytest.mark.parametrize("hooks_enabled", [False, True])
def test_rollback_preserves_plugin_published_by_another_profile(
    tmp_path, monkeypatch, hooks_enabled
):
    from jiuwen_memory_entry.local.hosts import hermes

    source = tmp_path / "package"
    source.mkdir()
    (source / "provider.py").write_text("version = old", encoding="utf-8")
    monkeypatch.setattr(hermes, "_plugin_source", lambda: source)
    hermes_home = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(hermes_home))
    writer = HermesHookWriter()
    writer.merge(HostInstall("hermes-0000000000000000", "hermes", "c", "p"))
    planned = writer.replacement_conflicts(HostInstall("", "hermes", "", ""))
    source.joinpath("provider.py").write_text("version = replacement", encoding="utf-8")
    install = HostInstall(
        "hermes-1111111111111111",
        "hermes",
        "c",
        "p",
        hooks_enabled=hooks_enabled,
        replacements=planned,
        require_replacement_confirmation=True,
    )
    entries = writer.merge(install)
    backups = [
        Path(entry.value["_transaction_backup"])
        for entry in entries
        if (entry.value or {}).get("_transaction_backup")
    ]
    assert backups
    source.joinpath("provider.py").write_text("version = other profile", encoding="utf-8")
    writer.merge(HostInstall("hermes-2222222222222222", "hermes", "c", "p", profile="other"))

    kept = writer.rollback(install, entries)

    plugin = hermes_home / "plugins/jiuwen_memory"
    assert any(entry.section == "plugin" for entry in kept)
    assert (plugin / "provider.py").read_text() == "version = other profile"
    assert any((backup / "old/provider.py").exists() for backup in backups)


def test_rollback_preserves_plugin_reused_by_another_profile(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import hermes

    source = tmp_path / "package"
    source.mkdir()
    (source / "provider.py").write_text("version = old", encoding="utf-8")
    monkeypatch.setattr(hermes, "_plugin_source", lambda: source)
    hermes_home = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(hermes_home))
    writer = HermesHookWriter()
    writer.merge(HostInstall("hermes-0000000000000000", "hermes", "c", "p"))
    planned = writer.replacement_conflicts(HostInstall("", "hermes", "", ""))
    source.joinpath("provider.py").write_text("version = shared", encoding="utf-8")
    install = HostInstall(
        "hermes-1111111111111111",
        "hermes",
        "c",
        "p",
        replacements=planned,
        require_replacement_confirmation=True,
    )
    entries = writer.merge(install)
    plugin = hermes_home / "plugins/jiuwen_memory"
    writer.merge(HostInstall("hermes-2222222222222222", "hermes", "c", "p", profile="other"))
    other = yaml.safe_load(
        (hermes_home / "profiles/other/config.yaml").read_text(encoding="utf-8")
    )
    assert other["memory"]["provider"] == "jiuwen_memory"
    published_inode = plugin.stat().st_ino

    kept = writer.rollback(install, entries)

    assert any(entry.section == "plugin" for entry in kept)
    assert (plugin / "provider.py").read_text() == "version = shared"
    assert plugin.stat().st_ino == published_inode
    assert any(
        (Path(entry.value["_transaction_backup"]) / "old/provider.py").exists()
        for entry in entries
        if (entry.value or {}).get("_transaction_backup")
    )


def test_internal_plugin_restore_failure_retains_old_bytes(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import PartialHostWriteError, hermes

    source = tmp_path / "package"
    source.mkdir()
    (source / "provider.py").write_text("version = old", encoding="utf-8")
    monkeypatch.setattr(hermes, "_plugin_source", lambda: source)
    hermes_home = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(hermes_home))
    writer = HermesHookWriter()
    writer.merge(HostInstall("hermes-0000000000000000", "hermes", "c", "p"))
    planned = writer.replacement_conflicts(HostInstall("", "hermes", "", ""))
    source.joinpath("provider.py").write_text("version = replacement", encoding="utf-8")
    install = HostInstall(
        "hermes-1111111111111111",
        "hermes",
        "c",
        "p",
        replacements=planned,
        require_replacement_confirmation=True,
    )
    original_rename = Path.rename
    plugin = hermes_home / "plugins/jiuwen_memory"

    def fail_previous_restore(path, target):
        if path.name == "old" and target == plugin:
            raise PermissionError("old plugin is still in use")
        return original_rename(path, target)

    monkeypatch.setattr(Path, "rename", fail_previous_restore)

    def fail_provider_write(*_args, **_kwargs):
        raise PermissionError("provider configuration is read-only")

    monkeypatch.setattr(hermes, "atomic_host_text", fail_provider_write)
    with pytest.raises(PartialHostWriteError) as caught:
        writer.merge(install)

    retained = [
        path
        for path in hermes_home.glob(".jiuwen-memory-plugin-*/old/provider.py")
        if path.read_text() == "version = old"
    ]
    assert retained, "the old plugin bytes must survive failed restoration"
    assert any(
        ".jiuwen-memory-plugin-" in note for note in getattr(caught.value, "__notes__", ())
    )


def test_hook_refresh_replaces_only_an_unchanged_managed_plugin(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import hermes

    source = tmp_path / "package"
    source.mkdir()
    (source / "provider.py").write_text("version = 1", encoding="utf-8")
    monkeypatch.setattr(hermes, "_plugin_source", lambda: source)
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path / "hermes"))
    install = HostInstall("i", "hermes", "i", "p", profile="work")
    HermesHookWriter.merge(install)
    plugin = tmp_path / "hermes/plugins/jiuwen_memory/provider.py"

    (source / "provider.py").write_text("version = 2", encoding="utf-8")
    status, reason, identity = HermesHookWriter.refresh(install, frozenset({"i"}))
    assert (status, reason) == ("updated", "")
    assert isinstance(identity, tuple)
    assert HermesHookWriter.refresh(install, frozenset({"i"})) == (
        "unchanged", "", identity,
    )
    assert plugin.read_text(encoding="utf-8") == "version = 2"
    plugin.write_text("edited", encoding="utf-8")

    assert HermesHookWriter.refresh(install, frozenset({"i"})) == (
        "blocked", "hook was modified", None,
    )
    assert plugin.read_text(encoding="utf-8") == "edited"


def test_hook_refresh_recovers_interrupted_plugin_swap(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import hermes

    source = tmp_path / "package"
    source.mkdir()
    (source / "provider.py").write_text("version = 1", encoding="utf-8")
    monkeypatch.setattr(hermes, "_plugin_source", lambda: source)
    hermes_home = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(hermes_home))
    install = HostInstall("i", "hermes", "i", "p", profile="work")
    HermesHookWriter.merge(install)
    plugin = hermes_home / "plugins/jiuwen_memory"

    (source / "provider.py").write_text("version = 2", encoding="utf-8")
    staging = hermes_home / ".jiuwen-memory-plugin-interrupted"
    staging.mkdir()
    plugin.rename(staging / "old")
    (staging / "new").mkdir()

    status, reason, identity = HermesHookWriter.refresh(install, frozenset({"i"}))

    assert (status, reason) == ("updated", "")
    assert isinstance(identity, tuple)
    assert plugin.joinpath("provider.py").read_text(encoding="utf-8") == "version = 2"
    assert not staging.exists()


def test_hook_refresh_blocks_ambiguous_interrupted_plugin_swaps(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import hermes

    source = tmp_path / "package"
    source.mkdir()
    (source / "provider.py").write_text("version = 1", encoding="utf-8")
    monkeypatch.setattr(hermes, "_plugin_source", lambda: source)
    hermes_home = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(hermes_home))
    install = HostInstall("i", "hermes", "i", "p", profile="work")
    HermesHookWriter.merge(install)
    plugin = hermes_home / "plugins/jiuwen_memory"
    first = hermes_home / ".jiuwen-memory-plugin-first"
    second = hermes_home / ".jiuwen-memory-plugin-second"
    (first / "new").mkdir(parents=True)
    (second / "old").mkdir(parents=True)
    (second / "new").mkdir()
    plugin.rename(first / "old")

    status, reason, identity = HermesHookWriter.refresh(install, frozenset({"i"}))

    assert (status, reason, identity) == (
        "blocked", "interrupted hook replacement is ambiguous", None,
    )
    assert not plugin.exists()
    assert first.exists() and second.exists()


def test_hook_refresh_recovers_after_process_is_terminated_during_swap(
    tmp_path, monkeypatch,
):
    from jiuwen_memory_entry.local.hosts import hermes

    source = tmp_path / "package"
    source.mkdir()
    (source / "provider.py").write_text("version = 1", encoding="utf-8")
    monkeypatch.setattr(hermes, "_plugin_source", lambda: source)
    hermes_home = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(hermes_home))
    install = HostInstall("i", "hermes", "i", "p", profile="work")
    HermesHookWriter.merge(install)
    plugin = hermes_home / "plugins/jiuwen_memory"
    (source / "provider.py").write_text("version = 2", encoding="utf-8")
    marker = tmp_path / "plugin-backed-up"
    script = """
import os
import time
from pathlib import Path
from jiuwen_memory_entry.local.hosts import HostInstall, hermes

hermes._plugin_source = lambda: Path(os.environ["TEST_PLUGIN_SOURCE"])
original_rename = Path.rename

def rename_and_pause(path, target):
    result = original_rename(path, target)
    if path.name == "jiuwen_memory" and Path(target).name == "old":
        Path(os.environ["TEST_MARKER"]).write_text("ready", encoding="ascii")
        time.sleep(30)
    return result

Path.rename = rename_and_pause
install = HostInstall("i", "hermes", "i", "p", profile="work")
hermes.HermesHookWriter.refresh(install, frozenset({"i"}))
"""
    env = os.environ.copy()
    env["TEST_PLUGIN_SOURCE"] = str(source)
    env["TEST_MARKER"] = str(marker)
    process = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    try:
        deadline = time.monotonic() + 10
        while not marker.exists() and time.monotonic() < deadline:
            assert process.poll() is None, "refresh exited before the plugin backup was created"
            time.sleep(0.02)
        assert marker.exists(), "refresh did not reach the plugin rename boundary"
        process.terminate()
        process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)

    backups = list(hermes_home.glob(".jiuwen-memory-plugin-*"))
    assert not plugin.exists()
    assert len(backups) == 1
    assert (backups[0] / "old").is_dir() and (backups[0] / "new").is_dir()

    status, reason, identity = HermesHookWriter.refresh(install, frozenset({"i"}))

    assert (status, reason) == ("updated", "")
    assert isinstance(identity, tuple)
    assert plugin.joinpath("provider.py").read_text(encoding="utf-8") == "version = 2"
    assert not list(hermes_home.glob(".jiuwen-memory-plugin-*"))


def test_hook_refresh_keeps_a_plugin_shared_with_another_service(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import hermes

    source = tmp_path / "package"
    source.mkdir()
    (source / "provider.py").write_text("version = 1", encoding="utf-8")
    monkeypatch.setattr(hermes, "_plugin_source", lambda: source)
    base = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(base))
    install = HostInstall("i", "hermes", "i", "p", profile="work")
    HermesHookWriter.merge(install)
    other = base / "profiles/life/config.yaml"
    other.parent.mkdir(parents=True)
    other.write_text(
        yaml.safe_dump({"memory": {"provider": "jiuwen_memory", "install_id": "foreign"}}),
        encoding="utf-8",
    )
    (source / "provider.py").write_text("version = 2", encoding="utf-8")

    assert HermesHookWriter.refresh(install, frozenset({"i"})) == (
        "blocked", "hook is shared with another service", None,
    )
    plugin = base / "plugins/jiuwen_memory/provider.py"
    assert plugin.read_text(encoding="utf-8") == "version = 1"


def test_hook_refresh_keeps_a_plugin_when_profile_ownership_is_unknown(
    tmp_path, monkeypatch,
):
    from jiuwen_memory_entry.local.hosts import hermes

    source = tmp_path / "package"
    source.mkdir()
    (source / "provider.py").write_text("version = 1", encoding="utf-8")
    monkeypatch.setattr(hermes, "_plugin_source", lambda: source)
    base = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(base))
    install = HostInstall("i", "hermes", "i", "p", profile="work")
    HermesHookWriter.merge(install)
    other = base / "profiles/life/config.yaml"
    other.parent.mkdir(parents=True)
    other.write_text("memory: [unterminated\n", encoding="utf-8")
    (source / "provider.py").write_text("version = 2", encoding="utf-8")

    assert HermesHookWriter.refresh(install, frozenset({"i"})) == (
        "blocked", "hook ownership is unknown", None,
    )
    plugin = base / "plugins/jiuwen_memory/provider.py"
    assert plugin.read_text(encoding="utf-8") == "version = 1"
