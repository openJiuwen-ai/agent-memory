# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""IndexBuilder 可选包装：在原有真实索引写入成功后维护统一关系索引。

索引失败不伪造主写失败：错误进入协调器待重放队列。关闭配置时本包装器不会装配，
因此旧链路的调用次数与结果不变。
"""

from __future__ import annotations

from jiuwen_memory.common.type_def import ChangeOperation, MemoryUnit, Scope
from jiuwen_memory.construction.index_builder import (
    IndexBuilder,
    UnitCommitState,
    UnitCommitStatus,
)
from jiuwen_memory.storage.domain_store import DomainStore
from jiuwen_memory.storage.types import IndexRemoveMode, IndexWriteMode

from .coordinator import UnifiedIndexCoordinator


class UnifiedIndexBuilder(IndexBuilder):
    def __init__(self, delegate: IndexBuilder, coordinator: UnifiedIndexCoordinator) -> None:
        self._delegate = delegate
        self._coordinator = coordinator

    @property
    def delegate(self) -> IndexBuilder:
        return self._delegate

    @property
    def coordinator(self) -> UnifiedIndexCoordinator:
        return self._coordinator

    def operator_type(self):
        return self._delegate.operator_type()

    def health(self) -> None:
        self._delegate.health()
        self._coordinator.index.health()

    def read_domain_store(self) -> DomainStore | None:
        return self._delegate.read_domain_store()

    def vector_projection(self):
        return self._delegate.vector_projection()

    def projection_graph(self):
        return self._delegate.projection_graph()

    def supports_grouped_build(self) -> bool:
        return self._delegate.supports_grouped_build()

    @staticmethod
    def _indexable(mode: IndexWriteMode) -> bool:
        return mode in {IndexWriteMode.ALL, IndexWriteMode.RETRIEVAL_ONLY}

    def build_grouped(self, units: list[MemoryUnit]) -> list[UnitCommitStatus]:
        statuses = self._delegate.build_grouped(units)
        for unit, status in zip(units, statuses):
            if status.state is UnitCommitState.COMMITTED:
                self._coordinator.apply_unit(unit)
        return statuses

    def build(self, units, *, mode=IndexWriteMode.ALL) -> None:
        self._delegate.build(units, mode=mode)
        if self._indexable(mode):
            self._coordinator.apply_units(units)

    def update(self, units, *, mode=IndexWriteMode.ALL) -> None:
        self._delegate.update(units, mode=mode)
        if self._indexable(mode):
            self._coordinator.apply_units(units)

    def remove(self, units, *, mode=IndexRemoveMode.HARD) -> None:
        self._delegate.remove(units, mode=mode)
        # Withdrawal is not an ablation switch: always apply the tombstone even
        # when a build switch is off or the index is rolled back.
        self._coordinator.apply_units(units, operation=ChangeOperation.DELETE)

    def remove_with_scope(self, unit_ids: list[str], scope: Scope) -> None:
        self._delegate.remove_with_scope(unit_ids, scope)
        self._coordinator.remove_refs(unit_ids, scope)

    def rebuild(self) -> None:
        self._delegate.rebuild()
        # A full rebuild is driven by control/maintenance code which can enumerate
        # the truth store; this wrapper only records the request for observability.
        reader = self._delegate.read_domain_store()
        units: list[MemoryUnit] = []
        if reader is not None:
            try:
                for scope in reader.scopes():
                    units.extend(reader.list(scope, offset=0, limit=10_000)[0])
            except Exception:  # noqa: BLE001 - delegated truth plugins may not support scan
                units = []
        if units:
            self._coordinator.rebuild(units)


__all__ = ["UnifiedIndexBuilder"]
