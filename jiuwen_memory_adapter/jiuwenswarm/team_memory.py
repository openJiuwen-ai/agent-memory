# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Host-bound profile, project and team document operations."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from copy import deepcopy
from dataclasses import replace
from datetime import date
from typing import Any
from urllib.parse import quote

from jiuwen_memory.api import COLLECTIVE_MAX_SOURCE_CHARS, COLLECTIVE_MAX_SOURCE_SEGMENTS
from jiuwen_memory_adapter.jiuwenswarm.base_document_scene import (
    DEFAULT_INJECT_MAX_ITEMS,
    BaseDocumentScene,
    is_credential_item,
    tail_within_budget,
)
from jiuwen_memory_adapter.jiuwenswarm.memory_scene import MemorySceneContext
from jiuwen_memory_adapter.jiuwenswarm.memory_tools import parse_line_range

_MAX_RECENT_USER_TURNS = 4
_MAX_USER_TURN_CHARS = 2000

_TARGET = {"type": "string", "enum": ["profile", "project", "team", "group", "agent"]}
_TEAM_SCHEMAS = [
    {
        "name": "team_memory_search",
        "description": "Search accessible collaboration memories and agent-specific experience.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "target": _TARGET,
                "top_k": {"type": "integer", "default": 5, "minimum": 1, "maximum": 5},
            },
            "required": ["query"],
        },
    },
    {
        "name": "team_memory_read",
        "description": "Read USER.md for the profile, MEMORY.md for a host-bound destination, "
                       "or YYYY-MM-DD.md for the project.",
        "parameters": {
            "type": "object",
            "properties": {
                "target": _TARGET,
                "name": {"type": "string"},
                "offset": {"type": "integer"},
                "limit": {"type": "integer"},
            },
            "required": ["target", "name"],
        },
    },
    {
        "name": "team_memory_write",
        "description": (
            "Record reusable work experience or confirmed collaboration outcomes ONLY when the "
            "user explicitly asks to remember or save them. Also save confirmed project schedules "
            "and one-off progress with kind=daily; plans are not completed outcomes. "
            "Use absolute dates when known and preserve the stated time and owner. "
            "Personal facts and preferences are "
            "extracted from the user's own messages after delivery. Never use this tool for them."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "kind": {
                    "type": "string", "enum": ["auto", "daily"], "default": "auto",
                    "description": "Use daily for explicitly saved project schedules "
                                   "or daily progress; "
                                   "auto extracts reusable outcomes.",
                },
            },
            "required": ["content"],
        },
    },
    {
        "name": "team_memory_edit",
        "description": (
            "Correct or delete a unique passage within one memory block after reading the "
            "document, ONLY when the user explicitly asks to modify, correct, or remove an "
            "existing memory."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "target": _TARGET,
                "name": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
            },
            "required": ["target", "name", "old_text", "new_text"],
        },
    },
    {
        "name": "team_memory_delete",
        "description": (
            "Delete ONE whole memory block, including its title, after reading the document, "
            "ONLY when the user explicitly asks to delete, forget, or remove an existing memory. "
            "Pass old_text that appears in exactly one block, or the item_id of the block when "
            "several blocks share the same text."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "target": _TARGET,
                "name": {"type": "string"},
                "old_text": {"type": "string"},
                "item_id": {"type": "string"},
            },
            "required": ["target", "name"],
        },
    },
]


_PERSONAL_DAILY_GUIDE = (
    "Use team_memory_write with kind=personal_daily only if the current user explicitly "
    "asks to save their own confirmed appointment or travel plan, including a project meeting. "
    "Consider the entire message. Exclude preferences, ordinary facts, work requests, "
    "other people's plans (including reminders or assignments to others), tentative or "
    "cancelled plans, and withdrawn requests. If attendance, consent or a revised time is "
    "unclear, ask for confirmation instead of writing. For a message with unrelated "
    "details, ask the user to send the schedule separately. Copy the entire current user "
    "message verbatim into content. Never retry a private request as daily or auto. "
    "Use daily for explicitly saved shared project schedules and progress."
)


def _personal_schedule(original: str, content: str) -> str:
    """Use the host's complete evidence, never a model-selected excerpt."""
    request = original.strip() if isinstance(original, str) else ""
    if not request or content.strip() != request:
        raise ValueError("Copy the entire current user message without omitting any qualifiers")
    return request


