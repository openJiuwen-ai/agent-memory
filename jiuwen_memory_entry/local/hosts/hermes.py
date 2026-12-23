# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Hermes host writer: MCP config plus an optional MemoryProvider plugin."""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import sys
import tempfile
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

from jiuwen_memory_entry.local.hosts import (
    EntryRef,
    HookIdentity,
    HostConfigConflict,
    HostInstall,
    LegacyHostConfigConflict,
    PartialHostWriteError,
    ReplacementItem,
    atomic_host_text,
    configured_host_home,
    replacement_allowed,
)
from jiuwen_memory_entry.local.hosts.transaction import FileSnapshot, read_text
from jiuwen_memory_entry.local.locks import _retry_busy_file, _retryable_contention, file_lock

if TYPE_CHECKING:
    from jiuwen_memory_entry.local.install import Installation

logger = logging.getLogger(__name__)

PROVIDER = "jiuwen_memory"
SERVER = "jiuwen-memory"
_PLUGIN_RECEIPT = ".jiuwen-memory-managed"


def hermes_home() -> Path:
    configured = configured_host_home("JIUWEN_HERMES_HOME")
    if configured:
        return Path(configured).expanduser()
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "").strip()
        if local:
            return Path(local).expanduser() / "hermes"
    return Path.home() / ".hermes"


def _is_root_profile(profile: str) -> bool:
    """The root Hermes instance is addressed as ``""`` or ``"default"``."""
    return not profile or profile == "default"


def _config_path(install: HostInstall) -> Path:
    base = install.config_root or hermes_home()
    if not _is_root_profile(install.profile):
        return base / "profiles" / install.profile / "config.yaml"
    return base / "config.yaml"


def _plugin_source() -> Path:
    # jiuwen_memory_adapter/hermes is shipped next to the entry package.
    return Path(__file__).resolve().parents[3] / "jiuwen_memory_adapter" / "hermes"


def _confirmed_hooks(
    install: HostInstall,
    conflicts: tuple[ReplacementItem, ...],
    path: Path,
) -> bool:
    approved = any(item.layer == "hook" for item in install.replacements)
    if approved and not conflicts:
        raise HostConfigConflict(
            f"{path}: existing Hermes hook configuration changed; review the replacement again"
        )
    replace_hooks = replacement_allowed(install, "hook", conflicts)
    if conflicts and not replace_hooks and install.require_replacement_confirmation:
        raise HostConfigConflict(
            f"{path}: existing Hermes Jiuwen Memory hooks require confirmation"
        )
    return replace_hooks


def _mcp_config(install: HostInstall, path: Path, content: str | None) -> tuple[dict, str, dict]:
    try:
        data = yaml.safe_load(content) if content is not None else None
    except yaml.YAMLError as exc:
        raise ValueError(f"{path}: invalid YAML: {exc}") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: configuration must be an object")
    key = "mcpServers" if "mcpServers" in data and "mcp_servers" not in data else "mcp_servers"
    servers = data.get(key, {})
    if not isinstance(servers, dict):
        raise ValueError(f"{path}: '{key}' is not an object")
    if "mcp_servers" in data and "mcpServers" in data:
        alternate = data["mcpServers"]
        if not isinstance(alternate, dict) or SERVER in alternate:
            raise HostConfigConflict(f"{path}: ambiguous Hermes MCP configuration")
        install.check_server_name(alternate, SERVER)
    install.check_server_name(servers, SERVER)
    return data, key, servers


