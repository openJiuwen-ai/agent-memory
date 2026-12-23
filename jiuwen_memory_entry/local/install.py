# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""``connect`` / ``disconnect``: one install per host, idempotent and resumable (F17 D5).

Every step derives its work from actual state (token file, service.yaml, install
record), so a crash between a side effect and its bookkeeping is repaired by re-running
``connect``. The install record is a progress cache, never the source of truth.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import shutil
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from jiuwen_memory.api import (
    ConflictError,
    LocalTokenStore,
    PermissionDeniedError,
    Role,
    Scope,
    ValidationError,
    issue_token,
    token_digest,
)
from jiuwen_memory_entry.local import discovery as discovery_module
from jiuwen_memory_entry.local.client import ServiceClient, ServiceUnavailable
from jiuwen_memory_entry.local.discovery import _recorded_interpreter
from jiuwen_memory_entry.local.home import MemoryHome, _write_private, resolve_home
from jiuwen_memory_entry.local.hosts import (
    CAPABILITIES,
    EntryRef,
    HostConfigConflict,
    HostInstall,
    LauncherUnavailableError,
    PartialHostWriteError,
    ReplacementItem,
    SkillConfigConflict,
    _without_mcp_defaults,
)
from jiuwen_memory_entry.local.hosts.registry import HOSTS
from jiuwen_memory_entry.local.hosts.transaction import restore_snapshots
from jiuwen_memory_entry.local.locks import file_lock
from jiuwen_memory_entry.local.maintenance import ensure_membership
from jiuwen_memory_entry.local.mcp_check import VERIFIED, BridgeCheckError, check_bridge

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from jiuwen_memory_entry.local.scan import ScanIgnoreSnapshot

CAPTURES = ("off", "task", "all")
DEFAULT_CAPTURE = "task"
STATE_INSTALLING = "installing"
STATE_CONNECTED = "connected"
STATE_DISCONNECTED = "disconnected"
SWARM_CLEANUP_REQUIRED = "complete Swarm cleanup before reconnecting"
SETTINGS_LOCK_TIMEOUT = 10.0
TAKEOVER_NEEDS_SYNC = "sync must complete before takeover"
TAKEOVER_USER_CHANGED = (
    "the user changed the host's own memory setting; the user's value was kept"
)


def _settings_lock(home: MemoryHome):
    return file_lock(
        home.service_config.with_name("service.yaml.lock"),
        timeout=SETTINGS_LOCK_TIMEOUT,
        conflict_message="another connect is updating service.yaml",
    )


@dataclass(frozen=True)
class InstanceRef:
    kind: str
    config_root: str
    profile: str = ""
    edition: str = ""
    scope: str = ""
    project_root: str = ""

    def matches(self, other: InstanceRef) -> bool:
        return bool(self.config_root) and self == other


@dataclass(frozen=True)
class Installation:
    install_id: str
    host: str
    connector_id: str
    actor: Scope
    project: str
    capture: str = DEFAULT_CAPTURE
    state: str = STATE_INSTALLING
    entries: list[dict] = field(default_factory=list)
    created_at: float = 0.0
    hooks: bool = True
    sync: dict = field(default_factory=dict)
    profile: str = ""
    edition: str = ""
    instance: InstanceRef | None = None
    takeover: dict = field(default_factory=dict)
    mcp_check: str = ""
    disconnected_profiles: tuple[str, ...] = ()
    replacement_record_ids: tuple[str, ...] = ()
    worker_scoped: bool = False
    swarm_restore: bool = False
    swarm_pending: str = ""
    bridge_interpreter: str = ""


INSTANCE_FIELDS = ("config_root", "profile", "edition", "scope", "project_root")


def canonical_instance(host: str, instance: dict) -> InstanceRef:
    """Normalize DSH path identity before matching or deriving a lock key."""
    fields = {name: str(instance.get(name, "")) for name in INSTANCE_FIELDS}
    if host == "dsh" and fields["config_root"]:
        from jiuwen_memory_entry.local.hosts.dsh import canonical_config_root

        fields["config_root"] = canonical_config_root(fields["config_root"])
    return InstanceRef(host, **fields)


def install_instance_ref(install: Installation) -> InstanceRef:
    """Read the instance identity from current and older install records."""
    ref = install.instance or InstanceRef(install.host, "")
    profile = ref.profile or install.profile
    edition = ref.edition or install.edition
    root = ref.config_root
    if not root:
        # Early records stored only the files the writer actually touched.
        roots = set()
        hermes_profiles = set()
        for entry in install.entries:
            path = Path(str(entry.get("path", "")))
            if not path.is_absolute():
                continue
            if install.host == "codex" and path.name in {"config.toml", "hooks.json"}:
                roots.add(path.parent)
            elif (
                install.host == "dsh"
                and path.name == "cordis.patch.yml"
                and path.parent.parent.name == "profiles"
            ):
                roots.add(path.parents[2])
            elif install.host == "hermes" and path.name == "config.yaml":
                if path.parent.parent.name == "profiles":
                    roots.add(path.parents[2])
                    hermes_profiles.add(path.parent.name)
                else:
                    roots.add(path.parent)
                    hermes_profiles.add("default")
        if len(roots) == 1 and len(hermes_profiles) <= 1:
            root = str(roots.pop())
            profile = profile or next(iter(hermes_profiles), "")
    if install.host == "hermes":
        profile = profile or "default"
    ref = replace(
        ref,
        kind=install.host,
        profile=profile,
        edition=edition,
        config_root=root,
        scope=ref.scope or ("user" if install.host == "workbuddy" else ""),
    )
    if install.host == "dsh" and root:
        from jiuwen_memory_entry.local.hosts.dsh import canonical_config_root

        ref = replace(ref, config_root=canonical_config_root(root))
    return ref


@dataclass(frozen=True)
class DshProfileStatus:
    """Ownership of one concrete DSH profile, independent of scan bookkeeping."""

    state: str
    install_ids: tuple[str, ...] = ()

    @property
    def install_id(self) -> str:
        return self.install_ids[0] if len(self.install_ids) == 1 else ""


@dataclass(frozen=True)
class DshRecordCleanup:
    """One bounded confirmation to remove superseded installation records."""

    install_id: str
    record_ids: tuple[str, ...]
    token: str


def _all_installs(home: MemoryHome) -> list[Installation]:
    if not home.installs_dir.is_dir():
        return []
    found = []
    for record in sorted(home.installs_dir.glob("*/install.json")):
        install = _load_install(home, record.parent.name)
        if install is not None:
            found.append(install)
    return found


def dsh_profile_status(
    home: MemoryHome, instance: InstanceRef, *, installs: Sequence[Installation] | None = None,
) -> DshProfileStatus:
    """Return whether a concrete profile may be connected and by which record."""
    known = _all_installs(home) if installs is None else installs
    return dsh_profile_ownership(known, instance)


def _is_legacy_dsh_identity(install: Installation) -> bool:
    return install_instance_ref(install).profile not in HOSTS["dsh"].variants


def _occupies_dsh_profile(install: Installation) -> bool:
    if install.state != STATE_DISCONNECTED:
        return True
    if install.entries:
        return True
    return not _is_legacy_dsh_identity(install)


def dsh_profile_ownership(
    installs: Sequence[Installation], instance: InstanceRef,
) -> DshProfileStatus:
    """Apply the DSH ownership rules to an already-read installation list."""
    if instance.kind != "dsh" or instance.profile not in HOSTS["dsh"].variants:
        raise ValidationError("DSH ownership requires desktop or web")
    ref = canonical_instance(instance.kind, asdict(instance))
    matching = [
        item for item in installs
        if item.host == "dsh" and any(known.matches(ref) for known in covered_instances(item))
    ]
    matching = [item for item in matching if _occupies_dsh_profile(item)]
    pending = tuple(item.install_id for item in matching if item.swarm_pending == "cleanup")
    if pending:
        return DshProfileStatus("cleanup", pending)
    active = [
        item for item in matching if item.state in {STATE_CONNECTED, STATE_INSTALLING}
    ]
    planned_cleanup = (
        set(active[0].replacement_record_ids) if len(active) == 1 else set()
    )
    retained = []
    for item in matching:
        if item.state != STATE_DISCONNECTED or item.install_id in planned_cleanup:
            continue
        retained.append(item)
    shared = []
    for item in retained:
        covered = []
        for recorded_ref in covered_instances(item):
            covered.append(canonical_instance("dsh", asdict(recorded_ref)))
        if tuple(covered) != (ref,):
            shared.append(item)
    disconnected = [item for item in matching if item.state == STATE_DISCONNECTED]
    multiple_active = len(active) > 1
    if multiple_active or (active and shared):
        records = {item.install_id: item for item in (*active, *retained, *disconnected)}
        return DshProfileStatus("conflict", tuple(sorted(records)))
    legacy_active = [item for item in active if _is_legacy_dsh_identity(item)]
    if legacy_active:
        return DshProfileStatus(
            "conflict", tuple(sorted(item.install_id for item in legacy_active))
        )
    if active:
        state = "connected" if active[0].state == STATE_CONNECTED else "installing"
        return DshProfileStatus(state, (active[0].install_id,))
    if disconnected:
        current = max(disconnected, key=lambda item: item.created_at)
        return DshProfileStatus("disconnected", (current.install_id,))
    return DshProfileStatus("available")


def covered_instances(install: Installation) -> tuple[InstanceRef, ...]:
    """Instances covered by the install, including early shared DSH records."""
    ref = install_instance_ref(install)
    if install.host == "dsh" and ref.profile in {"", "default"}:
        supported = HOSTS["dsh"].variants
        # Keep explicitly recorded legacy siblings in the same install for safe removal.
        profiles = (*supported, "dsh-tui")
        recorded = set(install.disconnected_profiles)
        for entry in install.entries:
            value = entry.get("value")
            if isinstance(value, dict) and value.get("profile") in profiles:
                recorded.add(value["profile"])
            path = Path(str(entry.get("path", "")))
            if path.name == "cordis.patch.yml" and path.parent.name in profiles:
                recorded.add(path.parent.name)
        if not recorded and install.state == STATE_DISCONNECTED:
            return ()
        # Older live shared records lack per-profile entries.
        covered = [name for name in profiles if name in recorded] or supported
        return tuple(replace(ref, profile=name) for name in covered)
    return (ref,)


def host_directory_matches(ref: InstanceRef) -> bool:
    current = HOSTS[ref.kind].instance(
        profile=ref.profile, edition=ref.edition, scope=ref.scope, project_root=ref.project_root,
    )
    if ref.kind == "dsh":
        return bool(ref.config_root) and canonical_instance("dsh", asdict(ref)).config_root == (
            canonical_instance("dsh", current).config_root
        )
    return bool(ref.config_root) and Path(current["config_root"]) == Path(ref.config_root)


@dataclass(frozen=True)
class ConnectResult:
    install_id: str
    state: str
    failed_step: int | None = None
    message: str = ""
    issue: str = ""


@dataclass(frozen=True)
class HostWriteResult:
    entries: list[EntryRef]


@dataclass(frozen=True)
class ReplacementCheck:
    """Read-only result used before asking for or applying an access replacement."""

    items: tuple[ReplacementItem, ...]
    known_residual: bool = False
    token: str = ""
    record_ids: tuple[str, ...] = ()


def _settings(home: MemoryHome) -> dict:
    from jiuwen_memory_entry.core.config_loader import load_layer

    return load_layer(str(home.service_config))


def _token_db(home: MemoryHome, settings: dict) -> str:
    params = (
        settings.get("memory_api", {})
        .get("authenticator", {})
        .get("default", {})
        .get("params", {})
    )
    path = str(params.get("db_path", "")).strip()
    return home.storage_path(path) if path else str(home.data_dir / "tokens.db")


def _install_dir(home: MemoryHome, install_id: str) -> Path:
    return home.installs_dir / install_id


def _record_path(home: MemoryHome, install_id: str) -> Path:
    return _install_dir(home, install_id) / "install.json"


