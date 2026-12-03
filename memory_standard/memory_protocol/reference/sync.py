from __future__ import annotations

import copy
import hashlib
import json
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .host import Grant, MemoryRecord, ReferenceHost, Tombstone, format_timestamp


class SyncError(Exception):
    pass


def _record_projection(record: MemoryRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "category": record.category,
        "content": record.content,
        "created_at": format_timestamp(record.created_at),
        "valid_from": format_timestamp(record.valid_from)
        if record.valid_from
        else None,
        "valid_until": format_timestamp(record.valid_until)
        if record.valid_until
        else None,
        "sensitivity": record.sensitivity,
        "provenance_origin": record.provenance_origin,
        "provenance_user_confirmed": record.provenance_user_confirmed,
        "source_client": record.source_client,
        "developer_id": record.developer_id,
        "derived_from": sorted(record.derived_from),
        "supersedes": sorted(record.supersedes),
        "use_constraints": sorted(record.use_constraints),
    }


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()


def _projection(host: ReferenceHost) -> dict[str, Any]:
    return {
        "records": {
            memory_id: _record_projection(record)
            for memory_id, record in sorted(host.records.items())
        },
        "tombstones": {
            memory_id: format_timestamp(tombstone.forgotten_at)
            for memory_id, tombstone in sorted(host.tombstones.items())
        },
        "supersedes_edges": sorted([list(edge) for edge in host.supersedes_edges]),
        "derived_edges": sorted([list(edge) for edge in host.derived_edges]),
        "conflict_edges": sorted([list(edge) for edge in host.conflict_edges]),
        "grants": {
            client: sorted(
                [grant.to_dict() for grant in grants],
                key=lambda item: (item["action"], item["category"], item["sensitive"]),
            )
            for client, grants in sorted(host.grants.items())
        },
        "shared_extensions": {
            developer: sorted(categories)
            for developer, categories in sorted(host.shared_extensions.items())
        },
    }


def _state_digest(host: ReferenceHost) -> str:
    return _digest(_projection(host))


def _base_changes(hosts: dict[str, ReferenceHost]) -> list[str]:
    changes: set[str] = set()
    for host in hosts.values():
        for memory_id, record in host.records.items():
            changes.add(f"record:{memory_id}:{_digest(_record_projection(record))}")
        for memory_id in host.tombstones:
            changes.add(f"tombstone:{memory_id}")
        changes.update(f"supersedes:{left}:{right}" for left, right in host.supersedes_edges)
        changes.update(f"derived:{left}:{right}" for left, right in host.derived_edges)
        changes.update(f"conflict:{left}:{right}" for left, right in host.conflict_edges)
        for client, grants in host.grants.items():
            for grant in grants:
                changes.add(
                    f"grant:{client}:{grant.action}:{grant.category}:{grant.sensitive}"
                )
        for client, action, category, sensitive in host.revoked_grants:
            changes.add(f"revoke:{client}:{action}:{category}:{sensitive}")
    return sorted(changes)


def _deletion_closure(
    initial: set[str],
    supersedes_edges: set[tuple[str, str]],
    derived_edges: set[tuple[str, str]],
) -> set[str]:
    closure = set(initial)
    changed = True
    while changed:
        changed = False
        for newer, older in supersedes_edges:
            if newer in closure or older in closure:
                for item in (newer, older):
                    if item not in closure:
                        closure.add(item)
                        changed = True
        for source, descendant in derived_edges:
            if source in closure and descendant not in closure:
                closure.add(descendant)
                changed = True
    return closure


