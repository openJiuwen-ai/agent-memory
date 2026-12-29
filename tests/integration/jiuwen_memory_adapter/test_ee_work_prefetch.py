# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Work and Team prefetch over the authenticated JiuwenSwarm EE HTTP boundary."""

import asyncio
import json
import runpy
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import asdict
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import Dimension, Member, Scope
from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import AgentMemoryMemoryProvider
from jiuwen_memory_entry.core.config_loader import load_layer
from jiuwen_memory_entry.core.profiles import OFFLINE, load_config
from tests.support.whitebox import private

pytestmark = pytest.mark.integration
_EE = Path(__file__).resolve().parents[3] / "docker/jiuwenswarm-ee/serve.py"
_KEY = "test-gateway"
_CONFIG = """
memory_api:
  # Keep the checkpoint numbers in distinct buckets for offline vector deduplication.
  globals: {embedder_dim: 512}
  engine:
    default: agent
  security:
    default:
      target: standard
      params:
        authenticator:
          target: trusted
          params:
            gateway_key: test-gateway
            key_store: {target: memory}
        rate_limiter: {target: token_bucket, params: {capacity: 100}}
"""


@pytest.mark.parametrize(("limit", "document"), [
    pytest.param(None, False, id="legacy-yaml"),
    pytest.param(8, False, id="configured-yaml"),
    pytest.param(50, False, id="maximum"),
    pytest.param(3, True, id="document"),
])
def test_ee_yaml_only_changes_implicit_work_prefetch(tmp_path, limit, document):
    """Changing the server YAML must reach the prompt without changing explicit searches."""
    path = tmp_path / "config.yml"
    policy = ""
    if limit is not None:
        policy = f"http:\n  jiuwenswarm:\n    work:\n      prefetch_top_k: {limit}\n"
    path.write_text(_CONFIG + policy, encoding="utf-8")
    layer = load_layer(str(path))
    if document:
        from tests.unit.api.test_document_security_lifecycle import _doc_config

        layer["memory_api"].update(_doc_config(tmp_path / "docs", watch=False))
    with _serve(load_config([OFFLINE, layer])) as url:
        asyncio.run(_exercise_work(url, limit or 5))


@contextmanager
def _serve(config):
    server_class = runpy.run_path(str(_EE))["EnterpriseHttpServer"]
    with closing(server_class.build(config)) as server:
        server.gateway_key = _KEY
        server.portal_enabled = False
        with ThreadingHTTPServer(("127.0.0.1", 0), server.handler_cls()) as httpd:
            thread = Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01})
            thread.start()
            try:
                yield f"http://127.0.0.1:{httpd.server_port}"
            finally:
                httpd.shutdown()
                thread.join(timeout=5)
                assert not thread.is_alive()


def test_indexed_team_context_is_session_local_and_never_a_source(tmp_path, monkeypatch):
    from jiuwen_memory.common.errors import LLMTimeoutError
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM

    prompts = []

    def extract(_self, messages, **_kwargs):
        prompts.append(json.loads(messages[-1].content))
        if len(prompts) == 1:
            raise LLMTimeoutError("model timed out")
        return "[]"

    monkeypatch.setattr(EchoLLM, "chat", extract)
    path = tmp_path / "config.yml"
    path.write_text(_CONFIG, encoding="utf-8")
    with _serve(load_config([OFFLINE, load_layer(str(path))])) as url:
        asyncio.run(_exercise_team(url, monkeypatch))
    assert len(prompts) == 3
    reference, = prompts[1]["recent_user_context"]
    assert reference["text"] == "proposed change"
    assert prompts[0]["observation_date"] == reference["observation_date"] == "2026-12-29"
    assert prompts[1]["observation_date"] == "2026-12-30"
    assert [s["text"] for s in prompts[1]["source_segments"]] == ["approved", "reply"]
    assert "recent_user_context" not in prompts[2]