def _read_record(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_record(home: MemoryHome, install: Installation) -> None:
    path = _record_path(home, install.install_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = asdict(install)
    spec = HOSTS.get(install.host)
    if spec is not None and spec.fixed_capture is not None:
        payload.pop("capture", None)
    _write_private(path, json.dumps(payload, indent=2) + "\n")


def _update_record(home: MemoryHome, install: Installation, **changes) -> Installation:
    with _settings_lock(home):
        current = _load_install(home, install.install_id) or install
        updated = replace(current, **changes)
        _write_record(home, updated)
        return updated


def _load_install(home: MemoryHome, install_id: str) -> Installation | None:
    data = _read_record(_record_path(home, install_id))
    return _installation_from_record(install_id, data) if data else None


def _installation_from_record(install_id: str, data: dict) -> Installation:
    return Installation(
        install_id=install_id,
        host=str(data.get("host", "")),
        connector_id=str(data.get("connector_id", "")),
        actor=Scope(**data.get("actor", {})),
        project=str(data.get("project", "")),
        capture=effective_capture(str(data.get("host", "")), data.get("capture")),
        state=str(data.get("state", STATE_INSTALLING)),
        entries=list(data.get("entries", [])),
        created_at=float(data.get("created_at", 0.0)),
        hooks=bool(
            data.get(
                "hooks",
                HOSTS[str(data.get("host", ""))].default_hooks
                if str(data.get("host", "")) in HOSTS
                else False,
            )
        ),
        sync=dict(data.get("sync") or {}),
        profile=str(data.get("profile", "")),
        edition=str(data.get("edition", "")),
        instance=InstanceRef(
            kind=str((data.get("instance") or {}).get("kind", "")),
            config_root=str((data.get("instance") or {}).get("config_root", "")),
            profile=str((data.get("instance") or {}).get("profile", "")),
            edition=str((data.get("instance") or {}).get("edition", "")),
            scope=str((data.get("instance") or {}).get("scope", "")),
            project_root=str((data.get("instance") or {}).get("project_root", "")),
        ),
        takeover=dict(data.get("takeover") or {}),
        mcp_check=str(data.get("mcp_check", "")),
        disconnected_profiles=tuple(data.get("disconnected_profiles") or ()),
        replacement_record_ids=tuple(data.get("replacement_record_ids") or ()),
        worker_scoped=data.get("worker_scoped") is True,
        swarm_restore=data.get("swarm_restore") is True,
        swarm_pending=str(data.get("swarm_pending", "")),
        bridge_interpreter=str(data.get("bridge_interpreter") or ""),
    )


def install_default_scope(home: MemoryHome, install_id: str) -> Scope | None:
    """Resolve the project scope shared by local hook and MCP access."""
    install = _load_install(home, install_id)
    if install is None:
        return None
    settings = _settings(home)
    org = str((settings.get("local") or {}).get("org", "local"))
    return Scope(org=org, space=install.project)


def select_install(
    home: MemoryHome,
    host: str,
    *,
    install_id: str | None = None,
    config_root: str | None = None,
    profile: str | None = None,
    edition: str | None = None,
    scope: str | None = None,
    project_root: str | None = None,
    include_suspended: bool = False,
) -> Installation | None:
    """Select one live install; ambiguous host-only selection is an error."""

    def selectable(record):
        return record.state != STATE_DISCONNECTED or (
            include_suspended and bool(record.swarm_pending)
        )

    if install_id:
        install = _load_install(home, install_id)
        if install is None or install.host != host or not selectable(install):
            return None
        return install
    candidates: list[Installation] = []
    if home.installs_dir.is_dir():
        for record in sorted(home.installs_dir.glob("*/install.json")):
            data = _read_record(record)
            if data.get("host") != host:
                continue
            install = _installation_from_record(record.parent.name, data)
            if not selectable(install):
                continue
            ref = install_instance_ref(install)
            filters = {
                "config_root": config_root,
                "profile": profile,
                "edition": edition,
                "scope": scope,
                "project_root": project_root,
            }
            if all(value is None or getattr(ref, key) == value for key, value in filters.items()):
                candidates.append(install)
    return _unique_install(host, candidates)


def _unique_install(host: str, candidates: list[Installation]) -> Installation | None:
    if len(candidates) > 1:
        descriptions = ", ".join(
            f"{item.install_id}({item.instance})" if item.instance else item.install_id
            for item in candidates
        )
        raise ValidationError(
            f"multiple {host} installs match; pass --install or --profile: {descriptions}"
        )
    return candidates[0] if candidates else None


def select_installation(
    home: MemoryHome, host: str, *, install_id: str = "", instance: InstanceRef | None = None
) -> Installation | None:
    if install_id:
        return select_install(home, host, install_id=install_id)
    if instance is None:
        return select_install(home, host)
    return select_install(
        home,
        host,
        config_root=instance.config_root,
        profile=instance.profile,
        edition=instance.edition,
        scope=instance.scope,
        project_root=instance.project_root,
    )


def _find_install(home: MemoryHome, host: str) -> Installation | None:
    """Compatibility helper; host-only commands should call ``select_install``."""
    return select_install(home, host)


def _actor(host: str, install_id: str, org: str) -> Scope:
    return HOSTS[host].install_actor(install_id, org)


def effective_capture(host: str, capture: str | None) -> str:
    spec = HOSTS.get(host)
    return (spec.fixed_capture if spec else None) or capture or DEFAULT_CAPTURE


# -- steps ------------------------------------------------------------------ #


def _validate_capture(host: str, capture: str) -> None:
    if capture not in CAPTURES:
        raise ValidationError(f"unknown capture mode: {capture}")
    spec = HOSTS[host]
    if spec.fixed_capture is not None and capture != spec.fixed_capture:
        message = f"{spec.name} does not support capture={capture}"
        if spec.capture_switch:
            message += f"; use {spec.capture_switch} to turn automatic memory on or off."
        raise ValidationError(message)


def step_install_id(
    home: MemoryHome,
    host: str,
    *,
    capture: str | None,
    project: str | None,
    org: str,
    hooks: bool | None = None,
    profile: str = "",
    edition: str = "",
    scope: str = "",
    project_root: str = "",
    instance: InstanceRef | None = None,
    reconnect_id: str = "",
    replacement_record_ids: tuple[str, ...] = (),
    worker_scoped: bool = False,
) -> Installation:
    """Step 0: stable install id, persisted before any side effect."""
    if host not in HOSTS:
        raise ValidationError(f"unsupported host: {host}")
    if capture is not None:
        _validate_capture(host, capture)
    if host == "dsh" and instance is not None:
        instance = canonical_instance(host, asdict(instance))
    initial_hooks = HOSTS[host].default_hooks if hooks is None else hooks

    def is_disconnected_instance(previous: Installation) -> bool:
        if previous.host != host:
            return False
        if previous.state != STATE_DISCONNECTED or previous.actor.org != org:
            return False
        return covered_instances(previous) == (instance,)

    with _settings_lock(home):
        # Check all owners before selecting a live record or rotating a disconnected token.
        known = _all_installs(home)
        for item in known:
            if item.host != host or item.swarm_pending != "cleanup":
                continue
            if instance is None or instance in covered_instances(item):
                raise ConflictError(message=SWARM_CLEANUP_REQUIRED)
        if host == "dsh" and instance is not None:
            status = dsh_profile_status(home, instance, installs=known)
            if status.state == "conflict":
                raise ValidationError(
                    "conflicting DSH installations: " + ", ".join(status.install_ids)
                )
            if status.state in {"connected", "installing"}:
                return next(item for item in known if item.install_id == status.install_id)
            if status.state == "disconnected":
                if reconnect_id and reconnect_id != status.install_id:
                    raise ValidationError("the disconnected DSH installation changed")
                reconnect_id = status.install_id
            elif reconnect_id:
                raise ValidationError("the disconnected DSH installation changed")
        live = [item for item in known if item.host == host and item.state != STATE_DISCONNECTED]
        if instance is not None:
            live = [item for item in live if install_instance_ref(item) == instance]
        existing = _unique_install(host, live)
        if existing is not None:
            # Reconnect must not mutate the live install before confirmation: the
            # service reads this record per request, so changing capture here would
            # take effect while the user is still deciding.
            return existing
        if not reconnect_id and instance is not None:
            previous_matches = [item for item in known if is_disconnected_instance(item)]
            if previous_matches:
                reconnect_id = max(previous_matches, key=lambda item: item.created_at).install_id
        if reconnect_id:
            if not instance or not instance.config_root:
                raise ValidationError("the disconnected installation changed")
            previous = next((item for item in known if item.install_id == reconnect_id), None)
            if previous is None or not is_disconnected_instance(previous):
                raise ValidationError("the disconnected installation changed")
            if previous.swarm_pending:
                # Keep the original grant and revoked credentials intact until confirmation.
                return previous
            # Reuse only this confirmed instance's identity (and its existing membership).
            # Replace the revoked secret before making the install eligible for retry.
            _write_private(_install_dir(home, reconnect_id) / "token", issue_token() + "\n")
            install = replace(
                previous,
                state=STATE_INSTALLING,
                sync={},
                mcp_check="",
                hooks=initial_hooks,
                capture=effective_capture(host, capture),
                instance=instance,
                profile=profile,
                edition=edition,
                disconnected_profiles=(),
                replacement_record_ids=tuple(sorted(set(replacement_record_ids))),
                worker_scoped=worker_scoped,
                bridge_interpreter=sys.executable if worker_scoped else "",
                swarm_restore=False,
                swarm_pending="",
            )
            _write_record(home, install)
            return install
        install_id = f"{host}-{secrets.token_hex(8)}"
        workspace_project = HOSTS[host].workspace_project
        root = instance.project_root if instance else project_root
        if not project and root and workspace_project:
            project = workspace_project(root)
        project_name = project or str(
            (_settings(home).get("local") or {}).get("default_space", "default")
        )
        install = Installation(
            install_id=install_id,
            host=host,
            connector_id=install_id,
            actor=_actor(host, install_id, org),
            project=project_name,
            capture=effective_capture(host, capture),
            created_at=time.time(),
            worker_scoped=worker_scoped,
            bridge_interpreter=sys.executable if worker_scoped else "",
            hooks=initial_hooks,
            profile=profile,
            edition=edition,
            instance=instance,
        )
        _write_record(home, install)
        return install


def step_policy(
    home: MemoryHome,
    install: Installation,
    *,
    capture: str,
    project: str,
    hooks: bool | None = None,
    profile: str | None = None,
    edition: str | None = None,
) -> Installation:
    """Apply the candidate policy only after the user confirms."""
    _validate_capture(install.host, capture)
    with _settings_lock(home):
        current = _load_install(home, install.install_id) or install
        updated = replace(
            current,
            capture=capture,
            project=project,
            hooks=current.hooks if hooks is None else hooks,
            profile=current.profile if profile is None else profile,
            edition=current.edition if edition is None else edition,
        )
        if updated != current:
            _write_record(home, updated)
        return updated


def swarm_installation_credentials_valid(home: MemoryHome, install_id: str) -> bool:
    """Verify the registered Swarm identity against the live Local service."""
    if not install_id or install_id in {".", ".."} or Path(install_id).name != install_id:
        return False
    install = _load_install(home, install_id)
    if install is None:
        return False
    if install.host != "jiuwenswarm" or install.state != STATE_CONNECTED:
        return False
    if not install.connector_id or not home.service_config.is_file():
        return False
    token_path = _install_dir(home, install_id) / "token"
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except (FileNotFoundError, UnicodeError):
        return False
    if not token:
        return False
    discovery = discovery_module.ensure_service(home)
    return ServiceClient(discovery, token).authenticates_installation(install.connector_id)


def step_token(home: MemoryHome, install: Installation, *, replace_token: bool = False) -> str:
    """Step 1: the token file is authoritative; the digest registration follows it."""
    settings = _settings(home)
    token_path = _install_dir(home, install.install_id) / "token"
    token_path.parent.mkdir(parents=True, exist_ok=True)
    if token_path.exists() and not replace_token:
        token = token_path.read_text(encoding="utf-8").strip()
        if not token:
            raise ValidationError(f"empty install token file: {token_path}")
    else:
        token = issue_token()
        _write_private(token_path, token + "\n")
    digest = token_digest(token)
    store = LocalTokenStore(_token_db(home, settings))
    try:
        # A migrated install keeps its verified full actor (space/session); ordinary
        # installs have those empty and must stay under the stricter rule.
        store.register(
            install.install_id,
            digest,
            install.actor,
            Role.USER,
            allow_scope=bool(install.actor.space or install.actor.session),
        )
    finally:
        store.close()
    return token


def step_connector(home: MemoryHome, install: Installation) -> None:
    """Step 2: register the connection entry in ``service.yaml``.

    Two hosts may connect at the same time: read-modify-write is serialized by a file
    lock so neither connection entry is lost.
    """
    with _settings_lock(home):
        settings = _settings(home)
        memory_api = settings.setdefault("memory_api", {})
        globals_ = memory_api.setdefault("globals", {})
        connectors = globals_.setdefault("continuity_connectors", {})
        scope = {
            "org": install.actor.org,
            "space": install.actor.space,
            "user": install.actor.user,
            "agent": install.actor.agent,
            "session": install.actor.session,
        }
        connectors[install.connector_id] = {
            "actor": scope,
            "projects": [install.project],
            "enabled": True,
            "source_app": install.host,
        }
        _write_settings(home, settings)


def _write_settings(home: MemoryHome, settings: dict) -> None:
    import yaml

    _write_private(
        home.service_config, yaml.safe_dump(settings, sort_keys=False, allow_unicode=True)
    )


class ProjectSpaceDenied(ValidationError):
    code = "project_space_denied"


def _post_when_ready(client: ServiceClient, path: str, payload: dict) -> tuple[int, dict]:
    """Retry the short window where a requested reload is rebinding the loopback port."""
    deadline = time.monotonic() + 10.0
    while True:
        try:
            status, body = client.post(path, payload)
        except ServiceUnavailable:
            if time.monotonic() >= deadline:
                raise
        else:
            if status != 503:
                return status, body
            if time.monotonic() >= deadline:
                return status, body
        time.sleep(0.2)


def _ensure_space(
    home: MemoryHome,
    install: Installation,
    token: str,
    discovery,
) -> None:
    """Step 3: ensure the project space exists and this install is a member."""
    org, project = install.actor.org, install.project
    client = ServiceClient(discovery, token)
    status, body = _post_when_ready(
        client, "/v1/get_space", {"org": org, "space": project}
    )
    if status == 200:
        return
    if status not in {403, 404}:
        raise ValidationError(f"cannot read project space: HTTP {status} {body.get('error')}")
    try:
        ensure_membership(home, install.actor, project, discovery)
    except PermissionDeniedError as exc:
        raise ProjectSpaceDenied(str(exc)) from exc
    status, body = _post_when_ready(
        client, "/v1/get_space", {"org": org, "space": project}
    )
    if status != 200:
        raise ValidationError(
            "local membership provisioning did not grant space access: "
            f"HTTP {status} {body.get('error')}"
        )


def _library(home: MemoryHome) -> list[tuple[Installation, str]]:
    """Every connected install and its token (same-account convenience, see D4)."""
    result: list[tuple[Installation, str]] = []
    if not home.installs_dir.is_dir():
        return result
    for record in sorted(home.installs_dir.glob("*/install.json")):
        install = _load_install(home, record.parent.name)
        if install is None or install.state == STATE_DISCONNECTED:
            continue
        token_path = _install_dir(home, install.install_id) / "token"
        try:
            token = token_path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if token:
            result.append((install, token))
    return result


def step_reload(home: MemoryHome, install: Installation, token: str, discovery) -> bool:
    """Step 4: let the running service load the new connection.

    ``/local/reload`` answers with ``target_generation`` and we poll until the
    service reports a completed ``reload_generation`` at least that high. This
    closes the window where a status read still sees ``reloading=False`` before
    the serve loop flips it. An older service that omits ``reload_generation``
    falls back to the previous ``reloading`` flag check. Return whether the
    service deferred reload until its import queue is empty.
    """
    return _reload_and_wait(discovery, token, timeout=120.0)


def _reload_and_wait(discovery, token: str, *, timeout: float) -> bool:
    client = ServiceClient(discovery, token)
    body = client.reload()
    target = body.get("target_generation") if isinstance(body, dict) else None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status = client.status()
        except ServiceUnavailable:
            time.sleep(0.2)
            continue
        _check_status_instance(status, discovery)
        if status.get("reload_deferred"):
            return True
        generation = status.get("reload_generation")
        if target is not None and isinstance(generation, int):
            if generation >= target:
                return False
        elif not status.get("reloading"):
            return False
        time.sleep(0.2)
    raise ValidationError("service did not finish loading the new connection")


def _check_status_instance(status: dict, discovery) -> None:
    if status.get("instance_nonce") != discovery.instance_nonce:
        raise ValidationError("service instance changed during connect")


def _egress_rows(home: MemoryHome, install: Installation, token: str, discovery) -> list[dict]:
    try:
        return ServiceClient(discovery, token).egress()
    except Exception:  # noqa: BLE001 - the inventory is informational
        return []


def _egress_text(rows: list[dict]) -> str:
    if not rows:
        return "egress inventory unavailable; data destinations could not be read"
    remote = [row for row in rows if row.get("destination") != "local"]
    if not remote:
        return "outbound: no component sends memory content off this machine"
    lines = ["outbound data destinations:"]
    for row in remote:
        kinds = ", ".join(row.get("sends") or []) or "nothing"
        lines.append(
            f"  - {row.get('component')} -> {row.get('destination') or 'unknown'} ({kinds})"
        )
    return "\n".join(lines)


def step_status(home: MemoryHome, install: Installation, token: str, discovery) -> dict:
    """Step 5: confirm the service recognizes this install."""
    deadline = time.monotonic() + 10.0
    while True:
        try:
            status = ServiceClient(discovery, token).status()
            break
        except ServiceUnavailable:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)
    _check_status_instance(status, discovery)
    return status


def _entry_key(entry: EntryRef):
    layer = "hook" if _is_hook_entry(entry) else entry.layer
    if layer == "hook" and entry.path.name == "hooks.json" and entry.section.startswith("hooks."):
        # Codex changed launchers and group format. Keep one record per install and event.
        install_id = entry.raw.partition(" --install ")[2].split()
        if install_id:
            return entry.path, layer, entry.section, install_id[0]
    return entry.path, layer, entry.section, entry.raw


def _merge_entries(previous: list[EntryRef], updates: list[EntryRef]) -> list[EntryRef]:
    merged = {_entry_key(e): e for e in previous}
    for entry in updates:
        old = merged.get(_entry_key(entry))
        if old is not None:
            value = entry.value
            if isinstance(value, dict) and isinstance(old.value, dict):
                value = dict(value)
                for name in old.value:
                    if name.startswith("previous") or name == "new_parent":
                        value[name] = old.value[name]
                if entry.layer == "mcp":
                    retired = _retired_install_ids((old.value, entry.value))
                    if retired:
                        value["previous_install_id"] = retired[0]
                    if len(retired) > 1:
                        value["previous_install_ids"] = list(retired)
                    else:
                        value.pop("previous_install_ids", None)
            entry = replace(entry, created_file=old.created_file, value=value)
        merged[_entry_key(entry)] = entry
    return list(merged.values())


def _hook_unavailable_error(writer, install: HostInstall) -> Exception | None:
    if writer.available(install):
        return None
    if writer.unavailable_code == LauncherUnavailableError.code:
        return LauncherUnavailableError(
            f"{install.host} launcher is unavailable for hook installation"
        )
    return ValidationError(f"{install.host} hook is not available")


def _entry_replaced(host: str, entry: EntryRef, item: ReplacementItem) -> bool:
    if entry.layer != item.layer or entry.path != Path(item.path):
        return False
    value = entry.value if isinstance(entry.value, dict) else {}
    if item.layer == "skill":
        return True
    if item.layer == "mcp":
        if "entry" not in value:
            return False
        if host == "workbuddy":
            name = str(value.get("name") or entry.raw)
        elif host == "dsh":
            name = str(value.get("id") or "")
        else:
            name = "jiuwen-memory"
        return name == item.name
    if item.layer != "hook" or not isinstance(item.value, dict):
        return False
    if item.name == "memory.provider":
        return entry.section == "memory.provider"
    if host == "hermes" and item.name == "jiuwen_memory":
        return entry.section == "plugin" and value.get("managed") is True
    if "entry" in item.value:
        event = str(item.value.get("event") or "")
        install_id = str(item.value.get("install_id") or "")
        command = value.get("command") or entry.raw
        return (
            entry.section == f"hooks.{event}"
            and bool(install_id)
            and install_id in str(command).split()
        )
    if "record" in item.value:
        return (
            entry.section == "plugin"
            and value.get("install_id") == item.value.get("install_id")
        )
    return False


def _without_replaced_entries(
    host: str,
    entries: list[EntryRef],
    replacements: tuple[ReplacementItem, ...],
) -> list[EntryRef]:
    if not replacements:
        return entries
    return [
        entry
        for entry in entries
        if not any(_entry_replaced(host, entry, item) for item in replacements)
    ]


def _undo_pending_layer(
    host: str, host_install: HostInstall, entries: list[EntryRef]
) -> list[EntryRef]:
    """Undo one merge-verify attempt without disturbing an earlier checkpoint."""
    snapshots = {}
    for entry in entries:
        for snapshot in entry.snapshots:
            snapshots[
                (snapshot.path, snapshot.before, snapshot.after, snapshot.lock_path)
            ] = snapshot
    skipped = set(restore_snapshots(list(snapshots.values())))
    rollback_entries = [
        replace(entry, value=entry.undo_value) if entry.undo_value is not None else entry
        for entry in entries
        if not entry.snapshots or entry.restore_side_effects
    ]
    kept = _rollback_layers(host, host_install, rollback_entries) if rollback_entries else []
    kept_keys = {_entry_key(entry) for entry in kept}
    for entry in entries:
        # A writer with an explicit undo value already reconciled its own entry
        # even if a sibling edit prevented restoring the whole file.
        if entry.undo_value is not None:
            continue
        if entry.path in skipped and _entry_key(entry) not in kept_keys:
            kept.append(entry)
            kept_keys.add(_entry_key(entry))
    return kept


def step_hosts(
    home: MemoryHome,
    install: Installation,
    *,
    http_url: str = "",
    replacements: tuple[ReplacementItem, ...] = (),
    commit: Callable[[list[EntryRef]], None] | None = None,
) -> HostWriteResult:
    """Checkpoint host ownership per layer so failure and retry can undo only our changes."""
    host_install = _host_install(home, install, http_url=http_url)
    host_install = replace(
        host_install,
        replacements=replacements,
        preserve_skill_install_ids=_preserved_skill_install_ids(home, install),
        hooks_enabled=install.hooks,
        require_replacement_confirmation=True,
    )
    transactional = bool(replacements)
    spec = HOSTS[install.host]
    contract_digest = ""
    if spec.probe:
        contract_digest = check_bridge(host_install, home.run_dir)
    previous = [_entry_from_record(item) for item in install.entries]
    recorded = _without_replaced_entries(install.host, previous, replacements)
    pending: list[EntryRef] = []
    staged: list[EntryRef] = []
    hook_replacements = tuple(
        item for item in replacements if item.layer == "hook"
    )
    hook = None
    if (install.hooks or hook_replacements) and not spec.native_hooks:
        if spec.hook_writer is None:
            raise ValidationError(f"{install.host} has no hook layer")
        hook = spec.hook_writer()
        if install.hooks:
            unavailable = _hook_unavailable_error(hook, host_install)
            if unavailable is not None:
                raise unavailable

    def persist() -> None:
        with _settings_lock(home):
            current = _load_install(home, install.install_id) or install
            _write_record(home, replace(current, entries=[_entry_record(e) for e in recorded]))

    def checkpoint(updates: list[EntryRef]) -> None:
        nonlocal recorded
        if transactional:
            staged.extend(updates)
        recorded = _merge_entries(recorded, [entry for entry in updates if entry.record])
        if not transactional:
            persist()

    try:
        mcp = spec.mcp_writer()
        host_install = replace(
            host_install,
            recoverable_install_ids=_recoverable_install_ids(mcp, host_install),
        )
        pending = list(mcp.merge(host_install))
        if contract_digest:
            pending = [
                replace(
                    entry,
                    value={
                        **entry.value,
                        "contract_digest": contract_digest,
                    }
                    if isinstance(entry.value, dict) else entry.value,
                )
                for entry in pending
            ]
        if not mcp.verify(host_install):
            if spec.manual_ok and all(entry.section == "manual" for entry in pending):
                snippet = _install_dir(home, install.install_id) / "jiuwenswarm.json"
                for entry in pending:
                    snippet.write_text(json.dumps(entry.value, indent=2) + "\n", encoding="utf-8")
            elif spec.probe:
                raise BridgeCheckError("mcp_config_changed")
            else:
                raise ValidationError(f"{install.host} MCP configuration did not verify")
        checkpoint(pending)
        previous_ids = _retired_install_ids(
            (entry.value for entry in recorded if entry.layer == "mcp"),
            host_install,
        )
        if previous_ids:
            host_install = replace(
                host_install,
                previous_install_id=previous_ids[0],
                previous_install_ids=previous_ids,
            )
        pending = []
        if spec.skill_writer is not None:
            skill = spec.skill_writer()
            pending = list(skill.merge(host_install))
            if not skill.verify(host_install):
                raise SkillConfigConflict(
                    f"{install.host} skill installation did not verify"
                )
            checkpoint(pending)
            pending = []
        if hook is not None:
            pending = [replace(e, layer="hook") for e in hook.merge(host_install)]
            if not hook.verify(host_install):
                raise ValidationError(f"{install.host} hook configuration did not verify")
            checkpoint(pending)
            pending = []
        elif not spec.native_hooks:
            old_hooks = [e for e in recorded if _is_hook_entry(e)]
            if old_hooks and spec.hook_writer is not None:
                kept = spec.hook_writer().rollback(host_install, old_hooks)
                recorded = [e for e in recorded if not _is_hook_entry(e)]
                checkpoint(kept)
                if any(entry.cleanup_status == "incomplete" for entry in kept):
                    raise ValueError(f"could not remove {install.host} hook configuration")
            elif (
                host_install.recoverable_install_ids
                and spec.hook_writer is not None
                and spec.retired_cleaner is None
            ):
                hook = spec.hook_writer()
                if hook.available():
                    pending = [replace(e, layer="hook") for e in hook.merge(host_install)]
                    if not hook.verify(host_install):
                        raise ValidationError(
                            f"{install.host} hook configuration did not verify"
                        )
                    checkpoint(pending)
                    pending = []
            if spec.retired_cleaner is not None:
                remaining = spec.retired_cleaner().cleanup_retired(host_install)
                if remaining:
                    raise ValueError(
                        f"could not remove retired {install.host} hook configuration"
                    )
        if transactional:
            if commit is not None:
                commit(recorded)
            else:
                persist()
            try:
                hook_writer = spec.hook_writer() if spec.hook_writer else None
                finalize = getattr(hook_writer, "finalize", None)
                if callable(finalize):
                    finalize([entry for entry in staged if _is_hook_entry(entry)])
            except Exception as cleanup_error:  # noqa: BLE001 - connection is committed
                logger.warning(
                    "could not remove host transaction backup for %s: %s",
                    install.host,
                    cleanup_error,
                )
    except Exception as exc:
        if transactional:
            updates = exc.entries if isinstance(exc, PartialHostWriteError) else pending
            try:
                kept = _undo_pending_layer(install.host, host_install, [*staged, *updates])
                recorded = _merge_entries(previous, kept)
                persist()
            except Exception as cleanup_error:
                exc.add_note(f"host configuration restoration failed: {cleanup_error!r}")
            raise
        if isinstance(exc, PartialHostWriteError):
            checkpoint(exc.entries)
            raise
        if pending:
            try:
                kept = _undo_pending_layer(install.host, host_install, pending)
            except Exception as cleanup_error:
                exc.add_note(f"host layer restoration failed: {cleanup_error!r}")
                kept = pending
            checkpoint(kept)
        elif http_url and not previous and recorded:
            try:
                recorded = _undo_pending_layer(install.host, host_install, recorded)
                with _settings_lock(home):
                    current = _load_install(home, install.install_id) or install
                    _write_record(
                        home,
                        replace(
                            current,
                            entries=[_entry_record(entry) for entry in recorded],
                        ),
                    )
            except Exception as cleanup_error:
                exc.add_note(f"host checkpoint restoration failed: {cleanup_error!r}")
        raise
    return HostWriteResult(recorded)


def complete_connect_result(
    home: MemoryHome,
    install: Installation,
    *,
    ignored_before: ScanIgnoreSnapshot | None = None,
    message: str = "",
    record_host_homes: bool = True,
) -> ConnectResult:
    """Build the final result after the host connection succeeded.

    Host directory persistence and scan-state restore failures are reported as
    partial results rather than turning the whole connect into a failure.
    """
    from jiuwen_memory_entry.local.scan import (
        SCAN_IGNORE_RESTORE_FAILED,
        SCAN_RUNTIME_SAVE_FAILED,
        persist_host_homes,
        restore_after_connect,
    )

    state = "complete"
    issue = ""
    notes = [message] if message else []
    if record_host_homes:
        try:
            persist_host_homes(home)
        except Exception as exc:  # noqa: BLE001 - the host connection already succeeded
            state = "partial"
            issue = SCAN_RUNTIME_SAVE_FAILED
            notes.append(
                "the host is connected, but its host directory could not be saved for "
                f"startup refresh: {type(exc).__name__}: {exc}"
            )
    if ignored_before is not None:
        try:
            restore_after_connect(home, install, ignored_before=ignored_before)
        except Exception as exc:  # noqa: BLE001 - the host connection already succeeded
            state = "partial"
            issue = SCAN_IGNORE_RESTORE_FAILED
            notes.append(
                "the host is connected, but its scan state could not be restored: "
                f"{type(exc).__name__}: {exc}; run `jiuwen-memory scan include <instance>` "
                "to clear the stale dismissal"
            )
    return ConnectResult(
        install.install_id,
        state,
        message="; ".join(notes),
        issue=issue,
    )


def _lost_worker(home, generation) -> bool:
    from jiuwen_memory_entry.local._swarm import _check_connection, _WorkerStopped

    # A transport error alone does not establish that this Worker exited.
    try:
        _check_connection(home, generation)
    except _WorkerStopped:
        return True
    except (ServiceUnavailable, OSError, ValueError):
        logger.warning("Cannot verify Worker ownership during connection rollback")
    return False


def _record_connect_failure(home, install, issue, was_connected) -> None:
    with _settings_lock(home):
        current = _load_install(home, install.install_id) or install
        if current.swarm_pending or current.state == STATE_DISCONNECTED:
            return
        state = STATE_CONNECTED if was_connected else STATE_INSTALLING
        check = issue or (current.mcp_check if was_connected else "")
        _write_record(
            home, replace(current, state=state, mcp_check=check, replacement_record_ids=()),
        )


def connect(
    home: MemoryHome,
    host: str,
    *,
    capture: str | None = None,
    project: str | None = None,
    org: str | None = None,
    hooks: bool | None = None,
    profile: str = "",
    edition: str = "",
    scope: str = "",
    project_root: str = "",
    reconnect_id: str = "",
    expected_root: str = "",
    confirm=None,
    write_host_config: bool = True,
    repair_token: bool = False,
    host_config_lock=None,
    restore_scan: bool = False,
    ignored_before: ScanIgnoreSnapshot | None = None,
    replacements: tuple[ReplacementItem, ...] = (),
    replacement_token: str = "",
) -> ConnectResult:
    """Run D5 steps 0–6; every step is idempotent and re-runnable."""
    from jiuwen_memory_entry.local._swarm import _check_connection, _WorkerStopped

    settings = _settings(home)
    org_name = org or str((settings.get("local") or {}).get("org", "local"))
    install = None
    was_connected = False
    confirmed = False
    takeover_note = ""
    replacement_record_ids: tuple[str, ...] = ()
    ignored_snapshot = ignored_before if restore_scan else None
    locks = ExitStack()
    try:
        generation = _check_connection(home)
        host_spec = HOSTS[host]
        if host == "dsh" and profile not in {"", "default", *host_spec.variants}:
            raise ValidationError("DSH supports only the desktop and web profiles")
        if host == "dsh" and profile in {"", "default"}:
            raise ValidationError(
                "DSH requires a concrete profile; use `jiuwen-memory connect dsh` to connect "
                "all available profiles or pass --profile"
            )
        if capture is not None:
            _validate_capture(host, capture)
        detected = host_spec.instance(
            profile=profile, edition=edition, scope=scope, project_root=project_root
        )
        instance = InstanceRef(host, **detected)
        resolved_edition = instance.edition or edition
        targets = (instance,)
        if host == "dsh" and instance.profile == "default":
            targets = tuple(replace(instance, profile=name) for name in host_spec.variants)
        locks.enter_context(lock_instances(home, targets))
        if restore_scan and ignored_snapshot is None:
            from jiuwen_memory_entry.local.scan import scan_ignore_snapshot

            ignored_snapshot = scan_ignore_snapshot(home)
        if expected_root and canonical_instance(host, asdict(instance)).config_root != (
            canonical_instance(host, {"config_root": expected_root}).config_root
        ):
            raise ValidationError("host configuration directory changed. Scan again.")
        if replacements:
            checked = replacement_check(home, host, instance)
            if checked is None:
                raise HostConfigConflict(
                    "existing host configuration changed; review the replacement again"
                )
            submitted = replacement_token or replacement_token_value(
                host, instance, replacements
            )
            if submitted != checked.token:
                raise HostConfigConflict(
                    "existing host configuration changed; review the replacement again"
                )
            else:
                replacements = checked.items
                replacement_record_ids = checked.record_ids
        if host == "dsh":
            status = dsh_profile_status(home, instance)
            if status.state == "conflict":
                raise ValidationError(
                    "conflicting DSH installations: " + ", ".join(status.install_ids)
                )
            if status.state == "connected":
                current = _load_install(home, status.install_id)
                if current is None:
                    raise ValidationError("DSH installation record changed")
                changes = []
                if org is not None and current.actor.org != org:
                    changes.append("org")
                if project is not None and current.project != project:
                    changes.append("project")
                if capture is not None and current.capture != effective_capture(host, capture):
                    changes.append("capture")
                if hooks is not None and current.hooks != hooks:
                    changes.append("hooks")
                if changes:
                    return ConnectResult(
                        current.install_id,
                        "incomplete",
                        message=(
                            "already connected; requested "
                            + ", ".join(changes)
                            + " not applied"
                        ),
                    )
            if status.state == "disconnected":
                if reconnect_id and reconnect_id != status.install_id:
                    raise ValidationError("the disconnected DSH installation changed")
                reconnect_id = status.install_id
            elif reconnect_id:
                raise ValidationError("the disconnected DSH installation changed")
        generation = _check_connection(home, generation)
        # A stopped service must not leave an installation or rotate its credentials.
        discovery = discovery_module.ensure_service(home)
        temporary = bool(generation) and host != "jiuwenswarm"
        install = step_install_id(
            home,
            host,
            capture=capture,
            project=project,
            org=org_name,
            hooks=hooks,
            profile=profile,
            edition=resolved_edition,
            instance=instance,
            reconnect_id=reconnect_id,
            replacement_record_ids=(
                replacement_record_ids if replacements else ()
            ),
            worker_scoped=temporary,
        )
        was_connected = install.state == STATE_CONNECTED
        # A failed independent install may already own part of the host configuration.
        # Don't silently adopt those entries or mix two owners in the same record.
        adopting = temporary and install.state == STATE_INSTALLING and not install.worker_scoped
        if adopting and install.entries:
            return ConnectResult(
                install.install_id, "incomplete",
                message="finish or disconnect the partial installation in the independent service",
            )
        candidate_capture = capture or install.capture
        candidate_project = project or install.project
        candidate_hooks = install.hooks if hooks is None else hooks
        candidate_profile = profile or install.profile
        candidate_edition = resolved_edition or install.edition
        defer_token = bool(install.swarm_pending) or adopting
        if defer_token:
            # Inspect destinations without changing credentials before confirmation.
            from jiuwen_memory.api import EgressInventory

            rows = EgressInventory.from_settings(settings.get("memory_api") or {}).as_list()
        elif repair_token and host == "jiuwenswarm" and not swarm_installation_credentials_valid(
            home, install.install_id,
        ):
            token = step_token(home, install, replace_token=True)
        else:
            token = step_token(home, install)
        # Confirm before any space ownership/membership is created: a "no" must leave
        # no service-side residue, and undoing space provisioning is not reliable.
        if not defer_token:
            # Registration may have outlived the Worker. Don't send this token to a new instance.
            _check_connection(home, generation)
            rows = _egress_rows(home, install, token, discovery)
        prompt = _egress_text(rows)
        if candidate_hooks and HOSTS[host].hook_writer is not None:
            hook = HOSTS[host].hook_writer()
            host_install = replace(
                _host_install(home, install),
                project=candidate_project,
                profile=candidate_profile,
                edition=candidate_edition,
            )
            unavailable = _hook_unavailable_error(hook, host_install)
            if unavailable is not None:
                raise unavailable
            preflight = getattr(hook, "preflight", None)
            if callable(preflight):
                messages = preflight(host_install)
                if messages:
                    prompt += "\n" + "\n".join(messages)
        if candidate_capture == "all" and host_spec.capture_switch:
            prompt += (
                f"\nWhen enabled via {host_spec.capture_switch}, task and ordinary turns "
                f"are saved under {home.data_dir} (user prompt and final answer)."
            )
        elif candidate_capture == "all":
            prompt += (
                f"\ncapture=all will persist task turns and extract ordinary memory from "
                f"unbound turns under {home.data_dir} (user prompt and final answer)."
            )
        elif candidate_capture == "task":
            prompt += (
                f"\ncapture=task will persist this host's bound turns under {home.data_dir}"
                " (the user prompt and final answer above are what gets stored)."
            )
        if confirm is not None and not confirm(
            f"{prompt}\ncontinue and write host configuration?"
        ):
            if not was_connected and not defer_token:
                _abort_connection(home, install, discovery, token)
            return ConnectResult(
                install_id=install.install_id,
                state="aborted",
                message="aborted on request; the existing connection was left unchanged"
                if was_connected
                else "aborted on request; no host configuration was written",
            )
        confirmed = True
        _check_connection(home, generation)
        if defer_token:
            install = _update_record(
                home, install, state=STATE_INSTALLING, disconnected_profiles=(),
                worker_scoped=temporary, swarm_pending="", swarm_restore=False,
                replacement_record_ids=replacement_record_ids,
                bridge_interpreter=sys.executable if temporary else "",
            )
            token = step_token(home, install, replace_token=True)
        if not install.instance or not install.instance.config_root:
            install = _update_record(home, install, instance=instance)
        if not candidate_hooks and install.takeover:
            # Reconnecting with hooks off puts the host's own memory back, exactly as
            # turning the hooks off does; a failed restore never blocks the connect.
            restored, _pending, takeover_note = _restore_takeover(
                install, _host_install(home, install)
            )
            install = _update_record(home, install, takeover=restored)
        install = step_policy(
            home,
            install,
            capture=candidate_capture,
            project=candidate_project,
            hooks=candidate_hooks,
            profile=candidate_profile,
            edition=candidate_edition,
        )
        step_connector(home, install)
        _ensure_space(home, install, token, discovery)
        reload_deferred = step_reload(home, install, token, discovery)
        status = {} if reload_deferred else step_status(home, install, token, discovery)
        if write_host_config:
            with host_config_lock() if host_config_lock is not None else nullcontext():
                _check_connection(home, generation)

                def commit_host_write(written: list[EntryRef]) -> None:
                    nonlocal install
                    _check_connection(home, generation)
                    install = _update_record(
                        home,
                        install,
                        state=STATE_CONNECTED,
                        mcp_check=VERIFIED if host_spec.probe else "",
                        entries=[_entry_record(entry) for entry in written],
                    )

                host_options = {}
                if replacements:
                    host_options["replacements"] = replacements
                    host_options["commit"] = commit_host_write
                host_written = step_hosts(home, install, **host_options)
            entries = host_written.entries
            _check_connection(home, generation)
        else:
            entries = ()
        if not (write_host_config and replacements):
            install = _update_record(
                home, install,
                state=STATE_CONNECTED,
                mcp_check=VERIFIED if host_spec.probe else "",
                entries=(
                    [_entry_record(entry) for entry in entries]
                    if write_host_config else install.entries
                ),
            )
        if replacements:
            if write_host_config:
                retire_replaced_records(home, host, instance, install.install_id)
            install = _update_record(
                home, install, replacement_record_ids=()
            )
        message = f"connected {host}; service on port {status.get('port', discovery.port)}"
        if takeover_note:
            message += f"; {takeover_note}"
        return complete_connect_result(
            home,
            install,
            ignored_before=ignored_snapshot,
            message=message,
            record_host_homes=write_host_config,
        )
    except Exception as exc:  # noqa: BLE001 - reported as "incomplete, retry"
        issue = exc.code if isinstance(exc, (BridgeCheckError, ProjectSpaceDenied)) else ""
        if isinstance(exc, LauncherUnavailableError):
            issue = exc.code
        if isinstance(exc, SkillConfigConflict):
            issue = "skill_config_conflict"
        elif isinstance(exc, HostConfigConflict):
            issue = exc.code
        if isinstance(exc, _WorkerStopped):
            issue = "worker_stopped"
        if install is not None and not install.swarm_pending:
            try:
                if install.worker_scoped and (
                    issue == "worker_stopped" or _lost_worker(home, generation)
                ):
                    issue = "worker_stopped"
                    _mark_and_revoke(home, install)
                elif confirmed or (not was_connected and not adopting):
                    # Leave an existing independent installation unchanged before confirmation.
                    _record_connect_failure(home, install, issue, was_connected)
            except Exception as error:  # noqa: BLE001 - preserve the original connect failure
                logger.error(
                    "Could not finalize failed %s connection (%s)", host, type(error).__name__,
                )
        return ConnectResult(
            install_id=install.install_id if install is not None else "",
            state="incomplete",
            message=str(exc),
            issue=issue,
        )
    finally:
        locks.close()


def _abort_connection(
    home: MemoryHome, install: Installation, discovery, token: str
) -> None:
    """A "no" must leave no service-side residue and stop serving the connection."""
    with _settings_lock(home):
        current = _settings(home)
        connectors = (
            (current.get("memory_api") or {}).get("globals") or {}
        ).get("continuity_connectors") or {}
        if connectors.pop(install.connector_id, None) is not None:
            _write_settings(home, current)
    try:
        ServiceClient(discovery, token).reload()
    except Exception:  # noqa: BLE001 - revocation still takes effect
        pass
    if install.worker_scoped:
        # Persist cleanup before revocation. On failure the next startup must retry.
        _mark_and_revoke(home, install)
    else:
        _revoke_install_token(home, install)
    pending = "cleanup" if install.worker_scoped and install.entries else ""
    _update_record(
        home, install, state=STATE_DISCONNECTED, swarm_pending=pending, replacement_record_ids=(),
    )


def _entry_record(entry: EntryRef) -> dict:
    value = entry.value
    if isinstance(value, dict):
        value = {
            name: item for name, item in value.items()
            if not name.startswith("_transaction_")
        }
    record = {
        "path": str(entry.path),
        "section": entry.section,
        "layer": entry.layer,
        "created_file": entry.created_file,
        "created_dirs": [str(path) for path in entry.created_dirs],
        "raw": entry.raw,
        "value": value,
    }
    if entry.cleanup_status != "modified":
        record["cleanup_status"] = entry.cleanup_status
    return record


def _entry_from_record(record: dict) -> EntryRef:
    status = "incomplete" if record.get("cleanup_status") == "incomplete" else "modified"
    return EntryRef(
        path=Path(record.get("path", "-")),
        section=str(record.get("section", "")),
        value=record.get("value"),
        raw=str(record.get("raw", "")),
        layer=str(record.get("layer", "mcp")),
        created_file=bool(record.get("created_file", False)),
        created_dirs=tuple(
            Path(path) for path in record.get("created_dirs", []) if isinstance(path, str)
        ),
        cleanup_status=status,
    )


@contextmanager
def lock_instances(home: MemoryHome, refs: tuple[InstanceRef, ...], *, timeout: float = 30):
    from jiuwen_memory_entry.local.scan import instance_key, instance_lock

    with ExitStack() as stack:
        for key in sorted({instance_key(ref.kind, asdict(ref)) for ref in refs}):
            stack.enter_context(instance_lock(home, key, timeout=timeout))
        yield


def disconnect(home: MemoryHome, install_id: str) -> list[EntryRef]:
    install = _load_install(home, install_id)
    if install is None:
        raise ValidationError(f"unknown install: {install_id}")
    with lock_instances(home, covered_instances(install)):
        with file_lock(
            home.installs_dir / install_id / "sync.lock",
            timeout=0,
            conflict_message="an import or sync is running for this Agent",
        ):
            return _disconnect_locked(home, install_id)


def _disconnect_locked(home: MemoryHome, install_id: str) -> list[EntryRef]:
    """Revoke the token, remove config entries, reload, then roll back host entries."""
    install = _load_install(home, install_id)
    if install is None:
        raise ValidationError(f"unknown install: {install_id}")
    # Persist a permanent opt-out before any interruptible side effects.
    if install.swarm_restore or install.swarm_pending:
        install = _update_record(home, install, swarm_restore=False, swarm_pending="")
    _revoke_install_token(home, install)
    with _settings_lock(home):
        settings = _settings(home)
        memory_api = settings.setdefault("memory_api", {})
        connectors = (memory_api.get("globals") or {}).get("continuity_connectors") or {}
        if connectors.pop(install.connector_id, None) is not None:
            _write_settings(home, settings)
    discovery = discovery_module.live_discovery(home)
    if discovery is not None:
        # The install token is already revoked; another install's token reloads the
        # service so the removed connection stops being served.
        for other, candidate in _library(home):
            if other.install_id == install.install_id or other.swarm_pending:
                continue
            try:
                # An immediate reconnect must not mistake the port rebind for an
                # offline service. Never restart it or block rollback indefinitely.
                _reload_and_wait(discovery, candidate, timeout=10.0)
            except Exception as exc:  # noqa: BLE001 - revocation must still roll back host config
                logger.warning("Disconnect reload not confirmed (%s)", type(exc).__name__)
            break
    return finish_disconnect(home, install)


def _mark_and_revoke(home: MemoryHome, install: Installation) -> Installation:
    # Write intent first. After a power loss, startup repeats this before opening HTTP.
    try:
        return _update_record(home, install, swarm_pending="cleanup")
    finally:
        _revoke_install_token(home, install)


def _revoke_install_token(home: MemoryHome, install: Installation) -> None:
    store = LocalTokenStore(_token_db(home, _settings(home)))
    try:
        store.revoke(install.install_id)
    finally:
        store.close()


def finish_disconnect(
    home: MemoryHome, install: Installation, *, http_url: str = "", suspend: bool = False
) -> list[EntryRef]:
    """Remove this installation's recorded host entries after revoking access."""
    covered = covered_instances(install)
    entries = [_entry_from_record(item) for item in install.entries]
    host_install = _host_install(home, install, http_url=http_url)
    takeover, pending, _note = (
        _restore_takeover(install, host_install) if install.takeover else ({}, None, "")
    )

    def checkpoint_skill(verified: EntryRef) -> None:
        # Keep the individual installation's original digest and all unfinished layers.
        nonlocal entries
        updated = _merge_entries(entries, [verified])
        if updated != entries:
            _update_record(home, install, entries=[_entry_record(item) for item in updated])
            entries = updated

    if suspend:
        host_install = replace(host_install, checkpoint_skill=checkpoint_skill)
    kept = _rollback_layers(install.host, host_install, entries)
    spec = HOSTS.get(install.host)
    if spec is not None and spec.retired_cleaner is not None:
        ref = install_instance_ref(install)
        root = Path(ref.config_root) if ref.config_root else None
        retired_kept = spec.retired_cleaner().cleanup_on_disconnect(
            host_install, entries, root=root
        )
        kept = _merge_entries(kept, retired_kept)
    if pending is not None:
        kept.append(pending)
    _update_record(
        home, install,
        state=STATE_DISCONNECTED,
        entries=[_entry_record(e) for e in kept],
        instance=install_instance_ref(install),
        disconnected_profiles=tuple(r.profile for r in covered if r.profile),
        takeover=takeover,
        mcp_check="",
        replacement_record_ids=(),
        worker_scoped=False,
        bridge_interpreter="",
        swarm_restore=suspend and install.swarm_restore,
        swarm_pending=("cleanup" if kept else "paused") if suspend else "",
    )
    if suspend:
        return kept
    from jiuwen_memory_entry.local.scan import dismiss_instance, resolve_pending_sync

    for ref in covered:
        if ref.config_root:
            dismiss_instance(home, install.host, asdict(ref))
    resolve_pending_sync(home, install.install_id)
    return kept


def _is_hook_entry(entry: EntryRef) -> bool:
    return entry.layer == "hook"


def _is_skill_entry(entry: EntryRef) -> bool:
    return entry.layer == "skill"


def _rollback_layers(
    host: str, host_install: HostInstall, entries: list[EntryRef]
) -> list[EntryRef]:
    kept: list[EntryRef] = []
    skill_entries = [entry for entry in entries if _is_skill_entry(entry)]
    mcp_entries = [
        entry
        for entry in entries
        if not _is_hook_entry(entry) and not _is_skill_entry(entry)
    ]
    hook_entries = [entry for entry in entries if _is_hook_entry(entry)]
    host_spec = HOSTS[host]
    if skill_entries and host_spec.skill_writer is not None:
        kept.extend(host_spec.skill_writer().rollback(host_install, skill_entries))
    elif skill_entries:
        kept.extend(skill_entries)
    if hook_entries and host_spec.hook_writer is not None:
        kept.extend(host_spec.hook_writer().rollback(host_install, hook_entries))
    elif hook_entries:
        kept.extend(hook_entries)
    if mcp_entries:
        kept.extend(host_spec.mcp_writer().rollback(host_install, mcp_entries))
    return kept


def rollback_incomplete_host_write(
    home: MemoryHome, install: Installation, *, http_url: str = ""
) -> Installation:
    """Remove entries recorded before a failed first connection."""
    current = _load_install(home, install.install_id) or install
    entries = [_entry_from_record(item) for item in current.entries]
    kept = _rollback_layers(
        current.host, _host_install(home, current, http_url=http_url), entries
    )
    return _update_record(
        home, current, entries=[_entry_record(entry) for entry in kept]
    )


def set_hooks(
    home: MemoryHome, install_id: str, enabled: bool, *, confirm=None
) -> ConnectResult:
    """Enable/disable only the optional hook layer; MCP entries stay untouched."""
    install = _load_install(home, install_id)
    if install is None:
        raise ValidationError(f"unknown install: {install_id}")
    with lock_instances(home, covered_instances(install)):
        current = _load_install(home, install_id)
        if not current or current.state == STATE_DISCONNECTED:
            raise ValidationError("the selected installation is disconnected")
        if current.swarm_pending:
            raise ConflictError(message=SWARM_CLEANUP_REQUIRED)
        return _set_hooks_locked(home, current, enabled, confirm)


def _set_hooks_locked(home, install, enabled, confirm):
    from jiuwen_memory_entry.local._swarm import _check_connection, _WorkerStopped

    install_id = install.install_id
    if HOSTS[install.host].native_hooks:
        return ConnectResult(
            install_id=install_id, state="complete",
            message=f"{install.host} uses its native plugin; hooks are always on",
        )
    if HOSTS[install.host].hook_writer is None:
        return ConnectResult(
            install_id=install_id, state="incomplete",
            message=f"{install.host} has no hook writer",
        )
    host_install = _host_install(home, install)
    writer = HOSTS[install.host].hook_writer()
    note = ""
    try:
        generation = _check_connection(home) if install.worker_scoped else ""
        if install.worker_scoped and not generation:
            raise _WorkerStopped("the Swarm Worker is no longer accepting hooks")
        if enabled:
            unavailable = _hook_unavailable_error(writer, host_install)
            if unavailable is not None:
                return ConnectResult(
                    install_id=install_id, state="incomplete",
                    message=str(unavailable),
                    issue=(
                        LauncherUnavailableError.code
                        if isinstance(unavailable, LauncherUnavailableError) else ""
                    ),
                )
            preflight = getattr(writer, "preflight", None)
            messages = preflight(host_install) if callable(preflight) else []
            if confirm is not None and messages and not confirm("\n".join(messages)):
                return ConnectResult(
                    install_id=install_id,
                    state="aborted",
                    message="hook enable aborted; host configuration was not changed",
                )
            if generation:
                _check_connection(home, generation)
            old = [_entry_from_record(item) for item in install.entries]
            updates = []
            try:
                updates = writer.merge(host_install)
                if not writer.verify(host_install):
                    raise ValidationError(f"{install.host} hook configuration did not verify")
            except Exception as exc:
                old_keys = {_entry_key(e) for e in old}
                candidates = exc.entries if isinstance(exc, PartialHostWriteError) else updates
                rollback_updates = [
                    e
                    for e in candidates
                    if e.snapshots or e.restore_side_effects or _entry_key(e) not in old_keys
                ]
                kept = _undo_pending_layer(install.host, host_install, rollback_updates)
                if kept:
                    records = [_entry_record(e) for e in _merge_entries(old, kept)]
                    _update_record(home, install, entries=records)
                raise
            records = [_entry_record(e) for e in _merge_entries(old, updates)]
            _update_record(home, install, hooks=True, entries=records)
        else:
            takeover, _pending, note = (
                _restore_takeover(install, host_install)
                if install.takeover
                else ({}, None, "")
            )
            old = [_entry_from_record(item) for item in install.entries]
            hook_entries = [entry for entry in old if _is_hook_entry(entry)]
            kept = writer.rollback(host_install, hook_entries)
            records = [
                _entry_record(entry) for entry in old if not _is_hook_entry(entry)
            ]
            records.extend(_entry_record(entry) for entry in kept)
            if any(entry.cleanup_status == "incomplete" for entry in kept):
                _update_record(home, install, entries=records, takeover=takeover)
                return ConnectResult(
                    install_id=install_id,
                    state="incomplete",
                    message=f"could not remove {install.host} hook configuration",
                )
            spec = HOSTS.get(install.host)
            if spec is not None and spec.retired_cleaner is not None:
                ref = install_instance_ref(install)
                root = Path(ref.config_root) if ref.config_root else None
                remaining = spec.retired_cleaner().cleanup_retired(host_install, root=root)
                if remaining:
                    _update_record(home, install, entries=records, takeover=takeover)
                    return ConnectResult(
                        install_id=install_id,
                        state="incomplete",
                        message=f"could not remove retired {install.host} hook configuration",
                    )
            _update_record(home, install, hooks=False, entries=records, takeover=takeover)
        return ConnectResult(
            install_id=install_id, state="complete",
            message=f"hooks {'enabled' if enabled else 'disabled'} for {install.host}"
            + (f"; {note}" if note else ""),
        )
    except Exception as exc:  # noqa: BLE001 - reported to the CLI
        return ConnectResult(install_id=install_id, state="incomplete", message=str(exc))


# -- takeover ----------------------------------------------------------------- #


def _retired_install_ids(
    values: Iterable[object],
    host_install: HostInstall | None = None,
) -> tuple[str, ...]:
    collected: list[str] = []
    for value in values:
        if not isinstance(value, dict):
            continue
        raw: list[object] = [value.get("previous_install_id")]
        extra = value.get("previous_install_ids")
        if isinstance(extra, (list, tuple)):
            raw.extend(extra)
        for candidate in raw:
            if not isinstance(candidate, str) or not candidate:
                continue
            if host_install is not None and not host_install.orphaned_local_install(candidate):
                continue
            if candidate not in collected:
                collected.append(candidate)
    return tuple(collected)


def _install_launcher_override(home: MemoryHome, ref: InstanceRef) -> str:
    spec = HOSTS.get(ref.kind)
    if spec is None or not spec.launcher_names:
        return ""
    from jiuwen_memory_entry.local.hosts.discovery import validated_launcher
    from jiuwen_memory_entry.local.scan import instance_key, load_scan_grant

    raw = load_scan_grant(home).launcher_overrides.get(
        instance_key(ref.kind, asdict(ref)), ""
    )
    if not raw:
        return ""
    return str(validated_launcher(ref.kind, raw) or raw)


def _host_install(home: MemoryHome, install: Installation, *, http_url: str = "") -> HostInstall:
    """Build the launch settings for this installation's interpreter and data directory."""
    # A temporary bridge must use the same release and exit protocol as its service.
    previous_interpreter = ""
    if install.worker_scoped:
        interpreter = install.bridge_interpreter or sys.executable
    else:
        interpreter = _recorded_interpreter(home, for_matching=True)
        if Path(interpreter).stem.lower() in {"workswarm", "jiuwenswarm"}:
            if Path(interpreter).is_absolute() and not http_url:
                previous_interpreter = interpreter
            interpreter = ""
    ref = install_instance_ref(install)
    previous_ids = _retired_install_ids(
        entry.get("value") for entry in install.entries if entry.get("layer") == "mcp"
    )
    launcher_override = _install_launcher_override(home, ref)
    return HostInstall(
        install_id=install.install_id,
        host=install.host,
        connector_id=install.connector_id,
        project=install.project,
        interpreter=interpreter,
        previous_interpreter=previous_interpreter,
        memory_home=str(home.root.resolve()),
        http_url=http_url,
        launcher_override=launcher_override,
        previous_install_id=previous_ids[0] if previous_ids else "",
        previous_install_ids=previous_ids,
        profile=install.profile or (ref.profile if ref.profile != "default" else ""),
        edition=ref.edition,
        scope=ref.scope,
        project_root=ref.project_root,
        current_install_ids=(
            (install.install_id,) if install.state == STATE_CONNECTED else ()
        ),
        recorded_hooks=tuple(
            _entry_from_record(entry) for entry in install.entries if entry.get("layer") == "hook"
        ),
    )


def _recoverable_install_ids(writer, install: HostInstall) -> tuple[str, ...]:
    recover = getattr(writer, "recoverable_install_ids", None)
    if not callable(recover):
        return ()
    ids = recover(install)
    if not isinstance(ids, (tuple, list)):
        return ()
    return tuple(dict.fromkeys(ids))


def replacement_check(
    home: MemoryHome, host: str, instance: InstanceRef, *, http_url: str = "",
    restoring: Installation | None = None,
) -> ReplacementCheck | None:
    """Read every replaceable access layer before asking for one confirmation."""
    ref = canonical_instance(host, asdict(instance))
    if not host_directory_matches(ref):
        raise ValidationError("host configuration directory changed; scan again")
    try:
        interpreter = home.interpreter_file.read_text(encoding="utf-8").strip()
    except OSError:
        interpreter = ""
    known: list[Installation] = []
    for record in _all_installs(home):
        if record.host != host:
            continue
        covered = tuple(
            canonical_instance(host, asdict(item)) for item in covered_instances(record)
        )
        if covered == (ref,):
            known.append(record)
    connected = [record for record in known if record.state == STATE_CONNECTED]
    active = [
        record for record in known
        if record.state in {STATE_CONNECTED, STATE_INSTALLING}
    ]
    if len(active) > 1:
        raise HostConfigConflict(
            "multiple active installations use this host instance: "
            + ", ".join(sorted(record.install_id for record in active))
        )
    previous = [
        record for record in known
        if record.state == STATE_DISCONNECTED
    ]
    retained_skill_ids = _preserved_skill_install_ids_for_ref(home, host, ref)
    if not active and len(previous) == 1:
        retained_skill_ids = tuple(
            sorted((*retained_skill_ids, previous[0].install_id))
        )
    preview = HostInstall(
        restoring.install_id if restoring else "", host, "", "", interpreter=interpreter,
        memory_home=str(home.root.resolve()), http_url=http_url,
        profile=ref.profile, edition=ref.edition, scope=ref.scope,
        project_root=ref.project_root,
        current_install_ids=(
            (connected[0].install_id,) if len(connected) == 1 else ()
        ),
        preserve_skill_install_ids=retained_skill_ids,
    )
    spec = HOSTS[host]
    writers = [spec.mcp_writer()]
    if spec.skill_writer is not None:
        writers.append(spec.skill_writer())
    preview = replace(
        preview,
        recoverable_install_ids=_recoverable_install_ids(writers[0], preview),
    )
    # step_hosts also removes retired hooks when the new installation disables them.
    cleanup_hooks = (
        preview.recoverable_install_ids and spec.retired_cleaner is None
        and not spec.native_hooks
    )
    check_hooks = restoring is None or restoring.hooks or cleanup_hooks
    if spec.hook_writer is not None and check_hooks:
        writers.append(spec.hook_writer())
    items: list[ReplacementItem] = []
    for writer in writers:
        conflicts = getattr(writer, "replacement_conflicts", None)
        if callable(conflicts):
            items.extend(conflicts(preview))
    if not items:
        return None
    planned = tuple(sorted(items, key=_replacement_key))
    if len(connected) == 1 and _items_match_record(planned, connected[0]):
        return None
    known_residual = (
        not active
        and len(previous) == 1
        and _items_match_record(planned, previous[0])
    )
    record_ids = tuple(sorted(record.install_id for record in previous))
    return ReplacementCheck(
        items=planned,
        known_residual=known_residual,
        token=replacement_token_value(host, ref, planned, record_ids),
        record_ids=record_ids,
    )


def _recorded_mcp(install: Installation) -> tuple[ReplacementItem, ...]:
    recorded: list[ReplacementItem] = []
    for raw in install.entries:
        if raw.get("layer", "mcp") != "mcp":
            continue
        value = raw.get("value")
        if isinstance(value, dict) and "entry" in value:
            if install.host == "workbuddy":
                name = str(value.get("name") or raw.get("raw") or "")
            elif install.host == "dsh":
                name = str(value.get("id") or "")
            else:
                name = "jiuwen-memory"
            recorded.append(
                ReplacementItem(
                    "mcp", str(raw.get("path", "")), name, value["entry"]
                )
            )
    return tuple(recorded)


def _replacement_key(item: ReplacementItem) -> tuple:
    return (
        item.layer,
        item.path,
        item.name,
        item.action,
        json.dumps(item.value, ensure_ascii=False, sort_keys=True, default=repr),
    )


def _matches_recorded_hermes_plugin(item: ReplacementItem, entry: dict) -> bool:
    value = item.value
    recorded = entry.get("value")
    if not isinstance(value, dict) or not isinstance(recorded, dict):
        return False
    if value.get("managed") is not True or entry.get("section") != "plugin":
        return False
    digest = value.get("digest")
    if not digest or digest != recorded.get("digest"):
        return False
    receipt = value.get("receipt")
    return bool(receipt) and receipt == recorded.get("receipt")


def _items_match_record(
    items: tuple[ReplacementItem, ...], record: Installation
) -> bool:
    def _normalize(item: ReplacementItem) -> ReplacementItem:
        if record.host == "workbuddy" and item.layer == "mcp":
            return replace(item, value=_without_mcp_defaults(item.value))
        return item

    remaining = [_normalize(item) for item in items]
    for recorded in _recorded_mcp(record):
        try:
            remaining.remove(_normalize(recorded))
        except ValueError:
            return False
    for item in tuple(remaining):
        matching = []
        for entry in record.entries:
            if entry.get("layer") != item.layer:
                continue
            if str(entry.get("path", "")) != item.path:
                continue
            matching.append(entry)
        if item.layer == "mcp":
            return False
        if item.layer == "skill":
            if not matching or not isinstance(item.value, dict):
                return False
            manifest = item.value.get("manifest")
            recorded_value = matching[0].get("value")
            recorded_digest = (
                recorded_value.get("digest") if isinstance(recorded_value, dict) else None
            )
            if not isinstance(manifest, dict):
                return False
            if manifest.get("install_ids") != [record.install_id]:
                return False
            if manifest.get("content_digest") != recorded_digest:
                return False
            if item.value.get("digest") != recorded_digest:
                return False
        elif item.layer == "hook":
            if isinstance(item.value, dict) and "event" in item.value:
                section = f"hooks.{item.value['event']}"
                matching = [entry for entry in matching if entry.get("section") == section]
            if not matching:
                return False
            entry = matching[0]
            if item.name == "memory.provider":
                if (
                    entry.get("section") != "memory.provider"
                    or not isinstance(item.value, dict)
                    or item.value.get("install_id") != record.install_id
                ):
                    return False
            elif (
                isinstance(item.value, dict)
                and item.value.get("entry") == entry.get("value")
            ):
                pass
            elif (
                isinstance(item.value, dict)
                and item.value.get("record") == entry.get("value")
            ):
                pass
            elif _matches_recorded_hermes_plugin(item, entry):
                pass
            else:
                return False
        remaining.remove(item)
    return not remaining


def _preserved_skill_install_ids(
    home: MemoryHome, install: Installation
) -> tuple[str, ...]:
    return _preserved_skill_install_ids_for_ref(
        home, install.host, install_instance_ref(install)
    )


def _preserved_skill_install_ids_for_ref(
    home: MemoryHome, host: str, ref: InstanceRef
) -> tuple[str, ...]:
    preserved = []
    for record in _all_installs(home):
        if record.host != host:
            continue
        if record.state not in {STATE_CONNECTED, STATE_INSTALLING}:
            continue
        if install_instance_ref(record) != ref:
            preserved.append(record.install_id)
    return tuple(sorted(preserved))


def retire_replaced_records(
    home: MemoryHome, host: str, instance: InstanceRef, keep_install_id: str,
    *, record_ids: tuple[str, ...] | None = None,
) -> tuple[str, ...]:
    """Remove superseded disconnected records after the full replacement commits."""
    ref = canonical_instance(host, asdict(instance))
    remaining = set(record_ids or ()) - {keep_install_id}
    failed = set()
    for record in _all_installs(home):
        if record.install_id == keep_install_id:
            continue
        if record_ids is not None and record.install_id not in remaining:
            continue
        if record.host != host or record.state != STATE_DISCONNECTED:
            continue
        covered = tuple(
            canonical_instance(host, asdict(item)) for item in covered_instances(record)
        )
        if covered != (ref,):
            continue
        try:
            shutil.rmtree(_install_dir(home, record.install_id))
            remaining.discard(record.install_id)
        except OSError as exc:
            failed.add(record.install_id)
            logger.warning(
                "could not retire replaced %s install record %s: %s",
                host,
                record.install_id,
                exc,
            )
    if record_ids is not None:
        for item in tuple(remaining):
            try:
                _install_dir(home, item).lstat()
            except FileNotFoundError:
                remaining.discard(item)
            except OSError:
                logger.warning("could not verify replaced install record %s", item)
    return tuple(sorted(remaining | failed))


def dsh_record_cleanup_plan(
    home: MemoryHome, install_id: str,
) -> DshRecordCleanup | None:
    """Describe old records that can be removed without touching the live connect."""
    install = _load_install(home, install_id)
    if install is None or install.host != "dsh" or install.state != STATE_CONNECTED:
        raise ValidationError("a connected DSH installation is required")
    ref = canonical_instance("dsh", asdict(install_instance_ref(install)))
    if covered_instances(install) != (ref,):
        raise ValidationError("DSH installation covers more than one profile")
    record_ids = []
    for record in _all_installs(home):
        if record.install_id == install.install_id or record.host != "dsh":
            continue
        if record.state != STATE_DISCONNECTED or not record.entries:
            continue
        covered = tuple(
            canonical_instance("dsh", asdict(item)) for item in covered_instances(record)
        )
        if covered == (ref,):
            record_ids.append(record.install_id)
    if not record_ids:
        return None
    host_install = replace(_host_install(home, install), hooks_enabled=install.hooks)
    spec = HOSTS["dsh"]
    verified = spec.mcp_writer().verify(host_install)
    if spec.skill_writer is not None:
        verified = verified and spec.skill_writer().verify(host_install)
    if spec.hook_writer is not None:
        verified = verified and spec.hook_writer().verify(host_install)
    if not verified:
        raise ConflictError(message="current DSH configuration does not match its connection")
    if replacement_check(home, "dsh", ref) is not None:
        raise ConflictError(message="DSH still has configuration requiring replacement")
    ordered = tuple(sorted(record_ids))
    payload = json.dumps(
        {"install_id": install_id, "instance": asdict(ref), "records": ordered},
        sort_keys=True,
        separators=(",", ":"),
    )
    return DshRecordCleanup(
        install_id=install_id,
        record_ids=ordered,
        token=hashlib.sha256(payload.encode()).hexdigest(),
    )


def cleanup_dsh_records(
    home: MemoryHome,
    install_id: str,
    record_ids: tuple[str, ...],
    token: str,
) -> tuple[str, ...]:
    """Delete only the old records in the fresh, confirmed plan."""
    install = _load_install(home, install_id)
    if install is None or install.host != "dsh":
        raise ValidationError("a connected DSH installation is required")
    ref = install_instance_ref(install)
    with lock_instances(home, (ref,)):
        plan = dsh_record_cleanup_plan(home, install_id)
        if plan is None or plan.record_ids != tuple(sorted(record_ids)) or plan.token != token:
            raise ConflictError(message="DSH old records changed; review the cleanup again")
        failed = []
        for record_id in plan.record_ids:
            try:
                shutil.rmtree(_install_dir(home, record_id))
            except OSError as exc:
                logger.warning(
                    "could not clean retired dsh install record %s: %s",
                    record_id,
                    exc,
                )
                failed.append(record_id)
        return tuple(failed)


def replacement_token_value(
    host: str,
    instance: InstanceRef,
    items: tuple[ReplacementItem, ...],
    record_ids: tuple[str, ...] = (),
) -> str:
    """Opaque identity for the exact replacement list shown to the user."""
    ref = canonical_instance(host, asdict(instance))
    ordered = sorted(
        items,
        key=_replacement_key,
    )
    payload = {
        "host": host,
        "instance": asdict(ref),
        "records": sorted(record_ids),
        "entries": [
            {
                "layer": item.layer,
                "path": item.path,
                "name": item.name,
                "action": item.action,
                "value": item.value,
            }
            for item in ordered
        ],
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=repr
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def current_mcp_config_matches(
    home: MemoryHome, install: Installation, ref: InstanceRef, *, http_url: str = "",
) -> bool:
    """Check a discovered instance's MCP config without using worker environment or launching it."""
    launch = replace(
        _host_install(home, install, http_url=http_url),
        profile=ref.profile,
        config_root=Path(ref.config_root),
    )
    try:
        writer = HOSTS[install.host].mcp_writer()
        if writer.verify(launch):
            return True
        # Match the recorded packaged command under the same rules as explicit verification.
        return bool(launch.previous_interpreter) and writer.verify(
            replace(launch, interpreter=launch.previous_interpreter)
        )
    except (OSError, ValueError, ValidationError):
        return False


def _local_bridge_home_matches(home: MemoryHome, recorded_home: str) -> bool:
    """Whether an MCP launch selects this Local service without consulting a default fallback."""
    try:
        if recorded_home:
            path = Path(recorded_home).expanduser()
            return path.is_absolute() and MemoryHome(path).canonical == home.canonical
        return resolve_home().canonical == home.canonical
    except (OSError, RuntimeError, ValidationError):
        return False


def _configured_bridge(home: MemoryHome, install: Installation, *, http_url="") -> HostInstall:
    if not host_directory_matches(install_instance_ref(install)):
        raise BridgeCheckError("mcp_config_changed")
    host_install = _host_install(home, install, http_url=http_url)
    writer = HOSTS[install.host].mcp_writer()
    profiles = covered_instances(install)

    def matches(launch: HostInstall) -> bool:
        return bool(profiles) and all(
            writer.verify(replace(launch, profile=ref.profile)) for ref in profiles
        )

    if matches(host_install):
        return host_install
    if host_install.previous_interpreter:
        recorded = replace(host_install, interpreter=host_install.previous_interpreter)
        if matches(recorded):
            return recorded
    # Older writers left the home implicit, including clients started with
    # JIUWEN_MEMORY_HOME set. Check the launcher's actual directory selection.
    legacy = replace(host_install, memory_home="")
    if not http_url and matches(legacy) and _local_bridge_home_matches(home, ""):
        return legacy
    raise BridgeCheckError("mcp_config_changed")


def recorded_bridge(home: MemoryHome, install: Installation, *, http_url="") -> HostInstall:
    """Verify the unchanged host entry and return its original managed launch settings."""
    if not host_directory_matches(install_instance_ref(install)):
        raise BridgeCheckError("mcp_config_changed")
    raw_launches = []
    for entry in install.entries:
        if entry.get("layer") != "mcp":
            continue
        value = entry.get("value")
        if not isinstance(value, dict) or not isinstance(value.get("entry"), dict):
            continue
        raw_launches.append(value["entry"])
    if install.host == "dsh":
        launches = [
            {
                key: value
                for key, value in launch.get("config", {}).items()
                if key in {"command", "args", "env"}
            }
            if isinstance(launch.get("config"), dict)
            else {}
            for launch in raw_launches
        ]
    else:
        launches = raw_launches
    if not launches or any(launch != launches[0] for launch in launches[1:]):
        raise BridgeCheckError("mcp_config_changed")
    launch = launches[0]
    command = launch.get("command")
    environment = launch.get("env")
    if not isinstance(command, str) or not command or not isinstance(environment, dict):
        raise BridgeCheckError("mcp_config_changed")
    recorded_http = str(environment.get("JIUWEN_MEMORY_HTTP_URL") or "")
    recorded_home = str(environment.get("JIUWEN_MEMORY_HOME") or "")
    if http_url:
        if (
            recorded_http.rstrip("/") != http_url.rstrip("/")
            or recorded_home
            or environment.get("JIUWEN_MEMORY_HTTP_STATE") != str(home.root.resolve())
        ):
            raise BridgeCheckError("mcp_config_changed")
    elif recorded_http:
        raise BridgeCheckError("mcp_config_changed")
    elif not _local_bridge_home_matches(home, recorded_home):
        raise BridgeCheckError("mcp_config_changed")
    host_install = replace(
        _host_install(home, install, http_url=recorded_http),
        interpreter=command,
        memory_home=str(home.root.resolve()) if recorded_http else recorded_home,
    )
    writer = HOSTS[install.host].mcp_writer()
    if not all(
        writer.verify(replace(host_install, profile=ref.profile))
        for ref in covered_instances(install)
    ):
        raise BridgeCheckError("mcp_config_changed")
    return host_install


def verify_connection(home: MemoryHome, install: Installation, *, http_url="") -> str:
    """Recheck the existing host configuration and bridge without rewriting either."""
    result = VERIFIED
    contract_digest = ""
    try:
        try:
            host_install = _configured_bridge(home, install, http_url=http_url)
        except (OSError, ValueError, ValidationError) as exc:
            logger.warning("Could not read %s bridge configuration (%s)",
                           install.host, type(exc).__name__)
            raise BridgeCheckError("mcp_config_changed") from exc
        if not http_url:
            try:
                discovery_module.ensure_service(home)
            except (ConflictError, ValidationError, OSError, RuntimeError) as exc:
                logger.warning("Could not reach the service for %s verification (%s)",
                               install.host, type(exc).__name__)
                raise BridgeCheckError("mcp_service_failed") from exc
        contract_digest = check_bridge(host_install, home.run_dir)
    except BridgeCheckError as exc:
        result = exc.code
    with _settings_lock(home):
        current = _load_install(home, install.install_id)
        if (current is None or current.state != STATE_CONNECTED
                or current.instance != install.instance):
            return "target_changed"
        entries = current.entries
        if result == VERIFIED and contract_digest:
            entries = [
                {
                    **record,
                    "value": {**record["value"], "contract_digest": contract_digest},
                }
                if record.get("layer") == "mcp" and isinstance(record.get("value"), dict)
                else record
                for record in current.entries
            ]
        if current.mcp_check != result or entries != current.entries:
            _write_record(home, replace(current, mcp_check=result, entries=entries))
    return "" if result == VERIFIED else result


def takeover_blocker(install: Installation) -> str:
    """Why takeover is not offered for ``install``; empty when it is (F17 D16 §7).

    The hooks must be on (MCP alone may record nothing), the setting that
    switches the host's own memory off must be verified for the host, and the
    host must provide the writer for it.
    """
    host = install.host
    if not install.hooks:
        return f"hooks are off for {host}: takeover is offered only with hooks on"
    capabilities = CAPABILITIES.get(host)
    verified = capabilities.takeover if capabilities is not None else "unsupported"
    if verified != "supported":
        return f"switching off {host}'s own memory is {verified}"
    spec = HOSTS.get(host)
    if spec is None or spec.takeover is None:
        return f"{host} has no takeover writer"
    return ""


def takeover_current(home: MemoryHome, install: Installation) -> object | None:
    """The host's own-memory setting as it is now; ``None`` when it cannot be read."""
    spec = HOSTS.get(install.host)
    if spec is None or spec.takeover is None:
        return None
    current: object | None = None
    try:
        current = spec.takeover().current(_host_install(home, install))
    except Exception:  # noqa: BLE001 - shown as unknown
        current = None
    return current


def _takeover_entry(takeover: dict) -> EntryRef | None:
    record = takeover.get("entry")
    return _entry_from_record(record) if isinstance(record, dict) and record else None


def _takeover_noop(install: Installation, enabled: bool) -> ConnectResult | None:
    """The outcome when ``install`` is already in the requested takeover state."""
    if bool(install.takeover) != enabled:
        return None
    state = "already taken over" if enabled else "not taken over"
    return ConnectResult(
        install_id=install.install_id, state="complete",
        message=f"{install.host}'s own memory is {state}",
    )


def _takeover_prompt(install: Installation) -> str:
    return (
        f"takeover switches off {install.host}'s own memory for install "
        f"{install.install_id}: agent memory records this host from now on. The host's "
        "existing memory files are not deleted or rewritten; `jiuwen-memory takeover "
        f"off {install.host}`, turning the hooks off or `disconnect` switches its own "
        "memory back on.\ncontinue and change host configuration?"
    )


def _restore_takeover(
    install: Installation, host_install: HostInstall
) -> tuple[dict, EntryRef | None, str]:
    """Switch the host's own memory back on for an install under takeover.

    Returns the ``takeover`` field to keep in the record (empty once nothing is
    left to restore), the entry that is still switched off if any, and a note
    for the report. A value the user changed in the meantime stays; a restore
    that raises keeps the record, so the original value is not lost.
    """
    entry = _takeover_entry(install.takeover)
    if entry is None:
        return {}, None, ""
    host = install.host
    spec = HOSTS.get(host)
    failure = f"{host} has no takeover writer" if spec is None or spec.takeover is None else ""
    if not failure:
        try:
            if spec.takeover().restore(host_install, entry):
                return {}, None, f"{host}'s own memory is back on"
        except Exception as exc:  # noqa: BLE001 - reported, the caller goes on
            failure = f"{type(exc).__name__}: {exc}"
        else:
            return {}, entry, TAKEOVER_USER_CHANGED
    return (
        dict(install.takeover),
        entry,
        f"restoring {host}'s own memory failed: {failure}",
    )


def set_takeover(
    home: MemoryHome,
    install_id: str,
    enabled: bool,
    *,
    confirm=None,
    sync_ok: Callable[[Installation], bool],
) -> ConnectResult:
    """Switch the host's own memory off for one install, or back on (F17 D16 §7).

    Takeover is offered only with the hooks on, a verified setting and a host
    writer for it; the install's sync must have completed first (``sync_ok`` is
    the caller's verdict), otherwise nothing is changed. The original value is
    recorded with the entry and put back when takeover is turned off, unless
    the user changed it in the meantime.
    """
    install = _load_install(home, install_id)
    if install is None:
        raise ValidationError(f"unknown install: {install_id}")
    if enabled:
        blocked = takeover_blocker(install)
        if blocked:
            return ConnectResult(install_id, "unsupported", message=blocked)
    settled = _takeover_noop(install, enabled)
    if settled is not None:
        return settled
    if enabled:
        if not sync_ok(install):
            return ConnectResult(install_id, "incomplete", message=TAKEOVER_NEEDS_SYNC)
        if confirm is not None and not confirm(_takeover_prompt(install)):
            return ConnectResult(
                install_id, "aborted",
                message="takeover aborted; host configuration was not changed",
            )
    try:
        with _settings_lock(home):
            current = _load_install(home, install_id) or install
            settled = _takeover_noop(current, enabled)
            if settled is not None:
                result = settled
            else:
                host_install = _host_install(home, current)
                if enabled:
                    entry = HOSTS[current.host].takeover().disable(host_install)
                    updated = replace(current, takeover={"entry": _entry_record(entry)})
                    state = "complete"
                    message = (
                        f"{current.host}'s own memory is switched off; "
                        "agent memory records this host from now on"
                    )
                else:
                    takeover, _pending, message = _restore_takeover(current, host_install)
                    updated = replace(current, takeover=takeover)
                    state = "incomplete" if takeover else "complete"
                _write_record(home, updated)
                result = ConnectResult(install_id, state, message=message)
    except Exception as exc:  # noqa: BLE001 - reported to the CLI
        result = ConnectResult(install_id, "incomplete", message=str(exc))
    return result


def set_sync_policy(
    home: MemoryHome,
    install_id: str,
    *,
    allowed: bool | None = None,
    root: str | None = None,
    interval: int | None = None,
    project: str | None = None,
) -> Installation:
    """Update only the sync authorization fields; no host file is touched."""
    with _settings_lock(home), file_lock(
        home.data_dir / "sync-policy.lock",
        timeout=10.0,
        conflict_message="another process is updating sync policy",
    ):
        install = _load_install(home, install_id)
        if install is None:
            raise ValidationError(f"unknown install: {install_id}")
        sync = dict(install.sync or {})
        if allowed is not None:
            sync["allowed"] = bool(allowed)
        if root is not None:
            sync["root"] = str(root)
        if interval is not None:
            if interval < 0:
                raise ValidationError("sync interval must be >= 0")
            sync["interval"] = int(interval)
        if project is not None:
            sync["project"] = str(project)
        updated = replace(install, sync=sync)
        _write_record(home, updated)
        return updated


def set_sync_grant(
    home: MemoryHome, install_id: str, grant, *, expected: Installation | None = None,
) -> Installation:
    with _settings_lock(home), file_lock(
        home.installs_dir / install_id / "grant.lock",
        timeout=10.0,
        conflict_message="sync authorization is changing",
    ):
        install = _load_install(home, install_id)
        if install is None:
            raise ValidationError(f"unknown install: {install_id}")
        if expected is not None and install != expected:
            raise ConflictError(message="Agent installation changed; refresh its import options")
        updated = replace(install, sync=grant.as_dict())
        _write_record(home, updated)
        return updated


@dataclass(frozen=True)
class UpgradeResult:
    state: str
    install_id: str
    message: str = ""


def upgrade_install(home: MemoryHome, install_id: str, *, choose_profile) -> UpgradeResult:
    """Fill ``instance`` for records written before instance-aware selection."""
    with _settings_lock(home):
        install = _load_install(home, install_id)
        if install is None:
            raise ValidationError(f"unknown install: {install_id}")
        if install.instance is not None:
            return UpgradeResult("unchanged", install_id)
        host_spec = HOSTS.get(install.host)
        if host_spec is None:
            return UpgradeResult("unchanged", install_id)
        if host_spec.upgrade_instance is None:
            detected = host_spec.instance(
                profile=install.profile,
                edition=install.edition,
                scope=install.instance.scope if install.instance else "",
            )
            instance = InstanceRef(install.host, **detected)
        else:
            upgraded = host_spec.upgrade_instance(
                [dict(entry) for entry in install.entries], choose_profile
            )
            if upgraded is None:
                return UpgradeResult("pending_choice", install_id)
            instance = InstanceRef(install.host, **upgraded)
        _write_record(home, replace(install, instance=instance))
        return UpgradeResult("upgraded", install_id)
