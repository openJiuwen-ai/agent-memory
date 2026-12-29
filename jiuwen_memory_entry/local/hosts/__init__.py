# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Host writers for ``connect``: merge this tool's entries into host configuration.

The local service owns memory; each host gets one install with its own principal and
token. Host files are merged — existing entries written by other tools are preserved
verbatim, and rollback only removes entries this tool wrote.
"""

from __future__ import annotations

import os
import re
import stat
import sys
import tempfile
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from jiuwen_memory.api import ValidationError
from jiuwen_memory_entry.local.hosts.transaction import FileSnapshot

NATIVE_HOST_HOMES = {
    "JIUWEN_CODEX_HOME": "CODEX_HOME",
    "JIUWEN_DSH_HOME": "DSH_HOME",
    "JIUWEN_HERMES_HOME": "HERMES_HOME",
    "JIUWEN_WORKBUDDY_HOME": "WORKBUDDY_CONFIG_DIR",
}
_RESTORE_HOME: ContextVar[tuple[str, str]] = ContextVar("restore_home", default=("", ""))
_INSPECT_HOME: ContextVar[tuple[str, str]] = ContextVar("inspect_home", default=("", ""))
_SCOPED_HOST_HOMES: ContextVar[Mapping[str, str]] = ContextVar(
    "scoped_host_homes", default={}
)


def _without_mcp_defaults(entry: object) -> object:
    """Drop only host-written fields equal to their implicit stdio defaults."""
    if not isinstance(entry, dict):
        return entry
    kept = {}
    for key, value in entry.items():
        if key == "disabled" and value is False:
            continue
        if key == "enabled" and value is True:
            continue
        if key == "transport" and value == "stdio":
            continue
        kept[key] = value
    return kept


@contextmanager
def _restore_host_home(name: str, root: str):
    """Scope a missing home fallback to this restore, including probes and writers."""
    token = _RESTORE_HOME.set((name, root))
    try:
        yield
    finally:
        _RESTORE_HOME.reset(token)


@contextmanager
def scoped_host_homes(homes: Mapping[str, str]):
    """Provide saved host homes to read-only checks without changing os.environ."""
    token = _SCOPED_HOST_HOMES.set(homes)
    try:
        yield
    finally:
        _SCOPED_HOST_HOMES.reset(token)


@contextmanager
def inspect_host_home(name: str, root: str):
    """Inspect the recorded instance, independently of the service's environment."""
    token = _INSPECT_HOME.set((name, root))
    try:
        yield
    finally:
        _INSPECT_HOME.reset(token)


def configured_host_home(name: str, env: Mapping[str, str] | None = None) -> str:
    """Resolve explicit env, restore scope, saved grant scope; empty uses the platform default."""
    variable, root = _INSPECT_HOME.get()
    if env is None and name == variable:
        return root
    source = os.environ if env is None else env
    native = NATIVE_HOST_HOMES.get(name, name)
    configured = source.get(name, "").strip() or source.get(native, "").strip()
    if configured or env is not None:
        return configured
    variable, root = _RESTORE_HOME.get()
    if name == variable:
        return root
    scoped = _SCOPED_HOST_HOMES.get()
    return scoped.get(name, "").strip()


