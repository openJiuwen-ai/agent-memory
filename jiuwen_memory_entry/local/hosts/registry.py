# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Host registry: adding a host means adding one entry, not editing install/CLI."""

from __future__ import annotations

import hashlib
import os
import shutil
import sysconfig
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from jiuwen_memory.api import Scope
from jiuwen_memory_entry.local.hosts import (
    CAPABILITIES,
    HookWriter,
    HostCapabilities,
    HostInstall,
    HostWriter,
    RetiredCleanupWriter,
    TakeoverWriter,
)
from jiuwen_memory_entry.local.scan import PathView, ProbeResult

if TYPE_CHECKING:
    from jiuwen_memory_entry.local.hooks import HookScene
    from jiuwen_memory_entry.local.install import Installation


class HookRefresher(Protocol):
    """Host-owned hook refresh and verification capability."""

    def __call__(
        self,
        install: Installation,
        host_install: HostInstall,
        known_install_ids: frozenset[str],
    ) -> tuple[str, str]: ...

_CODEX_MARKERS = ("config.toml", "auth.json", "sessions", "memories")
_HERMES_MARKERS = ("memories", "config.yaml", "state.db")
_WORKBUDDY_MARKERS = (
    "USER.md",
    "MEMORY.md",
    "SOUL.md",
    "mcp.json",
    ".mcp.json",
    "workbuddy.db",
    "settings.json",
    "models.json",
)
_LONG_TERM_TYPES = {
    "codex": ("fact",),
    "hermes": ("fact", "profile"),
    "workbuddy": ("fact", "profile", "daily_log"),
}
_NO_USER_INSTANCE = {
    "config_root": "",
    "edition": "",
    "scope": "user",
    "project_root": "",
}


@dataclass(frozen=True)
class HostSpec:
    """Everything the installer needs to know about one host."""

    name: str
    capabilities: HostCapabilities
    mcp_writer: Callable[[], HostWriter]
    hook_writer: Callable[[], HookWriter] | None = None
    skill_writer: Callable[[], HostWriter] | None = None
    retired_cleaner: Callable[[], RetiredCleanupWriter] | None = None
    default_hooks: bool = False
    native_hooks: bool = False
    manual_ok: bool = False
    syncable: bool = True
    instance: Callable[..., dict] | None = None
    upgrade_instance: Callable[..., dict | None] | None = None
    probe: Callable[[PathView], list[ProbeResult]] | None = None
    takeover: Callable[[], TakeoverWriter] | None = None
    variants: tuple[str, ...] = ("",)
    fixed_capture: str | None = None
    capture_switch: str = ""
    install_actor_axis: Literal["agent", "user"] = "agent"
    legacy_agent_profile: bool = False
    collective_memory: bool = False
    hook_scene: Callable[[], HookScene] | None = None
    document_pipelines: Callable[[dict], dict] | None = None
    hook_refresher: HookRefresher | None = None

    def install_actor(self, install_id: str, org: str) -> Scope:
        """Keep distinct installations from inheriting each other's identity."""
        suffix = hashlib.sha256(install_id.encode("utf-8")).hexdigest()[:16]
        return Scope(org=org, **{self.install_actor_axis: f"{self.name}-{suffix}"})


def _codex_instance(**_kwargs) -> dict:
    from jiuwen_memory_entry.local.hosts.codex import codex_home

    return {"config_root": str(codex_home().resolve())}


def _dsh_instance(profile: str = "", **_kwargs) -> dict:
    from jiuwen_memory_entry.local.hosts.dsh import dsh_home

    return {
        "config_root": str(dsh_home().resolve()),
        "profile": profile or "default",
    }


def _hermes_instance(profile: str = "", **_kwargs) -> dict:
    from jiuwen_memory_entry.local.hosts.hermes import hermes_home

    return {
        "config_root": str(hermes_home().resolve()),
        "profile": profile or "default",
    }


