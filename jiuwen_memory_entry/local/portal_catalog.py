# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Project registered hosts, discovery and installations into Portal client cards."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from jiuwen_memory_entry.local.home import MemoryHome, _write_private
from jiuwen_memory_entry.local.hosts.registry import HOSTS, _scan_workbuddy_projects
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    STATE_DISCONNECTED,
    STATE_INSTALLING,
    Installation,
    InstanceRef,
    canonical_instance,
    covered_instances,
    dsh_profile_ownership,
    install_instance_ref,
)
from jiuwen_memory_entry.local.mcp_check import CHECK_ERRORS, VERIFIED
from jiuwen_memory_entry.local.scan import (
    INSTANCE_FIELDS,
    ProbeResult,
    ScanGrant,
    ScanReport,
    instance_key,
    scan_grant_lock,
)

_INSTALL_ERRORS = {
    *CHECK_ERRORS,
    "project_space_denied",
    "host_config_conflict",
    "legacy_host_config",
    "skill_config_conflict",
    "launcher_unavailable",
    "connect_failed",
}
_SNAPSHOT = "agent-discovery.json"


def scan_snapshot(report: ScanReport) -> dict:
    """Keep connectable instances and recognizable installations that are not ready yet."""
    instances = []
    for result in report.results:
        if result.state != "found" and not (
            result.state == "suspected" and result.evidence and result.blocker
        ):
            continue
        instances.append({
            "host": result.host,
            "instance": result.instance,
            "importable": (
                result.state == "found"
                and bool(result.importable and result.memory_roots)
            ),
            "state": result.state,
            "blocker": result.blocker,
            "auto_connect_eligible": result.auto_connect_eligible,
        })
    return {
        "at": report.started[0],
        "start_tick_ns": report.started[1],
        "instances": instances,
    }


def snapshot_order(snapshot: dict) -> tuple[int, int]:
    """Order scans by probe start, including legacy snapshots with only wall time."""
    tick = snapshot.get("start_tick_ns", 0)
    return snapshot.get("at", 0), tick if type(tick) is int else 0


def save_snapshot(home: MemoryHome, snapshot: dict, *, refresh_only: bool = False) -> None:
    """Publish in timestamp order. A manual rescan may only refresh a valid snapshot."""
    if refresh_only:
        # A one-off scan must not create a service home or a grant lock.
        if not (home.run_dir / _SNAPSHOT).is_file():
            return
    else:
        home.run_dir.mkdir(parents=True, exist_ok=True)
    with scan_grant_lock(home):
        previous = read_snapshot(home)
        if refresh_only and not previous:
            return
        if snapshot_order(snapshot) > snapshot_order(previous):
            _write_private(home.run_dir / _SNAPSHOT, json.dumps(snapshot))


