"""OpenAILLM 单元测试。

使用 Mock 替换 openai client，隔离外部 API 依赖。
"""

from dataclasses import dataclass
from unittest.mock import MagicMock

import httpx
import openai
import pytest

from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.errors import HealthCheckError, LLMTimeoutError
from jiuwen_memory.common.llm.llm_impl import LlmProducer
from jiuwen_memory.common.llm.llm_impl.dashscope_llm import DashScopeLLM
from jiuwen_memory.common.llm.llm_impl.openai_llm import OpenAILLM
from jiuwen_memory.common.type_def import ChatMessage

# ---------------------------------------------------------------------------
# Helper: Mock openai client
# ---------------------------------------------------------------------------


class MockCompletionChoice:
    """Mock chat.completions.create 返回中的 choice。"""

    def __init__(self, content: str | None) -> None:
        self.message = MagicMock()
        self.message.content = content


class MockCompletionResponse:
    """Mock chat.completions.create 返回对象。"""

    def __init__(self, content: str | None) -> None:
        self.choices = [MockCompletionChoice(content)]


@dataclass(frozen=True)
class MockLLMConfig:
    """OpenAILLM test double configuration."""

    default_content: str = "mock response"
    model_name: str = "gpt-4o"
    base_url: str | None = None
    default_temperature: float = 0.0
    default_max_tokens: int = 4096


def _make_mock_llm(
    config: MockLLMConfig | None = None, *, llm_class=OpenAILLM,
) -> OpenAILLM:
    """创建使用 Mock client 的 OpenAILLM。"""
    config = config or MockLLMConfig()
    llm = llm_class(
        model_name=config.model_name,
        base_url=config.base_url,
        api_key="mock-key",
        default_temperature=config.default_temperature,
        default_max_tokens=config.default_max_tokens,
    )
    mock_create = MagicMock(return_value=MockCompletionResponse(config.default_content))
    # 访问 .client 触发惰性建客户端（api_key 已给），再替换其 create 为 mock。
    llm.client.chat.completions.create = mock_create
    return llm


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_plugin_type():
    """T-L-01: plugin_type 返回 LLM。"""
    llm = _make_mock_llm()
    assert llm.plugin_type() == PluginType.LLM


def test_chat_basic():
    """T-L-02: 单轮对话返回助手回复文本。"""
    llm = _make_mock_llm(MockLLMConfig(default_content="hello assistant"))
    messages = [
        ChatMessage(role="user", content="hello"),
    ]
    result = llm.chat(messages)
    assert result == "hello assistant"


def test_chat_multi_turn():
    """T-L-03: 多轮对话：system + user → 返回助手回复。"""
    llm = _make_mock_llm(MockLLMConfig(default_content="I prefer Python"))
    messages = [
        ChatMessage(role="system", content="You are a helpful assistant."),
        ChatMessage(role="user", content="What language do you prefer?"),
    ]
    result = llm.chat(messages)
    assert result == "I prefer Python"
    call_kwargs = llm.client.chat.completions.create.call_args
    oa_messages = call_kwargs.kwargs["messages"]
    assert oa_messages[0]["role"] == "system"
    assert oa_messages[1]["role"] == "user"


def test_chat_options_override():
    """T-L-04: options 参数可覆盖默认 temperature / max_tokens。"""
    llm = _make_mock_llm(MockLLMConfig(default_temperature=0.0, default_max_tokens=4096))
    llm.chat([ChatMessage(role="user", content="test")], temperature=0.7, max_tokens=100)

    call_kwargs = llm.client.chat.completions.create.call_args.kwargs
    assert call_kwargs["temperature"] == 0.7
    assert call_kwargs["max_tokens"] == 100


def test_chat_default_params():
    """T-L-05: 无 options 时使用构造参数的默认值。"""
    llm = _make_mock_llm(MockLLMConfig(default_temperature=0.5, default_max_tokens=2048))
    llm.chat([ChatMessage(role="user", content="test")])

    call_kwargs = llm.client.chat.completions.create.call_args.kwargs
    assert call_kwargs["temperature"] == 0.5
    assert call_kwargs["max_tokens"] == 2048
    assert "extra_body" not in call_kwargs


def test_generate():
    """T-L-06: generate 单 prompt 便捷方法。"""
    llm = _make_mock_llm(MockLLMConfig(default_content="generated text"))
    result = llm.generate("test prompt")
    assert result == "generated text"
    call_kwargs = llm.client.chat.completions.create.call_args.kwargs
    oa_messages = call_kwargs["messages"]
    assert len(oa_messages) == 1
    assert oa_messages[0]["role"] == "user"
    assert oa_messages[0]["content"] == "test prompt"


def test_health():
    """T-L-07: health 正常时返回 None。"""
    llm = _make_mock_llm()
    assert llm.health() is None
    assert "extra_body" not in llm.client.chat.completions.create.call_args.kwargs


def test_health_failure():
    """T-L-08: health 失败时抛 HealthCheckError。"""
    llm = _make_mock_llm()
    llm.client.chat.completions.create = MagicMock(side_effect=Exception("API down"))
    with pytest.raises(HealthCheckError):
        llm.health()


