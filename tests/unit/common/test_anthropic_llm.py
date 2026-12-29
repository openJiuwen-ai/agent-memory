# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AM 的模型契约和生命周期，无需安装可选的 Anthropic SDK。"""

import asyncio
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event, current_thread
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.egress import inventory
from jiuwen_memory.common.errors import HealthCheckError, LLMTimeoutError, ValidationError
from jiuwen_memory.common.llm.gateway import read_llm_headers
from jiuwen_memory.common.llm.llm_impl import LlmProducer, anthropic_llm
from jiuwen_memory.common.type_def import ChatMessage
from jiuwen_memory.config import AssemblyContext, Config
from jiuwen_memory.config.config_source import ConfigSourceProducer
from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource
from jiuwen_memory.config.context import ComponentConfig

pytestmark = pytest.mark.unit


def build(**params):
    return LlmProducer.build(
        "anthropic", {"llm_model": "sample", "llm_api_key": "dummy", **params}, AssemblyContext()
    )


@pytest.fixture
def calls(monkeypatch):
    recorded = []

    class Recording:
        def __init__(self, policy, verify, *, headers, use_api_key_header):
            self.policy = policy

        async def invoke(self, endpoint, turns, max_tokens):
            recorded.append((endpoint, turns, max_tokens, self.policy))
            return "OK"

    monkeypatch.setattr(anthropic_llm, "_load_messages", lambda: Recording)
    return recorded


@pytest.fixture(autouse=True)
def clean_process_headers(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)


@pytest.mark.parametrize(
    "headers, url",
    [
        ("X-Session: hidden", None),
        ("X-Session: hidden", ""),
        ("Host: hidden", "https://gateway.example"),
        ("X-Session: hidden\nx-session: other", "https://gateway.example"),
    ],
)
def test_process_headers_checked_before_loading_sdk(monkeypatch, headers, url):
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", headers)
    monkeypatch.setitem(sys.modules, anthropic_llm.__package__ + "._anthropic_messages", None)
    with pytest.raises(ValidationError) as error:
        build(llm_base_url=url)
    assert "hidden" not in str(error.value)


@pytest.mark.parametrize("at_startup", [True, False])
def test_process_headers_pin_the_original_gateway(monkeypatch, calls, at_startup):
    if at_startup:
        monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Session: first")
    params = {
        "llm_base_url": "https://gateway.example/a/",
        "llm_model": "sample",
        "llm_api_key": "dummy",
    }
    ctx = Config.from_dict({"llm": {"alt": {"target": "anthropic", "params": params}}}).context()
    source = DictConfigSource({})
    ConfigSourceProducer.put("default", source, ctx=ctx)
    model = LlmProducer.build_named("alt", ctx)
    try:
        monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Session: rotated")
        source.put("llm.alt.base_url", "https://gateway.example/a")
        source.put("llm.alt.api_key", "rotated")
        model.health()
        assert calls[0][0].api_key == "rotated"
        for changed in ("https://other.example/a", "https://gateway.example/b"):
            source.put("llm.alt.base_url", changed)
            with pytest.raises(ValidationError, match="gateway"):
                model.generate("hi")
        assert len(calls) == 1
    finally:
        model.close()


def test_process_headers_added_after_assembly_cannot_use_default_host(monkeypatch, calls):
    model = build()
    try:
        monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Session: late")
        with pytest.raises(HealthCheckError):
            model.health()
        assert not calls
    finally:
        model.close()


def test_runtime_close_releases_model_thread(monkeypatch, built_component):
    from jiuwen_memory.api import assemble_runtime

    threads = []

    async def record_thread(*_):
        threads.append(current_thread())
        return "OK"

    stub_transport(monkeypatch, record_thread)
    runtime = assemble_runtime(
        config={
            "globals": {"llm_model": "sample", "llm_api_key": "dummy"},
            "llm": {"default": "anthropic"},
        }
    )
    try:
        model = built_component(anthropic_llm.AnthropicLLM)
        assert model.generate("hi") == "OK"
        assert threads[-1].name == "anthropic-llm" and threads[-1].is_alive()
    finally:
        runtime.close()
    assert not threads[-1].is_alive()


def test_missing_dependency_is_local_to_selected_provider(monkeypatch):
    monkeypatch.setitem(sys.modules, anthropic_llm.__package__ + "._anthropic_messages", None)
    with pytest.raises(ImportError, match="JiuwenMemory"):
        build()
    echo = LlmProducer.build("echo", {}, AssemblyContext())
    assert "hello" in echo.generate("hello")


def test_unknown_provider_cannot_resolve_arbitrary_plugins():
    with pytest.raises(ValidationError, match="client_provider"):
        build(client_provider="other.module")


