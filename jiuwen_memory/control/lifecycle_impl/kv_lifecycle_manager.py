# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""最小实现：:class:`~control.lifecycle.LifecycleManager`。

非破坏式状态流转：把记忆单元在真源里改 ``lifecycle``（active→superseded/archived/
forgotten），不物理删除。``sweep`` 是**纯计算**——扫描到期（``t_invalid`` 已过）
的 active 单元和 superseded 旧版本，返回待执行的
:class:`~control.lifecycle.SweepTransition`，不改真源、不触碰检索索引；索引清理与
真源回写由 Engine/Governance 编排执行（见 ``MemoryEngine.sweep_expired``）。

真源读写数据源**文档分流**：注入 :class:`~storage.domain_store.DomainStore` 后，
``transition``/``supersede``/``sweep`` 按 ``domain_store.should_write_document()`` 分两路——
文档模式（write_document=true）经 DomainStore 走 ``md``+``shadow`` 真源（
``get``/``list`` 读 + ``update`` 回写 lifecycle，content 不变 → shadow 只覆写
unit_json + lifecycle 投影列，不碰 md）；非文档模式维持经注入的
:class:`~storage.kv.KVStore` 端口（``scopes()`` 跨 scope 扫描 + ``load_units``/
``list_units`` 读 + ``memory_key``/``dumps`` 回写，同 ``ForwardIndexBuilder``
模式——回写即正排本体，无检索索引需要拆分）。``domain_store=None`` 时退化为纯 KV
实现（向后兼容直构与测试）。
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime

from jiuwen_memory.common.errors import (
    ConflictError,
    NotFoundError,
    PolicyError,
    UnsupportedCapabilityError,
    ValidationError,
)
from jiuwen_memory.common.log import get_logger, scope_for_log
from jiuwen_memory.common.time_utils import as_utc
from jiuwen_memory.common.type_def import (
    LifecycleState,
    MemoryUnit,
    Scope,
    memory_key,
)
from jiuwen_memory.common.type_def.memory_codec import dumps
from jiuwen_memory.control.base import ControlOperatorType
from jiuwen_memory.control.lifecycle import (
    LifecycleManager,
    LifecycleProducer,
    SweepTransition,
)
from jiuwen_memory.control.policy import PolicyManager, PolicyProducer
from jiuwen_memory.storage.domain_store import DomainStore
from jiuwen_memory.storage.kv import KVStore, list_units, load_memory_unit, load_units
from jiuwen_memory.storage.store_manager import StoreManagerProducer, resolve_name

logger = get_logger(__name__)

_EXPIRED_ACTIVE_TARGET_KEY = "lifecycle.expired_active.target"
_SUPERSEDED_TARGET_KEY = "lifecycle.superseded.target"
_DEFAULT_SWEEP_TARGET = LifecycleState.FORGOTTEN
_POLICY_TARGETS = {
    LifecycleState.FORGOTTEN.value: LifecycleState.FORGOTTEN,
    LifecycleState.ARCHIVED.value: LifecycleState.ARCHIVED,
}


_ALLOWED_TRANSITIONS = {
    LifecycleState.ACTIVE: {
        LifecycleState.ACTIVE,
        LifecycleState.ARCHIVED,
        LifecycleState.FORGOTTEN,
        LifecycleState.SUPERSEDED,
    },
    LifecycleState.ARCHIVED: {
        LifecycleState.ARCHIVED,
        LifecycleState.FORGOTTEN,
    },
    LifecycleState.SUPERSEDED: {
        LifecycleState.SUPERSEDED,
        LifecycleState.FORGOTTEN,
    },
    LifecycleState.FORGOTTEN: {
        LifecycleState.FORGOTTEN,
    },
}


def _ensure_transition_allowed(
    current: LifecycleState, target: LifecycleState, unit_id: str
) -> None:
    if target not in _ALLOWED_TRANSITIONS[current]:
        raise ValidationError(
            f"invalid lifecycle transition for {unit_id!r}: {current.value} -> {target.value}"
        )


