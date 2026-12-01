"""The shared Jiuwen Memory skill installs, verifies and rolls back per host."""

from __future__ import annotations

from pathlib import Path

import pytest

from jiuwen_memory_entry.local.hosts import HostInstall
from jiuwen_memory_entry.local.hosts.skill import MemorySkillWriter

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
    monkeypatch.setenv(env_name, str(home))
    install = _install(f"{host}-1", host)
    writer = MemorySkillWriter()

    entries = writer.merge(install)

    skill = home / relative
    assert skill.is_file()
    content = skill.read_text(encoding="utf-8")
    assert "name: jiuwen-memory" in content
    assert "用户提出要开发、创建、实现、修复或规划一项具体工作" in content
    assert "即使用户没有明确提到记忆" in content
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


def test_workbuddy_skill_is_installed_in_both_user_directories(tmp_path, monkeypatch):
    community = tmp_path / "workbuddy"
    enterprise = tmp_path / "codebuddy"
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(community))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(enterprise))

    entries = MemorySkillWriter().merge(_install("workbuddy-1", "workbuddy"))

    assert {entry.path for entry in entries} == {
        community / "skills" / "jiuwen-memory" / "SKILL.md",
        enterprise / "skills" / "jiuwen-memory" / "SKILL.md",
    }
    assert all(entry.path.is_file() for entry in entries)


def test_shared_skill_is_kept_until_the_last_install_is_removed(tmp_path, monkeypatch):
    home = tmp_path / "codex"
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


def test_workbuddy_second_skill_failure_rolls_back_the_first(
    tmp_path, monkeypatch
):
    community = tmp_path / "workbuddy"
    enterprise = tmp_path / "codebuddy"
    monkeypatch.setenv("JIUWEN_WORKBUDDY_HOME", str(community))
    monkeypatch.setenv("JIUWEN_CODEBUDDY_HOME", str(enterprise))
    path = enterprise / "skills" / "jiuwen-memory" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("user-owned skill\n", encoding="utf-8")

    with pytest.raises(ValueError, match="not managed"):
        MemorySkillWriter().merge(_install("workbuddy-1", "workbuddy"))

    assert not (community / "skills" / "jiuwen-memory" / "SKILL.md").exists()
    assert path.read_text(encoding="utf-8") == "user-owned skill\n"
