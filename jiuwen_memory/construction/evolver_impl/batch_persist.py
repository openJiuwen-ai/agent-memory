# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Evolver 纯 ADD 批内缓冲与同批 peer 内存复核辅助（OrchestratingEvolver / DynamicEvolver 共用）。

设计边界：
- 仅缓冲全新、无取代/更新依赖的纯 ``ADD`` 单元，末尾或遇改写（``UPDATE`` / ``SUPERSEDE`` /
  ``older`` / 幂等重试）前统一经 :meth:`IndexBuilder.build_grouped` 一次性刷盘；
- 所有改写操作均在刷出已缓冲纯 ``ADD`` 后走既有成熟单条路径，再将最新状态写回 ``peer_units``
  供后续候选继续免远端 RPC 的内存 peer 复核；
- 刷盘严格消费 ``UnitCommitStatus`` 三态（不支持 ``build_grouped`` 的第三方构建器按单条回退并
  保守将报错项标为 ``UNKNOWN``），正排 ``COMMITTED`` 保留并记来源，未确认项精确裁剪且不吞错。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import NamedTuple

from jiuwen_memory.common.errors import ConflictError
from jiuwen_memory.common.ingest_cancellation import report_ingest_created
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.type_def import MemoryUnit
from jiuwen_memory.construction.dedup import (
    DedupBatchContext,
    is_dedup_isolated,
    sort_dedup_hits,
)
from jiuwen_memory.construction.evolver import EvolveResult
from jiuwen_memory.construction.index_builder import (
    IndexBuilder,
    UnitCommitState,
    align_unit_receipts,
)

logger = get_logger(__name__)


class UnitKey(NamedTuple):
    """记忆单元的全维身份键：Scope 五元组 + 单元 id，用于批内缓冲与 peer 复核键。"""

    org: str
    space: str
    user: str
    agent: str
    session: str
    unit_id: str


def unit_key(unit: MemoryUnit) -> UnitKey:
    scope = unit.scope
    return UnitKey(
        scope.org, scope.space, scope.user, scope.agent, scope.session, unit.id
    )


def _same_fact_identity(left: MemoryUnit, right: MemoryUnit) -> bool:
    return (
        left.content == right.content
        and left.source_ref == right.source_ref
        and left.temporal.t_message == right.temporal.t_message
    )


def validate_candidate_id_conflicts(
    candidates: Sequence[MemoryUnit],
    existing_snapshot: dict[UnitKey, MemoryUnit],
) -> None:
    """在任何写入之前预检候选 ID 复用冲突（与真源快照及批内同 ID 比对）。"""
    seen_in_batch: dict[UnitKey, MemoryUnit] = {}
    for candidate in candidates:
        key = unit_key(candidate)
        stored = existing_snapshot.get(key)
        if stored is not None and not _same_fact_identity(stored, candidate):
            raise ConflictError("memory", candidate.id, "candidate id reused for another fact")
        prev = seen_in_batch.get(key)
        if prev is not None and not _same_fact_identity(prev, candidate):
            raise ConflictError("memory", candidate.id, "candidate id reused for another fact")
        seen_in_batch.setdefault(key, candidate)


@dataclass
class PendingAddEntry:
    """批内尚未刷盘的全新无依赖纯 ADD 单元及其来源列表。"""

    unit: MemoryUnit
    provenances: list[list[str]] = field(default_factory=list)


class BatchPersistState:
    """批内纯 ADD 缓冲与同批 peer 复核池（无延迟更新/取代状态机）。"""

    def __init__(
        self,
        batch_ctx: DedupBatchContext,
        initial_hits: dict[UnitKey, list[tuple[MemoryUnit, float]]],
        existing_snapshot: dict[UnitKey, MemoryUnit] | None = None,
    ) -> None:
        self.batch_ctx = batch_ctx
        self.initial_hits = initial_hits
        self.existing_snapshot: dict[UnitKey, MemoryUnit] = dict(existing_snapshot or {})
        self.pending_adds: dict[UnitKey, PendingAddEntry] = {}
        self.peer_units: dict[UnitKey, MemoryUnit] = {}

    def get_latest(self, unit: MemoryUnit) -> MemoryUnit | None:
        return self.peer_units.get(unit_key(unit))

    def can_buffer_add(self, unit: MemoryUnit) -> bool:
        """仅全新且未在本批出现过、也不在真源快照中的纯 ADD 允许入缓冲。"""
        key = unit_key(unit)
        return (
            key not in self.existing_snapshot
            and key not in self.pending_adds
            and key not in self.peer_units
        )

    def add_pending(self, unit: MemoryUnit, provenance: list[str]) -> MemoryUnit:
        key = unit_key(unit)
        self.pending_adds[key] = PendingAddEntry(
            unit=unit,
            provenances=[list(provenance)],
        )
        self.peer_units[key] = unit
        return unit

    def record_peer(self, unit: MemoryUnit) -> None:
        """同步原单条路径写入/更新/取代后的单元至 peer 池，供后续候选免 RPC 复核。"""
        self.peer_units[unit_key(unit)] = unit

    def merge_recheck_hits(
        self, candidate: MemoryUnit
    ) -> list[tuple[MemoryUnit, float]] | None:
        """比对同批 peer；无命中返回 None（跳过复判），有命中则与初查归并排序。"""
        if not self.peer_units:
            return None
        peer_hits = self.batch_ctx.recall_peers(
            candidate, list(self.peer_units.values())
        )
        if not peer_hits:
            return None
        merged: dict[UnitKey, tuple[MemoryUnit, float]] = {}
        for unit, score in self.initial_hits.get(unit_key(candidate), ()):
            key = unit_key(unit)
            if key in self.peer_units:
                continue
            if is_dedup_isolated(candidate, unit):
                continue
            merged[key] = (unit, score)
        for unit, score in peer_hits:
            if is_dedup_isolated(candidate, unit):
                continue
            key = unit_key(unit)
            prev = merged.get(key)
            if prev is None or score > prev[1]:
                merged[key] = (unit, score)
        if not merged:
            return None
        ordered = sort_dedup_hits(merged.values())
        return ordered[: self.batch_ctx.top_k] if self.batch_ctx.top_k > 0 else ordered


