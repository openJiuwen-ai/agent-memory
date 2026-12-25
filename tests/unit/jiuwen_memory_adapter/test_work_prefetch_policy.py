# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Wire compatibility and isolation of the Work prefetch policy hint."""

import asyncio
import json
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, create_autospec

import httpx
import pytest

from jiuwen_memory.api import COLLECTIVE_CONTEXT_HEADER, SHARED_PROJECT_SEARCH_HEADER, Scope
from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import (
    _HttpClient,
    _InProcessClient,
    _LocalClient,
)
from jiuwen_memory_adapter.jiuwenswarm.base_document_scene import BaseDocumentScene
from jiuwen_memory_adapter.jiuwenswarm.coding_memory import CodingMemoryScene
from jiuwen_memory_adapter.jiuwenswarm.memory_scene import MemorySceneContext
from jiuwen_memory_adapter.jiuwenswarm.scene_turn import prefetch_scene_memories
from jiuwen_memory_adapter.jiuwenswarm.team_memory import TeamMemoryScene
from jiuwen_memory_adapter.jiuwenswarm.work_memory import WorkMemoryScene
from tests.support.whitebox import set_private

pytestmark = pytest.mark.unit

_HEADER = "X-Jiuwen-Memory-Recall-Policy"
_POLICY = "jiuwenswarm.work.prefetch.default.v1"


def _context(client):
    return MemorySceneContext(
        client=client, scope=Scope(org="org", space="space", user="user", agent="work"),
        prepare=str.strip, video_enabled=lambda: False,
        continuity_enabled=False, continuity_mode="",
    )


@asynccontextmanager
async def _http_context(client, respond):
    async with httpx.AsyncClient(
        base_url="http://memory.test", transport=httpx.MockTransport(respond),
    ) as transport:
        set_private(client, "_http", transport)
        set_private(client, "_is_initialized", True)
        yield _context(client)


@pytest.mark.parametrize(("options", "limit", "policy"), [
    ({}, 5, _POLICY), ({"top_k": None}, 5, _POLICY), ({"top_k": 0}, 5, _POLICY),
    ({"top_k": 5}, 5, None), ({"top_k": 17}, 17, None), ({"top_k": 100}, 50, None),
    ({"top_k": False}, 5, None), ({"top_k": ""}, 5, None), ({"top_k": 0.0}, 5, None),
], ids=["omitted", "none", "zero", "five", "custom", "capped", "false", "empty", "float-zero"])
def test_work_prefetch_preserves_legacy_body_and_host_headers(options, limit, policy):
    class HostClient(_HttpClient):
        def _request_headers(self):
            return {"X-Principal-Id": "user"}

    requests = []
    # A policy-aware server may return more than the legacy limit in the request.
    count = 8 if policy else limit

    def respond(request):
        requests.append(request)
        if request.url.path == "/v1/read_md_file":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"items": [{"content": f"fact-{i}"} for i in range(count)]})

    async def run():
        client = HostClient("http://memory.test", identity_org="org", identity_user="user")
        async with _http_context(client, respond) as ctx:
            return await WorkMemoryScene().prefetch(ctx, "query", project="demo", **options)

    result = asyncio.run(run())
    (search,) = [req for req in requests if req.url.path == "/v1/search"]
    assert search.headers.get(_HEADER) == policy
    assert search.headers["X-Principal-Id"] == "user"
    assert all(_HEADER not in req.headers for req in requests if req is not search)
    body = json.loads(search.content)
    assert set(body) == {"query", "context", "filters", "disclosure", "top_k"}
    assert body["top_k"] == limit
    assert set(body["context"]) == {"scope"}
    assert body["context"]["scope"]["space"] == "space"
    assert body["filters"]["system_metadata.project"] == {"eq": "demo"}
    assert body["filters"]["system_metadata.is_credential"] == {"ne": "true"}
    assert result.count("- fact-") == count


