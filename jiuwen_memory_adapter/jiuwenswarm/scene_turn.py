# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare ordinary Swarm turns across memory transports."""

import asyncio
from collections.abc import Awaitable
from typing import Any

from jiuwen_memory_adapter.jiuwenswarm.base_document_scene import (
    BaseDocumentScene,
    is_credential_item,
)
from jiuwen_memory_adapter.jiuwenswarm.memory_scene import MemorySceneContext
from jiuwen_memory_adapter.jiuwenswarm.scene_read import DREAMING_PROFILE_MAX_CHARS


async def prefetch_scene_memories(
    scene, scene_name: str, context: MemorySceneContext, query: str, **kwargs: Any,
) -> str:
    """Recall scene memories and merge the authorized shared-project supplement."""
    ordinary_recall = scene.prefetch(context, query, **kwargs)
    supplement = BaseDocumentScene.project_recall(
        context,
        query,
        scene.resolve_project(kwargs),
        top_k=5,
        exclude_credentials=True,
    )
    if supplement is None:
        return await ordinary_recall
    ordinary, hits = await asyncio.gather(
        ordinary_recall,
        BaseDocumentScene.bounded_recall(supplement, operation="project search"),
    )
    shared: list[str] = []
    seen_shared: set[str] = set()
    for item in hits:
        content = item.get("content")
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


async def prefetch_with_dreaming_documents(
    ordinary_recall: Awaitable[str],
    profile_read: Awaitable[str | None],
    summary_reads: dict[str, Awaitable[str | None]],
) -> str:
    """Append available Dreaming documents using the same budgets and headings."""
    ordinary, profile, *summaries = await asyncio.gather(
        ordinary_recall, profile_read, *summary_reads.values(),
    )
    sections = [ordinary] if ordinary else []
    documents = {
        f"{title} long-term memory": body
        for title, body in zip(summary_reads, summaries, strict=True)
    }
    documents["Dreaming user profile"] = profile
    for heading, content in documents.items():
        body = (content or "").strip()[:DREAMING_PROFILE_MAX_CHARS].rstrip()
        if body:
            sections.append(f"## {heading}\n{body}")
    return "\n\n".join(sections)


def ordinary_turn_batch(scene, context: MemorySceneContext, prompt: str, answer: str, options):
    """Prepare the same role-tagged turn for SDK, HTTP and Local Hook writes."""
    items = [
        {"content": prompt, "system_metadata": {"message_role": "user"}},
        {"content": answer, "system_metadata": {"message_role": "assistant"}},
    ]
    metadata = {
        **scene.write_route().metadata(),
        "source_app": "jiuwenswarm",
        "agent_label": context.scope.agent,
        **scene.sync_metadata(context),
    }
    project = scene.resolve_project(options)
    if project:
        metadata["project"] = project
    return items, metadata
