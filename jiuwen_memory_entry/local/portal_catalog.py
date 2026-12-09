# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Project registered hosts, discovery and installations into Portal client cards."""

from __future__ import annotations

import hashlib
import json
import time
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from jiuwen_memory_entry.local.home import MemoryHome, _write_private
from jiuwen_memory_entry.local.hosts.registry import HOSTS
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    STATE_DISCONNECTED,
    STATE_INSTALLING,
    Installation,
    InstanceRef,
    covered_instances,
    install_instance_ref,
)
from jiuwen_memory_entry.local.mcp_check import CHECK_ERRORS, VERIFIED
from jiuwen_memory_entry.local.scan import (
    INSTANCE_FIELDS,
    ScanGrant,
    ScanReport,
    instance_key,
    scan_grant_lock,
)

_INSTALL_ERRORS = {
    *CHECK_ERRORS,
    "project_space_denied",
    "host_config_conflict",
    "skill_config_conflict",
    "connect_failed",
}
_SNAPSHOT = "agent-discovery.json"


def scan_snapshot(report: ScanReport) -> dict:
    """Build a snapshot containing the instances a scan found."""
    return {
        "at": time.time_ns(),
        "instances": [
            {"host": result.host, "instance": result.instance}
            for result in report.results
            if result.state == "found"
        ],
    }


def save_snapshot(home: MemoryHome, snapshot: dict) -> None:
    """Publish a scan result unless a newer snapshot has already been saved."""
    home.run_dir.mkdir(parents=True, exist_ok=True)
    with scan_grant_lock(home):
        if snapshot["at"] >= read_snapshot(home).get("at", 0):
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


def client_cards(
    snapshot: dict, installs: list[Installation], grant: ScanGrant | None = None
) -> list[dict]:
    """Combine discovery data and installations into the Portal client list."""
    grant = grant or ScanGrant()
    groups: dict[tuple[str, str], list[dict]] = {}
    for host, spec in HOSTS.items():
        if spec.probe:
            for variant in spec.variants:
                groups[(host, variant)] = []
    scannable = {host for host, _variant_name in groups}
    disconnected = []
    installed = []
    failed = []
    for installation in installs:
        if installation.state == STATE_DISCONNECTED:
            disconnected.extend(covered_instances(installation))
        elif installation.state == STATE_CONNECTED:
            for ref in covered_instances(installation):
                if ref.config_root:
                    installed.append((installation, ref))
        elif installation.state == STATE_INSTALLING and installation.mcp_check in _INSTALL_ERRORS:
            failed.append(installation)
    placed: set[tuple[str, InstanceRef]] = set()

    def card(host, variant, *, found=False, status=None, target=None, hooks=None, label=""):
        return dict(
            host=host,
            variant=variant,
            status=status or ("missing" if snapshot else "unscanned"),
            found=found,
            target=target,
            hooks=HOSTS[host].default_hooks if hooks is None else hooks,
            label=label,
        )

    def installed_card(install, variant, found):
        ref = install_instance_ref(install)
        result = card(
            install.host,
            variant,
            found=found,
            status="connected" if install.mcp_check == VERIFIED else "unverified",
            target=install.install_id,
            hooks=install.hooks,
            label=Path(ref.project_root or ref.config_root).name,
        )
        result["verify_target"] = install.install_id
        if install.mcp_check in _INSTALL_ERRORS:
            result.update(status="failed", issue=install.mcp_check)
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
        ref = InstanceRef(host, **instance)
        matches = [(i, known) for i, known in installed if known.matches(ref)]
        if matches:
            for install, known in matches:
                rows.append(installed_card(install, variant, True))
                placed.add((install.install_id, known))
        else:
            was_removed = key in grant.dismissed or (
                key not in grant.included and any(other.matches(ref) for other in disconnected)
            )
            item = card(
                host,
                variant,
                found=True,
                status="disconnected" if was_removed else "available",
                target=probe_target(host, instance),
                label=Path(ref.config_root).name,
            )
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
                installed_card(install, variant, False)
            )
    clients = []
    for (host, variant), rows in groups.items():
        if len(rows) == 1:
            rows[0].pop("label")
        clients.extend(rows or [card(host, variant)])
    linked = Counter(install.install_id for install, _ in installed)
    shared_imports = set()
    for client in clients:
        if linked[client["target"]] > 1:
            # Revoking a shared legacy token would disconnect all of its profiles.
            install_id = client["target"]
            if client["host"] == "dsh" and install_id not in shared_imports:
                client["import_target"] = install_id
                shared_imports.add(install_id)
            client["target"] = None
    return clients
