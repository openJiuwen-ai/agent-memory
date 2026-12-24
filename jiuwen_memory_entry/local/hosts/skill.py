# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Install the shared Jiuwen Memory skill into supported agent harnesses."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from jiuwen_memory_entry.local.hosts import (
    EntryRef,
    HostInstall,
    ReplacementItem,
    SkillConfigConflict,
    atomic_host_bytes,
    atomic_host_text,
)
from jiuwen_memory_entry.local.hosts.transaction import (
    FileSnapshot,
    create_directories,
    read_bytes,
    read_text,
    remove_empty_directories,
    restore_snapshots,
)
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
        from jiuwen_memory_entry.local.hosts.dsh import _profile_dirs, dsh_home

        if not _profile_dirs(install.profile):
            raise ValueError("no DSH profiles found for the Jiuwen Memory skill")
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
        from jiuwen_memory_entry.local.hosts.workbuddy import workbuddy_instance

        instance = workbuddy_instance(
            edition=install.edition,
            scope=install.scope,
            project_root=install.project_root,
        )
        home = Path(instance["config_root"])
        return [home / "skills" / SKILL_NAME / "SKILL.md"]
    raise ValueError(f"{install.host} has no supported skill directory")


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _manifest_path(skill_path: Path) -> Path:
    return skill_path.with_name(MANIFEST_NAME)


def _lock_path(skill_path: Path) -> Path:
    """Keep the lock outside directories that rollback may remove."""
    return skill_path.parents[3] / f".{skill_path.parents[2].name}.{SKILL_NAME}.lock"