def _merge(hosts: list[ReferenceHost]) -> dict[str, Any]:
    records: dict[str, MemoryRecord] = {}
    tombstones: dict[str, Tombstone] = {}
    supersedes_edges: set[tuple[str, str]] = set()
    derived_edges: set[tuple[str, str]] = set()
    conflict_edges: set[tuple[str, str]] = set()
    grants: dict[str, set[tuple[str, str, bool]]] = {}
    revoked: set[tuple[str, str, str, bool]] = set()
    shared: dict[str, set[str]] = {}
    collisions: list[dict[str, str]] = []
    for host in hosts:
        for memory_id, record in host.records.items():
            previous = records.get(memory_id)
            if previous is None:
                records[memory_id] = copy.deepcopy(record)
            else:
                left = _record_projection(previous)
                right = _record_projection(record)
                left.pop("use_constraints")
                right.pop("use_constraints")
            if previous is not None and left != right:
                # Same id with different content: preserve both hosts' isolation
                # by recording the collision; a real merge must quarantine it.
                collisions.append({"id": memory_id, "reason": "same-id-different-content"})
            elif previous is not None:
                previous.use_constraints = sorted(
                    set(previous.use_constraints) | set(record.use_constraints)
                )
        tombstones.update(
            {memory_id: copy.deepcopy(value) for memory_id, value in host.tombstones.items()}
        )
        supersedes_edges |= set(host.supersedes_edges)
        derived_edges |= set(host.derived_edges)
        conflict_edges |= set(host.conflict_edges)
        revoked |= set(host.revoked_grants)
        for client, values in host.grants.items():
            grants.setdefault(client, set()).update(
                (item.action, item.category, bool(item.sensitive))
                for item in values
            )
        for developer, categories in host.shared_extensions.items():
            shared.setdefault(developer, set()).update(categories)

    closure = _deletion_closure(
        set(tombstones), supersedes_edges, derived_edges
    )
    now = hosts[0].now()
    for memory_id in closure:
        if memory_id not in tombstones:
            tombstones[memory_id] = Tombstone(memory_id, now)
    for memory_id in closure:
        records.pop(memory_id, None)

    grants_after_revoke: dict[str, list[Grant]] = {}
    for client in sorted(set(grants) | {client for client, *_ in revoked}):
        values = [
            grant
            for grant in sorted(
                grants.get(client, set()),
                key=lambda item: (item[0], item[1], item[2]),
            )
            if (client, grant[0], grant[1], grant[2]) not in revoked
        ]
        grants_after_revoke[client] = values
    shared_after = {
        developer: sorted(categories)
        for developer, categories in sorted(shared.items())
    }
    for host in hosts:
        host.records.clear()
        host.records.update({key: copy.deepcopy(value) for key, value in records.items()})
        host.tombstones.clear()
        host.tombstones.update(
            {key: copy.deepcopy(value) for key, value in tombstones.items()}
        )
        host.supersedes_edges = set(supersedes_edges)
        host.derived_edges = set(derived_edges)
        host.conflict_edges = set(conflict_edges)
        host.grants = {
            client: [Grant(action, category, sensitive) for action, category, sensitive in values]
            for client, values in grants_after_revoke.items()
        }
        host.revoked_grants = set(revoked)
        host.shared_extensions = {
            developer: list(categories)
            for developer, categories in shared_after.items()
        }
    # Run conflict detection over the merged candidate set, not only edges that
    # happened to exist locally before the sync round.
    first = hosts[0]
    detected = set(conflict_edges)
    first.records = {key: copy.deepcopy(value) for key, value in records.items()}
    for record in first.records.values():
        for other in first._find_conflicts(record):
            if other.id != record.id:
                detected.add(tuple(sorted((record.id, other.id))))
    for host in hosts:
        host.conflict_edges = set(detected)
    return {
        "collisions": collisions,
        "record_count": len(records),
        "tombstone_count": len(tombstones),
    }


def verify_sync_completion(
    hosts: dict[str, ReferenceHost], record: dict[str, Any]
) -> dict[str, Any]:
    """Audit a claimed sync completion against each participant's state."""
    errors: list[str] = []
    raw_participants = record.get("participants", [])
    participants = list(raw_participants) if isinstance(raw_participants, list) else []
    if not participants:
        errors.append("participant set is empty")
    if len(participants) != len(set(participants)):
        errors.append("duplicate participant")
    if set(participants) != set(hosts):
        errors.append("host set does not match participant set")
    raw_receipts = record.get("receipts", [])
    receipt_items = raw_receipts if isinstance(raw_receipts, list) else []
    receipts: dict[str, dict[str, Any]] = {}
    for item in receipt_items:
        device = item.get("device") if isinstance(item, dict) else None
        if device in receipts:
            errors.append(f"duplicate receipt: {device}")
        receipts[device] = item
    shared_digest = record.get("applied_digest")
    if not isinstance(shared_digest, str) or not shared_digest:
        errors.append("missing shared applied digest")
    for device in participants:
        if device not in hosts:
            errors.append(f"missing participant host: {device}")
            continue
        receipt = receipts.get(device)
        if receipt is None:
            errors.append(f"missing receipt: {device}")
            continue
        host_digest = _state_digest(hosts[device])
        if receipt.get("applied_digest") != host_digest:
            errors.append(f"receipt digest mismatch: {device}")
        if host_digest != shared_digest:
            errors.append(f"host state differs from shared digest: {device}")
        if receipt.get("applied_digest") != shared_digest:
            errors.append(f"receipt differs from shared digest: {device}")
    unexpected_receipts = sorted(
        str(device) for device in receipts if device not in participants
    )
    if unexpected_receipts:
        errors.append(f"receipt for non-participant: {unexpected_receipts}")
    if not record.get("completed"):
        errors.append("round not marked completed")
    if record.get("collisions"):
        errors.append("unresolved collisions present")
    selected = [hosts[device] for device in participants if device in hosts]
    if selected:
        tombstones = set().union(*(host.tombstones for host in selected))
        supersedes = set().union(*(host.supersedes_edges for host in selected))
        derived = set().union(*(host.derived_edges for host in selected))
        closure = _deletion_closure(tombstones, supersedes, derived)
        for device in participants:
            if device not in hosts:
                continue
            missing = closure - set(hosts[device].tombstones)
            if missing:
                errors.append(
                    f"missing cascade tombstones on {device}: {sorted(missing)}"
                )
            leaked = [
                memory_id
                for memory_id in closure
                if memory_id in hosts[device].records
            ]
            if leaked:
                errors.append(
                    f"tombstoned records still visible on {device}: {sorted(leaked)}"
                )
    return {"ok": not errors, "errors": errors}


