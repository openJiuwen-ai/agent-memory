# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Anthropic Messages 非流式纯文本，官方 SDK 鉴权或实例级网关请求头。"""

from __future__ import annotations

import ssl
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from json import JSONDecodeError
from threading import Lock
from typing import TYPE_CHECKING

from jiuwen_memory.common._support import (
    OUTBOUND_CONNECT_TIMEOUT_SECONDS,
    outbound_verify,
    parse_llm_https_url,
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
from jiuwen_memory.common.llm.headers import AUTH_HEADERS, read_llm_headers
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.type_def import ChatMessage

if TYPE_CHECKING:
    from anthropic import Anthropic

    from jiuwen_memory.config.config_source import ConfigSource
    from jiuwen_memory.config.context import ComponentConfig

logger = get_logger(__name__)


def _max_tokens(value: object) -> int:
    if isinstance(value, str) and value.strip().isdecimal():
        value = int(value)
    if type(value) is not int or value <= 0:
        raise ValidationError("max_tokens must be a positive integer")
    return value


def _sdk_base_url(value: str | None) -> str:
    """SDK 自动附加 /v1/messages，保留网关路径前缀。"""
    url = parse_llm_https_url(value or "https://api.anthropic.com")
    path = url.path.rstrip("/")
    suffix = "/v1/messages" if path.endswith("/v1/messages") else "/v1"
    return url._replace(path=path.removesuffix(suffix)).geturl()


class AnthropicLLM(LLM):
    def __init__(self, config: ComponentConfig, source: ConfigSource | None) -> None:
        from jiuwen_memory.config.keys import NS_LLM, resolve_instance_namespace

        try:
            import anthropic
        except ImportError as exc:
            raise ImportError("Install JiuwenMemory[anthropic] to use Anthropic Messages") from exc

        major, minor, *_ = anthropic.__version__.split(".")
        if int(major) != 2 or int(minor) < 20:
            raise ImportError("Anthropic Messages requires anthropic>=2.20,<3")
        self._sdk = anthropic
        self._source = source
        self._namespace = resolve_instance_namespace(NS_LLM, config.name, config.params)
        self._model = config.get("llm_model")
        self._api_key = config.get("llm_api_key") or ""
        self._headers = read_llm_headers(config)
        self._check_auth(self._api_key)
        base_url = config.get("llm_base_url")
        self._base_url = base_url.strip() if isinstance(base_url, str) else base_url
        if base_url and not self._base_url:
            raise ValidationError("llm_base_url must not be blank")
        self._sdk_url = _sdk_base_url(self._base_url)
        self._max_tokens = _max_tokens(config.get("llm_max_tokens", 4096))
        self._policy = read_outbound_call_policy(config, "llm")
        tls = read_outbound_ssl(config, "llm")
        if tls.verify:
            require_ca_file(tls.ca_cert, component="Anthropic", param="llm")
        ca = outbound_verify(tls.ca_cert if tls.verify else None)
        self._verify = ssl.create_default_context(cafile=ca) if isinstance(ca, str) else ca
        self._client: Anthropic | None = None
        self._active: Counter[Anthropic] = Counter()
        self._lock = Lock()

    def _check_auth(self, api_key: str) -> None:
        if api_key and not api_key.strip():
            raise ValidationError("llm_api_key must not be blank")
        if api_key and AUTH_HEADERS.intersection(self._headers):
            raise ValidationError("Choose llm_api_key or a gateway authentication header")

    def plugin_type(self) -> PluginType:
        return PluginType.LLM

    def close(self) -> None:
        with self._lock:
            self._retire_client()

    def _retire_client(self) -> None:
        # 持锁移除缓存。在途请求仍引用旧客户端，由最后一个请求负责关闭。
        client, self._client = self._client, None
        if client is not None and client not in self._active:
            client.close()

    @contextmanager
    def _client_for(self, api_key: str, base_url: str | None) -> Iterator[Anthropic]:
        url = self._sdk_url if base_url == self._base_url else _sdk_base_url(base_url)
        if self._headers and url != self._sdk_url:
            raise ValidationError("Reconfigure LLM headers before changing the gateway")
        with self._lock:
            if self._client is None or self._credentials != (api_key, url):
                self._retire_client()
                self._client = self._sdk.Anthropic(
                    api_key=api_key,
                    base_url=url,
                    # SDK 的请求级 DEBUG 日志只对已知鉴权头脱敏。
                    default_headers=self._headers,
                    timeout=self._sdk.Timeout(
                        self._policy.timeout, connect=OUTBOUND_CONNECT_TIMEOUT_SECONDS
                    ),
                    max_retries=self._policy.max_retries,
                    http_client=self._sdk.DefaultHttpxClient(
                        verify=self._verify, follow_redirects=False
                    ),
                    _strict_response_validation=True,
                )
                self._credentials = (api_key, url)
            client = self._client
            self._active[client] += 1
        try:
            yield client
        finally:
            with self._lock:
                self._active[client] -= 1
                if not self._active[client]:
                    del self._active[client]
                    if client is not self._client:
                        client.close()

    def health(self) -> None:
        try:
            self.generate("Reply with OK.", max_tokens=128)
        except (LLMTimeoutError, LLMServiceError, ValidationError) as exc:
            raise HealthCheckError("Anthropic Messages health check failed") from exc

    def chat(self, messages: list[ChatMessage], **options: object) -> str:
        from jiuwen_memory.config.binding import resolve_endpoint

        ep = resolve_endpoint(
            self._source,
            namespace=self._namespace,
            fallback_model=self._model,
            fallback_api_key=self._api_key,
            fallback_base_url=self._base_url,
        )
        if not (ep.model or "").strip() or not (ep.api_key or self._headers):
            raise ValidationError(
                "Anthropic requires llm_model and either llm_api_key or gateway headers"
            )
        if ep.api_key != self._api_key:
            self._check_auth(ep.api_key)
        system = []
        turns = []
        for msg in messages:
            if not isinstance(msg.content, str) or msg.role not in {"user", "assistant", "system"}:
                raise ValidationError("Anthropic requires text chat messages")
            if msg.role == "system":
                if msg.content.strip():
                    system.append({"type": "text", "text": msg.content})
            else:
                turns.append({"role": msg.role, "content": msg.content})
        if not turns:
            raise ValidationError("Anthropic requires at least one non-system message")

        sdk = self._sdk
        max_tokens = (
            _max_tokens(options["max_tokens"]) if "max_tokens" in options else self._max_tokens
        )
        try:
            with self._client_for(ep.api_key, ep.base_url) as client:
                # 新版 Messages API 不再接受 temperature、top_p、top_k。
                response = client.messages.create(
                    model=ep.model,
                    messages=turns,
                    system=system or sdk.omit,
                    # 请求级覆盖 SDK 进程环境中的鉴权头，未选中的凭据明确移除。
                    extra_headers={
                        "authorization": self._headers.get(
                            "authorization", f"Bearer {ep.api_key}" if ep.api_key else sdk.omit
                        ),
                        "x-api-key": self._headers.get("x-api-key", sdk.omit),
                    },
                    max_tokens=max_tokens,
                )
        except sdk.APITimeoutError as exc:
            logger.warning("Anthropic Messages timed out")
            raise LLMTimeoutError("Anthropic Messages timed out") from exc
        except sdk.APIConnectionError as exc:
            logger.warning("Anthropic connection failed")
            raise LLMServiceError() from exc
        except sdk.APIStatusError as exc:
            logger.warning("Anthropic HTTP %s", exc.status_code)
            raise LLMServiceError(exc.status_code) from exc
        except (sdk.APIError, JSONDecodeError, UnicodeDecodeError) as exc:
            logger.warning("Invalid Anthropic response")
            raise LLMServiceError(response_error=True) from exc

        reason = response.stop_reason if response is not None else None
        if reason not in {"end_turn", "stop_sequence"}:
            logger.warning("Incomplete Anthropic response: stop_reason=%s", reason)
            raise LLMServiceError(response_error=True)
        blocks = [block.text for block in response.content if block.type == "text"]
        text = "".join(blocks)
        if not text.strip():
            raise LLMServiceError(empty_response=True, empty_content=bool(blocks))
        return text


@LlmProducer.register("anthropic")
def _build(config: ComponentConfig) -> LLM:
    from jiuwen_memory.config.config_source import ConfigSourceProducer

    source = ConfigSourceProducer.get_cached("default")
    if config.name and callable(getattr(source, "build_model", None)):
        return source.build_model(config.name)
    frozen = source.for_model() if callable(getattr(source, "for_model", None)) else source
    return AnthropicLLM(config, frozen)


declare(
    "llm", "anthropic", remote=True, sends={"query"},
    endpoint_param="llm_base_url", note="Claude Messages receives prompts and text",
)
