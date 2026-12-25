"""DSH profile verification and JiuwenSwarm merge/rollback fidelity."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace

import pytest
import yaml

from jiuwen_memory_entry.local.hosts import (
    EntryRef,
    HostInstall,
    PartialHostWriteError,
)
from jiuwen_memory_entry.local.hosts.dsh import PACKAGE, DshHookWriter, DshWriter
from jiuwen_memory_entry.local.hosts.jiuwenswarm import JiuwenSwarmWriter
from jiuwen_memory_entry.local.hosts.transaction import FileSnapshot, restore_snapshots
from jiuwen_memory_entry.local.install import _undo_pending_layer

pytestmark = pytest.mark.unit

INSTALL = HostInstall("dsh-1", "dsh", "dsh-1", "default")


@pytest.fixture(autouse=True)
def _resolved_dsh_launcher(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import registry

    launcher = tmp_path / "bin" / "dsh"
    launcher.parent.mkdir()
    launcher.touch()
    launcher.chmod(0o755)
    monkeypatch.setattr(registry, "agent_executable", lambda *_names: launcher)


class Result:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout


def _profiles(home, *names):
    for name in names:
        (home / "profiles" / name).mkdir(parents=True, exist_ok=True)


def test_dsh_plugin_command_uses_the_currently_resolved_launcher(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import registry
    from jiuwen_memory_entry.local.hosts.dsh import _run

    launcher = tmp_path / "user-bin" / "dsh.cmd"
    launcher.parent.mkdir()
    launcher.touch()
    calls = []
    monkeypatch.setattr(registry, "agent_executable", lambda *_: launcher)
    monkeypatch.setattr(
        subprocess, "run", lambda args, **kwargs: calls.append(args) or Result()
    )

    result = _run(["plugin", "list"], tmp_path)

    assert result is not None and result.returncode == 0
    assert calls == [[str(launcher), "plugin", "list"]]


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
    calls = []
    monkeypatch.setattr(
        "subprocess.run", lambda args, **_kwargs: calls.append(args) or Result(0, "")
    )
    kept = DshWriter.rollback(
        INSTALL,
        [
            EntryRef(
                path=path,
                section="plugin",
                value={
                    "install_id": "dsh-1",
                    "profiles": ["desktop", "dsh-tui", "web"],
                    "added_profiles": ["desktop", "dsh-tui", "web"],
                },
            )
        ],
    )
    assert kept and path.exists()
    assert calls == []
    assert kept[0].cleanup_status == "modified"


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


OLD = "dsh-0000000000000000"
CURRENT = "dsh-1111111111111111"
OTHER = "dsh-2222222222222222"


def _install(tmp_path, owner=CURRENT, profile="desktop", previous=""):
    return HostInstall(
        owner, "dsh", owner, "default", memory_home=str(tmp_path),
        profile=profile, previous_install_id=previous,
    )


def _record(owner, *profiles, service="local"):
    return {
        "install_id": owner, "package": PACKAGE, "service": service,
        "profiles": list(profiles), "added_profiles": list(profiles),
    }


def _write_records(dsh, *records):
    owners = {record["install_id"]: record for record in records}
    dsh.marker.write_text(json.dumps({"installations": owners}), encoding="utf-8")


def _records(dsh):
    return json.loads(dsh.marker.read_bytes())["installations"]


def test_dsh_hook_hands_over_orphaned_previous_install_and_splits_shared(tmp_path, dsh):
    _profiles(dsh.root, "web")
    DshWriter.merge(_install(tmp_path, OLD, profile=""))
    current = _install(tmp_path, previous=OLD)
    entries = DshWriter.merge(current)

    assert _records(dsh) == {OLD: _record(OLD, "web"), CURRENT: _record(CURRENT, "desktop")}
    assert DshWriter.rollback(current, entries) == []
    assert dsh.installed == {"desktop": False, "web": True}
    assert set(_records(dsh)) == {OLD}


@pytest.mark.parametrize("case", ["live_old", "other_owner", "non_local"])
def test_dsh_hook_rejects_unqualified_handover(tmp_path, dsh, case):
    if case == "live_old":
        (tmp_path / "installs" / OLD).mkdir(parents=True)
    service = "http" if case == "non_local" else "local"
    _write_records(dsh, _record(OLD, "desktop", service=service))
    before = dsh.marker.read_bytes()
    current = _install(tmp_path, previous="" if case == "other_owner" else OLD)
    with pytest.raises(ValueError, match="already manages"):
        DshWriter.merge(current)
    assert dsh.marker.read_bytes() == before


def test_dsh_hook_pending_undo_removes_only_newly_added_profiles(tmp_path, dsh):
    _profiles(dsh.root, "web")
    dsh.installed["desktop"] = True
    _write_records(dsh, _record(OLD, "desktop"))
    before = dsh.marker.read_bytes()
    current = _install(tmp_path, profile="", previous=OLD)
    entries = DshWriter.merge(current)
    assert dsh.installed == {"desktop": True, "web": True}
    assert _undo_pending_layer("dsh", current, entries) == []
    assert dsh.removed == ["web"]
    assert dsh.installed == {"desktop": True, "web": False}
    assert dsh.marker.read_bytes() == before


def test_dsh_hook_handover_and_cleanup_support_multiple_retired_install_ids(tmp_path, dsh):
    _profiles(dsh.root, "web")
    desktop = _install(tmp_path, OLD)
    web = _install(tmp_path, OTHER, profile="web")
    current = replace(
        _install(tmp_path, profile="", previous=OLD), previous_install_ids=(OLD, OTHER)
    )
    DshWriter.merge(desktop)
    DshWriter.merge(web)
    entries = DshWriter.merge(current)
    assert _records(dsh) == {CURRENT: _record(CURRENT, "desktop", "web")}
    assert DshWriter.rollback(current, entries) == []
    assert dsh.installed == {"desktop": False, "web": False}

    DshWriter.merge(desktop)
    DshWriter.merge(web)
    assert DshWriter.cleanup_retired(current, root=dsh.root) == []
    assert dsh.installed == {"desktop": False, "web": False}
    assert not dsh.marker.exists()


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


def test_dsh_rollback_checks_ownership_before_uninstalling(tmp_path, dsh):
    _profiles(dsh.root, "web")
    dsh.installed.update(desktop=True, web=True)
    install = _install(tmp_path)
    entry = EntryRef(
        path=dsh.marker, section="plugin", value=_record(CURRENT, "desktop"),
        raw=PACKAGE, layer="hook",
    )
    for corrupt in ("", "json", "profiles", "added_profiles"):
        if corrupt == "json":
            dsh.marker.write_text("{corrupt", encoding="utf-8")
        elif corrupt:
            _write_records(dsh, {**entry.value, corrupt: [["desktop"]]})
        kept = DshWriter.rollback(install, [entry])
        assert kept and kept[0].cleanup_status == "incomplete"
        assert dsh.removed == []

    new_owner = _record(OTHER, "desktop")
    _write_records(dsh, new_owner)
    assert DshWriter.rollback(install, [entry]) == []
    assert dsh.removed == []
    assert _records(dsh) == {OTHER: new_owner}

    # After a partial handover the original owner may still remove web.
    _write_records(dsh, new_owner, _record(CURRENT, "web"))
    shared = replace(entry, value=_record(CURRENT, "desktop", "web"))
    assert DshWriter.rollback(install, [shared]) == []
    assert dsh.removed == ["web"]
    assert _records(dsh) == {OTHER: new_owner}


def test_dsh_merge_partial_failure_preserves_retired_owner_and_uninstalled_profiles(tmp_path, dsh):
    _profiles(dsh.root, "web")
    _write_records(dsh, _record(OLD, "web"))
    current = _install(tmp_path, profile="", previous=OLD)
    dsh.allow_web_add = dsh.allow_remove = False
    with pytest.raises(PartialHostWriteError) as caught:
        DshWriter.merge(current)
    assert _records(dsh) == {OLD: _record(OLD, "web"), CURRENT: _record(CURRENT, "desktop")}
    assert caught.value.entries[0].value["profiles"] == ["desktop"]

    dsh.allow_web_add = dsh.allow_remove = True
    entries = DshWriter.merge(current)
    assert _records(dsh) == {CURRENT: _record(CURRENT, "desktop", "web")}
    assert DshWriter.rollback(current, entries) == []
    assert dsh.installed == {"desktop": False, "web": False}
    assert not dsh.marker.exists()


def test_dsh_retired_cleanup_skips_empty_scope_and_missing_preinstalled_profile(tmp_path, dsh):
    current = _install(tmp_path, previous=OLD)
    _write_records(dsh, {**_record(OLD, "desktop"), "added_profiles": []})
    (dsh.root / "profiles" / "desktop").rmdir()
    assert DshWriter.cleanup_retired(current) == []
    assert not dsh.marker.exists() and not dsh.removed

    dsh.root.rename(tmp_path / "previous-dsh")
    for scope in ([], {OLD: None}, {OLD: "desktop"}, {OLD: ["unknown"]}):
        entry = EntryRef(dsh.marker, "retired_plugin", {"owner_profiles": scope})
        assert DshWriter.rollback(current, [entry]) == []


def test_dsh_retired_cleanup_retry_respects_original_profiles_and_missing_dirs(tmp_path, dsh):
    _write_records(dsh, _record(OLD, "desktop", "web"), _record(OTHER, "web"))
    dsh.installed.update(desktop=True, web=True)
    current = replace(_install(tmp_path, previous=OLD), previous_install_ids=(OLD, OTHER))
    dsh.allow_remove = False
    pending = DshWriter.cleanup_retired(current, root=dsh.root, raise_on_corrupt=False)
    assert len(pending) == 1 and pending[0].cleanup_status == "incomplete"
    assert pending[0].value["owner_profiles"] == {OLD: ["desktop"]}

    desktop = dsh.root / "profiles" / "desktop"
    moved = desktop.rename(tmp_path / "desktop-moved")
    _profiles(dsh.root, "web")
    dsh.allow_remove = True
    retry = DshWriter.rollback(current, pending)
    assert len(retry) == 1 and retry[0].cleanup_status == "incomplete"
    assert retry[0].value["owner_profiles"] == {OLD: ["desktop"]}
    assert dsh.installed == {"desktop": True, "web": True}

    moved.rename(desktop)
    for _ in range(2):
        assert DshWriter.rollback(current, retry) == []
        assert dsh.installed == {"desktop": False, "web": True}
        assert _records(dsh) == {OLD: _record(OLD, "web"), OTHER: _record(OTHER, "web")}


@pytest.mark.parametrize("installed", [False, True])
@pytest.mark.parametrize("profiles", [(), ("desktop",), ("desktop", "web")])
def test_dsh_undo_restores_only_the_transferred_profile(tmp_path, dsh, installed, profiles):
    _profiles(dsh.root, "web")
    if profiles:
        _write_records(dsh, _record(OLD, *profiles))
    dsh.installed.update(desktop=installed, web=True)
    current = _install(tmp_path, previous=OLD)
    entries = DshWriter.merge(current)
    assert dsh.installed["desktop"] is True
    DshWriter.merge(_install(tmp_path, OTHER, profile="web", previous=OLD))
    expected = {OTHER: _records(dsh).get(OTHER)}
    if profiles:
        expected[OLD] = _record(OLD, "desktop")

    assert not _undo_pending_layer("dsh", current, entries)
    assert dsh.installed == {"desktop": installed, "web": True}
    assert dsh.removed == ([] if installed else ["desktop"])
    assert _records(dsh) == expected


def test_dsh_undo_leaves_a_new_owner_of_the_same_profile_intact(tmp_path, dsh):
    _write_records(dsh, _record(OLD, "desktop"))
    current = _install(tmp_path, previous=OLD)
    entries = DshWriter.merge(current)
    DshWriter.merge(_install(tmp_path, OTHER, previous=CURRENT))

    assert not _undo_pending_layer("dsh", current, entries)
    assert _records(dsh) == {OTHER: _record(OTHER, "desktop")}
    assert dsh.installed["desktop"] and not dsh.removed


def test_dsh_undo_keeps_edited_old_record_and_reports_incomplete(tmp_path, dsh):
    _write_records(dsh, _record(OLD, "desktop", "web"))
    current = _install(tmp_path, previous=OLD)
    entries = DshWriter.merge(current)
    records = _records(dsh)
    old = records.get(OLD)
    assert old == _record(OLD, "web")
    old["service"] = "http"
    _write_records(dsh, *records.values())

    kept = _undo_pending_layer("dsh", current, entries)
    assert len(kept) == 1 and kept[0].cleanup_status == "incomplete"
    assert _records(dsh) == records and not dsh.removed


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


@pytest.mark.parametrize("hooks_enabled", [True, False])
def test_confirmed_replacement_takes_over_an_old_dsh_hook_record(
    tmp_path, monkeypatch, hooks_enabled
):
    from jiuwen_memory_entry.local.hosts import dsh as dsh_module

    home = tmp_path / "dsh"
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(home))
    _profiles(home, "web")
    record_path = home / "jiuwen-memory.json"
    old_id = "dsh-0000000000000000"
    record_path.write_text(
        json.dumps(
            {
                "installations": {
                    old_id: {
                        "install_id": old_id,
                        "package": PACKAGE,
                        "profiles": ["web"],
                        "added_profiles": ["web"],
                        "service": "local",
                    }
                }
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(dsh_module, "_plugin_listed", lambda *_args: True)
    monkeypatch.setattr(dsh_module, "_plugin_removed", lambda *_args: True)
    writer = DshHookWriter()
    preview = HostInstall("", "dsh", "", "", profile="web")
    planned = writer.replacement_conflicts(preview)
    install = HostInstall(
        "dsh-1111111111111111",
        "dsh",
        "connector",
        "default",
        profile="web",
        hooks_enabled=hooks_enabled,
        replacements=planned,
        require_replacement_confirmation=True,
    )

    writer.merge(install)

    records = json.loads(record_path.read_text(encoding="utf-8"))["installations"] \
        if record_path.exists() else {}
    assert old_id not in records
    if hooks_enabled:
        assert set(records) == {install.install_id}
    else:
        assert records == {}
    assert writer.verify(install)


def test_confirmed_replacement_keeps_dsh_record_when_plugin_removal_fails(
    tmp_path, monkeypatch
):
    from jiuwen_memory_entry.local.hosts import dsh as dsh_module

    home = tmp_path / "dsh"
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(home))
    _profiles(home, "desktop", "web")
    record_path = home / "jiuwen-memory.json"
    old_id = "dsh-0000000000000000"
    before = (
        json.dumps(
            {
                "installations": {
                    old_id: {
                        "install_id": old_id,
                        "package": PACKAGE,
                        "profiles": ["desktop", "web"],
                        "added_profiles": ["desktop", "web"],
                        "service": "local",
                    }
                }
            }
        )
        + "\n"
    )
    record_path.write_text(before, encoding="utf-8")
    installed: list[str] = []
    monkeypatch.setattr(
        dsh_module,
        "_plugin_removed",
        lambda profile, _root: profile == "desktop",
    )
    monkeypatch.setattr(
        dsh_module,
        "_plugin_listed",
        lambda profile, _root: profile == "web",
    )
    monkeypatch.setattr(
        dsh_module,
        "_install_profile",
        lambda profile: installed.append(profile) or True,
    )
    writer = DshHookWriter()
    preview = HostInstall("", "dsh", "", "")
    planned = writer.replacement_conflicts(preview)
    install = HostInstall(
        "dsh-1111111111111111",
        "dsh",
        "connector",
        "default",
        hooks_enabled=False,
        replacements=planned,
        require_replacement_confirmation=True,
    )

    with pytest.raises(ValueError, match="could not remove"):
        writer.merge(install)

    assert record_path.read_text(encoding="utf-8") == before
    assert installed == ["desktop"]
