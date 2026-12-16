# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Codex host writer: hooks in ``~/.codex/hooks.json`` and the MCP server in config.toml."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from tomllib import loads as load_toml

from jiuwen_memory_entry.local.hosts import (
    EntryRef,
    HostConfigConflict,
    HostInstall,
    LegacyHostConfigConflict,
    atomic_host_text,
    configured_host_home,
)
from jiuwen_memory_entry.local.hosts.transaction import FileSnapshot, read_text, restore_snapshots
from jiuwen_memory_entry.local.locks import file_lock

EVENTS = ("UserPromptSubmit", "Stop")


def codex_home() -> Path:
    configured = configured_host_home("JIUWEN_CODEX_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".codex"


MCP_SECTION = "mcp_servers.jiuwen-memory"


def _hooks_path() -> Path:
    return codex_home() / "hooks.json"


def _config_path() -> Path:
    return codex_home() / "config.toml"


def _config_document(path: Path):
    import tomlkit

    try:
        text = path.read_bytes().decode("utf-8-sig")
    except FileNotFoundError:
        text = ""
    load_toml(text)
    return tomlkit.parse(text)


def _save_config(path: Path, document) -> None:
    text = document.as_string()
    load_toml(text)
    atomic_host_text(path, text)


def _command(install: HostInstall, event: str) -> str:
    return f"jiuwen-memory hook codex {event} --install {install.install_id}"


def _read(path: Path) -> dict:
    """Read the hooks file. A parse failure is an error, never an empty config.

    Treating unreadable JSON as ``{}`` would rewrite the file with only our entries and
    silently drop hooks other tools registered there.
    """
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError(
            f"{path}: cannot parse the hooks file; refusing to overwrite other tools' hooks"
        ) from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path}: the hooks file is not a JSON object")
    return data


def _atomic(path: Path, data: dict) -> None:
    atomic_host_text(path, json.dumps(data, indent=2) + "\n")


