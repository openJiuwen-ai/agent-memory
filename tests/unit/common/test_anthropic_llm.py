# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Anthropic Messages 适配器，使用真实 SDK 和内存 HTTP 传输。"""

import json
import logging
import ssl
import sys
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Event
from unittest.mock import Mock

import pytest

from jiuwen_memory.common.egress import inventory
from jiuwen_memory.common.errors import (
    HealthCheckError,
    LLMServiceError,
    LLMTimeoutError,
    ValidationError,
)
from jiuwen_memory.common.llm.llm_impl import LlmProducer
from jiuwen_memory.common.type_def import ChatMessage
from jiuwen_memory.config import AssemblyContext, Config
from jiuwen_memory.config.config_source import ConfigSourceProducer
from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource

pytestmark = pytest.mark.unit


@pytest.fixture
def httpx2():
    pytest.importorskip("anthropic", minversion="2.20")
    return pytest.importorskip("httpx2")


@pytest.fixture
def use_transport(monkeypatch, httpx2):
    import anthropic

    def install(handler):
        monkeypatch.setattr(
            anthropic,
            "DefaultHttpxClient",
            partial(anthropic.DefaultHttpxClient, transport=httpx2.MockTransport(handler)),
        )

    return install


@pytest.fixture
def gateway(use_transport, httpx2):
    requests = []
    response = {
        "id": "msg_01",
        "type": "message",
        "role": "assistant",
        "model": "sample",
        "content": [{"type": "text", "text": "O"}, {"type": "text", "text": "K"}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 8, "output_tokens": 2},
    }

    def handle(request):
        requests.append(request)
        return httpx2.Response(200, json=response)

    use_transport(handle)
    return requests, response


def build(**params):
    return LlmProducer.build(
        "anthropic", {"llm_model": "sample", "llm_api_key": "dummy", **params}, AssemblyContext()
    )


@pytest.mark.parametrize("action", ["rotate", "close"])
def test_inflight_request_keeps_its_client(gateway, monkeypatch, action):
    from anthropic import Anthropic

    ctx = AssemblyContext()
    source = DictConfigSource({})
    ConfigSourceProducer.put("default", source, ctx=ctx)
    params = {"llm_model": "m", "llm_api_key": "old", "config_namespace": "custom"}
    llm = LlmProducer.build("anthropic", params, ctx)
    started, resume = Event(), Event()
    request = Anthropic.request
    clients = []

    def pause_first(client, *args, **kwargs):
        clients.append(client)
        if len(clients) == 1:
            started.set()
            assert resume.wait(5)
        return request(client, *args, **kwargs)

    monkeypatch.setattr(Anthropic, "request", pause_first)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(llm.generate, "one")
        try:
            assert started.wait(5)
            if action == "rotate":
                source.put("custom.api_key", "new")
                assert llm.generate("two") == "OK"
                assert gateway[0][0].headers["authorization"] == "Bearer new"
            else:
                llm.close()
        finally:
            resume.set()
        assert first.result(timeout=5) == "OK"
    assert gateway[0][-1].headers["authorization"] == "Bearer old"
    assert clients[0].is_closed()
    llm.close()


@pytest.mark.parametrize("content", [[], [{"type": "thinking", "thinking": "x", "signature": "s"}]])
def test_missing_text_block_retries_experience_extraction(gateway, content):
    from jiuwen_memory.construction.experience import call_experience_llm

    gateway[1]["content"] = content
    with pytest.raises(LLMServiceError) as error:
        call_experience_llm(
            build(), [ChatMessage(content="test")], "extract", max_attempts=3, backoff_ms=0
        )
    assert len(gateway[0]) == 2
    assert error.value.empty_response and not error.value.empty_content
    assert not error.value.retryable


@pytest.mark.parametrize("value", [None, "", True, 0, -1, 1.5])
def test_invalid_token_budget(gateway, value):
    with pytest.raises(ValidationError, match="max_tokens"):
        build(llm_max_tokens=value)
    with pytest.raises(ValidationError, match="max_tokens"):
        build().generate("test", max_tokens=value)
    assert not gateway[0]


def test_blank_credentials_and_normalized_url(gateway):
    for field in ("llm_model", "llm_api_key"):
        with pytest.raises(ValidationError):
            build(**{field: "   "}).generate("test")
    llm = build(llm_base_url=" https://gateway.example/p/v1/messages  ", llm_max_tokens="32")
    llm.chat([ChatMessage(role="system", content=" "), ChatMessage(content="Hello")])
    (request,) = gateway[0]
    assert str(request.url) == "https://gateway.example/p/v1/messages"
    assert "system" not in json.loads(request.content)
    assert json.loads(request.content)["max_tokens"] == 32


