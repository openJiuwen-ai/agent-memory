# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""索引规划器：把权威 MemoryUnit、树引用与已有关系投影为节点/边/向量增量。

规划器不调用 LLM；实体、事件、标签复用 MemoryUnit 上已有抽取结果。关闭某个构建开关
时不会改走另一套等开销抽取，也不会撤回已保留的其他来源。
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from jiuwen_memory.common.type_def import (
    ChangeOperation,
    EdgeDirection,
    EdgeKind,
    EdgeOrigin,
    EdgeRecord,
    EdgeRef,
    IndexDelta,
    MemoryUnit,
    NodeKind,
    NodeRecord,
    NodeRef,
    RecordStatus,
    Scope,
    SourceChange,
    VectorEntry,
)
from jiuwen_memory.common.type_def.hierarchy import TIME_PARENT_ROLES, HierarchyRole
from jiuwen_memory.config.unified_memory_index import UnifiedIndexConfig

_SUMMARY_ROLES = frozenset(TIME_PARENT_ROLES) | {HierarchyRole.NODE, HierarchyRole.ROOT}


def _hash(*parts: object) -> str:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(str(part).encode())
        digest.update(b"\x1f")
    return digest.hexdigest()[:24]


def _normalize(text: str) -> str:
    return " ".join(text.casefold().split())


def _iso(value: datetime | None) -> str:
    return value.astimezone(UTC).isoformat() if value is not None else ""


