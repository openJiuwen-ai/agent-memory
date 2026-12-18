# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""自定义请求头只发往配置的 LLM 端点。"""

from functools import partial

import httpx
import openai
import pytest

from jiuwen_memory.common.errors import HealthCheckError, LLMServiceError, ValidationError
from jiuwen_memory.common.llm.llm_impl import LlmProducer
from jiuwen_memory.config import AssemblyContext
from jiuwen_memory.config.config_source import ConfigSourceProducer
from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource

pytestmark = pytest.mark.unit

_PARAMS = {
    "llm_base_url": "https://gateway.example/v1",
    "llm_api_key": "test",
    "llm_headers_env": "MODEL_HEADERS",
}


@pytest.mark.parametrize("target", ["openai", "dashscope"])
def test_sdk_sends_headers_to_configured_gateway_only(monkeypatch, target):
    monkeypatch.setenv("MODEL_HEADERS", '{"X-Session":"secret"}')
    requests = []

    if issubclass(openai.DefaultHttpxClient, httpx.Client):
        transport = httpx
    else:
        import httpx2 as transport

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            return transport.Response(307, headers={"location": "https://other.example/v1"})
        return transport.Response(401, json={"error": {"message": "secret"}})

    monkeypatch.setattr(
        openai, "DefaultHttpxClient",
        partial(openai.DefaultHttpxClient, transport=transport.MockTransport(respond)),
    )
    ctx = AssemblyContext()
    source = DictConfigSource({})
    ConfigSourceProducer.put("default", source, ctx=ctx)
    llm = LlmProducer.build(target, _PARAMS, ctx)
    with pytest.raises(LLMServiceError):
        llm.generate("test")
    assert len(requests) == 1
    assert requests[0].headers["x-session"] == "secret"
    assert requests[0].headers["authorization"] == "Bearer test"

    source.put("llm.base_url", "https://gateway.example/v1/")
    with pytest.raises(HealthCheckError) as exc:
        llm.health()
    assert "secret" not in str(exc.value)
    assert requests[1].headers["x-session"] == "secret"

    for changed in ("https://other.example/v1", "https://gateway.example/other"):
        source.put("llm.base_url", changed)
        with pytest.raises(ValidationError):
            llm.generate("test")
    assert len(requests) == 2
    llm.close()


@pytest.mark.parametrize("value", [
    '{"X":"非ASCII"}', '{"X":"a\\tb"}', '{"K":"secret"}',
    None, "", "secret", "[]", '{"X":1}', '{"X":" secret"}', '{"X":"secret\\r\\n"}',
    '{"X":"secret","X":"duplicate"}', '{"X":"secret","x":"duplicate"}',
    '{"Authorization":"secret"}', '{"X-Api-Key":"secret"}', '{"Host":"secret"}',
    '{"Anthropic-Version":"secret"}', '{"Content-Length":"secret"}', '{"Bad Name":"secret"}',
])
def test_invalid_header_config_rejected_without_disclosing_values(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("MODEL_HEADERS", raising=False)
    else:
        monkeypatch.setenv("MODEL_HEADERS", value)
    with pytest.raises(ValidationError) as exc:
        LlmProducer.build("openai", _PARAMS, AssemblyContext())
    assert "secret" not in str(exc.value)


@pytest.mark.parametrize("base_url", [
    "", "http://gateway.example", "https://", "https://user@host", "https://host:bad-port",
    "https://host/?query", "https://host/#fragment",
])
def test_headers_require_explicit_https_url(monkeypatch, base_url):
    monkeypatch.setenv("MODEL_HEADERS", '{"X-Session":"secret"}')
    params = {**_PARAMS, "llm_base_url": base_url}
    with pytest.raises(ValidationError):
        LlmProducer.build("openai", params, AssemblyContext())


def test_gateway_headers_are_not_inherited_from_globals(monkeypatch):
    monkeypatch.setenv("MODEL_HEADERS", '{"X-Session":"secret"}')
    ctx = AssemblyContext(globals={"llm_headers_env": "MODEL_HEADERS"})
    llm = LlmProducer.build("openai", {"llm_api_key": "test"}, ctx)
    assert "x-session" not in llm.client.default_headers
    llm.close()


@pytest.mark.parametrize("env", ["", 123, "BAD-NAME"])
def test_invalid_headers_env_name(env):
    with pytest.raises(ValidationError, match="llm_headers_env"):
        LlmProducer.build("openai", {**_PARAMS, "llm_headers_env": env}, AssemblyContext())


def test_empty_headers_allow_default_endpoint(monkeypatch):
    monkeypatch.setenv("MODEL_HEADERS", "{}")
    llm = LlmProducer.build("openai", {**_PARAMS, "llm_base_url": ""}, AssemblyContext())
    llm.close()


@pytest.mark.parametrize("target", ["openai", "dashscope", "anthropic"])
@pytest.mark.parametrize("suffix", [" ", "\r", "\n", "\t", "/p\x7fath"])
def test_gateway_url_rejects_whitespace_and_controls(target, suffix, monkeypatch):
    if target == "anthropic":
        pytest.importorskip("anthropic", minversion="2.20")
    monkeypatch.setenv("MODEL_HEADERS", '{"X-Tenant":"sample"}')
    params = {**_PARAMS, "llm_base_url": _PARAMS["llm_base_url"] + suffix}
    with pytest.raises(ValidationError, match="llm_base_url"):
        LlmProducer.build(target, params, AssemblyContext())
