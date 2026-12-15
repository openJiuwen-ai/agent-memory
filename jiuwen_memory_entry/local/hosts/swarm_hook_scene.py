# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bind Swarm scene strategies to the resident Local API."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, replace
from functools import partial

from jiuwen_memory.api import Context, Scope, ValidationError
from jiuwen_memory_adapter.jiuwenswarm.memory_scene import MemorySceneContext
from jiuwen_memory_adapter.jiuwenswarm.memory_scenes import SCENE_FACTORIES, create_memory_scene
from jiuwen_memory_adapter.jiuwenswarm.memory_tools import MAX_TOP_K
from jiuwen_memory_adapter.jiuwenswarm.scene_read import (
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
from jiuwen_memory_entry.local.hooks import RecallExecutor
from jiuwen_memory_entry.local.profile import project_profile_context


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
    return dict(value)


def validate_scene_project(scene: dict, project: str) -> None:
    """Require scene routing metadata to stay within the install's project."""
    if scene.get("project", "") not in ("", project):
        raise ValidationError("scene.project is outside the installed project")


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

    def __init__(self, api, security, bind_collective, coordinates):
        self._api = api
        self._security = security
        self._bind_collective = bind_collective
        self._coordinates = ContextVar("local_scene_coordinates", default=coordinates or None)

    @contextmanager
    def collective_request(self, coordinates: dict[str, str] | None):
        token = self._coordinates.set(coordinates)
        try:
            yield
        finally:
            self._coordinates.reset(token)

    def ordinary_request(self):
        return self.collective_request(None)

    async def _invoke(self, verb, payload):
        security = self._security
        coordinates = self._coordinates.get()
        if coordinates is not None:
            security = self._bind_collective(security, None, coordinates, verb, payload)
        return await asyncio.to_thread(invoke_api, self._api, verb, payload, security)

    async def search(self, query, scope, *, top_k=10, filters=None):
        payload = {
            "query": query,
            "context": {"scope": asdict(scope)},
            "top_k": min(int(top_k or 10), MAX_TOP_K),
            "disclosure": "l2",
        }
        if filters:
            payload["filters"] = filters
        return search_items(await self._invoke("search", payload))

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


async def recall_scene(
    api, security, bind_collective, scope, scene, query, *,
    profile_executor: RecallExecutor, summary_executor: RecallExecutor, profile_timeout: float,
) -> str:
    client = _LocalSceneReader(api, security, bind_collective, scene.get("coordinates"))
    name = scene["name"]
    project = scene.get("project", "")
    # Use the same scene project as ordinary writes.
    strategy = create_memory_scene(name, project)
    context = _context(scope, scene, client)
    if scene.get("background") or not query.strip():
        return await strategy.prefetch(context, query, project=project, background=True)
    recall_options = {"project": project}
    if name == "agent":
        recall_options["fallback_project"] = project or scope.space
    ordinary = prefetch_scene_memories(strategy, name, context, query, **recall_options)
    actor = security.auth.actor
    if (scope.org, scope.user) != (actor.org, actor.user):
        return await ordinary
    owner_security = project_profile_context(security, scope.space)
    if owner_security is None:
        return await ordinary

    # Separate bounded pools let a slow summary leave the profile's slots available.
    async def read(executor, filename, **options):
        return await asyncio.to_thread(
            executor.run,
            partial(_read_dreaming_document, api, owner_security, filename, **options),
            profile_timeout,
        )

    return await prefetch_with_dreaming_documents(
        ordinary,
        read(profile_executor, "user_profile.md"),
        {"Project": read(summary_executor, "memory_summary.md", project=scope.space)},
    )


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
