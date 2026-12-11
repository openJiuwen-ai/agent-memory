"""JiuwenSwarm provider local connection (F17 Task 16)."""

from __future__ import annotations

# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from jiuwen_memory.api import Scope
from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import (
    AgentMemoryClientError,
    AgentMemoryMemoryProvider,
    _LocalClient,
)

pytestmark = pytest.mark.unit


class FakeService:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.leases = set()
        self.response = (200, {"view": {"items": [{"unit_id": "u1"}]}})

    def post(self, path, payload, **kwargs):
        self.calls.append((path, payload))
        return self.response

    def lease(self, install_id):
        self.leases.add(install_id)

    def release(self, install_id):
        self.leases.discard(install_id)


def _client():
    client = _LocalClient("codex-1")
    client._service = FakeService()
    client._is_initialized = True
    return client


@pytest.mark.parametrize("user,document,initialized", [
    ("swarm-user", True, True),
    ("", True, True),
    ("swarm-user", False, True),
    ("swarm-user", True, False),
])
def test_public_local_collective_membership(user, document, initialized):
    provider = AgentMemoryMemoryProvider(connection="local", install_id="swarm-1")
    client = _LocalClient("swarm-1")
    client._actor = {"org": "local", "user": user}
    client._project = "default"
    client.collective_document = document
    provider._client = client
    provider._initialized = initialized

    membership = provider.local_collective_membership()

    if document and initialized:
        assert membership.owner == ("local", "default", user)
        assert membership.enroll_collective == client.enroll_collective
        assert membership.attach_collective == client.attach_collective
        assert membership.active_collective_members == client.active_collective_members
        assert membership.detach_collective == client.detach_collective
    else:
        assert membership is None


def test_scope_payload_is_the_sdk_five_dimension_mapping():
    client = _LocalClient("codex-1")
    scope = Scope(org="local", space="proj", user="u1", agent="a1", session="s1")
    assert client._scope_payload(scope) == {
        "org": "local",
        "space": "proj",
        "user": "u1",
        "agent": "a1",
        "session": "s1",
    }


def test_prefetch_sends_project_duty_and_top_k():
    client = _client()
    text = asyncio.run(
        client.prefetch_local(
            "why", project="proj", duty=["diagnosis"], top_k=4, event_id="t1",
            session_id="s1",
        )
    )
    path, payload = client._service.calls[0]
    assert path == "/local/hook/recall"
    assert payload["project"] == "proj"
    assert payload["duty"] == ["diagnosis"]
    assert payload["top_k"] == 4
    assert payload["turn_id"] == "t1"
    assert json.loads(text)["items"] == [{"unit_id": "u1"}]


def test_generated_turn_id_is_reused_by_sync_turn():
    client = _client()
    asyncio.run(
        client.prefetch_local("q", project="p", duty="general", top_k=10, session_id="s1")
    )
    turn_id = client._turn_id
    assert turn_id
    asyncio.run(client.sync_turn_local("user", "assistant", session_id="s1"))
    path, payload = client._service.calls[-1]
    assert path == "/local/hook/capture"
    assert payload["turn_id"] == turn_id
    assert client._turn_id == ""


def test_sync_turn_without_turn_id_does_not_write():
    client = _client()
    assert asyncio.run(client.sync_turn_local("u", "a", session_id="s1")) is None
    assert client._service.calls == []


def test_explicit_event_id_wins():
    client = _client()
    asyncio.run(
        client.prefetch_local("q", project="p", duty="general", top_k=10, event_id="evt")
    )
    asyncio.run(client.sync_turn_local("u", "a", event_id="other"))
    assert client._service.calls[-1][1]["turn_id"] == "other"


def test_scene_turn_without_a_session_id_uses_the_install_id():
    client = _LocalClient("swarm-1")
    client._service = FakeService()
    client._is_initialized = True
    scene = {"name": "team", "project": "p", "coordinates": {"team": "team-1"}}

    asyncio.run(
        client.prefetch_local(
            "q", project="p", duty="general", top_k=10, event_id="t1", scene=scene
        )
    )
    asyncio.run(client.sync_turn_local("user", "assistant", event_id="t1", scene_project="p"))

    assert [payload["host_session_id"] for _, payload in client._service.calls] == [
        "swarm-1", "swarm-1",
    ], "an empty session must fall back to the install id instead of failing"