class CodexWriter:
    """Compatibility facade for applying the two Codex configuration layers."""

    def merge(self, install: HostInstall) -> list[EntryRef]:
        mcp, added = self._merge_mcp(install)
        previous_install_id = (mcp.value or {}).get("previous_install_id")
        if install.orphaned_local_install(previous_install_id):
            install = replace(install, previous_install_id=previous_install_id)
        try:
            return [*CodexHookWriter.merge(install), mcp]
        except Exception:
            if previous_install_id:
                restore_snapshots(list(mcp.snapshots))
            elif added:
                self.rollback_mcp(install, [mcp])
            raise

    @staticmethod
    def merge_mcp(install: HostInstall) -> EntryRef:
        entry, _ = CodexWriter._merge_mcp(install)
        return entry

    @staticmethod
    def _merge_mcp(install: HostInstall) -> tuple[EntryRef, bool]:
        import tomlkit
        from tomlkit.items import InlineTable

        path = _config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(
            path.with_name("config.toml.lock"), timeout=10.0,
            conflict_message="another process is modifying the Codex config",
        ):
            before = read_text(path)
            created = not path.exists()
            doc = _config_document(path)
            new_parent = "mcp_servers" not in doc
            if new_parent:
                doc["mcp_servers"] = tomlkit.table(is_super_table=True)
            servers = doc["mcp_servers"]
            if not isinstance(servers, dict):
                raise HostConfigConflict("Codex mcp_servers is not a table")
            launch = install.mcp_server()
            current = servers.get("jiuwen-memory")
            previous_install_id = install.stale_mcp_install_id(current)
            if (
                current is not None
                and not install.owned_mcp_server(current)
                and not previous_install_id
            ):
                if install.legacy_mcp_without_home(current):
                    raise LegacyHostConfigConflict()
                raise HostConfigConflict("Codex already has a different jiuwen-memory server")
            if current != launch:
                if current is None:
                    servers["jiuwen-memory"] = (
                        tomlkit.inline_table()
                        if isinstance(servers, InlineTable)
                        else tomlkit.table()
                    )
                server = servers["jiuwen-memory"]
                for name, value in launch.items():
                    if server.get(name) == value:
                        continue
                    if name == "env" and isinstance(server.get(name), dict):
                        server[name].update(value)
                    elif name == "env" and isinstance(server, InlineTable):
                        env = tomlkit.inline_table()
                        env.update(value)
                        server[name] = env
                    else:
                        server[name] = value
                _save_config(path, doc)
            after = read_text(path) or ""
        snapshot = FileSnapshot(path, before, after, path.with_name("config.toml.lock"))
        entry = EntryRef(
            path=path,
            section=MCP_SECTION,
            raw=install.install_id,
            created_file=created,
            value={
                "install_id": install.install_id,
                "entry": launch,
                "new_parent": new_parent,
                **({"previous_install_id": previous_install_id} if previous_install_id else {}),
            },
            snapshots=(snapshot,),
        )
        return entry, current is None

    def verify(self, install: HostInstall) -> bool:
        return CodexHookWriter.verify(install) and self.verify_mcp(install)

    @staticmethod
    def verify_mcp(install: HostInstall) -> bool:
        try:
            data = load_toml(_config_path().read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return False
        servers = data.get("mcp_servers")
        return isinstance(servers, dict) and install.matches_mcp_server(
            servers.get("jiuwen-memory")
        )

    def rollback(self, install: HostInstall, entries: list[EntryRef]) -> list[EntryRef]:
        hooks = [e for e in entries if e.section != MCP_SECTION]
        return CodexHookWriter.rollback(install, hooks) + self.rollback_mcp(install, entries)

    @staticmethod
    def rollback_mcp(install: HostInstall, entries: list[EntryRef]) -> list[EntryRef]:
        ours = [entry for entry in entries if entry.section == MCP_SECTION]
        if not ours:
            return []
        path = ours[0].path
        if not path.exists():
            return []
        with file_lock(
            path.with_name("config.toml.lock"),
            timeout=10.0,
            conflict_message="another process is modifying the Codex config",
        ):
            try:
                doc = _config_document(path)
            except (ValueError, OSError):
                return ours
            servers = doc.get("mcp_servers")
            if not isinstance(servers, dict) or "jiuwen-memory" not in servers:
                return []
            value = ours[0].value or {}
            if not install.owned_mcp_server(servers["jiuwen-memory"], value.get("entry")):
                return ours
            del servers["jiuwen-memory"]
            if not servers and value.get("new_parent"):
                del doc["mcp_servers"]
            if ours[0].created_file and not doc.as_string().strip():
                path.unlink(missing_ok=True)
            else:
                _save_config(path, doc)
        return []


class CodexMcpWriter:
    """Required MCP layer: only ``config.toml``."""

    requires_plugin = False

    @staticmethod
    def merge(install: HostInstall) -> list[EntryRef]:
        return [CodexWriter.merge_mcp(install)]

    @staticmethod
    def verify(install: HostInstall) -> bool:
        return CodexWriter.verify_mcp(install)

    @staticmethod
    def rollback(install: HostInstall, entries: list[EntryRef]) -> list[EntryRef]:
        return CodexWriter.rollback_mcp(install, entries)


class CodexHookWriter:
    """Optional hook layer: only ``hooks.json`` command entries."""

    requires_plugin = False

    @staticmethod
    def available() -> bool:
        return True

    @staticmethod
    def preflight(_install: HostInstall) -> list[str]:
        return []

    @staticmethod
    def merge(install: HostInstall) -> list[EntryRef]:
        path = _hooks_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        written: list[EntryRef] = []
        with file_lock(
            path.with_name("hooks.json.lock"),
            timeout=10.0,
            conflict_message="another process is modifying the Codex hooks file",
        ):
            before = read_text(path)
            created = not path.exists()
            data = _read(path)
            hooks = data.setdefault("hooks", {})
            if not isinstance(hooks, dict):
                raise ValueError(f"{path}: 'hooks' is not an object")
            for event in EVENTS:
                bucket = hooks.setdefault(event, [])
                if not isinstance(bucket, list):
                    raise ValueError(f"{path}: hooks.{event} is not a list")
                if install.orphaned_local_install(install.previous_install_id):
                    previous = {
                        "type": "command",
                        "command": _command(
                            replace(install, install_id=install.previous_install_id), event
                        ),
                    }
                    bucket[:] = [item for item in bucket if item != previous]
                command = _command(install, event)
                entry = {"type": "command", "command": command}
                if entry not in bucket:
                    if any(isinstance(item, dict) and item.get("command") == command
                           for item in bucket):
                        raise HostConfigConflict(f"{path}: the {event} memory hook was edited")
                    bucket.append(entry)
                written.append(
                    EntryRef(
                        path=path, section=f"hooks.{event}", value=entry, raw=command,
                        layer="hook", created_file=created,
                        snapshots=(
                            FileSnapshot(
                                path, before, json.dumps(data, indent=2) + "\n",
                                path.with_name("hooks.json.lock"),
                            ),
                        ),
                    )
                )
            _atomic(path, data)
        return written

    @staticmethod
    def verify(install: HostInstall) -> bool:
        try:
            data = _read(_hooks_path())
        except (OSError, ValueError):
            return False
        hooks = data.get("hooks")
        if not isinstance(hooks, dict):
            return False
        for event in EVENTS:
            bucket = hooks.get(event)
            command = _command(install, event)
            if not isinstance(bucket, list) or not any(
                isinstance(item, dict) and item.get("command") == command for item in bucket
            ):
                return False
        return True

    @staticmethod
    def rollback(install: HostInstall, entries: list[EntryRef]) -> list[EntryRef]:
        if not entries:
            return []
        path = entries[0].path
        if not path.exists():
            return []
        kept: list[EntryRef] = []
        with file_lock(
            path.with_name("hooks.json.lock"),
            timeout=10.0,
            conflict_message="another process is modifying the Codex hooks file",
        ):
            try:
                data = _read(path)
            except (OSError, ValueError):
                return list(entries)
            hooks = data.get("hooks")
            if not isinstance(hooks, dict):
                return list(entries)
            for entry in entries:
                event = entry.section.removeprefix("hooks.")
                bucket = hooks.get(event)
                if not isinstance(bucket, list):
                    kept.append(entry)
                    continue
                if entry.value in bucket:
                    bucket.remove(entry.value)
                else:
                    kept.append(entry)
            only_empty_managed_hooks = (
                set(data) == {"hooks"} and set(hooks) <= set(EVENTS) and not any(hooks.values())
            )
            if entries[0].created_file and only_empty_managed_hooks:
                path.unlink(missing_ok=True)
            else:
                _atomic(path, data)
        return kept