@pytest.mark.parametrize("mode", [None, "", False, "bearer", "X-Api-Key", {}])
def test_invalid_auth_mode_rejected_before_sdk_import(monkeypatch, mode):
    monkeypatch.setitem(sys.modules, anthropic_llm.__package__ + "._anthropic_messages", None)
    with pytest.raises(ValidationError, match="llm_auth_mode"):
        build(llm_auth_mode=mode)


def test_auth_mode_only_reads_instance_params(monkeypatch):
    modes = []

    def record(policy, verify, *, headers, use_api_key_header):
        modes.append(use_api_key_header)

    monkeypatch.setattr(anthropic_llm, "_load_messages", lambda: record)
    ctx = Config.from_dict(
        {
            "globals": {"llm_auth_mode": "x_api_key"},
            "llm": {
                "plain": {"target": "anthropic"},
                "gateway": {"target": "agent_core", "params": {"llm_auth_mode": "x_api_key"}},
                "native": {"target": "anthropic", "params": {"llm_auth_mode": "sdk"}},
            },
        }
    ).context()
    for name in ("plain", "gateway", "native"):
        LlmProducer.build_named(name, ctx).close()
    assert modes == [False, True, False]


@pytest.mark.parametrize("target", ["anthropic", "agent_core"])
def test_egress_inventory(target):
    (row,) = inventory(
        [("llm.default", "llm", target)], values={"llm_base_url": "https://gateway.example"}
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


def test_invalid_ca_rejected_before_loading_sdk(tmp_path):
    with pytest.raises(ValidationError):
        build(llm_ssl_verify=True, llm_ssl_ca_cert=str(tmp_path / "missing.crt"))


@pytest.mark.parametrize("field", ["llm_model", "llm_api_key"])
def test_blank_credentials(calls, field):
    with pytest.raises(ValidationError):
        build(**{field: " "}).generate("hi")
    assert not calls


@pytest.mark.parametrize("defaults,ordinary", [
    ({}, 4096),
    ({"llm_max_tokens": 3072, "llm_max_tokens_as_default": True}, 3072),
])
def test_implicit_max_tokens_applies_only_to_ordinary_calls(calls, defaults, ordinary):
    model = LlmProducer.build(
        "anthropic", {"llm_model": "sample", "llm_api_key": "dummy"},
        AssemblyContext(globals=defaults),
    )
    try:
        assert model.output_token_limit is None
        assert model.generate("hi") == "OK"
        assert calls[0][2] == ordinary
    finally:
        model.close()


def test_named_rotation_health_and_text_contract(calls):
    ctx = Config.from_yaml_str("""
llm:
  alt:
    target: anthropic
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
        assert llm.output_token_limit == 1024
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

    ctx = Config.from_dict({"llm": {"alt": {"target": "anthropic"}}}).context()
    ConfigSourceProducer.put("default", Managed({}), ctx=ctx)
    assert LlmProducer.build_named("alt", ctx) is sentinel


def stub_transport(monkeypatch, invoke):
    def factory(policy, verify, *, headers, use_api_key_header):
        return SimpleNamespace(invoke=invoke)

    monkeypatch.setattr(anthropic_llm, "_load_messages", lambda: factory)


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


@pytest.mark.parametrize("value", [None, 0, 1, "true", "false"])
def test_skip_tls_verify_requires_a_boolean(value, calls):
    with pytest.raises(ValidationError, match="skip_tls_verify"):
        build(llm_base_url="https://gateway.example", skip_tls_verify=value)


@pytest.mark.parametrize("url", [None, "", "http://gateway.example"])
def test_skip_tls_verify_requires_an_explicit_https_gateway(url, calls):
    with pytest.raises(ValidationError, match="skip_tls_verify|HTTPS"):
        build(llm_base_url=url, skip_tls_verify=True)


def test_skip_tls_verify_conflicts_with_ca_even_when_custom_ca_is_disabled(calls):
    with pytest.raises(ValidationError, match="llm_ssl_ca_cert"):
        build(
            llm_base_url="https://gateway.example",
            llm_ssl_verify=False,
            llm_ssl_ca_cert="custom.crt",
            skip_tls_verify=True,
        )


def test_skip_tls_verify_pins_the_gateway_even_without_headers(calls):
    params = {
        "llm_base_url": "https://gateway.example/a/",
        "llm_model": "sample",
        "llm_api_key": "dummy",
        "skip_tls_verify": True,
    }
    ctx = Config.from_dict({"llm": {"alt": {"target": "anthropic", "params": params}}}).context()
    source = DictConfigSource({})
    ConfigSourceProducer.put("default", source, ctx=ctx)
    with pytest.warns(RuntimeWarning, match="skip_tls_verify"):
        model = LlmProducer.build_named("alt", ctx)
    try:
        model.generate("hi")
        source.put("llm.alt.base_url", "https://other.example/a/")
        with pytest.raises(ValidationError, match="gateway"):
            model.generate("hi")
        assert len(calls) == 1
    finally:
        model.close()


@pytest.mark.parametrize(
    "url",
    [
        "https://gateway.example/a/ ",
        " https://gateway.example",
        "https://",
        "https://gateway.example:/api",
        "https://gateway.example:0/api",
        "https://gateway.example:65536/api",
        "https://a b",
        "https://gw\n.example",
    ],
)
def test_misconfigured_gateway_rejected_during_assembly(url, calls):
    with pytest.raises(ValidationError):
        build(llm_base_url=url, skip_tls_verify=True)
    assert not calls


def test_gateway_preserves_explicit_port(calls):
    url = "https://gateway.example:8443/api"
    model = build(llm_base_url=url)
    try:
        model.generate("hello")
        assert calls[0][0].base_url == url
    finally:
        model.close()


def test_https_validation_precedes_optional_import(monkeypatch):
    monkeypatch.setitem(sys.modules, anthropic_llm.__package__ + "._anthropic_messages", None)
    with pytest.raises(ValidationError, match="HTTPS"):
        build(llm_base_url="http://gateway.example")


def test_preview_target_uses_the_same_sdk_adapter(calls):
    model = LlmProducer.build(
        "agent_core",
        {"client_provider": "Anthropic", "llm_model": "sample", "llm_api_key": "dummy"},
        AssemblyContext(),
    )
    try:
        assert isinstance(model, anthropic_llm.AnthropicLLM)
        assert model.generate("hi") == "OK" and len(calls) == 1
    finally:
        model.close()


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
def test_invalid_gateway_headers_fail_before_loading_sdk(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("TEST_MODEL_HEADERS", raising=False)
    else:
        monkeypatch.setenv("TEST_MODEL_HEADERS", value)
    with pytest.raises(ValidationError) as error:
        build(llm_base_url="https://gateway.example", llm_headers_env="TEST_MODEL_HEADERS")
    assert "hidden" not in str(error.value)


def test_process_headers_cannot_duplicate_instance_header_before_loading_sdk(monkeypatch):
    monkeypatch.setenv("TEST_MODEL_HEADERS", '{"X-Tenant":"team"}')
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "x-TENANT: hidden")
    monkeypatch.setitem(sys.modules, anthropic_llm.__package__ + "._anthropic_messages", None)
    with pytest.raises(ValidationError, match="Duplicate") as error:
        build(llm_base_url="https://gateway.example", llm_headers_env="TEST_MODEL_HEADERS")
    assert "hidden" not in str(error.value)


@pytest.mark.parametrize("name", ["aUtHoRiZaTiOn", "X-API-KEY"])
@pytest.mark.parametrize("key", ["static", ""])  # 空值表示稍后由配置源绑定
def test_anthropic_headers_cannot_supply_credentials(monkeypatch, name, key):
    monkeypatch.setenv("TEST_MODEL_HEADERS", json.dumps({"X-Tenant": "team", name: "hidden"}))
    config = ComponentConfig(
        params={
            "llm_api_key": key,
            "llm_base_url": "https://gateway.example",
            "llm_headers_env": "TEST_MODEL_HEADERS",
        },
        ctx=AssemblyContext(),
        target="anthropic",
    )
    with pytest.raises(ValidationError) as error:
        read_llm_headers(config)
    assert "hidden" not in str(error.value)


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "https://bad address.example",
        "http://gateway.example",
        "https://",
        "https://gateway.example/a/ ",
    ],
)
def test_gateway_headers_require_explicit_address(monkeypatch, url):
    monkeypatch.setenv("TEST_MODEL_HEADERS", '{"X-Tenant":"team"}')
    monkeypatch.setitem(sys.modules, anthropic_llm.__package__ + "._anthropic_messages", None)
    config = ComponentConfig(
        params={"llm_base_url": url, "llm_headers_env": "TEST_MODEL_HEADERS"},
        ctx=AssemblyContext(),
        target="anthropic",
    )
    with pytest.raises(ValidationError, match="HTTPS"):
        read_llm_headers(config)
    with pytest.raises(ValidationError, match="HTTPS"):
        build(llm_base_url=url, llm_headers_env="TEST_MODEL_HEADERS")


def test_gateway_is_pinned_during_late_binding(monkeypatch, calls):
    monkeypatch.setenv("TEST_MODEL_HEADERS", '{"X-Tenant":"team"}')
    params = {
        "llm_base_url": "https://gateway.example/a/",
        "llm_model": "sample",
        "llm_api_key": "dummy",
        "llm_headers_env": "TEST_MODEL_HEADERS",
    }
    ctx = Config.from_dict({"llm": {"alt": {"target": "anthropic", "params": params}}}).context()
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
