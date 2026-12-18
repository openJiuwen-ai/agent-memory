# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Ordered evidence pack with source verification, de-duplication and token budget."""

from __future__ import annotations

import hashlib
from typing import Any

from jiuwen_memory.common.type_def import (
    MESSAGE_ROLE_KEY,
    EvidencePack,
    EvidencePackItem,
    ScoredMemoryUnit,
)

_DEFAULT_TOKEN_BUDGET = 2048
_NATIVE_RESERVE_RATIO = 0.2


def _estimate_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4)


def _speaker(unit: Any) -> str:
    raw = unit.system_metadata.get(MESSAGE_ROLE_KEY) or unit.system_metadata.get("speaker") or ""
    return str(raw)


def _source_refs(unit: Any) -> tuple[str, ...]:
    refs: list[str] = []
    if unit.source_ref:
        refs.append(str(unit.source_ref))
    refs.extend(str(item) for item in unit.provenance)
    turn_id = unit.system_metadata.get("turn_id")
    if turn_id:
        refs.append(f"turn:{turn_id}:rev{unit.system_metadata.get('revision', 1)}")
    return tuple(dict.fromkeys(refs))


class EvidencePacker:
    def __init__(self, config: Any) -> None:
        self._config = config

    def build(
        self,
        scope: Any,
        query: Any,
        final: list[ScoredMemoryUnit],
        *,
        readback: Any | None = None,
        snapshot_version: str = "",
    ) -> EvidencePack:
        budget = getattr(query, "max_tokens", None)
        token_budget = (
            int(budget)
            if isinstance(budget, int) and budget > 0
            else _DEFAULT_TOKEN_BUDGET
        )
        native_reserve = int(token_budget * _NATIVE_RESERVE_RATIO)
        pack_budget = max(0, token_budget - native_reserve)
        if not final:
            return EvidencePack(
                items=(), token_budget=token_budget, used_tokens=0,
                native_reserve_tokens=native_reserve, complete=True,
                snapshot_version=snapshot_version,
            )
        verified: dict[str, Any] = {}
        changed = False
        if callable(readback):
            ids = list(dict.fromkeys(candidate.unit_id for candidate in final))
            try:
                units = list(readback(scope, ids))
            except Exception:  # noqa: BLE001 - unverifiable sources are never claimed complete
                units = []
                changed = True
            for unit in units:
                verified[unit.id] = unit
            missing = [unit_id for unit_id in ids if unit_id not in verified]
            for unit_id in missing:
                candidate = next((c for c in final if c.unit_id == unit_id), None)
                if candidate is None:
                    continue
                try:
                    extra = list(readback(candidate.unit.scope, [unit_id]))
                except Exception:  # noqa: BLE001
                    extra = []
                if len(extra) == 1:
                    verified[unit_id] = extra[0]
                else:
                    changed = True
        items: list[EvidencePackItem] = []
        used = 0
        seen: set[tuple[str, str]] = set()
        reason = ""
        for candidate in final:
            unit = candidate.unit
            if callable(readback):
                current = verified.get(unit.id)
                if current is None:
                    changed = True
                    continue
                if current.content != unit.content:
                    changed = True
                    continue
            digest = hashlib.sha256(unit.content.encode()).hexdigest()
            key = (unit.id, digest)
            if key in seen:
                continue
            seen.add(key)
            tokens = _estimate_tokens(unit.content)
            if used + tokens > pack_budget:
                reason = "budget"
                break
            used += tokens
            items.append(EvidencePackItem(
                rank=len(items) + 1,
                memory_id=unit.id,
                content=unit.content,
                speaker=_speaker(unit),
                source_refs=_source_refs(unit),
                strategy="",
                tokens=tokens,
            ))
        if changed:
            reason = "source_changed"
        complete = not changed and reason != "budget"
        return EvidencePack(
            items=tuple(items),
            token_budget=token_budget,
            used_tokens=used,
            native_reserve_tokens=native_reserve,
            complete=complete,
            reason=reason,
            snapshot_version=snapshot_version,
        )


__all__ = ["EvidencePacker"]
