# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""内存只读图快照：一次查询固定可见节点/边，邻接与证据批量读取。"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any

from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.common.type_def.scope import is_pure_space_scope
from jiuwen_memory.common.type_def.unified_index import (
    EdgeBatch,
    EdgeDirection,
    EdgeKind,
    EdgeOrigin,
    EdgeQuery,
    EdgeRecord,
    EdgeRef,
    EvidenceBatch,
    NodeKind,
    NodeRecord,
    NodeRef,
    RecordStatus,
    Seed,
    VectorEntry,
    WeightedGraph,
)

_EDGE_SWITCH = {
    EdgeKind.MENTIONS: "entity",
    EdgeKind.SHARED_ENTITY: "shared_entity",
    EdgeKind.SCENE: "scene",
    EdgeKind.HIERARCHY: "hierarchy",
    EdgeKind.PARENT_OF: "hierarchy",
    EdgeKind.CHILD_OF: "hierarchy",
    EdgeKind.EVENT: "event",
    EdgeKind.SEMANTIC: "semantic",
    EdgeKind.INFERRED: "semantic",
    EdgeKind.ASSOCIATE: "semantic",
    EdgeKind.TEMPORAL: "temporal",
    EdgeKind.EVIDENCE: "evidence",
    EdgeKind.SOURCE: "evidence",
    EdgeKind.ROLE: "role",
    EdgeKind.SESSION_PAIR: "session_pair",
}


def scope_visible(query_scope: Scope, target_scope: Scope) -> bool:
    """Mirror recall readback visibility: org/space/user/agent exact, session relaxed.

    Pure-space scopes (space set, all kernel coords empty) widen the subject dimensions.
    The graph never grants new access; final readback still rechecks the truth store.
    """

    if query_scope.org != target_scope.org or query_scope.space != target_scope.space:
        return False
    if is_pure_space_scope(query_scope):
        return True
    if query_scope.user != target_scope.user or query_scope.agent != target_scope.agent:
        return False
    # session is relaxed to match get_for_recall / existing cross-session recall.
    return True


