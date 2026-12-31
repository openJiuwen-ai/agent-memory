"""JiuwenSwarm provider local connection (F17 Task 16)."""

from __future__ import annotations

# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from jiuwen_memory.api import SHARED_PROJECT_SEARCH_HEADER, Scope
from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import (
    _LOCAL_TASK_TOOL,
    AgentMemoryClientError,
    AgentMemoryMemoryProvider,
    _LocalClient,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("drafts_only", [True, False], ids=["local", "personal-http"])
@pytest.mark.parametrize(("override", "expected"), [(None, True), (False, False), (True, True)])
def test_document_experience_skill_policy(tmp_path, drafts_only, override, expected):
    from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import _agent_default_config
    from jiuwen_memory_adapter.jiuwenswarm.pipeline_profiles import (
        configure_document_pipelines,
        configure_local_experience,
    )

    memory = _agent_default_config()
    memory["globals"]["write_document"] = True
    if override is not None:
        memory["globals"]["experience"] = {"skill": override}
    memory = configure_document_pipelines(memory)
    configure_local_experience(memory, tmp_path, drafts_only=drafts_only)
    policy = memory["globals"]["experience"]
    assert policy["skill"] is expected
    assert policy["default_space"] == "own"
    files = memory["constructor"]["experience"]["params"]["skill_files"]
    assert files["root"] == str(tmp_path / "skills")
    assert files.get("drafts_only", False) is drafts_only
    abstractor = memory["abstractor"]["experience_skill"]["params"]
    assert abstractor.get("drafts_only", False) is drafts_only


def test_local_task_tool_exposes_completion_to_the_host():
    request = _LOCAL_TASK_TOOL["parameters"]["properties"]["request"]
    assert set(request["properties"]["operation"]["enum"]) == {
        "find", "get", "create", "bind", "unbind", "close",
    }


def test_local_close_tool_passes_completion_to_the_current_host_turn(monkeypatch):
    provider = AgentMemoryMemoryProvider(connection="local", install_id="swarm-1")
    provider._client = client = _client()
    provider._initialized = True
    client._project = "default"
    client._connector_id = "swarm-1"
    client._actor = {"org": "local"}
    local_post = AsyncMock(return_value=(200, {"status": "completion_pending", "task_id": "a"}))
    monkeypatch.setattr(client, "_local_post", local_post)

    result = asyncio.run(provider.handle_tool_call(
        "agent_memory_continuity_task",
        {"request": {"operation": "close", "task_id": "a", "reason": "用户确认已完成"}},
        host_session_id="conversation-1", host_turn_id="turn-1",
    ))

    assert json.loads(result)["status"] == "completion_pending"
    local_post.assert_awaited_once_with("/local/hook/complete-task", {
        "host_session_id": "conversation-1", "turn_id": "turn-1", "task_id": "a",
        "reason": "用户确认已完成",
    })


class FakeService:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.last_options: dict | None = None
        self.leases = set()
        self.response = [200, {"view": {"items": [{"unit_id": "u1"}]}}]

    def respond(self, status, body):
        self.response[:] = (status, body)

    def post(self, path, payload, **kwargs):
        self.last_options = kwargs
        self.calls.append((path, payload))
        return tuple(self.response)

    def lease(self, install_id):
        self.leases.add(install_id)

    def release(self, install_id):
        self.leases.discard(install_id)


def _client():
    client = _LocalClient("codex-1")
    client._service = FakeService()
    client._is_initialized = True
    return client


@pytest.mark.parametrize("operation", ["bind", "close"])
def test_local_task_tool_recovers_the_unique_recalled_turn_for_its_session(operation):
    client = _client()
    client._project = "default"
    client._connector_id = "swarm-1"
    client._actor = {"org": "local"}

    async def run():
        for session_id, event_id in (("s1", "turn-1"), ("s2", "turn-2")):
            await client.prefetch_local(
                "question", project="default", duty="general", top_k=10,
                session_id=session_id, event_id=event_id, scene={"name": "agent"},
            )
        client._service.respond(200, {"status": "completion_pending"})
        return await client.task_for_session({"operation": operation, "task_id": "a"}, "s1")

    asyncio.run(run())
    path, payload = client._service.calls[-1]
    assert path.endswith("/complete-task" if operation == "close" else "/bind-task")
    assert payload["host_session_id"] == "s1"
    assert payload["turn_id"] == "turn-1", "never substitute another session's newer turn"


@pytest.mark.parametrize("operation", ["bind", "close"])
@pytest.mark.parametrize("background_first", [True, False])
def test_local_background_recall_does_not_block_current_task_turn(operation, background_first):
    client = _client()
    client._project = "default"
    client._connector_id = "swarm-1"
    client._actor = {"org": "local"}

    async def run():
        recalls = [("background-turn", True), ("current-turn", False)]
        if not background_first:
            recalls.reverse()
        for event_id, background in recalls:
            await client.prefetch_local(
                "question", project="default", duty="general", top_k=10,
                session_id="s1", event_id=event_id,
                scene={"name": "agent", "background": background},
            )
        client._service.respond(200, {"status": "completion_pending"})
        return await client.task_for_session({"operation": operation, "task_id": "a"}, "s1")

    asyncio.run(run())
    path, payload = client._service.calls[-1]
    assert path.endswith("/complete-task" if operation == "close" else "/bind-task")
    assert payload["turn_id"] == "current-turn"


@pytest.mark.parametrize("operation", ["bind", "close"])
def test_local_background_recall_preserves_the_same_foreground_turn(operation):
    client = _client()
    client._project = "default"
    client._connector_id = "swarm-1"
    client._actor = {"org": "local"}

    async def run():
        for background in (False, True):
            await client.prefetch_local(
                "question", project="default", duty="general", top_k=10,
                session_id="s1", event_id="current-turn",
                scene={"name": "agent", "background": background},
            )
        client._service.respond(200, {"status": "completion_pending"})
        return await client.task_for_session({"operation": operation, "task_id": "a"}, "s1")

    asyncio.run(run())
    assert client._service.calls[-1][1]["turn_id"] == "current-turn"


def test_local_close_rejects_ambiguous_turns_without_host_identity():
    from jiuwen_memory.api import ValidationError

    client = _client()
    client._project = "default"
    client._connector_id = "swarm-1"
    client._actor = {"org": "local"}

    async def run():
        for event_id in ("turn-1", "turn-2"):
            await client.prefetch_local(
                "question", project="default", duty="general", top_k=10,
                session_id="s1", event_id=event_id, scene={"name": "agent"},
            )
        with pytest.raises(ValidationError, match="multiple active memory turns"):
            await client.task_for_session({"operation": "close", "task_id": "a"}, "s1")
        assert len(client._service.calls) == 2, "ambiguous completion must not be submitted"
        await client.task_for_session(
            {"operation": "close", "task_id": "a"}, "s1", turn_id="turn-1",
        )

    asyncio.run(run())
    assert client._service.calls[-1][1]["turn_id"] == "turn-1"


def test_local_scene_recall_without_event_id_is_not_tracked():
    client = _client()
    asyncio.run(client.prefetch_local(
        "question", project="default", duty="general", top_k=10,
        session_id="s1", scene={"name": "agent"},
    ))
    assert client._active_turns == {}


def test_local_generated_non_scene_turn_replaces_unmatchable_previous_turn():
    client = _client()

    async def recall_twice():
        await client.prefetch_local(
            "first", project="default", duty="general", top_k=10, session_id="s1",
        )
        first_turn = client._turn_id
        await client.prefetch_local(
            "second", project="default", duty="general", top_k=10, session_id="s1",
        )
        return first_turn

    first_turn = asyncio.run(recall_twice())
    assert set(client._active_turns["s1"]) == {client._turn_id}
    assert first_turn not in client._active_turns["s1"]


def test_local_expired_active_turn_does_not_block_task_operation():
    import time

    client = _client()
    client._project = "default"
    client._connector_id = "swarm-1"
    client._actor = {"org": "local"}

    async def run():
        await client.prefetch_local(
            "question", project="default", duty="general", top_k=10,
            session_id="s1", event_id="orphaned-turn", scene={"name": "agent"},
        )
        client._active_turns["s1"]["orphaned-turn"] -= client._ACTIVE_TURN_TTL_SECONDS + 1
        client._active_turns["s1"]["another-turn"] = time.monotonic()
        client._service.respond(200, {"status": "completion_pending"})
        await client.task_for_session({"operation": "close", "task_id": "a"}, "s1")

    asyncio.run(run())
    assert client._service.calls[-1][1]["turn_id"] == "another-turn"


def test_local_completed_turn_is_not_reused_for_later_tool_calls():
    client = _client()
    asyncio.run(client.prefetch_local(
        "question", project="default", duty="general", top_k=10,
        session_id="s1", event_id="turn-1", scene={"name": "agent"},
    ))
    asyncio.run(client.sync_turn_local("question", "answer", session_id="s1",
                                       event_id="turn-1", is_scene=True))
    assert client._active_turns == {}, "finalized turns must not supply a later missing turn_id"


def test_local_close_surfaces_service_validation_error(monkeypatch):
    provider = AgentMemoryMemoryProvider(connection="local", install_id="swarm-1")
    provider._client = client = _client()
    provider._initialized = True
    client._project = "default"
    client._connector_id = "swarm-1"
    client._actor = {"org": "local"}
    local_post = AsyncMock(return_value=(
        400, {"error": "task completion requires a captured host turn"},
    ))
    monkeypatch.setattr(client, "_local_post", local_post)

    result = asyncio.run(provider.handle_tool_call(
        "agent_memory_continuity_task", {"request": {"operation": "close", "task_id": "a"}},
        host_session_id="s1",
    ))
    assert json.loads(result) == {
        "success": False, "error": "task completion requires a captured host turn",
    }


@pytest.mark.parametrize("verb", ["read_md_file", "edit_md_file"])
@pytest.mark.parametrize(("filename", "project", "expected"), [
    ("MEMORY.md", None, "installed-project"),
    ("MEMORY.md", "", ""),
    ("MEMORY.md", "explicit-project", "explicit-project"),
    ("USER.md", None, ""),
])
def test_local_memory_document_defaults_to_installed_project(
    monkeypatch, filename, project, expected, verb,
):
    client = _client()
    client._project = "installed-project"
    post = AsyncMock(return_value=[])
    monkeypatch.setattr(client, "_post_verb", post)
    provider = AgentMemoryMemoryProvider(connection="local", install_id="swarm-1")
    provider._client = client
    provider._initialized = True
    args = {"md_filename": filename}
    if project is not None:
        args["project"] = project
    if verb == "edit_md_file":
        args.update(old_text="old", new_text="new")

    result = asyncio.run(provider.handle_tool_call(f"agent_memory_{verb}", args))

    assert json.loads(result)["success"], result
    called_verb, payload = post.call_args.args
    assert called_verb == verb
    assert payload["context"].get("extensions", {}).get("coords", {}).get("project", "") == expected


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


def test_local_search_marks_only_the_scene_project_shared_read(monkeypatch):
    client = _client()
    post = AsyncMock(return_value={"items": []})
    monkeypatch.setattr(client, "_post_verb", post)

    asyncio.run(
        client.search_project_shared(
            "shared fact",
            Scope(org="local", space="proj", user="u1"),
        )
    )

    assert post.call_args.kwargs["request_headers"][SHARED_PROJECT_SEARCH_HEADER] == "1"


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
    from jiuwen_memory_entry.local.client import SYNC_REQUEST_TIMEOUT

    client = _client()
    asyncio.run(
        client.prefetch_local("q", project="p", duty="general", top_k=10, session_id="s1")
    )
    turn_id = client._turn_id
    assert turn_id
    assert client._service.last_options == {}
    asyncio.run(client.sync_turn_local("user", "assistant", session_id="s1"))
    assert client._service.last_options == {"timeout": SYNC_REQUEST_TIMEOUT}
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
    activities = [
        {"type": "tool_call", "tool_call_id": "a", "tool_name": "run",
         "tool_result_preview": "verified"},
        {"type": "tool_call", "tool_call_id": "b", "tool_name": "test"},
    ]
    asyncio.run(client.sync_turn_local("run", "done", event_id="other", activities=activities))
    payload = client._service.calls[-1][1]
    assert payload["turn_id"] == "other"
    assert [(s["tool"], s["result"]) for s in payload["steps"]] == [("run", "verified")]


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
    asyncio.run(client.sync_turn_local("user", "assistant", event_id="t1", is_scene=True))

    assert [payload["host_session_id"] for _, payload in client._service.calls] == [
        "swarm-1", "swarm-1",
    ], "an empty session must fall back to the install id instead of failing"


def test_service_error_degrades_to_an_empty_view():
    client = _client()
    client._service.respond(503, {})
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


def test_local_rejected_credentials_do_not_block_recovery():
    client = _client()
    client._http = AsyncMock()
    rejected = httpx.Response(401, json={"error": "AuthenticationError"})
    recovered = httpx.Response(200, json={"items": []})
    client._http.post.side_effect = [rejected] * 5 + [recovered]

    async def run():
        for _ in range(5):
            assert await client._post_verb("list", {}) is None
        assert not client.is_unavailable()
        assert await client._post_verb("list", {}) == {"items": []}

    asyncio.run(run())


@pytest.mark.parametrize("first", ["http", "hook", "lease"])
def test_local_rotation_recovers_all_transports(tmp_path, monkeypatch, first):
    from jiuwen_memory_entry.local import discovery
    from jiuwen_memory_entry.local.client import ServiceClient
    from jiuwen_memory_entry.local.home import MemoryHome

    home = MemoryHome(tmp_path)
    live = discovery.Discovery(1, 4321, 1, "nonce", home.canonical, 0)
    monkeypatch.setattr(discovery, "ensure_service", lambda _: live)
    monkeypatch.setattr(discovery, "live_discovery", lambda _: live)
    path = home.installs_dir / "swarm-1" / "token"
    path.parent.mkdir(parents=True)
    path.write_text("old")
    calls = []

    def service_request(self, method, endpoint, payload=None, *, timeout=None):
        calls.append((endpoint, self._token))
        if endpoint == "/local/status":
            return 200, dict(actor={"org": "local"}, connector_id="swarm-1", install_id="swarm-1",
                             project="proj", instance_nonce="nonce")
        return (200, {}) if self._token == "new" else (401, {"before_dispatch": True})

    async def send(self, request, **kwargs):
        if request.url.path == "/healthz":
            return httpx.Response(200, json={})
        token = request.headers["authorization"].split()[1]
        assert request.headers["x-test"] == "kept"
        calls.append((request.url.path, token))
        return httpx.Response(200 if token == "new" else 401, json={})

    monkeypatch.setattr(ServiceClient, "_call", service_request)
    monkeypatch.setattr(httpx.AsyncClient, "send", send)

    async def run():
        client = _LocalClient("swarm-1", home=str(tmp_path))
        await client.initialize()
        path.write_text("new")
        calls.clear()
        try:
            for method in [first, "http", "hook", "lease"]:
                if method == "http":
                    reply = await client._post("/v1/search", json={}, headers={"x-test": "kept"})
                    assert reply.status_code == 200
                elif method == "hook":
                    assert await client._local_post("/local/hook/recall", {}) == (200, {})
                else:
                    await asyncio.to_thread(client.lease)
        finally:
            await client.close()

    asyncio.run(run())
    assert [token for _, token in calls].count("old") == 1
    assert calls.count(("/local/status", "new")) == 1


@pytest.mark.parametrize("failure", ["late", "reconnect", "second_401", "different_actor"])
def test_local_hook_rotation_only_retries_same_identity_once(tmp_path, monkeypatch, failure):
    from jiuwen_memory_entry.local import discovery
    from jiuwen_memory_entry.local.client import ServiceClient
    from jiuwen_memory_entry.local.home import MemoryHome

    home = MemoryHome(tmp_path)
    live = discovery.Discovery(1, 4321, 1, "nonce", home.canonical, 0)
    monkeypatch.setattr(discovery, "live_discovery", lambda _: live)
    path = home.installs_dir / "swarm-1" / "token"
    path.parent.mkdir(parents=True)
    path.write_text("new")
    client = _LocalClient("swarm-1", home=str(tmp_path))
    client._api_key = "old"
    client._connected_home = home
    client._service = ServiceClient(live, "old")
    client._actor = {"org": "local"}
    client._connector_id = "swarm-1"
    client._project = "proj"
    sent = []

    def respond(self, method, endpoint, payload=None, *, timeout=None):
        if endpoint == "/local/status":
            actor = {"org": "other"} if failure == "different_actor" else client._actor
            return 200, dict(actor=actor, connector_id="swarm-1", install_id="swarm-1",
                             project="proj", instance_nonce="nonce")
        sent.append(self._token)
        if failure == "reconnect":
            client._service = ServiceClient(live, "unrelated")
        return 401, {"before_dispatch": failure != "late"}

    monkeypatch.setattr(ServiceClient, "_call", respond)
    status, _ = asyncio.run(client._local_post("/local/hook/capture", {}))
    assert status == 401
    assert sent == (["old", "new"] if failure == "second_401" else ["old"])
    if failure == "different_actor":
        monkeypatch.setattr(discovery, "ensure_service", lambda _: live)
        with pytest.raises(discovery.ServiceUnavailable, match="original installation"):
            asyncio.run(client._connect_local())
        assert client._api_key == "old"


def test_local_client_reconnects_before_retrying_connect_failure():
    client = _LocalClient("codex-1")
    client._is_initialized = True
    first = AsyncMock()
    first.post.side_effect = httpx.ConnectError(
        "service moved", request=httpx.Request("POST", "http://127.0.0.1:1/v1/search"),
    )
    second = AsyncMock()
    second.post.return_value = httpx.Response(200, json={"items": []})
    client._http = first

    async def reconnect(expected_http):
        assert expected_http is first
        client._http = second

    client._connect_local = AsyncMock(side_effect=reconnect)
    response = asyncio.run(client._post("/v1/search", json={}))

    assert response.status_code == 200
    client._connect_local.assert_awaited_once()
    first.post.assert_awaited_once()
    second.post.assert_awaited_once()


def test_local_client_concurrent_connect_failures_refresh_once():
    client = _LocalClient("codex-1")
    client._is_initialized = True

    class NewClient:
        async def post(self, *args, **kwargs):
            return httpx.Response(200, json={"items": []})

        async def aclose(self):
            pass

    refreshed = NewClient()

    async def reconnect():
        client._http = refreshed

    client._connect_local_locked = AsyncMock(side_effect=reconnect)

    async def round_trip():
        arrived = 0
        all_arrived = asyncio.Event()

        class OldClient:
            async def post(self, *args, **kwargs):
                nonlocal arrived
                arrived += 1
                if arrived == 2:
                    all_arrived.set()
                await all_arrived.wait()
                request = httpx.Request("POST", "http://127.0.0.1:1/v1/search")
                raise httpx.ConnectError("service moved", request=request)

            async def aclose(self):
                pass

        client._http = OldClient()
        return await asyncio.gather(
            client._post("/v1/search", json={}),
            client._post("/v1/search", json={}),
        )

    responses = asyncio.run(round_trip())

    assert [response.status_code for response in responses] == [200, 200]
    client._connect_local_locked.assert_awaited_once()


def test_local_client_reconnect_failure_degrades_continuity_call():
    from jiuwen_memory_entry.local.discovery import ServiceUnavailable

    client = _LocalClient("codex-1")
    client._is_initialized = True
    client._http = AsyncMock()
    client._http.post.side_effect = httpx.ConnectError(
        "service stopped", request=httpx.Request("POST", "http://127.0.0.1:1/v1/search"),
    )

    async def fail_reconnect(expected_http):
        client._http = None
        client._is_initialized = False
        raise ServiceUnavailable("memory service is unavailable")

    client._connect_local = AsyncMock(side_effect=fail_reconnect)

    for _ in range(2):
        result = asyncio.run(client.continuity_call("search", {"query": "q"}))
        assert result == {"status": "unknown", "error": "transport_unavailable"}
    client._connect_local.assert_awaited_once()


def test_local_reconnect_failure_keeps_existing_http_client(monkeypatch):
    from jiuwen_memory_entry.local.discovery import ServiceUnavailable

    client = _LocalClient("codex-1")
    old_http = AsyncMock()
    client._http = old_http
    client._is_initialized = True

    def fail_home():
        raise ServiceUnavailable("home unavailable")

    monkeypatch.setattr("jiuwen_memory_entry.local.home.resolve_home", fail_home)

    with pytest.raises(ServiceUnavailable, match="home unavailable"):
        asyncio.run(client._connect_local())

    assert client._http is old_http
    assert client._is_initialized is True
    old_http.aclose.assert_not_awaited()


def test_local_service_call_reconnects_after_service_unavailable():
    from urllib.error import URLError

    from jiuwen_memory_entry.local.discovery import ServiceUnavailable

    client = _LocalClient("codex-1")

    class MovedService:
        @staticmethod
        def post(path, payload):
            raise ServiceUnavailable("service moved") from URLError(
                ConnectionRefusedError("connection refused")
            )

    class CurrentService:
        @staticmethod
        def post(path, payload):
            return 200, {"path": path, "payload": payload}

    client._service = MovedService()

    async def reconnect():
        client._service = CurrentService()

    client._connect_local = AsyncMock(side_effect=reconnect)
    response = asyncio.run(client._local_post("/local/hook/recall", {"query": "q"}))

    assert response == (200, {"path": "/local/hook/recall", "payload": {"query": "q"}})
    client._connect_local.assert_awaited_once()


def test_local_service_call_degrades_when_reconnect_fails():
    from urllib.error import URLError

    from jiuwen_memory_entry.local.discovery import ServiceUnavailable

    client = _LocalClient("codex-1")

    class RefusedService:
        @staticmethod
        def post(path, payload):
            raise ServiceUnavailable("service moved") from URLError(
                ConnectionRefusedError("connection refused")
            )

    client._service = RefusedService()
    client._connect_local = AsyncMock(side_effect=FileNotFoundError("token removed"))

    result = asyncio.run(client._local_post("/local/hook/recall", {"query": "q"}))

    assert result == (503, {})
    client._connect_local.assert_awaited_once()


def test_local_service_call_degrades_when_retry_is_still_refused():
    from urllib.error import URLError

    from jiuwen_memory_entry.local.discovery import ServiceUnavailable

    client = _LocalClient("codex-1")

    class RefusedService:
        @staticmethod
        def post(path, payload):
            raise ServiceUnavailable("service moved") from URLError(
                ConnectionRefusedError("connection refused")
            )

    client._service = RefusedService()
    client._connect_local = AsyncMock()

    result = asyncio.run(client._local_post("/local/hook/recall", {"query": "q"}))

    assert result == (503, {})
    client._connect_local.assert_awaited_once()


def test_local_service_call_does_not_retry_a_read_timeout():
    from jiuwen_memory_entry.local.discovery import ServiceUnavailable

    client = _LocalClient("codex-1")

    class TimedOutService:
        @staticmethod
        def post(path, payload, **kwargs):
            raise ServiceUnavailable("memory service timed out") from TimeoutError(
                "read timed out"
            )

    client._service = TimedOutService()
    client._connect_local = AsyncMock()

    with pytest.raises(ServiceUnavailable, match="timed out"):
        asyncio.run(client._local_post("/local/hook/capture", {"turn_id": "t1"}))
    client._connect_local.assert_not_awaited()


def test_local_service_call_does_not_retry_a_malformed_response():
    from jiuwen_memory_entry.local.discovery import ServiceUnavailable

    client = _LocalClient("codex-1")

    class MalformedService:
        @staticmethod
        def post(path, payload, **kwargs):
            try:
                raise ValueError("invalid response JSON")
            except ValueError as exc:
                raise ServiceUnavailable("memory service returned invalid JSON") from exc

    client._service = MalformedService()
    client._connect_local = AsyncMock()

    with pytest.raises(ServiceUnavailable, match="invalid JSON"):
        asyncio.run(client._local_post("/local/hook/capture", {"turn_id": "t1"}))
    client._connect_local.assert_not_awaited()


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


@pytest.mark.parametrize(("scene", "project_options", "coordinates"), [
    ("agent", {}, {}),
    ("code", {"project": "repo"}, {}),
    ("team", {"project": "constructor"}, {"team": "team-1", "project": "repo"}),
    ("team", {"project": "repo"}, {"team": "team-1"}),
])
@pytest.mark.parametrize("installed", ["default", "custom", "repo"])
def test_local_scene_uses_hooks_for_recall_and_capture(
    scene, installed, project_options, coordinates,
):
    provider = AgentMemoryMemoryProvider(
        connection="local", install_id="swarm-1", local_scene=True, scene=scene,
        collective_coordinates=coordinates.copy(), **project_options,
    )
    provider._client = client = _client()
    client._project = installed
    provider._initialized = True
    provider._session_id = "s1"

    runtime = "repo" if scene == "agent" else "runtime"

    async def round_trip():
        client._service.respond(200, {"view": {"text": "project memory"}})
        assert await provider.prefetch(
            "question", project=runtime, event_id="native-turn",
        ) == "project memory"
        client._service.respond(200, {"status": "committed"})
        assert await provider.sync_turn(
            "question", "answer", project=runtime, event_id="native-turn",
        ) == {
            "status": "committed"
        }

    asyncio.run(round_trip())
    (recall_path, recall), (capture_path, capture) = client._service.calls
    assert (recall_path, capture_path) == ("/local/hook/recall", "/local/hook/capture")
    assert recall["scene"]["name"] == scene
    assert recall["scene"]["coordinates"] == coordinates
    assert recall["scene"]["project"] == "repo"
    assert recall["project"] == capture["project"] == installed
    assert "scene" not in capture
    assert capture["scene_route"]
    assert recall["host_session_id"] == capture["host_session_id"] == "s1"
    assert recall["turn_id"] == capture["turn_id"]
    assert "continuity" not in capture


def test_local_scene_failed_recall_logs_status_without_prompt(caplog):
    client = _client()
    client._service.respond(400, {"error": "private prompt"})
    result = asyncio.run(client.prefetch_local(
        "private prompt", project="alpha", duty=None, top_k=5, scene={"name": "team"},
    ))
    assert result == ""
    assert "recall" in caplog.text and "400" in caplog.text
    asyncio.run(client.sync_turn_local("private prompt", "answer", event_id="t1", is_scene=True))
    assert "capture" in caplog.text
    assert "private prompt" not in caplog.text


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
                "q", f"answer-{event_id}", is_scene=True, session_id="s1", event_id=event_id,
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
            "same question", "original answer", is_scene=True, project="p",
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
            "same question", "answer", is_scene=True, project="p", session_id="s1",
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


def test_local_bind_without_task_id_fails_as_before(monkeypatch):
    provider = AgentMemoryMemoryProvider(connection="local", install_id="swarm-1")
    provider._client = client = _client()
    provider._initialized = True
    client._project = "default"
    client._connector_id = "swarm-1"
    client._actor = {"org": "local"}
    local_post = AsyncMock(return_value=(400, {"message": "task_id is required"}))
    monkeypatch.setattr(client, "_local_post", local_post)

    result = asyncio.run(provider.handle_tool_call(
        "agent_memory_continuity_task",
        {"request": {"operation": "bind"}},
        host_session_id="conversation-1",
    ))

    assert json.loads(result) == {"success": False, "error": "task_id is required"}
    local_post.assert_awaited_once_with("/local/hook/bind-task", {
        "host_session_id": "conversation-1", "turn_id": "", "task_id": "",
    })


def test_local_bind_ignores_extra_request_arguments(monkeypatch):
    provider = AgentMemoryMemoryProvider(connection="local", install_id="swarm-1")
    provider._client = client = _client()
    provider._initialized = True
    client._project = "default"
    client._connector_id = "swarm-1"
    client._actor = {"org": "local"}
    local_post = AsyncMock(return_value=(200, {"status": "switched", "task_id": "task-b"}))
    monkeypatch.setattr(client, "_local_post", local_post)

    request_schema = _LOCAL_TASK_TOOL["parameters"]["properties"]["request"]
    assert request_schema["additionalProperties"] is True

    result = asyncio.run(provider.handle_tool_call(
        "agent_memory_continuity_task",
        {"request": {"operation": "bind", "task_id": "task-b", "usage": "extra"}},
        host_session_id="conversation-1",
    ))

    assert json.loads(result) == {"status": "switched", "task_id": "task-b"}
    local_post.assert_awaited_once_with("/local/hook/bind-task", {
        "host_session_id": "conversation-1", "turn_id": "", "task_id": "task-b",
    })


def test_non_boolean_portal_option_is_rejected():
    with pytest.raises(ValueError):
        AgentMemoryMemoryProvider(portal={"enabled": "yes"})