async def _exercise_team(url, monkeypatch):
    import httpx

    from jiuwen_memory_adapter.jiuwenswarm import agent_memory_provider
    from jiuwen_memory_adapter.jiuwenswarm.scene_read import AgentMemoryClientError

    provider = AgentMemoryMemoryProvider(
        base_url=url, api_key=_KEY, identity_org="org", identity_user="alice",
        space="bot", managed_http=True, scene="team", project="payments",
        collective_coordinates={"team": "alice:payments"},
    )
    identity = {"scope_id": "org", "user_id": "alice", "agent_id": "expert", "session_id": ""}

    async def unavailable(_client, path):
        assert path == "/healthz"
        return httpx.Response(503)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(httpx.AsyncClient, "get", unavailable)
            with pytest.raises(AgentMemoryClientError, match="storage capability"):
                await provider.initialize(**identity)
        assert not provider.is_initialized
        await provider.initialize(**identity)
        client = private(provider, "_client")
        assert client.collective_index and not client.collective_document
        private(client, "_http").headers.update({"X-Space-Id": "bot"})
        assert {s["name"] for s in provider.get_tool_schemas()} == {
            "team_memory_search", "team_memory_write",
        }

        async def capture(session, text):
            result = await provider.sync_turn("", "", host_session_id=session, sources=[
                {"id": "u", "role": "user", "text": text},
                {"id": "a", "role": "assistant", "text": "reply"},
            ])
            assert (result is None) == (text == "proposed change")

        # Queue the first turn before local midnight, then submit both writes after it.
        queued = asyncio.Event()
        now = datetime(2026, 12, 29, 23, 59).astimezone()

        def observe(tz):
            queued.set()
            return now.astimezone(tz)

        with monkeypatch.context() as patch:
            patch.setattr(agent_memory_provider, "datetime", SimpleNamespace(now=observe))
            async with asyncio.TaskGroup() as tasks:
                async with private(provider, "_team_context").lock:
                    tasks.create_task(capture("a", "proposed change"))
                    await asyncio.wait_for(queued.wait(), timeout=5)
                    now = datetime(2026, 12, 30, 0, 1).astimezone()
                    tasks.create_task(capture("a", "approved"))
        await capture("b", "new chat")
    finally:
        await provider.shutdown()


def test_indexed_team_profile_is_shared_only_with_same_user_and_bot(tmp_path, monkeypatch):
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM

    fact = "retail reports should use a blue legend"

    def extract(_self, messages, **_kwargs):
        source, = json.loads(messages[-1].content)["source_segments"]
        return json.dumps([{
            "kind": "user_fact", "destination": "user_profile", "source_id": source["id"],
            "content": fact, "evidence": source["text"],
        }])

    async def exercise(url, user, bot, agent, *, write=False):
        provider = AgentMemoryMemoryProvider(
            base_url=url, api_key=_KEY, identity_org="org", identity_user=user,
            space=bot, managed_http=True, scene="team", project=agent,
            collective_coordinates={"team": f"{user}:{agent}", "project": f"{user}:{agent}"},
        )
        try:
            await provider.initialize(scope_id="org", user_id=user, agent_id=agent, session_id="")
            private(private(provider, "_client"), "_http").headers.update({"X-Space-Id": bot})
            if write:
                result = await provider.sync_turn(fact, "", sources=[
                    {"id": "u", "role": "user", "text": fact},
                ])
                assert result and result["stored"]
                return
            expected = user == "alice" and bot == "bot"
            assert (fact in await provider.prefetch("retail")) == expected
            for target in ("profile", None, "project"):
                args = {"query": "retail", **({"target": target} if target else {})}
                reply = json.loads(await provider.handle_tool_call("team_memory_search", args))
                assert reply["success"]
                texts = [hit["content"] for hit in reply["hits"]]
                assert (fact in texts) == (expected and target != "project")
        finally:
            await provider.shutdown()

    monkeypatch.setattr(EchoLLM, "chat", extract)
    path = tmp_path / "config.yml"
    path.write_text(_CONFIG, encoding="utf-8")
    with _serve(load_config([OFFLINE, load_layer(str(path))])) as url:
        asyncio.run(exercise(url, "alice", "bot", "writer", write=True))
        asyncio.run(exercise(url, "alice", "bot", "reader"))
        asyncio.run(exercise(url, "bob", "bot", "reader"))
        asyncio.run(exercise(url, "alice", "other", "reader"))


