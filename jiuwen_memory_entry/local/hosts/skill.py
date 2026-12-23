# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Install the shared Jiuwen Memory skill into supported agent harnesses."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, replace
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
from jiuwen_memory_entry.local.locks import (
    _busy_file,
    _retry_busy_file,
    _retryable_contention,
    file_lock,
)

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


def current_source_digest() -> str:
    return _digest(_source_path().read_bytes())


def _manifest_path(skill_path: Path) -> Path:
    return skill_path.with_name(MANIFEST_NAME)


def _lock_path(skill_path: Path) -> Path:
    """Keep the lock outside directories that rollback may remove."""
    return skill_path.parents[3] / f".{skill_path.parents[2].name}.{SKILL_NAME}.lock"


def _read_manifest(path: Path, *, propagate_contention: bool = False) -> dict | None:
    """Read a marker, preserving invalid data and optionally propagating temporary contention."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        if propagate_contention and isinstance(exc, OSError) and _busy_file(exc):
            raise
        if _retryable_contention(exc):
            raise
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
    install: HostInstall, skill: Path, *, propagate_contention: bool = False,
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
    manifest = _read_manifest(manifest_path, propagate_contention=propagate_contention) or {}
    digest = _digest(content) if content is not None else ""
    accepted_owners = set(install.current_install_ids).union(
        install.preserve_skill_install_ids,
        install.recoverable_install_ids,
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


def _home_key(install: HostInstall) -> str:
    """Identify a Local memory directory without publishing its path to other hosts."""
    if install.http_url or not Path(install.memory_home).is_absolute():
        return ""
    return _digest(os.fsencode(os.path.normcase(install.memory_home)))


def _owner_homes(manifest: dict) -> dict:
    homes = manifest.get("owner_homes")
    return homes if isinstance(homes, dict) else {}


def _registered_homes(manifest: dict, install: HostInstall) -> dict:
    homes = _owner_homes(manifest).copy()
    key = _home_key(install)
    if key and _valid_install_id(install.install_id):
        record = Path(install.memory_home) / "installs" / install.install_id / "install.json"
        if record.is_file():
            homes[install.install_id] = key
    return homes


def _released_owner(install: HostInstall, owner: str, manifest: dict) -> bool:
    if not _valid_install_id(owner) or not owner.startswith(f"{install.host}-"):
        return False
    home_key = _home_key(install)
    recorded = _owner_homes(manifest).get(owner)
    if not home_key or recorded not in (None, home_key):
        return False
    # Legacy manifests are shared across services. Absence here alone proves nothing.
    if install.orphaned_local_install(owner):
        return recorded == home_key or owner in install.retired_install_ids()
    path = Path(install.memory_home) / "installs" / owner / "install.json"
    try:
        if path.resolve(strict=True) != path:
            return False
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RuntimeError):
        return False
    if not isinstance(record, dict) or record.get("install_id") != owner:
        return False
    return (
        record.get("host") == install.host
        and record.get("state") == "disconnected"
        and record.get("swarm_pending", "") in ("", "paused", "restore_failed")
    )


def _write_manifest(
    path: Path,
    digest: str,
    install_ids: list[str],
    created_dirs: tuple[Path, ...],
    owner_homes: dict,
) -> str:
    owners = sorted(set(install_ids))
    homes = {owner: key for owner, key in owner_homes.items() if owner in owners}
    data = {
        "schema_version": 1,
        "install_ids": owners,
        "content_digest": digest,
        "created_dirs": list(dict.fromkeys(str(path) for path in created_dirs)),
    }
    if homes:
        data["owner_homes"] = homes
    text = json.dumps(data, indent=2) + "\n"
    atomic_host_text(path, text)
    return text


def _manifest_digest(manifest: dict) -> str:
    return _digest(json.dumps(manifest, sort_keys=True).encode("utf-8"))


def _already_released(install: HostInstall, manifest: dict, current: str | None) -> bool:
    """A later layer can fail after a shared owner was successfully removed."""
    if not _valid_manifest(manifest) or current != manifest.get("content_digest"):
        return False
    owners = manifest.get("install_ids", [])
    homes = manifest.get("owner_homes", {})
    if not isinstance(homes, dict) or not set(homes).issubset(owners):
        return False
    return all(owner.startswith(f"{install.host}-") for owner in owners)


def _matches_cleanup(entry: EntryRef, manifest: dict, current: str | None) -> bool:
    """If only the marker remains, require the version verified before unlink."""
    value = entry.value if isinstance(entry.value, dict) else {}
    checkpoint = value.get("cleanup_manifest")
    if current is not None:
        # A peer may have joined or updated the shared body after a failed unlink.
        if checkpoint and not _valid_manifest(manifest):
            return False
        return current == manifest.get("content_digest")
    if checkpoint:
        return checkpoint == _manifest_digest(manifest)
    # Pending cleanups from older releases only recorded the original body digest.
    return bool(entry.raw) and entry.raw == manifest.get("content_digest")


@_retry_busy_file
def _remove_manifest(path: Path, expected: dict) -> bool:
    # SKILL.md is already gone. Retry this last step under the same skill lock.
    current = _read_manifest(path)
    if current is None:
        return True
    if current != expected:
        return False
    path.unlink(missing_ok=True)
    return True


@dataclass(frozen=True)
class SkillRefreshResult:
    status: str
    digest: str = ""
    reason: str = ""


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
            item = _skill_conflict(install, skill, propagate_contention=True)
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
                manifest = _read_manifest(manifest_path) or {}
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
                    manifest_path, source_digest, install_ids, manifest_dirs,
                    _registered_homes(manifest, install),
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
                manifest = _read_manifest(_manifest_path(skill)) or {}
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
    def refresh(
        install: HostInstall, *, known_install_ids: frozenset[str],
    ) -> SkillRefreshResult:
        """Refresh only an unchanged skill already owned by this service."""
        source_bytes = _source_path().read_bytes()
        source_digest = _digest(source_bytes)
        results = [
            MemorySkillWriter._refresh_one(
                skill, source_bytes, source_digest, install, known_install_ids,
            )
            for skill in _skill_paths(install)
        ]
        for status in ("blocked", "updated"):
            matched = next((result for result in results if result.status == status), None)
            if matched is not None:
                return matched
        return results[0]

    @staticmethod
    def _refresh_one(
        skill: Path,
        source_bytes: bytes,
        source_digest: str,
        install: HostInstall,
        known_install_ids: frozenset[str],
    ) -> SkillRefreshResult:
        manifest_path = _manifest_path(skill)
        failure: BaseException | None = None
        snapshots: list[FileSnapshot] = []
        with file_lock(
            _lock_path(skill),
            timeout=10.0,
            conflict_message="another process is modifying the Jiuwen Memory skill",
        ):
            if skill.is_symlink():
                return SkillRefreshResult("blocked", reason="skill is a symlink")
            try:
                current = skill.read_bytes()
            except OSError:
                return SkillRefreshResult("blocked", reason="skill file is missing")
            manifest = _read_manifest(manifest_path)
            if (
                manifest is None
                or not _valid_manifest(manifest)
                or install.install_id not in manifest["install_ids"]
            ):
                return SkillRefreshResult("blocked", reason="skill ownership is unknown")
            digest = manifest["content_digest"]
            install_ids = list(manifest["install_ids"])
            if _digest(current) != digest and current != source_bytes:
                return SkillRefreshResult("blocked", reason="skill was modified")
            if not set(install_ids).issubset(known_install_ids):
                return SkillRefreshResult(
                    "blocked", reason="skill is shared with another service",
                )
            if current == source_bytes and digest == source_digest:
                return SkillRefreshResult("unchanged", digest=source_digest)
            manifest_before = read_text(manifest_path)
            if current != source_bytes:
                snapshots.append(FileSnapshot(skill, current, source_bytes, _lock_path(skill)))
            try:
                if current != source_bytes:
                    atomic_host_bytes(skill, source_bytes)
                manifest_after = _write_manifest(
                    manifest_path,
                    source_digest,
                    install_ids,
                    _manifest_dirs(manifest, skill),
                    _registered_homes(manifest, install),
                )
                snapshots.append(FileSnapshot(
                    manifest_path, manifest_before, manifest_after, _lock_path(skill),
                ))
                if not MemorySkillWriter._verify_one(skill, install, source_digest):
                    raise SkillConfigConflict(f"{skill}: refreshed skill did not verify")
            except BaseException as exc:
                failure = exc
        if failure is not None:
            skipped = restore_snapshots(snapshots)
            if skipped:
                failure.add_note(
                    "Jiuwen Memory skill changed after refresh; kept: "
                    + ", ".join(str(path) for path in skipped)
                )
            raise failure
        return SkillRefreshResult("updated", digest=source_digest)

    @staticmethod
    def _verify_one(skill: Path, install: HostInstall, expected: str) -> bool:
        manifest = _read_manifest(_manifest_path(skill)) or {}
        try:
            current = skill.read_bytes()
        except OSError:
            return False
        return (
            install.install_id in manifest.get("install_ids", [])
            and manifest.get("content_digest") == expected
            and _digest(current) == expected
        )

    @staticmethod
    @_retry_busy_file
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
                manifest = _read_manifest(manifest_path) or {}
                install_ids = manifest.get("install_ids")
                home = _owner_homes(manifest).get(install.install_id)
                if not isinstance(install_ids, list) or home not in (None, _home_key(install)):
                    kept.append(entry)
                    continue
                if not all(isinstance(owner, str) and owner for owner in install_ids):
                    kept.append(entry)
                    continue
                try:
                    current = _digest(skill.read_bytes())
                except FileNotFoundError:
                    # A previous stop may have deleted the body before hitting a busy marker.
                    current = None
                except OSError as exc:
                    if _retryable_contention(exc):
                        raise
                    kept.append(entry)
                    continue
                if install.install_id not in install_ids:
                    if not _already_released(install, manifest, current):
                        kept.append(entry)
                    continue
                if not _matches_cleanup(entry, manifest, current):
                    kept.append(entry)
                    continue
                install_ids = [
                    owner for owner in install_ids
                    if owner != install.install_id and not _released_owner(install, owner, manifest)
                ]
                if install_ids:
                    _write_manifest(
                        manifest_path,
                        str(manifest.get("content_digest")),
                        install_ids,
                        _manifest_dirs(manifest, skill),
                        _owner_homes(manifest),
                    )
                    continue
                if current is not None:
                    value = entry.value if isinstance(entry.value, dict) else {}
                    if install.checkpoint_skill:
                        digest = _manifest_digest(manifest)
                        if digest != value.get("cleanup_manifest"):
                            entry = replace(entry, value={**value, "cleanup_manifest": digest})
                            install.checkpoint_skill(entry)
                    skill.unlink(missing_ok=True)
                if not _remove_manifest(manifest_path, manifest):
                    kept.append(entry)
                    continue
                remove_empty_directories(_manifest_dirs(manifest, skill))
        return kept
