# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Swarm shutdown and opt-in restoration of Local installations (F17)."""

from __future__ import annotations

import logging
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TypeGuard

from jiuwen_memory.api import ConflictError, PermissionDeniedError, Scope, ValidationError
from jiuwen_memory_entry.local.client import ServiceClient
from jiuwen_memory_entry.local.discovery import live_discovery
from jiuwen_memory_entry.local.hosts import HostConfigConflict, _restore_host_home
from jiuwen_memory_entry.local.hosts.macos_apps import application_roots
from jiuwen_memory_entry.local.hosts.registry import HOSTS
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    STATE_DISCONNECTED,
    STATE_INSTALLING,
    Installation,
    InstanceRef,
    ProjectSpaceDenied,
    _all_installs,
    _entry_record,
    _load_install,
    _mark_and_revoke,
    _revoke_install_token,
    _settings,
    _update_record,
    covered_instances,
    finish_disconnect,
    host_directory_matches,
    install_instance_ref,
    lock_instances,
    replacement_check,
    retire_replaced_records,
    step_hosts,
    step_token,
)
from jiuwen_memory_entry.local.locks import _busy_file, _cleanup_wait, file_lock
from jiuwen_memory_entry.local.mcp_check import VERIFIED
from jiuwen_memory_entry.local.scan import (
    PathView,
    _same_instance,
    instance_key,
    load_scan_grant,
    replacement_confirmation,
)

logger = logging.getLogger(__name__)


def _clients(home):
    for install in _all_installs(home):
        if install.host != "jiuwenswarm" and install.host in HOSTS:
            yield install


def _set_restore(home, install_id: str, enabled: bool) -> None:
    """Only an explicit user action may opt an installed client into restoration."""
    install = next((i for i in _clients(home) if i.install_id == install_id), None)
    if not install:
        raise ConflictError(message="unknown Swarm client")
    with lock_instances(home, covered_instances(install), timeout=0):
        fresh = _load_install(home, install_id)
        if not fresh:
            raise ConflictError(message="unknown Swarm client")
        eligible = (
            fresh.worker_scoped and fresh.state == STATE_CONNECTED and not fresh.swarm_pending
        )
        if enabled and not eligible:
            raise ConflictError(message="refresh the client before changing restore settings")
        _update_record(home, fresh, swarm_restore=enabled)


def _cleanup(home, install: Installation):
    with lock_instances(home, covered_instances(install), timeout=_cleanup_wait()):
        fresh = _load_install(home, install.install_id)
        if not fresh or fresh.swarm_pending != "cleanup":
            return
        with file_lock(home.installs_dir / fresh.install_id / "sync.lock", timeout=_cleanup_wait()):
            kept = finish_disconnect(home, fresh, suspend=True)
            if kept:
                raise ConflictError(message="changed host configuration was preserved")


def _suspend_clients(home, *, retry_only=False, before_start=False) -> list[str]:
    """Revoke all third-party access first. One locked client cannot spare another."""
    pending = []
    failures = []
    for client in _clients(home):
        if client.swarm_pending != "cleanup":
            # Never revoke a user installation that was already active before this run.
            if retry_only or not client.worker_scoped or client.state == STATE_DISCONNECTED:
                continue
        try:
            pending.append(_mark_and_revoke(home, client))
        except Exception as exc:  # noqa: BLE001 - attempt every revocation
            logger.error("Swarm revocation pending for %s (%s)", client.host, type(exc).__name__)
            failures.append(client.install_id)
    unsafe = bool(failures)
    for client in pending:
        try:
            _cleanup(home, client)
        except Exception as exc:  # noqa: BLE001 - the remaining installations still need cleanup
            logger.warning("Swarm cleanup pending for %s (%s)", client.host, type(exc).__name__)
            failures.append(client.install_id)
    if unsafe and before_start:
        raise ConflictError(message="cannot verify revocation of previous Swarm connections")
    return failures


@contextmanager
def _restore_environment(install: Installation):
    # A GUI Worker may not inherit the shell's home variables. The last Portal
    # session and the scan defaults can both refer to a different installation.
    ref = install.instance
    if not ref or not Path(ref.config_root).is_absolute():
        raise ConflictError(message="host directory unavailable")
    root = Path(ref.config_root)
    if root.resolve() != root:
        raise ConflictError(message="host directory changed")
    enterprise = install.host == "workbuddy" and ref.edition == "enterprise"
    host = "codebuddy" if enterprise else install.host
    with _restore_host_home(f"JIUWEN_{host.upper()}_HOME", ref.config_root):
        yield ref


