# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""存量回放与发布运维：只读扫描、代次重建、追平、切换与回滚。"""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from datetime import UTC, datetime

from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.type_def import (
    ChangeOperation,
    MemoryUnit,
    NodeRef,
    SourceChange,
)
from jiuwen_memory.construction.unified_index.coordinator import UnifiedIndexCoordinator

logger = get_logger(__name__)


@dataclass
class MaintenanceReport:
    status: str
    generation: str = ""
    previous_generation: str = ""
    scopes: int = 0
    units: int = 0
    batches: int = 0
    applied: int = 0
    errors: list[str] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""
    details: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "generation": self.generation,
            "previous_generation": self.previous_generation,
            "scopes": self.scopes,
            "units": self.units,
            "batches": self.batches,
            "applied": self.applied,
            "errors": list(self.errors),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "details": dict(self.details),
        }


class UnifiedIndexMaintenance:
    """Offline/online rebuild driver. Failures keep the active generation readable."""

    def __init__(self, coordinator: UnifiedIndexCoordinator) -> None:
        self._coordinator = coordinator
        self._scopes_cache: list = []

    @property
    def coordinator(self) -> UnifiedIndexCoordinator:
        return self._coordinator

    def _scopes(self, domain_store) -> list:
        self._scopes_cache = list(domain_store.scopes())
        return list(self._scopes_cache)

    def _iter_units(self, domain_store, scope, batch_size: int):
        offset = 0
        while True:
            result = domain_store.list(scope, offset=offset, limit=batch_size)
            items = list(result.items)
            if not items:
                return
            yield items
            if len(items) < batch_size:
                return
            offset += len(items)

    def estimate(self, domain_store, *, batch_size: int = 500) -> dict:
        scopes = self._scopes(domain_store)
        total = 0
        for scope in scopes:
            for batch in self._iter_units(domain_store, scope, batch_size):
                total += len(batch)
        return {
            "scopes": len(scopes),
            "units": total,
            "batches": (total + max(1, batch_size) - 1) // max(1, batch_size),
            "active_generation": self._coordinator.index.generation,
            "mode": (
                "document"
                if hasattr(domain_store, "should_write_document")
                and domain_store.should_write_document()
                else "kv"
            ),
        }

    def _start_generation(self, domain_store, scopes: list) -> str:
        index = self._coordinator.index
        if hasattr(index, "begin_generation"):
            try:
                return index.begin_generation()
            except NotImplementedError:
                pass
        scope = scopes[0] if scopes else domain_store.scopes()[0]
        if hasattr(index, "start_generation"):
            return index.start_generation(scope)
        raise RuntimeError("relation index has no generation support")

    def _activate(self, generation: str, scopes: list) -> None:
        index = self._coordinator.index
        signature = inspect.signature(index.activate_generation)
        if "scope" in signature.parameters and scopes:
            index.activate_generation(generation, scopes[0])  # type: ignore[call-arg]
        else:
            index.activate_generation(generation)

    def _apply_units(self, units: list[MemoryUnit], generation: str) -> int:
        applied = 0
        for unit in units:
            revision, kind = self._coordinator._revision_for(unit, ChangeOperation.UPSERT)  # noqa: SLF001
            change = SourceChange(
                source=NodeRef(unit.scope, kind, unit.id),
                operation=ChangeOperation.UPSERT,
                revision=revision,
                idempotency_key=f"rebuild:{generation}:{unit.id}",
                payload=unit,
            )
            delta = self._coordinator._planner.plan(change)  # noqa: SLF001
            self._coordinator.index.apply_to(unit.scope, delta, generation=generation)
            applied += 1
        return applied

    def rebuild(
        self, domain_store, *, batch_size: int = 500, catch_up_rounds: int = 2
    ) -> MaintenanceReport:
        started = datetime.now(UTC).isoformat()
        report = MaintenanceReport(status="running", started_at=started)
        index = self._coordinator.index
        report.previous_generation = getattr(index, "generation", "")
        scopes = self._scopes(domain_store)
        report.scopes = len(scopes)
        try:
            generation = self._start_generation(domain_store, scopes)
            report.generation = generation
            for scope in scopes:
                for batch in self._iter_units(domain_store, scope, batch_size):
                    report.batches += 1
                    report.units += len(batch)
                    report.applied += self._apply_units(batch, generation)
            # Catch up with concurrent truth changes before publishing the new generation.
            for _ in range(max(0, catch_up_rounds)):
                seen = 0
                for scope in scopes:
                    for batch in self._iter_units(domain_store, scope, batch_size):
                        seen += len(batch)
                        self._apply_units(batch, generation)
                if seen == report.units:
                    break
                report.units = max(report.units, seen)
            self._activate(generation, scopes)
            try:
                report.details["sessions_refreshed"] = self._coordinator._session.refresh_all()  # noqa: SLF001
            except Exception as exc:  # noqa: BLE001 - session rebuild is observable but not fatal
                report.errors.append(f"session_refresh:{type(exc).__name__}")
            report.status = "activated"
        except Exception as exc:  # noqa: BLE001 - failed rebuild keeps the old generation
            report.status = "failed"
            report.errors.append(f"{type(exc).__name__}: {exc}")
            logger.warning(
                "unified index rebuild failed; active generation preserved: %s",
                type(exc).__name__,
            )
        report.finished_at = datetime.now(UTC).isoformat()
        return report

    def rollback(self, generation: str, *, scope=None) -> MaintenanceReport:
        index = self._coordinator.index
        previous = getattr(index, "generation", "")
        report = MaintenanceReport(
            status="running", previous_generation=previous, generation=generation,
            started_at=datetime.now(UTC).isoformat(),
        )
        try:
            if hasattr(index, "activate_generation"):
                signature = inspect.signature(index.activate_generation)
                if "scope" in signature.parameters:
                    target_scope = scope or getattr(index, "_last_scope", None)
                    if target_scope is None and self._scopes_cache:
                        target_scope = self._scopes_cache[0]
                    index.activate_generation(generation, target_scope)  # type: ignore[call-arg]
                else:
                    index.activate_generation(generation)
            report.status = "rolled_back"
        except Exception as exc:  # noqa: BLE001
            report.status = "failed"
            report.errors.append(f"{type(exc).__name__}: {exc}")
        report.finished_at = datetime.now(UTC).isoformat()
        return report

    def pending_replay(self) -> int:
        return self._coordinator.replay()

    def status(self) -> dict:
        index = self._coordinator.index
        return {
            "generation": getattr(index, "generation", ""),
            "pending": len(self._coordinator.pending),
            "stats": self._coordinator.stats.__dict__,
        }


__all__ = ["MaintenanceReport", "UnifiedIndexMaintenance"]
