# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""修订比较与幂等写入的共用规则（同版本同内容幂等，低版本不覆盖新值/墓碑）。"""

from __future__ import annotations

from jiuwen_memory.common.type_def.unified_index import (
    ApplyStatus,
    EdgeRecord,
    NodeRecord,
    RecordStatus,
)


def _same(existing: object, incoming: object) -> bool:
    return existing.to_dict() == incoming.to_dict()  # type: ignore[attr-defined]


def merge_record(existing, incoming):
    """Return ``(status, record_to_store, id)`` for a node/edge record.

    Identical revision + identical content is a duplicate; identical revision with
    different content is a conflict; lower revision is stale (a tombstone is never
    overwritten by a lower revision); higher revision is applied.
    """

    identity = _identity(incoming)
    if existing is None:
        return ApplyStatus.APPLIED, incoming, identity
    if incoming.revision < existing.revision:
        return ApplyStatus.STALE, existing, identity
    if incoming.revision == existing.revision:
        if _same(existing, incoming):
            return ApplyStatus.DUPLICATE, existing, identity
        return ApplyStatus.CONFLICT, existing, identity
    # Higher revision always wins. An old active record can be revived by a higher
    # revision only after an explicit tombstone, never by a lower one.
    if existing.status is RecordStatus.TOMBSTONE and incoming.status is RecordStatus.ACTIVE:
        return ApplyStatus.APPLIED, incoming, identity
    return ApplyStatus.APPLIED, incoming, identity


def _identity(record: NodeRecord | EdgeRecord) -> str:
    return record.ref.stable_id()


__all__ = ["merge_record"]