def _check_restore_config(home, install: Installation, ref: InstanceRef, stopping):
    # The bridge needs a fresh token, but a known conflict must not rotate it.
    # Retry only this read-only check. Writers revalidate under their own locks.
    for attempt in range(3):
        try:
            checked = replacement_check(home, install.host, ref, restoring=install)
            if checked is not None and not _restore_config_is_replaceable(checked):
                raise ConflictError(message="host configuration could not be verified")
            return checked
        except OSError as exc:
            if attempt == 2 or not _busy_file(exc):
                raise
            if stopping is None or stopping.wait(0.05):
                raise
    raise RuntimeError("restore configuration check exhausted retries")


def _restore_config_is_replaceable(checked) -> bool:
    from jiuwen_memory_entry.local.hosts.skill import _valid_manifest

    for item in checked.items:
        if item.layer != "skill":
            continue
        value = item.value
        if not isinstance(value, dict):
            return False
        if not value.get("manifest_exists"):
            continue
        manifest = value.get("manifest")
        if not isinstance(manifest, dict) or not _valid_manifest(manifest):
            return False
    return True


def _restore_prerequisites(home, install: Installation, stopping=None):
    """Validate the durable restore grant without changing either installation."""
    ref = install_instance_ref(install)
    if not host_directory_matches(ref) or covered_instances(install) != (ref,):
        raise ConflictError(message="host instance changed")
    grant = load_scan_grant(home)
    if instance_key(install.host, asdict(ref)) in grant.dismissed:
        raise PermissionDeniedError(message="client was dismissed")
    # Only inspect the previously approved instance, even when periodic scan is off.
    view = PathView(
        [Path(ref.config_root)], depth=grant.depth, max_entries=grant.max_entries,
        extra_roots=[Path(ref.project_root)] if ref.project_root else [],
        metadata_roots=application_roots(),
        launcher_overrides=grant.launcher_overrides,
    )
    probe = HOSTS[install.host].probe
    if not probe or not any(
        r.state == "found" and _same_instance(install, r) for r in probe(view)
    ):
        raise ConflictError(message="the approved host was not detected")
    for other in _clients(home):
        if other.install_id == install.install_id or ref not in covered_instances(other):
            continue
        if other.state != STATE_DISCONNECTED or other.swarm_pending == "cleanup":
            raise ConflictError(message="another installation owns this instance")
    settings = _settings(home)["memory_api"]["globals"]
    connector = settings.get("continuity_connectors", {}).get(install.connector_id, {})
    if not connector.get("enabled", True):
        raise PermissionDeniedError(message="connection disabled")
    if (
        connector.get("actor") != asdict(install.actor)
        or connector.get("source_app") != install.host
        or connector.get("projects") != [install.project]
    ):
        raise PermissionDeniedError(message="connection grant changed")
    service = live_discovery(home)
    if not service or (stopping is not None and stopping.is_set()):
        raise ConflictError(message="service unavailable")
    return ref, service


def _resume(
    home, install: Installation, stopping, *, replacement_token: str = ""
) -> bool:
    with _restore_environment(install):
        return _resume_instance(
            home, install, stopping, replacement_token=replacement_token,
        )


def _resume_instance(
    home, install: Installation, stopping, *, replacement_token: str = "",
) -> bool:
    """Retain the durable identity and sync policy. Never provision missing rights."""
    ref, service = _restore_prerequisites(home, install, stopping)
    checked = _check_restore_config(home, install, ref, stopping)
    replacements = ()
    replacement_record_ids = ()
    if replacement_token:
        if checked is None or replacement_token != checked.token:
            return False
        replacements = checked.items
        replacement_record_ids = checked.record_ids
    elif checked is not None:
        return False
    original = install
    install = _update_record(
        home, install, state=STATE_INSTALLING, worker_scoped=True, swarm_pending="cleanup",
        bridge_interpreter=sys.executable, replacement_record_ids=replacement_record_ids,
    )
    try:
        token = step_token(home, install, replace_token=True)
        status, _ = ServiceClient(service, token).post(
            "/v1/get_space", {"org": install.actor.org, "space": install.project}
        )
        if status == 403:
            raise ProjectSpaceDenied("project membership denied")
        if status != 200 or stopping.is_set():
            raise PermissionDeniedError(message="project membership must be confirmed")

        def commit(entries):
            nonlocal install
            if stopping.is_set():
                raise ConflictError(message="service stopping")
            install = _update_record(
                home, install, state=STATE_CONNECTED, mcp_check=VERIFIED, swarm_pending="",
                disconnected_profiles=(), entries=[_entry_record(e) for e in entries],
            )

        if replacements:
            step_hosts(home, install, replacements=replacements, commit=commit)
        else:
            written = step_hosts(home, install)
            commit(written.entries)
    except Exception as exc:
        current = _load_install(home, install.install_id) or install
        if replacements:
            _revoke_install_token(home, current)
            _update_record(
                home, current, state=original.state, worker_scoped=original.worker_scoped,
                swarm_pending=original.swarm_pending,
                bridge_interpreter=original.bridge_interpreter,
                mcp_check=original.mcp_check,
                replacement_record_ids=original.replacement_record_ids,
            )
            if isinstance(exc, HostConfigConflict):
                # Recheck the plan after rollback, just as for a stale preflight token.
                return False
        else:
            _cleanup(home, _mark_and_revoke(home, current))
        raise
    if replacements:
        try:
            remaining = retire_replaced_records(
                home, install.host, ref, install.install_id, record_ids=replacement_record_ids,
            )
            _update_record(home, install, replacement_record_ids=remaining)
        except Exception as exc:  # noqa: BLE001 - committed connection must survive cleanup
            logger.warning("Swarm replaced-record cleanup pending (%s)", type(exc).__name__)
    return True


