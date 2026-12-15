# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Core 负责 Messages 协议和回复解析，AM 限定出站策略与可用于记忆的结果。"""

from __future__ import annotations

import ssl
from json import JSONDecodeError
from urllib.parse import urlsplit

import anthropic
from openjiuwen.core.foundation.llm.model_clients.anthropic_model_client import (
    AnthropicModelClient,
)
from openjiuwen.core.foundation.llm.schema.config import ModelClientConfig, ModelRequestConfig

from jiuwen_memory.common._support import (
    OUTBOUND_CONNECT_TIMEOUT_SECONDS,
    OutboundCallPolicy,
    outbound_verify,
)
from jiuwen_memory.common.errors import LLMServiceError, LLMTimeoutError, ValidationError
from jiuwen_memory.config.binding import BoundEndpoint


def _base_url(value: str | None) -> str:
    if value is None or value == "":
        return "https://api.anthropic.com"
    try:
        url = urlsplit(value.strip() if isinstance(value, str) else "")
        url.port
    except ValueError:
        raise ValidationError("Invalid agent_core llm_base_url") from None
    if url.scheme != "https" or not url.hostname:
        raise ValidationError("llm_base_url requires HTTPS and a host")
    if url.username is not None or url.query or url.fragment:
        raise ValidationError("llm_base_url requires HTTPS without credentials, query or fragment")
    return url.geturl()


class _ResponseClient(anthropic.DefaultAsyncHttpxClient):
    """Core 的错误日志会包含 SDK 的错误文本。只向上交付状态和重试信息。"""

    async def send(self, *args, **kwargs):
        response = await super().send(*args, **kwargs)
        if response.is_success:
            return response
        await response.aclose()
        headers = {
            k: v
            for k, v in response.headers.items()
            if k in ("retry-after", "retry-after-ms", "x-should-retry")
        }
        return type(response)(
            response.status_code, request=response.request, headers=headers, json={}
        )


class _MemoryMessagesClient(AnthropicModelClient):
    """沿用 Core 的 invoke 和请求级关闭，适配 AM 的传输策略和空内容语义。"""

    # 禁止继承 Core 的自动注册名，保持宿主中原有的 Anthropic 客户端。
    __client_name__ = None

    def __init__(
        self, endpoint: BoundEndpoint, policy: OutboundCallPolicy, verify, headers: dict[str, str]
    ) -> None:
        self.has_text = False
        self._gateway_headers = None
        self._policy = policy
        self._verify = verify
        super().__init__(
            ModelRequestConfig(model_name=endpoint.model),
            ModelClientConfig(
                client_provider="Anthropic",
                api_base=_base_url(endpoint.base_url),
                api_key=endpoint.api_key,
                custom_headers=headers or None,
                verify_ssl=True,
                timeout=policy.timeout,
                use_shared_llm_http_client=False,
            ),
        )

    def _build_request_headers(self, base_headers, request_headers):
        # Core 合并并过滤请求头。SDK DEBUG 会打印请求参数，故由请求专属客户端
        # 的 default_headers 发送，避免把网关会话凭据放入 extra_headers。
        self._gateway_headers = super()._build_request_headers(base_headers, request_headers)
        return {}

    async def _parse_response(self, response, parser=None):
        # Core 合并文本后，空文本块与完全缺失文本块均为 ""。经验抽取区分这两种情况。
        self.has_text = any(block.type == "text" for block in (response.content or []))
        return await super()._parse_response(response, parser)

    def _build_async_anthropic_client(
        self, timeout: float | None = None
    ) -> anthropic.AsyncAnthropic:
        # Core 默认启用重定向和全局连接缓存。凭据、CA 和生命周期限定在本次调用。
        config = self.model_client_config
        return anthropic.AsyncAnthropic(
            api_key=config.api_key,
            default_headers=self._gateway_headers or None,
            base_url=self._normalize_base_url(config.api_base),
            timeout=anthropic.Timeout(
                timeout or self._policy.timeout, connect=OUTBOUND_CONNECT_TIMEOUT_SECONDS
            ),
            max_retries=self._policy.max_retries,
            http_client=_ResponseClient(verify=self._verify, follow_redirects=False),
            _strict_response_validation=True,
        )


def _service_error(exc: Exception) -> Exception:
    # Core 用框架异常包装 SDK 错误。按原始类型/状态分类，不解析异常文本。
    cause: BaseException | None = exc
    seen = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, (anthropic.APITimeoutError, TimeoutError)):
            return LLMTimeoutError("agent_core request timed out")
        if isinstance(cause, anthropic.APIStatusError):
            return LLMServiceError(cause.status_code)
        if isinstance(cause, anthropic.APIConnectionError):
            return LLMServiceError()
        if isinstance(cause, (anthropic.APIError, JSONDecodeError, UnicodeDecodeError)):
            return LLMServiceError(response_error=True)
        cause = cause.__cause__
    return LLMServiceError(response_error=True)


class Messages:
    def __init__(
        self,
        base_url: str | None,
        policy: OutboundCallPolicy,
        ca_cert: str | None,
        *,
        headers: dict[str, str],
    ):
        _base_url(base_url)
        self._headers = headers
        self._policy = policy
        ca = outbound_verify(ca_cert)
        self._verify = ssl.create_default_context(cafile=ca) if isinstance(ca, str) else ca

    async def invoke(
        self, endpoint: BoundEndpoint, turns: list[dict[str, str]], max_tokens: int
    ) -> str:
        try:
            client = _MemoryMessagesClient(endpoint, self._policy, self._verify, self._headers)
            reply = await client.invoke(messages=turns, max_tokens=max_tokens)
        except ValidationError:
            raise
        except Exception as exc:
            raise _service_error(exc) from exc
        # finish_reason=stop 也可能来自缺少 stop_reason 的响应，使用原始结束原因。
        if (reply.provider_metadata or {}).get("stop_reason") not in ("end_turn", "stop_sequence"):
            raise LLMServiceError(response_error=True)
        if not isinstance(reply.content, str) or not reply.content.strip():
            raise LLMServiceError(empty_response=True, empty_content=client.has_text)
        return reply.content
