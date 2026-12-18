"""Shared builders for unified memory index tests."""

from __future__ import annotations

from datetime import UTC, datetime

from jiuwen_memory.common.type_def import (
    EdgeDirection,
    EdgeKind,
    EdgeOrigin,
    EdgeRecord,
    EdgeRef,
    IndexDelta,
    NodeKind,
    NodeRecord,
    NodeRef,
    RecordStatus,
    Scope,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def scope(session: str = "a", *, org: str = "o", space: str = "p", user: str = "u",
          agent: str = "bot") -> Scope:
    return Scope(org=org, space=space, user=user, agent=agent, session=session)


def ref(scope_obj: Scope, unit_id: str, kind: NodeKind = NodeKind.MEMORY) -> NodeRef:
    return NodeRef(scope_obj, kind, unit_id)


def node(
    scope_obj: Scope,
    unit_id: str,
    *,
    kind: NodeKind = NodeKind.MEMORY,
    revision: int = 1,
    status: RecordStatus = RecordStatus.ACTIVE,
    text: str = "",
    tags: tuple[str, ...] = (),
    properties: dict | None = None,
):
    return NodeRecord(
        ref=ref(scope_obj, unit_id, kind),
        revision=revision,
        status=status,
        text=text,
        tags=tags,
        properties=dict(properties or {}),
    )


def edge(
    scope_obj: Scope,
    edge_id: str,
    src: NodeRef,
    dst: NodeRef,
    *,
    kind: EdgeKind = EdgeKind.MENTIONS,
    revision: int = 1,
    status: RecordStatus = RecordStatus.ACTIVE,
    direction: EdgeDirection = EdgeDirection.FORWARD,
    origin: EdgeOrigin = EdgeOrigin.AUTHORITATIVE,
    evidence: tuple[NodeRef, ...] = (),
    weight: float = 1.0,
    confidence: float = 1.0,
    properties: dict | None = None,
):
    return EdgeRecord(
        ref=EdgeRef(scope_obj, "test", edge_id),
        src=src,
        dst=dst,
        kind=kind,
        revision=revision,
        status=status,
        direction=direction,
        origin=origin,
        evidence=evidence,
        weight=weight,
        confidence=confidence,
        properties=dict(properties or {}),
    )


def delta(nodes=(), edges=(), *, vectors=(), source_map=(), removed_nodes=(),
          removed_edges=(), high_watermark=0):
    return IndexDelta(
        nodes=tuple(nodes),
        edges=tuple(edges),
        vectors=tuple(vectors),
        source_map=tuple(source_map),
        removed_nodes=tuple(removed_nodes),
        removed_edges=tuple(removed_edges),
        high_watermark=high_watermark,
    )


__all__ = ["T0", "delta", "edge", "node", "ref", "scope"]
