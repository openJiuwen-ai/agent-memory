# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Install the shared Jiuwen Memory skill into supported agent harnesses."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from jiuwen_memory_entry.local.hosts import EntryRef, HostInstall
from jiuwen_memory_entry.local.locks import file_lock

SKILL_NAME = "jiuwen-memory"
MANIFEST_NAME = ".jiuwen-memory.json"


def _source_path() -> Path:
    return (
        Path(__file__).resolve().parents[3]
        / "jiuwen_memory_adapter"
        / "continuity"
        / "skills"
        / SKILL_NAME
        / "SKILL.md"
    )


def _skill_paths(install: HostInstall) -> list[Path]:
    if install.host == "codex":
        from jiuwen_memory_entry.local.hosts.codex import codex_home

        return [codex_home() / "skills" / SKILL_NAME / "SKILL.md"]
    if install.host == "dsh":
        from jiuwen_memory_entry.local.hosts.dsh import dsh_home

        return [dsh_home() / "skills" / SKILL_NAME / "SKILL.md"]
    if install.host == "hermes":
        from jiuwen_memory_entry.local.hosts.hermes import (
            _is_root_profile,
            hermes_home,
        )

        base = hermes_home()
        if _is_root_profile(install.profile):
            return [base / "skills" / SKILL_NAME / "SKILL.md"]
        return [
            base / "profiles" / install.profile / "skills" / SKILL_NAME / "SKILL.md"
        ]
    if install.host == "workbuddy":
        from jiuwen_memory_entry.local.hosts.workbuddy import workbuddy_homes

        return [
            home / "skills" / SKILL_NAME / "SKILL.md"
            for _edition, home in workbuddy_homes()
        ]
    raise ValueError(f"{install.host} has no supported skill directory")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def _manifest_path(skill_path: Path) -> Path:
    return skill_path.with_name(MANIFEST_NAME)


def _lock_path(skill_path: Path) -> Path:
    return skill_path.parent.parent / f".{SKILL_NAME}.lock"


def _read_manifest(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_manifest(path: Path, digest: str, install_ids: list[str]) -> None:
    _atomic_text(
        path,
        json.dumps(
            {
                "schema_version": 1,
                "install_ids": sorted(set(install_ids)),
                "content_digest": digest,
            },
            indent=2,
        )
        + "\n",
    )


class MemorySkillWriter:
    """Copy one shared Agent Skill and track which installs own it."""

    @staticmethod
    def merge(install: HostInstall) -> list[EntryRef]:
        source = _source_path()
        if not source.is_file():
            raise ValueError(f"Jiuwen Memory skill source not found: {source}")
        source_text = source.read_text(encoding="utf-8")
        source_digest = _digest(source_text)
        written: list[EntryRef] = []
        try:
            for skill in _skill_paths(install):
                written.extend(
                    MemorySkillWriter._merge_one(
                        install, skill, source_text, source_digest
                    )
                )
        except BaseException:
            MemorySkillWriter.rollback(install, written)
            raise
        return written

    @staticmethod
    def _merge_one(
        install: HostInstall, skill: Path, source_text: str, source_digest: str
    ) -> list[EntryRef]:
        manifest_path = _manifest_path(skill)
        created = not skill.exists()
        skill.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(
            _lock_path(skill),
            timeout=10.0,
            conflict_message="another process is modifying the Jiuwen Memory skill",
        ):
            manifest = _read_manifest(manifest_path)
            if skill.exists():
                current = skill.read_text(encoding="utf-8")
                if not manifest or _digest(current) != manifest.get("content_digest"):
                    raise ValueError(
                        f"{skill}: existing skill is not managed by Jiuwen Memory"
                    )
            install_ids = [
                str(item) for item in manifest.get("install_ids", []) if str(item)
            ]
            if install.install_id not in install_ids:
                install_ids.append(install.install_id)
            _atomic_text(skill, source_text)
            _write_manifest(manifest_path, source_digest, install_ids)
        return [
            EntryRef(
                path=skill,
                section=f"skills.{SKILL_NAME}",
                value={"install_id": install.install_id, "digest": source_digest},
                raw=source_digest,
                layer="skill",
                created_file=created,
            )
        ]

    @staticmethod
    def verify(install: HostInstall) -> bool:
        for skill in _skill_paths(install):
            try:
                manifest = _read_manifest(_manifest_path(skill))
                current = skill.read_text(encoding="utf-8")
            except (OSError, ValueError):
                return False
            if (
                install.install_id not in manifest.get("install_ids", [])
                or _digest(current) != manifest.get("content_digest")
            ):
                return False
        return True

    @staticmethod
    def rollback(install: HostInstall, entries: list[EntryRef]) -> list[EntryRef]:
        kept: list[EntryRef] = []
        for entry in entries:
            skill = entry.path
            manifest_path = _manifest_path(skill)
            if not skill.parent.parent.exists():
                kept.append(entry)
                continue
            with file_lock(
                _lock_path(skill),
                timeout=10.0,
                conflict_message="another process is modifying the Jiuwen Memory skill",
            ):
                manifest = _read_manifest(manifest_path)
                install_ids = [
                    str(item) for item in manifest.get("install_ids", []) if str(item)
                ]
                if install.install_id not in install_ids:
                    kept.append(entry)
                    continue
                try:
                    current = skill.read_text(encoding="utf-8")
                except OSError:
                    kept.append(entry)
                    continue
                if _digest(current) != manifest.get("content_digest"):
                    kept.append(entry)
                    continue
                install_ids.remove(install.install_id)
                if install_ids:
                    _write_manifest(
                        manifest_path, str(manifest["content_digest"]), install_ids
                    )
                    continue
                skill.unlink(missing_ok=True)
                manifest_path.unlink(missing_ok=True)
                try:
                    skill.parent.rmdir()
                except OSError:
                    pass
        return kept
