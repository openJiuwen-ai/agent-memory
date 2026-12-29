# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""仅在选择 Anthropic 时导入官方 SDK，使用请求级客户端隔离凭据和传输策略。"""

from __future__ import annotations

import ssl
from json import JSONDecodeError

import anthropic

from jiuwen_memory.common._support import OUTBOUND_CONNECT_TIMEOUT_SECONDS, OutboundCallPolicy
from jiuwen_memory.common.errors import LLMServiceError, LLMTimeoutError, ValidationError
from jiuwen_memory.common.llm.base import chat_usage
from jiuwen_memory.config.binding import BoundEndpoint

from ._status_error import model_status_error


def _api_root(url: str | None) -> str:
    # SDK 自动追加 /v1/messages。显式传官方默认地址，避免回落到宿主的环境变量。
    root = (url or "https://api.anthropic.com").rstrip("/")
    if root.endswith("/v1/messages"):
        return root.removesuffix("/v1/messages")
    return root.removesuffix("/v1")


def _api_key_auth(api_key: str):
    """每次发送（含重试）只接受 SDK 用本次密钥生成的单一认证头。"""

    def apply(request):
        headers = request.headers
        keys = headers.get_list("x-api-key")
        tokens = headers.get_list("authorization")
        if keys == [api_key] and not tokens:
            return request
        if keys or tokens != [f"Bearer {api_key}"]:
            raise ValidationError("Unexpected Anthropic authentication headers")
        del headers["authorization"]
        headers["x-api-key"] = api_key
        return request

    return apply


def _text(reply: anthropic.types.Message) -> str:
    if not isinstance(reply, anthropic.types.Message) or reply.stop_reason not in (
        "end_turn",
        "stop_sequence",
    ):
        raise LLMServiceError(response_error=True)
    blocks = [block.text for block in reply.content if block.type == "text"]
    text = "".join(blocks)
    if not text.strip():
        raise LLMServiceError(empty_response=True, empty_content=bool(blocks))
    counters = chat_usage.get()
    if counters is not None:
        counters.input_tokens = reply.usage.input_tokens
        counters.output_tokens = reply.usage.output_tokens
        counters.finish_reason = "stop"
    return text


class _ResponseClient(anthropic.DefaultAsyncHttpxClient):
    """SDK 异常会保存响应正文。错误时只交给它状态码和重试字段。"""

    output_error: LLMServiceError | None = None

    async def send(self, *args, **kwargs):
        self.output_error = None
        response = await super().send(*args, **kwargs)
        if response.is_success:
            return response
        await response.aclose()
        # The transport is scoped to one invocation. Never pass the provider body to the SDK.
        if response.status_code in (400, 422) and response.is_stream_consumed:
            try:
                error = model_status_error(response.status_code, response.json())
                if error.output_limit_exceeded:
                    self.output_error = error
            except (ValueError, RecursionError):
                pass
        headers = {
            k: v
            for k, v in response.headers.items()
            if k in ("retry-after", "retry-after-ms", "x-should-retry")
        }
        return type(response)(
            response.status_code, request=response.request, headers=headers, json={}
        )


class Messages:
    def __init__(
        self,
        policy: OutboundCallPolicy,
        verify: bool | str,
        *,
        headers: dict[str, str],
        use_api_key_header: bool,
    ):
        self._use_api_key_header = use_api_key_header
        self._headers = headers
        self._policy = policy
        self._verify = (
            ssl.create_default_context(cafile=verify) if isinstance(verify, str) else verify
        )

    async def invoke(
        self, endpoint: BoundEndpoint, turns: list[dict[str, str]], max_tokens: int
    ) -> str:
        system, messages = [], []
        for turn in turns:
            block = {"type": "text", "text": turn["content"]}
            if turn["role"] == "system":
                system.append(block)
            else:
                messages.append({"role": turn["role"], "content": [block]})

        try:
            auth = _api_key_auth(endpoint.api_key) if self._use_api_key_header else None
            async with _ResponseClient(
                verify=self._verify, follow_redirects=False, auth=auth
            ) as transport:
                client = anthropic.AsyncAnthropic(
                    api_key=endpoint.api_key,
                    # 不使用 extra_headers，避免会话信息进入 SDK 的请求参数调试日志。
                    default_headers=self._headers or None,
                    base_url=_api_root(endpoint.base_url),
                    timeout=anthropic.Timeout(
                        self._policy.timeout, connect=OUTBOUND_CONNECT_TIMEOUT_SECONDS
                    ),
                    max_retries=self._policy.max_retries,
                    http_client=transport,
                    _strict_response_validation=True,
                )
                if client.auth_token is not None:
                    raise ValidationError("Conflicting Anthropic credentials")
                reply = await client.messages.create(
                    model=endpoint.model,
                    messages=messages,
                    max_tokens=max_tokens,
                    **({"system": system} if system else {}),
                )
        except anthropic.APITimeoutError as exc:
            raise LLMTimeoutError("Anthropic request timed out") from exc
        except anthropic.APIConnectionError as exc:
            raise LLMServiceError() from exc
        except anthropic.APIStatusError as exc:
            if transport.output_error is not None:
                raise transport.output_error from exc
            raise LLMServiceError(exc.status_code) from exc
        except (anthropic.APIError, JSONDecodeError, UnicodeDecodeError) as exc:
            raise LLMServiceError(response_error=True) from exc
        return _text(reply)