@dataclass
class ReplicaGroup:
    hosts: dict[str, ReferenceHost]
    offline_devices: set[str]
    history: list[dict[str, Any]]

    def __init__(self, hosts: dict[str, ReferenceHost]) -> None:
        if len(hosts) < 2:
            raise ValueError("同步组至少需要两台 Host")
        accounts = {host.account_id for host in hosts.values()}
        if len(accounts) != 1:
            raise ValueError("同步组必须属于同一账号")
        self.hosts = dict(hosts)
        self.offline_devices = set()
        self.history = []

    def offline(self, device: str) -> dict[str, Any]:
        self._require_device(device)
        self.offline_devices.add(device)
        return {"device": device, "online": False}

    def online(self, device: str) -> dict[str, Any]:
        self._require_device(device)
        self.offline_devices.discard(device)
        return {"device": device, "online": True}

    def _require_device(self, device: str) -> None:
        if device not in self.hosts:
            raise SyncError(f"未知设备: {device}")

    def sync(
        self,
        devices: list[str] | None = None,
        *,
        deadline_seconds: float | None = None,
    ) -> dict[str, Any]:
        participants = list(devices or self.hosts)
        if not participants or any(item not in self.hosts for item in participants):
            raise SyncError("同步参与设备无效")
        if any(item in self.offline_devices for item in participants):
            raise SyncError("参与设备必须在线")
        selected = {item: self.hosts[item] for item in participants}
        base_changes = _base_changes(selected)
        started_monotonic = time.monotonic()
        started_at = datetime.now(UTC)
        merged = _merge(list(selected.values()))
        applied_digest = _state_digest(selected[participants[0]])
        receipts = [
            {
                "device": device,
                "applied_digest": _state_digest(host),
                "completed_monotonic_ms": round(
                    (time.monotonic() - started_monotonic) * 1000, 3
                ),
            }
            for device, host in selected.items()
        ]
        ended_monotonic = time.monotonic()
        ended_at = datetime.now(UTC)
        elapsed = ended_monotonic - started_monotonic
        timed_out = deadline_seconds is not None and elapsed > deadline_seconds
        receipts_agree = all(
            receipt["applied_digest"] == applied_digest for receipt in receipts
        )
        completed = (
            not timed_out
            and not merged["collisions"]
            and receipts_agree
        )
        record = {
            "protocol_version": "2026-12-25",
            "round_id": f"round-{uuid.uuid4().hex[:12]}",
            "participants": participants,
            "base_changes": base_changes,
            "receipts": receipts,
            "started_at": started_at.isoformat().replace("+00:00", "Z"),
            "ended_at": ended_at.isoformat().replace("+00:00", "Z"),
            "monotonic_clock": {
                "source": "time.monotonic",
                "start_ms": round(started_monotonic * 1000, 3),
            },
            "completed": completed,
            "conditions": (
                "all declared participants online; in-process merge only; "
                "transport authentication and external writers are not asserted"
            ),
            "collisions": merged["collisions"],
            "applied_digest": applied_digest,
            "elapsed_ms": round(elapsed * 1000, 3),
        }
        if timed_out:
            record["interruption"] = {
                "reason": "monotonic deadline exceeded",
                "deadline_seconds": deadline_seconds,
            }
        self.history.append(record)
        return record


__all__ = [
    "ReplicaGroup",
    "SyncError",
    "_state_digest",
    "verify_sync_completion",
]
