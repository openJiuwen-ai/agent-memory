"""Scope boundaries for private staging, authorized routing and scoped cleanup."""

from __future__ import annotations

from dataclasses import asdict

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.security.storage_sec.privacy.manifest import _json
from jiuwen_memory.common.type_def import Scope


def _scope(scope: Scope) -> str:
    return _json(asdict(scope))


def check_relocation(source: Scope, target: Scope) -> None:
    if target.org != source.org:
        raise ValidationError("privacy routing cannot cross organizations")


def matches_scope(actual: dict, selected: dict) -> bool:
    """Only nonempty dimensions selected by discard_scope constrain cleanup."""
    return all(actual[key] == value for key, value in selected.items())
