# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded project-shared memory read by a trusted Local scene client."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace

from jiuwen_memory.common.type_def import Scope

SHARED_PROJECT_SEARCH_HEADER = "X-Jiuwen-Project-Shared-Memory"


def shared_project_scope(scope: Scope) -> Scope | None:
    """Return the project-shared Scope only for a concrete installation Scope."""
    if not scope.org or not scope.space:
        return None
    if not (scope.user or scope.agent or scope.session):
        return None
    return replace(scope, user="", agent="", session="")


def shared_project_filters(
    filters: dict | None, *, replace_project: bool = False,
) -> dict | None:
    """Bind the shared layer's empty document project without silent narrowing loss."""
    if filters is None:
        return {"system_metadata.project": {"eq": ""}}
    if not isinstance(filters, dict):
        return None
    shared = deepcopy(filters)
    project = shared.get("system_metadata.project")
    if project is None:
        shared["system_metadata.project"] = {"eq": ""}
        return shared
    if not isinstance(project, dict) or set(project) != {"eq"}:
        return None
    if not isinstance(project["eq"], str):
        return None
    if project["eq"] and not replace_project:
        return None
    shared["system_metadata.project"] = {"eq": ""}
    return shared


def merge_ranked_results(
    groups: list[list[dict]], top_k: int, *, id_key: str,
) -> list[dict]:
    """Merge already-ranked scopes by rank; cross-scope scores are not comparable."""
    merged: list[dict] = []
    seen: set[str] = set()
    position = 0
    while len(merged) < top_k and any(position < len(group) for group in groups):
        for group in groups:
            if position >= len(group):
                continue
            item = group[position]
            unit_id = str(item.get(id_key) or "")
            if unit_id and unit_id in seen:
                continue
            if unit_id:
                seen.add(unit_id)
            merged.append(item)
            if len(merged) >= top_k:
                break
        position += 1
    return merged
