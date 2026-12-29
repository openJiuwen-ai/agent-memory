# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""WorkBuddy MCP writer with three-state detection and effective-entry checks."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from jiuwen_memory.api import ValidationError
from jiuwen_memory_entry.local.hosts import (
    EntryRef,
    HostConfigConflict,
    HostInstall,
    LegacyHostConfigConflict,
    ReplacementItem,
    atomic_host_text,
    configured_host_home,
    replacement_allowed,
    windows_desktop,
)
from jiuwen_memory_entry.local.hosts.transaction import (
    FileSnapshot,
    read_text,
    restore_snapshots,
)
from jiuwen_memory_entry.local.locks import _retry_busy_file, _retryable_contention, file_lock

SERVER_PREFIX = "jiuwen-memory-"
_MEMORY_SERVER = re.compile(r"jiuwen-memory(?:-[0-9a-f]{8})?")
PERSONAL_DIR = re.compile(r"user-([a-zA-Z0-9_-]+)-personal")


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
    """Detect one edition; an unnamed request is ambiguous when both exist."""
    if edition and edition not in _EDITION_HOMES:
        return WorkBuddyDetection("absent", "", None, {})
    if edition:
        return _detect_edition(edition, project_root)
    found = [name for name, home in workbuddy_homes() if home.is_dir()]
    if len(found) > 1:
        raise ValidationError(
            "multiple WorkBuddy editions found; pass --edition community or --edition enterprise"
        )
    if not found:
        home = workbuddy_home("community")
        if windows_desktop.first_launch_executable("workbuddy", home):
            return WorkBuddyDetection(
                "no_config", "community", home.resolve(), {"user": home / "mcp.json"}
            )
        return WorkBuddyDetection("absent", "", None, {})
    detection = _detect_edition(found[0], project_root)
    if detection.state != "absent":
        return detection
    return WorkBuddyDetection("absent", "", None, {})


def _detect_edition(
    edition: str, project_root: str | Path | None
) -> WorkBuddyDetection:
    home = workbuddy_home(edition)
    if not home.is_dir():
        return WorkBuddyDetection("absent", "", None, {})
    paths = {"user": home / "mcp.json"}
    root = Path(project_root).expanduser().resolve() if project_root else None
    if root is not None:
        paths["project"] = root / ".mcp.json"
    state = "configured" if _configured(home, *paths.values()) else "no_config"
    return WorkBuddyDetection(
        state,
        edition,
        home.resolve(),
        paths,
        project_root=root,
    )


def _existing_enterprise_config(directory: Path) -> Path | None:
    for name in (".mcp.json", "mcp.json"):
        path = directory / name
        if path.is_file():
            return path
    return None


def workbuddy_home(edition: str) -> Path:
    """User-level root of one edition."""
    variable, fallback = _EDITION_HOMES[edition]
    configured = configured_host_home(variable)
    if configured:
        return Path(configured).expanduser()
    return Path.home() / fallback


def workbuddy_homes() -> tuple[tuple[str, Path], ...]:
    """Configured user-level WorkBuddy directories: community then enterprise."""
    return tuple(
        (edition, workbuddy_home(edition)) for edition in ("community", "enterprise")
    )


def workbuddy_user_home(edition: str = "") -> tuple[str, Path]:
    """Resolve one user-level edition without silently merging both products."""
    if edition:
        if edition not in _EDITION_HOMES:
            raise ValidationError(f"unknown WorkBuddy edition: {edition}")
        home = workbuddy_home(edition).expanduser()
        if not home.is_dir() and not (
            edition == "community"
            and windows_desktop.first_launch_executable("workbuddy", home)
        ):
            raise ValidationError(f"WorkBuddy {edition} user directory not found")
        return edition, home.resolve()
    found = [(name, home) for name, home in workbuddy_homes() if home.is_dir()]
    if len(found) == 1:
        name, home = found[0]
        return name, home.expanduser().resolve()
    if len(found) > 1:
        raise ValidationError(
            "multiple WorkBuddy editions found; pass --edition community or --edition enterprise"
        )
    home = workbuddy_home("community").expanduser()
    if windows_desktop.first_launch_executable("workbuddy", home):
        return "community", home.resolve()
    raise ValidationError("no WorkBuddy user directory found")


