"""评测仅替换当前演进器的原文上下文和候选来源处理，保留内核抽取与提交过程。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from evaluation.longmemeval.adapter import LONG_TURN_CONTEXT_KEY


class SourceObservationError(ValueError):
    """当前写入管线无法执行或验证 no-source 协议。"""


def _required_callable(target: Any, name: str):
    value = getattr(target, name, None)
    if not callable(value):
        raise SourceObservationError(f"no-source 所需方法不可用: {name}")
    return value


@contextmanager
def replace_method(instance: Any, name: str, replacement: Any) -> Iterator[None]:
    """还原实例原有的属性，避免用绑定方法永久遮蔽类方法。"""
    missing = object()
    previous = getattr(instance, "__dict__", {}).get(name, missing)
    setattr(instance, name, replacement)
    try:
        yield
    finally:
        if previous is missing:
            delattr(instance, name)
        else:
            setattr(instance, name, previous)


@contextmanager
def no_source_extraction(evolver: Any) -> Iterator[None]:
    from jiuwen_memory.common.type_def import MemoryUnit, Segment
    from jiuwen_memory.construction.base import ExtractContext
    from jiuwen_memory.construction.evolver_impl.orchestrating_evolver import (
        OrchestratingEvolver,
    )

    # 其他演进器自行落实来源策略，持久化后的校验对所有实现生效。
    if not isinstance(evolver, OrchestratingEvolver):
        yield
        return
    hook = "_evolve_extract"
    original = _required_callable(evolver, hook)
    if getattr(original, "__func__", None) is not _required_callable(OrchestratingEvolver, hook):
        # 子类或实例已经提供了独立实现，保留其语义。
        yield
        return
    prepare = _required_callable(evolver, "_prepare_extract_candidates")
    _required_callable(evolver, "_prepare_extract_context")

    def prepare_context(state):
        if state.procedural:
            return
        # 不读写历史原文，只提供同一长轮次的前文和本次准入结果。
        recent = []
        for unit in state.sources:
            text = str(unit.system_metadata.pop(LONG_TURN_CONTEXT_KEY, "")).strip()
            if text:
                recent.append(
                    MemoryUnit(
                        id=f"{unit.id}-sentence-context",
                        scope=unit.scope,
                        segments=[Segment(content=text, source=unit.source)],
                        temporal=unit.temporal,
                    )
                )
        if recent or state.appraisal is not None:
            state.context = ExtractContext(recent_originals=recent, appraisal=state.appraisal)

    def prepare_candidates(state):
        prepare(state)
        if state.procedural:
            return
        for unit in state.candidates:
            unit.system_metadata.pop("evidence", None)
            unit.source_ref = None
            unit.system_metadata["source_retained"] = "false"

    with (
        replace_method(evolver, "_prepare_extract_context", prepare_context),
        replace_method(evolver, "_prepare_extract_candidates", prepare_candidates),
    ):
        yield


def assert_no_source(
    message_store: Any, scope: Any, returned_units: list[Any], direct_ids: set[str]
) -> None:
    from jiuwen_memory.common.type_def import MESSAGES_KEY_PREFIX

    messages = message_store.scan(scope, prefix=MESSAGES_KEY_PREFIX)
    if not isinstance(messages, list):
        raise RuntimeError("no-source contract failed: invalid message_store scan result")
    if messages:
        raise RuntimeError(
            f"no-source contract failed: found {len(messages)} raw /messages entries"
        )
    for unit in returned_units:
        direct = unit.id in direct_ids and not getattr(unit, "provenance", None)
        if not direct and getattr(unit, "source_ref", None) is not None:
            raise RuntimeError(f"no-source contract failed: unit {unit.id} retained source_ref")
        metadata = getattr(unit, "system_metadata", {}) or {}
        if "evidence" in metadata:
            raise RuntimeError(f"no-source contract failed: unit {unit.id} retained evidence")
        # 原文直写不经过抽取器，无需由抽取器生成 source_retained 标记。
        if direct and "source_retained" not in metadata:
            continue
        if str(metadata.get("source_retained", "")).lower() != "false":
            raise RuntimeError(
                f"no-source contract failed: unit {unit.id} lacks source_retained=false"
            )
