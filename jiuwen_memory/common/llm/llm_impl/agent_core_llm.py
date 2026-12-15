# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""可选的 agent-core 文本入口。只有选中该 target 时才加载 Core。"""

from __future__ import annotations

import asyncio
from threading import Lock
from typing import TYPE_CHECKING

from jiuwen_memory.common._support import (
    read_outbound_call_policy,
    read_outbound_ssl,
    require_ca_file,
)
from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.egress import declare
from jiuwen_memory.common.errors import (
    HealthCheckError,
    LLMServiceError,
    LLMTimeoutError,
    ValidationError,
)
from jiuwen_memory.common.llm.base import LLM, LlmProducer
from jiuwen_memory.common.llm.headers import read_llm_headers, same_gateway
from jiuwen_memory.common.loop_runner import LoopRunner
from jiuwen_memory.common.type_def import ChatMessage

if TYPE_CHECKING:
    from jiuwen_memory.config.binding import BoundEndpoint
    from jiuwen_memory.config.config_source import ConfigSource
    from jiuwen_memory.config.context import ComponentConfig


def _provider(name: str):
    # 仅装配显式支持的协议。扩展时在这里添加实现，业务算子不感知厂商。
    if not isinstance(name, str) or name.lower() != "anthropic":
        raise ValidationError("Unsupported agent_core client_provider")
    try:
        from ._core_messages import Messages
    except ImportError as exc:
        raise ImportError(
            "agent_core requires openjiuwen with Anthropic Messages and its SDK. "
            "Install JiuwenMemory[agent] with a compatible Core version."
        ) from exc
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


class AgentCoreLLM(LLM):
    """同步 LLM 端口。每次请求独立解析凭据，循环仅由本实例持有。"""

    def __init__(self, config: ComponentConfig, source: ConfigSource | None) -> None:
        from jiuwen_memory.config.keys import NS_LLM, resolve_instance_namespace

        self._source = source
        self._namespace = resolve_instance_namespace(NS_LLM, config.name, config.params)
        self._model = config.get("llm_model")
        self._api_key = config.get("llm_api_key") or ""
        self._url = config.get("llm_base_url")
        headers = read_llm_headers(config)
        self._bound_gateway = self._url if headers else None
        self._tokens = _tokens(config.get("llm_max_tokens", 4096))
        self._policy = read_outbound_call_policy(config, "llm")
        tls = read_outbound_ssl(config, "llm")
        if tls.verify:
            require_ca_file(tls.ca_cert, component="agent_core", param="llm")
        provider = _provider(config.params.get("client_provider", "Anthropic"))
        self._backend = provider(
            self._url, self._policy, tls.ca_cert if tls.verify else None, headers=headers
        )
        self._runner = LoopRunner("agent-core-llm")
        self._lock = Lock()
        self._active = 0
        self._closed = False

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
            raise HealthCheckError("agent_core model health check failed") from exc

    async def _invoke(
        self, endpoint: BoundEndpoint, turns: list[dict[str, str]], max_tokens: int
    ) -> str:
        try:
            async with asyncio.timeout(self._policy.timeout):
                return await self._backend.invoke(endpoint, turns, max_tokens)
        except TimeoutError as exc:
            raise LLMTimeoutError("agent_core request timed out") from exc

    def chat(self, messages: list[ChatMessage], **options: object) -> str:
        from jiuwen_memory.config.binding import resolve_endpoint

        turns = []
        for msg in messages:
            if msg.role not in ("system", "user", "assistant") or not isinstance(msg.content, str):
                raise ValidationError("agent_core requires text messages")
            if msg.role != "system" or msg.content.strip():
                turns.append({"role": msg.role, "content": msg.content})
        if not any(turn["role"] != "system" for turn in turns):
            raise ValidationError("agent_core requires a non-system message")
        tokens = _tokens(options.get("max_tokens", self._tokens))
        endpoint = resolve_endpoint(
            self._source,
            namespace=self._namespace,
            fallback_model=self._model,
            fallback_api_key=self._api_key,
            fallback_base_url=self._url,
        )
        if self._bound_gateway and not same_gateway(self._bound_gateway, endpoint.base_url):
            raise ValidationError("Reconfigure LLM headers before changing the gateway")
        if not (endpoint.model or "").strip() or not endpoint.api_key.strip():
            raise ValidationError("agent_core requires llm_model and llm_api_key")
        with self._lock:
            if self._closed:
                raise ValidationError("agent_core model is closed")
            self._active += 1
        try:
            return self._runner.run(self._invoke(endpoint, turns, tokens))
        finally:
            with self._lock:
                self._active -= 1
                retire = self._closed and not self._active
            if retire:
                self._runner.close()


@LlmProducer.register("agent_core")
def _build(config: ComponentConfig) -> LLM:
    from jiuwen_memory.config.config_source import ConfigSourceProducer

    source = ConfigSourceProducer.get_cached("default")
    if config.name and callable(getattr(source, "build_model", None)):
        return source.build_model(config.name)
    frozen = source.for_model() if callable(getattr(source, "for_model", None)) else source
    return AgentCoreLLM(config, frozen)


declare(
    "llm",
    "agent_core",
    remote=True,
    sends={"query"},
    endpoint_param="llm_base_url",
    note="Agent Core receives text prompts and messages",
)