@dataclass(frozen=True)
class HostInstall:
    """What a host writer needs to know about one installation."""

    install_id: str
    host: str
    connector_id: str
    project: str
    interpreter: str = ""
    profile: str = ""
    edition: str = ""
    scope: str = ""
    project_root: str = ""
    memory_home: str = ""
    http_url: str = ""
    launcher_override: str = ""
    previous_install_id: str = ""
    previous_install_ids: tuple[str, ...] = ()
    recoverable_install_ids: tuple[str, ...] = ()
    replacements: tuple[ReplacementItem, ...] = ()
    preserve_skill_install_ids: tuple[str, ...] = ()
    current_install_ids: tuple[str, ...] = ()
    hooks_enabled: bool = True
    require_replacement_confirmation: bool = False
    config_root: Path | None = None
    previous_interpreter: str = ""
    checkpoint_skill: Callable[[EntryRef], None] | None = field(
        default=None, repr=False, compare=False
    )
    recorded_hooks: tuple[EntryRef, ...] = field(default=(), repr=False, compare=False)

    def mcp_server(self) -> dict:
        """The managed stdio launch settings shared by host writers and verification."""
        env = {"JIUWEN_MEMORY_INSTALL": self.install_id}
        if self.http_url:
            env["JIUWEN_MEMORY_HTTP_URL"] = self.http_url
            env["JIUWEN_MEMORY_HTTP_STATE"] = self.memory_home
        elif self.memory_home:
            env["JIUWEN_MEMORY_HOME"] = self.memory_home
        return {
            "command": self.interpreter or sys.executable,
            "args": ["-m", "jiuwen_memory_adapter.continuity.mcp"],
            "env": env,
        }

    def references_installation(self, entry: object) -> bool:
        """A renamed launch can still use this installation's credential."""
        env = entry.get("env") if isinstance(entry, dict) else None
        return isinstance(env, dict) and env.get("JIUWEN_MEMORY_INSTALL") == self.install_id

    def check_server_name(self, servers: dict, expected: str) -> None:
        """Refuse to add a second launch for an installation under a different name."""
        if self.install_id and any(
            self.references_installation(value)
            for name, value in servers.items() if name != expected
        ):
            raise HostConfigConflict("the Jiuwen Memory server was renamed or copied")

    def matches_mcp_server(self, entry: object) -> bool:
        return (
            isinstance(entry, dict)
            and all(entry.get(key) == value for key, value in self.mcp_server().items())
            and not any(entry.get(key) for key in ("url", "cwd", "env_vars"))
            and entry.get("transport", "stdio") == "stdio"
            and entry.get("enabled") is not False
            and entry.get("disabled") is not True
        )

    def owned_mcp_server(
        self, entry: object, snapshot: dict | None = None, *, ignore_defaults: bool = False
    ) -> bool:
        """Match an entry for this installation, including its legacy shape.

        With ``ignore_defaults`` (WorkBuddy), host-written defaults equivalent to an
        omitted field do not change ownership; every other difference is preserved as
        a user modification. Other callers keep exact comparison, including rollback.
        Without a snapshot, both shapes must carry this installation's ID. Accepting
        its home-less legacy entry does not establish ownership of a different ID.
        """
        if snapshot is not None:
            if ignore_defaults:
                return _without_mcp_defaults(entry) == _without_mcp_defaults(snapshot)
            return entry == snapshot
        if ignore_defaults:
            entry = _without_mcp_defaults(entry)
        launch = self.mcp_server()
        if entry == launch:
            return True
        if self.previous_interpreter and not self.http_url and self.memory_home:
            # Only an exact same-install, same-home entry may change its executable.
            if entry == {**launch, "command": self.previous_interpreter}:
                return True
        legacy = {
            **launch,
            "env": {"JIUWEN_MEMORY_INSTALL": self.install_id},
            "command": self.interpreter
            or (sys.executable if self.host in {"codex", "dsh"} else "python"),
        }
        return entry == legacy

    def orphaned_local_install(self, install_id: object) -> bool:
        """Recognize a removed installation in this same Local service directory."""
        if self.http_url or not self.memory_home or not isinstance(install_id, str):
            return False
        if install_id == self.install_id or not re.fullmatch(
            rf"{re.escape(self.host)}-[0-9a-f]{{16}}", install_id
        ):
            return False
        root = Path(self.memory_home)
        if not root.is_absolute() or not root.is_dir():
            return False
        try:
            (root / "installs" / install_id).lstat()
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return False

    def retired_install_ids(self) -> tuple[str, ...]:
        """Return orphaned Local install IDs handed over by MCP recovery."""
        candidates = (self.previous_install_id, *self.previous_install_ids)
        return tuple(
            dict.fromkeys(
                item for item in candidates if self.orphaned_local_install(item)
            )
        )

    def stale_mcp_install_id(self, entry: object) -> str:
        """Allow reconnecting a standard Local bridge left by a removed install.

        Unlike owned_mcp_server, this replaces a different installation ID. Recovery
        requires an explicit matching JIUWEN_MEMORY_HOME and an absolute recognized
        executable path. A bridge from another home is accepted only for the legacy
        default home when its install directory is absent there too; that dead
        registration cannot serve its host. Home-less legacy entries and bare commands
        are outside this automatic recovery contract, even if the old ID is absent
        here. Recognized home-less entries instead receive migration guidance through
        legacy_mcp_without_home; users must verify ownership before updating them.

        This check permits merge recovery and excludes the same entry from
        replacement preflight. Rollback ownership remains snapshot-based; only
        WorkBuddy ignores equivalent host defaults there.
        """
        entry = _without_mcp_defaults(entry)
        if not isinstance(entry, dict) or set(entry) != {"command", "args", "env"}:
            return ""
        if entry.get("args") != ["-m", "jiuwen_memory_adapter.continuity.mcp"]:
            return ""
        env = entry.get("env")
        if not isinstance(env, dict) or set(env) != {
            "JIUWEN_MEMORY_INSTALL", "JIUWEN_MEMORY_HOME"
        }:
            return ""
        install_id = env.get("JIUWEN_MEMORY_INSTALL")
        if not isinstance(install_id, str) or not self.orphaned_local_install(install_id):
            return ""
        old_home = env.get("JIUWEN_MEMORY_HOME")
        command = entry.get("command")
        if not isinstance(old_home, str) or not isinstance(command, str):
            return ""
        if not Path(old_home).is_absolute() or not Path(command).is_absolute():
            return ""
        if not re.fullmatch(
            r"(?:python(?:\d+(?:\.\d+)*)?w?|workswarm|jiuwenswarm)(?:\.exe)?",
            Path(command).name,
            re.IGNORECASE,
        ):
            return ""
        from jiuwen_memory_entry.local.home import default_home

        try:
            old_root = Path(old_home).resolve()
            if old_root == Path(self.memory_home).resolve():
                return install_id
            if old_root != default_home().root.resolve():
                return ""
            try:
                (old_root / "installs" / install_id).lstat()
                return ""
            except FileNotFoundError:
                return install_id
            except OSError:
                return ""
        except (OSError, RuntimeError, ValueError, ValidationError):
            return ""

    def legacy_mcp_without_home(self, entry: object) -> bool:
        """Recognize an ambiguous old bridge for guidance, never for takeover."""
        if self.http_url:
            return False
        entry = _without_mcp_defaults(entry)
        if not isinstance(entry, dict) or set(entry) != {"command", "args", "env"}:
            return False
        if entry.get("args") != ["-m", "jiuwen_memory_adapter.continuity.mcp"]:
            return False
        env = entry.get("env")
        if not isinstance(env, dict) or set(env) != {"JIUWEN_MEMORY_INSTALL"}:
            return False
        install_id = env.get("JIUWEN_MEMORY_INSTALL")
        if not isinstance(install_id, str) or not re.fullmatch(
            rf"{re.escape(self.host)}-[0-9a-f]{{16}}", install_id
        ):
            return False
        command = entry.get("command")
        if not isinstance(command, str):
            return False
        if self.host == "hermes" and command == "python":
            return True
        return Path(command).is_absolute() and bool(re.fullmatch(
            r"(?:python(?:\d+(?:\.\d+)*)?w?|workswarm|jiuwenswarm)(?:\.exe)?",
            Path(command).name,
            re.IGNORECASE,
        ))


