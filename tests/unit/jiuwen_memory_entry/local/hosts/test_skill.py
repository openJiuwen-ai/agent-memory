"""The shared Jiuwen Memory skill installs, verifies and rolls back per host."""

from __future__ import annotations

from pathlib import Path

import pytest

from jiuwen_memory_entry.local.hosts import HostInstall
from jiuwen_memory_entry.local.hosts.skill import MemorySkillWriter, _digest, _source_path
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


def test_hermes_modified_skill_is_preserved_for_explicit_reconnect(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(home))
    install = _install("hermes-0123456789abcdef", "hermes", profile="work")
    writer = MemorySkillWriter()
    skill = writer.merge(install)[0].path
    skill.write_bytes(skill.read_bytes() + b"\ncurator note\n")
    manifest = skill.with_name(".jiuwen-memory.json")
    skill_before, manifest_before = skill.read_bytes(), manifest.read_bytes()

    result = writer.merge_result(install, preserve_modified=True)

    assert result.entries == []
    assert result.preserved_modified
    assert skill.read_bytes() == skill_before
    assert manifest.read_bytes() == manifest_before
    assert not (home / "skills" / "jiuwen-memory" / "SKILL.md").exists()
    with pytest.raises(ValueError, match="not managed"):
        writer.merge(install)


@pytest.mark.parametrize("manifest_change", ["missing", "invalid"])
def test_hermes_reconnect_does_not_preserve_without_a_valid_manifest(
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
    skill_before = skill.read_bytes()

    with pytest.raises(ValueError, match="not managed"):
        writer.merge_result(install, preserve_modified=True)
    assert skill.read_bytes() == skill_before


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
