"""The shared Jiuwen Memory skill installs, verifies and rolls back per host."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from jiuwen_memory_entry.local.hosts import HostInstall, SkillConfigConflict
from jiuwen_memory_entry.local.hosts.skill import (
    MemorySkillWriter,
    _digest,
    _source_path,
    repair_hermes_skill,
)
from jiuwen_memory_entry.local.hosts.transaction import FileSnapshot, restore_snapshots

pytestmark = pytest.mark.unit


def _install(install_id: str, host: str, **kwargs) -> HostInstall:
    return HostInstall(install_id, host, install_id, "default", **kwargs)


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


@pytest.mark.parametrize("profile", ["", "work", "team ops", "研发组 (A)"])
def test_hermes_repair_preserves_notes_and_allows_reconnect(tmp_path, monkeypatch, profile):
    from jiuwen_memory_entry.local import cli

    root = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(root))
    install = _install("hermes-1234567890abcdef", "hermes", profile=profile)
    writer = MemorySkillWriter()
    skill = writer.merge(install)[0].path
    manifest = skill.with_name(".jiuwen-memory.json")
    original = manifest.read_bytes()
    changed = skill.read_bytes() + b"\r\n<!-- curator note -->\r\n"
    skill.write_bytes(changed)
    with pytest.raises(SkillConfigConflict):
        writer.merge(install)
    args = ["repair-skill", "hermes", "--profile", profile]
    assert cli.main(args) == 0
    assert skill.read_bytes() == changed and manifest.read_bytes() == original
    assert not list(root.glob("*.bak"))
    assert cli.main([*args, "--apply"]) == 0
    (backup,) = root.glob("*.bak")
    assert backup.read_bytes() == changed
    assert skill.read_bytes() == _source_path().read_bytes()
    assert writer.verify(install)
    assert json.loads(manifest.read_text(encoding="utf-8"))["install_ids"] == [install.install_id]
    assert cli.main([*args, "--apply"]) == 0
    assert list(root.glob("*.bak")) == [backup]
    entries = writer.merge(install)
    assert writer.rollback(install, entries) == []
    assert backup.read_bytes() == changed


@pytest.mark.parametrize("relative", ["hermes", "."])
@pytest.mark.parametrize("relative_install", [False, True])
def test_repair_accepts_equivalent_home_paths(tmp_path, monkeypatch, relative_install, relative):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / relative
    absolute = str(root)
    monkeypatch.setenv("JIUWEN_HERMES_HOME", relative if relative_install else absolute)
    install = _install("hermes-1234567890abcdef", "hermes")
    skill = MemorySkillWriter.merge(install)[0].path
    skill.write_bytes(b"curator notes")

    monkeypatch.setenv("JIUWEN_HERMES_HOME", absolute if relative_install else relative)
    assert repair_hermes_skill("").modified
    assert skill.read_bytes() == b"curator notes"
    assert not list(root.glob("*.bak"))
    repaired = repair_hermes_skill("", apply=True)
    assert repaired.backup.read_bytes() == b"curator notes"
    assert MemorySkillWriter.verify(install)


@pytest.mark.parametrize("profile", [".", "..", "../other", "a/b", "a\\b", "C:other", "x\0y"])
def test_install_and_repair_require_one_profile_name(tmp_path, monkeypatch, profile):
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path / "hermes"))
    install = _install("hermes-1234567890abcdef", "hermes", profile=profile)
    with pytest.raises(SkillConfigConflict, match="profile"):
        MemorySkillWriter.merge(install)
    with pytest.raises(SkillConfigConflict, match="profile"):
        repair_hermes_skill(profile, apply=True)


def test_repair_rejects_missing_invalid_and_shared_receipts(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(home))
    path = MemorySkillWriter.merge(_install("hermes-1234567890abcdef", "hermes"))[0].path
    receipt = path.with_name(".jiuwen-memory.json")
    manifest = json.loads(receipt.read_text(encoding="utf-8"))
    path.write_bytes(b"user content")
    receipt.unlink()
    with pytest.raises(SkillConfigConflict):
        repair_hermes_skill("", apply=True)
    for invalid in ({}, {**manifest, "install_ids": ["one", "two"]},
                    {**manifest, "content_digest": "invalid"}):
        receipt.write_text(json.dumps(invalid), encoding="utf-8")
        with pytest.raises(SkillConfigConflict):
            repair_hermes_skill("", apply=True)
    assert path.read_bytes() == b"user content"
    assert not list(home.glob("*.bak"))


def test_repair_requires_successful_backup(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import skill

    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path / "hermes"))
    path = MemorySkillWriter.merge(_install("hermes-1234567890abcdef", "hermes"))[0].path
    path.write_bytes(b"edited")
    receipt = path.with_name(".jiuwen-memory.json")
    original = receipt.read_bytes()

    def fail(_fd):
        raise OSError("disk full")

    monkeypatch.setattr(skill.os, "fsync", fail)
    with pytest.raises(OSError, match="disk full"):
        repair_hermes_skill("", apply=True)
    assert path.read_bytes() == b"edited" and receipt.read_bytes() == original
    assert not list((tmp_path / "hermes").glob("*.bak"))


def test_repair_keeps_a_new_edit_made_during_backup(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import skill

    root = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(root))
    path = MemorySkillWriter.merge(_install("hermes-1234567890abcdef", "hermes"))[0].path
    path.write_bytes(b"original edit")
    monkeypatch.setattr(skill.os, "fsync", lambda fd: path.write_bytes(b"new edit"))
    with pytest.raises(SkillConfigConflict, match="changed during repair"):
        repair_hermes_skill("", apply=True)
    assert path.read_bytes() == b"new edit"
    (backup,) = root.glob("*.bak")
    assert backup.read_bytes() == b"original edit"


def test_repair_restores_local_bytes_if_manifest_write_fails(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.hosts import skill

    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path / "hermes"))
    path = MemorySkillWriter.merge(_install("hermes-1234567890abcdef", "hermes"))[0].path
    path.write_bytes(b"edited")

    receipt = path.with_name(".jiuwen-memory.json")
    data = json.loads(receipt.read_bytes())
    data["content_digest"] = "0" * 64  # Previously installed package version.
    receipt.write_text(json.dumps(data), encoding="utf-8")

    def fail(*_):
        raise OSError("disk full")

    monkeypatch.setattr(skill, "atomic_host_text", fail)
    with pytest.raises(SkillConfigConflict, match="backup"):
        repair_hermes_skill("", apply=True)
    assert path.read_bytes() == b"edited"


@pytest.mark.parametrize("flag", ["--a", "--ap", "--app", "--appl"])
def test_abbreviated_apply_never_changes_a_skill(tmp_path, monkeypatch, flag):
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(tmp_path / "hermes"))
    path = MemorySkillWriter.merge(_install("hermes-1234567890abcdef", "hermes"))[0].path
    path.write_bytes(b"local edit")
    result = subprocess.run(
        [sys.executable, "-m", "jiuwen_memory_entry.local.cli", "repair-skill", "hermes", flag],
        capture_output=True, check=False, timeout=30,
    )
    assert result.returncode == 2, result.stderr
    assert flag.encode() in result.stderr
    assert path.read_bytes() == b"local edit"


@pytest.mark.parametrize("patch", [
    {"schema_version": True}, {"schema_version": 1.0}, {"schema_version": 2},
    {"install_ids": []}, {"install_ids": [1]}, {"install_ids": ["codex-1"]},
    {"created_dirs": None}, {"created_dirs": [123]}, {"created_dirs": ["unrelated"]},
    {"created_dirs": [""]}, {"created_dirs": ["bad\0path"]},
])
def test_invalid_receipt_does_not_authorize_write(tmp_path, monkeypatch, patch):
    root = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(root))
    path = MemorySkillWriter.merge(_install("hermes-1234567890abcdef", "hermes"))[0].path
    receipt = path.with_name(".jiuwen-memory.json")
    manifest = json.loads(receipt.read_bytes())
    receipt.write_text(json.dumps({**manifest, **patch}), encoding="utf-8")
    path.write_bytes(b"mine")
    with pytest.raises(SkillConfigConflict):
        repair_hermes_skill("", apply=True)
    assert path.read_bytes() == b"mine" and not list(root.glob("*.bak"))


def test_repeated_repair_preserves_every_byte_and_backup(tmp_path, monkeypatch):
    import random

    root = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(root))
    install = _install("hermes-1234567890abcdef", "hermes")
    path = MemorySkillWriter.merge(install)[0].path
    receipt = path.with_name(".jiuwen-memory.json")
    manifest = json.loads(receipt.read_bytes())
    receipt.write_bytes(json.dumps(manifest, indent=4).encode())
    original = receipt.read_bytes()
    rng = random.Random(893)
    samples = [b"", b"\r\n", bytes(range(256)), *[rng.randbytes(n) for n in (1, 257, 4096)]]
    for edited in samples:
        path.write_bytes(edited)
        assert repair_hermes_skill("").modified
        assert path.read_bytes() == edited
        with pytest.raises(SkillConfigConflict):
            repair_hermes_skill("", apply="false")
        repaired = repair_hermes_skill("", apply=True)
        assert repaired.backup.read_bytes() == edited
        assert MemorySkillWriter.verify(install)
        assert not repair_hermes_skill("", apply=True).modified
        assert receipt.read_bytes() == original
    assert sorted(p.read_bytes() for p in root.glob("*.bak")) == sorted(samples)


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
