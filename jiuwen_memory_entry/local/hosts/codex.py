# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Codex host writer: hooks in ``~/.codex/hooks.json`` and the MCP server in config.toml."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import typing
from dataclasses import replace
from pathlib import Path
from tomllib import loads as load_toml

from jiuwen_memory_entry.local.hosts import (
    EntryRef,
    HostConfigConflict,
    HostInstall,
    LegacyHostConfigConflict,
    ReplacementItem,
    atomic_host_text,
    configured_host_home,
    replacement_allowed,
)
from jiuwen_memory_entry.local.hosts.transaction import FileSnapshot, read_text, restore_snapshots
from jiuwen_memory_entry.local.locks import _retry_busy_file, _retryable_contention, file_lock

if typing.TYPE_CHECKING:
    from jiuwen_memory_entry.local.install import Installation

EVENTS = ("UserPromptSubmit", "Stop")


def codex_home() -> Path:
    configured = configured_host_home("JIUWEN_CODEX_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".codex"


def desktop_executable() -> Path | None:
    """Look for a registered Windows desktop package."""
    from jiuwen_memory_entry.local.hosts.windows_desktop import codex_package_roots

    if sys.platform != "win32":
        return None
    try:
        for root in codex_package_roots():
            for name in ("Codex.exe", "ChatGPT.exe"):
                candidate = root / "app" / name
                if candidate.is_file() and candidate.resolve().is_relative_to(root.resolve()):
                    return candidate
    except (AttributeError, OSError, RuntimeError):
        return None
    return None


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


def _windows_uses_powershell() -> bool:
    """Mirror Codex's Windows preference for PowerShell before falling back to cmd."""
    bundled = Path(os.environ.get("CODEX_POWERSHELL_PATH", ""))
    is_local_path = bundled.is_absolute() and not bundled.drive.startswith("\\")
    if (
        is_local_path
        and bundled.name.lower() in {"pwsh.exe", "powershell.exe"}
        and bundled.is_file()
    ):
        return True
    return bool(
        shutil.which("pwsh.exe") or shutil.which("powershell.exe")
        or Path(r"C:\Program Files\PowerShell\7\pwsh.exe").is_file()
        or Path(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe").is_file()
    )


def _powershell_literal(path: str) -> str:
    # PowerShell treats typographic apostrophes as single-quote delimiters too.
    return "'" + re.sub(r"['\u2018-\u201b]", r"\g<0>\g<0>", path) + "'"


def _command_tokens(
    install: HostInstall, event: str, *, probe: bool = False,
) -> list[str]:
    """Use the MCP runtime, even when the desktop process has a minimal PATH."""
    executable = install.mcp_server()["command"]
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", install.install_id):
        raise HostConfigConflict("invalid Codex hook install ID")
    # Python must not import from the project being edited. Packaged launchers expect -m first.
    packaged = Path(executable).stem.lower() in {"workswarm", "jiuwenswarm"}
    args = [] if packaged else ["-EP"]
    args.extend([
        "-m", "jiuwen_memory_entry.local.cli", "hook", "codex", event,
        "--install", install.install_id, "--non-blocking",
    ])
    if install.memory_home:
        args.extend(["--home", install.memory_home])
    if probe:
        args.append("--probe")
    return [executable, *args]


def _command(install: HostInstall, event: str) -> str:
    tokens = _command_tokens(install, event)
    executable = tokens[0]
    args = tokens[1:]
    if sys.platform == "win32":
        if any(c in executable or c in install.memory_home for c in '"%\r\n'):
            raise HostConfigConflict("unsafe path in Codex hook command")
        if _windows_uses_powershell():
            if install.memory_home:
                args[args.index("--home") + 1] = _powershell_literal(install.memory_home)
            return " ".join(["&", _powershell_literal(executable), *args])
        if install.memory_home:
            args[args.index("--home") + 1] = f'"{install.memory_home}"'
        return " ".join([f'"{executable}"', *args])
    return shlex.join(tokens)


def _execution_args(
    install: HostInstall, event: str, *, probe: bool = False,
) -> list[str]:
    return _command_tokens(install, event, probe=probe)


def _powershell_args(text: str) -> list[str] | None:
    """Decode the single-quoted arguments emitted by ``_command``."""
    quotes = "'\u2018\u2019\u201a\u201b"
    args = []
    index = 0
    while index < len(text):
        if text[index].isspace():
            index += 1
            continue
        token = []
        if text[index] in quotes:
            quote = text[index]
            index += 1
            while index < len(text):
                char = text[index]
                if char in quotes:
                    if index + 1 < len(text) and text[index + 1] == char:
                        token.append(char)
                        index += 2
                        continue
                    if char == quote:
                        index += 1
                        break
                    return None
                token.append(char)
                index += 1
            else:
                return None
            if index < len(text) and not text[index].isspace():
                return None
        else:
            while index < len(text) and not text[index].isspace():
                if text[index] in quotes:
                    return None
                token.append(text[index])
                index += 1
        if not token:
            return None
        args.append("".join(token))
    return args or None


def _cmd_args(text: str) -> list[str] | None:
    """Decode the quoted paths emitted for Codex's Windows cmd hook form."""
    args = []
    index = 0
    while index < len(text):
        if text[index].isspace():
            index += 1
            continue
        if text[index] == '"':
            end = text.find('"', index + 1)
            if end < 0 or (end + 1 < len(text) and not text[end + 1].isspace()):
                return None
            token = text[index + 1:end]
            index = end + 1
        else:
            end = index
            while end < len(text) and not text[end].isspace():
                if text[end] == '"':
                    return None
                end += 1
            token = text[index:end]
            index = end
        if not token:
            return None
        args.append(token)
    return args or None


def _managed_command_args(command: object) -> list[str] | None:
    """Parse only the command forms generated for managed Codex hooks."""
    if not isinstance(command, str) or not command:
        return None
    if sys.platform == "win32":
        if command.startswith("& '"):
            return _powershell_args(command[2:])
        return _cmd_args(command)
    try:
        args = shlex.split(command)
    except ValueError:
        return None
    return args or None


def _hook_entries(install: HostInstall, event: str) -> tuple[dict, dict]:
    legacy = f"jiuwen-memory hook codex {event} --install {install.install_id}"
    return (
        {"hooks": [{"type": "command", "command": _command(install, event)}]},
        {"type": "command", "command": legacy},
    )


def _commands(item: object) -> list[str]:
    if not isinstance(item, dict):
        return []
    entries = item.get("hooks", [item])
    if not isinstance(entries, list):
        return []
    return [
        entry["command"] for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("command"), str)
    ]


def _standard_hook_entry(item: object, event: str, install_id: str) -> bool:
    """Whether item is a standard generated hook entry for this event and installation."""
    legacy = {
        "type": "command",
        "command": f"jiuwen-memory hook codex {event} --install {install_id}",
    }
    if item == legacy:
        return True
    if not isinstance(item, dict) or set(item) != {"hooks"}:
        return False
    entries = item["hooks"]
    if not isinstance(entries, list) or len(entries) != 1:
        return False
    entry = entries[0]
    if not isinstance(entry, dict) or set(entry) != {"type", "command"}:
        return False
    if entry.get("type") != "command" or not isinstance(entry.get("command"), str):
        return False
    command = entry["command"]
    args = _managed_command_args(command)
    if args is None:
        return False
    if not args or not args[0]:
        return False
    rest = args[2:] if args[1:2] == ["-EP"] else args[1:]
    expected = [
        "-m", "jiuwen_memory_entry.local.cli", "hook", "codex", event,
        "--install", install_id, "--non-blocking",
    ]
    if rest[:len(expected)] != expected:
        return False
    tail = rest[len(expected):]
    return not tail or (len(tail) == 2 and tail[0] == "--home" and bool(tail[1]))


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
            install.check_server_name(servers, "jiuwen-memory")
            launch = install.mcp_server()
            current = servers.get("jiuwen-memory")
            current_value = current.unwrap() if hasattr(current, "unwrap") else current
            current_replacements = (
                (ReplacementItem("mcp", str(path), "jiuwen-memory", current_value),)
                if "jiuwen-memory" in servers
                else ()
            )
            replace_mcp = replacement_allowed(install, "mcp", current_replacements)
            previous_install_id = install.stale_mcp_install_id(current)
            if "jiuwen-memory" in servers and not replace_mcp and not previous_install_id:
                if not install.owned_mcp_server(current):
                    if install.legacy_mcp_without_home(current):
                        raise LegacyHostConfigConflict()
                    raise HostConfigConflict(
                        "Codex already has a different jiuwen-memory server"
                    )
            if current != launch:
                if replace_mcp or current is None:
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
        root = install.config_root or codex_home()
        path = root / "config.toml"
        try:
            if not path.is_file():
                return False
            data = load_toml(path.read_text(encoding="utf-8-sig"))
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
    @_retry_busy_file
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
                servers = doc.get("mcp_servers", {})
                if not isinstance(servers, dict):
                    return ours
            except (ValueError, OSError) as exc:
                if _retryable_contention(exc):
                    raise
                return ours
            copies_remain = any(
                install.references_installation(server)
                for name, server in servers.items() if name != "jiuwen-memory"
            )
            if "jiuwen-memory" not in servers:
                return ours if copies_remain else []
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
        # Keep recovery ownership for the user's copies after removing our exact entry.
        return ours if copies_remain else []


class CodexMcpWriter:
    """Required MCP layer: only ``config.toml``."""

    requires_plugin = False

    @staticmethod
    def _current_entry(install: HostInstall) -> tuple[bool, object]:
        path = _config_path()
        try:
            servers = _config_document(path).get("mcp_servers")
        except FileNotFoundError:
            return False, None
        if servers is None:
            return False, None
        if not isinstance(servers, dict):
            raise HostConfigConflict("Codex mcp_servers is not a table")
        install.check_server_name(servers, "jiuwen-memory")
        if "jiuwen-memory" not in servers:
            return False, None
        value = servers["jiuwen-memory"]
        if hasattr(value, "unwrap"):
            value = value.unwrap()
        return True, value

    @staticmethod
    def replacement_conflicts(install: HostInstall) -> tuple[ReplacementItem, ...]:
        present, value = CodexMcpWriter._current_entry(install)
        if not present or install.stale_mcp_install_id(value):
            return ()
        return (ReplacementItem("mcp", str(_config_path()), "jiuwen-memory", value),)

    @staticmethod
    def recoverable_install_ids(install: HostInstall) -> tuple[str, ...]:
        _present, value = CodexMcpWriter._current_entry(install)
        stale_id = install.stale_mcp_install_id(value)
        return (stale_id,) if stale_id else ()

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
    unavailable_code = ""

    @staticmethod
    def available(install: HostInstall | None = None) -> bool:
        return True

    @staticmethod
    def preflight(_install: HostInstall) -> list[str]:
        return []

    @staticmethod
    def _command_identity(command: object) -> tuple[str, str] | None:
        args = _managed_command_args(command)
        if args is None:
            return None
        if args[:1] == ["jiuwen-memory"]:
            args = args[1:]
        else:
            start = 2 if args[1:2] == ["-EP"] else 1
            if args[start:start + 2] != ["-m", "jiuwen_memory_entry.local.cli"]:
                return None
            args = args[start + 2:]
        if len(args) < 5 or args[:2] != ["hook", "codex"] or args[3] != "--install":
            return None
        if not re.fullmatch(r"[a-z][a-z0-9_-]*-[0-9a-f]{16}", args[4]):
            return None
        return args[2], args[4]

    @staticmethod
    def _replacement_items_in_data(
        install: HostInstall, data: dict, *, reject_mixed: bool = False
    ) -> tuple[ReplacementItem, ...]:
        hooks = data.get("hooks", {})
        if not isinstance(hooks, dict):
            raise ValueError("Codex hooks is not an object")
        items: list[ReplacementItem] = []
        for event, bucket in hooks.items():
            if not isinstance(bucket, list):
                raise ValueError(f"Codex hooks.{event} is not a list")
            for item in bucket:
                identities = map(CodexHookWriter._command_identity, _commands(item))
                identity = next((
                    value for value in identities
                    if value is not None and value[1] not in install.current_install_ids
                ), None)
                if identity is None:
                    continue
                # A replacement removes a whole group. Never offer a mixed group for removal.
                if len(item.get("hooks", [item])) != 1:
                    if reject_mixed:
                        raise HostConfigConflict(
                            f"Codex hooks.{event} mixes memory and other hooks"
                        )
                    continue
                if identity[1] in install.recoverable_install_ids and _standard_hook_entry(
                    item, event, identity[1]
                ):
                    continue
                items.append(
                    ReplacementItem(
                        "hook",
                        str(_hooks_path()),
                        f"{event}:{identity[1]}",
                        {"event": event, "entry": item, "install_id": identity[1]},
                        action="remove",
                    )
                )
        return tuple(items)

    @staticmethod
    def replacement_conflicts(install: HostInstall) -> tuple[ReplacementItem, ...]:
        return CodexHookWriter._replacement_items_in_data(install, _read(_hooks_path()))

    @staticmethod
    def merge(install: HostInstall) -> list[EntryRef]:
        path = _hooks_path()
        if not install.hooks_enabled and not path.exists():
            return []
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
            conflicts = CodexHookWriter._replacement_items_in_data(install, data, reject_mixed=True)
            replace_hooks = replacement_allowed(install, "hook", conflicts)
            if (
                conflicts
                and not replace_hooks
                and install.require_replacement_confirmation
            ):
                raise HostConfigConflict(
                    f"{path}: existing Jiuwen Memory hooks require confirmation"
                )
            if replace_hooks:
                removed = {
                    id(item.value["entry"]) for item in conflicts
                }
                for event, bucket in hooks.items():
                    if isinstance(bucket, list):
                        bucket[:] = [
                            item for item in bucket if id(item) not in removed
                        ]
            for event in EVENTS:
                bucket = hooks.setdefault(event, [])
                if not isinstance(bucket, list):
                    raise ValueError(f"{path}: hooks.{event} is not a list")
                retired_hook_ids = dict.fromkeys(
                    (*install.retired_install_ids(), *install.recoverable_install_ids)
                )
                for retired_id in retired_hook_ids:
                    if not install.orphaned_local_install(retired_id):
                        continue
                    bucket[:] = [
                        item
                        for item in bucket
                        if not _standard_hook_entry(item, event, retired_id)
                    ]
                entry, legacy = _hook_entries(install, event)
                command = entry["hooks"][0]["command"]
                bucket[:] = [item for item in bucket if item != legacy]
                for index, item in enumerate(bucket):
                    if item != entry and any(
                        cmd in (command, legacy["command"])
                        or CodexHookWriter._command_identity(cmd) == (event, install.install_id)
                        for cmd in _commands(item)
                    ):
                        # A runtime change can only upgrade our exact, recorded command group.
                        if any(
                            saved.path == path and saved.section == f"hooks.{event}"
                            and saved.value == item
                            and item == {"hooks": [{"type": "command", "command": saved.raw}]}
                            for saved in install.recorded_hooks
                        ):
                            bucket[index] = entry
                            continue
                        raise HostConfigConflict(f"{path}: the {event} memory hook was edited")
                if not install.hooks_enabled:
                    bucket[:] = [item for item in bucket if item != entry]
                    continue
                if entry not in bucket:
                    bucket.append(entry)
                written.append(
                    EntryRef(
                        path=path, section=f"hooks.{event}", value=entry, raw=command,
                        layer="hook", created_file=created,
                    )
                )
            if replace_hooks:
                for item in conflicts:
                    written.append(
                        EntryRef(
                            path=path,
                            section=f"hooks.{item.value['event']}",
                            value=item.value["entry"],
                            raw=_commands(item.value["entry"])[0],
                            layer="hook",
                            record=False,
                        )
                    )
            after = json.dumps(data, indent=2) + "\n"
            snapshot = FileSnapshot(path, before, after, path.with_name("hooks.json.lock"))
            atomic_host_text(path, after)
        return [replace(entry, snapshots=(snapshot,)) for entry in written]

    @staticmethod
    def verify(install: HostInstall) -> bool:
        path = _hooks_path()
        if not install.hooks_enabled and not path.exists():
            return True
        try:
            data = _read(path)
        except (OSError, ValueError):
            return False
        hooks = data.get("hooks")
        if not isinstance(hooks, dict):
            return False
        for event in EVENTS:
            bucket = hooks.get(event)
            entry, legacy = _hook_entries(install, event)
            if not isinstance(bucket, list) or legacy in bucket:
                return False
            if bucket.count(entry) != int(install.hooks_enabled):
                return False
        return True

    @staticmethod
    def _recorded_hook_commands(
        install: HostInstall,
    ) -> dict[str, tuple[dict, list[str]]] | None:
        commands = {}
        for event in EVENTS:
            records = []
            for entry in install.recorded_hooks:
                if entry.layer == "hook" and entry.section == f"hooks.{event}":
                    records.append(entry)
            if len(records) != 1:
                return None
            record = records[0]
            value = record.value
            if (
                not isinstance(value, dict)
                or set(value) != {"hooks"}
                or not _standard_hook_entry(value, event, install.install_id)
            ):
                return None
            hooks = value.get("hooks")
            if not isinstance(hooks, list) or len(hooks) != 1:
                return None
            command = hooks[0].get("command") if isinstance(hooks[0], dict) else None
            if not isinstance(command, str) or command != record.raw:
                return None
            args = _managed_command_args(command)
            if args is None:
                return None
            if CodexHookWriter._command_identity(command) != (event, install.install_id):
                return None
            commands[event] = (value, args)
        return commands

    @staticmethod
    def verify_recorded_execution(
        install: HostInstall, *, timeout: float = 30.0,
    ) -> bool:
        """Verify the host still contains the recorded commands, then probe those commands."""
        from jiuwen_memory_adapter.codex.hooks import HOOK_PROBE_OUTPUT

        commands = CodexHookWriter._recorded_hook_commands(install)
        if commands is None:
            return False
        try:
            data = _read(_hooks_path())
        except (OSError, ValueError):
            return False
        hooks = data.get("hooks")
        if not isinstance(hooks, dict):
            return False
        for event, (recorded, _args) in commands.items():
            bucket = hooks.get(event)
            if not isinstance(bucket, list) or bucket.count(recorded) != 1:
                return False
            for item in bucket:
                if item == recorded:
                    continue
                if any(
                    CodexHookWriter._command_identity(command)
                    == (event, install.install_id)
                    for command in _commands(item)
                ):
                    return False
        for event in EVENTS:
            try:
                completed = subprocess.run(
                    [*commands[event][1], "--probe"],
                    input="{}",
                    text=True,
                    capture_output=True,
                    cwd=codex_home(),
                    timeout=timeout,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                return False
            if (
                completed.returncode != 0
                or completed.stdout.strip() != HOOK_PROBE_OUTPUT
            ):
                return False
        return True

    @staticmethod
    def verify_execution(install: HostInstall, *, timeout: float = 30.0) -> bool:
        """Run the unchanged managed commands with a no-op payload in the worker env."""
        from jiuwen_memory_adapter.codex.hooks import HOOK_PROBE_OUTPUT

        if not CodexHookWriter.verify(install):
            return False
        for event in EVENTS:
            try:
                command = _execution_args(install, event, probe=True)
                completed = subprocess.run(
                    command,
                    input="{}",
                    text=True,
                    capture_output=True,
                    cwd=codex_home(),
                    timeout=timeout,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                return False
            if (
                completed.returncode != 0
                or completed.stdout.strip() != HOOK_PROBE_OUTPUT
            ):
                return False
        return True

    @staticmethod
    @_retry_busy_file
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
            except (OSError, ValueError) as exc:
                if _retryable_contention(exc):
                    raise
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


def refresh_hook(
    install: Installation,
    host_install: HostInstall,
    _known_install_ids: frozenset[str],
) -> tuple[str, str, None]:
    """Verify the managed Codex hook through its host-stored command entry."""
    if not any(
        entry.get("layer") == "hook" and entry.get("section") == "hooks.UserPromptSubmit"
        for entry in install.entries
    ):
        return "unchanged", "", None
    if not CodexHookWriter.verify_recorded_execution(host_install):
        return "blocked", "codex_hook_failed", None
    return "unchanged", "", None
