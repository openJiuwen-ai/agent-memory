# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Install the shared Jiuwen Memory skill into supported agent harnesses."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from jiuwen_memory_entry.local.hosts import (
    EntryRef,
    HostInstall,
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

        # Discovery uses directory names, including spaces and punctuation. Both
        # installation and repair must address exactly one profile under this home.
        profile = install.profile
        if (not isinstance(profile, str) or re.search(r"[/\\:\x00]", profile)
                or profile.endswith((".", " "))):
            raise SkillConfigConflict("invalid Hermes profile")
        base = hermes_home()
        if not _is_root_profile(profile):
            base = base / "profiles" / profile
        return [base / "skills" / SKILL_NAME / "SKILL.md"]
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
    home = Path(os.path.abspath(skill_path.parents[2]))
    return home.parent / f".{home.name}.{SKILL_NAME}.lock"


def _read_manifest(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _manifest_dirs(manifest: dict) -> tuple[Path, ...]:
    return tuple(
        Path(path) for path in manifest.get("created_dirs", []) if isinstance(path, str)
    )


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


@dataclass(frozen=True)
class SkillRepair:
    path: Path
    modified: bool
    backup: Path | None = None


def repair_hermes_skill(profile: str, *, apply: bool = False) -> SkillRepair:
    """Inspect a changed, managed Hermes skill. Only explicit repair may replace it."""
    from jiuwen_memory_entry.local.hosts.hermes import hermes_home

    if not isinstance(apply, bool):
        raise SkillConfigConflict("apply must be a boolean")
    install = HostInstall("", "hermes", "", "", profile=profile)
    (skill,) = _skill_paths(install)
    home = hermes_home()
    root = home.resolve()
    manifest_path = _manifest_path(skill)
    if not apply:
        current, manifest = _check_repair_target(skill, home, root)
        return SkillRepair(skill, _digest(current) != manifest["content_digest"])

    if not skill.is_file():
        raise SkillConfigConflict("expected a managed Hermes skill and its original manifest")
    with file_lock(
        _lock_path(skill), timeout=10.0,
        conflict_message="another process is modifying the Jiuwen Memory skill",
    ):
        current, manifest = _check_repair_target(skill, home, root)
        if _digest(current) == manifest["content_digest"]:
            return SkillRepair(skill, False)
        source = _source_path().read_bytes()
        digest = _digest(source)
        # Outside the skills tree so Hermes cannot discover a second copy. An exclusive,
        # private file also keeps repeated repairs from replacing an earlier backup.
        saved = tempfile.NamedTemporaryFile(
            dir=root, prefix="jiuwen-memory-", suffix=".md.bak", delete=False,
        )
        backup = Path(saved.name)
        try:
            with saved:
                saved.write(current)
                saved.flush()
                os.fsync(saved.fileno())
        except OSError:
            backup.unlink(missing_ok=True)
            raise
        try:
            unchanged = _check_repair_target(skill, home, root) == (current, manifest)
        except (OSError, SkillConfigConflict) as exc:
            raise SkillConfigConflict(f"cannot recheck skill; backup: {backup}") from exc
        if not unchanged:
            raise SkillConfigConflict(f"skill changed during repair; backup: {backup}")
        try:
            atomic_host_bytes(skill, source)
            if digest != manifest["content_digest"]:
                manifest["content_digest"] = digest
                atomic_host_text(manifest_path, json.dumps(manifest, indent=2) + "\n")
        except OSError as exc:
            try:
                if read_bytes(skill) == source:
                    atomic_host_bytes(skill, current)
            except OSError as rollback:
                raise SkillConfigConflict(f"skill rollback failed; backup: {backup}") from rollback
            raise SkillConfigConflict(f"skill repair failed; backup: {backup}") from exc
    return SkillRepair(skill, True, backup)


def _check_repair_target(skill: Path, home: Path, root: Path) -> tuple[bytes, dict]:
    manifest_path = _manifest_path(skill)
    for path in (skill, manifest_path):
        if not path.is_file() or path.resolve() != root / path.relative_to(home):
            raise SkillConfigConflict("expected a managed Hermes skill and its original manifest")
    manifest = _read_manifest(manifest_path)
    invalid = "cannot repair an unmanaged or shared Hermes skill"
    version = manifest.get("schema_version")
    # JSON true and 1.0 compare equal to 1, but neither is an integer version.
    if not isinstance(version, int) or isinstance(version, bool) or version != 1:
        raise SkillConfigConflict(invalid)

    owners = manifest.get("install_ids")
    if not isinstance(owners, list) or len(owners) != 1:
        raise SkillConfigConflict(invalid)
    if not isinstance(owners[0], str) or not re.fullmatch(r"hermes-[0-9a-f]{16}", owners[0]):
        raise SkillConfigConflict(invalid)

    digest = manifest.get("content_digest")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise SkillConfigConflict(invalid)

    directories = manifest.get("created_dirs")
    if not isinstance(directories, list):
        raise SkillConfigConflict(invalid)
    # The Portal stores absolute paths, while an existing CLI receipt or HERMES_HOME
    # can be relative. Normalize both sides without following links in the receipt.
    parents = Path(os.path.abspath(skill)).parents
    for directory in directories:
        if not isinstance(directory, str) or not directory or "\x00" in directory:
            raise SkillConfigConflict(invalid)
        if Path(os.path.abspath(directory)) not in parents:
            raise SkillConfigConflict(invalid)
    return skill.read_bytes(), manifest


class MemorySkillWriter:
    """Copy one shared Agent Skill and track which installs own it."""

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
                    install, skill, source_bytes, source_digest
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
        install: HostInstall, skill: Path, source_bytes: bytes, source_digest: str
    ) -> tuple[list[EntryRef], list[FileSnapshot]]:
        manifest_path = _manifest_path(skill)
        created = not skill.exists()
        created_dirs = create_directories(skill.parent)
        snapshots: list[FileSnapshot] = []
        try:
            with file_lock(
                _lock_path(skill),
                timeout=10.0,
                conflict_message="another process is modifying the Jiuwen Memory skill",
            ):
                manifest = _read_manifest(manifest_path)
                skill_before = read_bytes(skill)
                if skill_before is not None:
                    if not manifest or _digest(skill_before) != manifest.get("content_digest"):
                        raise SkillConfigConflict(
                            f"{skill}: existing skill is not managed by Jiuwen Memory"
                        )
                manifest_before = read_text(manifest_path)
                install_ids = [
                    str(item) for item in manifest.get("install_ids", []) if str(item)
                ]
                if install.install_id not in install_ids:
                    install_ids.append(install.install_id)
                manifest_dirs = tuple(
                    dict.fromkeys((*_manifest_dirs(manifest), *created_dirs))
                )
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
                    created_file=created,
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
                        _manifest_dirs(manifest),
                    )
                    continue
                skill.unlink(missing_ok=True)
                manifest_path.unlink(missing_ok=True)
                remove_empty_directories(_manifest_dirs(manifest))
        return kept