def read_snapshot(home: MemoryHome) -> dict:
    """Read the latest persisted discovery snapshot."""
    try:
        value = json.loads((home.run_dir / _SNAPSHOT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    timestamp = value.get("at")
    if not isinstance(timestamp, int) or isinstance(timestamp, bool):
        return {}
    return value if isinstance(value.get("instances"), list) else {}


def probe_target(host: str, instance: dict) -> str:
    """Return the opaque identifier for a discovered host instance."""
    return hashlib.sha256(instance_key(host, instance).encode()).hexdigest()


def _variant(host: str, instance: dict) -> str:
    if host == "workbuddy":
        return instance.get("edition") or ""
    if host in {"hermes", "dsh"}:
        return instance.get("profile") or "default"
    return ""


def _source_instance(ref: InstanceRef) -> dict:
    if ref.kind == "dsh":
        return {"config_root": canonical_instance("dsh", asdict(ref)).config_root}
    if ref.kind == "hermes":
        return {"config_root": ref.config_root, "profile": ref.profile or "default"}
    if ref.kind == "workbuddy":
        return {
            "config_root": ref.config_root,
            "edition": ref.edition,
            "scope": "user",
            "project_root": "",
        }
    return asdict(ref)


def import_target(ref: InstanceRef) -> str:
    """Identify a history source independently of any connection record."""
    return probe_target(ref.kind, _source_instance(ref))


def _matches_import_source(result: ProbeResult, key: str) -> bool:
    return (
        _importable_result(result.state, result.memory_roots, result.importable)
        and import_target(InstanceRef(result.host, **result.instance)) == key
    )


def _importable_result(state: str, memory_roots: tuple[str, ...], importable: object) -> bool:
    return state == "found" and bool(memory_roots) and bool(importable)


class SourceProbeError(RuntimeError):
    """A source probe failure with a log-safe reason, without paths or worker output."""


@dataclass(frozen=True)
class ImportSource:
    """A source resolved by the host probe, with its ledger key."""

    install_id: str
    host: str
    roots: tuple[str, ...]
    types: tuple[str, ...]
    workbuddy_projects: tuple[str, ...] = ()
    incomplete: bool = False


def import_sources(
    key: str, report: ScanReport, *, max_entries: int = ScanGrant.max_entries,
) -> ImportSource | None:
    """Resolve a browser source key against a fresh, bounded host scan."""
    matches = [result for result in report.results if _matches_import_source(result, key)]
    if len(matches) != 1:
        return None
    match = matches[0]
    projects = ()
    incomplete = report.incomplete
    if match.host == "workbuddy" and match.instance.get("edition") == "community":
        projects, missed_projects = _scan_workbuddy_projects(
            Path(match.memory_roots[0]), max_entries,
        )
        incomplete = incomplete or missed_projects
    roots = match.memory_roots
    if match.host == "dsh":
        roots = tuple(
            canonical_instance("dsh", {"config_root": item}).config_root for item in roots
        )
    return ImportSource(key, match.host, roots, match.importable, projects, incomplete)


def client_cards(
    snapshot: dict, installs: list[Installation], grant: ScanGrant | None = None, *,
    scan_current: bool = True, local_home: MemoryHome | None = None,
    mcp_matches: Callable[[Installation, InstanceRef], bool] | None = None,
    restored: dict[str, int] | None = None,
    current_snapshot: dict | None = None,
) -> list[dict]:
    """Combine discovery data and installations into the Portal client list."""
    grant = grant or ScanGrant()
    target_snapshot = (
        current_snapshot
        if current_snapshot is not None
        else snapshot if scan_current else {}
    )
    current_targets: dict[InstanceRef, str] = {}
    for item in target_snapshot.get("instances", []):
        if not isinstance(item, dict) or item.get("host") not in HOSTS:
            continue
        host = item["host"]
        raw = item.get("instance")
        if not isinstance(raw, dict) or item.get("state", "found") == "found":
            continue
        normalized = {name: raw.get(name, "") for name in INSTANCE_FIELDS}
        if not normalized["config_root"] or not all(
            isinstance(value, str) for value in normalized.values()
        ):
            continue
        ref = canonical_instance(host, normalized)
        current_targets[ref] = probe_target(host, normalized)

    def current_launcher_target(ref: InstanceRef) -> str:
        return current_targets.get(ref, "")

    groups: dict[tuple[str, str], list[dict]] = {}
    for host, spec in HOSTS.items():
        if spec.probe:
            for variant in spec.variants:
                groups[(host, variant)] = []
    scannable = {host for host, _variant_name in groups}
    importable_keys: Counter[str] = Counter()
    for result in snapshot.get("instances", []):
        matcher = result if isinstance(result, dict) else {}
        host = matcher.get("host")
        raw = matcher.get("instance")
        if host not in scannable or not isinstance(raw, dict):
            continue
        instance = {name: raw.get(name, "") for name in INSTANCE_FIELDS}
        if not instance["config_root"] or not all(
            isinstance(value, str) for value in instance.values()
        ):
            continue
        key = import_target(
            canonical_instance(host, instance) if host == "dsh" else InstanceRef(host, **instance)
        )
        if matcher.get("importable") is True and matcher.get("state", "found") == "found":
            importable_keys[key] += 1
    disconnected = []
    pending_cleanup = set()
    installed = []
    failed = []
    for installation in installs:
        if installation.swarm_pending == "cleanup":
            installed.extend((installation, ref) for ref in covered_instances(installation))
        elif installation.state == STATE_DISCONNECTED:
            disconnected.extend(
                (ref, installation.swarm_pending) for ref in covered_instances(installation)
            )
            if any(e.get("cleanup_status") == "incomplete" for e in installation.entries):
                pending_cleanup.add(installation.install_id)
        elif installation.state == STATE_CONNECTED:
            for ref in covered_instances(installation):
                if ref.config_root:
                    installed.append((installation, ref))
        elif installation.state == STATE_INSTALLING and installation.mcp_check in _INSTALL_ERRORS:
            failed.append(installation)
    placed: set[tuple[str, InstanceRef]] = set()

    def card(
        host, variant, *, found=False, status=None, target=None, hooks=None, label="",
        instance_target=None,
    ):
        item = dict(
            host=host,
            variant=variant,
            status=status or ("missing" if snapshot else "unscanned"),
            found=found,
            target=target,
            hooks=HOSTS[host].default_hooks if hooks is None else hooks,
            launcher_supported=bool(HOSTS[host].launcher_names),
            label=label,
        )
        if instance_target:
            item["instance_target"] = instance_target
        return item

    def installed_card(
        install,
        variant,
        found,
        ref: InstanceRef | None = None,
        *,
        instance_target: str = "",
    ):
        ref = ref or install_instance_ref(install)
        if install.swarm_pending == "cleanup":
            # Keep the instance reserved, with no live credential or reconnect action.
            result = card(
                install.host, variant, found=found, status="cleanup",
                label=Path(ref.project_root or ref.config_root).name,
            )
            result["import_target"] = import_target(ref)
            return result
        # A later background scan can confirm the same instance or report it missing.
        restored_at = (restored or {}).get(install.install_id, 0) if install.worker_scoped else 0
        verified_here = restored_at > 0 and (found or restored_at > snapshot.get("at", 0))
        result = card(
            install.host,
            variant,
            found=found or verified_here,
            # A successful handshake is historical evidence. After a completed
            # scan, an install record absent from discovery must not be presented
            # as a currently connected host (for example, an uninstalled DSH
            # whose profile directory remains on disk). A persisted snapshot from
            # a previous process is historical too; require a scan in this process.
            status=(
                "unverified"
                if not verified_here and (not scan_current or (snapshot and not found))
                else "connected" if install.mcp_check == VERIFIED else "unverified"
            ),
            target=install.install_id,
            hooks=install.hooks,
            label=Path(ref.project_root or ref.config_root).name,
        )
        result["verify_target"] = install.install_id
        detected_here = verified_here or (found and scan_current)
        if detected_here and len(covered_instances(install)) == 1:
            target = probe_target(install.host, asdict(ref))
            result["connect_target"] = target
            if result["status"] == "connected" and mcp_matches and not mcp_matches(install, ref):
                result.update(status="not_connected", target=target)
                del result["verify_target"]
        result["import_target"] = import_target(ref)
        if install.mcp_check in _INSTALL_ERRORS:
            result.update(status="failed", issue=install.mcp_check)
        if instance_target and result["status"] in {"unverified", "failed"}:
            result["instance_target"] = instance_target
        if install.host == "codex" and install.hooks:
            result["capture"] = install.capture
        return result

    seen: set[str] = set()
    for result in snapshot.get("instances", []):
        match result:
            case {"host": str(host), "instance": dict(raw)} if host in scannable:
                instance = {name: raw.get(name, "") for name in INSTANCE_FIELDS}
            case _:
                continue
        if not instance["config_root"] or not all(isinstance(v, str) for v in instance.values()):
            continue
        key = instance_key(host, instance)
        if key in seen:
            continue
        seen.add(key)
        variant = _variant(host, instance)
        if host == "dsh" and variant not in HOSTS[host].variants:
            continue
        rows = groups.setdefault((host, variant), [])
        ref = canonical_instance(host, instance) if host == "dsh" else InstanceRef(host, **instance)
        ready = result.get("state", "found") == "found"
        blocker = result.get("blocker", "")
        blocker = blocker if isinstance(blocker, str) and blocker else "client_not_installed"
        matches = [(i, known) for i, known in installed if known.matches(ref)]
        if matches:
            for install, known in matches:
                rows.append(installed_card(
                    install,
                    variant,
                    ready,
                    ref=known,
                    instance_target=current_launcher_target(known),
                ))
                placed.add((install.install_id, known))
        elif not ready:
            item = card(
                host, variant, found=False, status="not_ready", target=None,
                label=Path(ref.config_root).name,
                instance_target=current_launcher_target(ref),
            )
            item.update(import_target=import_target(ref), issue=blocker)
            rows.append(item)
        else:
            # An earlier scan grant cannot reconnect a client suspended by Swarm.
            was_removed = key in grant.dismissed or any(
                other.matches(ref) and (pending or key not in grant.included)
                for other, pending in disconnected
            )
            item = card(
                host,
                variant,
                found=True,
                status="disconnected" if was_removed else "available",
                target=probe_target(host, instance),
                label=Path(ref.config_root).name,
            )
            item["import_target"] = import_target(ref)
            failure = max(
                (i for i in failed if any(r.matches(ref) for r in covered_instances(i))),
                key=lambda i: i.created_at,
                default=None,
            )
            if failure and not was_removed:
                item.update(status="failed", issue=failure.mcp_check)
            rows.append(item)
    for install, ref in installed:
        if install.host in scannable and (install.install_id, ref) not in placed:
            variant = _variant(install.host, asdict(ref))
            if install.host == "dsh" and variant not in HOSTS[install.host].variants:
                continue
            groups.setdefault((install.host, variant), []).append(
                installed_card(install, variant, False, ref=ref)
            )
    # DSH owns configuration per concrete profile. Collapse all evidence for the
    # same normalized instance before exposing actions to the browser.
    dsh_refs: dict[tuple[str, str], InstanceRef] = {}
    for item in snapshot.get("instances", []):
        if not isinstance(item, dict) or item.get("host") != "dsh":
            continue
        raw = item.get("instance")
        if not isinstance(raw, dict):
            continue
        ref = canonical_instance("dsh", raw)
        if ref.config_root and ref.profile in HOSTS["dsh"].variants:
            dsh_refs[(ref.config_root, ref.profile)] = ref
    for install in installs:
        if install.host == "dsh":
            for ref in covered_instances(install):
                if ref.config_root and ref.profile in HOSTS["dsh"].variants:
                    normalized = canonical_instance("dsh", asdict(ref))
                    dsh_refs[(normalized.config_root, normalized.profile)] = normalized
    dsh_cards: dict[str, list[dict]] = {}
    for (root, variant), ref in dsh_refs.items():
        status = dsh_profile_ownership(installs, ref)
        found = False
        matched_probe = False
        blocker = "client_not_installed"
        for item in snapshot.get("instances", []):
            if not isinstance(item, dict) or item.get("host") != "dsh":
                continue
            raw_instance = item.get("instance")
            if not isinstance(raw_instance, dict):
                continue
            if canonical_instance("dsh", raw_instance).matches(ref):
                matched_probe = True
                found = item.get("state", "found") == "found"
                value = item.get("blocker")
                if isinstance(value, str) and value:
                    blocker = value
                if found:
                    break
        if status.state == "cleanup":
            item = card("dsh", variant, found=found, status="cleanup", label=Path(root).name)
        elif status.state == "conflict":
            item = card(
                "dsh", variant, found=found, status="failed",
                target=None, label=Path(root).name,
            )
            item.update(
                conflict=True, issue="host_config_conflict",
                install_ids=list(status.install_ids),
            )
            if local_home and status.install_id in pending_cleanup:
                from jiuwen_memory_entry.local.cli import disconnect_command

                item["cleanup_command"] = disconnect_command(local_home, status.install_id)
        elif status.state == "connected":
            current = next(inst for inst in installs if inst.install_id == status.install_id)
            item = installed_card(
                current,
                variant,
                found,
                instance_target=current_launcher_target(ref),
            )
            item["label"] = Path(root).name
        elif status.state == "installing":
            current = next(inst for inst in installs if inst.install_id == status.install_id)
            unavailable = bool(snapshot) and not found
            item = card(
                "dsh", variant, found=found,
                status="not_ready" if unavailable else "failed",
                target=None if unavailable else probe_target("dsh", asdict(ref)),
                label=Path(root).name,
                instance_target=current_launcher_target(ref),
            )
            item["issue"] = (
                blocker
                if unavailable else current.mcp_check or "connect_failed"
            )
            item["install_id"] = current.install_id
        else:
            if snapshot and not found:
                item = card(
                    "dsh", variant, found=False, status="not_ready",
                    target=None, label=Path(root).name,
                    instance_target=current_launcher_target(ref),
                )
                item["issue"] = blocker if matched_probe else "client_not_installed"
            else:
                item = card(
                    "dsh", variant, found=found,
                    status="disconnected" if status.state == "disconnected" else "available",
                    target=probe_target("dsh", asdict(ref)), label=Path(root).name,
                )
        pending_disconnect = (
            local_home is not None
            and status.state == "disconnected"
            and status.install_id in pending_cleanup
        )
        if pending_disconnect:
            disconnected_records = []
            for install in installs:
                if install.state != STATE_DISCONNECTED:
                    continue
                if covered_instances(install) == (ref,):
                    disconnected_records.append(install)
            if len(disconnected_records) == 1:
                from jiuwen_memory_entry.local.cli import disconnect_command

                item["cleanup_command"] = disconnect_command(local_home, status.install_id)
        source = import_target(ref)
        if not item.get("conflict") or importable_keys[source] == 1:
            item["import_target"] = source
        dsh_cards.setdefault(variant, []).append(item)
    clients = []
    for (host, variant), rows in groups.items():
        if host == "dsh":
            dsh_rows = dsh_cards.get(variant, [])
            if len(dsh_rows) == 1:
                dsh_rows[0].pop("label", None)
            clients.extend(dsh_rows or rows or [card(host, variant)])
            continue
        if len(rows) == 1:
            rows[0].pop("label")
        clients.extend(rows or [card(host, variant)])
    linked = Counter(install.install_id for install, _ in installed)
    for client in clients:
        target = client["target"]
        if target and linked[target] > 1:
            # Revoking a shared legacy token would disconnect all of its profiles.
            client["target"] = None
        client["history_importable"] = importable_keys[client.get("import_target")] == 1
    return clients