def test_named_messages_and_late_binding(gateway):
    requests, _ = gateway
    ctx = Config.from_yaml_str("""
llm:
  alt:
    target: anthropic
    params:
      llm_model: sample
      llm_api_key: dummy
      llm_timeout: 25
      llm_temperature: 0.1
""").context()
    source = DictConfigSource({})
    ConfigSourceProducer.put("default", source, ctx=ctx)
    llm = LlmProducer.build_named("alt", ctx)
    assert llm.chat(
        [ChatMessage(role="system", content="Answer"), ChatMessage(content="你好")],
        temperature=0,
        max_tokens=200,
    ) == "OK"
    request = requests[0]
    assert str(request.url) == "https://api.anthropic.com/v1/messages"
    assert request.headers["authorization"] == "Bearer dummy"
    assert request.headers["anthropic-version"]
    assert request.extensions["timeout"]["read"] == 25
    assert request.extensions["timeout"]["connect"] == 5
    assert json.loads(request.content) == {
        "model": "sample",
        "max_tokens": 200,
        "system": [{"type": "text", "text": "Answer"}],
        "messages": [{"role": "user", "content": "你好"}],
    }
    source.put("llm.alt.api_key", "new")
    source.put("llm.alt.model", "updated")
    source.put("llm.alt.base_url", "https://gateway.example/prefix/v1/")
    llm.health()
    assert requests[1].headers["authorization"] == "Bearer new"
    assert json.loads(requests[1].content)["model"] == "updated"
    assert str(requests[1].url) == "https://gateway.example/prefix/v1/messages"
    source.put("llm.alt.base_url", "http://invalid.example")
    with pytest.raises(ValidationError):
        llm.generate("test")
    assert len(requests) == 2
    llm.close()


def test_egress():
    (row,) = inventory(
        [("llm.default", "llm", "anthropic")],
        values={"llm_base_url": "https://gateway.example"},
    )
    assert row.destination == "https://gateway.example"
    assert row.sends == ["query"]


@pytest.mark.parametrize("reason", ["max_tokens", "refusal", "model_context_window_exceeded", None])
def test_reject_incomplete_response(gateway, reason, caplog):
    gateway[1]["stop_reason"] = reason
    with pytest.raises(LLMServiceError) as error:
        build().generate("test")
    assert not error.value.retryable
    assert f"stop_reason={reason}" in caplog.text


def test_empty_text(gateway):
    gateway[1]["content"] = [{"type": "text", "text": "  "}]
    with pytest.raises(LLMServiceError) as error:
        build().generate("test")
    assert error.value.empty_content and error.value.retryable


@pytest.mark.parametrize("status", [302, 401, 429, 500])
def test_status_is_sanitized(use_transport, httpx2, status):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx2.Response(
            status, headers={"Location": "https://other.example"}, json={"message": "sensitive"}
        )

    use_transport(handle)
    with pytest.raises(LLMServiceError) as error:
        build().generate("test")
    assert len(calls) == 1
    assert error.value.upstream_status == status
    assert "sensitive" not in str(error.value)


@pytest.mark.parametrize(
    "body", [b"bad", b"\xff\x81", b"null", b"{}", b'{"type":"message","content":null}']
)
def test_invalid_response(use_transport, httpx2, body):
    use_transport(
        lambda _: httpx2.Response(200, headers={"Content-Type": "application/json"}, content=body)
    )
    with pytest.raises(LLMServiceError) as error:
        build().generate("test")
    assert not error.value.retryable


def test_timeout_and_health(use_transport, httpx2):
    def timeout(request):
        raise httpx2.ReadTimeout("timeout", request=request)

    use_transport(timeout)
    llm = build()
    with pytest.raises(LLMTimeoutError):
        llm.generate("test")
    with pytest.raises(HealthCheckError) as error:
        llm.health()
    assert isinstance(error.value.__cause__, LLMTimeoutError)


@pytest.mark.parametrize(
    "url", ["http://gateway.example", "https://gateway.example:bad/v1", "https://[host"]
)
def test_reject_invalid_base_url(url, httpx2):
    with pytest.raises(ValidationError):
        build(llm_base_url=url)


def test_reject_invalid_configuration(monkeypatch, httpx2):
    with pytest.raises(ValidationError):
        build(llm_ssl_verify=True, llm_ssl_ca_cert="/missing/ca.crt")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "other")
    with pytest.raises(ValidationError):
        build(llm_api_key="").generate("test")
    with pytest.raises(ValidationError):
        build().chat([ChatMessage(content=[{"type": "image"}])])


def test_outdated_sdk(monkeypatch, httpx2):
    import anthropic

    monkeypatch.setattr(anthropic, "__version__", "2.19.0")
    with pytest.raises(ImportError, match="anthropic>=2.20"):
        build()