def test_indexed_team_project_reaches_work_and_code(tmp_path, monkeypatch):
    """Exercise the EE gateway with the same trusted project on both sides."""
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM

    project = "alice:payments"
    decision = "retail transfers require two approvals"

    def extract(_self, messages, **_kwargs):
        source, = json.loads(messages[-1].content)["source_segments"]
        return json.dumps([{
            "kind": "experience", "destination": "project", "source_id": source["id"],
            "evidence": source["text"], "content": decision,
        }])

    @asynccontextmanager
    async def connect(url, scene, agent):
        coordinates = {"project": project}
        if scene == "team":
            coordinates["team"] = "alice:engineering"
        provider = AgentMemoryMemoryProvider(
            base_url=url, api_key=_KEY, identity_org="org", identity_user="alice",
            space="bot", managed_http=True, scene=scene, project=project,
            collective_coordinates=coordinates,
        )
        try:
            await provider.initialize(
                scope_id="org", user_id="alice", agent_id=agent, session_id="",
            )
            client = private(provider, "_client")
            assert client.collective_index and not client.collective_document
            transport = private(client, "_http")
            transport.headers.update({
                "X-Org-Id": "org", "X-Space-Id": "bot",
                "X-Principal-Type": "user", "X-Principal-Id": "alice",
            })
            yield provider, transport
        finally:
            await provider.shutdown()

    async def exercise(url):
        async with connect(url, "team", "expert") as (writer, transport):
            response = await transport.post("/v1/init_collective_dimension", json={
                "dimension": asdict(Dimension("org", "bot", "project", project)),
                "members": [
                    asdict(Member(Scope(org="org", space="bot", user="alice", agent=agent)))
                    for agent in ("expert", "main_agent")
                ],
            })
            assert response.is_success, response.text
            result = await writer.sync_turn("", "", sources=[
                {"id": "u", "role": "user", "text": decision},
            ])
            assert result and result["stored"]
        for scene in ("agent", "code"):
            async with connect(url, scene, "main_agent") as (reader, _):
                assert decision in await reader.prefetch("retail", project=project)
        async with connect(url, "agent", "nonmember") as (outsider, _):
            assert decision not in await outsider.prefetch("retail", project=project)

    monkeypatch.setattr(EchoLLM, "chat", extract)
    path = tmp_path / "config.yml"
    path.write_text(_CONFIG, encoding="utf-8")
    with _serve(load_config([OFFLINE, load_layer(str(path))])) as url:
        asyncio.run(exercise(url))


async def _exercise_work(url: str, expected: int) -> None:
    provider = AgentMemoryMemoryProvider(
        base_url=url, api_key=_KEY, identity_org="org", identity_user="alice",
        space="bot", managed_http=True,
    )
    await provider.initialize(scope_id="org", user_id="alice", session_id="")
    try:
        # Supply the authenticated host identity while preserving per-request policy headers.
        client = private(provider, "_client")
        transport = private(client, "_http")
        transport.headers.update({
            "X-Org-Id": "org", "X-Space-Id": "bot",
            "X-Principal-Type": "user", "X-Principal-Id": "alice",
        })
        records = 60 if expected > 12 else 12
        result = await client.batch_add(
            [{"content": f"expedition checkpoint {i}"} for i in range(records)],
            provider.bound_scope(), system_metadata={"infer": "true"},
        )
        assert result is not None and result.written == records
        query = "expedition"
        implicit = await provider.prefetch(query)
        explicit = await provider.prefetch(query, top_k=5)
        assert implicit.count("- expedition checkpoint") == expected
        assert explicit.count("- expedition checkpoint") == 5
        search = await provider.handle_tool_call("agent_memory_search", {"query": query})
        assert json.loads(search)["count"] == 10
        # Unmarked /v1/search calls from existing clients still control their own limit.
        assert len(await client.search(query, provider.bound_scope(), top_k=5)) == 5
        await _check_policy_scope(transport)
    finally:
        await provider.shutdown()


async def _check_policy_scope(transport):
    """A marked search must still authenticate the caller and authorize the target."""
    headers = {"X-Jiuwen-Memory-Recall-Policy": "jiuwenswarm.work.prefetch.default.v1"}
    scope = {"org": "org", "space": "bot", "user": "alice", "agent": "main_agent"}
    body = {"query": "expedition", "context": {"scope": scope}, "top_k": 5}
    for overrides, expected in (
        ({"Authorization": "Bearer invalid"}, 401),
        ({"X-Principal-Id": "bob"}, 403),
        ({"X-Space-Id": "other"}, 403),
    ):
        response = await transport.post("/v1/search", headers={**headers, **overrides}, json=body)
        assert response.status_code == expected
        assert "expedition checkpoint" not in response.text
