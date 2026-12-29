"""DSH MCP writer inserts the client and preserves other patch operations."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from dataclasses import replace

import pytest
import yaml

from jiuwen_memory_entry.local.hosts import (
    HostConfigConflict,
    HostInstall,
    LegacyHostConfigConflict,
)
from jiuwen_memory_entry.local.hosts import dsh as dsh_module
from jiuwen_memory_entry.local.hosts.dsh import (
    MCP_PLUGIN,
    DshHookWriter,
    DshMcpWriter,
    DshWriter,
    dsh_home,
)
from jiuwen_memory_entry.local.hosts.skill import MemorySkillWriter

pytestmark = pytest.mark.unit


def test_hook_layer_reports_missing_launcher(monkeypatch):
    from jiuwen_memory_entry.local.hosts import registry

    monkeypatch.setattr(registry, "agent_executable", lambda *_names: None)

    assert DshHookWriter.available() is False


def test_hook_writer_uses_launcher_bound_to_the_install(
    tmp_path, monkeypatch,
):
    from jiuwen_memory_entry.local.hosts import registry

    home = tmp_path / "dsh"
    (home / "profiles" / "desktop").mkdir(parents=True)
    launcher = tmp_path / "bin" / "dsh"
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    launcher.chmod(0o755)
    bound = launcher.resolve()
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(home))
    monkeypatch.setattr(
        registry,
        "agent_executable",
        lambda *_names: (_ for _ in ()).throw(
            AssertionError("a bound launcher must not be resolved from PATH")
        ),
    )
    calls = []

    def run(argv, **_kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=dsh_module.PACKAGE, stderr="")

    monkeypatch.setattr(dsh_module.subprocess, "run", run)
    install = HostInstall(
        "dsh-1111111111111111",
        "dsh",
        "connector",
        "project",
        profile="desktop",
        launcher_override=str(launcher),
    )

    assert DshHookWriter.available(install)
    DshWriter.merge(install)

    assert calls and all(call[0] == str(bound) for call in calls)


@pytest.mark.skipif(os.name != "posix", reason="file symlink behavior")
def test_bound_launcher_symlink_keeps_its_public_name_and_executes_the_target(
    tmp_path, monkeypatch,
):
    from jiuwen_memory_entry.local.hosts import registry

    home = tmp_path / "dsh"
    (home / "profiles" / "desktop").mkdir(parents=True)
    target = tmp_path / "lib" / "dsh-runtime"
    target.parent.mkdir()
    target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    target.chmod(0o755)
    launcher = tmp_path / "bin" / "dsh"
    launcher.parent.mkdir()
    launcher.symlink_to(target)
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(home))
    monkeypatch.setattr(
        registry,
        "agent_executable",
        lambda *_names: (_ for _ in ()).throw(AssertionError("PATH must not be used")),
    )
    calls = []

    def run(argv, **_kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=dsh_module.PACKAGE, stderr="")

    monkeypatch.setattr(dsh_module.subprocess, "run", run)
    install = HostInstall(
        "dsh-2222222222222222",
        "dsh",
        "connector",
        "project",
        profile="desktop",
        launcher_override=str(launcher),
    )

    assert DshHookWriter.available(install)
    DshWriter.merge(install)

    assert calls and all(call[0] == str(target.resolve()) for call in calls)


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


def test_flat_legacy_patch_needs_home_before_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path))
    path = tmp_path / "profiles/web/cordis.patch.yml"
    path.parent.mkdir(parents=True)
    old = HostInstall("dsh-0000000000000000", "dsh", "c", "p", profile="web")
    # DSH plugin IDs contain only the first eight characters of the install ID.
    current = replace(old, install_id="dsh-0000111111111111", memory_home=str(tmp_path))
    plugin = {
        "id": "jiuwen-memory-dsh-0000", "name": MCP_PLUGIN,
        "config": {"serverName": "jiuwen-memory", "transport": "stdio", **old.mcp_server()},
    }
    path.write_text(yaml.safe_dump([plugin]), encoding="utf-8")
    before = path.read_bytes()
    writer = DshMcpWriter()
    with pytest.raises(LegacyHostConfigConflict):
        writer.merge(current)
    assert path.read_bytes() == before

    plugin["config"]["env"]["JIUWEN_MEMORY_HOME"] = current.memory_home
    path.write_text(yaml.safe_dump([plugin]), encoding="utf-8")
    entries = writer.merge(current)
    assert entries[0].value["previous_install_id"] == old.install_id
    assert writer.verify(current)
    path.write_bytes(before)
    assert writer.rollback(current, entries) == entries
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "case",
    ["active", "other_home", "http", "edited", "id", "duplicate", "targeted", "extra_patch_key"],
)
def test_dsh_recovery_preserves_conflicting_patch(tmp_path, monkeypatch, case):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path))
    path = tmp_path / "profiles/desktop/cordis.patch.yml"
    path.parent.mkdir(parents=True)
    old = HostInstall(
        "dsh-0000000000000000", "dsh", "c", "p", profile="desktop", memory_home=str(tmp_path)
    )
    current = replace(old, install_id="dsh-1111111111111111")
    if case == "active":
        (tmp_path / "installs" / old.install_id).mkdir(parents=True)
    elif case == "other_home":
        old = replace(old, memory_home=str(tmp_path / "other"))
    elif case == "http":
        old = replace(old, http_url="http://127.0.0.1:8137/portal/agent-mcp")
    writer = DshMcpWriter()
    writer.merge(old)
    patch = yaml.safe_load(path.read_bytes())
    plugin = patch[0]["insert"][0]
    if case == "edited":
        plugin["config"]["args"].append("--custom")
    elif case == "id":
        plugin["id"] = "user-plugin"
    elif case == "duplicate":
        patch.append(plugin)
    elif case == "targeted":
        patch[0]["id"] = "user-section"
    elif case == "extra_patch_key":
        patch[0]["before"] = "other-plugin"
    path.write_text(yaml.safe_dump(patch), encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(HostConfigConflict):
        writer.merge(current)
    assert path.read_bytes() == before


def test_dsh_replaces_duplicates_only_after_exact_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path))
    path = tmp_path / "profiles/desktop/cordis.patch.yml"
    path.parent.mkdir(parents=True)
    writer = DshMcpWriter()
    install = HostInstall("dsh-1111111111111111", "dsh", "c", "p", profile="desktop")
    user = {"name": "unrelated"}
    plugins = [
        {"id": key, "name": MCP_PLUGIN, "config": {"serverName": "jiuwen-memory"}}
        for key in ("first", "second")
    ]
    original = yaml.safe_dump([{"insert": [user, *plugins]}]).encode()
    path.write_bytes(original)
    plan = writer.replacement_conflicts(replace(install, install_id=""))
    assert len(plan) == 2
    with pytest.raises(HostConfigConflict):
        writer.merge(install)
    assert path.read_bytes() == original

    approved = replace(install, replacements=plan)
    changed = original.replace(b"second", b"changed")
    path.write_bytes(changed)
    with pytest.raises(HostConfigConflict, match="configuration changed"):
        writer.merge(approved)
    assert path.read_bytes() == changed

    path.write_bytes(original)
    entries = writer.merge(approved)
    assert writer.verify(approved)
    assert not writer.rollback(approved, entries)
    assert yaml.safe_load(path.read_bytes()) == [{"insert": [user]}]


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


def test_non_utf8_patch_snapshot_restores_exact_bytes(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts.transaction import restore_snapshots

    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path))
    path = tmp_path / "profiles/desktop/cordis.patch.yml"
    path.parent.mkdir(parents=True)
    original = "[]\n".encode("utf-16")
    path.write_bytes(original)
    install = HostInstall("dsh-1111111111111111", "dsh", "c", "p", profile="desktop")

    entries = DshMcpWriter().merge(install)

    assert restore_snapshots(list(entries[0].snapshots)) == ()
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    "case",
    ["moved_targeted", "copied_other_patch", "copied_same_insert", "extra_insert_key", "bad_bytes"],
)
def test_dsh_mcp_rollback_preserves_targeted_copied_and_extended_patches(
    tmp_path, monkeypatch, case
):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path))
    path = tmp_path / "profiles/desktop/cordis.patch.yml"
    path.parent.mkdir(parents=True)
    install = HostInstall(
        "dsh-1111111111111111", "dsh", "c", "p", profile="desktop", memory_home=str(tmp_path)
    )
    writer = DshMcpWriter()
    entries = writer.merge(install)
    data = yaml.safe_load(path.read_bytes())
    plugin = dict(data[0]["insert"][0])

    if case == "moved_targeted":
        data = [{"id": "user-target", "insert": [plugin]}]
    elif case == "copied_other_patch":
        data.append({"insert": [plugin]})
    elif case == "copied_same_insert":
        data[0]["insert"].append(plugin)
    elif case == "extra_insert_key":
        data[0]["before"] = "other-plugin"

    before = b"\xffbad" if case == "bad_bytes" else yaml.safe_dump(data, sort_keys=False).encode()
    path.write_bytes(before)

    for attempt in (entries, [replace(entries[0], cleanup_status="incomplete")]):
        assert writer.rollback(install, attempt) == entries
        assert path.read_bytes() == before


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_dsh_mcp_rollback_removes_only_managed_item_from_shared_insert(
    tmp_path, monkeypatch, encoding
):
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(tmp_path))
    path = tmp_path / "profiles/desktop/cordis.patch.yml"
    path.parent.mkdir(parents=True)
    install = HostInstall(
        "dsh-1111111111111111", "dsh", "c", "p", profile="desktop", memory_home=str(tmp_path)
    )
    writer = DshMcpWriter()
    entries = writer.merge(install)
    data = yaml.safe_load(path.read_bytes())
    other = {"id": "user-extra", "name": "user-plugin"}
    data[0]["insert"].append(other)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding=encoding)

    assert writer.rollback(install, entries) == []
    assert yaml.safe_load(path.read_bytes()) == [{"insert": [other]}]


@pytest.mark.parametrize("writer", [DshMcpWriter, DshWriter], ids=["mcp", "hook"])
def test_dsh_concurrent_recovery_allows_single_winner(tmp_path, dsh, writer):
    home_a, home_b = tmp_path / "home-a", tmp_path / "home-b"
    (home_a / "installs").mkdir(parents=True)
    (home_b / "installs").mkdir(parents=True)
    old = HostInstall(
        "dsh-0000000000000000", "dsh", "c", "p", profile="desktop", memory_home=str(home_a)
    )
    writer = writer()
    writer.merge(old)
    other_service = replace(old, install_id="dsh-9999999999999999", memory_home=str(home_b))
    (home_b / "installs" / other_service.install_id).mkdir()
    with pytest.raises(HostConfigConflict):
        writer.merge(other_service)

    first = replace(old, install_id="dsh-1111111111111111", previous_install_id=old.install_id)
    second = replace(first, install_id="dsh-2222222222222222")
    (home_a / "installs" / first.install_id).mkdir()
    (home_a / "installs" / second.install_id).mkdir()

    barrier = threading.Barrier(2)
    results: dict[str, str] = {}

    def worker(candidate: HostInstall) -> None:
        barrier.wait(timeout=10)
        try:
            writer.merge(candidate)
            results[candidate.install_id] = "ok"
        except HostConfigConflict:
            results[candidate.install_id] = "conflict"

    threads = [
        threading.Thread(target=worker, args=(first,)),
        threading.Thread(target=worker, args=(second,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()

    winners = [iid for iid, status in results.items() if status == "ok"]
    losers = [iid for iid, status in results.items() if status == "conflict"]
    assert len(winners) == 1 and len(losers) == 1
    winner = first if winners[0] == first.install_id else second
    assert writer.verify(winner)
    if isinstance(writer, DshWriter):
        assert set(json.loads(dsh.marker.read_bytes())["installations"]) == {winner.install_id}


def test_dsh_mcp_concurrent_edit_before_verify_prevents_rollback_overwrite(
    tmp_path, monkeypatch
):
    from jiuwen_memory_entry.local.install import _undo_pending_layer

    dsh_root = tmp_path / "dsh"
    home_a = tmp_path / "home-a"
    (dsh_root / "profiles/desktop").mkdir(parents=True)
    (home_a / "installs").mkdir(parents=True)
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(dsh_root))

    first = HostInstall(
        "dsh-1111111111111111", "dsh", "c", "p", profile="desktop", memory_home=str(home_a)
    )
    second = HostInstall(
        "dsh-2222222222222222", "dsh", "c", "p", profile="desktop", memory_home=str(home_a)
    )
    writer = DshMcpWriter()
    path = dsh_root / "profiles/desktop/cordis.patch.yml"

    merged_event = threading.Event()
    edited_event = threading.Event()
    outcome: dict[str, object] = {}

    def first_worker() -> None:
        entries = writer.merge(first)
        merged_event.set()
        assert edited_event.wait(timeout=10)
        outcome["verified"] = writer.verify(first)
        outcome["kept"] = _undo_pending_layer("dsh", first, entries)

    thread = threading.Thread(target=first_worker)
    thread.start()
    assert merged_event.wait(timeout=10)

    # Second installation replaces the config while first is paused before verify.
    path.unlink()
    writer.merge(second)
    second_bytes = path.read_bytes()
    edited_event.set()
    thread.join(timeout=10)
    assert not thread.is_alive()

    assert outcome.get("verified") is False
    assert outcome.get("kept")
    assert path.read_bytes() == second_bytes
    assert writer.verify(second)
