# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared project binding and document defaults for independent memory scenes."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

from jiuwen_memory_adapter.jiuwenswarm.memory_scene import MemorySceneContext

logger = logging.getLogger(__name__)
RECALL_TIMEOUT = 5.0
DEFAULT_INJECT_MAX_ITEMS = 20
DEFAULT_INJECT_MAX_CHARS = 2000
_IS_CREDENTIAL_FILTER_FIELD = "system_metadata.is_credential"


@runtime_checkable
class ProjectSharedSearchClient(Protocol):
    def supports_project_shared_search(self) -> bool:
        ...

    async def search_project_shared(
        self,
        query: str,
        scope: Any,
        *,
        top_k: int = 10,
        filters: dict | None = None,
    ) -> list[dict]:
        ...


@runtime_checkable
class WorkPrefetchClient(Protocol):
    def supports_work_prefetch_policy(self) -> bool:
        ...

    async def search_work_prefetch_default(
        self, query: str, scope: Any, *, filters: dict,
    ) -> list[dict]:
        ...


def supports_project_shared_search(client: object) -> bool:
    return (
        isinstance(client, ProjectSharedSearchClient)
        and client.supports_project_shared_search() is True
    )


def is_credential_true_value(value: object) -> bool:
    """判断过滤或命中值是否表示凭据真值（兼容 bool True 与大小写不敏感 'true'）。"""
    return value is True or (isinstance(value, str) and value.strip().lower() == "true")


def is_credential_item(item: object) -> bool:
    """判断检索/读取命中字典是否标记为凭据（避免字符串 'false' 等非真值误判）。"""
    return isinstance(item, Mapping) and is_credential_true_value(item.get("is_credential"))


def _matches_credential_true(filters: Mapping[str, Any] | None) -> bool:
    """判断过滤条件是否等价于显式匹配凭据（is_credential == true）。"""
    if not isinstance(filters, Mapping) or len(filters) != 1:
        return False
    if "OR" in filters and isinstance(filters["OR"], list) and filters["OR"]:
        return any(
            isinstance(child, Mapping) and _matches_credential_true(child)
            for child in filters["OR"]
        )
    if _IS_CREDENTIAL_FILTER_FIELD not in filters:
        return False
    clause = filters[_IS_CREDENTIAL_FILTER_FIELD]
    if isinstance(clause, Mapping):
        if "eq" in clause:
            return is_credential_true_value(clause.get("eq"))
        if "in" in clause and isinstance(clause.get("in"), (list, tuple, set)):
            return any(is_credential_true_value(item) for item in clause["in"])
        return False
    return is_credential_true_value(clause)


def _excludes_credentials(filters: Mapping[str, Any] | None) -> bool:
    """判断过滤条件是否显式排除了凭据（支持扁平 ne/not_in 及嵌套 AND/OR/NOT）。"""
    if not isinstance(filters, Mapping):
        return False
    if "AND" in filters and isinstance(filters["AND"], list):
        if any(
            isinstance(child, Mapping) and _excludes_credentials(child)
            for child in filters["AND"]
        ):
            return True
    if "OR" in filters and isinstance(filters["OR"], list) and filters["OR"]:
        if all(
            isinstance(child, Mapping) and _excludes_credentials(child)
            for child in filters["OR"]
        ):
            return True
    if "NOT" in filters and isinstance(filters["NOT"], Mapping):
        if _matches_credential_true(filters["NOT"]):
            return True
    clause = filters.get(_IS_CREDENTIAL_FILTER_FIELD)
    if not isinstance(clause, Mapping):
        return False
    if "ne" in clause and is_credential_true_value(clause.get("ne")):
        return True
    if "not_in" in clause and isinstance(clause.get("not_in"), (list, tuple, set)):
        return any(is_credential_true_value(item) for item in clause["not_in"])
    return False


def tail_within_budget(
    items: Sequence[Mapping[str, Any]],
    *,
    max_items: int = DEFAULT_INJECT_MAX_ITEMS,
    max_chars: int = DEFAULT_INJECT_MAX_CHARS,
) -> list[dict[str, Any]]:
    """Keep the newest non-credential items within item and character budgets."""
    safe_items = [
        dict(item)
        for item in items or ()
        if isinstance(item, Mapping) and item.get("content") and not is_credential_item(item)
    ]
    kept: list[dict[str, Any]] = []
    used = 0
    for item in reversed(safe_items):
        size = len(str(item.get("content", "")))
        if len(kept) >= max_items:
            break
        if used + size > max_chars:
            continue
        kept.append(item)
        used += size
    kept.reverse()
    return kept


