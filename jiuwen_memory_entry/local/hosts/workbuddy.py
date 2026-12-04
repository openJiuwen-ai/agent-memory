# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""WorkBuddy MCP writer that mirrors configuration into both user directories."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import json5

from jiuwen_memory_entry.local.hosts import EntryRef, HostInstall
from jiuwen_memory_entry.local.locks import file_lock

SERVER_PREFIX = "jiuwen-memory-"


@dataclass(frozen=True)
class WorkBuddyDetection:
    state: Literal["absent", "no_config", "configured"]
    edition: str
    home: Path | None
    mcp_paths: dict[str, Path] = field(default_factory=dict)
    project_root: Path | None = None


_EDITION_HOMES = {
    "community": ("JIUWEN_WORKBUDDY_HOME", ".workbuddy"),
    "enterprise": ("JIUWEN_CODEBUDDY_HOME", ".codebuddy"),
}


def detect_workbuddy(
    project_root: str | Path | None = None, edition: str = ""
) -> WorkBuddyDetection:
    """Detect the requested edition; community comes before enterprise when unnamed."""
    if edition in _EDITION_HOMES:
        return _detect_edition(edition, project_root)
    community = _detect_edition("community", project_root)
    if community.state != "absent":
        return community
    return _detect_edition("enterprise", project_root)


def _detect_edition(
    edition: str, project_root: str | Path | None
) -> WorkBuddyDetection:
    home = workbuddy_home(edition)
    if not home.is_dir():
        return WorkBuddyDetection("absent", "", None, {})
    if edition == "community":
        paths = {"user": home / "mcp.json"}
        state = "configured" if _configured(home, paths["user"]) else "no_config"
        return WorkBuddyDetection(state, "community", home.resolve(), paths)
    paths = {"user": home / "mcp.json"}
    root = Path(project_root).expanduser().resolve() if project_root else None
    if root is not None:
        paths["project"] = root / ".mcp.json"
    state = "configured" if _configured(home, *paths.values()) else "no_config"
    return WorkBuddyDetection(
        state,
        "enterprise",
        home.resolve(),
        paths,
        project_root=root,
    )


def workbuddy_home(edition: str) -> Path:
    """User-level directory for one WorkBuddy edition."""
    variable, fallback = _EDITION_HOMES[edition]
    configured = os.environ.get(variable)
    if configured:
        return Path(configured).expanduser()
    return Path.home() / fallback


def workbuddy_homes() -> tuple[tuple[str, Path], ...]:
    """Both user-level WorkBuddy directories maintained by one installation."""
    return tuple(
        (edition, workbuddy_home(edition)) for edition in ("community", "enterprise")
    )


def workbuddy_config_root() -> str:
    """Stable identity for the pair of user-level WorkBuddy directories."""
    return json.dumps(
        {edition: str(home.resolve()) for edition, home in workbuddy_homes()},
        sort_keys=True,
    )


def _configured(home: Path, *paths: Path) -> bool:
    if home.is_dir():
        for name in (
            "USER.md",
            "SOUL.md",
            "workbuddy.db",
            "settings.json",
            "models.json",
        ):
            if (home / name).exists():
                return True
    return any(path.is_file() for path in paths)


def _jsonc(path: Path) -> dict:
    try:
        data = json5.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise ValueError(f"{path}: invalid JSONC: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path}: configuration must be an object")
    return data


def _servers(path: Path) -> dict:
    servers = _jsonc(path).get("mcpServers")
    return servers if isinstance(servers, dict) else {}


def _read(path: Path) -> dict:
    return _jsonc(path)


class WorkBuddyMcpWriter:
    requires_plugin = False

    @staticmethod
    def _server_name(install: HostInstall) -> str:
        suffix = hashlib.sha256(install.install_id.encode("utf-8")).hexdigest()[:8]
        return SERVER_PREFIX + suffix

    def merge(self, install: HostInstall) -> list[EntryRef]:
        name = self._server_name(install)
        entries: list[EntryRef] = []
        try:
            for edition, home in workbuddy_homes():
                path = home / "mcp.json"
                created = not path.exists()
                path.parent.mkdir(parents=True, exist_ok=True)
                with file_lock(
                    path.with_name(path.name + ".lock"),
                    timeout=10.0,
                    conflict_message="another process is modifying the WorkBuddy MCP config",
                ):
                    data = _read(path)
                    servers = data.setdefault("mcpServers", {})
                    if not isinstance(servers, dict):
                        raise ValueError(f"{path}: 'mcpServers' is not an object")
                    servers[name] = {
                        "command": install.interpreter or "python",
                        "args": ["-m", "jiuwen_memory_adapter.continuity.mcp"],
                        "env": {"JIUWEN_MEMORY_INSTALL": install.install_id},
                    }
                    temporary = path.with_name(path.name + ".tmp")
                    temporary.write_text(
                        json.dumps(data, indent=2) + "\n", encoding="utf-8"
                    )
                    os.replace(temporary, path)
                entries.append(
                    EntryRef(
                        path=path,
                        section=f"mcpServers.{name}",
                        value={
                            "install_id": install.install_id,
                            "scope": "user",
                            "name": name,
                            "edition": edition,
                            "entry": servers[name],
                        },
                        raw=name,
                        layer="mcp",
                        created_file=created,
                    )
                )
        except BaseException:
            self.rollback(install, entries)
            raise
        return entries

    def verify(self, install: HostInstall) -> bool:
        name = self._server_name(install)
        try:
            for _edition, home in workbuddy_homes():
                entry = _servers(home / "mcp.json").get(name)
                if (
                    not isinstance(entry, dict)
                    or (entry.get("env") or {}).get("JIUWEN_MEMORY_INSTALL")
                    != install.install_id
                ):
                    return False
        except (OSError, ValueError):
            return False
        return True

    def rollback(self, install: HostInstall, entries: list[EntryRef]) -> list[EntryRef]:
        kept: list[EntryRef] = []
        for entry in entries:
            path = entry.path
            if not path.exists():
                kept.append(entry)
                continue
            try:
                data = _read(path)
            except (OSError, ValueError):
                kept.append(entry)
                continue
            servers = data.get("mcpServers") if isinstance(data, dict) else None
            name = str((entry.value or {}).get("name", self._server_name(install)))
            current = servers.get(name) if isinstance(servers, dict) else None
            expected = (entry.value or {}).get("entry")
            if (
                not isinstance(current, dict)
                or current != expected
            ):
                kept.append(entry)
                continue
            servers.pop(name, None)
            if entry.created_file and set(data) <= {"mcpServers"} and not servers:
                path.unlink(missing_ok=True)
                continue
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            os.replace(temporary, path)
        return kept


class WorkBuddyHookWriter:
    """Hook events for WorkBuddy are unverified; enabling must be refused."""

    requires_plugin = True

    @staticmethod
    def available() -> bool:
        return False

    @staticmethod
    def preflight(_install: HostInstall) -> list[str]:
        return ["WorkBuddy hook events have not been verified in the selected version"]

    @staticmethod
    def merge(install: HostInstall) -> list[EntryRef]:
        raise ValueError("WorkBuddy hook events have not been verified")

    @staticmethod
    def verify(install: HostInstall) -> bool:
        return False

    @staticmethod
    def rollback(install: HostInstall, entries: list[EntryRef]) -> list[EntryRef]:
        return list(entries)