def workbuddy_instance(
    edition: str = "", scope: str = "", project_root: str = "", **_kwargs
) -> dict:
    """Instance identity for one user- or project-level WorkBuddy edition."""
    scope = scope or "user"
    selected, home = workbuddy_user_home(edition)
    if scope not in {"user", "project"}:
        raise ValidationError(f"unknown WorkBuddy scope: {scope}")
    if scope == "project":
        if not project_root:
            raise ValidationError("project scope requires --project-root")
        root = Path(project_root).expanduser()
        if not root.is_dir():
            raise ValidationError("WorkBuddy project root does not exist")
        project_root = str(root.resolve())
    elif project_root:
        raise ValidationError("--project-root requires --scope project")
    else:
        project_root = ""
    return {
        "config_root": str(home),
        "edition": selected,
        "scope": scope,
        "project_root": project_root,
    }


def workbuddy_mcp_path(install: HostInstall) -> tuple[str, str, Path]:
    """Resolve one MCP target from the explicit user/project scope."""
    edition, home = workbuddy_user_home(install.edition)
    scope = install.scope or "user"
    if scope == "user":
        if install.project_root:
            raise ValueError("--project-root requires --scope project")
        return edition, scope, home / "mcp.json"
    if scope != "project":
        raise ValueError(f"unknown WorkBuddy scope: {scope}")
    if not install.project_root:
        raise ValueError("project scope requires --project-root")
    root = Path(install.project_root).expanduser()
    if not root.is_dir():
        raise ValueError("WorkBuddy project root does not exist")
    return edition, scope, root.resolve() / ".mcp.json"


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
    def _server_name_for_id(install_id: str) -> str:
        suffix = hashlib.sha256(install_id.encode("utf-8")).hexdigest()[:8]
        return SERVER_PREFIX + suffix

    @staticmethod
    def _server_name(install: HostInstall) -> str:
        return WorkBuddyMcpWriter._server_name_for_id(install.install_id)

    @staticmethod
    def replacement_conflicts(install: HostInstall) -> tuple[ReplacementItem, ...]:
        _edition, _scope, path = workbuddy_mcp_path(install)
        data = _parse_jsonc(path, read_text(path) or "{}")
        servers = data.get("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValueError(f"{path}: 'mcpServers' is not an object")
        install.check_server_name(servers, WorkBuddyMcpWriter._server_name(install))
        stale = WorkBuddyMcpWriter._stale_servers(install, servers)
        return tuple(
            ReplacementItem("mcp", str(path), name, value)
            for name, value in servers.items()
            if _MEMORY_SERVER.fullmatch(name) and name not in stale
        )

    @staticmethod
    def recoverable_install_ids(install: HostInstall) -> tuple[str, ...]:
        _edition, _scope, path = workbuddy_mcp_path(install)
        servers = _jsonc(path).get("mcpServers")
        if not isinstance(servers, dict):
            return ()
        return tuple(dict.fromkeys(WorkBuddyMcpWriter._stale_servers(install, servers).values()))

    @staticmethod
    def _lock_path(path: Path) -> Path:
        return path.parent.parent / f".{path.parent.name}.{path.name}.lock"

    @classmethod
    def _stale_servers(cls, install: HostInstall, servers: dict) -> dict[str, str]:
        stale: dict[str, str] = {}
        for existing_name, existing_entry in servers.items():
            stale_id = install.stale_mcp_install_id(existing_entry)
            if stale_id and existing_name == cls._server_name_for_id(stale_id):
                stale[existing_name] = stale_id
        return stale

    @staticmethod
    def _replace_servers(
        text: str, data: dict, name: str, replace_mcp: bool
    ) -> str:
        from jiuwen_memory_entry.local.hosts.jsonc import edit_server

        servers = data["mcpServers"]
        for old_name in tuple(servers):
            if old_name == name or not _MEMORY_SERVER.fullmatch(old_name):
                continue
            if not replace_mcp:
                raise HostConfigConflict("WorkBuddy already has a different Jiuwen Memory server")
            text = edit_server(text, data, old_name, None)
            del servers[old_name]
        return text

    def merge(self, install: HostInstall) -> list[EntryRef]:
        from jiuwen_memory_entry.local.hosts.jsonc import edit_server

        edition, scope, path = workbuddy_mcp_path(install)
        name = self._server_name(install)
        launch = install.mcp_server()
        lock_path = self._lock_path(path)
        snapshot = None
        try:
            with file_lock(
                lock_path,
                timeout=10.0,
                conflict_message="another process is modifying the WorkBuddy MCP config",
            ):
                before = read_text(path)
                text = before or "{}"
                data = _parse_jsonc(path, text)
                servers = data.get("mcpServers", {})
                if not isinstance(servers, dict):
                    raise ValueError(f"{path}: 'mcpServers' is not an object")
                install.check_server_name(servers, name)
                stale = self._stale_servers(install, servers)
                same_entry = servers.get(name)
                same_unowned = (
                    name in servers
                    and not install.owned_mcp_server(same_entry, ignore_defaults=True)
                    and name not in stale
                )
                current_replacements = tuple(
                    ReplacementItem("mcp", str(path), old_name, value)
                    for old_name, value in servers.items()
                    if _MEMORY_SERVER.fullmatch(old_name) and old_name not in stale
                )
                replace_mcp = replacement_allowed(install, "mcp", current_replacements)
                if not replace_mcp and "jiuwen-memory" in servers and name != "jiuwen-memory":
                    raise HostConfigConflict(
                        "WorkBuddy already has a different Jiuwen Memory server"
                    )
                if same_unowned and not replace_mcp:
                    if install.legacy_mcp_without_home(same_entry):
                        raise LegacyHostConfigConflict()
                    raise HostConfigConflict(
                        f"{path}: the existing {name} server was modified"
                    )
                after = (
                    self._replace_servers(text, data, name, True)
                    if replace_mcp
                    else text
                )
                current_data = _parse_jsonc(path, after)
                current_servers = current_data.get("mcpServers", {})
                for stale_name in stale:
                    if stale_name == name or stale_name not in current_servers:
                        continue
                    after = edit_server(after, current_data, stale_name, None)
                    current_data = _parse_jsonc(path, after)
                    current_servers = current_data.get("mcpServers", {})
                if current_servers.get(name) != launch:
                    after = edit_server(after, current_data, name, launch)
                if after != text:
                    atomic_host_text(path, after)
            snapshot = FileSnapshot(path, before, after, lock_path)
            stale_ids = list(dict.fromkeys(stale.values()))
            value = {
                "install_id": install.install_id,
                "scope": scope,
                "name": name,
                "edition": edition,
                "project_root": install.project_root,
                "entry": launch,
                "new_parent": "mcpServers" not in data,
            }
            if stale_ids:
                value["previous_install_id"] = stale_ids[0]
            if len(stale_ids) > 1:
                value["previous_install_ids"] = stale_ids
            return [
                EntryRef(
                    path=path,
                    section=f"mcpServers.{name}",
                    value=value,
                    raw=name,
                    layer="mcp",
                    created_file=before is None,
                    snapshots=(snapshot,),
                )
            ]
        except BaseException as exc:
            try:
                skipped = restore_snapshots([snapshot] if snapshot is not None else [])
                if skipped:
                    exc.add_note(
                        "WorkBuddy MCP files changed after merge; kept: "
                        + ", ".join(str(path) for path in skipped)
                    )
            except BaseException as cleanup_error:
                exc.add_note(f"WorkBuddy MCP merge cleanup failed: {cleanup_error!r}")
            raise

    def verify(self, install: HostInstall) -> bool:
        try:
            if install.config_root is not None and install.scope == "user":
                path = install.config_root / "mcp.json"
            else:
                _edition, _scope, path = workbuddy_mcp_path(install)
        except (OSError, ValueError, ValidationError):
            return False
        name = self._server_name(install)
        try:
            return path.is_file() and install.matches_mcp_server(_servers(path).get(name))
        except (OSError, ValueError):
            return False

    @_retry_busy_file
    def rollback(self, install: HostInstall, entries: list[EntryRef]) -> list[EntryRef]:
        from jiuwen_memory_entry.local.hosts.jsonc import edit_server

        kept: list[EntryRef] = []
        for entry in entries:
            path = entry.path
            if not path.exists():
                continue
            with file_lock(
                self._lock_path(path),
                timeout=10.0,
                conflict_message="another process is modifying the WorkBuddy MCP config",
            ):
                try:
                    text = path.read_bytes().decode("utf-8")
                    data = _parse_jsonc(path, text)
                    servers = data.get("mcpServers", {})
                    record = entry.value or {}
                    name = self._server_name(install)
                    if record.get("name", name) != name or not isinstance(servers, dict):
                        kept.append(entry)
                        continue
                    install.check_server_name(servers, name)
                    if name not in servers:
                        continue
                    if not install.owned_mcp_server(
                        servers[name], record.get("entry"), ignore_defaults=True
                    ):
                        kept.append(entry)
                        continue
                    updated = edit_server(
                        text, data, name, None, remove_empty_parent=record.get("new_parent", False)
                    )
                except FileNotFoundError:
                    continue
                except (OSError, ValueError) as exc:
                    if _retryable_contention(exc):
                        raise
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
    unavailable_code = ""

    @staticmethod
    def available(install: HostInstall | None = None) -> bool:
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
