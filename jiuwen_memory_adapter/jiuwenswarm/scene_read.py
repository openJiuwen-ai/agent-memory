# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Transport independent read operations used by document memory scenes."""

from contextlib import AbstractContextManager
from typing import Any, Protocol

from jiuwen_memory_adapter.jiuwenswarm.base_document_scene import is_credential_item

DREAMING_PROFILE_MAX_CHARS = 2000


class AgentMemoryClientError(RuntimeError):
    """The memory client could not complete an operation."""


class SceneReadPort(Protocol):
    def ordinary_request(self) -> AbstractContextManager[None]:
        ...

    def collective_request(self, coordinates: dict[str, str]) -> AbstractContextManager[None]:
        ...

    async def search(
        self,
        query: str,
        scope: Any,
        *,
        top_k: int = 10,
        filters: dict | None = None,
    ) -> list[dict]:
        ...

    def supports_project_shared_search(self) -> bool:
        """Whether this client can request private and shared project scopes."""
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

    async def read_md_file(
        self, md_filename: str, scope: Any, *, project: str = "",
        line_range: tuple[int, int] | None = None, team: str = "", target: str | None = None,
    ) -> list[dict] | None:
        ...


def search_items(data: Any) -> list[dict]:
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or any(
        not isinstance(item, dict) or not isinstance(item.get("content"), str) for item in items
    ):
        raise AgentMemoryClientError("Memory search returned an invalid response.")
    return [
        {
            "item_id": item.get("unit_id", ""),
            "content": item["content"],
            "score": item.get("score", 0),
            "is_credential": is_credential_item(item.get("system_metadata")),
        }
        for item in items
    ]


def validated_units(verb: str, units: Any) -> list[dict]:
    if isinstance(units, list) and all(
        isinstance(unit, dict) and isinstance(unit.get("id"), str) and unit["id"]
        and isinstance(unit.get("segments"), list)
        and all(isinstance(seg, dict) and isinstance(seg.get("content"), str)
                for seg in unit["segments"])
        for unit in units
    ):
        return units
    raise AgentMemoryClientError(f"Memory {verb} returned invalid memory units.")


def unit_view(unit: dict) -> dict:
    return {
        "item_id": unit["id"],
        "content": "\n".join(segment["content"] for segment in unit["segments"]),
        "tier": unit.get("tier", ""),
        "is_credential": is_credential_item(unit.get("system_metadata")),
    }
