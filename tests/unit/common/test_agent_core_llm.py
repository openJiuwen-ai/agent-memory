# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AM 的模型契约和生命周期，无需安装可选的 agent-core。"""

import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.egress import inventory
from jiuwen_memory.common.errors import HealthCheckError, LLMTimeoutError, ValidationError
from jiuwen_memory.common.llm.llm_impl import LlmProducer, agent_core_llm
from jiuwen_memory.common.type_def import ChatMessage
from jiuwen_memory.config import AssemblyContext, Config
from jiuwen_memory.config.config_source import ConfigSourceProducer
from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource

pytestmark = pytest.mark.unit


def build(**params):
    return LlmProducer.build(
        "agent_core", {"llm_model": "sample", "llm_api_key": "dummy", **params}, AssemblyContext()
    )


@pytest.fixture
def calls(monkeypatch):
    recorded = []

    class Recording:
        def __init__(self, base_url, policy, ca_cert, *, headers):
            self.policy = policy

        async def invoke(self, endpoint, turns, max_tokens):
            recorded.append((endpoint, turns, max_tokens, self.policy))
            return "OK"

    monkeypatch.setattr(agent_core_llm, "_provider", lambda _: Recording)
    return recorded


def test_missing_dependency_is_local_to_selected_provider(monkeypatch):
    monkeypatch.setitem(sys.modules, agent_core_llm.__package__ + "._core_messages", None)
    with pytest.raises(ImportError, match="JiuwenMemory"):
        build()
    echo = LlmProducer.build("echo", {}, AssemblyContext())
    assert "hello" in echo.generate("hello")


def test_unknown_provider_cannot_resolve_arbitrary_plugins():
    with pytest.raises(ValidationError, match="client_provider"):
        build(client_provider="other.module")


def test_egress_inventory():
    (row,) = inventory(
        [("llm.default", "llm", "agent_core")], values={"llm_base_url": "https://gateway.example"}
    )
    assert row.destination == "https://gateway.example" and row.sends == ["query"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("llm_timeout", 0),
        ("llm_max_retries", -1),
        ("llm_max_tokens", False),
        ("llm_max_tokens", "3.4"),
        ("llm_max_tokens", 0),
    ],
)
def test_invalid_settings(calls, field, value):
    with pytest.raises(ValidationError):
        build(**{field: value})
    assert not calls


def test_invalid_ca_rejected_before_loading_core(tmp_path):
    with pytest.raises(ValidationError):
        build(llm_ssl_verify=True, llm_ssl_ca_cert=str(tmp_path / "missing.crt"))


@pytest.mark.parametrize("field", ["llm_model", "llm_api_key"])
def test_blank_credentials(calls, field):
    with pytest.raises(ValidationError):
        build(**{field: " "}).generate("hi")
    assert not calls


def test_named_rotation_health_and_text_contract(calls):
    ctx = Config.from_yaml_str("""
llm:
  alt:
    target: agent_core
    params:
      client_provider: Anthropic
      llm_model: sample
      llm_api_key: dummy
      llm_timeout: 23
      llm_max_tokens: "1024"
      llm_max_retries: 1
""").context()
    source = DictConfigSource({})
    ConfigSourceProducer.put("default", source, ctx=ctx)
    llm = LlmProducer.build_named("alt", ctx)
    try:
        assert llm.generate("test") == "OK"
        source.put("llm.alt.model", "new")
        source.put("llm.alt.api_key", "rotated")
        source.put("llm.alt.base_url", "https://gateway.example/prefix")
        llm.health()
        assert calls[0][0].model == "sample" and calls[0][2] == 1024
        ep, turns, budget, policy = calls[1]
        assert (ep.model, ep.api_key, ep.base_url) == (
            "new",
            "rotated",
            "https://gateway.example/prefix",
        )
        assert policy.timeout == 23 and policy.max_retries == 1
        assert turns[0]["role"] == "user" and budget == 128
        with pytest.raises(ValidationError):
            llm.chat([ChatMessage(role="system", content="alone")])
        with pytest.raises(ValidationError):
            llm.chat([ChatMessage(content=[{"type": "text", "text": "hi"}])])
        with pytest.raises(ValidationError):
            llm.generate("hi", max_tokens=True)
        assert len(calls) == 2
    finally:
        llm.close()


