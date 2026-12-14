# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Dedup 批量召回的通用实现辅助（上下文实现 + 真源 KV 批量读取）。"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from jiuwen_memory.common.errors import NotFoundError
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.type_def import MemoryUnit, Scope, memory_key
from jiuwen_memory.construction.dedup import DedupBatchContext
from jiuwen_memory.storage.kv import KVStore, load_memory_unit, load_units

logger = get_logger(__name__)


class BasicDedupBatchContext(DedupBatchContext):
    """仅携带初次批量召回结果的基础上下文实现（不支持内存同批 peer 复核）。"""

    def __init__(
        self,
        initial_hits: list[list[tuple[MemoryUnit, float]]],
        *,
        top_k: int = 5,
    ) -> None:
        self._initial_hits = initial_hits
        self._top_k = top_k

    @property
    def initial_hits(self) -> list[list[tuple[MemoryUnit, float]]]:
        return self._initial_hits

    @property
    def top_k(self) -> int:
        return self._top_k


def load_units_batch(
    kv: KVStore,
    scope: Scope,
    unit_ids: Sequence[str],
    *,
    fallback_load: Callable[[str, Scope], MemoryUnit | None] | None = None,
) -> dict[str, MemoryUnit]:
    """批量从 KV 真源加载 MemoryUnit：优先单次 mget，缺失项按作用域回退。"""
    unique_ids = list(dict.fromkeys(unit_ids))
    if not unique_ids:
        return {}
    loaded: dict[str, MemoryUnit] = {}
    try:
        keys = [memory_key(uid) for uid in unique_ids]
        try:
            raw_values = kv.mget(scope, keys)
            if len(raw_values) == len(keys):
                for key, raw in zip(keys, raw_values):
                    unit = load_memory_unit(raw, scope=scope, key=key)
                    if unit is not None:
                        loaded.setdefault(unit.id, unit)
                return loaded
        except NotFoundError:
            pass
        for unit in load_units(kv, scope, unique_ids):
            loaded.setdefault(unit.id, unit)
        missing = [uid for uid in unique_ids if uid not in loaded]
        if missing:
            try:
                for candidate_scope in kv.scopes():
                    if not missing:
                        break
                    if candidate_scope == scope:
                        continue
                    for unit in load_units(kv, candidate_scope, missing):
                        loaded.setdefault(unit.id, unit)
                    missing = [uid for uid in missing if uid not in loaded]
            except Exception:
                logger.warning(
                    "Dedup.load_units_batch: cross-scope fallback skipped for %d ids",
                    len(missing),
                )
        return loaded
    except Exception:
        logger.warning(
            "Dedup.load_units_batch: batch load failed for %d ids, falling back",
            len(unique_ids),
        )
        if fallback_load is None:
            return loaded
        for uid in unique_ids:
            unit = fallback_load(uid, scope)
            if unit is not None:
                loaded[uid] = unit
        return loaded