class HostConfigConflict(ValueError):
    """A named host entry already belongs to the user or has been edited."""

    code = "host_config_conflict"


class LauncherUnavailableError(RuntimeError):
    """A host operation needs a local executable that could not be resolved."""

    code = "launcher_unavailable"


class LegacyHostConfigConflict(HostConfigConflict):
    """An old bridge lacks the service directory needed to establish ownership."""

    code = "legacy_host_config"

    def __init__(self) -> None:
        super().__init__(
            "The legacy jiuwen-memory MCP entry has no JIUWEN_MEMORY_HOME; its service "
            "directory cannot be verified. Back up the host configuration and check the "
            "original service records or backups. Only after confirming this abandoned "
            "entry belongs to the current Local service, add its absolute JIUWEN_MEMORY_HOME "
            "and an absolute bridge interpreter path, then reconnect. Keep entries belonging "
            "to other services and do not delete memory data or installation directories."
        )


class SkillConfigConflict(HostConfigConflict):
    """The shared Agent Skill is not owned by this installation."""


@dataclass(frozen=True)
class ReplacementItem:
    """One existing managed entry that an explicit connect would replace or remove."""

    layer: Literal["mcp", "skill", "hook"]
    path: str
    name: str
    value: object = field(repr=False)
    action: Literal["replace", "remove", "transfer"] = "replace"

    def public(self) -> dict[str, str]:
        return {
            "layer": self.layer,
            "path": self.path,
            "name": self.name,
            "action": self.action,
        }


def replacement_allowed(
    install: HostInstall, layer: str, current: tuple[ReplacementItem, ...]
) -> bool:
    """Allow only the exact layer entries the user was shown before taking a lock."""
    approved = tuple(item for item in install.replacements if item.layer == layer)
    if not approved or not current:
        return False
    if _replacement_order(current) != _replacement_order(approved):
        raise HostConfigConflict(
            f"existing {layer} configuration changed; review the replacement again"
        )
    return True


def _replacement_order(items: tuple[ReplacementItem, ...]) -> tuple[ReplacementItem, ...]:
    return tuple(
        sorted(
            items,
            key=lambda item: (item.layer, item.path, item.name, item.action, repr(item.value)),
        )
    )


