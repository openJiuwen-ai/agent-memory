# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""真实 Core / SDK 与内存 HTTP 传输，测试不需要网关或真实密钥。"""

import importlib
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.errors import LLMServiceError, LLMTimeoutError, ValidationError
from jiuwen_memory.common.llm.llm_impl import LlmProducer
from jiuwen_memory.common.type_def import ChatMessage
from jiuwen_memory.config import AssemblyContext
from jiuwen_memory.construction.evolver import EvolveMode
from tests.unit.construction.test_dynamic_extraction_consolidation import (
    DynamicLLMExtractor,
    OrchestratingEvolver,
    _FallbackExtractor,
    _make_evolver,
    _unit,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def gateway(monkeypatch, request):
    pytest.importorskip("openjiuwen")
    sdk = pytest.importorskip("anthropic")
    from openjiuwen.core.foundation.llm.model_clients.anthropic_model_client import (
        AnthropicModelClient,
    )
    from openjiuwen.core.runner.callback.framework import AsyncCallbackFramework

    # 使用独立的 Core 回调实例，不在单测进程启动 Runner 和持久化服务。
    framework = AsyncCallbackFramework()
    monkeypatch.setattr(
        "openjiuwen.core.runner.callback.utils.get_callback_framework", lambda: framework
    )
    http = importlib.import_module(
        sdk.DefaultAsyncHttpxClient.__bases__[0].__module__.split(".", 1)[0]
    )
    reply = {
        "id": "msg_example",
        "model": "sample",
        "role": "assistant",
        "type": "message",
        "content": [{"type": "text", "text": "O"}, {"type": "text", "text": "K"}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 5, "output_tokens": 1},
    }
    state = SimpleNamespace(requests=[], reply=reply, status=200, pending=[])

    async def send(self, request):
        state.requests.append(request)
        if state.status == "timeout":
            raise http.ReadTimeout("slow model", request=request)
        if state.status != 200:
            return http.Response(
                state.status,
                headers={"location": "https://elsewhere.invalid/"},
                json={"error": {"message": "sensitive-body"}},
            )
        return http.Response(200, json=state.pending.pop(0) if state.pending else state.reply)

    monkeypatch.setattr(http.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    headers = getattr(request, "param", {})
    state.expected_headers = headers
    monkeypatch.setenv("TEST_GATEWAY_HEADERS", json.dumps(headers))
    model = LlmProducer.build(
        "agent_core",
        {
            **({"llm_headers_env": "TEST_GATEWAY_HEADERS"} if headers else {}),
            "client_provider": "Anthropic",
            "llm_model": "sample",
            "llm_api_key": "dummy",
            "llm_base_url": "https://gateway.example/prefix/v1/",
            "llm_timeout": 25,
        },
        AssemblyContext(),
    )
    state.model = model
    from jiuwen_memory.common.llm.llm_impl._core_messages import _MemoryMessagesClient

    assert issubclass(_MemoryMessagesClient, AnthropicModelClient)
    assert _MemoryMessagesClient.__client_name__ is None
    try:
        yield state
    finally:
        model.close()


def test_messages_and_health(gateway):
    assert (
        gateway.model.chat(
            [ChatMessage(role="system", content="Extract"), ChatMessage(content="hi")],
            max_tokens=200,
            temperature=0,
        )
        == "OK"
    )
    gateway.model.health()
    req, probe = gateway.requests
    assert req.method == "POST" and str(req.url) == "https://gateway.example/prefix/v1/messages"
    assert ("x-api-key" in req.headers) != ("authorization" in req.headers)
    body = json.loads(req.content)
    assert body["model"] == "sample" and body["max_tokens"] == 200
    assert body["system"][0]["text"] == "Extract"
    assert [m["role"] for m in body["messages"]] == ["user"]
    assert not {"temperature", "top_p", "top_k"} & body.keys()
    assert req.extensions["timeout"]["connect"] == 5
    assert req.extensions["timeout"]["read"] == 25
    assert probe.url == req.url and json.loads(probe.content)["max_tokens"] == 128


@pytest.mark.parametrize("reason", ["max_tokens", "refusal", "model_context_window_exceeded", None])
def test_reject_incomplete_result(gateway, reason):
    gateway.reply["stop_reason"] = reason
    with pytest.raises(LLMServiceError) as err:
        gateway.model.generate("test")
    assert not err.value.retryable


def test_blank_reply(gateway):
    gateway.reply["content"] = [{"type": "text", "text": " "}]
    with pytest.raises(LLMServiceError) as err:
        gateway.model.generate("test")
    assert err.value.empty_response and err.value.retryable


@pytest.mark.parametrize("status", [307, 401, 429, 500])
def test_status_without_response_body_or_redirect(gateway, status, caplog):
    gateway.status = status
    with pytest.raises(LLMServiceError) as err:
        gateway.model.generate("test")
    assert len(gateway.requests) == 1
    assert err.value.upstream_status == status
    assert err.value.retryable == (status in (429, 500))
    assert "sensitive-body" not in str(err.value) + caplog.text


def test_wrapped_timeout(gateway):
    gateway.status = "timeout"
    with pytest.raises(LLMTimeoutError):
        gateway.model.generate("test")


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org",
        "https://example.org?test=1",
        "https://example.org:wrong",
        "https://name@example.org",
        "https://[invalid",
        "   ",
    ],
)
def test_invalid_url(gateway, url):
    with pytest.raises(ValidationError):
        LlmProducer.build("agent_core", {"llm_base_url": url}, AssemblyContext())
    assert not gateway.requests


