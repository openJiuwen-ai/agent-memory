# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DSH host writer: install the plugin into both profiles and verify via the host CLI.

DSH owns its profile plugin list, so the writer asks ``dsh plugin`` to add the package
and only reports success when the host lists it for every profile. The local JSON file
is a record for ``disconnect``, never proof that the host loaded the plugin.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

import yaml

from jiuwen_memory_entry.local.hosts import (
    EntryRef,
    HostConfigConflict,
    HostInstall,
    PartialHostWriteError,
    atomic_host_bytes,
    atomic_host_text,
    configured_host_home,
    windows_desktop,
)
from jiuwen_memory_entry.local.hosts.transaction import FileSnapshot, read_text
from jiuwen_memory_entry.local.locks import file_lock

PROFILES = ("desktop", "web")
PACKAGE = "@jiuwen/dsh-memory"
MCP_PLUGIN = "@deepseek-ai/dsh-mcp-client"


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


def _run(args: list[str], root: Path, *, timeout: int = 30) -> subprocess.CompletedProcess | None:
    executable = shutil.which("dsh") or "dsh"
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
        or not isinstance(value.get("profiles"), list)
        or not isinstance(value.get("added_profiles"), list)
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


class DshWriter:
    @staticmethod
    def merge(install: HostInstall) -> list[EntryRef]:
        path = _path()
        profiles = _profiles(install)
        path.parent.mkdir(parents=True, exist_ok=True)
        with _dsh_lock(path):
            before = read_text(path)
            records = _plugin_records(path)
            for owner, record in records.items():
                if owner != install.install_id and set(record.get("profiles", PROFILES)) & set(
                    profiles
                ):
                    raise HostConfigConflict(
                        "another installation already manages this DSH profile"
                    )
            previous = records.get(install.install_id, {})
            added = set(previous.get("added_profiles", ()))

            def save(added_profiles):
                record = {
                    "install_id": install.install_id,
                    "package": PACKAGE,
                    "profiles": list(profiles),
                    "added_profiles": sorted(added.union(added_profiles)),
                    "service": "local",
                }
                records[install.install_id] = record
                _save_plugins(path, records)
                return EntryRef(
                    path=path, section="plugin", value=record, raw=PACKAGE, layer="hook",
                    snapshots=(
                        FileSnapshot(
                            path, before, read_text(path) or "",
                            path.with_name(path.name + ".lock"),
                        ),
                    ),
                    restore_side_effects=True,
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
                if remaining:
                    raise PartialHostWriteError(
                        f"could not roll back DSH profiles {remaining}", [save(remaining)]
                    ) from exc
                raise

    @staticmethod
    def verify(install: HostInstall) -> bool:
        try:
            record = _plugin_records(_path()).get(install.install_id)
        except (OSError, ValueError):
            return False
        return bool(record) and all(
            _plugin_listed(p, dsh_home()) is True for p in _profiles(install)
        )

    @staticmethod
    def rollback(install: HostInstall, entries: list[EntryRef]) -> list[EntryRef]:
        if not entries:
            return []
        path = entries[0].path
        saved = entries[0].value
        # Older markers predate added_profiles; their plugin ownership is unknown.
        if not isinstance(saved, dict):
            return list(entries)
        with _dsh_lock(path):
            profiles = saved.get("added_profiles", [])
            remaining = []
            for name in profiles:
                if _plugin_removed(name, path.parent):
                    continue
                if _plugin_listed(name, path.parent) is not False:
                    remaining.append(name)
            records = {}
            if path.exists():
                try:
                    records = _plugin_records(path)
                except (OSError, ValueError):
                    return list(entries)
            if records.get(install.install_id) == saved:
                if remaining:
                    record = {**saved, "added_profiles": remaining}
                    records[install.install_id] = record
                    _save_plugins(path, records)
                    return [replace(entries[0], value=record)]
                del records[install.install_id]
                _save_plugins(path, records)
            elif remaining:
                return [replace(entries[0], value={**saved, "added_profiles": remaining})]
        return []


class DshHookWriter(DshWriter):
    """Turns the Cordis plugin installation into the optional hook layer."""

    requires_plugin = True

    @staticmethod
    def available() -> bool:
        return True

    @staticmethod
    def preflight(install: HostInstall) -> list[str]:
        return [f"will install {PACKAGE} into DSH profiles {', '.join(_profiles(install))}"]


def _owned_plugin(item, install):
    if not isinstance(item, dict) or set(item) != {"id", "name", "config"}:
        return False
    config = item["config"]
    if item["name"] != MCP_PLUGIN or not isinstance(config, dict):
        return False
    if config.get("serverName") != "jiuwen-memory" or config.get("transport") != "stdio":
        return False
    launch = {k: v for k, v in config.items() if k not in {"serverName", "transport"}}
    return install.owned_mcp_server(launch)


def _without_plugin(patches, install, expected=None, *, merging=False):
    """Match both the original flat patch and the current insert form."""
    plugin_id = f"jiuwen-memory-{install.install_id[:8]}"

    def matches(item):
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


def _write_patches(path: Path, patches: list) -> None:
    content = yaml.safe_dump(patches, sort_keys=False, allow_unicode=True)
    atomic_host_text(path, content)


class DshMcpWriter:
    """Required MCP layer: one ``dsh-mcp-client`` plugin entry per profile."""

    requires_plugin = False

    @staticmethod
    def _profile_files(profile: str = "") -> list[tuple[str, Path]]:
        base = dsh_home() / "profiles"
        names = PROFILES if profile in {"", "default"} else (profile,)
        found = [
            (name, base / name / "cordis.patch.yml")
            for name in names
            if (base / name).is_dir()
        ]
        if not found and profile in {"", "default", "desktop"} and desktop_first_launch(
            dsh_home()
        ):
            return [("desktop", base / "desktop" / "cordis.patch.yml")]
        if not found:
            raise ValueError(f"no DSH profiles found under {base}")
        return found

    @staticmethod
    def _entry(install: HostInstall) -> dict:
        return {
            "id": f"jiuwen-memory-{install.install_id[:8]}",
            "name": MCP_PLUGIN,
            "config": {
                "serverName": "jiuwen-memory",
                "transport": "stdio",
                **install.mcp_server(),
            },
        }

    @staticmethod
    def _check_owner(data: list, install: HostInstall) -> None:
        """Allow only one exact Jiuwen Memory MCP entry in the profile patch."""
        items = []
        for patch in data:
            if not isinstance(patch, dict):
                continue
            items.append(patch)
            inserted = patch.get("insert")
            if isinstance(inserted, list):
                items.extend(item for item in inserted if isinstance(item, dict))
        matches = []
        for item in items:
            if item.get("name") != MCP_PLUGIN:
                continue
            config = item.get("config")
            if not isinstance(config, dict):
                continue
            if config.get("serverName") != "jiuwen-memory":
                continue
            matches.append(item)
        plugin_id = f"jiuwen-memory-{install.install_id[:8]}"
        if any(item.get("id") != plugin_id or not _owned_plugin(item, install) for item in matches):
            raise HostConfigConflict("another Jiuwen Memory entry already uses this DSH profile")
        if len(matches) > 1:
            raise HostConfigConflict("multiple Jiuwen Memory entries use this DSH profile")

    def merge(self, install: HostInstall) -> list[EntryRef]:
        files = self._profile_files(install.profile)
        lock_path = dsh_home() / "jiuwen-memory-mcp"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with _dsh_lock(lock_path):
            entries = []
            originals = []
            try:
                for profile, path in files:
                    original = path.read_bytes() if path.exists() else None
                    entry = self._merge_profile(
                        install, profile, path, original,
                        lock_path.with_name(lock_path.name + ".lock"),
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

    def _merge_profile(self, install, profile, path, original, lock_path) -> EntryRef:
        created = original is None
        try:
            data = yaml.safe_load(original) if original is not None else []
        except yaml.YAMLError as exc:
            raise ValueError(f"{path}: invalid YAML: {exc}") from exc
        if data is None:
            data = []
        if not isinstance(data, list):
            raise ValueError(f"{path}: DSH patch must be a list of plugin entries")
        self._check_owner(data, install)
        plugin = self._entry(install)
        our_id = plugin["id"]
        patches = _without_plugin(data, install, merging=True)
        # A top-level id only overrides an existing entry. DSH mounts new plugins via insert.
        patches.append({"insert": [plugin]})
        created_profile = not path.parent.exists()
        try:
            _write_patches(path, patches)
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
            },
            raw=install.install_id,
            layer="mcp",
            created_file=created,
            snapshots=(
                FileSnapshot(
                    path,
                    original.decode("utf-8") if original is not None else None,
                    read_text(path) or "",
                    lock_path,
                ),
            ),
            restore_side_effects=created_profile,
        )

    def verify(self, install: HostInstall) -> bool:
        try:
            files = self._profile_files(install.profile)
        except ValueError:
            return False
        our_id = f"jiuwen-memory-{install.install_id[:8]}"
        for _profile, path in files:
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or []
            except (OSError, yaml.YAMLError):
                return False
            if not isinstance(data, list):
                return False
            entries = []
            for patch in data:
                if not isinstance(patch, dict) or patch.get("id"):
                    continue
                items = patch.get("insert")
                if not isinstance(items, list):
                    continue
                entries.extend(
                    item for item in items if isinstance(item, dict) and item.get("id") == our_id
                )
            if len(entries) != 1:
                return False
            entry = entries[0]
            if entry.get("name") != MCP_PLUGIN or entry.get("disabled"):
                return False
            config = entry.get("config")
            if not (install.matches_mcp_server(config) and config.get("transport") == "stdio"
                    and config.get("serverName") == "jiuwen-memory"):
                return False
        return True

    @staticmethod
    def rollback(install: HostInstall, entries: list[EntryRef]) -> list[EntryRef]:
        if not entries:
            return []
        # Each path was recorded as <DSH_HOME>/profiles/<name>/cordis.patch.yml.
        if not any(entry.path.exists() for entry in entries):
            for entry in entries:
                DshMcpWriter._remove_created_profile(entry)
            return []
        with _dsh_lock(entries[0].path.parents[2] / "jiuwen-memory-mcp"):
            return DshMcpWriter._rollback_entries(install, entries)

    @staticmethod
    def _remove_created_profile(entry: EntryRef) -> None:
        if (entry.value or {}).get("created_profile"):
            with suppress(OSError):
                entry.path.parent.rmdir()

    @staticmethod
    def _rollback_entries(install: HostInstall, entries: list[EntryRef]) -> list[EntryRef]:
        kept: list[EntryRef] = []
        for entry in entries:
            path = entry.path
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or []
            except FileNotFoundError:
                DshMcpWriter._remove_created_profile(entry)
                continue
            except (OSError, yaml.YAMLError):
                kept.append(entry)
                continue
            if not isinstance(data, list):
                kept.append(entry)
                continue
            kept_data = _without_plugin(data, install, (entry.value or {}).get("entry"))
            if kept_data == data:
                kept.append(entry)
                continue
            if entry.created_file and not kept_data:
                path.unlink(missing_ok=True)
                DshMcpWriter._remove_created_profile(entry)
                continue
            _write_patches(path, kept_data)
        return kept