def test_service_error_degrades_to_an_empty_view():
    client = _client()
    client._service.response = (503, {})
    text = asyncio.run(client.prefetch_local("q", project="p", duty="general", top_k=10))
    view = json.loads(text)
    assert view["items"] == []
    assert view["gaps"][0]["code"] == "local_unavailable"


def test_lease_and_release_go_through_the_service():
    client = _client()
    other = _client()
    other._service = client._service
    client.lease()
    client.lease()
    other.lease()
    assert len(client._service.leases) == 2
    client.release()
    assert client._service.leases == {other._lease_id}
    other.release()
    assert not client._service.leases


def test_local_connection_requires_install_id():
    with pytest.raises(ValueError):
        AgentMemoryMemoryProvider(connection="local")
    with pytest.raises(ValueError):
        AgentMemoryMemoryProvider(connection="local", install_id="i", base_url="http://x")
    with pytest.raises(ValueError):
        AgentMemoryMemoryProvider(connection="telnet")


class FakeLocal:
    def __init__(self):
        self.prefetch_kwargs = {}
        self.sync_kwargs = {}
        self.released = False
        self.closed = False

    async def prefetch_local(self, query, **kwargs):
        self.prefetch_kwargs = {"query": query, **kwargs}
        return json.dumps({"items": []})

    async def sync_turn_local(self, user_msg, assistant_msg, **kwargs):
        self.sync_kwargs = {"user": user_msg, "assistant": assistant_msg, **kwargs}
        return {"status": "committed"}

    def release(self):
        self.released = True

    async def close(self):
        self.closed = True


def _provider():
    provider = AgentMemoryMemoryProvider(connection="local", install_id="codex-1")
    provider._client = FakeLocal()
    provider._initialized = True
    provider._session_id = "s1"
    return provider


def test_provider_prefetch_delegates_project_duty_and_top_k():
    provider = _provider()
    asyncio.run(
        provider.prefetch(
            "q", scope={"space": "proj"}, duty=["diagnosis"], top_k=3, event_id="t9"
        )
    )
    kwargs = provider._client.prefetch_kwargs
    assert kwargs["project"] == "proj"
    assert kwargs["duty"] == ["diagnosis"]
    assert kwargs["top_k"] == 3
    assert kwargs["event_id"] == "t9"
    assert kwargs["session_id"] == "s1"


def test_provider_sync_turn_delegates_and_shutdown_releases():
    provider = _provider()
    assert asyncio.run(provider.sync_turn("user", "assistant", event_id="t1")) == {
        "status": "committed"
    }
    assert provider._client.sync_kwargs["event_id"] == "t1"
    fake = provider._client
    asyncio.run(provider.shutdown())
    assert fake.released is True, "shutdown must release the lease"
    assert fake.closed is True, "shutdown must close the client"
    assert provider._client is None


def test_local_scene_uses_hooks_for_recall_and_capture():
    provider = AgentMemoryMemoryProvider(
        connection="local", install_id="swarm-1", local_scene=True, scene="code", project="repo",
    )
    provider._client = client = _client()
    provider._initialized = True
    provider._session_id = "s1"

    async def round_trip():
        client._service.response = (200, {"view": {"text": "project memory"}})
        assert await provider.prefetch(
            "question", project="repo", event_id="native-turn",
        ) == "project memory"
        client._service.response = (200, {"status": "committed"})
        assert await provider.sync_turn(
            "question", "answer", project="repo", event_id="native-turn",
        ) == {
            "status": "committed"
        }

    asyncio.run(round_trip())
    (recall_path, recall), (capture_path, capture) = client._service.calls
    assert (recall_path, capture_path) == ("/local/hook/recall", "/local/hook/capture")
    assert recall["scene"]["name"] == "code"
    assert recall["scene"]["project"] == "repo"
    assert recall["project"] == "repo"
    assert capture["project"] == "repo"
    assert recall["host_session_id"] == capture["host_session_id"] == "s1"
    assert recall["turn_id"] == capture["turn_id"]
    assert "continuity" not in capture


def test_local_scene_repeated_prompts_can_complete_in_reverse_order():
    client = _client()

    async def round_trip():
        for event_id in ("first", "second"):
            await client.prefetch_local(
                "q", project="", duty="general", top_k=10, scene={"project": "p"}, session_id="s1",
                event_id=event_id,
            )
        for event_id in ("second", "first"):
            await client.sync_turn_local(
                "q", f"answer-{event_id}", scene_project="p", session_id="s1", event_id=event_id,
            )

    asyncio.run(round_trip())
    recalls = [payload["turn_id"] for path, payload in client._service.calls
               if path.endswith("/recall")]
    captures = [(payload["turn_id"], payload["answer"]) for path, payload in client._service.calls
                if path.endswith("/capture")]
    assert recalls == ["first", "second"]
    assert captures == [("second", "answer-second"), ("first", "answer-first")]