class RecordGraphView:
    """Materialized snapshot; all reads are local after the snapshot is taken."""

    def __init__(
        self,
        *,
        nodes: dict[NodeRef, NodeRecord],
        edges: dict[EdgeRef, EdgeRecord],
        vectors: dict[NodeRef | EdgeRef, VectorEntry],
        source_map: dict[NodeRef, tuple[NodeRef, ...]],
        scope: Scope,
        config: Any,
        snapshot_version: str,
        at_time: datetime | None = None,
        expired: bool = False,
        role_policy: Any = None,
    ) -> None:
        self._scope = scope
        self._config = config
        self._role_policy = role_policy
        self._at_time = at_time
        self.snapshot_version = snapshot_version
        self.expired = expired
        self._nodes = {
            ref: record for ref, record in nodes.items() if scope_visible(scope, ref.scope)
        }
        self._edges = {
            ref: record
            for ref, record in edges.items()
            if scope_visible(scope, record.src.scope) and scope_visible(scope, record.dst.scope)
        }
        self._vectors = {
            ref: value
            for ref, value in vectors.items()
            if (isinstance(ref, NodeRef) and self._visible(ref))
            or (isinstance(ref, EdgeRef) and ref in self._edges)
        }
        self._source_map = {ref: value for ref, value in source_map.items() if ref in self._nodes}
        self._memory_refs = sorted(
            (ref for ref, record in self._nodes.items() if ref.kind is NodeKind.MEMORY),
            key=lambda ref: ref.key(),
        )
        self._entity_index: dict[str, list[NodeRef]] = defaultdict(list)
        self._scene_index: dict[str, list[NodeRef]] = defaultdict(list)
        self._out_edges: dict[NodeRef, list[EdgeRecord]] = defaultdict(list)
        self._in_edges: dict[NodeRef, list[EdgeRecord]] = defaultdict(list)
        # Build the reverse mention map once. Scanning all edges per memory made
        # snapshot construction O(nodes * edges), which was seconds at 10k and
        # minutes at 100k.
        mentions_by_src: dict[NodeRef, list[str]] = defaultdict(list)
        if self._stored_edges_allowed():
            for edge in self._edges.values():
                self._out_edges[edge.src].append(edge)
                self._in_edges[edge.dst].append(edge)
                if edge.kind is EdgeKind.MENTIONS and edge.dst.kind is NodeKind.ENTITY:
                    mentions_by_src[edge.src].append(edge.dst.id)
        for ref in self._memory_refs:
            record = self._nodes[ref]
            if not self._visible(ref):
                continue
            entity_ids = list(record.properties.get("entity_ids", ())) or list(record.tags)
            scenes = list(record.properties.get("scenes", ()))
            if mentions_by_src:
                entity_ids.extend(mentions_by_src.get(ref, ()))
            for entity in dict.fromkeys(entity_ids):
                if isinstance(entity, str) and entity.strip():
                    self._entity_index[entity.strip()].append(ref)
            for scene in dict.fromkeys(scenes):
                if isinstance(scene, str):
                    value = scene.strip()
                    if value and value != "extracted":
                        self._scene_index[value].append(ref)

    # -- visibility / config -------------------------------------------------
    def _visible(self, ref: NodeRef) -> bool:
        record = self._nodes.get(ref)
        return (
            record is not None
            and record.status is RecordStatus.ACTIVE
            and scope_visible(self._scope, ref.scope)
            and self._active_at(record, self._at_time)
        )

    def _enabled(self, kind: EdgeKind) -> bool:
        if kind is EdgeKind.ROLE:
            return bool(getattr(self._role_policy, "authorized", False))
        if self._config is None:
            return True
        if kind is EdgeKind.SESSION_TURN:
            return bool(
                self._config.build_enabled("session_tree")
                and (
                    self._config.expand_enabled("session_hierarchy")
                    or self._config.expand_enabled("related_children")
                    or self._config.expand_enabled("session_graph")
                )
            )
        switch = _EDGE_SWITCH.get(kind)
        if switch is None:
            return True
        return bool(self._config.edge_enabled(switch))

    def _active_at(self, record: NodeRecord | EdgeRecord, at_time: datetime | None) -> bool:
        if record.status is not RecordStatus.ACTIVE:
            return False
        moment = at_time or self._at_time
        if moment is None:
            return True
        if record.valid_from is not None and moment < record.valid_from:
            return False
        if record.valid_to is not None and moment >= record.valid_to:
            return False
        return True

    def _stored_edges_allowed(self) -> bool:
        return self._config is None or self._config.edge_enabled("stored")

    def _dynamic_edges(self, ref: NodeRef, request: EdgeQuery) -> list[EdgeRecord]:
        if self._config is None:
            return []
        record = self._nodes.get(ref)
        if record is None or not self._visible(ref):
            return []
        results: list[EdgeRecord] = []
        if ref.kind is NodeKind.MEMORY:
            if self._config.edge_enabled("shared_entity") and request.allows_kind(
                EdgeKind.SHARED_ENTITY
            ):
                for entity in record.properties.get("entity_ids", ()):
                    for other in self._entity_index.get(entity, ()):
                        if other != ref:
                            results.append(
                                self._dynamic_edge(ref, other, EdgeKind.SHARED_ENTITY, entity)
                            )
            if self._config.edge_enabled("scene") and request.allows_kind(EdgeKind.SCENE):
                for raw_scene in record.properties.get("scenes", ()):
                    scene = str(raw_scene).strip() if isinstance(raw_scene, str) else ""
                    if not scene or scene == "extracted":
                        continue
                    for other in self._scene_index.get(scene, ()):
                        if other != ref:
                            results.append(self._dynamic_edge(ref, other, EdgeKind.SCENE, scene))
        elif ref.kind in {NodeKind.ENTITY, NodeKind.SUMMARY, NodeKind.EVENT}:
            # Seed channels may start from an entity/event/summary node; dynamic
            # discovery maps it back to linked memories rather than leaking node IDs.
            if self._config.edge_enabled("shared_entity") and request.allows_kind(
                EdgeKind.SHARED_ENTITY
            ):
                key = record.properties.get("canonical_id") or ref.id
                for other in self._entity_index.get(key, ()):
                    results.append(self._dynamic_edge(ref, other, EdgeKind.SHARED_ENTITY, key))
        return results

    @staticmethod
    def _dynamic_edge(src: NodeRef, dst: NodeRef, kind: EdgeKind, label: str) -> EdgeRecord:
        edge_ref = EdgeRef(
            src.scope, "dynamic", f"{kind.value}:{src.stable_id()}->{dst.stable_id()}"
        )
        return EdgeRecord(
            ref=edge_ref,
            src=src,
            dst=dst,
            kind=kind,
            origin=EdgeOrigin.AUTHORITATIVE,
            evidence=(src, dst),
            revision=1,
            weight=1.0,
            confidence=1.0,
            properties={"label": label, "dynamic": True},
        )

    # -- GraphView -----------------------------------------------------------
    def neighbors(self, refs: list[NodeRef], spec: EdgeQuery) -> EdgeBatch:
        groups: dict[NodeRef, list[EdgeRecord]] = {}
        isolated: list[NodeRef] = []
        seen_edge_refs: set[EdgeRef] = set()
        total = 0
        limit = max(0, int(spec.limit))
        if spec.remaining_edges > 0:
            limit = min(limit, spec.remaining_edges) if limit else spec.remaining_edges
        offset = 0
        if spec.cursor:
            try:
                offset = max(0, int(spec.cursor))
            except ValueError:
                offset = 0
        collected: list[tuple[NodeRef, EdgeRecord]] = []
        for ref in sorted(set(refs), key=lambda item: item.key()):
            if not self._visible(ref):
                groups[ref] = []
                continue
            candidates: list[EdgeRecord] = []
            if self._stored_edges_allowed():
                incident = [
                    *self._out_edges.get(ref, ()), *self._in_edges.get(ref, ())
                ]
                seen_incident: set[EdgeRef] = set()
                for edge in incident:
                    if edge.ref in seen_incident:
                        continue
                    seen_incident.add(edge.ref)
                    if edge.status is not RecordStatus.ACTIVE:
                        continue
                    if not spec.allows_kind(edge.kind) or not self._enabled(edge.kind):
                        continue
                    if not self._active_at(edge, spec.at_time or self._at_time):
                        continue
                    if not self._visible(edge.src) or not self._visible(edge.dst):
                        continue
                    if edge.direction is EdgeDirection.FORWARD:
                        matches = (
                            edge.src == ref
                            if spec.direction
                            in {EdgeDirection.FORWARD, EdgeDirection.BIDIRECTIONAL}
                            else False
                        ) or (
                            edge.dst == ref
                            if spec.direction
                            in {EdgeDirection.BACKWARD, EdgeDirection.BIDIRECTIONAL}
                            else False
                        )
                    elif edge.direction is EdgeDirection.BACKWARD:
                        matches = (
                            edge.dst == ref
                            if spec.direction
                            in {EdgeDirection.FORWARD, EdgeDirection.BIDIRECTIONAL}
                            else False
                        ) or (
                            edge.src == ref
                            if spec.direction
                            in {EdgeDirection.BACKWARD, EdgeDirection.BIDIRECTIONAL}
                            else False
                        )
                    else:  # BIDIRECTIONAL edge, direction decides which endpoint we start from
                        matches = edge.src == ref or edge.dst == ref
                    if matches:
                        candidates.append(edge)
            candidates.extend(self._dynamic_edges(ref, spec))
            # dedupe by edge identity and keep deterministic order
            uniq: dict[EdgeRef, EdgeRecord] = {}
            for edge in candidates:
                if edge.ref in seen_edge_refs:
                    continue
                uniq[edge.ref] = edge
            ordered = sorted(uniq.values(), key=lambda edge: (edge.kind.value, edge.ref.key()))
            for edge in ordered:
                seen_edge_refs.add(edge.ref)
                collected.append((ref, edge))
                total += 1
        sliced = collected[offset : offset + limit] if limit else collected[offset:]
        for ref, edge in sliced:
            groups.setdefault(ref, []).append(edge)
        for ref in sorted(set(refs), key=lambda item: item.key()):
            groups.setdefault(ref, [])
            if not groups[ref]:
                isolated.append(ref)
        truncated = ""
        if limit and total > offset + limit:
            truncated = "limit"
        return EdgeBatch(
            groups={ref: tuple(edges) for ref, edges in groups.items()},
            cursor=str(offset + limit) if truncated else "",
            truncated=truncated,
            isolated_refs=tuple(isolated),
            remaining_edges=max(0, spec.remaining_edges - len(sliced))
            if spec.remaining_edges
            else 0,
        )

    def evidence(self, refs: list[NodeRef | EdgeRef]) -> EvidenceBatch:
        groups: dict[NodeRef | EdgeRef, tuple[NodeRef, ...]] = {}
        missing: list[NodeRef | EdgeRef] = []
        for ref in refs:
            if isinstance(ref, EdgeRef):
                edge = self._edges.get(ref)
                if edge is None:
                    missing.append(ref)
                else:
                    groups[ref] = tuple(item for item in edge.evidence if self._visible(item))
            else:
                node = self._nodes.get(ref)
                if node is None:
                    missing.append(ref)
                    continue
                mapped = self._source_map.get(ref)
                sources = mapped if mapped is not None else node.sources
                groups[ref] = tuple(item for item in sources if self._visible(item))
        return EvidenceBatch(groups=groups, missing=tuple(missing))

    def adjacency(self, seeds: list[Seed], spec: EdgeQuery) -> WeightedGraph:
        nodes: dict[NodeRef, float] = {}
        adjacency: dict[NodeRef, dict[NodeRef, float]] = defaultdict(dict)
        edge_ids: dict[NodeRef, set[EdgeRef]] = defaultdict(set)
        relations: dict[EdgeRef, tuple[NodeRef, NodeRef]] = {}
        frontier: list[NodeRef] = []
        for seed in sorted(seeds, key=lambda item: (item.target.key(), item.channel)):
            target = seed.target
            if isinstance(target, EdgeRef):
                edge = self._edges.get(target)
                if edge is None:
                    continue
                for endpoint in (edge.src, edge.dst):
                    if self._visible(endpoint):
                        nodes.setdefault(endpoint, 0.0)
                        frontier.append(endpoint)
                continue
            if self._visible(target):
                nodes.setdefault(target, 0.0)
                frontier.append(target)
        max_edges = spec.limit if spec.limit > 0 else 1000
        if spec.remaining_edges > 0:
            max_edges = min(max_edges, spec.remaining_edges)
        max_nodes = spec.remaining_nodes if spec.remaining_nodes > 0 else 10000
        used_edges = 0
        truncated = ""
        seen: set[NodeRef] = set(frontier)
        while frontier:
            batch = self.neighbors(
                frontier,
                EdgeQuery(
                    kinds=spec.kinds,
                    direction=spec.direction,
                    at_time=spec.at_time,
                    limit=max_edges - used_edges,
                    remaining_nodes=max(0, max_nodes - len(nodes)),
                    remaining_edges=max(0, max_edges - used_edges),
                ),
            )
            next_frontier: list[NodeRef] = []
            for src, edges in batch.groups.items():
                for edge in edges:
                    if used_edges >= max_edges:
                        truncated = "limit"
                        break
                    neighbor = self._neighbor(edge, src, spec.direction)
                    if neighbor is None or not self._visible(neighbor):
                        continue
                    if edge.ref in edge_ids[src]:
                        continue
                    edge_ids[src].add(edge.ref)
                    relations[edge.ref] = (edge.src, edge.dst)
                    used_edges += 1
                    # Different valid edges between the same nodes accumulate weight.
                    adjacency[src][neighbor] = adjacency[src].get(neighbor, 0.0) + float(
                        edge.weight
                    )
                    if neighbor not in seen:
                        if len(nodes) >= max_nodes:
                            truncated = "nodes"
                            continue
                        seen.add(neighbor)
                        nodes[neighbor] = 0.0
                        next_frontier.append(neighbor)
                    else:
                        nodes.setdefault(neighbor, 0.0)
                if truncated:
                    break
            if truncated:
                break
            frontier = next_frontier
        return WeightedGraph(
            nodes=nodes,
            adjacency={node: tuple(items.items()) for node, items in adjacency.items()},
            isolated=tuple(
                sorted((ref for ref in nodes if not adjacency.get(ref)), key=lambda r: r.key())
            ),
            truncated=truncated,
            snapshot_version=self.snapshot_version,
            relations=relations,
        )

    @staticmethod
    def _neighbor(edge: EdgeRecord, ref: NodeRef, direction: EdgeDirection) -> NodeRef | None:
        restricted = edge.kind is EdgeKind.ROLE
        both_ways = edge.direction is EdgeDirection.BIDIRECTIONAL or (
            direction is EdgeDirection.BIDIRECTIONAL and not restricted
        )
        if both_ways:
            if edge.src == ref:
                return edge.dst
            if edge.dst == ref:
                return edge.src
            return None
        reverse = edge.direction is EdgeDirection.BACKWARD
        if direction is EdgeDirection.BACKWARD:
            reverse = not reverse
        if reverse:
            return edge.src if edge.dst == ref else None
        return edge.dst if edge.src == ref else None

    # -- helpers for strategies / tests -------------------------------------
    def nodes(self) -> dict[NodeRef, NodeRecord]:
        return {ref: record for ref, record in self._nodes.items() if self._visible(ref)}

    def edges(self) -> dict[EdgeRef, EdgeRecord]:
        return {
            ref: record
            for ref, record in self._edges.items()
            if record.status is RecordStatus.ACTIVE
            and self._active_at(record, self._at_time)
            and self._visible(record.src)
            and self._visible(record.dst)
        }

    def vectors(self) -> dict[NodeRef | EdgeRef, VectorEntry]:
        return dict(self._vectors)

    def sources(self, ref: NodeRef) -> tuple[NodeRef, ...]:
        return self._source_map.get(ref) or (self._nodes[ref].sources if ref in self._nodes else ())

    def memories_for_source(self, source_ref: NodeRef) -> list[NodeRef]:
        return sorted(
            (
                memory
                for memory, sources in self._source_map.items()
                if source_ref in sources and self._visible(memory)
            ),
            key=lambda item: item.key(),
        )

    def __enter__(self) -> RecordGraphView:
        return self

    def __exit__(self, *args: object) -> None:
        return None


__all__ = ["RecordGraphView", "scope_visible"]