def _policy_target(policy: PolicyManager | None, key: str) -> LifecycleState:
    if policy is None:
        return _DEFAULT_SWEEP_TARGET
    raw = policy.get(key)
    if raw not in _POLICY_TARGETS:
        allowed = ", ".join(sorted(_POLICY_TARGETS))
        logger.warning(
            "Lifecycle.policy invalid target: key=%s value=%s allowed=%s",
            key,
            raw,
            allowed,
        )
        raise PolicyError(
            f"invalid lifecycle sweep target for {key!r}: {raw!r}; allowed: {allowed}"
        )
    return _POLICY_TARGETS[raw]


def _sweep_target(
    unit: MemoryUnit, now: datetime, policy: PolicyManager | None
) -> LifecycleState | None:
    if unit.lifecycle == LifecycleState.SUPERSEDED:
        return _policy_target(policy, _SUPERSEDED_TARGET_KEY)
    t_invalid = unit.temporal.t_invalid
    if (
        unit.lifecycle == LifecycleState.ACTIVE
        and t_invalid is not None
        and as_utc(t_invalid) < as_utc(now)
    ):
        return _policy_target(policy, _EXPIRED_ACTIVE_TARGET_KEY)
    return None


class KVLifecycleManager(LifecycleManager):
    """在真源上做非破坏式状态流转与到期清扫（文档分流，见模块 docstring）。"""

    def __init__(
        self,
        kv: KVStore,
        policy: PolicyManager | None = None,
        domain_store: DomainStore | None = None,
    ) -> None:
        self._kv = kv
        self._policy = policy
        self._domain_store = domain_store

    def operator_type(self) -> ControlOperatorType:
        return ControlOperatorType.LIFECYCLE

    def health(self) -> None:
        return None

    def _load_units(self, scope: Scope, unit_ids: list[str]) -> list[MemoryUnit]:
        """读真源 unit（文档分流）：文档模式经 DomainStore ``get``（分流到 shadow），
        非文档模式经 KV ``load_units``。transition/supersede 共用同一读入口——文档模式
        KV 恒空，漏掉分流会让 supersede 读空→NotFoundError（第三个入口，见 #261）。"""
        if self._domain_store is not None and self._domain_store.should_write_document():
            return self._domain_store.get(scope, unit_ids)
        return load_units(self._kv, scope, unit_ids)

    def _write_units(self, scope: Scope, units: list[MemoryUnit]) -> None:
        """回写正排本体：文档模式经 DomainStore（content 不变 → shadow 只覆写
        lifecycle 投影列），非文档模式 key=memory_key、value=dumps 回写 KV。"""
        if self._domain_store is not None and self._domain_store.should_write_document():
            self._domain_store.update(scope, units)
            return
        for unit in units:
            self._kv.update(scope, memory_key(unit.id), dumps(unit))

    def transition(
        self, scope: Scope, unit_ids: list[str], target: LifecycleState
    ) -> None:
        matches = self._load_units(scope, unit_ids)
        for unit in matches:
            _ensure_transition_allowed(unit.lifecycle, target, unit.id)
            unit.lifecycle = target
        if matches:
            self._write_units(scope, matches)
        logger.info(
            "Lifecycle.transition: scope=%s target=%s requested=%d matched=%d",
            scope_for_log(scope),
            target.value,
            len(unit_ids),
            len(matches),
        )

    def supports_atomic_forget(self, kv: KVStore) -> bool:
        if self._domain_store is not None and self._domain_store.should_write_document():
            return False
        return self._kv is kv and kv.supports_atomic_batch

    def forget_if_unchanged(
        self, scope: Scope, snapshots: dict[str, bytes],
    ) -> list[MemoryUnit]:
        if not self.supports_atomic_forget(self._kv):
            raise UnsupportedCapabilityError("dialogue_forget", "atomic_batch", "kv")
        units, writes = [], []
        for uid, snapshot in snapshots.items():
            key = memory_key(uid)
            try:
                raw = self._kv.get(scope, key)
            except NotFoundError as exc:
                raise ConflictError("memory_unit", uid, message="Forget target removed") from exc
            unit = load_memory_unit(raw, scope=scope, key=key)
            if (
                unit is None
                or unit.lifecycle is not LifecycleState.ACTIVE
                or dumps(unit) != snapshot
            ):
                raise ConflictError("memory_unit", uid, message="Forget target changed")
            units.append(unit)
            forgotten = replace(unit, lifecycle=LifecycleState.FORGOTTEN)
            writes.append((scope, key, raw, dumps(forgotten)))
        # 版本比较和写回在同一个后端原子操作中完成，任何冲突均不退索引。
        if not self._kv.compare_and_swap_many(writes):
            raise ConflictError(message="Forget targets changed during commit")
        return units

    def supersede(self, scope: Scope, unit_id: str, invalid_at: datetime) -> MemoryUnit:
        doc_mode = self._domain_store is not None and self._domain_store.should_write_document()
        key = memory_key(unit_id)
        raw: bytes | None = None
        if doc_mode:
            units = self._domain_store.get(scope, [unit_id])
            unit = units[0] if units else None
        else:
            try:
                raw = self._kv.get(scope, key)
            except NotFoundError:
                unit = None
            else:
                unit = load_memory_unit(raw, scope=scope, key=key)
        if unit is None:
            logger.warning(
                "Lifecycle.supersede missing unit: unit_id=%s scope=%s",
                unit_id,
                scope_for_log(scope),
            )
            raise NotFoundError("memory_unit", unit_id)
        # supersede 只能废止当前 ACTIVE 版本，禁止 SUPERSEDED -> SUPERSEDED 自环
        # （否则会覆写历史失效边界并放行从旧版分叉）；transition 仍保留同态幂等。
        if unit.lifecycle is not LifecycleState.ACTIVE:
            raise ValidationError(
                f"invalid lifecycle transition for {unit.id!r}: "
                f"{unit.lifecycle.value} -> {LifecycleState.SUPERSEDED.value}"
            )
        unit.lifecycle = LifecycleState.SUPERSEDED
        unit.temporal.t_invalid = invalid_at
        if doc_mode:
            self._domain_store.update(scope, [unit])
        else:
            new_raw = dumps(unit)
            try:
                exchanged = self._kv.compare_exchange(scope, key, raw, new_raw)
            except UnsupportedCapabilityError:
                logger.warning(
                    "Lifecycle.supersede compare_exchange unsupported, falling back to update: "
                    "unit_id=%s scope=%s",
                    unit_id,
                    scope_for_log(scope),
                )
                self._kv.update(scope, key, new_raw)
            else:
                if not exchanged:
                    raise ConflictError(
                        "memory_unit",
                        unit_id,
                        message=f"memory unit {unit_id!r} changed concurrently during supersede",
                    )
        logger.info(
            "Lifecycle.supersede: unit_id=%s scope=%s invalid_at=%s",
            unit_id,
            scope_for_log(scope),
            invalid_at,
        )
        return unit

    def _iter_scope_units(self) -> Iterator[tuple[Scope, MemoryUnit]]:
        """per-scope 流式枚举真源 unit：逐 scope 读完即释放，不物化全库。

        文档模式经 DomainStore.scopes()+list（分流 shadow，list 不筛 lifecycle 故含
        SUPERSEDED 旧版）；非文档模式经 KV scopes()+list_units。逐 scope yield 而非
        一次性物化全库，避免 sweep 全库驻留内存回归（issue #261 审查）。
        """
        if self._domain_store is not None and self._domain_store.should_write_document():
            for scope in self._domain_store.scopes():
                for unit in self._domain_store.list(scope, limit=1_000_000).items:
                    yield scope, unit
        else:
            for scope in self._kv.scopes():
                for unit in list_units(self._kv, scope, limit=1_000_000)[0]:
                    yield scope, unit

    def sweep(self) -> list[SweepTransition]:
        now = datetime.now(UTC)
        transitions: list[SweepTransition] = []
        for scope, unit in self._iter_scope_units():
            target = _sweep_target(unit, now, self._policy)
            if target is None:
                continue
            transitions.append(
                SweepTransition(
                    scope=scope,
                    unit_id=unit.id,
                    from_state=unit.lifecycle,
                    to_state=target,
                    unit=unit,
                )
            )
        transitions.sort(key=lambda t: t.unit_id)
        logger.info("Lifecycle.sweep: pending=%d", len(transitions))
        return transitions


# -- 注册到 LifecycleProducer（实现自注册，新增无需改 producer/build_kernel） -------- #


@LifecycleProducer.register("kv")
def _build(config):
    manager = StoreManagerProducer.resolve(config)
    return KVLifecycleManager(
        manager.kv(resolve_name(config, "kv_store")),
        PolicyProducer.dep(config, default="dict"),
        domain_store=manager.domain_store(resolve_name(config, "domain_store")),
    )
