# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bind Swarm scene strategies to the resident Local API."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, replace
from functools import partial

from jiuwen_memory.api import (
    Context,
    PermissionDeniedError,
    Scope,
    ValidationError,
    merge_ranked_results,
    shared_project_filters,
    shared_project_scope,
)
from jiuwen_memory_adapter.jiuwenswarm.base_document_scene import (
    is_credential_item,
    tail_within_budget,
)
from jiuwen_memory_adapter.jiuwenswarm.memory_scene import MemorySceneContext
from jiuwen_memory_adapter.jiuwenswarm.memory_scenes import SCENE_FACTORIES, create_memory_scene
from jiuwen_memory_adapter.jiuwenswarm.memory_tools import MAX_TOP_K
from jiuwen_memory_adapter.jiuwenswarm.scene_read import (
    DREAMING_PROFILE_MAX_CHARS,
    SceneReadPort,
    search_items,
    unit_view,
    validated_units,
)
from jiuwen_memory_adapter.jiuwenswarm.scene_turn import (
    ordinary_turn_batch,
    prefetch_scene_memories,
    prefetch_with_dreaming_documents,
)
from jiuwen_memory_entry.core.api_contract import invoke_api
from jiuwen_memory_entry.local.hooks import (
    SceneRecallOptions,
    SceneRecallQuery,
    TaskProfileOptions,
)
from jiuwen_memory_entry.local.profile import project_profile_context

logger = logging.getLogger(__name__)

# Ordinary project names are raw directories under memory/, unlike encoded collective keys.
_RESERVED_PROJECT_NAMES = {
    "daily_memory", "dreaming", "team_memory", "teams", ".shadow",
    "memory.md", "memory_summary.md", "long_term_memory.md", "video.md", "media.md",
}
_WINDOWS_DEVICE = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³]) *(?:\.|$)", re.I)


def parse_scene(value: object) -> dict:
    """Validate the ordinary Swarm scene carried by a recall request."""
    if not isinstance(value, dict) or value.keys() - {
        "name", "project", "agent", "session", "coordinates", "background",
    }:
        raise ValidationError("invalid Hook scene")
    for field in ("name", "project", "agent", "session"):
        if not isinstance(value.get(field, ""), str):
            raise ValidationError(f"scene.{field} must be a string")
    name = value.get("name", "")
    if name not in SCENE_FACTORIES or not isinstance(value.get("background", False), bool):
        raise ValidationError("invalid Hook scene")
    coordinates = value.get("coordinates", {})
    if not _valid_coordinates(coordinates, name):
        raise ValidationError("invalid Hook scene coordinates")
    project = value.get("project", "")
    if not project and name != "agent":
        raise ValidationError("scene.project is required for document memory")
    if project and not _valid_project_directory(project):
        raise ValidationError("invalid scene.project directory name")
    if coordinates.get("project", project) != project:
        raise ValidationError("scene.project must match the collective project")
    return dict(value)


def _valid_project_directory(project: str) -> bool:
    """Check that a business project fits in one portable directory component."""
    if project != project.strip() or project.endswith("."):
        return False
    if any(c in '/\\:*?"<>|' or ord(c) < 32 or 0x7F <= ord(c) <= 0x9F for c in project):
        return False
    if any(0xD800 <= ord(c) <= 0xDFFF for c in project):
        return False
    if _WINDOWS_DEVICE.match(project) or project.casefold() in _RESERVED_PROJECT_NAMES:
        return False
    return len(project.encode("utf-8")) <= 255


def _valid_coordinates(coordinates: object, name: str) -> bool:
    """Only a team scene carries coordinates, and they must name its team."""
    if not isinstance(coordinates, dict) or coordinates.keys() - {"project", "team", "group"}:
        return False
    if any(not isinstance(key, str) or not key.strip() for key in coordinates.values()):
        return False
    if bool(coordinates) != (name == "team"):
        return False
    return name != "team" or bool(coordinates.get("team"))


