# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DSH host writer: install the plugin into both profiles and verify via the host CLI.

DSH owns its profile plugin list, so the writer asks ``dsh plugin`` to add the package
and only reports success when the host lists it for every profile. The local JSON file
is a record for ``disconnect``, never proof that the host loaded the plugin.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import wraps
from pathlib import Path

import yaml

from jiuwen_memory.api import ConflictError
from jiuwen_memory_entry.local.hosts import (
    EntryRef,
    HostConfigConflict,
    HostInstall,
    LauncherUnavailableError,
    LegacyHostConfigConflict,
    PartialHostWriteError,
    ReplacementItem,
    atomic_host_bytes,
    atomic_host_text,
    configured_host_home,
    replacement_allowed,
    windows_desktop,
)
from jiuwen_memory_entry.local.hosts.transaction import FileSnapshot, read_text
from jiuwen_memory_entry.local.locks import _retry_busy_file, _retryable_contention, file_lock

PROFILES = ("desktop", "web")
PACKAGE = "@jiuwen/dsh-memory"
MCP_PLUGIN = "@deepseek-ai/dsh-mcp-client"
_LAUNCHER_OVERRIDE: ContextVar[str] = ContextVar("dsh_launcher_override", default="")


def dsh_home() -> Path:
    configured = configured_host_home("JIUWEN_DSH_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".dsh"


def canonical_config_root(root: str) -> str:
    """Return the path identity used by records, probe results and instance locks."""
    path = Path(root).expanduser()
    try:
        path = path.resolve(strict=False)
    except (OSError, RuntimeError):
        path = path.absolute()
    return os.path.normcase(str(path))


def profile_names() -> tuple[str, ...]:
    """Profiles that the MCP writer can install without creating a missing web profile."""
    base = dsh_home() / "profiles"
    found = tuple(name for name in PROFILES if (base / name).is_dir())
    if not found and desktop_first_launch(dsh_home()):
        return ("desktop",)
    return found


def desktop_first_launch(home: Path) -> Path | None:
    directory = home / "profiles" / "desktop"
    try:
        if not directory.resolve().is_relative_to(home.resolve()):
            return None
    except (OSError, RuntimeError):
        return None
    return windows_desktop.first_launch_executable("dsh", directory)


def _path() -> Path:
    return dsh_home() / "jiuwen-memory.json"


@contextmanager
def _scoped_launcher(path: str):
    token = _LAUNCHER_OVERRIDE.set(path)
    try:
        yield
    finally:
        _LAUNCHER_OVERRIDE.reset(token)


def _with_install_launcher(function):
    """Run a writer operation against the launcher bound to this install."""
    @wraps(function)
    def wrapped(install: HostInstall, *args, **kwargs):
        with _scoped_launcher(install.launcher_override):
            return function(install, *args, **kwargs)

    return wrapped


def _run(args: list[str], root: Path, *, timeout: int = 30) -> subprocess.CompletedProcess | None:
    from jiuwen_memory_entry.local.hosts.discovery import validated_launcher
    from jiuwen_memory_entry.local.hosts.registry import agent_executable

    override = _LAUNCHER_OVERRIDE.get()
    path = (
        validated_launcher("dsh", override)
        if override else agent_executable("dsh")
    )
    if path is None:
        return None
    if override:
        try:
            path = path.resolve(strict=True)
        except OSError:
            return None
    executable = str(path)
    try:
        return subprocess.run(
            [executable, *args], capture_output=True, text=True, timeout=timeout, check=False,
            env={**os.environ, "DSH_HOME": str(root)},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _install_profile(profile: str) -> bool:
    """Both argument orders of ``dsh plugin add`` shipped; either one may win."""
    return _change_plugin(profile, dsh_home(), "add")


def _plugin_removed(profile: str, root: Path) -> bool:
    return _change_plugin(profile, root, "remove")


def _change_plugin(profile: str, root: Path, operation: str) -> bool:
    for args in (
        ["plugin", "--profile", profile, operation, PACKAGE],
        ["plugin", operation, PACKAGE, "--profile", profile],
    ):
        result = _run(args, root)
        if result is not None and result.returncode == 0:
            return True
    return False


def _plugin_listed(profile: str, root: Path) -> bool | None:
    """True/False when the host answered, None when the query itself failed."""
    answered = False
    for args in (
        ["plugin", "--profile", profile, "list"],
        ["plugin", "list", "--profile", profile],
    ):
        result = _run(args, root, timeout=10)
        if result is not None and result.returncode == 0:
            answered = True
            if PACKAGE in result.stdout:
                return True
    return False if answered else None


def _profiles(install: HostInstall) -> tuple[str, ...]:
    return _profile_dirs(install.profile)


def _profile_dirs(profile: str = "") -> tuple[str, ...]:
    names = PROFILES if profile in {"", "default"} else (profile,)
    base = dsh_home() / "profiles"
    found = tuple(name for name in names if (base / name).is_dir())
    if not found:
        raise ValueError(f"no DSH profiles found under {base}")
    return found


def _valid_profiles(record: dict) -> bool:
    for key in ("profiles", "added_profiles"):
        names = record.get(key)
        if not isinstance(names, list) or not all(isinstance(p, str) for p in names):
            return False
    return True


def _plugin_records(path: Path) -> dict[str, dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or set(data) != {"installations"}:
        raise ValueError(f"{path}: invalid DSH plugin installation record")
    records = data["installations"]
    if not isinstance(records, dict) or any(
        not isinstance(value, dict)
        or value.get("install_id") != install_id
        or not _valid_profiles(value)
        for install_id, value in records.items()
    ):
        raise ValueError(f"{path}: invalid DSH plugin installation record")
    return records


def _save_plugins(path: Path, records: dict[str, dict]) -> None:
    if not records:
        path.unlink(missing_ok=True)
        return
    atomic_host_text(path, json.dumps({"installations": records}, indent=2) + "\n")


def _dsh_lock(path: Path):
    return file_lock(
        path.with_name(path.name + ".lock"),
        timeout=10,
        conflict_message="another operation is updating the DSH configuration",
    )


def _is_local_plugin_record(record: dict) -> bool:
    return record.get("service") == "local" and record.get("package") == PACKAGE


def _other_owned_profiles(
    records: dict[str, dict], exclude_id: str, retired_ids: set[str],
) -> set[str]:
    profiles = set()
    for owner, record in records.items():
        if owner == exclude_id or (owner in retired_ids and _is_local_plugin_record(record)):
            continue
        profiles.update(record["profiles"])
    return profiles


def _without_profiles(record: dict, cleared: set[str]) -> dict:
    return {
        **record,
        "profiles": [p for p in record["profiles"] if p not in cleared],
        "added_profiles": [p for p in record["added_profiles"] if p not in cleared],
    }


def _drop_profiles(records: dict[str, dict], owner: str, cleared: set[str]) -> None:
    record = records.get(owner)
    if record is None:
        return
    remaining = _without_profiles(record, cleared)
    if remaining["profiles"]:
        records[owner] = remaining
    else:
        records.pop(owner)


def _remove_plugins(profiles: list[str], root: Path) -> list[str]:
    remaining = []
    for name in profiles:
        if _plugin_removed(name, root):
            continue
        if _plugin_listed(name, root) is not False:
            remaining.append(name)
    return remaining


def _retired_scope(saved: dict) -> dict[str, list[str]]:
    if "owner_profiles" in saved:
        scope = saved.get("owner_profiles")
        return scope if isinstance(scope, dict) else {}
    # Older pending entries stored a common profile list for all owners.
    owners = saved.get("install_ids", [saved.get("install_id")])
    if not isinstance(owners, list):
        return {}
    names = saved.get("profiles", list(PROFILES))
    return {owner: names for owner in owners if isinstance(owner, str)}


def _pending_cleanup(path: Path, scope: dict[str, list[str]]) -> list[EntryRef]:
    if not scope:
        return []
    return [
        EntryRef(
            path=path, section="retired_plugin", value={"owner_profiles": scope},
            raw=PACKAGE, layer="hook", cleanup_status="incomplete",
        )
    ]


@dataclass(frozen=True)
class _PluginUndo:
    """Pre-merge owners and the plugins actually installed by this attempt."""

    previous: dict | None
    written: dict
    added: list[str]
    retired: tuple[dict, ...] = ()


def _restore_retired(records: dict[str, dict], undo: _PluginUndo, occupied: set[str]) -> None:
    """Restore transferred profiles without reviving a sibling handed over separately."""
    available = set(undo.written["profiles"]) - occupied
    for before in undo.retired:
        owner = before["install_id"]
        live = records.get(owner)
        missing = set(before["profiles"]) - set((live or {}).get("profiles", ()))
        if missing.isdisjoint(available):
            continue
        if live is not None and live != _without_profiles(before, missing):
            raise ValueError("DSH plugin ownership changed during handover")
        records[owner] = _without_profiles(before, missing - available)


def _with_additions(install_id: str, previous: dict | None, added: list[str]) -> dict:
    """Keep earlier ownership when a failed operation left new plugins behind."""
    record = previous or {}
    return {
        **record,
        "install_id": install_id,
        "package": PACKAGE,
        "service": "local",
        "profiles": list(dict.fromkeys([*record.get("profiles", ()), *added])),
        "added_profiles": sorted(set(record.get("added_profiles", ())).union(added)),
    }


class DshWriter:
    @staticmethod
    @_with_install_launcher
    def cleanup_on_disconnect(
        install: HostInstall, entries: list[EntryRef], *, root: Path | None = None,
    ) -> list[EntryRef]:
        # rollback() already retried the exact pending scope.
        if any(entry.section == "retired_plugin" for entry in entries):
            return []
        return DshWriter.cleanup_retired(install, root=root, raise_on_corrupt=False)

    @staticmethod
    @_with_install_launcher
    def cleanup_retired(
        install: HostInstall,
        *,
        root: Path | None = None,
        raise_on_corrupt: bool = True,
        owner_profiles: Mapping[str, Sequence[str]] | None = None,
    ) -> list[EntryRef]:
        if owner_profiles is None:
            names = [install.profile] if install.profile in PROFILES else list(PROFILES)
            scope = {owner: names for owner in install.retired_install_ids()}
        else:
            # After disconnect the MCP entry may already be gone. Use only the
            # recorded scope and recheck that each previous installation is gone.
            scope = {}
            for owner, names in owner_profiles.items():
                if not isinstance(names, (list, tuple)):
                    continue
                valid = [p for p in PROFILES if p in names]
                if valid and install.orphaned_local_install(owner):
                    scope[owner] = valid
        if not scope:
            return []
        base = root if root is not None else dsh_home()
        path = base / "jiuwen-memory.json"
        if not base.exists():
            return _pending_cleanup(path, scope)
        if not path.exists():
            return []
        try:
            with _dsh_lock(path):
                records = _plugin_records(path)
                pending = {}
                changed = False
                for owner, names in scope.items():
                    old = records.get(owner)
                    if not old or not _is_local_plugin_record(old):
                        continue
                    overlap = set(names).intersection(old["profiles"])
                    active = _other_owned_profiles(records, owner, set(scope))
                    targets = overlap.intersection(old["added_profiles"]) - active
                    missing = {p for p in targets if not (base / "profiles" / p).is_dir()}
                    remaining = missing.union(_remove_plugins(sorted(targets - missing), base))
                    if remaining:
                        pending[owner] = sorted(remaining)
                    if overlap - remaining:
                        _drop_profiles(records, owner, overlap - remaining)
                        changed = True
                if changed:
                    _save_plugins(path, records)
                return _pending_cleanup(path, pending)
        except (ConflictError, OSError, ValueError):
            if raise_on_corrupt:
                raise
            return _pending_cleanup(path, scope)

    @staticmethod
    def replacement_conflicts(install: HostInstall) -> tuple[ReplacementItem, ...]:
        path = _path()
        try:
            profiles = set(_profiles(install))
        except ValueError:
            return ()
        items: list[ReplacementItem] = []
        for owner, record in _plugin_records(path).items():
            if (
                owner in install.current_install_ids
                or owner in install.recoverable_install_ids
                or not profiles.intersection(record.get("profiles", ()))
            ):
                continue
            items.append(
                ReplacementItem(
                    "hook",
                    str(path),
                    f"{PACKAGE}:{owner}",
                    {"install_id": owner, "record": record},
                    action="replace",
                )
            )
        return tuple(items)

    @staticmethod
    @_with_install_launcher
    def merge(install: HostInstall) -> list[EntryRef]:
        path = _path()
        profiles = _profile_dirs(install.profile)
        profile_set = set(profiles)
        path.parent.mkdir(parents=True, exist_ok=True)
        with _dsh_lock(path):
            before = read_text(path)
            records = _plugin_records(path)
            retired_ids = set(install.retired_install_ids())
            retired_owners: list[dict] = []
            inherited_added: set[str] = set()
            for owner, record in records.items():
                if owner == install.install_id:
                    continue
                overlap = set(record.get("profiles", PROFILES)) & profile_set
                if overlap and owner in retired_ids and _is_local_plugin_record(record):
                    retired_owners.append(record)
                    inherited_added.update(
                        set(record.get("added_profiles", ())) & overlap
                    )

            retired_names = {record["install_id"] for record in retired_owners}
            conflicts = tuple(
                item
                for item in DshWriter._replacement_items_from_records(install, records)
                if item.value["install_id"] not in retired_names
            )
            replace_hooks = replacement_allowed(install, "hook", conflicts)
            if conflicts and not replace_hooks:
                raise HostConfigConflict(
                    "another installation already manages this DSH profile"
                )
            removed_plugins: list[str] = []
            explicit_owners = (
                [records[item.value["install_id"]] for item in conflicts]
                if replace_hooks
                else []
            )
            if not install.hooks_enabled:
                cleanup_records = [*retired_owners, *explicit_owners]
                updated = records.copy()
                try:
                    for record in cleanup_records:
                        owner = record["install_id"]
                        covered = set(record.get("profiles", PROFILES)).intersection(
                            profiles
                        )
                        added = set(record.get("added_profiles", ()))
                        for profile in sorted(covered.intersection(added)):
                            removed = _plugin_removed(profile, path.parent)
                            if removed:
                                removed_plugins.append(profile)
                            elif _plugin_listed(profile, path.parent) is not False:
                                for removed_profile in removed_plugins:
                                    if (
                                        _plugin_listed(removed_profile, path.parent)
                                        is False
                                    ):
                                        _install_profile(removed_profile)
                                removed_plugins.clear()
                                raise ValueError(
                                    f"could not remove {PACKAGE} from DSH profile {profile!r}"
                                )
                            added.discard(profile)
                        record = {**record, "added_profiles": sorted(added)}
                        remaining = [
                            profile
                            for profile in record.get("profiles", PROFILES)
                            if profile not in covered
                        ]
                        if remaining:
                            updated[owner] = {**record, "profiles": remaining}
                        else:
                            updated.pop(owner, None)
                    _save_plugins(path, updated)
                except Exception:
                    for profile in removed_plugins:
                        if _plugin_listed(profile, path.parent) is False:
                            _install_profile(profile)
                    raise
                return [
                    EntryRef(
                        path=path,
                        section="plugin",
                        value={
                            "install_id": record["install_id"],
                            "record": record,
                            "replacement_cleanup": True,
                        },
                        raw=PACKAGE,
                        layer="hook",
                        snapshots=(
                            FileSnapshot(
                                path,
                                before,
                                read_text(path) or "",
                                path.with_name(path.name + ".lock"),
                            ),
                        ),
                        record=False,
                        restore_side_effects=True,
                    )
                    for record in cleanup_records
                ]

            if replace_hooks:
                for record in explicit_owners:
                    owner = record.get("install_id")
                    if not isinstance(owner, str) or not owner:
                        raise ValueError("invalid DSH plugin installation record")
                    covered = set(record.get("profiles", PROFILES)).intersection(
                        profiles
                    )
                    remaining = [
                        profile
                        for profile in record.get("profiles", PROFILES)
                        if profile not in covered
                    ]
                    if remaining:
                        records[owner] = {**record, "profiles": remaining}
                    else:
                        records.pop(owner, None)

            previous = records.get(install.install_id)

            def save(added: list[str], *, partial: bool = False) -> EntryRef:
                updated = records.copy()
                if partial:
                    # No handover until all requested profiles have been installed.
                    record = _with_additions(install.install_id, previous, added)
                else:
                    for old in retired_owners:
                        _drop_profiles(updated, old["install_id"], profile_set)
                    inherited = set((previous or {}).get("added_profiles", ())) | inherited_added
                    record = {
                        "install_id": install.install_id,
                        "package": PACKAGE,
                        "service": "local",
                        "profiles": list(profiles),
                        "added_profiles": sorted(inherited.union(added)),
                    }
                updated[install.install_id] = record
                _save_plugins(path, updated)
                snapshot = FileSnapshot(path, before, read_text(path) or "")
                undo = None
                if added or updated != records:
                    retired = (
                        ()
                        if partial
                        else tuple((*explicit_owners, *retired_owners))
                    )
                    undo = _PluginUndo(previous, record, added, retired)
                return EntryRef(
                    path=path, section="plugin", value=record, raw=PACKAGE, layer="hook",
                    cleanup_status="incomplete" if partial else "modified",
                    snapshots=(snapshot,), restore_side_effects=bool(undo), undo_value=undo,
                )

            newly_added = []
            try:
                for profile in profiles:
                    listed = _plugin_listed(profile, path.parent)
                    if listed is None:
                        raise ValueError(
                            f"cannot determine whether {PACKAGE} is installed in {profile!r}"
                        )
                    if not listed:
                        if not _install_profile(profile):
                            raise ValueError(
                                f"could not install {PACKAGE} into DSH profile {profile!r}"
                            )
                        newly_added.append(profile)
                return [save(newly_added)]
            except Exception as exc:
                remaining = [p for p in newly_added if not _plugin_removed(p, path.parent)]
                for profile in removed_plugins:
                    if _plugin_listed(profile, path.parent) is False:
                        _install_profile(profile)
                if remaining:
                    raise PartialHostWriteError(
                        f"could not roll back DSH profiles {remaining}",
                        [save(remaining, partial=True)],
                    ) from exc
                raise

    @staticmethod
    def _replacement_items_from_records(
        install: HostInstall, records: dict[str, dict]
    ) -> tuple[ReplacementItem, ...]:
        profiles = set(_profiles(install))
        found = []
        for owner, record in records.items():
            if owner == install.install_id:
                continue
            if owner in install.current_install_ids:
                continue
            if not profiles.intersection(record.get("profiles", ())):
                continue
            found.append(
                ReplacementItem(
                    "hook",
                    str(_path()),
                    f"{PACKAGE}:{owner}",
                    {"install_id": owner, "record": record},
                    action="replace",
                )
            )
        return tuple(found)

    @staticmethod
    @_with_install_launcher
    def verify(install: HostInstall) -> bool:
        try:
            record = _plugin_records(_path()).get(install.install_id)
            profiles = _profiles(install)
        except (OSError, ValueError):
            return False
        if not install.hooks_enabled:
            for owner, saved in _plugin_records(_path()).items():
                if owner == install.install_id:
                    continue
                if set(profiles).intersection(saved.get("profiles", ())):
                    return False
            return True
        return bool(record) and all(
            _plugin_listed(p, dsh_home()) is True for p in profiles
        )

    @staticmethod
    @_with_install_launcher
    def rollback(install: HostInstall, entries: list[EntryRef]) -> list[EntryRef]:
        kept: list[EntryRef] = []
        for entry in entries:
            undo = entry.value if isinstance(entry.value, _PluginUndo) else None
            if undo:
                entry = replace(entry, value=undo.written)
            try:
                kept.extend(DshWriter._rollback_one(install, entry, undo))
            except (ConflictError, OSError, ValueError):
                kept.append(replace(entry, cleanup_status="incomplete"))
        return kept

    @staticmethod
    def _rollback_one(
        install: HostInstall, entry: EntryRef, undo: _PluginUndo | None,
    ) -> list[EntryRef]:
        path = entry.path
        saved = entry.value
        if isinstance(saved, dict) and saved.get("replacement_cleanup"):
            record = saved.get("record")
            if isinstance(record, dict):
                for profile in record.get("added_profiles", ()):
                    if _plugin_listed(profile, path.parent) is False:
                        _install_profile(profile)
            return []
        # Older markers predate added_profiles; their plugin ownership is unknown.
        if not isinstance(saved, dict):
            return [entry]
        if entry.section == "retired_plugin":
            return DshWriter.cleanup_retired(
                install, root=path.parent, raise_on_corrupt=False,
                owner_profiles=_retired_scope(saved),
            )

        if not _valid_profiles(saved):
            return [replace(entry, cleanup_status="incomplete")]
        added = saved.get("added_profiles")
        if not path.parent.exists():
            return [replace(entry, cleanup_status="incomplete")] if added else []
        owner = install.install_id
        with _dsh_lock(path):
            records = _plugin_records(path)
            updated = records.copy()
            current = records.get(owner)
            other = _other_owned_profiles(records, owner, set(install.retired_install_ids()))
            if not undo and entry.restore_side_effects and entry.snapshots:
                if read_text(path) == entry.snapshots[0].before:
                    undo = entry.undo_value or _PluginUndo(current, saved, added)
            if undo:
                # A sibling write can prevent whole-file snapshot restoration.
                if current not in (None, undo.previous, undo.written):
                    return [replace(entry, cleanup_status="incomplete")]
                _restore_retired(updated, undo, other)
                removable = [p for p in undo.added if p not in other]
                remaining = _remove_plugins(removable, path.parent)
                if current == undo.written:
                    current = undo.previous
                if remaining:
                    current = _with_additions(owner, current, remaining)
                    for old in undo.retired:
                        _drop_profiles(updated, old["install_id"], set(remaining))
            elif current is None:
                # No owner means no authority to uninstall. A read-only query
                # can still confirm that DSH has already removed the plugin.
                unowned = set(added) - other
                if all(
                    (path.parent / "profiles" / p).is_dir()
                    and _plugin_listed(p, path.parent) is False for p in unowned
                ):
                    return []
                return [replace(entry, cleanup_status="incomplete")]
            else:
                if not _matches_owner(saved, current, other):
                    return [replace(entry, cleanup_status="modified")]
                removable = [
                    p for p in current["added_profiles"]
                    if p in current["profiles"] and p not in other
                ]
                remaining = _remove_plugins(removable, path.parent)
                current = {**current, "added_profiles": remaining} if remaining else None

            if current is None:
                updated.pop(owner, None)
            else:
                updated[owner] = current
            if updated != records:
                _save_plugins(path, updated)
            if remaining:
                return [replace(entry, value=current, cleanup_status="incomplete")]
            return []


def _matches_owner(saved: dict, current: dict, other: set[str]) -> bool:
    """Only an exact record or a profile handed to another owner is safe to remove."""
    if current.get("service", "local") != "local" or current.get("package", PACKAGE) != PACKAGE:
        return False
    if current == saved:
        return True
    missing = set(saved.get("profiles", ())) - set(current["profiles"])
    return bool(missing and missing <= other and current == _without_profiles(saved, missing))


class DshHookWriter(DshWriter):
    """Turns the Cordis plugin installation into the optional hook layer."""

    requires_plugin = True
    unavailable_code = LauncherUnavailableError.code

    @staticmethod
    def available(install: HostInstall | None = None) -> bool:
        from jiuwen_memory_entry.local.hosts.discovery import validated_launcher
        from jiuwen_memory_entry.local.hosts.registry import agent_executable

        if install is not None and install.launcher_override:
            return validated_launcher("dsh", install.launcher_override) is not None
        return agent_executable("dsh") is not None

    @staticmethod
    def preflight(install: HostInstall) -> list[str]:
        profiles = _profile_dirs(install.profile)
        return [f"will install {PACKAGE} into DSH profiles {', '.join(profiles)}"]


def _plugin_id(install_id: str) -> str:
    return f"jiuwen-memory-{install_id[:8]}"


def _memory_plugin(item: object) -> bool:
    return (
        isinstance(item, dict)
        and item.get("name") == MCP_PLUGIN
        and isinstance(item.get("config"), dict)
        and item["config"].get("serverName") == "jiuwen-memory"
    )


def _checked_memory_plugin(item: object, install: HostInstall) -> bool:
    """Catch renamed launches without imposing uniqueness on a replacement plan."""
    if _memory_plugin(item):
        return True
    if install.install_id and isinstance(item, dict):
        plugin_id = _plugin_id(install.install_id)
        if item.get("id") == plugin_id or install.references_installation(item.get("config")):
            raise HostConfigConflict(f"the DSH entry {plugin_id} already exists or was edited")
    return False


def _without_plugin(
    patches, install, expected=None, *, merging=False, replace_mcp=False
):
    """Match both the original flat patch and the current insert form."""
    plugin_id = f"jiuwen-memory-{install.install_id[:8]}"

    def matches(item):
        if merging and replace_mcp and _checked_memory_plugin(item, install):
            return True
        if not isinstance(item, dict) or item.get("id") != plugin_id:
            return False
        owned = item == expected if expected is not None else _owned_plugin(item, install)
        if not owned and merging:
            raise HostConfigConflict(f"the DSH entry {plugin_id} already exists or was edited")
        return owned

    kept = []
    for patch in patches:
        if matches(patch):
            continue
        if isinstance(patch, dict) and isinstance(patch.get("insert"), list):
            remaining = [item for item in patch["insert"] if not matches(item)]
            if remaining != patch["insert"]:
                if remaining or set(patch) != {"insert"}:
                    kept.append({**patch, "insert": remaining})
                continue
        kept.append(patch)
    return kept


def _plugin_launch(item: dict) -> dict | None:
    """A generated plugin ID identifies only a prefix of the full installation ID."""
    if not _memory_plugin(item) or set(item) != {"id", "name", "config"}:
        return None
    config = item["config"]
    env = config.get("env")
    if config.get("transport") != "stdio" or not isinstance(env, dict):
        return None
    install_id = env.get("JIUWEN_MEMORY_INSTALL")
    if not isinstance(install_id, str) or item["id"] != _plugin_id(install_id):
        return None
    return {k: v for k, v in config.items() if k not in {"serverName", "transport"}}


def _owned_plugin(item: object, install: HostInstall) -> bool:
    if not isinstance(item, dict):
        return False
    launch = _plugin_launch(item)
    return launch is not None and install.owned_mcp_server(launch)


def _find_plugin(patches: list, install: HostInstall) -> tuple[dict | None, dict | None]:
    """Find a unique flat or plain insert entry. Never accept a targeted insertion."""
    found = []
    for patch in patches:
        if not isinstance(patch, dict):
            continue
        inserted = patch.get("insert")
        items = [patch, *inserted] if isinstance(inserted, list) else [patch]
        for item in items:
            if not _checked_memory_plugin(item, install):
                continue
            if item is not patch and set(patch) != {"insert"}:
                raise HostConfigConflict("the DSH entry belongs to a targeted patch")
            found.append((patch, item))
    if len(found) > 1:
        raise HostConfigConflict("multiple Jiuwen Memory entries use this DSH profile")
    return found[0] if found else (None, None)


def _remove_plugin(patches: list, patch: dict, item: dict) -> None:
    """Remove only the checked item, keeping sibling plugins in the same insert."""
    if item is not patch and len(patch["insert"]) > 1:
        patch["insert"].remove(item)
    else:
        patches.remove(patch)


def _write_patches(path: Path, patches: list) -> None:
    content = yaml.safe_dump(patches, sort_keys=False, allow_unicode=True)
    atomic_host_text(path, content)


class DshMcpWriter:
    """Required MCP layer: one ``dsh-mcp-client`` plugin entry per profile."""

    requires_plugin = False

    @staticmethod
    def _memory_entries(install: HostInstall) -> Iterator[tuple[Path, dict]]:
        try:
            files = DshMcpWriter._profile_files(install.profile)
        except ValueError:
            return
        for _profile, path in files:
            try:
                data = yaml.safe_load(path.read_bytes())
            except FileNotFoundError:
                continue
            except yaml.YAMLError as exc:
                raise ValueError(f"{path}: invalid YAML: {exc}") from exc
            if data is None:
                continue
            if not isinstance(data, list):
                raise ValueError(f"{path}: DSH patch must be a list of plugin entries")
            items = []
            for patch in data:
                if not isinstance(patch, dict):
                    continue
                items.append(patch)
                inserted = patch.get("insert")
                if isinstance(inserted, list):
                    items.extend(item for item in inserted if isinstance(item, dict))
            for item in items:
                if _checked_memory_plugin(item, install):
                    yield path, item

    @staticmethod
    def replacement_conflicts(install: HostInstall) -> tuple[ReplacementItem, ...]:
        return tuple(
            ReplacementItem("mcp", str(path), str(item.get("id", "")), item)
            for path, item in DshMcpWriter._memory_entries(install)
            if not install.stale_mcp_install_id(_plugin_launch(item))
        )

    @staticmethod
    def recoverable_install_ids(install: HostInstall) -> tuple[str, ...]:
        ids = (
            install.stale_mcp_install_id(_plugin_launch(item))
            for _path, item in DshMcpWriter._memory_entries(install)
        )
        return tuple(dict.fromkeys(stale_id for stale_id in ids if stale_id))

    @staticmethod
    def _profile_files(profile: str = "", *, root: Path | None = None) -> list[tuple[str, Path]]:
        base = (root or dsh_home()) / "profiles"
        names = PROFILES if profile in {"", "default"} else (profile,)
        found = [
            (name, base / name / "cordis.patch.yml")
            for name in names
            if (base / name).is_dir()
        ]
        if not found and root is None and profile in {"", "default", "desktop"}:
            if desktop_first_launch(dsh_home()):
                return [("desktop", base / "desktop" / "cordis.patch.yml")]
        if not found:
            raise ValueError(f"no DSH profiles found under {base}")
        return found

    @staticmethod
    def _entry(install: HostInstall) -> dict:
        return {
            "id": _plugin_id(install.install_id),
            "name": MCP_PLUGIN,
            "config": {
                "serverName": "jiuwen-memory",
                "transport": "stdio",
                **install.mcp_server(),
            },
        }

    @staticmethod
    def _check_owner(item: dict, install: HostInstall) -> str:
        """Return the previous install ID only for a recoverable Local entry."""
        launch = _plugin_launch(item)
        if install.owned_mcp_server(launch):
            return ""
        previous_id = install.stale_mcp_install_id(launch)
        if previous_id:
            return previous_id
        if install.legacy_mcp_without_home(launch):
            raise LegacyHostConfigConflict()
        raise HostConfigConflict(
            "another Jiuwen Memory entry already uses this DSH profile. "
            "Check cordis.patch.yml. To switch services, disconnect from the original service."
        )

    def merge(self, install: HostInstall) -> list[EntryRef]:
        files = self._profile_files(install.profile)
        lock_path = dsh_home() / "jiuwen-memory-mcp"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with _dsh_lock(lock_path):
            entries = []
            originals = []
            try:
                replace_mcp = replacement_allowed(
                    install, "mcp", self.replacement_conflicts(install)
                )
                for profile, path in files:
                    original = path.read_bytes() if path.exists() else None
                    entry = self._merge_profile(
                        install, profile, path, original,
                        lock_path.with_name(lock_path.name + ".lock"),
                        replace_mcp=replace_mcp,
                    )
                    entries.append(entry)
                    originals.append(original)
            except Exception:
                for entry, original in zip(entries, originals, strict=True):
                    if original is not None:
                        atomic_host_bytes(entry.path, original)
                    else:
                        entry.path.unlink(missing_ok=True)
                        if (entry.value or {}).get("created_profile"):
                            with suppress(OSError):
                                entry.path.parent.rmdir()
                raise
        return entries

    def _merge_profile(
        self, install, profile, path, original, lock_path, *, replace_mcp=False
    ) -> EntryRef:
        created = original is None
        try:
            data = yaml.safe_load(original) if original is not None else []
        except yaml.YAMLError as exc:
            raise ValueError(f"{path}: invalid YAML: {exc}") from exc
        if data is None:
            data = []
        if not isinstance(data, list):
            raise ValueError(f"{path}: DSH patch must be a list of plugin entries")
        previous_id = ""
        if replace_mcp:
            data = _without_plugin(
                data, install, merging=True, replace_mcp=True
            )
        else:
            patch, existing = _find_plugin(data, install)
            if patch is not None:
                previous_id = self._check_owner(existing, install)
                _remove_plugin(data, patch, existing)
        plugin = self._entry(install)
        our_id = plugin["id"]
        # A top-level id only overrides an existing entry. DSH mounts new plugins via insert.
        data.append({"insert": [plugin]})
        created_profile = not path.parent.exists()
        try:
            _write_patches(path, data)
        except Exception:
            if created_profile:
                with suppress(OSError):
                    path.parent.rmdir()
            raise
        return EntryRef(
            path=path,
            section=f"dsh-mcp-client.{our_id}",
            value={
                "profile": profile,
                "install_id": install.install_id,
                "id": our_id,
                "entry": plugin,
                "created_profile": created_profile,
                **({"previous_install_id": previous_id} if previous_id else {}),
            },
            raw=install.install_id,
            layer="mcp",
            created_file=created,
            snapshots=(
                FileSnapshot(
                    path,
                    original,
                    path.read_bytes(),
                    lock_path,
                ),
            ),
            restore_side_effects=created_profile,
        )

    def verify(self, install: HostInstall) -> bool:
        try:
            files = self._profile_files(install.profile, root=install.config_root)
        except ValueError:
            return False
        for _profile, path in files:
            try:
                if not path.is_file():
                    return False
                data = yaml.safe_load(path.read_bytes())
                if not isinstance(data, list):
                    return False
                patch, item = _find_plugin(data, install)
            except (OSError, yaml.YAMLError, HostConfigConflict):
                return False
            if patch is item or item != self._entry(install):
                return False
        return True

    @staticmethod
    @_retry_busy_file
    def rollback(install: HostInstall, entries: list[EntryRef]) -> list[EntryRef]:
        if not entries:
            return []
        # Each path was recorded as <DSH_HOME>/profiles/<name>/cordis.patch.yml.
        if not any(entry.path.exists() for entry in entries):
            for entry in entries:
                DshMcpWriter._remove_created_profile(entry)
            return []
        try:
            with _dsh_lock(entries[0].path.parents[2] / "jiuwen-memory-mcp"):
                return DshMcpWriter._rollback_entries(install, entries)
        except (ConflictError, OSError) as exc:
            if _retryable_contention(exc):
                raise
            return [replace(entry, cleanup_status="incomplete") for entry in entries]

    @staticmethod
    def _remove_created_profile(entry: EntryRef) -> None:
        if (entry.value or {}).get("created_profile"):
            with suppress(OSError):
                entry.path.parent.rmdir()

    @staticmethod
    def _rollback_entries(install: HostInstall, entries: list[EntryRef]) -> list[EntryRef]:
        kept: list[EntryRef] = []
        plugin_id = _plugin_id(install.install_id)
        for entry in entries:
            path = entry.path
            # A previous lock failure says nothing about the current file contents.
            modified = replace(entry, cleanup_status="modified")
            try:
                data = yaml.safe_load(path.read_bytes())
                if not isinstance(data, list):
                    kept.append(modified)
                    continue
                patch, item = _find_plugin(data, install)
                if item is None:
                    continue
                if patch is item or item.get("id") != plugin_id:
                    kept.append(modified)
                    continue
                saved = entry.value if isinstance(entry.value, dict) else {}
                expected = saved.get("entry")
                matches = (
                    item == expected if expected is not None
                    else install.owned_mcp_server(_plugin_launch(item))
                )
                if not matches:
                    kept.append(modified)
                    continue
                _remove_plugin(data, patch, item)
                if entry.created_file and not data:
                    path.unlink(missing_ok=True)
                    DshMcpWriter._remove_created_profile(entry)
                else:
                    _write_patches(path, data)
            except FileNotFoundError:
                DshMcpWriter._remove_created_profile(entry)
            except OSError as exc:
                if _retryable_contention(exc):
                    raise
                kept.append(replace(entry, cleanup_status="incomplete"))
            except (yaml.YAMLError, HostConfigConflict):
                kept.append(modified)
        return kept