def is_project_basename(project: object) -> bool:
    """Return whether a project is a single non-empty directory key."""
    return (
        isinstance(project, str) and project not in {"", ".", ".."}
        and not any(c in project for c in "/\\\x00")
    )


class BaseDocumentScene:
    """Reuse document mechanics without inheriting another scene's tools or policy."""

    def __init__(self, project: str) -> None:
        if not is_project_basename(project):
            raise ValueError("Document memory requires a project basename")
        self.project = project

    @staticmethod
    def sdk_config_overrides() -> dict[str, Any]:
        """Require document writes after loading the SDK baseline."""
        return {"globals": {"write_document": True}}

    def resolve_project(self, _options: Mapping[str, Any]) -> str:
        """Use the host-bound project for every turn."""
        return self.project

    @staticmethod
    async def search_memory_client(
        client,
        query,
        scope,
        *,
        top_k,
        filters,
        include_project_shared=False,
        work_prefetch_default=False,
    ):
        """Preserve shared scope first. A failed policy request is never retried here."""
        if include_project_shared and supports_project_shared_search(client):
            return await client.search_project_shared(
                query, scope, top_k=top_k, filters=filters,
            )
        if work_prefetch_default:
            supports = getattr(client, "supports_work_prefetch_policy", None)
            if callable(supports) and supports() is True:
                if not isinstance(client, WorkPrefetchClient):
                    raise NotImplementedError("Missing Work prefetch policy implementation")
                return await client.search_work_prefetch_default(query, scope, filters=filters)
        return await client.search(query, scope, top_k=top_k, filters=filters)

    @classmethod
    async def search_project_memory(
        cls,
        context,
        query,
        *,
        top_k,
        filters,
        project,
        include_project_shared=False,
    ):
        """Keep ordinary search semantics while adding an authenticated project recall."""
        exclude_credentials = _excludes_credentials(filters)
        supplement = cls.project_recall(
            context,
            query,
            project,
            top_k=top_k,
            exclude_credentials=exclude_credentials,
        )
        ordinary = cls.search_memory_client(
            context.client,
            query,
            context.scope,
            top_k=top_k,
            filters=filters,
            include_project_shared=include_project_shared,
        )
        if supplement is None:
            hits = await ordinary
            if exclude_credentials:
                hits = [hit for hit in hits if not is_credential_item(hit)]
            return hits[:top_k]
        primary, shared = await asyncio.gather(ordinary, supplement)
        ranked = sorted([*primary, *shared], key=lambda hit: hit.get("score") or 0, reverse=True)
        unique = {}
        for hit in ranked:
            if exclude_credentials and is_credential_item(hit):
                continue
            unique.setdefault(hit["content"], hit)
        return list(unique.values())[:top_k]

    @classmethod
    def project_recall(
        cls,
        context: MemorySceneContext,
        query: str,
        project: str,
        *,
        top_k: int,
        exclude_credentials: bool = False,
    ):
        """Return the optional recall for the host-bound project."""
        coordinates = context.collective or {}
        if not project or coordinates.get("project") != project or coordinates.get("team"):
            return None
        if context.scope.session or not isinstance(query, str):
            return None
        query = context.prepare(query)
        if not query.strip():
            return None
        return cls._search_collective_project(
            context,
            query,
            project,
            top_k=top_k,
            exclude_credentials=exclude_credentials,
        )

    @classmethod
    async def _search_collective_project(
        cls,
        context: MemorySceneContext,
        query: str,
        project: str,
        *,
        top_k: int,
        exclude_credentials: bool = False,
    ):
        filters: dict[str, Any] = {
            "system_metadata.collective_destination": {"eq": "project"},
            "system_metadata.memory_class": {"ne": "daily_memory"},
        }
        if exclude_credentials:
            filters[_IS_CREDENTIAL_FILTER_FIELD] = {"ne": "true"}
        with context.client.collective_request({"project": project}):
            hits = await context.client.search(query, context.scope, top_k=top_k, filters=filters)
        if exclude_credentials:
            return [hit for hit in hits if not is_credential_item(hit)]
        return hits

    @classmethod
    async def prefetch_with_profile(cls, client: Any, scope: Any, *recalls: Any) -> list:
        profile = cls.bounded_recall(client.read_md_file("USER.md", scope, target="profile"))
        return await asyncio.gather(profile, *recalls)

    @staticmethod
    async def bounded_recall(
        awaitable: Any, *, operation: str = "", timeout: float | None = None,
    ) -> list:
        try:
            budget = RECALL_TIMEOUT if timeout is None else timeout
            return await asyncio.wait_for(awaitable, timeout=budget) or []
        except Exception as exc:
            location = f" ({operation})" if operation else ""
            logger.warning("Document memory prefetch failed%s: %s", location, type(exc).__name__)
            return []