def _read_manifest(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _valid_install_id(install_id: object) -> bool:
    return isinstance(install_id, str) and bool(
        re.fullmatch(r"[a-z][a-z0-9_-]*-[0-9a-f]{16}", install_id)
    )


def _valid_manifest(manifest: dict) -> bool:
    schema_version = manifest.get("schema_version")
    if type(schema_version) is not int or schema_version != 1:
        return False
    digest = manifest.get("content_digest")
    if not isinstance(digest, str) or len(digest) != 64:
        return False
    if any(char not in "0123456789abcdef" for char in digest):
        return False
    install_ids = manifest.get("install_ids")
    if not isinstance(install_ids, list) or not install_ids:
        return False
    created_dirs = manifest.get("created_dirs", [])
    return (
        all(_valid_install_id(install_id) for install_id in install_ids)
        and isinstance(created_dirs, list)
        and all(isinstance(path, str) for path in created_dirs)
    )


def _skill_conflict(
    install: HostInstall, skill: Path
) -> ReplacementItem | None:
    manifest_path = _manifest_path(skill)
    if skill.is_symlink() or manifest_path.is_symlink():
        raise SkillConfigConflict(
            f"{skill}: symbolically linked skill files cannot be replaced safely"
        )
    manifest_exists = manifest_path.exists()
    try:
        content = skill.read_bytes()
    except FileNotFoundError:
        content = None
    if content is None and not manifest_exists:
        return None
    manifest = _read_manifest(manifest_path)
    digest = _digest(content) if content is not None else ""
    accepted_owners = set(install.current_install_ids).union(
        install.preserve_skill_install_ids
    )
    valid_content = content is not None and _valid_manifest(manifest)
    if valid_content:
        owners = manifest.get("install_ids")
        same_digest = manifest.get("content_digest") == digest
        accepted = bool(owners) and set(owners) <= accepted_owners
        if same_digest and accepted:
            return None
    return ReplacementItem(
        layer="skill",
        path=str(skill),
        name=SKILL_NAME,
        value={
            "digest": digest,
            "manifest": manifest,
            "manifest_exists": manifest_exists,
        },
        action="replace",
    )


def _manifest_dirs(manifest: dict, skill: Path) -> tuple[Path, ...]:
    allowed = {skill.parent, *skill.parent.parents}
    found = []
    for raw in manifest.get("created_dirs", []):
        if not isinstance(raw, str):
            continue
        path = Path(raw)
        if path in allowed:
            found.append(path)
    return tuple(found)


def _manifest_text(
    digest: str, install_ids: list[str], created_dirs: tuple[Path, ...]
) -> str:
    return (
        json.dumps(
            {
                "schema_version": 1,
                "install_ids": sorted(set(install_ids)),
                "content_digest": digest,
                "created_dirs": list(dict.fromkeys(str(path) for path in created_dirs)),
            },
            indent=2,
        )
        + "\n"
    )


def _write_manifest(
    path: Path, digest: str, install_ids: list[str], created_dirs: tuple[Path, ...]
) -> str:
    text = _manifest_text(digest, install_ids, created_dirs)
    atomic_host_text(path, text)
    return text


class MemorySkillWriter:
    """Copy one shared Agent Skill and track which installs own it."""

    @staticmethod
    def replacement_conflicts(install: HostInstall) -> tuple[ReplacementItem, ...]:
        try:
            paths = _skill_paths(install)
        except ValueError:
            return ()
        conflicts = []
        for skill in paths:
            item = _skill_conflict(install, skill)
            if item is not None:
                conflicts.append(item)
        return tuple(conflicts)

    @staticmethod
    def merge(install: HostInstall) -> list[EntryRef]:
        source = _source_path()
        if not source.is_file():
            raise SkillConfigConflict(f"Jiuwen Memory skill source not found: {source}")
        source_bytes = source.read_bytes()
        source_digest = _digest(source_bytes)
        written: list[EntryRef] = []
        snapshots: list[FileSnapshot] = []
        try:
            for skill in _skill_paths(install):
                target_entries, target_snapshots = MemorySkillWriter._merge_one(
                    install,
                    skill,
                    source_bytes,
                    source_digest,
                )
                written.extend(target_entries)
                snapshots.extend(target_snapshots)
        except BaseException as exc:
            try:
                skipped = restore_snapshots(snapshots)
                if skipped:
                    exc.add_note(
                        "Jiuwen Memory skill files changed after merge; kept: "
                        + ", ".join(str(path) for path in skipped)
                    )
                remove_empty_directories(
                    tuple(path for entry in written for path in entry.created_dirs)
                )
            except BaseException as cleanup_error:
                exc.add_note(f"Jiuwen Memory skill merge cleanup failed: {cleanup_error!r}")
            raise
        return written

    @staticmethod
    def _merge_one(
        install: HostInstall,
        skill: Path,
        source_bytes: bytes,
        source_digest: str,
    ) -> tuple[list[EntryRef], list[FileSnapshot]]:
        manifest_path = _manifest_path(skill)
        created_dirs = create_directories(skill.parent)
        snapshots: list[FileSnapshot] = []
        try:
            with file_lock(
                _lock_path(skill),
                timeout=10.0,
                conflict_message="another process is modifying the Jiuwen Memory skill",
            ):
                approved = tuple(
                    item for item in install.replacements
                    if item.layer == "skill" and item.path == str(skill)
                )
                current = _skill_conflict(install, skill)
                replace_skill = bool(approved)
                if approved and approved != ((current,) if current is not None else ()):
                    raise SkillConfigConflict(
                        f"{skill}: the existing skill changed; review the replacement again"
                    )
                manifest = _read_manifest(manifest_path)
                skill_before = read_bytes(skill)
                if skill_before is not None and not replace_skill:
                    if not manifest or _digest(skill_before) != manifest.get("content_digest"):
                        raise SkillConfigConflict(
                            f"{skill}: existing skill is not managed by Jiuwen Memory"
                        )
                manifest_before = read_text(manifest_path)
                if replace_skill:
                    install_ids = [
                        str(item)
                        for item in manifest.get("install_ids", [])
                        if str(item) in install.preserve_skill_install_ids
                    ]
                else:
                    install_ids = [
                        str(item) for item in manifest.get("install_ids", []) if str(item)
                    ]
                retired = set(install.retired_install_ids())
                if retired:
                    install_ids = [
                        item for item in install_ids if item not in retired
                    ]
                if install.install_id not in install_ids:
                    install_ids.append(install.install_id)
                previous_dirs = _manifest_dirs(manifest, skill)
                manifest_dirs = tuple(dict.fromkeys((*previous_dirs, *created_dirs)))
                atomic_host_bytes(skill, source_bytes)
                snapshots.append(
                    FileSnapshot(
                        skill, skill_before, source_bytes, _lock_path(skill)
                    )
                )
                manifest_after = _write_manifest(
                    manifest_path, source_digest, install_ids, manifest_dirs
                )
                snapshots.append(
                    FileSnapshot(
                        manifest_path,
                        manifest_before,
                        manifest_after,
                        _lock_path(skill),
                    )
                )
        except BaseException as exc:
            try:
                skipped = restore_snapshots(snapshots)
                if skipped:
                    exc.add_note(
                        "Jiuwen Memory skill target changed after merge; kept: "
                        + ", ".join(str(path) for path in skipped)
                    )
                remove_empty_directories(created_dirs)
            except BaseException as cleanup_error:
                exc.add_note(f"Jiuwen Memory skill target cleanup failed: {cleanup_error!r}")
            raise
        return (
            [
                EntryRef(
                    path=skill,
                    section=f"skills.{SKILL_NAME}",
                    value={"install_id": install.install_id, "digest": source_digest},
                    raw=source_digest,
                    layer="skill",
                    created_file=skill_before is None,
                    created_dirs=created_dirs,
                    snapshots=tuple(snapshots),
                )
            ],
            snapshots,
        )

    @staticmethod
    def verify(install: HostInstall) -> bool:
        for skill in _skill_paths(install):
            try:
                manifest = _read_manifest(_manifest_path(skill))
                current = skill.read_bytes()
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
            if not skill.exists() and not manifest_path.exists():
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
                    current = skill.read_bytes()
                except OSError:
                    kept.append(entry)
                    continue
                if _digest(current) != manifest.get("content_digest"):
                    kept.append(entry)
                    continue
                install_ids.remove(install.install_id)
                if install_ids:
                    _write_manifest(
                        manifest_path,
                        str(manifest["content_digest"]),
                        install_ids,
                        _manifest_dirs(manifest, skill),
                    )
                    continue
                skill.unlink(missing_ok=True)
                manifest_path.unlink(missing_ok=True)
                remove_empty_directories(_manifest_dirs(manifest, skill))
        return kept
