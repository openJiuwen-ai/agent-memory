# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""WorkBuddy MCP writer with three-state detection and effective-entry checks."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from jiuwen_memory_entry.local.hosts import (
    EntryRef,
    HostConfigConflict,
    HostInstall,
    atomic_host_text,
    configured_host_home,
    windows_desktop,
)
from jiuwen_memory_entry.local.locks import file_lock

SERVER_PREFIX = "jiuwen-memory-"


@dataclass(frozen=True)
class WorkBuddyDetection:
    state: Literal["absent", "no_config", "configured"]
    edition: str
    home: Path | None
    mcp_paths: dict[str, Path] = field(default_factory=dict)
    project_root: Path | None = None
    project_override: Path | None = None


_EDITION_HOMES = {
    "community": ("JIUWEN_WORKBUDDY_HOME", ".workbuddy"),
    "enterprise": ("JIUWEN_CODEBUDDY_HOME", ".codebuddy"),
}


def detect_workbuddy(
    project_root: str | Path | None = None, edition: str = ""
) -> WorkBuddyDetection:
    """Detect the requested edition; community comes before enterprise when unnamed."""
    if edition and edition not in _EDITION_HOMES:
        return WorkBuddyDetection("absent", "", None, {})
    for candidate in (edition,) if edition else _EDITION_HOMES:
        detection = _detect_edition(candidate, project_root)
        if detection.state != "absent":
            return detection
    if edition in ("", "community"):
        home = workbuddy_home("community")
        if windows_desktop.first_launch_executable("workbuddy", home):
            return WorkBuddyDetection(
                "no_config", "community", home.resolve(), {"user": home / "mcp.json"}
            )
    return WorkBuddyDetection("absent", "", None, {})


def _detect_edition(
    edition: str, project_root: str | Path | None
) -> WorkBuddyDetection:
    home = workbuddy_home(edition)
    if not home.exists() or (edition == "community" and not home.is_dir()):
        return WorkBuddyDetection("absent", "", None, {})
    if edition == "community":
        paths = {"user": home / "mcp.json"}
        state = "configured" if _configured(home, paths["user"]) else "no_config"
        return WorkBuddyDetection(state, "community", home.resolve(), paths)
    if home.is_file():
        user_config = home
    else:
        user_config = _existing_enterprise_config(home) or home / ".mcp.json"
    paths = {"user": user_config}
    root = Path(project_root).expanduser().resolve() if project_root else None
    if root is not None:
        paths["project"] = root / ".mcp.json"
    project_override = Path.home() / ".codebuddy.json"
    if home.is_file() and project_override.resolve() == home.resolve():
        project_override = None
    elif not project_override.is_file():
        project_override = None
    state = "configured" if _configured(home, *paths.values()) else "no_config"
    return WorkBuddyDetection(
        state,
        "enterprise",
        home.resolve(),
        paths,
        project_root=root,
        project_override=project_override,
    )


def _existing_enterprise_config(directory: Path) -> Path | None:
    for name in (".mcp.json", "mcp.json"):
        path = directory / name
        if path.is_file():
            return path
    return None


def workbuddy_home(edition: str) -> Path:
    """User-level root of one edition, or the legacy single-file enterprise config."""
    variable, fallback = _EDITION_HOMES[edition]
    configured = configured_host_home(variable)
    if configured:
        return Path(configured).expanduser()
    directory = Path.home() / fallback
    if edition == "enterprise":
        legacy = Path.home() / ".codebuddy.json"
        if legacy.is_file() and _existing_enterprise_config(directory) is None:
            return legacy
    return directory


_CONFIG_MARKERS = ("USER.md", "SOUL.md", "workbuddy.db", "settings.json", "models.json")


def _configured(home: Path, *paths: Path) -> bool:
    if home.is_dir() and any((home / name).exists() for name in _CONFIG_MARKERS):
        return True
    return any(path.is_file() for path in paths)


def _parse_jsonc(path: Path, text: str, *, allow_duplicate_keys: bool = False) -> dict:
    from json5 import loads

    try:
        data = loads(text, allow_duplicate_keys=allow_duplicate_keys)
    except ValueError as exc:
        raise ValueError(f"{path}: invalid JSONC: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path}: configuration must be an object")
    return data