def test_ca_and_https_policy(gateway, monkeypatch):
    import anthropic
    import certifi

    http_client = Mock(wraps=anthropic.DefaultHttpxClient)
    monkeypatch.setattr(anthropic, "DefaultHttpxClient", http_client)
    llm = build(llm_ssl_verify=True, llm_ssl_ca_cert=certifi.where())
    llm.health()
    verify = http_client.call_args.kwargs["verify"]
    assert isinstance(verify, ssl.SSLContext)
    assert verify.verify_mode == ssl.CERT_REQUIRED
    llm.close()

    llm = build(llm_ssl_verify=False)
    llm.health()
    assert http_client.call_args.kwargs["verify"] is True
    llm.close()
    with pytest.raises(ValidationError):
        build(llm_ssl_verify=False, llm_base_url="http://gateway.example")


def test_missing_sdk_does_not_disable_other_providers(monkeypatch):
    monkeypatch.setitem(sys.modules, "anthropic", None)
    with pytest.raises(ImportError, match=r"JiuwenMemory\[anthropic\]"):
        build()
    assert LlmProducer.build("echo", {}, AssemblyContext()).generate("hi") == "hi"


def test_custom_headers_stay_with_configured_gateway(gateway, monkeypatch):
    monkeypatch.setenv("MODEL_HEADERS", '{"X-Tenant":"tenant-a"}')
    ctx = AssemblyContext()
    source = DictConfigSource({})
    ConfigSourceProducer.put("default", source, ctx=ctx)
    llm = LlmProducer.build(
        "anthropic",
        {
            "llm_model": "sample",
            "llm_api_key": "dummy",
            "llm_headers_env": "MODEL_HEADERS",
            "llm_base_url": "https://gateway.example/prefix/v1/messages",
        },
        ctx,
    )
    llm.health()
    requests, _ = gateway
    assert requests[0].headers["x-tenant"] == "tenant-a"
    assert requests[0].headers["authorization"] == "Bearer dummy"
    assert str(requests[0].url) == "https://gateway.example/prefix/v1/messages"
    source.put("llm.base_url", "https://other.example")
    with pytest.raises(ValidationError):
        llm.generate("test")
    assert len(requests) == 1
    llm.close()


@pytest.mark.parametrize(
    ("key", "headers", "expected"),
    [
        ("dummy", {}, {"authorization": "Bearer dummy"}),
        ("", {"X-Api-Key": "legacy"}, {"x-api-key": "legacy"}),
        ("", {"Authorization": "Custom token"}, {"authorization": "Custom token"}),
        ("", {}, {}),
    ],
)
def test_gateway_auth_is_instance_scoped(gateway, monkeypatch, caplog, key, headers, expected):
    caplog.set_level(logging.DEBUG, logger="anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "ambient-token")
    monkeypatch.setenv(
        "ANTHROPIC_CUSTOM_HEADERS", "Authorization: foreign\nX-Api-Key: foreign\nX-Session: foreign"
    )
    monkeypatch.setenv("MODEL_HEADERS", json.dumps({"X-Session": "private-token", **headers}))
    llm = build(
        llm_base_url="https://gateway.example", llm_api_key=key, llm_headers_env="MODEL_HEADERS"
    )
    llm.health()
    assert llm.generate("test") == "OK"
    for request in gateway[0]:
        assert request.headers["x-session"] == "private-token"
        auth = {k: v for k, v in request.headers.items() if k in {"authorization", "x-api-key"}}
        assert auth == expected
    assert "private-token" not in caplog.text
    assert all(value not in caplog.text for value in expected.values())
    llm.close()


@pytest.mark.parametrize(
    ("key", "headers"),
    [
        ("dummy", {"Authorization": "secret"}),
        ("dummy", {"X-Api-Key": "secret"}),
        ("", {"X-Api-Key": "secret", "Authorization": "secret"}),
    ],
)
def test_conflicting_credentials_do_not_reach_gateway(gateway, monkeypatch, key, headers):
    monkeypatch.setenv("MODEL_HEADERS", json.dumps(headers))
    with pytest.raises(ValidationError) as exc:
        build(
            llm_base_url="https://gateway.example", llm_api_key=key, llm_headers_env="MODEL_HEADERS"
        )
    assert "secret" not in str(exc.value)
    assert not gateway[0]


def test_gateway_auth_rejects_inherited_and_late_bound_key(gateway, monkeypatch):
    monkeypatch.setenv("MODEL_HEADERS", '{"X-Api-Key":"secret"}')
    ctx = AssemblyContext(globals={"llm_api_key": "global-key"})
    source = DictConfigSource({})
    ConfigSourceProducer.put("default", source, ctx=ctx)
    params = {
        "llm_model": "sample",
        "llm_base_url": "https://gateway.example",
        "llm_headers_env": "MODEL_HEADERS",
    }
    with pytest.raises(ValidationError, match="llm_api_key"):
        LlmProducer.build("anthropic", params, ctx)
    llm = LlmProducer.build("anthropic", {**params, "llm_api_key": ""}, ctx)
    source.put("llm.api_key", "late-bound")
    with pytest.raises(ValidationError, match="llm_api_key"):
        llm.generate("test")
    assert not gateway[0]
