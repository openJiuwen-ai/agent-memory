# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Hermes host writer: MCP config plus an optional MemoryProvider plugin."""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
from contextlib import contextmanager, nullcontext
from pathlib import Path

import yaml

from jiuwen_memory_entry.local.hosts import (
    EntryRef,
    HostConfigConflict,
    HostInstall,
    LegacyHostConfigConflict,
    atomic_host_text,
    configured_host_home,
)
from jiuwen_memory_entry.local.hosts.transaction import FileSnapshot, read_text
from jiuwen_memory_entry.local.locks import file_lock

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
    base = hermes_home()
    if not _is_root_profile(install.profile):
        return base / "profiles" / install.profile / "config.yaml"
    return base / "config.yaml"


def _plugin_source() -> Path:
    # jiuwen_memory_adapter/hermes is shipped next to the entry package.
    return Path(__file__).resolve().parents[3] / "jiuwen_memory_adapter" / "hermes"


class HermesMcpWriter:
    """Required MCP layer under ``mcp_servers`` (per profile when requested)."""

    requires_plugin = False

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
            created = not path.exists()
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except FileNotFoundError:
                data = {}
            except yaml.YAMLError as exc:
                raise ValueError(f"{path}: invalid YAML: {exc}") from exc
            if not isinstance(data, dict):
                raise ValueError(f"{path}: configuration must be an object")
            key = (
                "mcpServers"
                if "mcpServers" in data and "mcp_servers" not in data
                else "mcp_servers"
            )
            servers = data.setdefault(key, {})
            if not isinstance(servers, dict):
                raise ValueError(f"{path}: '{key}' is not an object")
            launch = install.mcp_server()
            previous_install_id = install.stale_mcp_install_id(servers.get(SERVER))
            if (
                SERVER in servers
                and not install.owned_mcp_server(servers[SERVER])
                and not previous_install_id
            ):
                if install.legacy_mcp_without_home(servers[SERVER]):
                    raise LegacyHostConfigConflict()
                raise HostConfigConflict(f"{path}: the existing jiuwen-memory server was modified")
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
        try:
            data = yaml.safe_load(_config_path(install).read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return False
        if not isinstance(data, dict):
            return False
        servers = data.get("mcp_servers")
        if not isinstance(servers, dict):
            servers = data.get("mcpServers")
        return isinstance(servers, dict) and install.matches_mcp_server(servers.get(SERVER))

    @staticmethod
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
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError):
                return list(entries)
            key = (
                "mcpServers"
                if isinstance(data, dict) and "mcpServers" in data and "mcp_servers" not in data
                else "mcp_servers"
            )
            servers = data.get(key) if isinstance(data, dict) else None
            entry = servers.get(SERVER) if isinstance(servers, dict) else None
            if not install.owned_mcp_server(
                entry, (entries[0].value or {}).get("entry")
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

    @staticmethod
    def available() -> bool:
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
    def merge(install: HostInstall) -> list[EntryRef]:
        path = _config_path(install)
        path.parent.mkdir(parents=True, exist_ok=True)
        target = hermes_home() / "plugins" / PROVIDER
        with _plugin_lock(target), _installed_plugin(target) as managed:
            provider = HermesHookWriter._enable_profile(install, path)
            plugin = EntryRef(
                path=target,
                section="plugin",
                value={"managed": managed},
                raw=PROVIDER,
                layer="hook",
            )
        return [provider, plugin]

    @staticmethod
    def _enable_profile(install, path):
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
            previous = memory.get("provider", "")
            previous_install = memory.get("install_id", "")
            previous_profile = memory.get("profile", "")
            memory["provider"] = PROVIDER
            memory["install_id"] = install.install_id
            memory["profile"] = install.profile
            atomic_host_text(path, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
            after = read_text(path) or ""
        snapshot = FileSnapshot(path, before, after, path.with_name("config.yaml.lock"))
        return EntryRef(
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

    def verify(self, install: HostInstall) -> bool:
        memory = self._memory_settings(install)
        return (
            memory.get("provider") == PROVIDER
            and str(memory.get("install_id") or "") == install.install_id
            and (hermes_home() / "plugins" / PROVIDER).is_dir()
        )

    @staticmethod
    def rollback(install: HostInstall, entries: list[EntryRef]) -> list[EntryRef]:
        if not entries:
            return []
        installed = next((entry for entry in entries if entry.section == "plugin"), None)
        plugin = installed.path if installed else None
        lock = _plugin_lock(plugin) if plugin and plugin.parent.is_dir() else nullcontext()
        with lock:
            kept = []
            for entry in entries:
                if entry.section == "memory.provider" and not _restore_provider(install, entry):
                    kept.append(entry)
            managed_plugin = (
                plugin is not None and plugin.is_dir() and installed.value.get("managed", True)
            )
            if managed_plugin and not kept and not _other_profile_uses_provider(
                install, plugin.parent.parent,
            ):
                if _plugin_unchanged(plugin):
                    shutil.rmtree(plugin)
                else:
                    kept.append(installed)
            return kept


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


@contextmanager
def _installed_plugin(target):
    source = _plugin_source()
    existing = target.exists()
    if existing:
        if not target.is_dir():
            raise HostConfigConflict(f"{target} is not a plugin directory")
        marker = target / _PLUGIN_RECEIPT
        if not marker.is_file():
            yield False  # The user installed this copy.
            return
        if not _plugin_unchanged(target) or marker.read_text(encoding="ascii") == _plugin_digest(
            source
        ):
            yield True
            return
    # Keep the previous managed version until the profile points at the complete new copy.
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        staged = Path(directory) / "new"
        previous = Path(directory) / "old"
        shutil.copytree(source, staged, ignore=shutil.ignore_patterns("__pycache__"))
        (staged / _PLUGIN_RECEIPT).write_text(_plugin_digest(staged), encoding="ascii")
        if existing:
            target.rename(previous)
        published = False
        try:
            staged.rename(target)
            published = True
            yield True
        except BaseException:
            if published:
                shutil.rmtree(target)
            if existing:
                previous.rename(target)
            raise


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