def _json_list(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return []
        if isinstance(parsed, list):
            return [item for item in parsed if isinstance(item, dict)]
    return []


class UnifiedIndexPlanner:
    """Deterministic, model-free planner for the unified memory index."""

    def __init__(
        self,
        config: UnifiedIndexConfig,
        *,
        embedder: Any | None = None,
        model_name: str = "",
        slice_version: str = "v1",
    ) -> None:
        self._config = config
        self._embedder = embedder
        self._model_name = model_name or getattr(embedder, "model", "") or "default"
        self._slice_version = slice_version
        self._vector_cache: dict[tuple[str, str, str], tuple[float, ...]] = {}

    # -- public --------------------------------------------------------------
    def plan(self, change: SourceChange, profile: UnifiedIndexConfig | None = None) -> IndexDelta:
        config = profile or self._config
        unit: MemoryUnit | None = change.payload if isinstance(change.payload, MemoryUnit) else None
        if unit is None:
            unit = self._unit_from_record(change.after)
        if change.operation is ChangeOperation.DELETE or unit is None:
            return self._delete_delta(change, config, unit)
        return self._upsert_delta(change, config, unit)

    # -- helpers -------------------------------------------------------------
    @staticmethod
    def _unit_from_record(record: NodeRecord | None) -> MemoryUnit | None:
        if record is None:
            return None
        unit = MemoryUnit(id=record.ref.id, scope=record.ref.scope)
        unit.segments = []
        from jiuwen_memory.common.type_def import Segment

        unit.segments = [Segment(content=record.text)]
        unit.entities = list(record.properties.get("entity_ids", ()))
        unit.tags = list(record.properties.get("scenes", ()))
        return unit

    @staticmethod
    def _node_kind(unit: MemoryUnit, config: UnifiedIndexConfig) -> NodeKind:
        role = unit.hierarchy.role
        if config.build_enabled("hierarchy") and role in _SUMMARY_ROLES:
            return NodeKind.SUMMARY
        return NodeKind.MEMORY

    @staticmethod
    def _scene_tags(unit: MemoryUnit) -> list[str]:
        raw = list(unit.tags)
        for item in (
            unit.system_metadata.get("scenes", "")
            if isinstance(unit.system_metadata.get("scenes", ""), str)
            else []
        ):
            raw.extend(part.strip() for part in item.split(","))
        return sorted(
            {
                str(tag).strip()
                for tag in raw
                if isinstance(tag, str)
                and str(tag).strip()
                and str(tag).strip() != "extracted"
            }
        )

    def _entity_identity(self, unit: MemoryUnit, text: str, config: UnifiedIndexConfig) -> str:
        if not config.build_enabled("resolve_entity"):
            return _hash(unit.scope, unit.id, _normalize(text))
        canonical = _canonical_map(unit, "entity_canonical_ids")
        if text in canonical:
            return canonical[text]
        aliases = _canonical_map(unit, "entity_aliases")
        basis = aliases.get(text, text)
        hints = unit.system_metadata.get("entity_identity_hints", "")
        return _hash(
            unit.scope.org,
            unit.scope.space,
            unit.scope.user,
            unit.scope.agent,
            _normalize(basis),
            hints,
        )

    def _event_identity(self, unit: MemoryUnit, text: str, config: UnifiedIndexConfig) -> str:
        canonical = _canonical_map(unit, "event_canonical_ids")
        if text in canonical:
            return canonical[text]
        if not config.build_enabled("resolve_event"):
            return _hash(unit.scope, unit.id, text)
        return _hash(unit.scope, text, _iso(unit.temporal.t_event))

    def _embed(self, text: str) -> tuple[float, ...]:
        if self._embedder is None or not text:
            return ()
        key = (text, self._model_name, self._slice_version)
        cached = self._vector_cache.get(key)
        if cached is not None:
            return cached
        try:
            vectors = self._embedder.embed([text])
        except Exception:  # noqa: BLE001 - vector absence must not break graph construction
            return ()
        if not vectors:
            return ()
        vector = tuple(float(item) for item in vectors[0])
        self._vector_cache[key] = vector
        return vector

    def _vector(self, target: NodeRef | EdgeRef, text: str) -> list[VectorEntry]:
        vector = self._embed(text)
        if not vector:
            return []
        return [
            VectorEntry(
                target=target,
                text=text,
                vector=vector,
                model=self._model_name,
                slice_version=self._slice_version,
            )
        ]

    def embed_target(self, target: NodeRef | EdgeRef, text: str) -> list[VectorEntry]:
        """Expose the shared embedding projection for session-index maintenance."""

        return self._vector(target, text)

    def _upsert_delta(
        self, change: SourceChange, config: UnifiedIndexConfig, unit: MemoryUnit
    ) -> IndexDelta:
        scope = unit.scope
        kind = self._node_kind(unit, config)
        memory_ref = NodeRef(scope, kind, unit.id)
        revision = change.revision
        tags = self._scene_tags(unit)
        entity_texts = list(dict.fromkeys([
            *unit.entities,
            *_canonical_map(unit, "entity_canonical_ids"),
            *_canonical_map(unit, "entity_aliases"),
        ]))
        entity_scope = Scope(
            org=scope.org, space=scope.space, user=scope.user, agent=scope.agent, session=""
        )
        entity_ids: list[str] = []
        nodes: list[NodeRecord] = []
        edges: list[EdgeRecord] = []
        vectors: list[VectorEntry] = []
        source_map: list[tuple[NodeRef, NodeRef]] = []
        sources: list[NodeRef] = []

        if config.build_enabled("source") and unit.source_ref:
            source_ref = NodeRef(scope, NodeKind.SOURCE, unit.source_ref)
            sources.append(source_ref)
            source_map.append((memory_ref, source_ref))
            nodes.append(
                NodeRecord(
                    ref=source_ref,
                    revision=revision,
                    status=RecordStatus.ACTIVE,
                    text=unit.content,
                    properties={"source_ref": unit.source_ref},
                )
            )
            vectors.extend(self._vector(source_ref, unit.content))

        if config.build_enabled("entity"):
            for text in entity_texts:
                identity = self._entity_identity(unit, text, config)
                entity_ids.append(identity)
                entity_ref = NodeRef(entity_scope, NodeKind.ENTITY, identity)
                nodes.append(
                    NodeRecord(
                        ref=entity_ref,
                        revision=revision,
                        status=RecordStatus.ACTIVE,
                        canonical_id=identity,
                        text=text,
                        properties={"canonical_id": identity, "label": text},
                    )
                )
                vectors.extend(self._vector(entity_ref, text))
                if config.build_enabled("stored"):
                    edges.append(
                        EdgeRecord(
                            ref=EdgeRef(
                                scope, "entity", _hash("mentions", memory_ref.stable_id(), identity)
                            ),
                            src=memory_ref,
                            dst=entity_ref,
                            kind=EdgeKind.MENTIONS,
                            direction=EdgeDirection.FORWARD,
                            origin=EdgeOrigin.AUTHORITATIVE,
                            evidence=(memory_ref,),
                            revision=revision,
                            status=RecordStatus.ACTIVE,
                            weight=1.0,
                            confidence=1.0,
                            properties={"entity_id": identity},
                        )
                    )

        event_time = unit.temporal.t_event
        event_refs: list[NodeRef] = []
        if config.build_enabled("event"):
            event_payloads = _json_list(unit.system_metadata.get("events", ""))
            if not event_payloads:
                event_payloads = [{"text": unit.content, "id": unit.id}]
            for index, payload in enumerate(event_payloads):
                text = str(payload.get("text") or payload.get("content") or unit.content)
                if not text:
                    continue
                identity = self._event_identity(unit, text, config)
                event_ref = NodeRef(scope, NodeKind.EVENT, identity)
                event_refs.append(event_ref)
                nodes.append(
                    NodeRecord(
                        ref=event_ref,
                        revision=revision,
                        status=RecordStatus.ACTIVE,
                        text=text,
                        valid_from=_parse_time(payload.get("valid_from")) or unit.temporal.t_valid,
                        valid_to=_parse_time(payload.get("valid_to")) or unit.temporal.t_invalid,
                        properties={
                            "event_time": _iso(
                                _parse_time(payload.get("event_time")) or event_time
                            ),
                            "event_index": index,
                        },
                    )
                )
                vectors.extend(self._vector(event_ref, text))
                if config.build_enabled("stored"):
                    edges.append(
                        EdgeRecord(
                            ref=EdgeRef(
                                scope, "event", _hash("event", memory_ref.stable_id(), identity)
                            ),
                            src=memory_ref,
                            dst=event_ref,
                            kind=EdgeKind.EVENT,
                            direction=EdgeDirection.FORWARD,
                            origin=EdgeOrigin.AUTHORITATIVE,
                            evidence=(memory_ref,),
                            revision=revision,
                            status=RecordStatus.ACTIVE,
                            weight=1.0,
                            confidence=1.0,
                        )
                    )

        parent_id = unit.hierarchy.parent_id if config.build_enabled("hierarchy") else ""
        parent_ref: NodeRef | None = None
        if parent_id:
            parent_scope = unit.hierarchy.parent_scope or scope
            parent_ref = NodeRef(parent_scope, NodeKind.SUMMARY, parent_id)
            if config.build_enabled("stored"):
                edges.append(
                    EdgeRecord(
                        ref=EdgeRef(
                            scope,
                            "hierarchy",
                            _hash("parent", memory_ref.stable_id(), parent_ref.stable_id()),
                        ),
                        src=memory_ref,
                        dst=parent_ref,
                        kind=EdgeKind.HIERARCHY,
                        direction=EdgeDirection.FORWARD,
                        origin=EdgeOrigin.AUTHORITATIVE,
                        evidence=(memory_ref,),
                        revision=revision,
                        status=RecordStatus.ACTIVE,
                        weight=1.0,
                        confidence=1.0,
                        properties={"relationship": "parent_of", "child": memory_ref.stable_id()},
                    )
                )

        if config.build_enabled("temporal") and event_refs and config.build_enabled("stored"):
            for event_ref in event_refs:
                edges.append(
                    EdgeRecord(
                        ref=EdgeRef(
                            scope,
                            "temporal",
                            _hash("temporal", memory_ref.stable_id(), event_ref.stable_id()),
                        ),
                        src=memory_ref,
                        dst=event_ref,
                        kind=EdgeKind.TEMPORAL,
                        direction=EdgeDirection.FORWARD,
                        origin=EdgeOrigin.AUTHORITATIVE,
                        evidence=(memory_ref,),
                        revision=revision,
                        status=RecordStatus.ACTIVE,
                        weight=1.0,
                        confidence=1.0,
                        properties={"event_time": _iso(event_time)},
                    )
                )

        # Inferred relations between co-occurring entities (clearly marked as inferred).
        if (
            config.build_enabled("infer_relation")
            and config.build_enabled("entity")
            and len(entity_ids) > 1
        ):
            entity_refs = [
                NodeRef(entity_scope, NodeKind.ENTITY, identity) for identity in entity_ids
            ]
            for left, right in zip(entity_refs, entity_refs[1:]):
                inferred = EdgeRecord(
                    ref=EdgeRef(
                        scope, "infer", _hash("infer", left.stable_id(), right.stable_id())
                    ),
                    src=left,
                    dst=right,
                    kind=EdgeKind.INFERRED,
                    direction=EdgeDirection.FORWARD,
                    origin=EdgeOrigin.INFERRED,
                    evidence=(memory_ref,),
                    revision=revision,
                    status=RecordStatus.ACTIVE,
                    weight=1.0,
                    confidence=0.5,
                    properties={"reason": "co_occurs"},
                )
                if config.build_enabled("stored"):
                    edges.append(inferred)
                vectors.extend(self._vector(inferred.ref, f"{left.id} {right.id}"))

        # Existing ASSOCIATE / continuity relation records are authoritative projections.
        if config.build_enabled("associate"):
            association = _relation_projection(unit, revision)
            if association is not None:
                edge, edge_vectors = association, self._vector
                if config.build_enabled("stored"):
                    edges.append(edge)
                vectors.extend(
                    edge_vectors(edge.ref, edge.properties.get("relation_type", "associate"))
                )

        # Role relations supplied by the Registry / role memory owner.
        if config.build_enabled("role_projection"):
            for item in _json_list(unit.system_metadata.get("role_relations", "")):
                edge = _role_projection(scope, unit, item, revision)
                if edge is not None and config.build_enabled("stored"):
                    edges.append(edge)

        nodes.append(
            NodeRecord(
                ref=memory_ref,
                revision=revision,
                sources=tuple(sources),
                status=RecordStatus.ACTIVE,
                text=unit.content,
                tags=tuple(tags),
                valid_from=unit.temporal.t_valid,
                valid_to=unit.temporal.t_invalid,
                properties={
                    "memory_id": unit.id,
                    "entity_ids": entity_ids,
                    "scenes": tags,
                    "parent_id": parent_id,
                    "parent_scope": _scope_dict(unit.hierarchy.parent_scope)
                    if unit.hierarchy.parent_scope
                    else None,
                    "children": list(unit.hierarchy.child_ids),
                    "event_time": _iso(event_time),
                    "t_ingest": _iso(unit.temporal.t_ingest),
                    "t_message": _iso(unit.temporal.t_message),
                    "revision": revision,
                    "session_summary": str(unit.system_metadata.get("session_summary", "") or ""),
                    "tree_role": unit.hierarchy.role.value if unit.hierarchy.role else "",
                    "provenance": list(unit.provenance),
                    "source_ref": unit.source_ref,
                    "logical_session": _logical_session(unit),
                    "turn_id": _turn_id(unit),
                    "operation_id": str(
                        unit.system_metadata.get("operation_id", "")
                        or change.idempotency_key
                    ),
                    "allow_original_retention": bool(
                        _truthy(unit.system_metadata.get("allow_original_retention"))
                        or not unit.provenance
                    ),
                    "content_hash": _content_hash(unit.content),
                },
            )
        )
        if kind is NodeKind.SUMMARY:
            vectors.extend(self._vector(memory_ref, unit.content))
        return IndexDelta(
            nodes=tuple(nodes),
            edges=tuple(edges),
            vectors=tuple(vectors),
            source_map=tuple(source_map),
            high_watermark=change.revision,
        )

    def _delete_delta(
        self, change: SourceChange, config: UnifiedIndexConfig, unit: MemoryUnit | None
    ) -> IndexDelta:
        scope = change.source.scope
        kind = NodeKind.MEMORY
        if unit is not None:
            kind = self._node_kind(unit, config)
        memory_ref = NodeRef(scope, kind, change.source.id)
        nodes = [
            NodeRecord(
                ref=memory_ref,
                revision=change.revision,
                status=RecordStatus.TOMBSTONE,
                properties={"deleted": True},
            )
        ]
        edges: list[EdgeRecord] = []
        entity_scope = Scope(
            org=scope.org, space=scope.space, user=scope.user, agent=scope.agent, session=""
        )
        if unit is not None and config.build_enabled("entity"):
            for text in dict.fromkeys(unit.entities):
                identity = self._entity_identity(unit, text, config)
                if config.build_enabled("stored"):
                    edges.append(
                        EdgeRecord(
                            ref=EdgeRef(
                                scope, "entity", _hash("mentions", memory_ref.stable_id(), identity)
                            ),
                            src=memory_ref,
                            dst=NodeRef(entity_scope, NodeKind.ENTITY, identity),
                            kind=EdgeKind.MENTIONS,
                            evidence=(memory_ref,),
                            revision=change.revision,
                            status=RecordStatus.TOMBSTONE,
                        )
                    )
        if config.build_enabled("hierarchy") and unit is not None and unit.hierarchy.parent_id:
            parent_scope = unit.hierarchy.parent_scope or scope
            parent_ref = NodeRef(parent_scope, NodeKind.SUMMARY, unit.hierarchy.parent_id)
            if config.build_enabled("stored"):
                edges.append(
                    EdgeRecord(
                        ref=EdgeRef(
                            scope,
                            "hierarchy",
                            _hash("parent", memory_ref.stable_id(), parent_ref.stable_id()),
                        ),
                        src=memory_ref,
                        dst=parent_ref,
                        kind=EdgeKind.HIERARCHY,
                        evidence=(memory_ref,),
                        revision=change.revision,
                        status=RecordStatus.TOMBSTONE,
                    )
                )
        if any(edge.kind is EdgeKind.ASSOCIATE or edge.kind is EdgeKind.ROLE for edge in edges):
            pass
        return IndexDelta(nodes=tuple(nodes), edges=tuple(edges), high_watermark=change.revision)


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _logical_session(unit: MemoryUnit) -> str:
    raw = unit.system_metadata.get("logical_session")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return unit.scope.session or "default"


def _turn_id(unit: MemoryUnit) -> str:
    raw = unit.system_metadata.get("turn_id")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return ""


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _canonical_map(unit: MemoryUnit, key: str) -> dict[str, str]:
    raw = unit.system_metadata.get(key) or unit.user_metadata.get(key)
    if isinstance(raw, dict):
        return {str(name): str(value) for name, value in raw.items()}
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        if isinstance(parsed, dict):
            return {str(name): str(value) for name, value in parsed.items()}
    return {}


def _parse_time(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _scope_dict(scope: Scope | None) -> dict[str, str] | None:
    if scope is None:
        return None
    return {
        "org": scope.org,
        "space": scope.space,
        "user": scope.user,
        "agent": scope.agent,
        "session": scope.session,
    }


def _relation_projection(unit: MemoryUnit, revision: int) -> EdgeRecord | None:
    content = unit.content.strip()
    if not content.startswith("{"):
        return None
    try:
        payload = json.loads(content)
    except ValueError:
        return None
    if not isinstance(payload, dict) or "relation_id" not in payload:
        return None
    source = payload.get("source")
    target = payload.get("target")
    if not isinstance(source, dict) or not isinstance(target, dict):
        return None
    try:
        src = NodeRef(Scope(**source["scope"]), NodeKind.MEMORY, str(source["unit_id"]))
        dst = NodeRef(Scope(**target["scope"]), NodeKind.MEMORY, str(target["unit_id"]))
    except (KeyError, TypeError, ValueError):
        return None
    status = str(payload.get("status", "candidate"))
    evidence: list[NodeRef] = []
    for item in payload.get("evidence_refs", []) or []:
        if not isinstance(item, dict):
            continue
        try:
            evidence.append(NodeRef(Scope(**item["scope"]), NodeKind.MEMORY, str(item["unit_id"])))
        except (KeyError, TypeError, ValueError):
            continue
    record_status = RecordStatus.TOMBSTONE if status == "revoked" else RecordStatus.ACTIVE
    relation_revision = max(1, int(payload.get("revision", 1)))
    return EdgeRecord(
        ref=EdgeRef(unit.scope, "associate", str(payload["relation_id"])),
        src=src,
        dst=dst,
        kind=EdgeKind.ASSOCIATE,
        direction=EdgeDirection.FORWARD,
        origin=EdgeOrigin.REGISTRY,
        evidence=tuple(evidence),
        revision=max(revision, relation_revision),
        status=record_status,
        weight=1.0,
        confidence=0.9 if status == "confirmed" else 0.6,
        properties={
            "relation_type": str(payload.get("relation_type", "")),
            "status": status,
            "revision": relation_revision,
        },
    )


def _role_projection(
    scope: Scope, unit: MemoryUnit, item: dict[str, Any], revision: int
) -> EdgeRecord | None:
    target_id = item.get("target_id") or item.get("target")
    if not target_id:
        return None
    target_scope_raw = item.get("target_scope")
    try:
        target_scope = Scope(**target_scope_raw) if isinstance(target_scope_raw, dict) else scope
    except TypeError:
        target_scope = scope
    target_kind = NodeKind(str(item.get("target_kind", "memory")))
    src = NodeRef(scope, NodeKind.MEMORY, unit.id)
    dst = NodeRef(target_scope, target_kind, str(target_id))
    status = str(item.get("status", "active"))
    return EdgeRecord(
        ref=EdgeRef(scope, "role", str(item.get("id") or f"role:{unit.id}->{target_id}")),
        src=src,
        dst=dst,
        kind=EdgeKind.ROLE,
        direction=EdgeDirection.FORWARD,
        origin=EdgeOrigin.REGISTRY,
        evidence=(src,),
        revision=max(revision, int(item.get("revision", 1))),
        status=RecordStatus.TOMBSTONE if status == "revoked" else RecordStatus.ACTIVE,
        weight=1.0,
        confidence=1.0 if status == "confirmed" else 0.7,
        properties={
            "role": str(item.get("role", "")),
            "relation_type": str(item.get("relation_type", "")),
            "required_duty": str(item.get("required_duty", "")),
            "max_steps": int(item.get("max_steps", 1)),
        },
    )


__all__ = ["UnifiedIndexPlanner"]