def _workbuddy_instance(
    edition: str = "", scope: str = "", project_root: str = "", **_kwargs
) -> dict:
    from jiuwen_memory_entry.local.hosts.workbuddy import workbuddy_instance

    return workbuddy_instance(
        edition=edition, scope=scope, project_root=project_root,
    )


def _swarm_instance(**_kwargs) -> dict:
    return {"config_root": str(Path.home().resolve())}


def _swarm_hook_scene() -> HookScene:
    from jiuwen_memory_entry.local.hosts import swarm_hook_scene

    return swarm_hook_scene


def _swarm_document_pipelines(config: dict) -> dict:
    from jiuwen_memory_adapter.jiuwenswarm.pipeline_profiles import configure_document_pipelines

    return configure_document_pipelines(config)


def _dsh_upgrade(entries: list[dict], choose_profile) -> dict | None:
    profiles: set[str] = set()
    for entry in entries:
        parts = Path(str(entry.get("path", ""))).parts
        if "profiles" in parts:
            index = parts.index("profiles")
            if index + 1 < len(parts):
                profiles.add(parts[index + 1])
    if len(profiles) == 1:
        chosen = next(iter(profiles))
    else:
        chosen = choose_profile(sorted(profiles))
        if chosen is None:
            return None
    return {
        "config_root": _dsh_instance()["config_root"],
        "profile": chosen,
    }


def _importable(host: str) -> tuple[str, ...]:
    """Memory types a host may import: only capabilities declared ``supported``."""
    capabilities = CAPABILITIES[host]
    types = _LONG_TERM_TYPES.get(host, ()) if capabilities.memory_import == "supported" else ()
    if capabilities.session_import == "supported":
        types = (*types, "session_turn")
    return types


def _visible_dir(view: PathView, home: Path) -> Path | None:
    """``home`` when it is a directory the view may look at, else ``None``."""
    if not view.within_roots(home) or not view.is_dir(home):
        return None
    return home.expanduser().resolve()


def _config_target(view: PathView, path: Path) -> bool:
    """An existing config file or an authorized location for a new one."""
    return view.within_roots(path) and not view.is_dir(path)


def _present(view: PathView, base: Path, names: tuple[str, ...]) -> tuple[Path, ...]:
    """Feature paths under ``base`` that exist as a file or a directory."""
    found: list[Path] = []
    for entry in names:
        path = base / entry
        if view.is_file(path) or view.is_dir(path):
            found.append(path.resolve())
    return tuple(found)


