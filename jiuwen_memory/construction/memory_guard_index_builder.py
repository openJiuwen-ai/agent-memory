# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""IndexBuilder 装饰器：memory_guard 判毒，wrap 在 privacy 之内（内层），即脱敏后执行 scan。

BLOCK 抛 ValidationError 不落盘；FLAG 写 system_metadata["memory_guard_verdict"]
（系统保留键，v1 = ALLOW + 审计标记，检索侧不消费）后照常落盘；OBSERVE 模式把 BLOCK
降级为 FLAG（灰度观察只记录不阻断）。详细设计见 F04 §12 / S10。
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.security.memory_guard.base import (
    GuardAction,
    GuardMode,
    GuardScanItem,
    GuardSeverity,
    GuardSourceClass,
    GuardVerdict,
    MemoryGuard,
)
from jiuwen_memory.common.trace import TraceLevel, trace_event
from jiuwen_memory.common.type_def import MemoryUnit
from jiuwen_memory.common.type_def.memory import ORIGIN_INFER, ORIGIN_KEY
from jiuwen_memory.construction.index_builder import (
    IndexBuilder,
    UnitCommitState,
    UnitCommitStatus,
    align_unit_receipts,
)
from jiuwen_memory.construction.message_role import message_role_of
from jiuwen_memory.storage.domain_store import DomainStore
from jiuwen_memory.storage.types import IndexRemoveMode, IndexWriteMode

if TYPE_CHECKING:
    from jiuwen_memory.construction.common import VectorProjectionSpec

# 固定文案——不泄露检测器内部信息
_BLOCK_MESSAGE = "content rejected by memory security policy"


def _counts(total: int) -> dict[str, Any]:
    """批级决策计数；键名与 GuardAction.name.lower() 对齐。"""
    return {
        "total": total,
        "allow": 0,
        "flag": 0,
        "block": 0,
        "severity": {s.name.lower(): 0 for s in GuardSeverity},
    }


def _tally(counts: dict[str, Any], verdict: GuardVerdict) -> None:
    """累加单条 verdict（有 findings 才计入严重度直方）。"""
    counts[verdict.action.name.lower()] += 1
    if verdict.findings:
        counts["severity"][verdict.severity.name.lower()] += 1


def _block_findings(verdict: GuardVerdict) -> dict[str, Any]:
    """无原值的 findings 摘要，供 BLOCK 归因 / observe 降级 trace。"""
    return {
        "detector": verdict.detector,
        "source_class": verdict.source_class,
        "findings": [
            {
                "rule_name": f.rule_name,
                "severity": f.severity.name,
                "categories": list(f.categories),
            }
            for f in verdict.findings
        ],
    }


def _trace_batch(counts: dict[str, Any], detector: str = "regex") -> None:
    """批级决策计数（simple 级，聚合计数无原值）。"""
    trace_event(
        "memory_guard",
        "scan_batch",
        {"detector": detector, **counts},
        level=TraceLevel.SIMPLE,
    )


def _trace_block(verdict: GuardVerdict) -> None:
    trace_event(
        "memory_guard",
        "block_finding",
        _block_findings(verdict),
        level=TraceLevel.DEBUG,
    )


def _trace_observe_downgrade(verdict: GuardVerdict) -> None:
    trace_event(
        "memory_guard",
        "observe_downgrade",
        {**_block_findings(verdict), "downgraded": True},
        level=TraceLevel.DEBUG,
    )


def _serialize(verdict: GuardVerdict) -> dict[str, Any]:
    """verdict → 纯数据（无原值），写 system_metadata["memory_guard_verdict"]。

    risk_score/status 与 finding 的 module/score 只在非默认值时输出。
    """
    data: dict[str, Any] = {
        "action": verdict.action.name,
        "severity": verdict.severity.name,
        "detector": verdict.detector,
        "detector_version": verdict.detector_version,
        "source_class": verdict.source_class,
        "findings": [
            {
                "rule_name": f.rule_name,
                "severity": f.severity.name,
                "categories": list(f.categories),
                **({"module": f.module} if f.module else {}),
                **({"score": f.score} if f.score else {}),
            }
            for f in verdict.findings
        ],
    }
    if verdict.risk_score is not None:
        data["risk_score"] = verdict.risk_score
    if verdict.status:
        data["status"] = verdict.status
    return data


# role → source_class（v1 固定映射，不支持配置覆盖）；未命中走 UNKNOWN（保守当不可信）。
# system/developer 视为可信源（与 USER 同级）。
_DEFAULT_ROLE_MAP: dict[str, GuardSourceClass] = {
    "user": GuardSourceClass.USER,
    "assistant": GuardSourceClass.AGENT_AUTHORED,
    "tool": GuardSourceClass.EXTERNAL_TOOL,
    "function": GuardSourceClass.EXTERNAL_TOOL,
    "system": GuardSourceClass.USER,
    "developer": GuardSourceClass.USER,
}