@pytest.mark.parametrize(
    "gateway", [{}, {"x-tenant": "team", "session_token": "sample-session"}], indirect=True
)
def test_extract_and_merge(gateway):
    fact = "用户偏好每周五收到周报"
    merged = "用户希望周五上午通过邮件收到周报"
    answer = [
        {
            "source_id": "source-1",
            "content": fact,
            "target": "fact",
            "tier": "semantic",
            "tags": ["demo"],
            "confidence": 1.0,
        }
    ]
    gateway.reply["content"] = [{"type": "text", "text": json.dumps(answer, ensure_ascii=False)}]
    source = _unit("source-1", "请每周五发周报。", {"_extract_prompt_demo": "提取偏好"})
    extractor = DynamicLLMExtractor(gateway.model, _FallbackExtractor(), max_attempts=1)
    units = extractor.extract([source])
    assert len(units) == 1 and units[0].content == fact
    gateway.reply["stop_reason"] = "stop_sequence"
    gateway.reply["content"] = [{"type": "text", "text": merged}]
    # 先由模型决定更新已有记忆，再通过真实的演进入口合并内容并写回。
    decision = json.dumps({"decision": "update", "existing_id": "e1", "reason": "detail"})
    gateway.pending.append({**gateway.reply, "content": [{"type": "text", "text": decision}]})
    evolver, _, index = _make_evolver(
        llm=gateway.model, dedup_hits=[(units[0], 0.8)], kind=OrchestratingEvolver
    )
    index.build(units)
    revised = _unit("source-2", "改成周五上午用邮件发送。")
    revised.temporal.t_message = units[0].temporal.t_message + timedelta(days=1)
    result = evolver.evolve([revised], EvolveMode.EXTRACT)
    assert result.updated_ids == [units[0].id]
    assert [unit.content for unit in index.updated] == [merged]
    assert len(gateway.requests) == 3
    for sent in gateway.requests:
        assert sent.headers.get("x-tenant") == gateway.expected_headers.get("x-tenant")
        assert sent.headers.get("session_token") == gateway.expected_headers.get("session_token")
    text = json.loads(gateway.requests[-1].content)["messages"][-1]["content"][-1]["text"]
    assert fact in text and revised.content in text