def test_managed_model_remains_owned_by_config_source():
    sentinel = object()

    class Managed(DictConfigSource):
        def build_model(self, name):
            assert name == "alt"
            return sentinel

    ctx = Config.from_dict({"llm": {"alt": {"target": "agent_core"}}}).context()
    ConfigSourceProducer.put("default", Managed({}), ctx=ctx)
    assert LlmProducer.build_named("alt", ctx) is sentinel


def stub_transport(monkeypatch, invoke):
    def factory(base_url, policy, ca_cert, *, headers):
        return SimpleNamespace(invoke=invoke)

    monkeypatch.setattr(agent_core_llm, "_provider", lambda _: factory)


def test_close_does_not_cancel_active_request(monkeypatch):
    entered, release = Event(), Event()

    async def pending(*_):
        entered.set()
        assert await asyncio.to_thread(release.wait, 3)
        return "OK"

    stub_transport(monkeypatch, pending)
    model = build()
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(model.generate, "test")
        try:
            assert entered.wait(3)
            model.close()
            with pytest.raises(ValidationError, match="closed"):
                model.generate("another")
        finally:
            release.set()
        assert task.result(timeout=4) == "OK"
    model.close()


def test_deadline_and_health(monkeypatch):
    async def never(*_):
        await asyncio.Event().wait()

    stub_transport(monkeypatch, never)
    llm = build(llm_timeout=0.05)
    try:
        with pytest.raises(LLMTimeoutError):
            llm.generate("hi")
        with pytest.raises(HealthCheckError):
            llm.health()
    finally:
        llm.close()


@pytest.mark.parametrize(
    "value",
    [
        None,
        "not-json",
        "[]",
        '{"X-Tenant": 123}',
        '{"X-Tenant":"a", "x-tenant":"b"}',
        '{"bad header":"a"}',
        '{"X-Tenant":"a\\r\\nb"}',
        '{"Host":"invalid"}',
        '{"Anthropic-Version":"other"}',
        '{"Authorization":"hidden"}',
        '{"X-API-Key":"hidden"}',
    ],
)
def test_invalid_gateway_headers_fail_before_loading_core(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("TEST_MODEL_HEADERS", raising=False)
    else:
        monkeypatch.setenv("TEST_MODEL_HEADERS", value)
    with pytest.raises(ValidationError) as error:
        build(llm_base_url="https://gateway.example", llm_headers_env="TEST_MODEL_HEADERS")
    assert "hidden" not in str(error.value)


@pytest.mark.parametrize("url", [None, "", "https://bad address.example"])
def test_gateway_headers_require_explicit_address(monkeypatch, url):
    monkeypatch.setenv("TEST_MODEL_HEADERS", '{"X-Tenant":"team"}')
    with pytest.raises(ValidationError):
        build(llm_base_url=url, llm_headers_env="TEST_MODEL_HEADERS")


def test_gateway_is_pinned_during_late_binding(monkeypatch, calls):
    monkeypatch.setenv("TEST_MODEL_HEADERS", '{"X-Tenant":"team"}')
    params = {
        "llm_base_url": "https://gateway.example/a/",
        "llm_model": "sample",
        "llm_api_key": "dummy",
        "llm_headers_env": "TEST_MODEL_HEADERS",
    }
    ctx = Config.from_dict({"llm": {"alt": {"target": "agent_core", "params": params}}}).context()
    source = DictConfigSource({})
    ConfigSourceProducer.put("default", source, ctx=ctx)
    model = LlmProducer.build_named("alt", ctx)
    try:
        source.put("llm.alt.base_url", "https://gateway.example/a")
        source.put("llm.alt.api_key", "rotated")
        model.health()
        assert calls[0][0].api_key == "rotated"
        for changed in ("https://gateway.example/b", "https://other.example/a/"):
            source.put("llm.alt.base_url", changed)
            with pytest.raises(ValidationError, match="gateway"):
                model.generate("hi")
        assert len(calls) == 1
    finally:
        model.close()