def _execute_build_batch(
    index: IndexBuilder,
    units: list[MemoryUnit],
) -> tuple[set[UnitKey], set[UnitKey], Exception | None]:
    """优先走 ``build_grouped`` 获取逐条回执；非分组插件按单条回退并保守将报错项标为 UNKNOWN。"""
    committed: set[UnitKey] = set()
    unknown: set[UnitKey] = set()
    first_error: Exception | None = None

    if index.supports_grouped_build():
        try:
            raw_statuses = index.build_grouped(units)
            aligned = align_unit_receipts(units, raw_statuses)
        except Exception as exc:  # noqa: BLE001 —— 包装层未返回合法回执时按未知提交保留现场
            return set(), {unit_key(unit) for unit in units}, exc
        for unit, status in zip(units, aligned):
            key = unit_key(unit)
            if status.state is UnitCommitState.COMMITTED:
                committed.add(key)
                if status.error is not None and first_error is None:
                    first_error = status.error
            elif status.state is UnitCommitState.UNKNOWN:
                unknown.add(key)
                if first_error is None:
                    first_error = status.error or RuntimeError(
                        f"unit {unit.id} commit status unknown"
                    )
            else:
                if first_error is None:
                    first_error = status.error or RuntimeError(
                        f"unit {unit.id} commit failed"
                    )
        return committed, unknown, first_error

    for unit in units:
        key = unit_key(unit)
        try:
            index.build([unit])
        except Exception as exc:  # noqa: BLE001 —— 非 grouped 异常保守标 UNKNOWN
            unknown.add(key)
            first_error = exc
            break
        committed.add(key)
    return committed, unknown, first_error


def _prune_unpersisted_adds(
    result: EvolveResult,
    unpersisted_keys: set[UnitKey],
) -> None:
    """按完整 UnitKey 从 result.created_units / created_ids 精确裁剪本次未确认落盘的新增项。"""
    if not unpersisted_keys:
        return
    aligned_created = [unit.id for unit in result.created_units] == result.created_ids
    result.created_units = [
        unit for unit in result.created_units if unit_key(unit) not in unpersisted_keys
    ]
    if aligned_created:
        result.created_ids = [unit.id for unit in result.created_units]
        return
    kept_ids = {unit.id for unit in result.created_units}
    drop_ids = {key.unit_id for key in unpersisted_keys} - kept_ids
    result.created_ids = [uid for uid in result.created_ids if uid not in drop_ids]


def flush_batch_persist_state(
    batch_state: BatchPersistState,
    result: EvolveResult,
    index: IndexBuilder,
    *,
    mark_persist_started: Callable[[], None],
    record_source: Callable[[str, list[str]], None],
) -> None:
    """一次性刷出批内已缓冲的全新纯 ADD，按逐条回执记来源并在失败时精确裁剪未落盘项。"""
    if not batch_state.pending_adds:
        return
    entries = list(batch_state.pending_adds.values())
    batch_state.pending_adds.clear()
    units = [entry.unit for entry in entries]

    mark_persist_started()
    committed_keys, unknown_keys, first_error = _execute_build_batch(index, units)
    report_ingest_created(unit for unit in units if unit_key(unit) in committed_keys)

    for entry in entries:
        key = unit_key(entry.unit)
        if key in committed_keys:
            for prov in entry.provenances:
                record_source(entry.unit.id, prov)

    if first_error is not None:
        unpersisted_keys: set[UnitKey] = set()
        for entry in entries:
            key = unit_key(entry.unit)
            if key not in committed_keys:
                unpersisted_keys.add(key)
        for key in unpersisted_keys:
            batch_state.peer_units.pop(key, None)
        if unknown_keys:
            logger.warning(
                "Evolver._flush_pending_adds: units left with UNKNOWN commit status "
                "(omitted from result; reconciliation required): %s",
                [key.unit_id for key in unknown_keys],
            )
        _prune_unpersisted_adds(result, unpersisted_keys)
        raise first_error
