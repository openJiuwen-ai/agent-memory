# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""真实 Anthropic SDK 与内存 HTTP 传输，测试不需要网关或真实密钥。"""

import importlib
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.errors import LLMServiceError, LLMTimeoutError, ValidationError
from jiuwen_memory.common.llm.llm_impl import LlmProducer
from jiuwen_memory.common.type_def import ChatMessage
from jiuwen_memory.config import AssemblyContext, Config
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
    sdk = pytest.importorskip("anthropic")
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
        if state.status == "output_limit":
            state.status = 200
            return http.Response(400, json={"error": {
                "message": "max_tokens: 16384 > 4096, sensitive-body",
            }})
        if state.status == "retry_once":
            state.status = 200
            return http.Response(503, headers={"retry-after-ms": "1"}, json={})
        if state.status == "timeout":
            raise http.ReadTimeout("slow model", request=request)
        if state.status == "html":
            return http.Response(200, text="not a message")
        if state.status != 200:
            return http.Response(
                state.status,
                headers={"location": "https://elsewhere.invalid/"},
                json={"error": {"message": "sensitive-body"}},
            )
        return http.Response(200, json=state.pending.pop(0) if state.pending else state.reply)

    monkeypatch.setattr(http.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)
    headers = getattr(request, "param", {})
    state.expected_headers = headers
    monkeypatch.setenv("TEST_GATEWAY_HEADERS", json.dumps(headers))
    model = LlmProducer.build(
        "anthropic",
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
    for request in (req, probe):
        assert request.extensions["timeout"]["connect"] == 5
        assert request.extensions["timeout"]["read"] == 25
    assert probe.url == req.url and json.loads(probe.content)["max_tokens"] == 128


@pytest.mark.parametrize("name", ["aUtHoRiZaTiOn", "X-API-KEY"])
def test_sdk_environment_cannot_override_instance_auth(gateway, monkeypatch, name):
    # SDK 在创建请求客户端时还会读取进程级附加头。
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", f"X-Route: sample\n{name}: hidden")
    with pytest.raises(ValidationError) as error:
        gateway.model.generate("hi")
    assert not gateway.requests
    assert "hidden" not in str(error.value)
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS")
    gateway.model.health()
    (request,) = gateway.requests
    assert (request.headers.get_list("x-api-key"), request.headers.get_list("authorization")) in (
        (["dummy"], []),
        ([], ["Bearer dummy"]),
    )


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
    assert "sensitive-body" not in str(err.value) + str(err.value.__cause__) + caplog.text


def test_dreaming_uses_sanitized_output_limit(gateway, caplog, monkeypatch):
    from jiuwen_memory.construction.profile_merge_impl.llm_profile_merge import LLMProfileMerge

    monkeypatch.setattr("jiuwen_memory.construction.llm_retry.time.sleep", lambda _: None)
    gateway.status = "output_limit"
    assert LLMProfileMerge(lambda: gateway.model).merge("", ["test"]) == "OK"
    assert [json.loads(req.content)["max_tokens"] for req in gateway.requests] == [16384, 4096]
    assert "sensitive-body" not in caplog.text


def test_sdk_timeout(gateway):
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
        LlmProducer.build("anthropic", {"llm_base_url": url}, AssemblyContext())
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
def test_endpoint_rotation_stays_with_named_instance(gateway, suffix, monkeypatch):
    from jiuwen_memory.config.config_source import ConfigSourceProducer
    from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource

    ctx = Config.from_dict(
        {
            "llm": {
                "alt": {
                    "target": "anthropic",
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
        # 同一实例能无头换址，但不能把运行期间新增的进程头发到晚绑定地址。
        monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Route: sample")
        with pytest.raises(ValidationError, match="gateway"):
            model.generate("hi")
        monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS")
        source.put("llm.alt.base_url", "http://invalid.example")
        with pytest.raises(ValidationError):
            model.generate("hi")
        assert len(gateway.requests) == 2
    finally:
        model.close()


def test_gateway_verification_is_scoped_and_reversible(gateway, monkeypatch):
    from anthropic import DefaultAsyncHttpxClient

    seen = []
    init = DefaultAsyncHttpxClient.__init__

    def record(self, *args, **kwargs):
        seen.append(kwargs["verify"])
        init(self, *args, **kwargs)

    monkeypatch.setattr(DefaultAsyncHttpxClient, "__init__", record)

    def invoke(params):
        ctx = Config.from_dict(
            {
                "globals": {
                    "llm_base_url": "https://gateway.example/prefix/v1/",
                    "llm_api_key": "dummy",
                    "llm_model": "sample",
                    "skip_tls_verify": True,
                },
                "llm": {"alt": {"target": "anthropic", "params": params}},
            }
        ).context()
        model = LlmProducer.build_named("alt", ctx)
        try:
            model.health()
            assert model.generate("hi") == "OK"
        finally:
            model.close()

    invoke({"llm_ssl_verify": False})
    with pytest.warns(RuntimeWarning, match="skip_tls_verify"):
        invoke({"skip_tls_verify": True, "llm_ssl_verify": True})
    invoke({"skip_tls_verify": False})
    assert seen == [True, True, False, False, True, True]


@pytest.mark.parametrize(
    "raw",
    [
        "AnThRoPiC-VeRsIoN: 1999-01-01",
        "HOST: other.invalid",
        "Content-Length: 7",
        "Transfer-Encoding: chunked",
        "Proxy-Authorization: other",
        "Connection: upgrade",
        "X-Route: a\nx-route: b",
        "X-Route: a\nX-Route: b",
        "bad name: x",
        "X-Route: a\rb",
        "X-Route: a\x01b",
        "bad line",
        "X-Route: a\n extra",
        "X-Route: 值",
        "X-Route: ",
    ],
)
def test_invalid_sdk_headers_fail_before_send(gateway, monkeypatch, raw):
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", raw)
    with pytest.raises(ValidationError):
        gateway.model.generate("hi")
    assert not gateway.requests


def test_only_bound_credentials_sent_even_with_host_token(gateway, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "host-only-token")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "host-only-key")
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Route: sample")
    gateway.model.health()
    gateway.model.generate("test")
    for req in gateway.requests:
        assert req.headers["x-route"] == "sample"
        assert (req.headers.get_list("x-api-key"), req.headers.get_list("authorization")) in (
            (["dummy"], []),
            ([], ["Bearer dummy"]),
        )


def test_usage_and_system_blocks(gateway):
    from jiuwen_memory.common.llm.base import ChatUsage, chat_usage

    stats = ChatUsage()
    token = chat_usage.set(stats)
    try:
        gateway.model.chat(
            [
                ChatMessage(role="system", content="one"),
                ChatMessage(role="system", content="two"),
                ChatMessage(content="hi"),
                ChatMessage(role="assistant", content="hello"),
                ChatMessage(content="test"),
            ]
        )
    finally:
        chat_usage.reset(token)
    body = json.loads(gateway.requests[0].content)
    assert [item["text"] for item in body["system"]] == ["one", "two"]
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "user"]
    assert (stats.input_tokens, stats.output_tokens, stats.finish_reason) == (5, 1, "stop")


@pytest.mark.parametrize("status", [200, "html"])
def test_invalid_message_is_service_error(gateway, status):
    gateway.status = status
    gateway.reply.pop("content")
    with pytest.raises(LLMServiceError) as error:
        gateway.model.generate("test")
    assert not error.value.retryable


def test_gateway_headers_are_instance_scoped(gateway, monkeypatch, caplog):
    # 与使用进程令牌的宿主共存。探活和业务请求都只能使用模型实例绑定的凭据。
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "host-only-token")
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
                "a": {"target": "anthropic", "params": {"llm_headers_env": "TEST_TEAM_A"}},
                "b": {"target": "anthropic", "params": {"llm_headers_env": "TEST_TEAM_B"}},
                "plain": {"target": "anthropic"},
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
            assert (req.headers.get_list("x-api-key"), req.headers.get_list("authorization")) in (
                (["dummy"], []),
                ([], ["Bearer dummy"]),
            )
        assert "session-a-only" not in caplog.text
        assert "host-only-token" not in caplog.text
    finally:
        for model in models:
            model.close()


@pytest.mark.parametrize("gateway", [{"X-Tenant": "team"}], indirect=True)
def test_sdk_headers_cannot_duplicate_instance_field(gateway, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "x-TENANT: other")
    with pytest.raises(ValidationError, match="Duplicate"):
        gateway.model.generate("hi")
    assert not gateway.requests
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Route: sample")
    gateway.model.health()
    (request,) = gateway.requests
    assert request.headers["x-tenant"] == "team"
    assert request.headers["x-route"] == "sample"


@pytest.mark.parametrize("target", ["anthropic", "agent_core"])
def test_api_key_mode_tracks_credentials_across_retries(gateway, monkeypatch, target, caplog):
    from jiuwen_memory.config.config_source import ConfigSourceProducer
    from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource

    monkeypatch.setenv("TEST_ROUTE", '{"X-Tenant":"team","session_token":"test-session"}')
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "host-only-token")
    params = {
        "llm_model": "sample",
        "llm_api_key": "initial-key",
        "llm_base_url": "https://gateway.example/prefix/v1",
        "llm_headers_env": "TEST_ROUTE",
        "llm_auth_mode": "x_api_key",
        "llm_max_retries": 1,
    }
    ctx = Config.from_dict({"llm": {"alt": {"target": target, "params": params}}}).context()
    source = DictConfigSource({})
    ConfigSourceProducer.put("default", source, ctx=ctx)
    model = LlmProducer.build_named("alt", ctx)
    try:
        with caplog.at_level("DEBUG", logger="anthropic._base_client"):
            model.health()
            source.put("llm.alt.api_key", "rotated-key")
            gateway.status = "retry_once"
            assert model.generate("hi", llm_auth_mode="sdk") == "OK"
            gateway.status = 401
            with pytest.raises(LLMServiceError) as error:
                model.generate("hi")
            assert error.value.upstream_status == 401
    finally:
        model.close()
    expected = ["initial-key", "rotated-key", "rotated-key", "rotated-key"]
    for req, key in zip(gateway.requests, expected, strict=True):
        assert str(req.url) == "https://gateway.example/prefix/v1/messages"
        assert req.headers.get_list("x-api-key") == [key]
        assert "authorization" not in req.headers
        assert req.headers["x-tenant"] == "team"
        assert req.headers["session_token"] == "test-session"
    assert not any(value in caplog.text for value in (*expected, "test-session", "host-only-token"))


@pytest.mark.parametrize(
    "pairs",
    [
        [],
        [("authorization", "Bearer other")],
        [("X-Api-Key", "other")],
        [("Authorization", "Bearer sample"), ("X-Api-Key", "sample")],
        [("Authorization", "Bearer sample"), ("authorization", "Bearer sample")],
        [("X-Api-Key", "sample"), ("x-api-key", "sample")],
    ],
)
def test_api_key_mode_rejects_unexpected_credentials(pairs):
    sdk = pytest.importorskip("anthropic")
    http = importlib.import_module(
        sdk.DefaultAsyncHttpxClient.__bases__[0].__module__.split(".", 1)[0]
    )
    from jiuwen_memory.common.llm.llm_impl._anthropic_messages import _api_key_auth

    with pytest.raises(ValidationError) as error:
        _api_key_auth("sample")(SimpleNamespace(headers=http.Headers(pairs)))
    assert "other" not in str(error.value) and "sample" not in str(error.value)