class _LocalSceneReader(SceneReadPort):
    """Read scene data through the resident API with request-local authorization."""

    def __init__(self, api, security, bind_collective, coordinates, *, shared_project):
        self._api = api
        self._security = security
        self._bind_collective = bind_collective
        self._coordinates = ContextVar("local_scene_coordinates", default=coordinates or None)
        self._shared_project = shared_project

    @contextmanager
    def collective_request(self, coordinates: dict[str, str] | None):
        token = self._coordinates.set(coordinates)
        try:
            yield
        finally:
            self._coordinates.reset(token)

    def ordinary_request(self):
        return self.collective_request(None)

    def _request_security(self, verb, payload):
        security = self._security
        coordinates = self._coordinates.get()
        if coordinates is not None:
            security = self._bind_collective(security, None, coordinates, verb, payload)
        return security

    async def _invoke(self, verb, payload):
        security = self._request_security(verb, payload)
        return await asyncio.to_thread(invoke_api, self._api, verb, payload, security)

    def collective_summary(self, scope: Scope, target: str) -> str:
        context = Context(scope=scope, extensions={"collective_target": target})
        payload = {
            "context": asdict(context), "md_filename": "memory_summary.md", "whole_document": True,
        }
        security = self._request_security("read_md_file", payload)
        return self._api.read_md_file(
            context, "memory_summary.md", whole_document=True, security=security,
        )["body"]

    async def _search_scope(self, query, scope, *, top_k=10, filters=None):
        payload = {
            "query": query,
            "context": {"scope": asdict(scope)},
            "top_k": min(int(top_k or 10), MAX_TOP_K),
            "disclosure": "l2",
        }
        if filters:
            payload["filters"] = filters
        return search_items(await self._invoke("search", payload))

    async def search(
        self,
        query,
        scope,
        *,
        top_k=10,
        filters=None,
    ):
        return await self._search_scope(query, scope, top_k=top_k, filters=filters)

    def supports_project_shared_search(self) -> bool:
        return self._shared_project

    async def search_project_shared(self, query, scope, *, top_k=10, filters=None):
        shared_scope = (
            shared_project_scope(scope)
            if self._shared_project and self._coordinates.get() is None
            else None
        )
        shared_filters = (
            shared_project_filters(filters, replace_project=True)
            if shared_scope is not None else None
        )
        if shared_scope is None or shared_filters is None:
            return await self._search_scope(query, scope, top_k=top_k, filters=filters)
        primary, shared = await asyncio.gather(
            self._search_scope(query, scope, top_k=top_k, filters=filters),
            self._search_scope(query, shared_scope, top_k=top_k, filters=shared_filters),
            return_exceptions=True,
        )
        rejected = (PermissionDeniedError,)
        if isinstance(primary, BaseException) and not isinstance(primary, rejected):
            raise primary
        if isinstance(shared, BaseException) and not isinstance(shared, rejected):
            raise shared
        if isinstance(primary, rejected) and isinstance(shared, rejected):
            raise primary
        if isinstance(primary, rejected):
            logger.warning(
                "Project-shared recall continuing with shared scope after primary denial"
            )
            return shared
        if isinstance(shared, rejected):
            return primary
        return merge_ranked_results(
            [primary, shared], min(int(top_k or 10), MAX_TOP_K), id_key="item_id"
        )

    async def read_md_file(
        self, md_filename, scope, *, project="", line_range=None, team="", target=None,
    ):
        context = {"scope": asdict(scope)}
        if self._coordinates.get() is not None:
            context["extensions"] = {"collective_target": target}
        else:
            coords = {key: value for key, value in (("project", project), ("team", team)) if value}
            if coords:
                context["extensions"] = {"coords": coords}
        payload = {"context": context, "md_filename": md_filename}
        if line_range is not None:
            payload["line_range"] = list(line_range)
        units = await self._invoke("read_md_file", payload)
        return [unit_view(unit) for unit in validated_units("read_md_file", units)]


def _read_dreaming_document(api, security, filename: str, *, project: str = "") -> str:
    extensions = {"coords": {"project": project}} if project else {}
    snapshot = api.read_md_file(
        Context(scope=security.auth.actor, extensions=extensions), filename,
        whole_document=True, security=security,
    )
    body = snapshot.get("body") if isinstance(snapshot, dict) else None
    return body if isinstance(body, str) else ""


def resolve_recall_project(scene: dict) -> str:
    return scene.get("project", "")


def scene_scope(actor: Scope, project: str, scene: dict) -> Scope:
    return replace(
        actor, space=actor.space or project, agent=actor.agent or scene.get("agent", ""),
        session=actor.session or ("" if scene.get("coordinates") else scene.get("session", "")),
    )


def _context(scope, scene, client: SceneReadPort | None = None) -> MemorySceneContext:
    return MemorySceneContext(
        client=client, scope=scope, prepare=lambda text: text, video_enabled=lambda: False,
        continuity_enabled=False, continuity_mode="continuity", collective=scene.get("coordinates"),
    )