def atomic_host_text(path: Path, text: str) -> None:
    """Publish complete UTF-8 host configuration."""
    atomic_host_bytes(path, text.encode("utf-8"))


def atomic_host_bytes(path: Path, content: bytes) -> None:
    """Publish complete host configuration, carrying forward POSIX mode bits."""
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = 0o600
    if os.name != "nt":
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            pass
    stream = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(content)
        if os.name != "nt":
            os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


CleanupStatus = Literal["modified", "incomplete"]


@dataclass(frozen=True)
class EntryRef:
    """One merged host entry, enough to verify and roll it back."""

    path: Path
    section: str
    value: object
    raw: str = field(default="")
    layer: str = "mcp"
    created_file: bool = False
    created_dirs: tuple[Path, ...] = ()
    cleanup_status: CleanupStatus = "modified"
    snapshots: tuple[FileSnapshot, ...] = field(default=(), repr=False, compare=False)
    restore_side_effects: bool = field(default=False, repr=False, compare=False)
    undo_value: object = field(default=None, repr=False, compare=False)
    record: bool = field(default=True, repr=False, compare=False)


class PartialHostWriteError(ValueError):
    """A host operation failed after making changes that still need rollback."""

    def __init__(self, message: str, entries: list[EntryRef]):
        super().__init__(message)
        self.entries = entries


class HostWriter(Protocol):
    def merge(self, install: HostInstall) -> list[EntryRef]:
        ...

    def verify(self, install: HostInstall) -> bool:
        ...

    def rollback(self, install: HostInstall, entries: list[EntryRef]) -> list[EntryRef]:
        """Remove this tool's entries; return entries kept because the user changed them."""
        ...


class TakeoverWriter(Protocol):
    """Optional layer that turns a host's own memory off for one installation."""

    def current(self, install: HostInstall) -> object | None:
        """The own-memory setting as it is now; ``None`` when it is not set."""
        ...

    def disable(self, install: HostInstall) -> EntryRef:
        """Switch the host's own memory off; return the entry, original value included."""
        ...

    def restore(self, install: HostInstall, entry: EntryRef) -> bool:
        """Put the recorded value back; ``False`` when the user changed it since."""
        ...


Cap = Literal["supported", "unverified", "unsupported"]


@dataclass(frozen=True)
class HostCapabilities:
    mcp: Cap
    auto_recall: Cap
    auto_capture: Cap
    memory_import: Cap
    session_import: Cap
    takeover: Cap = "unverified"


CAPABILITIES: dict[str, HostCapabilities] = {
    "codex": HostCapabilities("supported", "supported", "supported", "supported", "supported"),
    "dsh": HostCapabilities(
        "supported", "supported", "supported", "unsupported", "supported",
        takeover="unsupported",
    ),
    "hermes": HostCapabilities(
        "supported", "supported", "supported", "supported", "supported"
    ),
    "workbuddy": HostCapabilities(
        "supported", "unverified", "unverified", "supported", "unsupported"
    ),
    "jiuwenswarm": HostCapabilities(
        "supported", "supported", "supported", "supported", "supported"
    ),
}


class HookWriter(HostWriter, Protocol):
    """Optional automatic-recall layer for a host."""

    requires_plugin: bool
    unavailable_code: str

    def available(self, install: HostInstall | None = None) -> bool:
        ...

    def preflight(self, install: HostInstall) -> list[str]:
        """Human-readable confirmations required before enabling this hook."""
        ...


class RetiredCleanupWriter(Protocol):
    """Optional host port for cleaning up retired Local installations' external assets."""

    def cleanup_retired(
        self,
        install: HostInstall,
        *,
        root: Path | None = None,
        raise_on_corrupt: bool = True,
    ) -> list[EntryRef]:
        ...

    def cleanup_on_disconnect(
        self,
        install: HostInstall,
        entries: list[EntryRef],
        *,
        root: Path | None = None,
    ) -> list[EntryRef]:
        ...


# Writer maps live in registry; this package only re-exports them lazily so the
# capability matrix and the host inventory cannot drift into two copies.


def __getattr__(name: str):
    if name in {"MCP_WRITERS", "HOOK_WRITERS", "HOOK_DEFAULTS"}:
        from jiuwen_memory_entry.local.hosts import registry

        maps = {
            "MCP_WRITERS": registry.MCP_WRITERS,
            "HOOK_WRITERS": registry.HOOK_WRITERS,
            "HOOK_DEFAULTS": registry.HOOK_DEFAULTS,
        }
        value = maps.get(name)
        if value is None:
            raise AttributeError(name)
        globals()[name] = value
        return value
    raise AttributeError(name)
