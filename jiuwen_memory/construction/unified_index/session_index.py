# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Session tree and cross-session pair maintenance (incremental T20/T21).

Session summaries and turns are index-only nodes with independent types. They never
create or modify user-visible MemoryUnits; candidates map back to their source turns.
Only the changed logical session and session pairs touching it are rebuilt.
"""

from __future__ import annotations

import hashlib
from typing import Any

from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.type_def import (
    ApplyStatus,
    ChangeOperation,
    EdgeDirection,
    EdgeKind,
    EdgeOrigin,
    EdgeRecord,
    EdgeRef,
    IndexDelta,
    NodeKind,
    NodeRecord,
    NodeRef,
    QueryContext,
    RecordStatus,
    Scope,
    SessionTurnKey,
    SourceChange,
)

from .planner import UnifiedIndexPlanner

logger = get_logger(__name__)

_SESSION_EDGE_PRODUCER = "session_tree"
_PAIR_PRODUCER = "session_pair"


def _hash(*parts: object) -> str:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(str(part).encode())
        digest.update(b"\x1f")
    return digest.hexdigest()[:24]


def _principal(scope: Scope) -> Scope:
    return Scope(org=scope.org, space=scope.space, user=scope.user, agent=scope.agent, session="")


def _turn_order(props: dict[str, Any]) -> str:
    return str(props.get("t_message") or props.get("t_ingest") or props.get("event_time") or "")


class SessionIndexMaintainer:
    def __init__(self, index: Any, planner: UnifiedIndexPlanner, config: Any) -> None:
        self._index = index
        self._planner = planner
        self._config = config

    # -- public --------------------------------------------------------------
    def refresh_from_change(
        self, change: SourceChange, existing_before: NodeRecord | None = None
    ) -> None:
        unit = change.payload
        if unit is not None:
            logical_session = str(
                unit.system_metadata.get("logical_session")
                or unit.scope.session
                or "default"
            )
            scope = unit.scope
            operation = change.operation
        elif existing_before is not None:
            props = existing_before.properties
            logical_session = str(props.get("logical_session") or "")
            scope = existing_before.ref.scope
            operation = change.operation
        else:
            return
        if not logical_session:
            return
        self.refresh(scope, logical_session, operation=operation)

    def refresh_all(self) -> int:
        if not self._config.build_enabled("session_tree"):
            return 0
        ctx = QueryContext(scope=Scope(), config=self._config)
        view = self._index.snapshot(ctx)
        targets: dict[tuple[tuple[str, str, str, str], str], Scope] = {}
        for ref, record in view.nodes().items():
            if ref.kind is not NodeKind.MEMORY:
                continue
            logical_session = str(record.properties.get("logical_session") or "")
            if not logical_session:
                continue
            principal = (ref.scope.org, ref.scope.space, ref.scope.user, ref.scope.agent)
            targets.setdefault((principal, logical_session), ref.scope)
        refreshed = 0
        for (principal, logical_session), scope in sorted(targets.items()):
            session_scope = Scope(
                org=principal[0], space=principal[1], user=principal[2],
                agent=principal[3], session=logical_session,
            )
            self.refresh(session_scope, logical_session)
            refreshed += 1
        return refreshed

    def refresh(
        self, scope: Scope, logical_session: str, *,
        operation: ChangeOperation = ChangeOperation.UPSERT,
    ) -> bool:
        allow_new = self._config.build_enabled("session_tree")
        # Disabled build stops new session products, but withdrawal/accounting still
        # has to remove already-published turns and summaries.
        if not allow_new and operation is not ChangeOperation.DELETE:
            return False
        for attempt in range(3):
            try:
                delta = self._build_delta(scope, logical_session, allow_new=allow_new)
                if delta is None or delta.is_empty():
                    return False
                result = self._index.apply(
                    Scope(org=scope.org, space=scope.space, user=scope.user,
                          agent=scope.agent, session=logical_session),
                    delta,
                )
                if result.status is not ApplyStatus.CONFLICT:
                    return True
            except Exception as exc:  # noqa: BLE001 - bounded retry on concurrent session updates
                logger.debug(
                    "session index refresh attempt %d failed: %s", attempt + 1, type(exc).__name__
                )
        logger.warning(
            "session index refresh exhausted retries: scope=%s logical_session=%s",
            scope, logical_session,
        )
        return False

    # -- desired state -------------------------------------------------------
    def _build_delta(
        self, scope: Scope, logical_session: str, *, allow_new: bool = True
    ) -> IndexDelta | None:
        session_scope = Scope(
            org=scope.org, space=scope.space, user=scope.user,
            agent=scope.agent, session=logical_session,
        )
        ctx = QueryContext(scope=session_scope, config=self._config)
        view = self._index.snapshot(ctx)
        nodes = view.nodes()
        edges = view.edges()
        memory_nodes = {
            ref: record for ref, record in nodes.items()
            if ref.kind is NodeKind.MEMORY
            and str(record.properties.get("logical_session") or "") == logical_session
            and ref.scope.org == scope.org and ref.scope.space == scope.space
            and ref.scope.user == scope.user and ref.scope.agent == scope.agent
        }
        existing_turns: dict[str, NodeRecord] = {}
        existing_summary: NodeRecord | None = None
        for ref, record in nodes.items():
            if ref.kind is NodeKind.SESSION_TURN and ref.scope.session == logical_session:
                turn_id = str(record.properties.get("turn_id") or "")
                if not turn_id:
                    continue
                current = existing_turns.get(turn_id)
                if current is None or record.revision > current.revision:
                    existing_turns[turn_id] = record
            elif ref.kind is NodeKind.SESSION_SUMMARY and ref.scope.session == logical_session:
                if existing_summary is None or record.revision > existing_summary.revision:
                    existing_summary = record

        # Group active memory units by logical turn id.
        grouped: dict[str, list[NodeRecord]] = {}
        for record in memory_nodes.values():
            turn_id = str(record.properties.get("turn_id") or "")
            if not turn_id:
                # Documents/units without an explicit turn can be indexed as memories
                # but cannot fabricate a conversation turn.
                continue
            grouped.setdefault(turn_id, []).append(record)
        if not allow_new:
            if not existing_turns and existing_summary is None:
                return None
            grouped = {
                turn_id: records for turn_id, records in grouped.items()
                if turn_id in existing_turns
            }

        turn_nodes: list[NodeRecord] = []
        turn_refs: list[NodeRef] = []
        vectors = []
        removed_vectors: list[NodeRef] = []
        desired_turns: dict[str, NodeRecord] = {}
        desired_turn_refs: dict[str, NodeRef] = {}
        for turn_id, records in grouped.items():
            records.sort(key=lambda item: (item.revision, item.ref.key()))
            source_revision = max(item.revision for item in records)
            unit_refs = tuple(sorted((item.ref for item in records), key=lambda ref: ref.key()))
            operation_id = ""
            latest = sorted(
                records, key=lambda item: (item.revision, item.ref.key()), reverse=True
            )
            for item in latest:
                operation_id = str(item.properties.get("operation_id") or operation_id)
                if operation_id:
                    break
            text = ""
            for item in records:
                if item.properties.get("allow_original_retention", True) and item.text:
                    text = item.text
                    break
            entity_ids = sorted({
                str(entity)
                for item in records
                for entity in item.properties.get("entity_ids", ())
                if entity
            })
            order = sorted((_turn_order(item.properties), item.ref.id) for item in records)
            turn_digest = _hash(
                scope.org, scope.space, scope.user, scope.agent, logical_session, turn_id
            )
            turn_ref = NodeRef(
                session_scope, NodeKind.SESSION_TURN, f"turn:{turn_digest}"
            )
            desired_props = {
                "logical_session": logical_session,
                "turn_id": turn_id,
                "source_revision": source_revision,
                "operation_id": operation_id,
                "unit_refs": [ref.stable_id() for ref in unit_refs],
                "entity_ids": entity_ids,
                "order_key": order[0][0] if order else "",
                "source_key": SessionTurnKey(
                    scope=scope, logical_session=logical_session, turn_id=turn_id,
                    revision=source_revision, operation_id=operation_id,
                    unit_id=records[0].ref.id,
                ).to_dict(),
                "config_fingerprint": self._config.fingerprint,
            }
            existing = existing_turns.get(turn_id)
            if (
                existing is not None
                and existing.text == text
                and existing.sources == unit_refs
                and existing.properties.get("source_revision") == source_revision
                and existing.properties.get("unit_refs") == desired_props["unit_refs"]
                and existing.properties.get("operation_id") == operation_id
                and existing.properties.get("order_key") == desired_props["order_key"]
                and existing.properties.get("entity_ids") == entity_ids
            ):
                record = existing
            else:
                revision = (
                    existing.revision + 1
                    if existing is not None
                    else max(1, source_revision)
                )
                record = NodeRecord(
                    ref=turn_ref, revision=revision, sources=unit_refs,
                    status=RecordStatus.ACTIVE, text=text, properties=desired_props,
                )
                turn_nodes.append(record)
            desired_turns[turn_id] = record
            desired_turn_refs[turn_id] = record.ref
            turn_refs.append(record.ref)
            vectors.extend(self._planner.embed_target(record.ref, text))
            if existing is not None and existing.text != text and not text:
                removed_vectors.append(existing.ref)

        # Tombstone turns that no longer exist (deleted units or all units removed).
        removed_turn_refs: list[NodeRef] = []
        for turn_id, record in existing_turns.items():
            if turn_id not in desired_turns:
                removed_turn_refs.append(record.ref)
                removed_vectors.append(record.ref)
                turn_nodes.append(NodeRecord(
                    ref=record.ref, revision=record.revision + 1,
                    status=RecordStatus.TOMBSTONE,
                    properties={"deleted": True, "logical_session": logical_session},
                ))

        # Session summary.
        active_summary = bool(desired_turns) and len(turn_refs) > 0 and (
            allow_new or existing_summary is not None
        )
        summary_digest = _hash(
            scope.org, scope.space, scope.user, scope.agent, logical_session
        )
        summary_ref = NodeRef(
            session_scope, NodeKind.SESSION_SUMMARY,
            f"session-summary:{summary_digest}",
        )
        summary_record: NodeRecord | None = None
        summary_revision = 1
        summary_props: dict[str, Any] = {}
        if active_summary:
            summary_text = ""
            for record in memory_nodes.values():
                raw = str(record.properties.get("session_summary") or "")
                if raw:
                    summary_text = raw
                    break
            if not summary_text:
                summary_text = f"会话摘要：{logical_session}（{len(desired_turns)} 轮）"
            ordered_records = sorted(
                desired_turns.values(),
                key=lambda record: (
                    str(record.properties.get("order_key", "")), record.ref.key()
                ),
            )
            ordered_turn_refs = [record.ref for record in ordered_records]
            entity_ids = sorted({
                str(entity)
                for record in desired_turns.values()
                for entity in record.properties.get("entity_ids", ())
                if entity
            })
            summary_props = {
                "logical_session": logical_session,
                "turn_count": len(desired_turns),
                "turn_refs": [ref.stable_id() for ref in ordered_turn_refs],
                "turn_revisions": sorted(
                    int(record.properties.get("source_revision", record.revision))
                    for record in desired_turns.values()
                ),
                "entity_ids": entity_ids,
                "config_fingerprint": self._config.fingerprint,
                "source_keys": [
                    record.properties.get("source_key")
                    for record in desired_turns.values()
                ],
            }
            if (
                existing_summary is not None
                and existing_summary.text == summary_text
                and existing_summary.properties.get("turn_refs") == summary_props["turn_refs"]
                and existing_summary.properties.get("entity_ids") == entity_ids
                and existing_summary.properties.get("turn_count") == len(desired_turns)
                and existing_summary.properties.get("turn_revisions")
                == summary_props["turn_revisions"]
                and existing_summary.properties.get("config_fingerprint")
                == self._config.fingerprint
            ):
                summary_record = existing_summary
            else:
                summary_revision = (
                    existing_summary.revision + 1 if existing_summary is not None
                    else max(record.revision for record in desired_turns.values())
                )
                summary_record = NodeRecord(
                    ref=summary_ref,
                    revision=summary_revision,
                    sources=tuple(ordered_turn_refs),
                    status=RecordStatus.ACTIVE,
                    text=summary_text,
                    properties=summary_props,
                )
                turn_nodes.append(summary_record)
                vectors.extend(self._planner.embed_target(summary_ref, summary_text))
        elif existing_summary is not None:
            summary_record = NodeRecord(
                ref=existing_summary.ref, revision=existing_summary.revision + 1,
                status=RecordStatus.TOMBSTONE,
                properties={"deleted": True, "logical_session": logical_session},
            )
            turn_nodes.append(summary_record)
            removed_vectors.append(existing_summary.ref)

        # Session turn edges: summary -> turn.
        edges_out: list[EdgeRecord] = []
        removed_edge_refs: list[EdgeRef] = []
        existing_summary_edges = {
            ref: edge for ref, edge in edges.items()
            if ref.producer == _SESSION_EDGE_PRODUCER
            and existing_summary is not None
            and (edge.src == existing_summary.ref or edge.dst == existing_summary.ref)
        }
        if active_summary and summary_record is not None:
            desired_edge_refs: set[EdgeRef] = set()
            for turn_ref in summary_record.sources:
                edge_ref = EdgeRef(
                    summary_record.ref.scope, _SESSION_EDGE_PRODUCER,
                    _hash("summary-turn", summary_record.ref.stable_id(), turn_ref.stable_id()),
                )
                desired_edge_refs.add(edge_ref)
                existing_edge = edges.get(edge_ref)
                same = (
                    existing_edge is not None
                    and existing_edge.src == summary_record.ref
                    and existing_edge.dst == turn_ref
                    and existing_edge.kind is EdgeKind.SESSION_TURN
                    and existing_edge.status is RecordStatus.ACTIVE
                )
                if same:
                    continue
                revision = (
                    existing_edge.revision + 1 if existing_edge is not None
                    else max(summary_revision, 1)
                )
                edges_out.append(EdgeRecord(
                    ref=edge_ref, src=summary_record.ref, dst=turn_ref,
                    kind=EdgeKind.SESSION_TURN, direction=EdgeDirection.FORWARD,
                    origin=EdgeOrigin.AUTHORITATIVE, evidence=(turn_ref,),
                    revision=revision, status=RecordStatus.ACTIVE, weight=1.0, confidence=1.0,
                    properties={"logical_session": logical_session,
                                "config_fingerprint": self._config.fingerprint},
                ))
            for edge_ref, edge in existing_summary_edges.items():
                if edge_ref not in desired_edge_refs:
                    removed_edge_refs.append(edge_ref)
                    edges_out.append(EdgeRecord(
                        ref=edge_ref, src=edge.src, dst=edge.dst, kind=edge.kind,
                        direction=edge.direction, origin=edge.origin, evidence=edge.evidence,
                        revision=edge.revision + 1, status=RecordStatus.TOMBSTONE,
                        weight=edge.weight, confidence=edge.confidence,
                        properties=dict(edge.properties),
                    ))
        else:
            for edge_ref, edge in existing_summary_edges.items():
                removed_edge_refs.append(edge_ref)
                edges_out.append(EdgeRecord(
                    ref=edge_ref, src=edge.src, dst=edge.dst, kind=edge.kind,
                    direction=edge.direction, origin=edge.origin, evidence=edge.evidence,
                    revision=edge.revision + 1, status=RecordStatus.TOMBSTONE,
                    weight=edge.weight, confidence=edge.confidence,
                    properties=dict(edge.properties),
                ))

        # Cross-session pair edges, only touching the changed session.
        pair_edges, pair_tombstones = self._desired_pairs(
            view, session_scope, logical_session, summary_record if active_summary else None,
        )
        edges_out.extend(pair_edges)
        edges_out.extend(pair_tombstones)
        removed_edge_refs.extend(
            edge.ref for edge in pair_tombstones
        )
        if not nodes and not turn_nodes and not edges_out and not removed_edge_refs:
            return IndexDelta()
        return IndexDelta(
            nodes=tuple(turn_nodes),
            edges=tuple(edges_out),
            vectors=tuple(vectors),
            removed_vectors=tuple(dict.fromkeys(removed_vectors)),
            high_watermark=max([record.revision for record in turn_nodes] or [1]),
        )

    def _desired_pairs(
        self, view: Any, session_scope: Scope, logical_session: str,
        summary: NodeRecord | None,
    ) -> tuple[list[EdgeRecord], list[EdgeRecord]]:
        edges = view.edges()
        nodes = view.nodes()
        principal = _principal(session_scope)
        existing_pairs = {
            ref: edge for ref, edge in edges.items()
            if edge.kind is EdgeKind.SESSION_PAIR
        }
        current_ref = summary.ref if summary is not None else None
        # Find existing pair edges visible for this session (old summary or current).
        involved: dict[EdgeRef, EdgeRecord] = {}
        for ref, edge in existing_pairs.items():
            if current_ref is not None and (edge.src == current_ref or edge.dst == current_ref):
                involved[ref] = edge
        # Also recover old pairs from a previous summary ref (same logical session id).
        for ref, edge in existing_pairs.items():
            for endpoint in (edge.src, edge.dst):
                if (
                    endpoint.kind is NodeKind.SESSION_SUMMARY
                    and endpoint.scope.session == logical_session
                    and endpoint.scope.org == session_scope.org
                    and endpoint.scope.space == session_scope.space
                    and endpoint.scope.user == session_scope.user
                    and endpoint.scope.agent == session_scope.agent
                ):
                    involved[ref] = edge
        desired: dict[EdgeRef, EdgeRecord] = {}
        allow_new = self._config.build_enabled("session_pairs")
        if summary is not None:
            current_entities = set(summary.properties.get("entity_ids", ()))
            for other_ref, other in nodes.items():
                if other_ref.kind is not NodeKind.SESSION_SUMMARY or other_ref == summary.ref:
                    continue
                if other_ref.scope.session == logical_session:
                    continue
                if (
                    other_ref.scope.org != session_scope.org
                    or other_ref.scope.space != session_scope.space
                ):
                    continue
                if (
                    other_ref.scope.user != session_scope.user
                    or other_ref.scope.agent != session_scope.agent
                ):
                    continue
                overlap = current_entities & set(other.properties.get("entity_ids", ()))
                if not overlap:
                    continue
                if not allow_new and not any(
                    edge.src == other_ref or edge.dst == other_ref for edge in involved.values()
                ):
                    continue
                left, right = sorted((summary.ref, other_ref), key=lambda ref: ref.key())
                edge_ref = EdgeRef(
                    principal, _PAIR_PRODUCER,
                    _hash("session-pair", left.stable_id(), right.stable_id()),
                )
                existing = edges.get(edge_ref)
                desired_props = {
                    "overlap_count": len(overlap),
                    "config_fingerprint": self._config.fingerprint,
                }
                same = (
                    existing is not None
                    and existing.src == left and existing.dst == right
                    and existing.properties.get("overlap_count") == len(overlap)
                    and existing.status is RecordStatus.ACTIVE
                )
                if same:
                    desired[edge_ref] = existing
                    continue
                revision = (
                    existing.revision + 1 if existing is not None
                    else max(summary.revision, other.revision)
                )
                desired[edge_ref] = EdgeRecord(
                    ref=edge_ref, src=left, dst=right, kind=EdgeKind.SESSION_PAIR,
                    direction=EdgeDirection.BIDIRECTIONAL,
                    origin=EdgeOrigin.AUTHORITATIVE, evidence=(left, right),
                    revision=revision, status=RecordStatus.ACTIVE,
                    weight=float(len(overlap)), confidence=1.0,
                    properties=desired_props,
                )
        tombstones: list[EdgeRecord] = []
        for ref, edge in involved.items():
            if ref in desired:
                continue
            # Keep existing pairs when new pair building is disabled, but reconcile
            # pairs whose shared entity overlap disappeared.
            if not allow_new and current_ref is not None:
                other = edge.dst if edge.src == current_ref else edge.src
                other_record = nodes.get(other)
                if other_record is not None:
                    current_entities = set(
                        (summary.properties if summary is not None else {}).get("entity_ids", ())
                    )
                    if current_entities & set(other_record.properties.get("entity_ids", ())):
                        continue
            tombstones.append(EdgeRecord(
                ref=edge.ref, src=edge.src, dst=edge.dst, kind=edge.kind,
                direction=edge.direction, origin=edge.origin, evidence=edge.evidence,
                revision=edge.revision + 1, status=RecordStatus.TOMBSTONE,
                weight=edge.weight, confidence=edge.confidence,
                properties=dict(edge.properties),
            ))
        return list(desired.values()), tombstones


__all__ = ["SessionIndexMaintainer"]