_DEFAULT_SCENE_SUPPLEMENT_TOP_K = 5


def _merge_project_space_hits(ordinary: str, scene_name: str, hits: list[dict]) -> str:
    """Append deduplicated, non-credential project-space hits into rendered scene text."""
    shared: list[str] = []
    seen_shared: set[str] = set()
    for item in hits:
        content = str(item.get("content", "")).strip()
        if not content or is_credential_item(item):
            continue
        if content in ordinary or content in seen_shared:
            continue
        seen_shared.add(content)
        shared.append(content)
    if not shared:
        return ordinary
    if scene_name == "agent":
        bullets = "\n".join(f"- {line}" for line in shared)
        return f"{ordinary}\n{bullets}" if ordinary else f"## AgentMemory Memory\n{bullets}"
    if scene_name == "code":
        if "## Project memory\n" in ordinary:
            return f"{ordinary}\n" + "\n".join(shared)
        block = "## Project memory\n" + "\n".join(shared)
        return "\n\n".join(text for text in (ordinary, block) if text)
    return "\n\n".join(text for text in (ordinary, "\n".join(shared)) if text)


def _search_project_space_sync(
    api, security, scope: Scope, query: str, top_k: int, *, project: str,
) -> list[dict]:
    """Search the installed space through API PEP, narrowed by the scene's business project."""
    project_scope = Scope(org=scope.org, space=scope.space)
    payload = {
        "query": query,
        "context": {
            "scope": asdict(project_scope),
            "extensions": {"coords": {"project": project}} if project else {},
        },
        "top_k": min(max(1, int(top_k)), MAX_TOP_K),
        "disclosure": "l2",
        "filters": {
            "system_metadata.is_credential": {"ne": "true"},
            "system_metadata.memory_class": {"not_in": ["team_memory", "user_profile"]},
        },
    }
    return search_items(invoke_api(api, "search", payload, security))


async def _recall_with_project_space(
    ordinary_recall,
    api,
    security,
    request: SceneRecallQuery,
    space_call: tuple[SceneRecallOptions, int],
) -> str:
    """Run ordinary scene recall concurrently with a bounded project-space supplement."""
    options, top_k = space_call
    scope = request.scope
    project_scope = Scope(org=scope.org, space=scope.space)
    if not scope.space or scope == project_scope:
        return await ordinary_recall
    hits_task = asyncio.to_thread(
        options.space_executor.run,
        partial(
            _search_project_space_sync, api, security, scope, request.query, top_k,
            project=resolve_recall_project(request.scene),
        ),
        options.profile_timeout,
    )
    ordinary, hits = await asyncio.gather(ordinary_recall, hits_task)
    return _merge_project_space_hits(ordinary, request.scene["name"], hits or [])


async def recall_scene(
    api,
    security,
    request: SceneRecallQuery,
    options: SceneRecallOptions,
) -> str:
    scope, scene, query = request.scope, request.scene, request.query
    client = _LocalSceneReader(
        api, security, options.bind_collective, scene.get("coordinates"),
        shared_project=options.shared_project,
    )
    name = scene["name"]
    project = scene.get("project", "")
    # Use the same scene project as ordinary writes.
    strategy = create_memory_scene(name, project)
    context = _context(scope, scene, client)
    if scene.get("background") or not query.strip():
        return await strategy.prefetch(context, query, project=project, background=True)
    effective_top_k = min(
        max(1, int(request.top_k or _DEFAULT_SCENE_SUPPLEMENT_TOP_K)), MAX_TOP_K
    )
    recall_options: dict[str, object] = {"project": project}
    if request.top_k is not None:
        recall_options["top_k"] = effective_top_k
    ordinary = prefetch_scene_memories(strategy, name, context, query, **recall_options)
    if name != "team" and not scene.get("coordinates"):
        ordinary = _recall_with_project_space(
            ordinary, api, security, request, (options, effective_top_k),
        )
    actor = security.auth.actor
    if (scope.org, scope.user) != (actor.org, actor.user):
        return await ordinary
    owner_security = project_profile_context(security, scope.space)
    if owner_security is None:
        return await ordinary

    # Separate bounded pools let a slow summary leave the profile's slots available.
    async def read(executor, operation):
        return await asyncio.to_thread(executor.run, operation, options.profile_timeout)

    coordinates = scene.get("coordinates") or {}
    if name == "team" and coordinates:
        summaries = {
            target.title(): read(
                options.summary_executor, partial(client.collective_summary, scope, target),
            )
            for target in ("project", "team") if coordinates.get(target)
        }
    else:
        summary = partial(
            _read_dreaming_document, api, owner_security, "memory_summary.md", project=project,
        )
        title = "Project" if project else "Personal"
        summaries = {title: read(options.summary_executor, summary)}
    profile = partial(_read_dreaming_document, api, owner_security, "user_profile.md")
    return await prefetch_with_dreaming_documents(
        ordinary, read(options.profile_executor, profile), summaries,
    )