def _jsonc(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    return _parse_jsonc(path, text, allow_duplicate_keys=True)


def _servers(path: Path) -> dict:
    servers = _jsonc(path).get("mcpServers")
    return servers if isinstance(servers, dict) else {}


def _project_override_servers(detection: WorkBuddyDetection) -> dict:
    if detection.project_override is None or detection.project_root is None:
        return {}
    projects = _jsonc(detection.project_override).get("projects")
    if not isinstance(projects, dict):
        return {}
    project = None
    for key, value in projects.items():
        try:
            same = Path(str(key)).expanduser().resolve() == detection.project_root
        except (OSError, RuntimeError):
            same = False
        if same and isinstance(value, dict):
            project = value
            break
    if not isinstance(project, dict):
        return {}
    servers = project.get("mcpServers")
    return servers if isinstance(servers, dict) else {}


def effective_server(
    detection: WorkBuddyDetection, name: str
) -> tuple[str, dict] | None:
    """Return the highest-priority scope and entry (override > project > user)."""
    override = _project_override_servers(detection).get(name)
    if isinstance(override, dict):
        return "override", override
    for scope in ("project", "user"):
        path = detection.mcp_paths.get(scope)
        if path is None or not path.exists():
            continue
        servers = _servers(path)
        if isinstance(servers.get(name), dict):
            return scope, servers[name]
    return None


class WorkBuddyMcpWriter:
    requires_plugin = False

    @staticmethod
    def _detection(install: HostInstall) -> WorkBuddyDetection:
        detection = detect_workbuddy(install.project_root or None, install.edition)
        if detection.state == "absent":
            raise ValueError("WorkBuddy not detected; refusing to guess a config path")
        return detection

    @staticmethod
    def _server_name(install: HostInstall) -> str:
        suffix = hashlib.sha256(install.install_id.encode("utf-8")).hexdigest()[:8]
        return SERVER_PREFIX + suffix

    @staticmethod
    def _path(detection: WorkBuddyDetection, install: HostInstall) -> tuple[str, Path]:
        scope = install.scope or "user"
        if scope == "project" and "project" not in detection.mcp_paths:
            raise ValueError("project scope requires --project-root inside the project")
        return scope, detection.mcp_paths[scope]

    def merge(self, install: HostInstall) -> list[EntryRef]:
        from jiuwen_memory_entry.local.hosts.jsonc import edit_server

        detection = self._detection(install)
        scope, path = self._path(detection, install)
        path.parent.mkdir(parents=True, exist_ok=True)
        name = self._server_name(install)
        with file_lock(
            path.with_name(path.name + ".lock"),
            timeout=10.0,
            conflict_message="another process is modifying the WorkBuddy MCP config",
        ):
            created = not path.exists()
            text = "{}" if created else path.read_bytes().decode("utf-8")
            data = _parse_jsonc(path, text)
            servers = data.get("mcpServers", {})
            if not isinstance(servers, dict):
                raise ValueError(f"{path}: 'mcpServers' is not an object")
            launch = install.mcp_server()
            if name in servers and not install.owned_mcp_server(servers[name]):
                raise HostConfigConflict(f"{path}: the existing {name} server was modified")
            if servers.get(name) != launch:
                atomic_host_text(path, edit_server(text, data, name, launch))
        return [
            EntryRef(
                path=path,
                section=f"mcpServers.{name}",
                value={
                    "install_id": install.install_id,
                    "scope": scope,
                    "name": name,
                    "edition": detection.edition,
                    "entry": launch,
                    "new_parent": "mcpServers" not in data,
                },
                raw=name,
                layer="mcp",
                created_file=created,
            )
        ]

    def verify(self, install: HostInstall) -> bool:
        try:
            detection = self._detection(install)
            name = self._server_name(install)
            effective = effective_server(detection, name)
        except (OSError, ValueError):
            return False
        if effective is None:
            return False
        _scope, entry = effective
        expected_scope, _path = self._path(detection, install)
        return _scope == expected_scope and install.matches_mcp_server(entry)

    def rollback(self, install: HostInstall, entries: list[EntryRef]) -> list[EntryRef]:
        from jiuwen_memory_entry.local.hosts.jsonc import edit_server

        kept: list[EntryRef] = []
        for entry in entries:
            path = entry.path
            if not path.exists():
                continue
            with file_lock(
                path.with_name(path.name + ".lock"),
                timeout=10.0,
                conflict_message="another process is modifying the WorkBuddy MCP config",
            ):
                try:
                    text = path.read_bytes().decode("utf-8")
                    data = _parse_jsonc(path, text)
                    servers = data.get("mcpServers", {})
                    record = entry.value or {}
                    name = self._server_name(install)
                    if (
                        record.get("name", name) != name
                        or not isinstance(servers, dict)
                        or not install.owned_mcp_server(servers.get(name), record.get("entry"))
                    ):
                        kept.append(entry)
                        continue
                    updated = edit_server(
                        text, data, name, None, remove_empty_parent=record.get("new_parent", False)
                    )
                except FileNotFoundError:
                    continue
                except (OSError, ValueError):
                    kept.append(entry)
                    continue
                single_server_file = set(data) == {"mcpServers"} and len(servers) == 1
                has_comments = "//" in updated or "/*" in updated
                if entry.created_file and single_server_file and not has_comments:
                    path.unlink(missing_ok=True)
                else:
                    atomic_host_text(path, updated)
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
