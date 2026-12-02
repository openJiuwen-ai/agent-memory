# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read a complete stored authorization scope without broadening it through defaults."""

from dataclasses import fields

from jiuwen_memory.common.errors import BackendError
from jiuwen_memory.common.type_def import Scope

_SCOPE_FIELDS = frozenset(field.name for field in fields(Scope))


def stored_scope(value: object) -> Scope:
    if (
        not isinstance(value, dict)
        or value.keys() != _SCOPE_FIELDS
        or not all(isinstance(item, str) for item in value.values())
    ):
        raise BackendError("invalid stored authorization scope")
    return Scope(**value)
