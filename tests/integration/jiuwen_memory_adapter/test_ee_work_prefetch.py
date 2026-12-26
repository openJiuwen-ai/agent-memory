# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Work prefetch over the authenticated JiuwenSwarm EE HTTP boundary."""

import asyncio
import json
import runpy
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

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
    config = load_config([OFFLINE, layer])
    server_class = runpy.run_path(str(_EE))["EnterpriseHttpServer"]
    with closing(server_class.build(config)) as server:
        server.gateway_key = _KEY
        server.portal_enabled = False
        with ThreadingHTTPServer(("127.0.0.1", 0), server.handler_cls()) as httpd:
            thread = Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01})
            thread.start()
            try:
                asyncio.run(_exercise_work(f"http://127.0.0.1:{httpd.server_port}", limit or 5))
            finally:
                httpd.shutdown()
                thread.join(timeout=5)
                assert not thread.is_alive()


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
