# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Keep indexed Team references within the source budget and the submitting Agent."""

import asyncio
import json

import pytest

from jiuwen_memory.api import COLLECTIVE_MAX_SOURCE_CHARS, COLLECTIVE_MAX_SOURCE_SEGMENTS
from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import AgentMemoryMemoryProvider
from jiuwen_memory_adapter.jiuwenswarm.team_memory import TeamTurnContext

pytestmark = pytest.mark.unit


def test_team_context_reserves_source_budget_for_current_evidence():
    history = TeamTurnContext()
    binding = ("team", "session")
    current = {"id": "current", "role": "user", "text": "a"}
    history.prepare(binding, [current])
    for text in "12345":
        history.remember(binding, [dict(current, text=text)], "2026-12-29T23:59:00+08:00")
    assert [part["text"] for part in history.prepare(binding, [current])] == list("a2345")
    full = [dict(current, id=str(i)) for i in range(COLLECTIVE_MAX_SOURCE_SEGMENTS)]
    assert history.prepare(binding, full) == full
    selected = dict(
        current, text="a" * (COLLECTIVE_MAX_SOURCE_CHARS - 1),
        selection={"question": "?", "description": ""},
    )
    assert history.prepare(binding, [selected]) == [selected]
    assert history.prepare(binding, full[:-1])[-1]["text"] == "5"
    history.remember(binding, [selected], "2026-12-29T23:59:01+08:00")
    assert history.prepare(binding, [current]) == [current]


def test_queued_team_turn_keeps_original_agent_after_reinitialize(monkeypatch):
    import httpx

    writes = []

    async def run():
        started, queued, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def respond(request):
            if request.url.path == "/healthz":
                return httpx.Response(200, json={"collective_index": True})
            assert request.url.path == "/v1/add"
            body = json.loads(request.content)
            sources = body["system_metadata"]["sources"]
            writes.append((body["scope"]["agent"], [(s["role"], s["text"]) for s in sources]))
            if len(writes) == 1:
                started.set()
                await release.wait()
            return httpx.Response(200, json=[])

        client = httpx.AsyncClient
        monkeypatch.setattr(
            httpx, "AsyncClient",
            lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
        )
        provider = AgentMemoryMemoryProvider(
            base_url="https://memory.test", api_key="test-only", identity_org="org",
            identity_user="alice", space="bot", managed_http=True, scene="team",
            project="payments", collective_coordinates={"team": "alice:payments"},
        )
        identity = {"scope_id": "org", "user_id": "alice", "session_id": ""}

        async def capture(text):
            if text == "approve":
                # The waiter resumes when this task yields on the first turn's lock.
                queued.set()
            result = await provider.sync_turn("", "", host_session_id="same-session", sources=[
                {"id": "u", "role": "user", "text": text},
            ])
            assert result is not None

        try:
            await provider.initialize(agent_id="expert_A", **identity)
            async with asyncio.timeout(5), asyncio.TaskGroup() as group:
                group.create_task(capture("proposal"))
                await started.wait()
                group.create_task(capture("approve"))
                await queued.wait()
                await provider.initialize(agent_id="expert_B", **identity)
                release.set()
            await capture("review")
        finally:
            await provider.shutdown()

    asyncio.run(run())
    assert writes == [
        ("expert_A", [("user", "proposal")]),
        ("expert_A", [("user", "approve"), ("user_context", "proposal")]),
        ("expert_B", [("user", "review")]),
    ]