@pytest.mark.parametrize("content", [[], [{"type": "thinking", "thinking": "x", "signature": "s"}]])
def test_no_text_is_not_an_empty_extraction(gateway, content):
    from jiuwen_memory.construction.experience import call_experience_llm

    gateway.reply["content"] = content
    with pytest.raises(LLMServiceError) as error:
        call_experience_llm(
            gateway.model, [ChatMessage(content="test")], "extract", max_attempts=3, backoff_ms=0
        )
    assert len(gateway.requests) == 2
    assert error.value.empty_response and not error.value.empty_content
    assert not error.value.retryable


@pytest.mark.parametrize("suffix", ["/", "/v1", "/v1/messages"])
def test_endpoint_rotation_stays_with_named_instance(gateway, suffix):
    from jiuwen_memory.config import Config
    from jiuwen_memory.config.config_source import ConfigSourceProducer
    from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource

    ctx = Config.from_dict(
        {
            "llm": {
                "alt": {
                    "target": "agent_core",
                    "params": {"llm_model": "sample", "llm_api_key": "dummy"},
                }
            }
        }
    ).context()
    source = DictConfigSource({})
    ConfigSourceProducer.put("default", source, ctx=ctx)
    model = LlmProducer.build_named("alt", ctx)
    try:
        model.health()
        assert str(gateway.requests[-1].url) == "https://api.anthropic.com/v1/messages"
        source.put("llm.alt.base_url", "https://example.invalid/gateway" + suffix)
        source.put("llm.alt.api_key", "rotated")
        source.put("llm.alt.model", "replacement")
        model.generate("hi")
        req = gateway.requests[-1]
        assert str(req.url) == "https://example.invalid/gateway/v1/messages"
        assert (
            req.headers.get("x-api-key") == "rotated"
            or req.headers.get("authorization") == "Bearer rotated"
        )
        assert json.loads(req.content)["model"] == "replacement"
        source.put("llm.alt.base_url", "http://invalid.example")
        with pytest.raises(ValidationError):
            model.generate("hi")
        assert len(gateway.requests) == 2
    finally:
        model.close()


def test_gateway_headers_are_instance_scoped(gateway, monkeypatch, caplog):
    from jiuwen_memory.config import Config

    monkeypatch.setenv("TEST_TEAM_A", '{"X-Tenant":"team-a","session_token":"session-a-only"}')
    monkeypatch.setenv("TEST_TEAM_B", '{"X-Tenant":"team-b"}')
    ctx = Config.from_dict(
        {
            "globals": {
                "llm_model": "sample",
                "llm_api_key": "dummy",
                "llm_base_url": "https://gateway.example/prefix",
                "llm_headers_env": "TEST_TEAM_A",
            },
            "llm": {
                "a": {"target": "agent_core", "params": {"llm_headers_env": "TEST_TEAM_A"}},
                "b": {"target": "agent_core", "params": {"llm_headers_env": "TEST_TEAM_B"}},
                "plain": {"target": "agent_core"},
            },
        }
    ).context()
    models = [LlmProducer.build_named(name, ctx) for name in ("a", "b", "plain")]
    a, b, plain = models
    try:
        with caplog.at_level("DEBUG", logger="anthropic._base_client"):
            a.health()
            b.generate("hi")
            plain.generate("hi")
            a.chat([ChatMessage(content="hi")], custom_headers={"X-Tenant": "other"})
            gateway.status = 401
            with pytest.raises(LLMServiceError):
                a.generate("hi")
        sent = gateway.requests
        assert [r.headers.get("x-tenant") for r in sent] == [
            "team-a",
            "team-b",
            None,
            "team-a",
            "team-a",
        ]
        for req in sent:
            expected = "session-a-only" if req.headers.get("x-tenant") == "team-a" else None
            assert req.headers.get("session_token") == expected
            assert ("x-api-key" in req.headers) != ("authorization" in req.headers)
        assert "session-a-only" not in caplog.text
    finally:
        for model in models:
            model.close()