def _read_user_md_sync(
    api, security, scope: Scope, scene: dict, bind_collective,
) -> list[dict]:
    coordinates = scene.get("coordinates") or None
    use_collective = bool(coordinates and bind_collective is not None)
    target_scope = (
        scope
        if use_collective or scope.session
        else replace(scope, session=scene.get("session", ""))
    )
    if not use_collective and target_scope.user and target_scope.session:
        cross_session_scope = replace(target_scope, session="")
        try:
            units = invoke_api(
                api,
                "read_md_file",
                {"context": {"scope": asdict(cross_session_scope)}, "md_filename": "USER.md"},
                security,
            )
            return tail_within_budget(
                [unit_view(unit) for unit in validated_units("read_md_file", units)]
            )
        except Exception:  # noqa: BLE001 - single-session token falls back to exact target_scope
            pass
    context: dict[str, object] = {"scope": asdict(target_scope)}
    if use_collective:
        context["extensions"] = {"collective_target": "profile"}
    payload = {"context": context, "md_filename": "USER.md"}
    req_security = (
        bind_collective(security, None, coordinates, "read_md_file", payload)
        if use_collective
        else security
    )
    units = invoke_api(api, "read_md_file", payload, req_security)
    return tail_within_budget([unit_view(unit) for unit in validated_units("read_md_file", units)])


def _format_task_profile_entries(
    profile_items: list[dict], dreaming_body: str,
) -> list[dict]:
    entries: list[dict] = []
    for item in profile_items:
        content = str(item.get("content", "")).strip()
        if not content:
            continue
        entries.append({
            "unit_id": str(item.get("item_id", "")),
            "content": content,
            "view": {"discovery": "user_profile", "kind": "profile", "common": True},
        })
    dreaming = (dreaming_body or "").strip()[:DREAMING_PROFILE_MAX_CHARS].rstrip()
    if dreaming:
        entries.append({
            "unit_id": "dreaming:user_profile.md",
            "content": f"## Dreaming user profile\n{dreaming}",
            "view": {"discovery": "dreaming_profile", "kind": "profile", "common": True},
        })
    return entries


def start_task_profile(
    api, security, scope: Scope, scene: dict, options: TaskProfileOptions,
) -> Callable[[float], list[dict]]:
    """Start non-credential USER.md and Dreaming reads on separate bounded executors."""
    pending_user = options.profile_executor.start(
        partial(_read_user_md_sync, api, security, scope, scene, options.bind_collective)
    )
    actor = getattr(getattr(security, "auth", None), "actor", None)
    owner_security = (
        project_profile_context(security, scope.space)
        if actor is not None and (scope.org, scope.user) == (actor.org, actor.user)
        else None
    )
    pending_dreaming = (
        options.dreaming_executor.start(
            partial(_read_dreaming_document, api, owner_security, "user_profile.md")
        )
        if owner_security is not None
        else None
    )

    def collect(deadline: float) -> list[dict]:
        user_items = (
            pending_user.wait(max(0.0, deadline - time.monotonic()))
            if pending_user is not None
            else None
        ) or []
        dreaming_body = (
            pending_dreaming.wait(max(0.0, deadline - time.monotonic()))
            if pending_dreaming is not None
            else None
        ) or ""
        return _format_task_profile_entries(user_items, dreaming_body)

    return collect


def build_scene_write(scope, scene, prompt, answer, sources) -> tuple[str, dict]:
    if scene["name"] == "team":
        return "add", {
            "content": "",
            "system_metadata": {"infer": True, "sources": sources, "source_app": "jiuwenswarm"},
        }
    project = scene.get("project", "")
    strategy = create_memory_scene(scene["name"], project)
    items, metadata = ordinary_turn_batch(
        strategy, _context(scope, scene), prompt, answer, {"project": project},
    )
    return "batch_add", {"items": items, "system_metadata": metadata, "tags": ["conversation"]}