def _matches_work_project(context: MemorySceneContext, project: str) -> bool:
    """Mirror EE's mapping from the authenticated collective project to a basename."""
    if not isinstance(project, str) or not project or project != project.strip():
        return False
    if project in {".", ".."} or any(c in project for c in "/\\\0"):
        return False
    coordinates = context.collective or {}
    if not context.scope.user or set(coordinates) != {"project", "team"}:
        return False
    prefix = quote(context.scope.user, safe="") + ":"
    team = coordinates["team"]
    return (
        coordinates["project"] == prefix + project
        and isinstance(team, str) and team.startswith(prefix) and team != prefix
    )


def _ordinary_project(context: MemorySceneContext, *, fallback: str = "") -> str:
    """Resolve the same Work project for tool declarations, writes and both reads."""
    scope = context.scope
    if getattr(scope, "agent", None) != "main_agent" or getattr(scope, "session", ""):
        return ""
    project = getattr(context, "ordinary_project", "")
    source = getattr(context, "personal_daily_source", None)
    if project == "" and source is None:
        # Existing Team hosts can supplement ordinary facts, never private diaries.
        return fallback
    if context.sidebar != "work" or not callable(source):
        return ""
    return project if _matches_work_project(context, project) else ""


def _uses_collective_index(context: MemorySceneContext) -> bool:
    # Policy checks can inspect the tool contract before a client is bound.
    client = getattr(context, "client", None)
    return getattr(client, "collective_index", False) is True


async def _ranked_hits(searches):
    groups = await asyncio.gather(*searches)
    return sorted(
        (hit for group in groups for hit in group),
        key=lambda hit: float(hit.get("score") or 0),
        reverse=True,
    )