class HermesMcpWriter:
    """Required MCP layer under ``mcp_servers`` (per profile when requested)."""

    requires_plugin = False

    @staticmethod
    def _current_entry(install: HostInstall) -> tuple[bool, object]:
        path = _config_path(install)
        _, _, servers = _mcp_config(install, path, read_text(path))
        if SERVER not in servers:
            return False, None
        return True, servers[SERVER]

    @staticmethod
    def replacement_conflicts(install: HostInstall) -> tuple[ReplacementItem, ...]:
        present, value = HermesMcpWriter._current_entry(install)
        if not present or install.stale_mcp_install_id(value):
            return ()
        return (ReplacementItem("mcp", str(_config_path(install)), SERVER, value),)

    @staticmethod
    def recoverable_install_ids(install: HostInstall) -> tuple[str, ...]:
        _present, value = HermesMcpWriter._current_entry(install)
        stale_id = install.stale_mcp_install_id(value)
        return (stale_id,) if stale_id else ()

    @staticmethod
    def merge(install: HostInstall) -> list[EntryRef]:
        path = _config_path(install)
        path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(
            path.with_name("config.yaml.lock"),
            timeout=10.0,
            conflict_message="another process is modifying the Hermes config",
        ):
            before = read_text(path)
            created = before is None
            data, key, servers = _mcp_config(install, path, before)
            data[key] = servers
            launch = install.mcp_server()
            current_replacements = (
                (ReplacementItem("mcp", str(path), SERVER, servers[SERVER]),)
                if SERVER in servers
                else ()
            )
            replace_mcp = replacement_allowed(install, "mcp", current_replacements)
            previous_install_id = install.stale_mcp_install_id(servers.get(SERVER))
            if SERVER in servers and not replace_mcp and not previous_install_id:
                if not install.owned_mcp_server(servers[SERVER]):
                    if install.legacy_mcp_without_home(servers[SERVER]):
                        raise LegacyHostConfigConflict()
                    raise HostConfigConflict(
                        f"{path}: the existing jiuwen-memory server was modified"
                    )
            if servers.get(SERVER) != launch:
                servers[SERVER] = launch
                atomic_host_text(path, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
            after = read_text(path) or ""
        snapshot = FileSnapshot(path, before, after, path.with_name("config.yaml.lock"))
        return [
            EntryRef(
                path=path, section=f"{key}.jiuwen-memory",
                value={
                    "install_id": install.install_id,
                    "entry": launch,
                    **({"previous_install_id": previous_install_id} if previous_install_id else {}),
                },
                raw=install.install_id,
                layer="mcp", created_file=created,
                snapshots=(snapshot,),
            )
        ]

    @staticmethod
    def verify(install: HostInstall) -> bool:
        path = _config_path(install)
        try:
            if not path.is_file():
                return False
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return False
        if not isinstance(data, dict):
            return False
        servers = data.get("mcp_servers")
        if not isinstance(servers, dict):
            servers = data.get("mcpServers")
        return isinstance(servers, dict) and install.matches_mcp_server(servers.get(SERVER))

    @staticmethod
    @_retry_busy_file
    def rollback(install: HostInstall, entries: list[EntryRef]) -> list[EntryRef]:
        if not entries:
            return []
        path = entries[0].path
        if not path.exists():
            return []
        with file_lock(
            path.with_name("config.yaml.lock"),
            timeout=10.0,
            conflict_message="another process is modifying the Hermes config",
        ):
            try:
                data, _, servers = _mcp_config(install, path, path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return []
            except (OSError, ValueError) as exc:
                if _retryable_contention(exc):
                    raise
                return list(entries)
            if SERVER not in servers:
                return []
            if not install.owned_mcp_server(
                servers.get(SERVER), (entries[0].value or {}).get("entry")
            ):
                return list(entries)
            servers.pop(SERVER, None)
            no_other_servers = set(data) <= {"mcp_servers", "mcpServers"} and not any(data.values())
            if entries[0].created_file and no_other_servers:
                path.unlink(missing_ok=True)
                return []
            atomic_host_text(path, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
            return []


class HermesHookWriter:
    """Optional MemoryProvider plugin; enabling replaces any existing provider."""

    requires_plugin = True
    unavailable_code = ""

    @staticmethod
    def available(install: HostInstall | None = None) -> bool:
        return True

    @staticmethod
    def _memory_settings(install: HostInstall) -> dict:
        path = _config_path(install)
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return {}
        memory = data.get("memory") if isinstance(data, dict) else None
        return memory if isinstance(memory, dict) else {}

    def preflight(self, install: HostInstall) -> list[str]:
        current = str(self._memory_settings(install).get("provider") or "")
        messages = [f"will install the Hermes MemoryProvider plugin into {hermes_home()}"]
        if current and current != PROVIDER:
            messages.append(f"will replace the existing memory provider {current!r}")
        return messages

    @staticmethod
    def _provider_item(path: Path, memory: dict) -> ReplacementItem:
        return ReplacementItem(
            "hook",
            str(path),
            "memory.provider",
            {
                "provider": str(memory.get("provider") or ""),
                "install_id": str(memory.get("install_id") or ""),
                "profile": memory.get("profile", ""),
            },
            action="remove",
        )

    @staticmethod
    def _replacement_conflicts(
        install: HostInstall, *, include_recoverable: bool = False
    ) -> tuple[ReplacementItem, ...]:
        items: list[ReplacementItem] = []
        path = _config_path(install)
        memory = HermesHookWriter._memory_settings(install)
        provider = str(memory.get("provider") or "")
        install_id = str(memory.get("install_id") or "")
        provider_is_current = (
            provider == PROVIDER and install_id in install.current_install_ids
        )
        provider_is_recoverable = (
            provider == PROVIDER and install_id in install.recoverable_install_ids
        )
        hide_recoverable = provider_is_recoverable and not include_recoverable
        if (
            provider == PROVIDER
            and install_id not in install.current_install_ids
            and not hide_recoverable
        ):
            items.append(HermesHookWriter._provider_item(path, memory))
        plugin = hermes_home() / "plugins" / PROVIDER
        plugin_state = _plugin_observation(plugin)
        provider_is_exclusive = not _other_profile_uses_provider(
            install, hermes_home()
        )
        plugin_conflict = (
            plugin_state is not None
            and not provider_is_current
            and not hide_recoverable
        )
        if plugin_conflict and provider_is_exclusive:
            items.append(
                ReplacementItem(
                    "hook",
                    str(plugin),
                    PROVIDER,
                    {"managed": True, **plugin_state},
                    action="remove",
                )
            )
        return tuple(items)

    @staticmethod
    def replacement_conflicts(install: HostInstall) -> tuple[ReplacementItem, ...]:
        return HermesHookWriter._replacement_conflicts(install)

    @staticmethod
    def merge(install: HostInstall) -> list[EntryRef]:
        path = _config_path(install)
        path.parent.mkdir(parents=True, exist_ok=True)
        target = hermes_home() / "plugins" / PROVIDER
        if not install.hooks_enabled:
            return HermesHookWriter._cleanup(install)
        with _plugin_lock(target):
            conflicts = HermesHookWriter.replacement_conflicts(install)
            _confirmed_hooks(install, conflicts, path)
            plugin_existed = target.exists()
            with _installed_plugin(
                target, retain_previous=bool(install.replacements),
            ) as (managed, backup, identity, published):
                provider = HermesHookWriter._enable_profile(
                    install, path, conflicts
                )
            plugin = EntryRef(
                path=target,
                section="plugin",
                value={"managed": managed, "preexisting": plugin_existed},
                raw=PROVIDER,
                layer="hook",
                restore_side_effects=True,
            )
            if backup:
                plugin.value["_transaction_backup"] = backup
            if identity is not None:
                plugin.value["digest"] = identity[2]
                plugin.value["receipt"] = identity[3]
                plugin.value["_transaction_identity"] = identity
            plugin.value["_transaction_published"] = published
        return [provider, plugin]

    @staticmethod
    def _cleanup(install: HostInstall) -> list[EntryRef]:
        path = _config_path(install)
        target = hermes_home() / "plugins" / PROVIDER
        with _plugin_lock(target):
            conflicts = HermesHookWriter.replacement_conflicts(install)
            _confirmed_hooks(install, conflicts, path)
            cleanup = HermesHookWriter._replacement_conflicts(
                install, include_recoverable=True
            )
            if not cleanup:
                return []
            return HermesHookWriter._cleanup_locked(install, cleanup)

    @staticmethod
    def _cleanup_locked(
        install: HostInstall, conflicts: tuple[ReplacementItem, ...]
    ) -> list[EntryRef]:
        path = _config_path(install)
        provider_item = next(
            (item for item in conflicts if item.name == "memory.provider"), None
        )
        entries: list[EntryRef] = []
        if provider_item is not None:
            with file_lock(
                path.with_name("config.yaml.lock"),
                timeout=10.0,
                conflict_message="another process is modifying the Hermes config",
            ):
                before = read_text(path)
                try:
                    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                except FileNotFoundError:
                    data = {}
                except yaml.YAMLError as exc:
                    raise ValueError(f"{path}: invalid YAML: {exc}") from exc
                if not isinstance(data, dict):
                    raise ValueError(f"{path}: configuration must be an object")
                memory = data.get("memory")
                if not isinstance(memory, dict):
                    raise HostConfigConflict(
                        f"{path}: Hermes memory provider changed; review the replacement again"
                    )
                current = HermesHookWriter._provider_item(path, memory)
                if current != provider_item:
                    raise HostConfigConflict(
                        f"{path}: Hermes memory provider changed; review the replacement again"
                    )
                for field in ("provider", "install_id", "profile"):
                    memory.pop(field, None)
                if not memory:
                    data.pop("memory", None)
                after = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
                provider_entry = EntryRef(
                    path=path,
                    section="memory.provider",
                    value=provider_item.value,
                    raw=PROVIDER,
                    layer="hook",
                    snapshots=(
                        FileSnapshot(
                            path,
                            before,
                            after,
                            path.with_name("config.yaml.lock"),
                        ),
                    ),
                    record=False,
                )
                try:
                    atomic_host_text(path, after)
                except Exception as exc:
                    raise PartialHostWriteError(
                        f"{path}: could not remove the Hermes memory provider", [provider_entry]
                    ) from exc
            entries.append(provider_entry)
        plugin_item = next(
            (item for item in conflicts if item.name == PROVIDER), None
        )
        try:
            if plugin_item is not None:
                target = Path(plugin_item.path)
                current = _plugin_observation(target)
                expected = plugin_item.value
                unchanged = (
                    current is not None
                    and isinstance(expected, dict)
                    and current.get("digest") == expected.get("digest")
                    and current.get("receipt") == expected.get("receipt")
                )
                if not unchanged:
                    raise HostConfigConflict(
                        f"{target}: Hermes plugin changed; review the replacement again"
                    )
                if not _other_profile_uses_provider(
                    install, hermes_home()
                ):
                    backup = None
                    if install.replacements:
                        backup = _backup_plugin(target)
                    entries.append(
                        EntryRef(
                            path=target,
                            section="plugin",
                            value={
                                "managed": True,
                                "replacement_cleanup": True,
                                "digest": current["digest"],
                                "receipt": current["receipt"],
                                **({"_transaction_backup": backup} if backup else {}),
                            },
                            raw=PROVIDER,
                            layer="hook",
                            restore_side_effects=True,
                            record=False,
                        )
                    )
                    if backup is None:
                        shutil.rmtree(target)
        except PartialHostWriteError:
            raise
        except Exception as exc:
            if entries:
                raise PartialHostWriteError(
                    "could not complete the Hermes hook replacement", entries
                ) from exc
            raise
        return entries

    @staticmethod
    def _enable_profile(
        install,
        path,
        approved: tuple[ReplacementItem, ...],
    ):
        with file_lock(
            path.with_name("config.yaml.lock"),
            timeout=10.0,
            conflict_message="another process is modifying the Hermes config",
        ):
            before = read_text(path)
            created_file = False
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except FileNotFoundError:
                data = {}
                created_file = True
            except yaml.YAMLError as exc:
                raise ValueError(f"{path}: invalid YAML: {exc}") from exc
            if not isinstance(data, dict):
                raise ValueError(f"{path}: configuration must be an object")
            created_memory = "memory" not in data
            memory = data.setdefault("memory", {})
            if not isinstance(memory, dict):
                raise ValueError(f"{path}: 'memory' is not an object")
            current_item = HermesHookWriter._provider_item(path, memory)
            planned_provider = next(
                (
                    item for item in approved
                    if item.name == "memory.provider"
                ),
                None,
            )
            current_provider = (
                current_item
                if memory.get("provider") == PROVIDER
                else None
            )
            if current_provider != planned_provider:
                recoverable_provider = (
                    planned_provider is None
                    and current_provider is not None
                    and str(current_provider.value.get("install_id") or "")
                    in install.recoverable_install_ids
                )
                if not recoverable_provider:
                    raise HostConfigConflict(
                        f"{path}: Hermes memory provider changed; review the replacement again"
                    )
            if current_provider is not None:
                previous = ""
                previous_install = ""
                previous_profile = ""
            else:
                previous = memory.get("provider", "")
                previous_install = memory.get("install_id", "")
                previous_profile = memory.get("profile", "")
            memory["provider"] = PROVIDER
            memory["install_id"] = install.install_id
            memory["profile"] = install.profile
            after = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
            snapshot = FileSnapshot(path, before, after, path.with_name("config.yaml.lock"))
            entry = EntryRef(
                path=path,
                section="memory.provider",
                value={
                    "previous": previous,
                    "previous_install_id": previous_install,
                    "previous_profile": previous_profile,
                    "new_parent": created_memory,
                    "installed": PROVIDER,
                },
                raw=PROVIDER,
                layer="hook",
                created_file=created_file,
                snapshots=(snapshot,),
            )
            try:
                atomic_host_text(path, after)
            except Exception as exc:
                raise PartialHostWriteError(
                    f"{path}: could not update the Hermes memory provider", [entry]
                ) from exc
        return entry

    def verify(self, install: HostInstall) -> bool:
        memory = self._memory_settings(install)
        if install.hooks_enabled:
            return (
                memory.get("provider") == PROVIDER
                and str(memory.get("install_id") or "") == install.install_id
                and (hermes_home() / "plugins" / PROVIDER).is_dir()
            )
        return memory.get("provider") != PROVIDER

    @staticmethod
    def refresh(
        install: HostInstall, known_install_ids: frozenset[str],
    ) -> tuple[str, str, HookIdentity | None]:
        """Replace only this service's unchanged shared plugin without re-enabling it."""
        base = hermes_home()
        target = base / "plugins" / PROVIDER
        source = _plugin_source()
        memory = HermesHookWriter._memory_settings(install)
        with _plugin_lock(target):
            if not target.exists() and not target.is_symlink():
                recovery = _recover_interrupted_plugin_swap(install, target, memory)
                if recovery:
                    return "blocked", recovery, None
            if not _managed_plugin_for_install(install, target, memory):
                return "blocked", "hook ownership is unknown", None
            conflict = _plugin_conflict_reason(base, known_install_ids)
            if conflict:
                return "blocked", conflict, None
            if not _plugin_unchanged(target):
                return "blocked", "hook was modified", None
            if _plugin_digest(source) == _plugin_digest(target):
                return "unchanged", "", _plugin_identity(target)
            with _installed_plugin(target) as (managed, _backup, identity, _published):
                if not managed:
                    return "blocked", "hook ownership is unknown", None
                if identity is None:
                    return "blocked", "hook identity is unavailable", None
        return "updated", "", identity

    @staticmethod
    def rollback(install: HostInstall, entries: list[EntryRef]) -> list[EntryRef]:
        if not entries:
            return []
        cleanup = [
            entry for entry in entries
            if (entry.value or {}).get("replacement_cleanup")
        ]
        kept: list[EntryRef] = []
        for entry in cleanup:
            target = entry.path
            backup = (entry.value or {}).get("_transaction_backup")
            with _plugin_lock(target):
                if backup:
                    if not _restore_plugin(target, Path(backup)):
                        kept.append(entry)
                    continue
                if not target.exists():
                    with _installed_plugin(target):
                        pass
        remaining = [entry for entry in entries if entry not in cleanup]
        if not remaining:
            return kept
        installed = next((entry for entry in remaining if entry.section == "plugin"), None)
        plugin = installed.path if installed else None
        lock = _plugin_lock(plugin) if plugin and plugin.parent.is_dir() else nullcontext()
        with lock:
            for entry in remaining:
                if entry.section == "memory.provider" and not _restore_provider(install, entry):
                    kept.append(entry)
            if installed and (installed.value or {}).get("_transaction_backup"):
                backup = Path(installed.value["_transaction_backup"])
                identity = (installed.value or {}).get("_transaction_identity")
                other_profile = _other_profile_uses_provider(install, hermes_home())
                if other_profile or not _restore_plugin(plugin, backup, identity):
                    if installed not in kept:
                        kept.append(installed)
                return kept
            if plugin is not None and not kept:
                identity = (installed.value or {}).get("_transaction_identity")
                published = bool((installed.value or {}).get("_transaction_published"))
                preserved = _rollback_installed_plugin(
                    install, installed, identity, published
                )
                if preserved and installed not in kept:
                    kept.append(installed)
            return kept


    @staticmethod
    def finalize(entries: list[EntryRef]) -> None:
        """Discard plugin backups only after the connection record is committed."""
        for entry in entries:
            backup = (entry.value or {}).get("_transaction_backup")
            if not backup:
                continue
            try:
                shutil.rmtree(backup)
            except OSError as exc:
                logger.warning("could not remove Hermes plugin backup %s: %s", backup, exc)


def _plugin_lock(target):
    target.parent.mkdir(parents=True, exist_ok=True)
    return file_lock(
        target.with_suffix(".lock"),
        timeout=10,
        conflict_message="another Hermes profile is updating the plugin",
    )


def _restore_provider(install, entry):
    path = entry.path
    if not path.exists():
        return True
    with file_lock(
        path.with_name("config.yaml.lock"),
        timeout=10,
        conflict_message="another process is modifying the Hermes config",
    ):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return False
        memory = data.get("memory") if isinstance(data, dict) else None
        if not isinstance(memory, dict) or memory.get("install_id") != install.install_id:
            return False
        if memory.get("provider") != PROVIDER or memory.get("profile", "") != install.profile:
            return False
        for field, source in (
            ("provider", "previous"),
            ("install_id", "previous_install_id"),
            ("profile", "previous_profile"),
        ):
            previous = entry.value.get(source, "")
            if previous != "":
                memory[field] = previous
            else:
                memory.pop(field, None)
        if not memory and entry.value.get("new_parent"):
            del data["memory"]
        if entry.created_file and not data:
            path.unlink(missing_ok=True)
        else:
            atomic_host_text(path, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    return True


def _plugin_observation(directory: Path) -> dict[str, str] | None:
    marker = directory / _PLUGIN_RECEIPT
    if directory.is_symlink() or not directory.is_dir():
        return None
    if marker.is_symlink() or not marker.is_file():
        return None
    try:
        receipt = marker.read_text(encoding="ascii")
        digest = _plugin_digest(directory)
    except (OSError, UnicodeError):
        return None
    if not receipt or not digest:
        return None
    return {
        "digest": digest,
        "receipt": hashlib.sha256(receipt.encode("ascii")).hexdigest(),
    }


def _plugin_identity(directory: Path) -> tuple[int, int, str, str] | None:
    observation = _plugin_observation(directory)
    if observation is None:
        return None
    try:
        metadata = directory.stat()
    except OSError:
        return None
    return (
        metadata.st_dev,
        metadata.st_ino,
        observation["digest"],
        observation["receipt"],
    )


def _plugin_identity_matches(directory: Path, expected: object) -> bool:
    if not isinstance(expected, (tuple, list)):
        return False
    current = _plugin_identity(directory)
    return current is not None and current == tuple(expected)


def _preserve_plugin_backup(
    exc: BaseException, directory: Path, reason: object
) -> None:
    message = (
        f"could not restore the Hermes plugin completely; backup retained at {directory}: "
        f"{reason}"
    )
    exc.add_note(message)
    logger.warning(message)


def _rollback_installed_plugin(
    install: HostInstall,
    entry: EntryRef,
    identity: object,
    published: bool,
) -> bool:
    value = entry.value if isinstance(entry.value, dict) else {}
    plugin = entry.path
    if not plugin.exists():
        return False
    if not value.get("managed", True):
        return False
    if identity is None:
        if install.hooks_enabled and value.get("preexisting"):
            return False
        if _plugin_unchanged(plugin) and not _other_profile_uses_provider(
            install, plugin.parent.parent
        ):
            shutil.rmtree(plugin)
            return False
        return bool(install.hooks_enabled or value.get("preexisting"))
    if not published:
        return False
    if _other_profile_uses_provider(install, plugin.parent.parent):
        return True
    if not _plugin_identity_matches(plugin, identity):
        logger.warning(
            "kept changed Hermes plugin at %s during rollback; it no longer matches "
            "the directory published by this connection",
            plugin,
        )
        return True
    shutil.rmtree(plugin)
    return False


def _plugin_digest(directory: Path) -> str:
    digest = hashlib.sha256()
    for item in sorted(directory.rglob("*")):
        relative = item.relative_to(directory)
        if item.is_symlink():
            return ""
        if item.is_dir() or relative.parts == (_PLUGIN_RECEIPT,):
            continue
        if "__pycache__" in relative.parts and item.suffix == ".pyc":
            continue
        digest.update(relative.as_posix().encode() + bytes(1))
        digest.update(hashlib.sha256(item.read_bytes()).digest())
    return digest.hexdigest()


def _plugin_unchanged(plugin):
    marker = plugin / _PLUGIN_RECEIPT
    if plugin.is_symlink():
        return False
    try:
        expected = (
            marker.read_text(encoding="ascii")
            if marker.is_file()
            else _plugin_digest(_plugin_source())
        )
        return bool(expected) and expected == _plugin_digest(plugin)
    except (OSError, UnicodeError):
        return False


def _managed_plugin_for_install(
    install: HostInstall, target: Path, memory: dict,
) -> bool:
    if not target.is_dir() or target.is_symlink():
        return False
    if not (target / _PLUGIN_RECEIPT).is_file():
        return False
    if memory.get("provider") != PROVIDER:
        return False
    return str(memory.get("install_id") or "") == install.install_id


def _plain_directory(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def _recover_interrupted_plugin_swap(
    install: HostInstall, target: Path, memory: dict,
) -> str:
    """Restore the previous plugin left in a durable swap directory before a retry."""
    if target.exists() or target.is_symlink():
        return ""
    candidates = []
    for directory in target.parent.parent.glob(".jiuwen-memory-plugin-*"):
        if not _plain_directory(directory):
            continue
        old = directory / "old"
        staged = directory / "new"
        if not _plain_directory(old) or not _plain_directory(staged):
            continue
        candidates.append((directory, old))
    if not candidates:
        return ""
    if len(candidates) != 1:
        return "interrupted hook replacement is ambiguous"
    directory, old = candidates[0]
    if not _managed_plugin_for_install(install, old, memory):
        return "interrupted hook replacement ownership is unknown"
    try:
        old.rename(target)
    except OSError:
        return "interrupted hook replacement could not be restored"
    try:
        shutil.rmtree(directory)
    except OSError as exc:
        logger.warning("could not remove recovered Hermes plugin swap directory %s: %s",
                       directory, exc)
    return ""


@contextmanager
def _installed_plugin(target, *, retain_previous=False):
    source = _plugin_source()
    existing = target.exists()
    if existing:
        if not target.is_dir():
            raise HostConfigConflict(f"{target} is not a plugin directory")
        marker = target / _PLUGIN_RECEIPT
        if not marker.is_file():
            yield False, None, None, False  # The user installed this copy.
            return
        unchanged = _plugin_unchanged(target)
        if not unchanged or marker.read_text(encoding="ascii") == _plugin_digest(source):
            identity = _plugin_identity(target) if unchanged else None
            yield True, None, identity, False
            return
    # Keep the previous managed version until the profile points at the complete new copy.
    directory = Path(tempfile.mkdtemp(prefix=".jiuwen-memory-plugin-", dir=target.parent.parent))
    staged = directory / "new"
    previous = directory / "old"
    completed = False
    old_moved = False
    preserve = False
    identity = None
    published = False
    try:
        shutil.copytree(source, staged, ignore=shutil.ignore_patterns("__pycache__"))
        (staged / _PLUGIN_RECEIPT).write_text(_plugin_digest(staged), encoding="ascii")
        try:
            if existing:
                target.rename(previous)
                old_moved = True
            staged.rename(target)
            published = True
            identity = _plugin_identity(target)
            yield True, str(directory) if retain_previous else None, identity, published
            completed = True
        except BaseException as exc:
            try:
                if identity is not None:
                    if not _plugin_identity_matches(target, identity):
                        raise OSError(
                            "published Hermes plugin changed during rollback"
                        ) from exc
                    if target.exists():
                        shutil.rmtree(target)
                if old_moved:
                    previous.rename(target)
            except BaseException as rollback_error:
                preserve = True
                _preserve_plugin_backup(exc, directory, rollback_error)
            raise
    finally:
        if not preserve and (not retain_previous or not completed):
            shutil.rmtree(directory)


def _backup_plugin(target: Path) -> str:
    directory = Path(tempfile.mkdtemp(prefix=".jiuwen-memory-plugin-", dir=target.parent.parent))
    try:
        target.rename(directory / "old")
    except BaseException:
        shutil.rmtree(directory)
        raise
    return str(directory)


def _restore_plugin(target: Path, backup: Path, identity: object = None) -> bool:
    previous = backup / "old"
    try:
        if target.exists():
            if identity is None or not _plugin_identity_matches(target, identity):
                return False
            shutil.rmtree(target)
        if previous.exists():
            previous.rename(target)
    except OSError:
        return False
    try:
        shutil.rmtree(backup)
    except OSError as exc:
        logger.warning("could not remove restored Hermes plugin backup %s: %s", backup, exc)
    return True


def _config_uses_provider(path: Path) -> bool:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return False
    memory = data.get("memory") if isinstance(data, dict) else None
    return isinstance(memory, dict) and memory.get("provider") == PROVIDER


def _other_profile_uses_provider(current: HostInstall, base: Path) -> bool:
    current_is_root = _is_root_profile(current.profile)
    if not current_is_root and _config_uses_provider(base / "config.yaml"):
        return True
    profiles = base / "profiles"
    if not profiles.is_dir():
        return False
    for config in profiles.glob("*/config.yaml"):
        name = config.parent.name
        if current_is_root and _is_root_profile(name):
            continue
        if not current_is_root and name == current.profile:
            continue
        if _config_uses_provider(config):
            return True
    return False


def _plugin_conflict_reason(base: Path, known_install_ids: frozenset[str]) -> str:
    configs = [base / "config.yaml"]
    profiles = base / "profiles"
    if profiles.is_dir():
        try:
            configs.extend(
                configs_parent / "config.yaml"
                for configs_parent in profiles.iterdir()
                if configs_parent.is_dir()
            )
        except OSError:
            return "hook ownership is unknown"
    for config in configs:
        try:
            data = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
        except FileNotFoundError:
            continue
        except (OSError, yaml.YAMLError):
            return "hook ownership is unknown"
        if not isinstance(data, dict):
            return "hook ownership is unknown"
        memory = data.get("memory") if isinstance(data, dict) else None
        if not isinstance(memory, dict) or memory.get("provider") != PROVIDER:
            continue
        if str(memory.get("install_id") or "") not in known_install_ids:
            return "hook is shared with another service"
    return ""


def refresh_hook(
    install: Installation,
    host_install: HostInstall,
    known_install_ids: frozenset[str],
) -> tuple[str, str, HookIdentity | None]:
    """Refresh only the managed Hermes hook layer recorded for this install."""
    managed = any(
        entry.get("layer") == "hook"
        and entry.get("section") == "plugin"
        and isinstance(entry.get("value"), dict)
        and entry["value"].get("managed") is True
        for entry in install.entries
    )
    provider = any(
        entry.get("layer") == "hook" and entry.get("section") == "memory.provider"
        for entry in install.entries
    )
    if not (managed and provider):
        return "unchanged", "", None
    return HermesHookWriter.refresh(host_install, known_install_ids)