def test_policy_is_request_local_during_parallel_searches():
    calls = []

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def respond(request):
            body = json.loads(request.content)
            if request.url.path == "/v1/read_md_file":
                size = 21 if body["md_filename"] == "USER.md" else 0
                units = [{"id": str(i), "segments": [{"content": str(i)}]} for i in range(size)]
                return httpx.Response(200, json=units)
            shared = COLLECTIVE_CONTEXT_HEADER in request.headers
            calls.append((body["query"], body["top_k"], shared, request.headers.get(_HEADER)))
            if body["query"] == "auto" and not shared and body["top_k"] == 5:
                started.set()
                await release.wait()
            return httpx.Response(200, json={"items": []})

        async with _http_context(_HttpClient("http://memory.test"), respond) as ctx:
            work = WorkMemoryScene()
            bound = replace(ctx, collective={"project": "demo"})
            async with asyncio.timeout(1), asyncio.TaskGroup() as group:
                group.create_task(prefetch_scene_memories(
                    work, "agent", bound, "auto", project="demo",
                ))
                await started.wait()
                await asyncio.gather(
                    work.prefetch(ctx, "background", background=True),
                    work.handle_tool_call(ctx, "agent_memory_search", {"query": "tool"}),
                    work.handle_tool_call(
                        ctx, "agent_memory_search", {"query": "five", "top_k": 5},
                    ),
                    CodingMemoryScene("demo").prefetch(ctx, "code"),
                    TeamMemoryScene("demo").prefetch(ctx, "team"),
                )
                release.set()

    asyncio.run(run())
    assert Counter(calls) == Counter([
        ("auto", 5, False, _POLICY), ("auto", 5, True, None), ("auto", 3, False, None),
        ("tool", 10, False, None), ("five", 5, False, None),
        ("code", 5, False, None), ("team", 5, False, None),
    ])


def test_local_prefetch_preserves_shared_project_route():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"items": []} if request.url.path == "/v1/search" else [])

    async def run():
        async with _http_context(_LocalClient("swarm"), respond) as ctx:
            with pytest.raises(NotImplementedError):
                await ctx.client.search_work_prefetch_default("query", ctx.scope, filters={})
            await WorkMemoryScene().prefetch(ctx, "query")

    asyncio.run(run())
    (search,) = [req for req in requests if req.url.path == "/v1/search"]
    assert json.loads(search.content)["top_k"] == 5
    assert search.headers[SHARED_PROJECT_SEARCH_HEADER] == "1"
    assert _HEADER not in search.headers


def test_sdk_prefetch_retains_local_default():
    assert _InProcessClient.supports_work_prefetch_policy() is False
    assert _LocalClient.supports_work_prefetch_policy() is False
    client = create_autospec(_InProcessClient, instance=True)
    client.supports_work_prefetch_policy.return_value = False
    client.read_md_file.return_value = []
    client.search.return_value = [{"content": "fact"}]
    result = asyncio.run(WorkMemoryScene().prefetch(_context(client), "query"))
    assert "fact" in result
    client.search.assert_awaited_once()
    assert client.search.await_args.kwargs["top_k"] == 5


class _LegacyClient:
    def __init__(self):
        self.search = AsyncMock(return_value=[{"content": "default"}])
        self.read_md_file = AsyncMock(return_value=[])


class _PolicyClient(_LegacyClient):
    @staticmethod
    def supports_work_prefetch_policy():
        return True


def test_legacy_prefetch_client_without_optional_method():
    client = _LegacyClient()
    result = asyncio.run(WorkMemoryScene().prefetch(_context(client), "query"))
    assert "default" in result
    client.search.assert_awaited_once()
    assert client.search.await_args.kwargs["top_k"] == 5


def test_shared_scope_takes_precedence_over_policy():
    client = _PolicyClient()
    client.supports_project_shared_search = Mock(return_value=True)
    client.search_project_shared = AsyncMock(return_value=[{"content": "shared"}])
    client.search_work_prefetch_default = AsyncMock()
    result = asyncio.run(WorkMemoryScene().prefetch(_context(client), "query", project="demo"))
    assert "shared" in result
    client.search_project_shared.assert_awaited_once()
    options = client.search_project_shared.await_args.kwargs
    assert options["top_k"] == 5
    assert options["filters"]["system_metadata.project"] == {"eq": "demo"}
    client.search_work_prefetch_default.assert_not_awaited()
    client.search.assert_not_awaited()


@pytest.mark.parametrize("missing", [True, False])
def test_policy_failure_propagates_without_implicit_retry(missing):
    client = _PolicyClient()
    if not missing:
        client.search_work_prefetch_default = AsyncMock(side_effect=TimeoutError("timeout"))
    with pytest.raises(NotImplementedError if missing else TimeoutError):
        asyncio.run(BaseDocumentScene.search_memory_client(
            client, "query", _context(client).scope, top_k=5, filters={},
            work_prefetch_default=True,
        ))
    if not missing:
        client.search_work_prefetch_default.assert_awaited_once()
    client.search.assert_not_awaited()
