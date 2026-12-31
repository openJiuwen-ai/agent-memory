"""The shared Jiuwen Memory skill installs, verifies and rolls back per host."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from jiuwen_memory_entry.local.hosts import HostInstall
from jiuwen_memory_entry.local.hosts.skill import (
    MemorySkillWriter,
    _digest,
    _source_path,
    install_skill_document,
    skill_directory,
    skill_install_status,
)
from jiuwen_memory_entry.local.hosts.transaction import FileSnapshot, restore_snapshots

pytestmark = pytest.mark.unit


def _install(install_id: str, host: str, **kwargs) -> HostInstall:
    return HostInstall(install_id, host, install_id, "default", **kwargs)


def test_reviewed_skill_uses_profile_and_leaves_connector_untouched(tmp_path):
    library = skill_directory("hermes", tmp_path, "research")
    assert library == tmp_path / "profiles" / "research" / "skills"
    library.mkdir(parents=True)
    for name in ("../outside", "jiuwen-memory", "nul", "", "x" * 65):
        assert install_skill_document(library, name, "example") == "conflict"
    assert not list(library.iterdir())
    with pytest.raises(ValueError):
        skill_directory("hermes", tmp_path, "..")
    (library / "existing").mkdir()
    assert install_skill_document(library, "existing", "example") == "conflict"
    assert not list((library / "existing").iterdir())


def test_skill_status_observes_external_changes_without_writing(tmp_path):
    library = tmp_path / "skills"
    name = "csv-check"
    assert skill_install_status(library, name, "draft") == "unavailable"
    assert not library.exists()
    library.mkdir()
    assert skill_install_status(library, name, "draft") == "available"
    assert not list(library.iterdir())
    assert install_skill_document(library, name, "draft") == "installed"
    path = library / name / "SKILL.md"
    assert skill_install_status(library, name, "draft") == "already_installed"
    path.write_bytes(b"other")
    assert skill_install_status(library, name, "draft") == "conflict"
    assert path.read_bytes() == b"other"
    path.rename(path.parent / "notes.md")
    assert skill_install_status(library, name, "draft") == "conflict"
    path.parent.rename(library / "renamed")
    assert skill_install_status(library, name, "draft") == "available"


def test_skill_install_keeps_concurrent_file_and_removes_staging(tmp_path, monkeypatch):
    def publish(_source, target):
        target.write_bytes(b"local")
        raise FileExistsError

    monkeypatch.setattr(os, "link", publish)
    assert install_skill_document(tmp_path, "csv-check", "generated") == "conflict"
    assert (tmp_path / "csv-check" / "SKILL.md").read_bytes() == b"local"
    assert list(tmp_path.iterdir()) == [tmp_path / "csv-check"]


def test_skill_install_rejects_linked_destination(tmp_path):
    library = tmp_path / "skills"
    library.mkdir()
    outside = tmp_path / "other"
    outside.mkdir()
    # Hard links work on Windows even when the test account cannot create symlinks.
    existing = outside / "SKILL.md"
    existing.write_bytes(b"existing")
    (library / "csv-check").mkdir()
    os.link(existing, library / "csv-check" / "SKILL.md")
    assert install_skill_document(library, "csv-check", "existing") == "conflict"
    assert existing.read_bytes() == b"existing"
    if os.name != "nt":
        (library / "alias").symlink_to(outside, target_is_directory=True)
        assert install_skill_document(library / "alias", "new", "example") == "unavailable"
        assert not (outside / "new").exists()


@pytest.mark.parametrize(
    ("host", "env_name", "relative"),
    (
        ("codex", "JIUWEN_CODEX_HOME", Path("skills/jiuwen-memory/SKILL.md")),
        ("dsh", "JIUWEN_DSH_HOME", Path("skills/jiuwen-memory/SKILL.md")),
        ("hermes", "JIUWEN_HERMES_HOME", Path("skills/jiuwen-memory/SKILL.md")),
    ),
)
def test_host_skill_is_installed_and_removed(
    tmp_path, monkeypatch, host, env_name, relative
):
    home = tmp_path / host
    home.mkdir()
    if host == "dsh":
        (home / "profiles" / "web").mkdir(parents=True)
    monkeypatch.setenv(env_name, str(home))
    install = _install(f"{host}-1", host)
    writer = MemorySkillWriter()

    entries = writer.merge(install)

    skill = home / relative
    assert skill.is_file()
    content = skill.read_text(encoding="utf-8")
    assert "name: jiuwen-memory" in content
    assert "每轮开始时" in content
    assert "用户偏好" in content
    assert "可重复使用经验" in content
    assert "项目知识" in content
    assert writer.verify(install)
    assert entries[0].layer == "skill"
    assert writer.rollback(install, entries) == []
    assert not skill.exists()


def test_hermes_profile_skill_stays_in_its_profile(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(home))
    install = _install("hermes-1", "hermes", profile="work")

    entries = MemorySkillWriter().merge(install)

    assert entries[0].path == (
        home / "profiles" / "work" / "skills" / "jiuwen-memory" / "SKILL.md"
    )
    assert not (home / "skills" / "jiuwen-memory" / "SKILL.md").exists()


def test_workbuddy_skill_is_installed_in_the_selected_user_directory(
    tmp_path, monkeypatch
):
    community = tmp_path / "workbuddy"
    enterprise = tmp_path / "codebuddy"
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(community))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(enterprise))
    community.mkdir()
    enterprise.mkdir()

    entries = MemorySkillWriter().merge(
        _install("workbuddy-1", "workbuddy", edition="community")
    )

    assert [entry.path for entry in entries] == [
        community / "skills" / "jiuwen-memory" / "SKILL.md"
    ]
    assert entries[0].path.is_file()
    assert not (enterprise / "skills").exists()


def test_shared_skill_is_kept_until_the_last_install_is_removed(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    home.mkdir()
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(home))
    first = _install("codex-1", "codex")
    second = _install("codex-2", "codex")
    writer = MemorySkillWriter()

    first_entries = writer.merge(first)
    second_entries = writer.merge(second)
    assert writer.rollback(first, first_entries) == []
    assert writer.verify(second)
    assert not writer.verify(first)

    assert writer.rollback(second, second_entries) == []
    assert not first_entries[0].path.exists()
    assert not (home / "skills" / "jiuwen-memory").exists()
    assert not (home / "skills").exists()
    assert home.exists()


@pytest.mark.parametrize(
    ("owner_state", "keep"),
    [
        ("connected", True), ("installing", True), ("cleanup", True), ("unreadable", True),
        ("foreign", True), ("legacy_unknown", True), ("legacy_disconnected", False),
        ("removed", False), ("paused", False),
    ],
)
def test_skill_release_checks_other_installations(tmp_path, monkeypatch, owner_state, keep):
    home = (tmp_path / "memory").resolve()
    other_home = (tmp_path / "different").resolve() if owner_state == "foreign" else home
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    first = _install("codex-1111111111111111", "codex", memory_home=str(other_home))
    second = _install("codex-2222222222222222", "codex", memory_home=str(home))
    record = other_home / "installs" / first.install_id / "install.json"
    record.parent.mkdir(parents=True)
    home.mkdir(exist_ok=True)
    data = {"install_id": first.install_id, "host": "codex", "state": "connected"}
    record.write_text(json.dumps(data), encoding="utf-8")
    writer = MemorySkillWriter()
    skill = writer.merge(first)[0].path
    marker = skill.with_name(".jiuwen-memory.json")
    if owner_state.startswith("legacy"):
        manifest = json.loads(marker.read_bytes())
        manifest.pop("owner_homes", None)
        marker.write_text(json.dumps(manifest), encoding="utf-8")
    entries = writer.merge(second)
    if owner_state in {"removed", "legacy_unknown"}:
        record.unlink()
        record.parent.rmdir()
    elif owner_state == "unreadable":
        record.write_text("invalid json", encoding="utf-8")
    elif owner_state != "foreign":
        state = owner_state if owner_state in {"connected", "installing"} else "disconnected"
        pending = owner_state if owner_state in {"paused", "cleanup"} else ""
        data.update(state=state, swarm_pending=pending)
        record.write_text(json.dumps(data), encoding="utf-8")
    assert not writer.rollback(second, entries)
    assert skill.exists() == marker.exists() == skill.parent.exists() == keep
    if keep:
        assert writer.verify(first)
        assert json.loads(marker.read_bytes()).get("install_ids") == [first.install_id]


@pytest.mark.parametrize("changed", [False, True])
def test_legacy_missing_body_checks_original_digest(tmp_path, monkeypatch, changed):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    owner = _install("codex-1111111111111111", "codex")
    writer = MemorySkillWriter()
    entries = writer.merge(owner)
    body = entries[0].path
    marker = body.with_name(".jiuwen-memory.json")
    body.unlink()
    if changed:
        manifest = json.loads(marker.read_bytes())
        manifest["content_digest"] = "0" * 64
        marker.write_text(json.dumps(manifest), encoding="utf-8")
    assert writer.rollback(owner, entries) == (entries if changed else [])
    assert marker.exists() == changed


@pytest.mark.parametrize("bad_owner", [123, {"invalid": True}, None])
def test_skill_rollback_preserves_invalid_owners(tmp_path, monkeypatch, bad_owner):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    owner = _install("codex-1111111111111111", "codex")
    writer = MemorySkillWriter()
    entries = writer.merge(owner)
    body = entries[0].path
    marker = body.with_name(".jiuwen-memory.json")
    data = json.loads(marker.read_bytes())
    data.get("install_ids").append(bad_owner)
    marker.write_text(json.dumps(data), encoding="utf-8")
    before = body.read_bytes(), marker.read_bytes()
    assert writer.rollback(owner, entries) == entries
    assert (body.read_bytes(), marker.read_bytes()) == before


@pytest.mark.parametrize("missing", [True, False])
def test_skill_rollback_distinguishes_missing_and_unreadable_marker(tmp_path, monkeypatch, missing):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    owner = _install("codex-1111111111111111", "codex")
    writer = MemorySkillWriter()
    entries = writer.merge(owner)
    body = entries[0].path
    marker = body.with_name(".jiuwen-memory.json")
    original = Path.unlink

    def remove_body(path, **kwargs):
        original(path, **kwargs)
        if path == body and missing:
            original(marker)

    read = Path.read_text

    def read_marker(path, **kwargs):
        if path == marker and not body.exists() and not missing:
            raise PermissionError("marker unreadable")
        return read(path, **kwargs)

    monkeypatch.setattr(Path, "unlink", remove_body)
    monkeypatch.setattr(Path, "read_text", read_marker)
    assert writer.rollback(owner, entries) == ([] if missing else entries)
    assert marker.exists() == body.parent.exists() == (not missing)


def test_skill_release_keeps_unrelated_files(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    writer = MemorySkillWriter()
    owner = _install("codex-1111111111111111", "codex")
    entries = writer.merge(owner)
    skill = entries[0].path
    notes = skill.with_name("notes.md")
    notes.write_text("keep", encoding="utf-8")
    assert not writer.rollback(owner, entries)
    assert not skill.exists() and not skill.with_name(".jiuwen-memory.json").exists()
    assert notes.read_text(encoding="utf-8") == "keep"


def test_shared_skill_keeps_a_preexisting_parent_directory(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    skills = home / "skills"
    skills.mkdir(parents=True)
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(home))
    writer = MemorySkillWriter()
    first = _install("codex-1", "codex")
    second = _install("codex-2", "codex")

    first_entries = writer.merge(first)
    second_entries = writer.merge(second)
    writer.rollback(first, first_entries)
    writer.rollback(second, second_entries)

    assert not (skills / "jiuwen-memory").exists()
    assert skills.exists()


def test_user_modified_skill_is_not_overwritten_or_deleted(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(home))
    install = _install("codex-1", "codex")
    writer = MemorySkillWriter()
    entries = writer.merge(install)
    path = entries[0].path
    path.write_text(path.read_text(encoding="utf-8") + "\nuser change\n", encoding="utf-8")

    assert not writer.verify(install)
    with pytest.raises(ValueError, match="not managed"):
        writer.merge(install)
    assert writer.rollback(install, entries) == entries
    assert "user change" in path.read_text(encoding="utf-8")


def test_hermes_modified_skill_requires_confirmed_replacement(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(home))
    install = _install("hermes-0123456789abcdef", "hermes", profile="work")
    writer = MemorySkillWriter()
    skill = writer.merge(install)[0].path
    skill.write_bytes(skill.read_bytes() + b"\ncurator note\n")
    conflicts = writer.replacement_conflicts(install)

    assert [item.layer for item in conflicts] == ["skill"]
    with pytest.raises(ValueError, match="not managed"):
        writer.merge(install)
    writer.merge(replace(install, replacements=conflicts))
    assert writer.verify(install)
    assert "curator note" not in skill.read_text(encoding="utf-8")


@pytest.mark.parametrize("manifest_change", ["missing", "invalid"])
def test_confirmed_replacement_takes_over_an_unmanaged_skill(
    tmp_path, monkeypatch, manifest_change
):
    home = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(home))
    install = _install("hermes-0123456789abcdef", "hermes")
    writer = MemorySkillWriter()
    skill = writer.merge(install)[0].path
    skill.write_bytes(skill.read_bytes() + b"\ncurator note\n")
    manifest = skill.with_name(".jiuwen-memory.json")
    if manifest_change == "missing":
        manifest.unlink()
    else:
        manifest.write_text('{"schema_version": 2, "install_ids": []}', encoding="utf-8")
    conflicts = writer.replacement_conflicts(install)
    with pytest.raises(ValueError, match="not managed"):
        writer.merge(install)
    writer.merge(replace(install, replacements=conflicts))
    assert writer.verify(install)


def test_existing_unmanaged_skill_is_never_overwritten(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(home))
    path = home / "skills" / "jiuwen-memory" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("user-owned skill\n", encoding="utf-8")

    with pytest.raises(ValueError, match="not managed"):
        MemorySkillWriter().merge(_install("codex-1", "codex"))
    assert path.read_text(encoding="utf-8") == "user-owned skill\n"


def test_workbuddy_editions_install_independent_skills(
    tmp_path, monkeypatch
):
    community = tmp_path / "workbuddy"
    enterprise = tmp_path / "codebuddy"
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(community))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(enterprise))
    community.mkdir()
    enterprise.mkdir()
    writer = MemorySkillWriter()
    community_entries = writer.merge(
        _install("workbuddy-community", "workbuddy", edition="community")
    )
    enterprise_entries = writer.merge(
        _install("workbuddy-enterprise", "workbuddy", edition="enterprise")
    )

    assert community_entries[0].path == (
        community / "skills" / "jiuwen-memory" / "SKILL.md"
    )
    assert enterprise_entries[0].path == (
        enterprise / "skills" / "jiuwen-memory" / "SKILL.md"
    )
    assert writer.rollback(
        _install("workbuddy-community", "workbuddy", edition="community"),
        community_entries,
    ) == []
    assert not community_entries[0].path.exists()
    assert enterprise_entries[0].path.exists()


def test_workbuddy_reconnect_is_limited_to_its_edition(
    tmp_path, monkeypatch
):
    community = tmp_path / "workbuddy"
    enterprise = tmp_path / "codebuddy"
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(community))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(enterprise))
    community.mkdir()
    enterprise.mkdir()
    install = _install("workbuddy-1", "workbuddy", edition="community")
    writer = MemorySkillWriter()
    writer.merge(install)
    first = community / "skills" / "jiuwen-memory" / "SKILL.md"
    before = first.read_text(encoding="utf-8")
    second = enterprise / "skills" / "jiuwen-memory" / "SKILL.md"
    second.parent.mkdir(parents=True)
    second.write_text("user-owned skill\n", encoding="utf-8")

    entries = writer.merge(install)

    assert [entry.path for entry in entries] == [first]
    assert first.read_text(encoding="utf-8") == before
    assert second.read_text(encoding="utf-8") == "user-owned skill\n"


def test_workbuddy_skill_only_targets_the_existing_user_directory(tmp_path, monkeypatch):
    community = tmp_path / "workbuddy"
    enterprise = tmp_path / "codebuddy"
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(community))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(enterprise))
    community.mkdir()

    entries = MemorySkillWriter().merge(_install("workbuddy-1", "workbuddy"))

    assert [entry.path for entry in entries] == [
        community / "skills" / "jiuwen-memory" / "SKILL.md"
    ]
    assert not enterprise.exists()


def test_skill_content_and_digest_use_the_same_bytes(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    home.mkdir()
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(home))
    install = _install("codex-1", "codex")

    entries = MemorySkillWriter().merge(install)

    source_bytes = _source_path().read_bytes()
    assert entries[0].path.read_bytes() == source_bytes
    assert entries[0].value["digest"] == _digest(source_bytes)
    assert MemorySkillWriter().verify(install)


def test_byte_snapshot_restores_exact_newlines(tmp_path):
    path = tmp_path / "SKILL.md"
    before = b"name: skill\r\nline\r\n"
    after = b"name: skill\nline\n"
    path.write_bytes(after)

    assert restore_snapshots([FileSnapshot(path, before, after)]) == ()
    assert path.read_bytes() == before