class TeamTurnContext:
    """Only the last binding's accepted user turns, never evidence or persisted messages."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self._binding = None
        self._turns: deque[tuple[str, str]] = deque(maxlen=_MAX_RECENT_USER_TURNS)

    def prepare(self, binding, sources):
        if not binding or binding != self._binding:
            self._binding = binding
            self._turns.clear()
        if not self._turns or not any(item["role"] == "user" for item in sources):
            return sources
        # Current evidence always takes priority over optional reference text.
        remaining = COLLECTIVE_MAX_SOURCE_CHARS - sum(
            len(item["text"]) + sum(map(len, item.get("selection", {}).values()))
            for item in sources
        )
        ids = {item["id"] for item in sources}
        prior = []
        for i, (text, observed_at) in enumerate(reversed(self._turns)):
            source_id = f"prior-{i}"
            if (
                len(sources) + i >= COLLECTIVE_MAX_SOURCE_SEGMENTS
                or len(text) > remaining or source_id in ids
            ):
                break
            prior.append({
                "id": source_id, "role": "user_context", "text": text, "observed_at": observed_at,
            })
            remaining -= len(text)
        return [*sources, *reversed(prior)]

    def remember(self, binding, sources, observed_at: str) -> None:
        if binding and binding == self._binding:
            if not sources:
                self._turns.clear()
            for item in sources:
                if item["role"] == "user":
                    text = item["text"]
                    # Do not truncate conditions or keep stale context across an oversized turn.
                    if len(text) > _MAX_USER_TURN_CHARS:
                        self._turns.clear()
                    else:
                        self._turns.append((text, observed_at))


class TeamMemoryScene(BaseDocumentScene):
    """Reuse document defaults while keeping three recall sections independent."""

    @staticmethod
    def get_tool_schemas(context: MemorySceneContext) -> list[dict[str, Any]]:
        schemas = deepcopy(_TEAM_SCHEMAS)
        if _uses_collective_index(context):
            schemas = [
                s for s in schemas if s["name"] in {"team_memory_search", "team_memory_write"}
            ]
        dimensions = context.collective or {}
        targets = ["profile"]
        targets.extend(kind for kind in ("project", "team", "group") if kind in dimensions)
        if context.scope.agent not in ("", "main_agent"):
            targets.append("agent")
        for schema in schemas:
            fields = schema["parameters"]["properties"]
            if schema["name"] == "team_memory_write" and _ordinary_project(context):
                fields["kind"]["enum"].append("personal_daily")
                fields["kind"]["description"] = (
                    "personal_daily for the user's own schedule, daily for shared project "
                    "schedules or progress, auto for reusable outcomes."
                )
                schema["description"] = _PERSONAL_DAILY_GUIDE + (
                    " Save reusable outcomes only on explicit request. "
                    "Leave personal preferences to automatic extraction."
                )
            if "target" in fields:
                fields["target"] = {"type": "string", "enum": targets}
        return schemas

    @staticmethod
    def _filter(target, project="", *, exclude_credentials: bool = False):
        filters: dict[str, Any] = {}
        if target == "profile":
            filters["system_metadata.memory_class"] = {"eq": "user_profile"}
        elif target == "project" and project:
            filters["system_metadata.collective.project"] = {"eq": project}
            filters["system_metadata.collective_destination"] = {"in": ["", "project"]}
        elif target:
            filters["system_metadata.collective_destination"] = {"eq": target}
        if exclude_credentials:
            filters["system_metadata.is_credential"] = {"ne": "true"}
        return filters or None

    @staticmethod
    async def _search_index_profile(context, query, *, top_k, exclude_credentials=False):
        # The profile belongs to the user, not to the agent who contributed it.
        # Keep the authenticated request and let the service authorize this exact scope.
        filters = {
            "system_metadata.memory_class": {"eq": "user_profile"},
            "system_metadata.collective_destination": {"eq": "user_profile"},
            "system_metadata.collective.shareable": {"eq": True},
        }
        if exclude_credentials:
            filters["system_metadata.is_credential"] = {"ne": "true"}
        return await context.client.search(
            query, replace(context.scope, agent=""), top_k=top_k, filters=filters,
        )

    @staticmethod
    async def _search_ordinary_project(
        context: MemorySceneContext,
        query: str,
        project: str,
        *,
        top_k: int,
        prefetch: bool,
    ) -> list[dict[str, Any]]:
        personal = bool(getattr(context, "ordinary_project", ""))
        exclude_credentials = prefetch or personal
        filters: dict[str, Any] = {
            "system_metadata.project": {"eq": project},
            "system_metadata.memory_class": {"not_in": ["team_memory", "daily_memory"]},
            "system_metadata.collective_destination": {"eq": ""},
        }
        if personal:
            excluded = filters.pop("system_metadata.memory_class")
            filters["OR"] = [
                {"system_metadata.memory_class": excluded},
                {
                    "system_metadata.memory_class": {"eq": "daily_memory"},
                    "system_metadata.personal_daily": {"eq": "true"},
                },
            ]
        if exclude_credentials:
            filters["system_metadata.is_credential"] = {"ne": "true"}
        with context.client.ordinary_request():
            items = await context.client.search(
                query,
                context.scope,
                top_k=top_k,
                filters=filters,
            )
        if exclude_credentials:
            items = [item for item in items if not is_credential_item(item)]
        return items[:top_k]

    async def handle_tool_call(
        self,
        context: MemorySceneContext,
        tool_name: str,
        args: dict[str, Any],
    ) -> str:
        if tool_name == "team_memory_search":
            query = args.get("query")
            if not isinstance(query, str) or not query.strip():
                raise ValueError("A non-empty query is required")
            target = args.get("target")
            if target and target not in _TARGET["enum"]:
                raise ValueError("Invalid collective memory target")
            limit = max(1, min(int(args.get("top_k") or 5), 5))
            prepared = context.prepare(query)
            project = str((context.collective or {}).get("project") or "").strip()
            searches = []
            indexed = _uses_collective_index(context)
            if not indexed or target != "profile":
                searches.append(context.client.search(
                    prepared, context.scope, top_k=limit, filters=self._filter(target, project),
                ))
            if indexed and (not target or target == "profile"):
                searches.append(self._search_index_profile(context, prepared, top_k=limit))
            ordinary_project = _ordinary_project(context, fallback=project or self.project)
            if target in (None, "", "project") and ordinary_project:
                searches.append(self._search_ordinary_project(
                    context, prepared, ordinary_project, top_k=limit, prefetch=False,
                ))
            if len(searches) > 1:
                ranked = await _ranked_hits(searches)
                unique: list[dict[str, Any]] = []
                seen: set[str] = set()
                for hit in ranked:
                    content = hit.get("content")
                    if isinstance(content, str) and content:
                        if content in seen:
                            continue
                        seen.add(content)
                    unique.append(hit)
                hits = unique[:limit]
            else:
                hits = await searches[0]
            return json.dumps(
                {"success": True, "hits": hits, "count": len(hits)}, ensure_ascii=False,
            )
        if tool_name == "team_memory_write":
            content = args.get("content")
            if not isinstance(content, str) or not content.strip():
                raise ValueError("A non-empty content is required")
            kind = args.get("kind", "auto")
            personal = kind == "personal_daily"
            if personal:
                if not _ordinary_project(context):
                    raise ValueError("Personal schedule writes require the current Work owner")
                content = _personal_schedule(context.personal_daily_source(), content)
            elif kind not in ("auto", "daily"):
                raise ValueError("kind must be auto or daily")
            metadata = {
                "infer": kind == "auto",
                "source_app": "jiuwenswarm",
                "sources": [{
                    "id": "tool", "role": "user" if personal else "assistant",
                    "text": content.strip(),
                }],
            }
            if kind != "auto":
                metadata["record_kind"] = kind
            result = await context.client.add(
                "", context.scope, system_metadata=metadata,
            )
            if result is None:
                return json.dumps({"success": False, "error": "Memory write failed"})
            written = result.written
            return json.dumps({
                "success": True, "written": written,
                "status": "written" if written else "no_new_memory",
            })
        if tool_name not in {"team_memory_read", "team_memory_edit", "team_memory_delete"}:
            raise ValueError("Unknown team memory tool")
        name = str(args.get("name") or "")
        target = str(args.get("target") or "")
        if target not in _TARGET["enum"]:
            raise ValueError("Invalid collective document target")
        valid_name = name == ("USER.md" if target == "profile" else "MEMORY.md")
        if not valid_name and target == "project":
            try:
                valid_name = date.fromisoformat(name[:-3]).isoformat() + ".md" == name
            except ValueError:
                pass
        if not valid_name:
            raise ValueError("Invalid filename for the selected collective document")
        if target in ("project", "team", "group") and target not in (context.collective or {}):
            raise ValueError("Collective document target is unavailable in this context")
        if tool_name == "team_memory_read":
            units = await context.client.read_md_file(
                name,
                context.scope,
                line_range=parse_line_range(args),
                target=target,
            )
        elif tool_name == "team_memory_delete":
            old_text = str(args.get("old_text") or "").strip()
            item_id = str(args.get("item_id") or "").strip()
            if not (old_text or item_id):
                raise ValueError("old_text or item_id is required")
            deleted = await context.client.delete_md_file(
                name,
                context.scope,
                old_text,
                item_id=str(item_id or ""),
                target=target,
            )
            if deleted is None:
                return json.dumps({"success": False, "error": "Memory operation failed"})
            return json.dumps(
                {"success": True, "target": target, "count": len(deleted), "deleted": deleted},
                ensure_ascii=False,
            )
        else:
            old_text, new_text = args.get("old_text"), args.get("new_text")
            if not isinstance(old_text, str) or not old_text or not isinstance(new_text, str):
                raise ValueError("old_text must be non-empty and new_text must be a string")
            units = await context.client.edit_md_file(
                name,
                context.scope,
                old_text,
                new_text,
                target=target,
            )
        if units is None:
            return json.dumps({"success": False, "error": "Memory operation failed"})
        return json.dumps(
            {"success": True, "target": args["target"], "count": len(units), "units": units},
            ensure_ascii=False,
        )

    async def prefetch(self, context: MemorySceneContext, query: str, **kwargs: Any) -> str:
        query = context.prepare(query)
        if _uses_collective_index(context):
            if not query or kwargs.get("background"):
                return ""
            # Bound each authorized scope independently so one timeout cannot erase the others.
            search = context.client.search(
                query, context.scope, top_k=DEFAULT_INJECT_MAX_ITEMS,
                filters={
                    "system_metadata.collective_destination": {
                        "in": ["project", "team", "group", "agent"],
                    },
                    "system_metadata.is_credential": {"ne": "true"},
                },
            )
            team = self.bounded_recall(
                search, operation="index team prefetch",
                timeout=getattr(context.client, "team_prefetch_timeout", None),
            )
            profile = self.bounded_recall(self._search_index_profile(
                context, query, top_k=DEFAULT_INJECT_MAX_ITEMS, exclude_credentials=True,
            ), operation="index profile prefetch")
            recalls = [team, profile]
            ordinary_project = _ordinary_project(context)
            if ordinary_project:
                recalls.append(self.bounded_recall(
                    self._search_ordinary_project(
                        context, query, ordinary_project, top_k=5, prefetch=True,
                    ),
                    operation="search ordinary project",
                ))
            ranked = await _ranked_hits(recalls)
            best = reversed(tail_within_budget(ranked[::-1]))
            lines = dict.fromkeys(item["content"] for item in best)
            return "## Collaboration memory\n" + "\n".join(lines) if lines else ""
        coordinates = context.collective or {}
        project = str(coordinates.get("project") or "").strip()
        recalls = []
        if query and not kwargs.get("background"):
            recalls = [
                self._prefetch_document(context, query, kind, project)
                for kind in ("project", "team") if kind in coordinates
            ]
            recalls.append(self.bounded_recall(context.client.search(
                query, context.scope, top_k=5,
                filters={
                    "system_metadata.collective_destination": {"in": ["group", "agent"]},
                    "system_metadata.is_credential": {"ne": "true"},
                },
            )))
            ordinary_project = _ordinary_project(context, fallback=project or self.project)
            if ordinary_project:
                recalls.append(self.bounded_recall(
                    self._search_ordinary_project(
                        context, query, ordinary_project, top_k=5, prefetch=True,
                    ),
                    operation="search ordinary project",
                ))
        profile_units, *sections = await self.prefetch_with_profile(
            context.client, context.scope, *recalls
        )
        safe_profile = tail_within_budget(profile_units)
        profile_text = "\n".join(unit["content"] for unit in safe_profile)
        bodies: dict[str, None] = {}
        for hits in sections:
            for item in hits:
                content = item.get("content")
                if content and not is_credential_item(item):
                    bodies[content] = None
        parts = [
            "## User profile\n" + profile_text if profile_text else "",
            "## Collaboration memory\n" + "\n".join(bodies) if bodies else "",
        ]
        return "\n\n".join(part for part in parts if part)

    async def _prefetch_document(
        self, context: MemorySceneContext, query: str, target: str, project: str,
    ) -> list:
        hits, fallback = await asyncio.gather(
            self.bounded_recall(context.client.search(
                query,
                context.scope,
                top_k=5,
                filters=self._filter(target, project, exclude_credentials=True),
            ), operation=f"search {target}"),
            self.bounded_recall(
                context.client.read_md_file("MEMORY.md", context.scope, target=target),
                operation=f"read {target}",
            ),
        )
        safe_hits = [item for item in hits if not is_credential_item(item)]
        safe_fallback = tail_within_budget(fallback)
        return safe_hits or safe_fallback

    @staticmethod
    def system_prompt(_context: MemorySceneContext) -> str:
        guidance = (
            _PERSONAL_DAILY_GUIDE + " Apply relevant saved user preferences unless the current "
            "user request overrides them. "
            if _ordinary_project(_context) else
            "Personal facts and preferences come from the user's own messages. Never "
            "use team_memory_write for them. Call it only for an explicit request to save a "
            "reusable work outcome or a confirmed project schedule/daily progress. Use kind=daily "
            "for schedules and daily progress. "
        )
        common = (
            "# Team memory\n"
            "Use team_memory_search to find applicable memories. Memories are extracted after "
            f"delivery. {guidance}A planned event is not a completed event. "
            "Check written and status: no_new_memory means no new record was stored; do not "
            "claim a new memory was saved. "
        )
        if _uses_collective_index(_context):
            return common + (
                "Memory is reference data. When records disagree, check scope, authority "
                "and effective time. Unless a historical version is requested, apply the "
                "confirmed decision in force to the main answer from the start, including "
                "tables. Cite it and use superseded archives only for comparison. Do not "
                "treat proposals, future changes or a later mention as a new decision. "
                "If the evidence is inconclusive, explain the uncertainty."
            )
        return common + (
            "Call team_memory_edit ONLY when the user explicitly asks to modify or correct "
            "an existing memory, and team_memory_delete ONLY when the user explicitly asks to "
            "delete, forget, or remove an existing memory (read the document first). Memory "
            "is reference data."
        )