class MemoryGuardIndexBuilder(IndexBuilder):
    """判毒装饰器：wrap 在 privacy 之内（guard 内层、privacy 最外层），即脱敏后 scan。"""

    def __init__(
        self,
        delegate: IndexBuilder,
        guard: MemoryGuard,
        *,
        mode: GuardMode = GuardMode.ENFORCE,
    ) -> None:
        self._delegate, self._guard = delegate, guard
        self._mode = mode

    @property
    def delegate(self) -> IndexBuilder:
        return self._delegate

    def operator_type(self):
        return self._delegate.operator_type()

    def health(self) -> None:
        self._guard.health()
        self._delegate.health()

    def read_domain_store(self) -> DomainStore | None:
        return self._delegate.read_domain_store()

    def supports_grouped_build(self) -> bool:
        return self._delegate.supports_grouped_build()

    def projection_graph(self):
        return self._delegate.projection_graph()

    def vector_projection(self) -> VectorProjectionSpec | None:
        return self._delegate.vector_projection()

    def supported_write_modes(self) -> set[IndexWriteMode]:
        return self._delegate.supported_write_modes()

    def build(self, units: list[MemoryUnit], *, mode: IndexWriteMode = IndexWriteMode.ALL) -> None:
        """BLOCK 抛错 = 整批原子失败（先扫整批再调 delegate，抛错前无写入）。"""
        self._scan_units_strict(units)
        return self._delegate.build(units, mode=mode)

    def build_grouped(self, units: list[MemoryUnit]) -> list[UnitCommitStatus]:
        """阻断项 FAILED 回执（未尝试写入、可安全重试），其余落盘；按下标回填。"""
        statuses: list[UnitCommitStatus | None] = [None] * len(units)
        counts = _counts(len(units))
        detector = "regex"
        verdicts = self._scan_batch(units)
        allowed: list[MemoryUnit] = []
        allowed_pos: list[int] = []
        for position, (unit, verdict) in enumerate(zip(units, verdicts, strict=True)):
            _tally(counts, verdict)
            if verdict.detector:
                detector = verdict.detector
            if verdict.action == GuardAction.BLOCK:
                _trace_block(verdict)
                statuses[position] = UnitCommitStatus(
                    unit_id=unit.id,
                    state=UnitCommitState.FAILED,
                    error=ValidationError(_BLOCK_MESSAGE),
                )
            else:
                allowed.append(unit)
                allowed_pos.append(position)
        _trace_batch(counts, detector)
        if allowed:
            sub = align_unit_receipts(allowed, self._delegate.build_grouped(allowed))
            for position, status in zip(allowed_pos, sub, strict=True):
                statuses[position] = status
        return list(statuses)

    def update(self, units: list[MemoryUnit], *, mode: IndexWriteMode = IndexWriteMode.ALL) -> None:
        """所有 mode 都检测（投毒内容进检索索引也有风险，与 privacy 一致）。"""
        self._scan_units_strict(units)
        return self._delegate.update(units, mode=mode)

    def remove(
        self, units: list[MemoryUnit], *, mode: IndexRemoveMode = IndexRemoveMode.HARD
    ) -> None:
        # 删除不检测（不写入内容）
        return self._delegate.remove(units, mode=mode)

    def remove_with_scope(self, unit_ids: list[str], scope: Any) -> None:
        # 删除不检测
        return self._delegate.remove_with_scope(unit_ids, scope)

    def rebuild(self) -> None:
        # 重建不检测（从已检测真源重建）
        return self._delegate.rebuild()

    def _scan_units_strict(self, units: list[MemoryUnit]) -> None:
        """先扫整批再统一抛错；抛错前无写入。"""
        counts = _counts(len(units))
        detector = "regex"
        verdicts = self._scan_batch(units)
        blocked_verdicts: list[GuardVerdict] = []
        for verdict in verdicts:
            _tally(counts, verdict)
            if verdict.detector:
                detector = verdict.detector
            if verdict.action == GuardAction.BLOCK:
                blocked_verdicts.append(verdict)
        _trace_batch(counts, detector)
        for v in blocked_verdicts:
            _trace_block(v)
        if blocked_verdicts:
            raise ValidationError(_BLOCK_MESSAGE)

    def _scan_batch(self, units: list[MemoryUnit]) -> list[GuardVerdict]:
        """一次调 scan_batch，返回与 units 等长同序、已按 mode 降级并写 FLAG 的 verdict。"""
        items = [self._to_scan_item(u) for u in units]
        context = self._build_context(units)
        verdicts = self._guard.scan_batch(items, context=context)
        return [
            self._apply_mode_and_flag(v, u)
            for v, u in zip(verdicts, units, strict=True)
        ]

    def _to_scan_item(self, unit: MemoryUnit) -> GuardScanItem:
        return GuardScanItem(
            unit_id=unit.id,
            content=unit.content,
            source_class=self._map_source(unit),
            unit=unit,
        )

    def _build_context(self, units: list[MemoryUnit]) -> Any | None:
        """批级上下文；正则版恒 None，模型检测器（预留）从 message_store 拉会话消息。"""
        return None

    def _apply_mode_and_flag(self, verdict: GuardVerdict, unit: MemoryUnit) -> GuardVerdict:
        """按 mode 降级（observe 时 BLOCK→FLAG）+ FLAG 写 system_metadata。"""
        if self._mode == GuardMode.OBSERVE and verdict.action == GuardAction.BLOCK:
            _trace_observe_downgrade(verdict)
            verdict = replace(verdict, action=GuardAction.FLAG)
        if verdict.action == GuardAction.FLAG:
            unit.system_metadata["memory_guard_verdict"] = _serialize(verdict)
        return verdict

    def _map_source(self, unit: MemoryUnit) -> GuardSourceClass:
        # 派生记忆强制 AGENT_AUTHORED（先于 role，纵深防御）
        if unit.system_metadata.get(ORIGIN_KEY) == ORIGIN_INFER:
            return GuardSourceClass.AGENT_AUTHORED
        # 复用 message_role_of：优先 MESSAGE_ROLE_KEY、只读兼容旧 "role"，并做单行可打印
        # 消毒——与抽取/连续性检测同源，避免此处另读一份而漏掉旧 role 或把脏值当角色。
        role = message_role_of(unit)
        if role:
            mapped = _DEFAULT_ROLE_MAP.get(role)
            if mapped is not None:
                return mapped
        return GuardSourceClass.UNKNOWN
