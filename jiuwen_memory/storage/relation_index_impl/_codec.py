# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""统一索引记录与 JSON 之间的编解码辅助。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from jiuwen_memory.common.type_def.unified_index import (
    EdgeDirection,
    EdgeKind,
    EdgeOrigin,
    EdgeRecord,
    EdgeRef,
    NodeRecord,
    NodeRef,
    RecordStatus,
    ValidationError,
    VectorEntry,
)


def _dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError as exc:
        raise ValidationError(f"invalid datetime: {value!r}") from exc
    if parsed.tzinfo is None:
        raise ValidationError("datetime must be timezone-aware")
    return parsed


def node_record_from_dict(payload: dict[str, Any]) -> NodeRecord:
    return NodeRecord(
        ref=NodeRef.from_dict(payload["ref"]),
        revision=int(payload.get("revision", 1)),
        sources=tuple(NodeRef.from_dict(item) for item in payload.get("sources", ())),
        source_versions=tuple(
            (NodeRef.from_dict(item["ref"]), int(item["revision"]))
            for item in payload.get("source_versions", ())
        ),
        valid_from=_dt(payload.get("valid_from")),
        valid_to=_dt(payload.get("valid_to")),
        status=RecordStatus(payload.get("status", RecordStatus.ACTIVE.value)),
        canonical_id=str(payload.get("canonical_id", "")),
        tags=tuple(payload.get("tags", ())),
        text=str(payload.get("text", "")),
        properties=dict(payload.get("properties", {})),
    )


def edge_record_from_dict(payload: dict[str, Any]) -> EdgeRecord:
    return EdgeRecord(
        ref=EdgeRef.from_dict(payload["ref"]),
        src=NodeRef.from_dict(payload["src"]),
        dst=NodeRef.from_dict(payload["dst"]),
        kind=EdgeKind(payload["kind"]),
        direction=EdgeDirection(payload.get("direction", EdgeDirection.FORWARD.value)),
        origin=EdgeOrigin(payload.get("origin", EdgeOrigin.AUTHORITATIVE.value)),
        evidence=tuple(NodeRef.from_dict(item) for item in payload.get("evidence", ())),
        revision=int(payload.get("revision", 1)),
        status=RecordStatus(payload.get("status", RecordStatus.ACTIVE.value)),
        valid_from=_dt(payload.get("valid_from")),
        valid_to=_dt(payload.get("valid_to")),
        weight=float(payload.get("weight", 1.0)),
        confidence=float(payload.get("confidence", 1.0)),
        properties=dict(payload.get("properties", {})),
    )


def vector_from_dict(payload: dict[str, Any]) -> VectorEntry:
    target_type = payload.get("target_type", "node")
    target_payload = payload.get("target", payload.get("node"))
    if target_payload is None:
        raise ValidationError("vector entry missing target")
    if target_type == "edge":
        target = EdgeRef.from_dict(target_payload)
    else:
        target = NodeRef.from_dict(target_payload)
    return VectorEntry(
        target=target,
        text=str(payload.get("text", "")),
        vector=tuple(float(item) for item in payload.get("vector", ())),
        model=str(payload.get("model", "")),
        slice_version=str(payload.get("slice_version", "")),
    )


def vector_to_dict(entry: VectorEntry) -> dict[str, Any]:
    target_payload = (
        entry.target.to_dict()
        if isinstance(entry.target, (NodeRef, EdgeRef))
        else entry.node.to_dict()
    )
    return {
        "target": target_payload,
        "target_type": "edge" if isinstance(entry.target, EdgeRef) else "node",
        "text": entry.text,
        "vector": list(entry.vector),
        "model": entry.model,
        "slice_version": entry.slice_version,
    }


__all__ = [
    "edge_record_from_dict",
    "node_record_from_dict",
    "vector_from_dict",
    "vector_to_dict",
]
