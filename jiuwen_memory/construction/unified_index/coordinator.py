# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""统一索引写协调：修订推导、幂等重放、撤回与代次重建。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.type_def import (
    ChangeOperation,
    EdgeRecord,
    IndexDelta,
    MemoryUnit,
    NodeKind,
    NodeRef,
    QueryContext,
    Scope,
    SourceChange,
)
from jiuwen_memory.common.type_def.unified_index import ApplyStatus
from jiuwen_memory.config.unified_memory_index import UnifiedIndexConfig
from jiuwen_memory.storage.relation_index import RelationIndex

from .planner import UnifiedIndexPlanner
from .session_index import SessionIndexMaintainer

logger = get_logger(__name__)


@dataclass
class PendingChange:
    scope: Scope
    change: SourceChange
    reason: str = ""


@dataclass
class CoordinatorStats:
    applied: int = 0
    duplicates: int = 0
    stale: int = 0
    conflicts: int = 0
    failed: int = 0
    pending: int = 0
    replay: int = 0
    details: dict[str, int] = field(default_factory=dict)


class UnifiedIndexCoordinator:
    def __init__(
        self,
        index: RelationIndex,
        planner: UnifiedIndexPlanner,
        config: UnifiedIndexConfig,
    ) -> None:
        self._index = index
        self._planner = planner
        self._config = config
        self.pending: list[PendingChange] = []
        self.stats = CoordinatorStats()
        self._session = SessionIndexMaintainer(index, planner, config)

    @property
    def index(self) -> RelationIndex:
        return self._index

    @property
    def config(self) -> UnifiedIndexConfig:
        return self._config

    def _existing_node(self, scope: Scope, kind: NodeKind, unit_id: str):
        ctx = QueryContext(scope=scope, config=self._config)
        view = self._index.snapshot(ctx)
        return view.nodes().get(NodeRef(scope, kind, unit_id))

    def _revision_for(self, unit: MemoryUnit, operation: ChangeOperation) -> tuple[int, NodeKind]:
        kind = self._planner._node_kind(unit, self._config)
        existing = self._existing_node(unit.scope, kind, unit.id)
        if existing is None and kind is not NodeKind.MEMORY:
            existing = self._existing_node(unit.scope, NodeKind.MEMORY, unit.id)
        if operation is ChangeOperation.DELETE:
            return (existing.revision + 1 if existing else 1), kind
        if existing is None:
            return 1, kind
        if existing.text == unit.content:
            return existing.revision, kind
        return existing.revision + 1, kind

    def _apply_one(
        self, unit: MemoryUnit, operation: ChangeOperation
    ) -> SourceChange:
        revision, kind = self._revision_for(unit, operation)
        existing = self._existing_node(unit.scope, kind, unit.id)
        change = SourceChange(
            source=NodeRef(unit.scope, kind, unit.id),
            operation=operation,
            revision=revision,
            idempotency_key=f"{operation.value}:{unit.id}:{revision}",
            before=existing,
            payload=unit,
        )
        self._apply_change(change)
        return change

    def apply_units(
        self, units: list[MemoryUnit], operation: ChangeOperation = ChangeOperation.UPSERT
    ) -> list[SourceChange]:
        changes: list[SourceChange] = []
        for unit in units:
            try:
                changes.append(self._apply_one(unit, operation))
            except Exception as exc:  # noqa: BLE001 - index failure is replayable, never a main-write failure
                logger.warning(
                    "unified index apply failed; queued for replay: scope=%s unit=%s error_type=%s",
                    unit.scope,
                    unit.id,
                    type(exc).__name__,
                )
                self.pending.append(PendingChange(
                    unit.scope,
                    SourceChange(
                        source=NodeRef(unit.scope, NodeKind.MEMORY, unit.id),
                        operation=operation,
                        revision=1,
                        payload=unit,
                    ),
                    reason=type(exc).__name__,
                ))
                self.stats.failed += 1
                self.stats.pending += 1
        return changes

    def apply_unit(
        self, unit: MemoryUnit, operation: ChangeOperation = ChangeOperation.UPSERT
    ) -> None:
        self.apply_units([unit], operation)

    def remove_refs(self, unit_ids: list[str], scope: Scope) -> None:
        for unit_id in unit_ids:
            change = SourceChange(
                source=NodeRef(scope, NodeKind.MEMORY, unit_id),
                operation=ChangeOperation.DELETE,
                revision=1,
                idempotency_key=f"delete:{unit_id}",
            )
            try:
                # A missing unit still gets a tombstone so older snapshots cannot revive it.
                revision = 1
                existing = self._existing_node(scope, NodeKind.MEMORY, unit_id)
                if existing is None:
                    existing = self._existing_node(scope, NodeKind.SUMMARY, unit_id)
                if existing is not None:
                    revision = existing.revision + 1
                change = SourceChange(
                    source=change.source,
                    operation=change.operation,
                    revision=revision,
                    idempotency_key=change.idempotency_key,
                    before=existing,
                )
                self._apply_change(change)
            except Exception as exc:  # noqa: BLE001
                self.pending.append(PendingChange(scope, change, reason=type(exc).__name__))
                self.stats.failed += 1
                self.stats.pending += 1

    def _apply_change(self, change: SourceChange) -> None:
        delta = self._planner.plan(change)
        if change.operation is ChangeOperation.UPSERT:
            delta = self._tombstone_stale_edges(change, delta)
        result = self._index.apply(change.source.scope, delta)
        if result.status is ApplyStatus.CONFLICT:
            self.stats.conflicts += 1
            logger.warning(
                "unified index revision conflict: scope=%s source=%s conflicts=%d",
                change.source.scope,
                change.source.id,
                len(result.conflict),
            )
            return
        if result.status is ApplyStatus.DUPLICATE:
            self.stats.duplicates += 1
        elif result.status is ApplyStatus.STALE:
            self.stats.stale += 1
        else:
            self.stats.applied += 1
            try:
                self._session.refresh_from_change(change, existing_before=change.before)
            except Exception as exc:  # noqa: BLE001 - session index is replayable
                logger.warning(
                    "session index refresh failed: scope=%s error_type=%s",
                    change.source.scope, type(exc).__name__,
                )

    def _tombstone_stale_edges(self, change: SourceChange, delta: IndexDelta) -> IndexDelta:
        """On update, withdraw old outgoing edges whose relation no longer exists."""

        if change.payload is None:
            return delta
        ctx = QueryContext(scope=change.source.scope, config=self._config)
        view = self._index.snapshot(ctx)
        memory_ref = change.source
        new_refs = {edge.ref for edge in delta.edges}
        tombstones: list[EdgeRecord] = []
        for edge in view.edges().values():
            if edge.src != memory_ref or edge.ref in new_refs:
                continue
            tombstones.append(
                EdgeRecord(
                    ref=edge.ref,
                    src=edge.src,
                    dst=edge.dst,
                    kind=edge.kind,
                    direction=edge.direction,
                    origin=edge.origin,
                    evidence=edge.evidence,
                    revision=max(edge.revision + 1, change.revision),
                    properties=dict(edge.properties),
                )
            )
        for tombstone in tombstones:
            # A stale edge gets a tombstone at the new revision; the planner did not
            # emit it because the current unit no longer references that relation.
            tombstone.status = type(tombstone.status).TOMBSTONE
        if not tombstones:
            return delta
        return IndexDelta(
            nodes=delta.nodes,
            edges=delta.edges + tuple(tombstones),
            removed_nodes=delta.removed_nodes,
            removed_edges=delta.removed_edges,
            vectors=delta.vectors,
            removed_vectors=delta.removed_vectors,
            source_map=delta.source_map,
            removed_source_map=delta.removed_source_map,
            high_watermark=delta.high_watermark,
        )

    def replay(self) -> int:
        """Replay queued changes in stable order; successful entries are removed."""

        replayed = 0
        queued = list(self.pending)
        self.pending = []
        remaining: list[PendingChange] = []
        for pending in queued:
            try:
                if isinstance(pending.change.payload, MemoryUnit):
                    self._apply_one(pending.change.payload, pending.change.operation)
                else:
                    self._apply_change(pending.change)
                replayed += 1
            except Exception:  # noqa: BLE001 - keeps the replayable queue bounded
                remaining.append(pending)
        self.pending = remaining
        self.stats.pending = len(remaining)
        self.stats.replay += replayed
        return replayed

    def set_high_watermark(self, scope: Scope, watermark: str) -> None:
        self._index.set_high_watermark(scope, watermark)

    def rebuild(self, units: list[MemoryUnit], scope: Scope | None = None) -> str:
        """Build a clean generation off-line, then switch the active pointer."""

        target_scope = scope or (units[0].scope if units else Scope())
        if isinstance(self._index, type(self._index)) and hasattr(self._index, "begin_rebuild"):
            generation = self._index.begin_rebuild()
        else:
            try:
                generation = self._index.begin_generation()
            except NotImplementedError:
                generation = self._index._new_generation(target_scope)  # type: ignore[attr-defined]
        for unit in units:
            revision, _ = self._revision_for(unit, ChangeOperation.UPSERT)
            change = SourceChange(
                source=NodeRef(unit.scope, NodeKind.MEMORY, unit.id),
                operation=ChangeOperation.UPSERT,
                revision=revision,
                idempotency_key=f"rebuild:{unit.id}",
                payload=unit,
            )
            delta = self._planner.plan(change)
            try:
                self._index.apply_to(unit.scope, delta, generation=generation)
            except NotImplementedError:
                self._index.apply(unit.scope, delta)
        try:
            if hasattr(self._index, "activate_generation"):
                import inspect

                signature = inspect.signature(self._index.activate_generation)
                if "scope" in signature.parameters:
                    self._index.activate_generation(generation, target_scope)  # type: ignore[call-arg]
                else:
                    self._index.activate_generation(generation)
        except (TypeError, NotImplementedError):
            pass
        try:
            self._session.refresh_all()
        except Exception as exc:  # noqa: BLE001
            logger.warning("session index rebuild refresh failed: %s", type(exc).__name__)
        self.set_high_watermark(target_scope, datetime.now(UTC).isoformat())
        return generation


__all__ = ["CoordinatorStats", "PendingChange", "UnifiedIndexCoordinator"]