def _hermes_sources(view: PathView, base: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Keep the existing memory root and grant access to this profile's database file."""
    memories = base / "memories"
    database = base / "state.db"
    types = _importable("hermes")
    memory_types = tuple(kind for kind in types if kind != "session_turn")
    roots = (str(memories.resolve()),) if memory_types and view.is_dir(memories) else ()
    offered = memory_types if roots else ()
    # Do not offer a database symlink pointing to a different profile.
    if "session_turn" in types and view.is_file(database) and database.resolve() == database:
        return (*roots, str(database)), (*offered, "session_turn")
    return roots, offered


def _recognized(
    host: str,
    instance: dict,
    root: Path,
    importable: tuple[str, ...],
    found: Sequence[Path] = (),
    memory_roots: Sequence[str] | None = None,
    *,
    blocker: str = "",
) -> ProbeResult:
    """``found`` when a feature path exists under ``root``, otherwise ``suspected``.

    ``memory_roots`` are the source roots offered for sync; ``root`` itself when unsaid.
    """
    return ProbeResult(
        host=host,
        instance=instance,
        evidence=tuple(str(path) for path in found) or (str(root),),
        memory_roots=tuple(memory_roots) if memory_roots is not None else (str(root),),
        importable=importable,
        state="found" if found else "suspected",
        blocker="" if found else blocker,
    )


def agent_executable(*names: str, extra_dirs: Sequence[Path] = ()) -> Path | None:
    """Resolve agent launchers from PATH and standard per-user script bins.

    Desktop-launched Swarm processes may not inherit PATH additions made after
    startup. Recheck the user's saved Windows Path and standard install locations.
    """
    from jiuwen_memory_entry.local.hosts import windows_desktop

    for name in names:
        found = shutil.which(name)
        if found:
            return Path(found).resolve()

    directories = [*extra_dirs, Path.home() / ".local" / "bin"]
    for variable in ("APPDATA", "LOCALAPPDATA"):
        value = os.environ.get(variable, "").strip()
        if value:
            base = Path(value).expanduser()
            directories.extend((
                base / "uv" / "bin",
                base / "Python" / "Scripts",
                base / "npm",
            ))
    directories.extend(windows_desktop.persistent_path_directories())
    if os.name != "nt":
        directories.extend((Path("/usr/local/bin"), Path("/opt/homebrew/bin")))
    for scheme in ("nt_user", "nt"):
        try:
            scripts = sysconfig.get_path("scripts", scheme)
        except (KeyError, ValueError):
            scripts = None
        if scripts:
            directories.append(Path(scripts))

    extensions = ("", ".exe", ".cmd", ".bat")
    for directory in dict.fromkeys(directories):
        for name in names:
            for extension in extensions:
                candidate = directory / f"{name}{extension}"
                try:
                    if candidate.is_file():
                        return candidate.resolve()
                except OSError:
                    continue
    return None


def _probe_codex(view: PathView) -> list[ProbeResult]:
    from jiuwen_memory_entry.local.hosts.codex import codex_home

    home = codex_home()
    root = _visible_dir(view, home)
    executable = agent_executable("codex")
    if root is None and executable is None:
        return []
    markers = _present(view, home, _CODEX_MARKERS) if root is not None else ()
    if executable is None:
        return [
            ProbeResult(
                host="codex",
                instance=_codex_instance(),
                evidence=tuple(str(path) for path in markers),
                memory_roots=(str(home.resolve()),),
                importable=_importable("codex"),
                state="suspected",
                reason="codex command not found; existing files may be left after uninstall",
                blocker="client_not_installed",
            )
        ]
    return [
        ProbeResult(
            host="codex",
            instance=_codex_instance(),
            evidence=(str(Path(executable).resolve()), *(str(path) for path in markers)),
            memory_roots=(str(home.resolve()),),
            importable=_importable("codex"),
            state="found",
        )
    ]


def _probe_dsh(view: PathView) -> list[ProbeResult]:
    from jiuwen_memory_entry.local.hosts import windows_desktop
    from jiuwen_memory_entry.local.hosts.dsh import PROFILES, desktop_first_launch, dsh_home

    home = dsh_home()
    if not view.within_roots(home):
        return []
    root = _visible_dir(view, home)
    importable = _importable("dsh")
    directories = [
        directory
        for directory in (home / "profiles" / profile for profile in PROFILES)
        if view.is_dir(directory) and _config_target(view, directory / "cordis.patch.yml")
    ]
    dsh_command = agent_executable("dsh")
    desktop_executable = desktop_first_launch(home)
    check_desktop_program = windows_desktop.winreg is not None
    registered_dsh = desktop_executable if check_desktop_program else None
    missing_hook = dsh_command is None

    def installed(profile: str) -> bool:
        if profile == "desktop":
            return not check_desktop_program or desktop_executable is not None
        return dsh_command is not None or registered_dsh is not None

    first_found = next(
        (directory.name for directory in directories if installed(directory.name)), ""
    )
    session_profile = first_found or (directories[0].name if directories else "")
    results: list[ProbeResult] = []
    for directory in directories:
        profile = directory.name
        found = installed(profile)
        owns_sessions = bool(first_found) and profile == first_found
        reasons = (
            ["dsh command not found; hook installation is unavailable"] if missing_hook else []
        )
        if profile == "desktop" and check_desktop_program and desktop_executable is None:
            reasons.insert(
                0, "DSH desktop executable not found; profile may be left after uninstall"
            )
        if session_profile and profile != session_profile:
            reasons.append(f"sessions are shared with profile {session_profile}")
        results.append(
            ProbeResult(
                host="dsh",
                instance=_dsh_instance(profile=profile),
                evidence=(str(directory.resolve()),),
                memory_roots=(str(home.resolve()),) if owns_sessions else (),
                importable=importable if owns_sessions else (),
                state="found" if found else "suspected",
                reason="; ".join(reasons),
                blocker="" if found else "client_not_installed",
            )
        )
    desktop = home / "profiles" / "desktop"
    if desktop not in directories and _config_target(view, desktop / "cordis.patch.yml"):
        if desktop_executable:
            results.append(
                _recognized(
                    "dsh",
                    _dsh_instance(profile="desktop"),
                    home,
                    (),
                    (desktop_executable,),
                    memory_roots=(),
                )
            )
    web_profile = home / "profiles" / "web"
    if dsh_command is not None and "web" not in {directory.name for directory in directories}:
        if _config_target(view, web_profile / "cordis.patch.yml"):
            results.append(
                ProbeResult(
                    host="dsh",
                    instance=_dsh_instance(profile="web"),
                    evidence=(str(dsh_command),),
                    memory_roots=(),
                    importable=(),
                    state="suspected",
                    reason="DSH Web profile is not initialized; open it once before connecting",
                    blocker="client_not_initialized",
                )
            )
    if not results and root:
        return [
            _recognized(
                "dsh", _dsh_instance(), root, importable,
                blocker="client_not_installed",
            )
        ]
    return results


def _probe_hermes(view: PathView) -> list[ProbeResult]:
    from jiuwen_memory_entry.local.hosts.hermes import hermes_home

    home = hermes_home()
    root = _visible_dir(view, home)
    executable = agent_executable("hermes", "hermes-agent", extra_dirs=(home / "bin",))
    if root is None and executable is None:
        return []
    if root is None:
        root = home.resolve()
    memory_roots, importable = _hermes_sources(view, root)
    markers = _present(view, home, _HERMES_MARKERS) if view.within_roots(home) else ()
    results = [
        ProbeResult(
            host="hermes",
            instance=_hermes_instance(),
            evidence=(
                (str(Path(executable).resolve()), *(str(path) for path in markers))
                if executable is not None
                else tuple(str(path) for path in markers)
            ),
            memory_roots=memory_roots,
            importable=importable,
            state="found" if executable is not None else "suspected",
            reason=(
                "hermes command not found; existing files may be left after uninstall"
                if executable is None else ""
            ),
            blocker="" if executable is not None else "client_not_installed",
        )
    ]
    profiles = root / "profiles"
    if view.is_dir(profiles):
        for directory in view.list_dir(profiles):
            # Hermes reserves the default identity for the root configuration.
            if directory.name == "default" or not view.is_dir(directory):
                continue
            if directory.resolve() != directory:
                continue
            found = _present(view, directory, _HERMES_MARKERS)
            if found:
                memory_roots, importable = _hermes_sources(view, directory)
                results.append(
                    ProbeResult(
                        host="hermes",
                        instance=_hermes_instance(profile=directory.name),
                        evidence=tuple(str(path) for path in found),
                        memory_roots=memory_roots,
                        importable=importable,
                        state="found" if executable is not None else "suspected",
                        reason=(
                            "hermes command not found; profile files may be left after uninstall"
                            if executable is None else ""
                        ),
                        blocker="" if executable is not None else "client_not_installed",
                    )
                )
    return results


def workbuddy_homes() -> tuple[tuple[str, Path], ...]:
    """User-level home of each WorkBuddy edition."""
    from jiuwen_memory_entry.local.hosts.workbuddy import (
        workbuddy_homes as configured_workbuddy_homes,
    )

    return configured_workbuddy_homes()


def _plain_directory(path: Path) -> bool:
    """Exclude links and junctions, including those in parent directories."""
    try:
        return path.resolve(strict=True) == path.absolute() and path.is_dir()
    except (OSError, RuntimeError):
        return False


def workbuddy_import_projects(home: Path, max_entries: int) -> tuple[str, ...]:
    """Offer Community workspaces to the import dialog without granting file access."""
    workspaces = []
    for raw in os.environ.get("JIUWEN_WORKBUDDY_PROJECTS", "").split(os.pathsep):
        path = Path(raw.strip())
        if path.is_absolute():
            workspaces.append(path)
    # An installation pointing at a different user's config must not inherit
    # the service account's default projects.
    default = Path.home() / "WorkBuddy"
    if home == Path.home() / ".workbuddy" and _plain_directory(default):
        view = PathView([default], depth=0, max_entries=max_entries)
        workspaces.extend(view.list_dir(default))

    projects: dict[Path, None] = {}
    for workspace in workspaces:
        memory = workspace / ".workbuddy" / "memory"
        if _plain_directory(memory):
            projects[memory] = None
    return tuple(str(path) for path in projects)


def _probe_workbuddy(view: PathView) -> list[ProbeResult]:
    from jiuwen_memory_entry.local.hosts import windows_desktop
    from jiuwen_memory_entry.local.hosts.workbuddy import PERSONAL_DIR

    importable = _importable("workbuddy")
    editions = workbuddy_homes()
    projects: dict[str, list[str]] = {edition: [] for edition, _home in editions}
    project_markers = {"community": ".workbuddy", "enterprise": ".codebuddy"}
    for extra in view.extra_roots:
        for edition, marker in project_markers.items():
            for directory in view.walk_for(extra, marker):
                memory = directory / marker / "memory"
                if view.is_dir(memory):
                    projects[edition].append(str(memory))

    results: list[ProbeResult] = []
    for edition, home in editions:
        root = _visible_dir(view, home)
        product_host = {"community": "workbuddy", "enterprise": "codebuddy"}[edition]
        registered_app = (
            windows_desktop.first_launch_executable(product_host, home)
            if windows_desktop.winreg is not None
            else None
        )
        evidence = []
        if root is not None:
            for name in _WORKBUDDY_MARKERS:
                path = home / name
                visible = (
                    view.is_file(path)
                    if name in {"mcp.json", ".mcp.json"}
                    else view.is_file(path) or view.is_dir(path)
                )
                if visible:
                    evidence.append(str(path))
            if not evidence:
                for child in view.list_dir(root):
                    if PERSONAL_DIR.fullmatch(child.name) and view.is_dir(child):
                        evidence.extend(
                            str(child / name) for name in ("MEMORY.md", "USER.md")
                            if view.is_file(child / name)
                        )
        if registered_app is not None and not evidence:
            evidence.append(str(registered_app))
        registered_app_missing = (
            windows_desktop.winreg is not None and registered_app is None
        )
        if root is None and not evidence and not projects[edition]:
            continue
        first_launch = root is None and bool(evidence)
        memory_roots = (
            ((str(root),) if root is not None else ()) + tuple(projects[edition])
        )
        results.append(
            ProbeResult(
                host="workbuddy",
                instance={
                    "config_root": str(
                        (root or home).expanduser().resolve()
                    ),
                    "edition": edition,
                    "scope": "user",
                    "project_root": "",
                },
                evidence=tuple(evidence) or memory_roots,
                memory_roots=memory_roots,
                importable=importable if root is not None else (),
                state="found" if evidence and not registered_app_missing else "suspected",
                reason=(
                    "first-launch configuration will be created on connect"
                    if first_launch
                    else (
                        f"WorkBuddy {edition} executable not found; configuration may be left "
                        "after uninstall"
                        if registered_app_missing and evidence
                        else "project memory found but no user-level WorkBuddy"
                        if projects[edition] and not evidence
                        else ""
                    )
                ),
                blocker=(
                    "client_not_installed"
                    if registered_app_missing or (projects[edition] and not evidence)
                    else ""
                ),
            )
        )
    return results


def _build_specs() -> dict[str, HostSpec]:
    from jiuwen_memory_entry.local.hosts.codex import (
        CodexHookWriter,
        CodexMcpWriter,
    )
    from jiuwen_memory_entry.local.hosts.codex import refresh_hook as refresh_codex_hook
    from jiuwen_memory_entry.local.hosts.dsh import PROFILES, DshHookWriter, DshMcpWriter
    from jiuwen_memory_entry.local.hosts.hermes import (
        HermesHookWriter,
        HermesMcpWriter,
    )
    from jiuwen_memory_entry.local.hosts.hermes import refresh_hook as refresh_hermes_hook
    from jiuwen_memory_entry.local.hosts.jiuwenswarm import JiuwenSwarmWriter
    from jiuwen_memory_entry.local.hosts.skill import MemorySkillWriter
    from jiuwen_memory_entry.local.hosts.workbuddy import (
        WorkBuddyHookWriter,
        WorkBuddyMcpWriter,
    )

    specs = {
        "codex": HostSpec(
            "codex", CAPABILITIES["codex"], CodexMcpWriter, CodexHookWriter,
            skill_writer=MemorySkillWriter, default_hooks=True,
            instance=_codex_instance, probe=_probe_codex,
            hook_refresher=refresh_codex_hook,
        ),
        "dsh": HostSpec(
            "dsh", CAPABILITIES["dsh"], DshMcpWriter, DshHookWriter,
            skill_writer=MemorySkillWriter, retired_cleaner=DshHookWriter,
            instance=_dsh_instance, upgrade_instance=_dsh_upgrade,
            probe=_probe_dsh, variants=PROFILES,
        ),
        "hermes": HostSpec(
            "hermes", CAPABILITIES["hermes"], HermesMcpWriter, HermesHookWriter,
            skill_writer=MemorySkillWriter, instance=_hermes_instance, probe=_probe_hermes,
            variants=("default",), hook_refresher=refresh_hermes_hook,
        ),
        "workbuddy": HostSpec(
            "workbuddy", CAPABILITIES["workbuddy"], WorkBuddyMcpWriter,
            WorkBuddyHookWriter, skill_writer=MemorySkillWriter,
            instance=_workbuddy_instance, probe=_probe_workbuddy,
            variants=("community", "enterprise"),
        ),
        "jiuwenswarm": HostSpec(
            "jiuwenswarm", CAPABILITIES["jiuwenswarm"], JiuwenSwarmWriter,
            default_hooks=True, native_hooks=True, manual_ok=True, syncable=False,
            instance=_swarm_instance,
            fixed_capture="all", capture_switch="the Swarm memory plugin switch",
            install_actor_axis="user", legacy_agent_profile=True, collective_memory=True,
            hook_scene=_swarm_hook_scene,
            document_pipelines=_swarm_document_pipelines,
        ),
    }
    return specs


HOSTS: dict[str, HostSpec] = _build_specs()
HOST_NAMES: tuple[str, ...] = tuple(HOSTS)

# Derived views: the single source is HOSTS above.
MCP_WRITERS = {name: spec.mcp_writer for name, spec in HOSTS.items()}
HOOK_WRITERS = {
    name: spec.hook_writer for name, spec in HOSTS.items() if spec.hook_writer is not None
}
HOOK_DEFAULTS = {
    name: spec.default_hooks
    for name, spec in HOSTS.items()
    if spec.hook_writer is not None
}
SYNC_HOSTS: tuple[str, ...] = tuple(name for name, spec in HOSTS.items() if spec.syncable)
HOOK_HOSTS: tuple[str, ...] = tuple(
    name
    for name, spec in HOSTS.items()
    if spec.hook_writer is not None or spec.native_hooks
)


def get_host(name: str) -> HostSpec:
    try:
        return HOSTS[name]
    except KeyError as exc:
        raise ValueError(f"unsupported host: {name}") from exc
