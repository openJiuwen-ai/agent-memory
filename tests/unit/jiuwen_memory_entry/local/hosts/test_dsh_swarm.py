"""DSH profile verification and JiuwenSwarm merge/rollback fidelity."""

from __future__ import annotations

import json

import pytest
import yaml

from jiuwen_memory_entry.local.hosts import (
    EntryRef,
    HostInstall,
    PartialHostWriteError,
)
from jiuwen_memory_entry.local.hosts.dsh import PACKAGE, DshWriter
from jiuwen_memory_entry.local.hosts.jiuwenswarm import JiuwenSwarmWriter
from jiuwen_memory_entry.local.hosts.transaction import FileSnapshot, restore_snapshots

pytestmark = pytest.mark.unit

INSTALL = HostInstall("dsh-1", "dsh", "dsh-1", "default")


class Result:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout


def _profiles(home, *names):
    for name in names:
        (home / "profiles" / name).mkdir(parents=True, exist_ok=True)


def test_dsh_merge_installs_into_all_supported_profiles_and_verifies(tmp_path, monkeypatch):
    home = tmp_path / "dsh"
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(home))
    _profiles(home, "desktop", "dsh-tui", "web")
    commands = []

    def run(args, **kwargs):
        commands.append(args)
        if "add" in args:
            return Result(0, "")
        return Result(0, f"{PACKAGE}\n")

    monkeypatch.setattr("subprocess.run", run)
    entries = DshWriter.merge(INSTALL)
    assert entries and DshWriter.verify(INSTALL)
    assert any("desktop" in " ".join(args) for args in commands)
    assert all("dsh-tui" not in args for args in commands)
    assert any("web" in " ".join(args) for args in commands)


def test_dsh_hook_merge_does_not_create_a_missing_home(tmp_path, monkeypatch):
    home = tmp_path / "dsh"
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(home))

    with pytest.raises(ValueError, match="no DSH profiles found"):
        DshWriter.merge(INSTALL)

    assert not home.exists()


def test_dsh_hook_installation_is_recorded_in_the_hook_layer(tmp_path, monkeypatch):
    home = tmp_path / "dsh"
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(home))
    _profiles(home, "web")
    monkeypatch.setattr(
        "subprocess.run",
        lambda args, **kwargs: Result(0, "" if "add" in args else f"{PACKAGE}\n"),
    )

    entries = DshWriter.merge(INSTALL)

    assert entries[0].section == "plugin"
    assert entries[0].layer == "hook"


def test_dsh_hook_merge_only_targets_existing_profiles(tmp_path, monkeypatch):
    home = tmp_path / "dsh"
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(home))
    _profiles(home, "desktop")
    commands = []
    monkeypatch.setattr(
        "subprocess.run",
        lambda args, **kwargs: (
            commands.append(args) or Result(0, "" if "add" in args else f"{PACKAGE}\n")
        ),
    )

    entries = DshWriter.merge(INSTALL)

    assert entries[0].value["profiles"] == ["desktop"]
    assert not (home / "profiles" / "dsh-tui").exists()
    assert not (home / "profiles" / "web").exists()
    assert all(
        "dsh-tui" not in args and "web" not in args for args in commands
    )


