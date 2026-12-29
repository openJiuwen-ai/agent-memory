"""Work and Code declare the shared-layer read at their ordinary search sites."""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager

import pytest

from jiuwen_memory.api import Scope
from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import AgentMemoryMemoryProvider
from jiuwen_memory_adapter.jiuwenswarm.base_document_scene import BaseDocumentScene
from jiuwen_memory_adapter.jiuwenswarm.coding_memory import CodingMemoryScene
from jiuwen_memory_adapter.jiuwenswarm.memory_scene import MemorySceneContext
from jiuwen_memory_adapter.jiuwenswarm.work_memory import WorkMemoryScene
from tests.support.whitebox import set_private

pytestmark = pytest.mark.unit


class SearchClient:
    def __init__(self, *, supports_project_shared_search=True):
        self.calls = []
        self._supports_project_shared_search = supports_project_shared_search

    def supports_project_shared_search(self):
        return self._supports_project_shared_search

    async def search(self, query, scope, *, top_k=10, filters=None):
        self.calls.append({
            "query": query,
            "scope": scope,
            "top_k": top_k,
            "filters": filters,
            "include_project_shared": False,
        })
        return []

    async def search_project_shared(self, query, scope, *, top_k=10, filters=None):
        self.calls.append({
            "query": query,
            "scope": scope,
            "top_k": top_k,
            "filters": filters,
            "include_project_shared": True,
        })
        return []

    async def read_md_file(self, *_args, **_kwargs):
        return []


class ProjectSupplementClient:
    """Declare shared search support while the server performs only its private read."""

    def __init__(self):
        self.collective = False
        self.shared_calls = 0

    @staticmethod
    def supports_project_shared_search():
        return True

    @contextmanager
    def collective_request(self, coordinates):
        self.collective = bool(coordinates)
        try:
            yield
        finally:
            self.collective = False

    async def search(self, *_args, **_kwargs):
        return [
            {"item_id": "project-copy", "content": "duplicate", "score": 0.8},
            {"item_id": "project-top", "content": "project-top", "score": 0.95},
        ]

    async def search_project_shared(self, *_args, **_kwargs):
        self.shared_calls += 1
        return [
            {"item_id": "private-low", "content": "duplicate", "score": 0.1},
            {"item_id": "private-high", "content": "high", "score": 0.9},
        ]


def _context(client, *, collective=None):
    return MemorySceneContext(
        client=client,
        scope=Scope(org="local", space="proj", user="member"),
        prepare=lambda text: text,
        video_enabled=lambda: False,
        continuity_enabled=False,
        continuity_mode="continuity",
        collective=collective,
    )


def test_work_explicit_search_requests_shared_companion():
    client = SearchClient()

    result = asyncio.run(WorkMemoryScene().handle_tool_call(
        _context(client),
        "agent_memory_search",
        {"query": "delivery", "project": "repo", "top_k": 3},
    ))

    assert json.loads(result)["success"] is True
    assert client.calls[0]["include_project_shared"] is True
    assert client.calls[0]["filters"]["system_metadata.project"] == {"eq": "repo"}


def test_code_search_requests_shared_companion():
    client = SearchClient()
    scene = CodingMemoryScene("repo")

    asyncio.run(scene.search(_context(client), "delivery", top_k=2))

    assert client.calls[0]["include_project_shared"] is True
    assert client.calls[0]["filters"]["system_metadata.project"] == {"eq": "repo"}


def test_work_prefetch_requests_shared_companion_within_original_filters():
    client = SearchClient()

    asyncio.run(WorkMemoryScene().prefetch(
        _context(client), "delivery", top_k=2, project="repo", fallback_project="repo",
    ))

    search_call = next(call for call in client.calls if call["query"] == "delivery")
    assert search_call["include_project_shared"] is True
    assert search_call["filters"]["system_metadata.project"] == {"eq": "repo"}


def test_work_search_does_not_call_unavailable_shared_capability():
    client = SearchClient(supports_project_shared_search=False)

    asyncio.run(WorkMemoryScene().handle_tool_call(
        _context(client),
        "agent_memory_search",
        {"query": "delivery", "project": "repo", "top_k": 3},
    ))

    assert client.calls[0]["include_project_shared"] is False


def test_project_supplement_keeps_original_merge_when_shared_gate_is_closed():
    client = ProjectSupplementClient()

    hits = asyncio.run(BaseDocumentScene.search_project_memory(
        _context(client, collective={"project": "repo"}),
        "delivery",
        top_k=3,
        filters={},
        project="repo",
        include_project_shared=True,
    ))

    assert client.shared_calls == 1
    assert [hit["item_id"] for hit in hits] == [
        "project-top",
        "private-high",
        "project-copy",
    ]


@pytest.mark.parametrize("scene", ["agent", "code"])
@pytest.mark.parametrize(("indexed", "bound_project", "session", "expected"), [
    (True, "repo", "", True),
    (False, "repo", "", False),
    (True, "other", "", False),
    (True, "repo", "private-session", False),
])
def test_indexed_project_prefetch_respects_host_binding(
    scene, indexed, bound_project, session, expected,
):
    requests = []

    class ProjectClient(SearchClient):
        collective_document = False
        collective_index = indexed

        @contextmanager
        def collective_request(self, coordinates):
            requests.append(coordinates)
            yield

        async def search(self, query, scope, *, top_k=10, filters=None):
            await super().search(query, scope, top_k=top_k, filters=filters)
            if (filters or {}).get("system_metadata.collective_destination") == {"eq": "project"}:
                return [{"content": "team delivery rule"}]
            return [{"content": "ordinary delivery note"}]

    client = ProjectClient(supports_project_shared_search=False)
    provider = AgentMemoryMemoryProvider(
        base_url="https://memory.invalid", scene=scene, project="repo",
        collective_coordinates={"project": bound_project},
    )
    set_private(provider, "_client", client)
    set_private(provider, "_session_id", session)
    set_private(provider, "_initialized", True)

    rendered = asyncio.run(provider.prefetch("delivery", project="repo"))

    assert "ordinary delivery note" in rendered
    assert ("team delivery rule" in rendered) is expected
    assert requests == ([{"project": "repo"}] if expected else [])
    if expected:
        supplement, = [
            call["filters"] for call in client.calls
            if "system_metadata.collective_destination" in call["filters"]
        ]
        assert supplement["system_metadata.memory_class"] == {"ne": "daily_memory"}
        assert supplement["system_metadata.is_credential"] == {"ne": "true"}