def test_local_scene_capture_survives_many_recalls_and_client_recreation():
    client = _client()
    replacement = _client()
    replacement._service = client._service

    async def round_trip():
        for index in range(33):
            await client.prefetch_local(
                "same question", project="p", duty="general", top_k=10, scene={"project": "p"},
                event_id=f"turn-{index}", session_id="s1",
            )
        await replacement.sync_turn_local(
            "same question", "original answer", scene_project="p", project="p",
            event_id="turn-0", session_id="s1",
        )

    asyncio.run(round_trip())
    path, capture = replacement._service.calls[-1]
    assert path.endswith("/capture")
    first_recall = client._service.calls[0][1]
    assert capture["turn_id"] == first_recall["turn_id"] == "turn-0"
    assert capture["host_session_id"] == first_recall["host_session_id"] == "s1"
    assert capture["project"] == first_recall["project"] == "p"


def test_local_scene_without_event_id_recalls_but_does_not_guess_capture():
    client = _client()

    async def round_trip():
        for _ in range(2):
            await client.prefetch_local(
                "same question", project="p", duty="general", top_k=10,
                scene={"project": "p"}, session_id="s1",
            )
        return await client.sync_turn_local(
            "same question", "answer", scene_project="p", project="p", session_id="s1",
        )

    assert asyncio.run(round_trip()) == {
        "status": "not_written", "reason": "scene capture requires a stable event_id",
    }
    assert all(path.endswith("/recall") for path, _ in client._service.calls)


@pytest.mark.parametrize(("verb", "endpoint"), [
    ("search", "recall"),
    ("list", "recall"),
    ("read_md_file", "recall"),
    ("profile-summary-prefetch", "recall"),
    ("add", "capture"),
    ("batch_add", "capture"),
    ("edit_md_file", "capture"),
    ("evolve", "capture"),
])
def test_local_explicit_memory_transport_uses_v1_even_on_error(verb, endpoint):
    client = _client()
    calls = []

    def send(request):
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(403, json={"error": "PermissionDeniedError"})

    async def invoke():
        async with httpx.AsyncClient(
            base_url="http://127.0.0.1", transport=httpx.MockTransport(send),
        ) as http:
            client._http = http
            assert await client._post_verb(verb, {}, write=endpoint == "capture") is None

    asyncio.run(invoke())
    assert calls == [(f"/v1/{verb}", {})]


def test_local_task_tool_returns_client_error_as_tool_failure(monkeypatch):
    provider = AgentMemoryMemoryProvider(connection="local", install_id="swarm-1")
    provider._client = client = _client()
    provider._initialized = True
    task_call = AsyncMock(side_effect=AgentMemoryClientError("Memory task request failed."))
    monkeypatch.setattr(client, "task_for_session", task_call)
    request = {"operation": "find"}

    result = asyncio.run(provider.handle_tool_call(
        "agent_memory_continuity_task", {"request": request}, host_session_id="conversation-1",
    ))

    assert json.loads(result) == {"success": False, "error": "Memory task request failed."}
    task_call.assert_awaited_once_with(request, "conversation-1")


def test_local_bind_tool_posts_the_current_host_turn(monkeypatch):
    provider = AgentMemoryMemoryProvider(connection="local", install_id="swarm-1")
    provider._client = client = _client()
    provider._initialized = True
    client._project = "default"
    client._connector_id = "swarm-1"
    client._actor = {"org": "local"}
    local_post = AsyncMock(return_value=(200, {"status": "switched", "task_id": "task-b"}))
    monkeypatch.setattr(client, "_local_post", local_post)

    result = asyncio.run(provider.handle_tool_call(
        "agent_memory_continuity_task",
        {"request": {"operation": "bind", "task_id": "task-b"}},
        host_session_id="conversation-1",
        host_turn_id="turn-1",
    ))

    assert json.loads(result)["status"] == "switched"
    local_post.assert_awaited_once_with("/local/hook/bind-task", {
        "host_session_id": "conversation-1", "turn_id": "turn-1", "task_id": "task-b",
    })


def test_non_boolean_portal_option_is_rejected():
    with pytest.raises(ValueError):
        AgentMemoryMemoryProvider(portal={"enabled": "yes"})