def test_dsh_explicit_profile_verify_only_checks_that_profile(tmp_path, monkeypatch):
    home = tmp_path / "dsh"
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(home))
    _profiles(home, "web")
    install = HostInstall("dsh-web", "dsh", "dsh-web", "default", profile="web")

    def run(args, **kwargs):
        profile = args[args.index("--profile") + 1] if "--profile" in args else ""
        return Result(0, f"{PACKAGE}\n" if "list" in args and profile == "web" else "")

    monkeypatch.setattr("subprocess.run", run)
    path = home / "jiuwen-memory.json"
    path.write_text(
        json.dumps(
            {
                "installations": {
                    "dsh-web": {
                        "install_id": "dsh-web",
                        "profiles": ["web"],
                        "added_profiles": ["web"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    assert DshWriter.verify(install)


def test_dsh_verify_fails_when_the_host_does_not_list_the_plugin(tmp_path, monkeypatch):
    home = tmp_path / "dsh"
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(home))
    _profiles(home, "web")
    monkeypatch.setattr(
        "subprocess.run", lambda args, **kwargs: Result(0, "other-plugin\n")
    )
    path = home / "jiuwen-memory.json"
    path.write_text(
        json.dumps(
            {
                "installations": {
                    "dsh-1": {
                        "install_id": "dsh-1",
                        "profiles": ["web"],
                        "added_profiles": ["web"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    assert DshWriter.verify(INSTALL) is False


def test_dsh_rollback_keeps_a_user_edited_record(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path / "dsh"))
    path = tmp_path / "dsh" / "jiuwen-memory.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "installations": {
                    "dsh-1": {
                        "install_id": "dsh-1",
                        "profiles": ["desktop"],
                        "added_profiles": ["desktop"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    kept = DshWriter.rollback(
        INSTALL,
        [
            EntryRef(
                path=path,
                section="plugin",
                value={
                    "install_id": "dsh-1",
                    "added_profiles": ["desktop", "dsh-tui", "web"],
                },
            )
        ],
    )
    assert kept and path.exists()


def test_swarm_rollback_restores_the_previous_block(tmp_path, monkeypatch):
    config = tmp_path / "swarm.yaml"
    monkeypatch.setenv("JIUWEN_SWARM_CONFIG", str(config))
    config.write_text(
        yaml.safe_dump(
            {"memory": {"builtin": {"jiuwen": {"enabled": True, "install_id": "old"}}}}
        ),
        encoding="utf-8",
    )
    writer = JiuwenSwarmWriter()
    entries = writer.merge(HostInstall("swarm-1", "jiuwenswarm", "swarm-1", "default"))
    assert writer.verify(HostInstall("swarm-1", "jiuwenswarm", "swarm-1", "default"))
    kept = writer.rollback(HostInstall("swarm-1", "jiuwenswarm", "swarm-1", "default"),
                           entries)
    assert kept == []
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert data["memory"]["builtin"]["jiuwen"] == {"enabled": True, "install_id": "old"}


def test_swarm_json_rollback_restores_the_previous_block(tmp_path, monkeypatch):
    config = tmp_path / "swarm.json"
    monkeypatch.setenv("JIUWEN_SWARM_CONFIG", str(config))
    config.write_text(
        json.dumps({"memory": {"builtin": {"jiuwen": {"install_id": "old"}}}}),
        encoding="utf-8",
    )
    writer = JiuwenSwarmWriter()
    install = HostInstall("swarm-1", "jiuwenswarm", "swarm-1", "default")
    entries = writer.merge(install)
    writer.rollback(install, entries)
    data = json.loads(config.read_text(encoding="utf-8"))
    assert data["memory"]["builtin"]["jiuwen"] == {"install_id": "old"}


def test_swarm_rollback_keeps_a_user_edited_block(tmp_path, monkeypatch):
    config = tmp_path / "swarm.yaml"
    monkeypatch.setenv("JIUWEN_SWARM_CONFIG", str(config))
    config.write_text("memory: {}\n", encoding="utf-8")
    writer = JiuwenSwarmWriter()
    install = HostInstall("swarm-1", "jiuwenswarm", "swarm-1", "default")
    entries = writer.merge(install)
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    data["memory"]["builtin"]["jiuwen"]["install_id"] = "user-edited"
    config.write_text(yaml.safe_dump(data), encoding="utf-8")
    kept = writer.rollback(install, entries)
    assert kept, "a user-edited block must be reported, not deleted"
    assert yaml.safe_load(config.read_text(encoding="utf-8"))["memory"]["builtin"][
        "jiuwen"
    ]["install_id"] == "user-edited"


def test_dsh_rollback_removes_only_the_profiles_this_install_added(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path / "dsh"))
    path = tmp_path / "dsh" / "jiuwen-memory.json"
    path.parent.mkdir(parents=True)
    record = {
        "install_id": "dsh-1",
        "profiles": ["web"],
        "added_profiles": ["web"],
    }
    path.write_text(
        json.dumps({"installations": {"dsh-1": record}}),
        encoding="utf-8",
    )
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return Result(0, "")

    monkeypatch.setattr("subprocess.run", run)
    kept = DshWriter.rollback(
        INSTALL,
        [
            EntryRef(
                path=path,
                section="plugin",
                value=record,
            )
        ],
    )
    assert kept == [] and not path.exists()
    assert sum("remove" in args for args in calls) == 1
    assert any("web" in args for args in calls)


def test_dsh_rollback_keeps_the_marker_when_removal_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path / "dsh"))
    path = tmp_path / "dsh" / "jiuwen-memory.json"
    path.parent.mkdir(parents=True)
    record = {
        "install_id": "dsh-1",
        "profiles": ["web"],
        "added_profiles": ["web"],
    }
    path.write_text(
        json.dumps({"installations": {"dsh-1": record}}),
        encoding="utf-8",
    )
    monkeypatch.setattr("subprocess.run", lambda args, **kwargs: Result(1, ""))
    kept = DshWriter.rollback(
        INSTALL, [EntryRef(path=path, section="plugin", value=record)]
    )
    assert kept and path.exists()


def test_dsh_rollback_cleans_side_effects_after_marker_restore(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path / "dsh"))
    path = tmp_path / "dsh" / "jiuwen-memory.json"
    path.parent.mkdir(parents=True)
    previous = {
        "install_id": "dsh-1",
        "profiles": ["desktop"],
        "added_profiles": [],
    }
    before = json.dumps({"installations": {"dsh-1": previous}}, indent=2) + "\n"
    path.write_text(before, encoding="utf-8", newline="")
    installed = {
        "install_id": "dsh-1",
        "profiles": ["desktop", "web"],
        "added_profiles": ["web"],
    }
    after = json.dumps({"installations": {"dsh-1": installed}}, indent=2) + "\n"
    snapshot = FileSnapshot(path, before, after)
    path.write_text(after, encoding="utf-8", newline="")
    calls = []
    monkeypatch.setattr(
        "subprocess.run",
        lambda args, **kwargs: calls.append(args) or Result(0, ""),
    )

    assert restore_snapshots([snapshot]) == ()
    kept = DshWriter.rollback(
        INSTALL,
        [
            EntryRef(
                path=path,
                section="plugin",
                value=installed,
                snapshots=(snapshot,),
                restore_side_effects=True,
            )
        ],
    )

    assert kept == []
    assert path.read_text(encoding="utf-8") == before
    assert any("remove" in args and "web" in args for args in calls)


def test_dsh_hook_records_can_coexist_for_distinct_profiles(tmp_path, monkeypatch):
    home = tmp_path / "dsh"
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(home))
    _profiles(home, "desktop", "web")
    installed = {"desktop": False, "web": False}

    def run(args, **kwargs):
        profile = args[args.index("--profile") + 1] if "--profile" in args else ""
        if "list" in args:
            return Result(0, f"{PACKAGE}\n" if installed.get(profile) else "")
        if "add" in args:
            installed[profile] = True
        if "remove" in args:
            installed[profile] = False
        return Result(0, "")

    monkeypatch.setattr("subprocess.run", run)
    desktop = HostInstall(
        "dsh-desktop", "dsh", "dsh-desktop", "default", profile="desktop"
    )
    web = HostInstall("dsh-web", "dsh", "dsh-web", "default", profile="web")

    desktop_entries = DshWriter.merge(desktop)
    web_entries = DshWriter.merge(web)
    records = json.loads((home / "jiuwen-memory.json").read_text(encoding="utf-8"))[
        "installations"
    ]

    assert set(records) == {"dsh-desktop", "dsh-web"}
    assert DshWriter.rollback(desktop, desktop_entries) == []
    remaining = json.loads((home / "jiuwen-memory.json").read_text(encoding="utf-8"))[
        "installations"
    ]
    assert set(remaining) == {"dsh-web"}
    assert DshWriter.rollback(web, web_entries) == []
    assert not (home / "jiuwen-memory.json").exists()


def test_dsh_hook_rejects_overlapping_profile_ownership(tmp_path, monkeypatch):
    home = tmp_path / "dsh"
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(home))
    _profiles(home, "desktop")
    monkeypatch.setattr(
        "subprocess.run",
        lambda args, **kwargs: Result(0, "" if "add" in args else f"{PACKAGE}\n"),
    )
    first = HostInstall("dsh-1", "dsh", "dsh-1", "default", profile="desktop")
    second = HostInstall("dsh-2", "dsh", "dsh-2", "default", profile="desktop")

    DshWriter.merge(first)
    with pytest.raises(ValueError, match="already manages"):
        DshWriter.merge(second)


def test_dsh_hook_partial_failure_returns_cleanup_entry(
    tmp_path, monkeypatch
):
    home = tmp_path / "dsh"
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(home))
    _profiles(home, "desktop", "web")
    monkeypatch.setattr(
        "jiuwen_memory_entry.local.hosts.dsh._plugin_listed",
        lambda _profile, _root: False,
    )
    monkeypatch.setattr(
        "jiuwen_memory_entry.local.hosts.dsh._install_profile",
        lambda profile: profile == "desktop",
    )
    monkeypatch.setattr(
        "jiuwen_memory_entry.local.hosts.dsh._plugin_removed",
        lambda _profile, _root: False,
    )

    with pytest.raises(PartialHostWriteError) as caught:
        DshWriter.merge(INSTALL)

    assert [entry.section for entry in caught.value.entries] == ["plugin"]
    record = caught.value.entries[0].value
    assert record["added_profiles"] == ["desktop"]


def test_swarm_rollback_keeps_a_user_edited_project(tmp_path, monkeypatch):
    config = tmp_path / "swarm.yaml"
    monkeypatch.setenv("JIUWEN_SWARM_CONFIG", str(config))
    config.write_text("memory: {}\n", encoding="utf-8")
    writer = JiuwenSwarmWriter()
    install = HostInstall("swarm-1", "jiuwenswarm", "swarm-1", "default")
    entries = writer.merge(install)
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    data["memory"]["builtin"]["jiuwen"]["project"] = "user-edited"
    config.write_text(yaml.safe_dump(data), encoding="utf-8")
    writer.rollback(install, entries)
    block = yaml.safe_load(config.read_text(encoding="utf-8"))["memory"]["builtin"][
        "jiuwen"
    ]
    assert block["project"] == "user-edited"
    assert "connection" not in block
    assert "install_id" not in block