# ---------------------------------------------------------------------------
# Producer tests
# ---------------------------------------------------------------------------


def test_producer_known():
    """T-P-01: LlmProducer 已注册内置 LLM Provider。"""
    assert "openai" in LlmProducer.known()
    assert "dashscope" in LlmProducer.known()
    assert "echo" in LlmProducer.known()


def test_producer_unknown_type():
    """T-P-02: 不支持的 llm_type 抛 ValidationError。"""
    from jiuwen_memory.common.errors import ValidationError
    from jiuwen_memory.config import AssemblyContext

    with pytest.raises(ValidationError):
        LlmProducer.build("unknown", {}, AssemblyContext())


def test_chat_converts_openai_timeout_to_contract_error():
    """超时契约：适配器把 openai.APITimeoutError 转换为 LLMTimeoutError，构建层不感知 SDK。"""
    llm = _make_mock_llm()
    request = httpx.Request("POST", "https://provider.invalid/v1/chat/completions")
    llm.client.chat.completions.create = MagicMock(
        side_effect=openai.APITimeoutError(request=request)
    )

    with pytest.raises(LLMTimeoutError) as error:
        llm.chat([ChatMessage(role="user", content="hi")])

    assert isinstance(error.value.__cause__, openai.APITimeoutError)


@pytest.mark.parametrize("llm_class", [OpenAILLM, DashScopeLLM])
@pytest.mark.parametrize("status", [401, 405, 429, 503, None])
def test_model_service_error_is_safe_and_has_http_status(status, llm_class):
    from jiuwen_memory.common.errors import LLMServiceError
    from jiuwen_memory_entry.core.error_response import error_response

    llm = _make_mock_llm(llm_class=llm_class)
    request = httpx.Request("POST", "https://private.invalid/v1")
    error = openai.APIConnectionError(request=request) if status is None else openai.APIStatusError(
        "private response body", response=httpx.Response(status, request=request), body=None,
    )
    llm.client.chat.completions.create.side_effect = error
    with pytest.raises(LLMServiceError) as captured:
        llm.chat([ChatMessage(role="user", content="hello")])
    http_status, body, _ = error_response(type(captured.value), str(captured.value))
    assert http_status == 502
    assert "private" not in body["message"]
    assert "model" in body["message"]
    if status is not None:
        assert str(status) in body["message"]


@pytest.mark.parametrize("llm_class", [OpenAILLM, DashScopeLLM])
@pytest.mark.parametrize("validation_error", [False, True])
def test_response_validation_error_becomes_service_error(llm_class, validation_error):
    from jiuwen_memory.common.errors import LLMServiceError
    from jiuwen_memory_entry.core.error_response import error_response

    llm = _make_mock_llm(llm_class=llm_class)
    request = httpx.Request("POST", "https://private.invalid/v1")
    if validation_error:
        error = openai.APIResponseValidationError(
            response=httpx.Response(200, request=request), body={"private": "content"},
        )
    else:
        error = openai.APIError("private response", request=request, body=None)
    llm.client.chat.completions.create.side_effect = error
    try:
        with pytest.raises(LLMServiceError) as caught:
            llm.chat([ChatMessage(role="user", content="hello")])
        assert caught.value.__cause__ is error
        status, body, _ = error_response(type(caught.value), caught.value)
        assert status == 502 and not body["retryable"]
        assert body["message"] == "Memory model service returned an invalid response."
    finally:
        llm.close()


@pytest.mark.parametrize("llm_class", [OpenAILLM, DashScopeLLM])
@pytest.mark.parametrize("empty_choices, content", [(True, None), (False, None),
                                                   (False, ""), (False, " \n\t")])
def test_empty_response_retries_once_then_returns_service_error(llm_class, empty_choices, content):
    from jiuwen_memory.common.errors import LLMServiceError
    from jiuwen_memory.construction.llm_retry import call_llm_with_retry
    from jiuwen_memory_entry.core.error_response import error_response

    llm = _make_mock_llm(llm_class=llm_class)
    create = llm.client.chat.completions.create
    create.return_value = MockCompletionResponse(content)
    if empty_choices:
        create.return_value.choices = []
    try:
        with pytest.raises(LLMServiceError) as caught:
            call_llm_with_retry(
                llm.chat, [ChatMessage(role="user", content="hello")],
                max_attempts=3, backoff_ms=0, logger=MagicMock(), label="test",
            )
        assert create.call_count == 2
        assert caught.value.empty_content is (not empty_choices)
        status, body, _ = error_response(type(caught.value), caught.value)
        assert status == 502 and not body["retryable"]
        assert body["message"] == (
            "Memory model service returned an empty response; automatic retries have ended."
        )
    finally:
        llm.close()


@pytest.mark.parametrize("llm_class", [OpenAILLM, DashScopeLLM])
@pytest.mark.parametrize("first_content, calls", [(" ", 2), ("[]", 1)])
def test_empty_response_can_recover_with_valid_empty_json(llm_class, first_content, calls):
    from jiuwen_memory.construction.llm_retry import call_llm_with_retry

    llm = _make_mock_llm(llm_class=llm_class)
    create = llm.client.chat.completions.create
    create.side_effect = [MockCompletionResponse(first_content), MockCompletionResponse("[]")]
    try:
        assert call_llm_with_retry(
            llm.chat, [ChatMessage(role="user", content="hello")],
            max_attempts=3, backoff_ms=0, logger=MagicMock(), label="test",
        ) == "[]"
        assert create.call_count == calls
    finally:
        llm.close()


