# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Anthropic Messages 非流式文本适配器。"""

from __future__ import annotations

import asyncio
from threading import Lock
from typing import TYPE_CHECKING

from jiuwen_memory.common._support import gateway_verify, read_outbound_call_policy
from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.egress import declare
from jiuwen_memory.common.errors import (
    HealthCheckError,
    LLMServiceError,
    LLMTimeoutError,
    ValidationError,
)
from jiuwen_memory.common.llm.base import LLM, LlmProducer, uses_chat_token_default
from jiuwen_memory.common.llm.gateway import gateway_url, read_llm_headers, validate_sdk_headers
from jiuwen_memory.common.loop_runner import LoopRunner
from jiuwen_memory.common.type_def import ChatMessage

if TYPE_CHECKING:
    from jiuwen_memory.config.binding import BoundEndpoint
    from jiuwen_memory.config.config_source import ConfigSource
    from jiuwen_memory.config.context import ComponentConfig


def _load_messages():
    try:
        from ._anthropic_messages import Messages
    except ImportError as exc:
        raise ImportError("Install JiuwenMemory[anthropic] for Anthropic Messages") from exc
    return Messages


def _tokens(value: object) -> int:
    if isinstance(value, str) and value.strip().isdecimal():
        try:
            value = int(value)
        except ValueError:
            raise ValidationError("max_tokens must be a positive integer") from None
    if type(value) is not int or value <= 0:
        raise ValidationError("max_tokens must be a positive integer")
    return value


class AnthropicLLM(LLM):
    """同步 LLM 端口。每次请求独立解析凭据，循环仅由本实例持有。"""

    def __init__(self, config: ComponentConfig, source: ConfigSource | None) -> None:
        from jiuwen_memory.config.keys import NS_LLM, resolve_instance_namespace

        self._source = source
        self._namespace = resolve_instance_namespace(NS_LLM, config.name, config.params)
        self._model = config.get("llm_model")
        self._api_key = config.get("llm_api_key") or ""
        provider = config.params.get("client_provider", "Anthropic")
        if not isinstance(provider, str) or provider.lower() != "anthropic":
            raise ValidationError("Unsupported Anthropic client_provider")
        auth_mode = config.params.get("llm_auth_mode", "sdk")
        if auth_mode not in ("sdk", "x_api_key"):
            raise ValidationError("llm_auth_mode must be sdk or x_api_key")
        self._url = gateway_url(config.get("llm_base_url"))
        self._headers = read_llm_headers(config)
        has_headers = validate_sdk_headers(self._headers)
        if has_headers and self._url is None:
            raise ValidationError("LLM headers require an explicit HTTPS llm_base_url")
        verify = gateway_verify(config, "llm", component="anthropic")
        self._pin_gateway = bool(self._headers) or has_headers or verify is False
        configured = config.get("llm_max_tokens")
        self._tokens = _tokens(configured) if configured is not None else None
        self._chat_default_only = uses_chat_token_default(config)
        self._policy = read_outbound_call_policy(config, "llm")
        messages = _load_messages()
        self._backend = messages(
            self._policy, verify, headers=self._headers, use_api_key_header=auth_mode == "x_api_key"
        )
        self._runner = LoopRunner("anthropic-llm")
        self._lock = Lock()
        self._active = 0
        self._closed = False

    @property
    def output_token_limit(self) -> int | None:
        return None if self._chat_default_only else self._tokens

    def plugin_type(self) -> PluginType:
        return PluginType.LLM

    def close(self) -> None:
        # 热更新可能与请求并发。最后一个请求结束后再回收事件循环。
        with self._lock:
            self._closed = True
            idle = not self._active
        if idle:
            self._runner.close()

    def health(self) -> None:
        try:
            self.generate("Reply with OK.", max_tokens=128)
        except (LLMServiceError, LLMTimeoutError, ValidationError) as exc:
            raise HealthCheckError("anthropic model health check failed") from exc

    async def _invoke(
        self, endpoint: BoundEndpoint, turns: list[dict[str, str]], max_tokens: int
    ) -> str:
        # SDK 在循环线程内为每次请求重新读取进程头，包括装配后新增的头。
        gateway = gateway_url(endpoint.base_url)
        pin_gateway = validate_sdk_headers(self._headers) or self._pin_gateway
        if pin_gateway and (self._url is None or gateway != self._url):
            raise ValidationError("Reconfigure LLM headers and TLS before changing the gateway")
        try:
            async with asyncio.timeout(self._policy.timeout):
                return await self._backend.invoke(endpoint, turns, max_tokens)
        except TimeoutError as exc:
            raise LLMTimeoutError("anthropic request timed out") from exc

    def chat(self, messages: list[ChatMessage], **options: object) -> str:
        from jiuwen_memory.config.binding import resolve_endpoint

        turns = []
        for msg in messages:
            if msg.role not in ("system", "user", "assistant") or not isinstance(msg.content, str):
                raise ValidationError("anthropic requires text messages")
            if msg.role != "system" or msg.content.strip():
                turns.append({"role": msg.role, "content": msg.content})
        if not any(turn["role"] != "system" for turn in turns):
            raise ValidationError("anthropic requires a non-system message")
        tokens = _tokens(options.get("max_tokens", self._tokens or 4096))
        endpoint = resolve_endpoint(
            self._source,
            namespace=self._namespace,
            fallback_model=self._model,
            fallback_api_key=self._api_key,
            fallback_base_url=self._url,
        )
        if not (endpoint.model or "").strip() or not endpoint.api_key.strip():
            raise ValidationError("anthropic requires llm_model and llm_api_key")
        with self._lock:
            if self._closed:
                raise ValidationError("anthropic model is closed")
            self._active += 1
        try:
            return self._runner.run(self._invoke(endpoint, turns, tokens))
        finally:
            with self._lock:
                self._active -= 1
                retire = self._closed and not self._active
            if retire:
                self._runner.close()


_HOST_INSPECTORS = {
    "host_managed_model": lambda _: True, "gateway_bound_headers": lambda _: True,
}


@LlmProducer.register("agent_core", config_inspectors=_HOST_INSPECTORS)  # 预览版兼容名
@LlmProducer.register("anthropic", config_inspectors=_HOST_INSPECTORS)
def _build(config: ComponentConfig) -> LLM:
    from jiuwen_memory.config.config_source import ConfigSourceProducer

    source = ConfigSourceProducer.get_cached("default")
    if config.name and callable(getattr(source, "build_model", None)):
        return source.build_model(config.name)
    frozen = source.for_model() if callable(getattr(source, "for_model", None)) else source
    model = AnthropicLLM(config, frozen)
    if config.ctx.register_close is not None:
        config.ctx.register_close(model.close)
    return model


for _target in ("anthropic", "agent_core"):
    declare(
        "llm",
        _target,
        remote=True,
        sends={"query"},
        endpoint_param="llm_base_url",
        note="Anthropic Messages receives text prompts and messages",
    )