def restore_replacement_confirmation(
    home, install: Installation, *, manual_retry: bool = False,
) -> dict | None:
    """Return the shared Portal replacement plan for a pending Swarm restore."""
    if not (manual_retry or install.swarm_restore):
        return None
    if not _can_restore(install, replacement_confirmed=True):
        return None
    try:
        with _restore_environment(install) as ref:
            _restore_prerequisites(home, install)
            checked = _check_restore_config(home, install, ref, None)
    except (ConflictError, PermissionDeniedError, ValidationError, OSError, ValueError):
        return None
    if checked is None:
        return None
    confirmation = replacement_confirmation(install.host, asdict(ref), checked)
    confirmation.update(
        operation="restore",
        install_id=install.install_id,
        variant=ref.profile or ref.edition or "",
    )
    return confirmation


@dataclass(frozen=True)
class _RestoreGrant:
    """Identity and approved options that must survive locking. Sync metadata may change."""

    install_id: str
    host: str
    connector_id: str
    actor: Scope
    project: str
    instance: InstanceRef | None
    profile: str
    edition: str
    capture: str
    hooks: bool


def _restore_grant(install: Installation) -> _RestoreGrant:
    return _RestoreGrant(
        install_id=install.install_id,
        host=install.host,
        connector_id=install.connector_id,
        actor=install.actor,
        project=install.project,
        instance=install.instance,
        profile=install.profile,
        edition=install.edition,
        capture=install.capture,
        hooks=install.hooks,
    )


def _can_restore(
    install: Installation | None, *, replacement_confirmed: bool = False
) -> TypeGuard[Installation]:
    if not install or install.state != STATE_DISCONNECTED:
        return False
    # A targeted, token-checked retry grants one reconnect, never future startup consent.
    if not install.swarm_restore:
        return replacement_confirmed and install.swarm_pending == "cleanup"
    if replacement_confirmed:
        return install.swarm_pending in {"paused", "restore_failed", "cleanup"}
    return not install.entries and install.swarm_pending in {"paused", "restore_failed"}


def _restore_clients(
    home, stopping, *, target: str = "", replacement_token: str = "",
) -> dict[str, int]:
    verified = {}
    replacement_confirmed = bool(target and replacement_token)
    for client in _clients(home):
        if stopping.is_set():
            break
        if target and client.install_id != target:
            continue
        if not _can_restore(client, replacement_confirmed=replacement_confirmed):
            continue
        try:
            locked = covered_instances(client)
            with lock_instances(home, locked, timeout=0):
                current = _load_install(home, client.install_id)
                if (
                    not _can_restore(
                        current, replacement_confirmed=replacement_confirmed,
                    )
                    or covered_instances(current) != locked
                ):
                    continue
                if _restore_grant(current) != _restore_grant(client):
                    continue
                try:
                    restored = _resume(
                        home,
                        current,
                        stopping,
                        replacement_token=replacement_token,
                    )
                    if restored:
                        verified[current.install_id] = time.time_ns()
                except Exception:
                    failed = _load_install(home, client.install_id)
                    if failed and failed.swarm_pending != "cleanup":
                        _update_record(home, failed, swarm_pending="restore_failed")
                    raise
        except Exception as exc:  # noqa: BLE001 - isolate clients, do not log secrets
            if replacement_confirmed:
                raise
            logger.warning("Swarm restore pending for %s (%s)", client.host, type(exc).__name__)
    return verified