@pytest.mark.unit
@pytest.mark.parametrize("target", ["openai", "dashscope"])
@pytest.mark.parametrize("defaults,params,expected,ordinary", [
    ({}, {}, 16384, 4096),
    ({"llm_max_tokens": 4096}, {}, 4096, 4096),
    ({}, {"llm_max_tokens": 4096}, 4096, 4096),
    ({}, {"llm_max_tokens": 32768}, 32768, 32768),
    ({"llm_max_tokens": 3072, "llm_max_tokens_as_default": True}, {}, 16384, 3072),
    ({"llm_max_tokens_as_default": True}, {"llm_max_tokens": 4096}, 4096, 4096),
])
def test_dreaming_distinguishes_explicit_limits_from_chat_defaults(
    target, defaults, params, expected, ordinary, monkeypatch,
):
    from jiuwen_memory.config import AssemblyContext
    from jiuwen_memory.construction.profile_merge_impl.llm_profile_merge import LLMProfileMerge

    monkeypatch.setattr(openai, "OpenAI", MagicMock())
    ctx = AssemblyContext(globals=defaults)
    model = LlmProducer.build(target, {"llm_api_key": "dummy", **params}, ctx)
    try:
        create = MagicMock(return_value=MockCompletionResponse("ok"))
        model.client.chat.completions.create = create
        assert LLMProfileMerge(lambda: model).merge("", ["test"]) == "ok"
        assert model.generate("test") == "ok"
        sent = [call.kwargs["max_tokens"] for call in create.call_args_list]
        assert sent == [expected, ordinary]
    finally:
        model.close()


@pytest.mark.unit
@pytest.mark.parametrize("status,detail,expected", [
    (400, {"message": "max_tokens is too large"}, 8192),
    (400, {"message": "max_tokens is too large: 16384. Model supports at most 4096 tokens"}, 4096),
    (400, {"message": "Range of max_tokens should be [1, 6144]"}, 6144),
    (400, {"message": "max_tokens: 16384 > 4096, which is the maximum allowed"}, 4096),
    (400, {"message": "max_tokens 不能超过 4096 个 token"}, 4096),
    (400, {"code": "max_tokens_too_large", "max_output_tokens": 7168}, 7168),
    (422, {"param": "max_tokens", "message": "must be less than or equal to 3072"}, 3072),
    (400, {"param": "max_tokens", "message": "unsupported parameter"}, None),
    (400, {"message": "maximum context length is 4096, reduce max_tokens"}, None),
    (400, {"message": "input tokens plus max_tokens exceed the limit"}, None),
    (400, {"message": "Prompt is too large. Reduce max_tokens."}, None),
    (400, {"param": "messages", "message": "too large, reduce max_tokens"}, None),
    (400, {"message": "max_tokens cannot exceed 32768"}, None),
    (401, {"message": "max_tokens is too large"}, None),
])
def test_profile_retries_only_explicit_output_rejections(status, detail, expected, monkeypatch):
    from jiuwen_memory.common.errors import LLMServiceError
    from jiuwen_memory.construction.profile_merge_impl.llm_profile_merge import LLMProfileMerge

    monkeypatch.setattr("jiuwen_memory.construction.llm_retry.time.sleep", lambda _: None)
    monkeypatch.setattr(openai, "OpenAI", MagicMock())
    model = OpenAILLM(api_key="dummy")
    request = httpx.Request("POST", "https://private.invalid/v1")
    error = openai.APIStatusError(
        "private", response=httpx.Response(status, request=request), body={"error": detail},
    )
    create = MagicMock(side_effect=[error, MockCompletionResponse("ok")])
    try:
        model.client.chat.completions.create = create
        merger = LLMProfileMerge(lambda: model)
        if expected is None:
            with pytest.raises(LLMServiceError) as caught:
                merger.merge("", ["test"])
            assert not caught.value.retryable
            assert "private" not in str(caught.value)
        else:
            assert merger.merge("", ["test"]) == "ok"
        sent = [call.kwargs["max_tokens"] for call in create.call_args_list]
        assert sent == ([16384, expected] if expected else [16384])
    finally:
        model.close()


def test_openai_reports_request_local_usage_without_content():
    from types import SimpleNamespace

    from jiuwen_memory.common.llm.base import ChatUsage, chat_usage

    model = _make_mock_llm()
    response = model.client.chat.completions.create.return_value
    response.usage = SimpleNamespace(prompt_tokens=201, completion_tokens=17)
    response.choices[0].finish_reason = "length"
    counters = ChatUsage()
    token = chat_usage.set(counters)
    try:
        model.chat([ChatMessage(role="user", content="private")])
    finally:
        chat_usage.reset(token)
    assert counters == ChatUsage(201, 17, "length")
