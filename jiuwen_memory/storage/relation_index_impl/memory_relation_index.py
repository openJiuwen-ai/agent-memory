# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""内存关系索引：固定图与契约测试使用，支持代次与修订幂等。"""

from __future__ import annotations

import copy
import threading
from dataclasses import dataclass, field

from jiuwen_memory.common.type_def import (
    ApplyResult,
    ApplyStatus,
    EdgeRecord,
    EdgeRef,
    IndexDelta,
    NodeRecord,
    NodeRef,
    QueryContext,
    Scope,
    VectorEntry,
)
from jiuwen_memory.storage.relation_index import RelationIndex

from ._merge import merge_record
from .view import RecordGraphView


@dataclass
class _Generation:
    nodes: dict[NodeRef, NodeRecord] = field(default_factory=dict)
    edges: dict[EdgeRef, EdgeRecord] = field(default_factory=dict)
    vectors: dict[NodeRef | EdgeRef, VectorEntry] = field(default_factory=dict)
    source_map: dict[NodeRef, tuple[NodeRef, ...]] = field(default_factory=dict)


class MemoryRelationIndex(RelationIndex):
    def __init__(self, initial_generation: str = "g1") -> None:
        self._lock = threading.RLock()
        self._generations: dict[str, _Generation] = {initial_generation: _Generation()}
        self._active = initial_generation
        self._counter = 1
        self._watermarks: dict[tuple[str, str], str] = {}

    @property
    def generation(self) -> str:
        return self._active

    def begin_generation(self) -> str:
        with self._lock:
            self._counter += 1
            name = f"g{self._counter}"
            self._generations[name] = _Generation()
            return name

    def activate_generation(self, generation: str) -> None:
        with self._lock:
            if generation not in self._generations:
                raise KeyError(generation)
            self._active = generation

    def apply(self, scope: Scope, delta: IndexDelta) -> ApplyResult:
        return self.apply_to(scope, delta, generation=self._active)

    def apply_to(self, scope: Scope, delta: IndexDelta, *, generation: str) -> ApplyResult:
        with self._lock:
            target = self._generations.get(generation)
            if target is None:
                raise KeyError(generation)
            return self._apply(target, scope, delta)

    def _apply(self, target: _Generation, scope: Scope, delta: IndexDelta) -> ApplyResult:
        applied_nodes = applied_edges = 0
        duplicates: list[str] = []
        stale: list[str] = []
        conflicts: list[str] = []
        max_revision = 0
        for node in delta.nodes:
            max_revision = max(max_revision, node.revision)
            status, record, identity = merge_record(target.nodes.get(node.ref), node)
            if status is ApplyStatus.APPLIED:
                target.nodes[node.ref] = copy.deepcopy(record)
                applied_nodes += 1
            elif status is ApplyStatus.DUPLICATE:
                duplicates.append(identity)
            elif status is ApplyStatus.STALE:
                stale.append(identity)
            else:
                conflicts.append(identity)
        for edge in delta.edges:
            max_revision = max(max_revision, edge.revision)
            status, record, identity = merge_record(target.edges.get(edge.ref), edge)
            if status is ApplyStatus.APPLIED:
                target.edges[edge.ref] = copy.deepcopy(record)
                applied_edges += 1
            elif status is ApplyStatus.DUPLICATE:
                duplicates.append(identity)
            elif status is ApplyStatus.STALE:
                stale.append(identity)
            else:
                conflicts.append(identity)
        for ref in delta.removed_edges:
            existing = target.edges.get(ref)
            if existing is not None:
                target.edges.pop(ref, None)
            stale.append(ref.stable_id())
        for ref in delta.removed_nodes:
            existing = target.nodes.get(ref)
            if existing is not None:
                existing.status = type(existing.status).TOMBSTONE
                existing.revision = existing.revision + 1
            target.source_map.pop(ref, None)
        for entry in delta.vectors:
            current = target.vectors.get(entry.target)
            if current is not None and current == entry:
                duplicates.append(entry.target.stable_id())
            else:
                target.vectors[entry.target] = entry
        for ref in delta.removed_vectors:
            target.vectors.pop(ref, None)
        for memory_ref, source_ref in delta.source_map:
            target.source_map.setdefault(memory_ref, ())
            if source_ref not in target.source_map[memory_ref]:
                target.source_map[memory_ref] = target.source_map[memory_ref] + (source_ref,)
        for ref in delta.removed_source_map:
            target.source_map.pop(ref, None)
        if delta.high_watermark:
            self._watermarks[(scope.org, scope.space)] = str(delta.high_watermark)
        if conflicts:
            status = ApplyStatus.CONFLICT
        elif applied_nodes or applied_edges:
            status = ApplyStatus.APPLIED
        elif duplicates and not stale:
            status = ApplyStatus.DUPLICATE
        elif stale:
            status = ApplyStatus.STALE
        else:
            status = ApplyStatus.APPLIED
        return ApplyResult(
            status=status,
            revision=max_revision,
            applied_nodes=applied_nodes,
            applied_edges=applied_edges,
            duplicate=tuple(duplicates),
            stale=tuple(stale),
            conflict=tuple(conflicts),
            reason="conflict" if conflicts else "",
        )

    def snapshot(self, ctx: QueryContext) -> RecordGraphView:
        with self._lock:
            requested = ctx.snapshot_version
            expired = bool(requested and requested not in self._generations)
            generation = requested if requested in self._generations else self._active
            data = self._generations[generation]
            return RecordGraphView(
                nodes=copy.deepcopy(data.nodes),
                edges=copy.deepcopy(data.edges),
                vectors=copy.deepcopy(data.vectors),
                source_map=copy.deepcopy(data.source_map),
                scope=ctx.scope,
                config=ctx.config,
                snapshot_version=generation,
                at_time=ctx.as_of,
                expired=expired,
                role_policy=ctx.role_policy,
            )

    def high_watermark(self, scope: Scope) -> str:
        return self._watermarks.get((scope.org, scope.space), "")

    def set_high_watermark(self, scope: Scope, watermark: str) -> None:
        self._watermarks[(scope.org, scope.space)] = watermark

    def generations(self) -> list[str]:
        return sorted(self._generations)


__all__ = ["MemoryRelationIndex"]
