# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""OpenAILLM — OpenAI 兼容 Chat Completions API 实现。

调用 OpenAI SDK 的 chat.completions.create 接口，支持：
  - 官方 OpenAI API
  - vLLM / LocalAI 等自部署 OpenAI 兼容后端（通过 base_url 指定）

模型名、URL、API KEY 优先经 :class:`~config.config_source.ConfigSource`
在每次 ``chat`` / ``health`` 路径晚绑定（S08）；构造参数仅为装配期回落默认值。
凭证变化时重建客户端。
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from threading import RLock
from typing import TYPE_CHECKING

import openai

from jiuwen_memory.common._support import (
    DEFAULT_OUTBOUND_MAX_RETRIES,
    DEFAULT_OUTBOUND_TIMEOUT_SECONDS,
    OUTBOUND_CONNECT_TIMEOUT_SECONDS,
    outbound_verify,
    read_outbound_call_policy,
    read_outbound_ssl,
    require_ca_file,
    require_https,
)
from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.egress import declare
from jiuwen_memory.common.errors import HealthCheckError, LLMServiceError, LLMTimeoutError
from jiuwen_memory.common.llm.base import LlmProducer, chat_usage
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.type_def import ChatMessage

from ..base import LLM

if TYPE_CHECKING:
    from jiuwen_memory.config.config_source import ConfigSource

logger = get_logger(__name__)


class OpenAILLM(LLM):
    """OpenAI 兼容 Chat Completions API 实现（支持 ConfigSource 晚绑定）。

    参数说明：
        model_name: 模型名回落默认，如 ``"gpt-4o"``、``"claude-sonnet-4-6"``
        base_url: API 地址回落默认；``None`` 时用官方地址；
                  自部署后端填 ``http://localhost:8000/v1`` 等
        api_key: API KEY 回落默认；自部署后端可填任意占位值
        default_temperature: 默认生成温度（0.0 = 确定性输出）
        default_max_tokens: 默认最大生成 token 数
        timeout: 单次出站调用等待上限（秒）
        max_retries: SDK 单次调用内的自动重试次数
        ssl_verify / ssl_ca_cert: 出站 TLS 校验
        config_source: 可选；每次调用 ``fetch("llm.model|api_key|base_url")``
        config_namespace: ConfigSource key 命名空间；直接构造时默认 ``llm``，装配器按实例名推导
    """

    def __init__(
        self,
        model_name: str = "gpt-4o",
        base_url: str | None = None,
        api_key: str = "",
        default_temperature: float = 0.0,
        default_max_tokens: int = 4096,
        timeout: float = DEFAULT_OUTBOUND_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_OUTBOUND_MAX_RETRIES,
        ssl_verify: bool = False,
        ssl_ca_cert: str | None = None,
        config_source: ConfigSource | None = None,
        config_namespace: str = "llm",
        context_window: int | None = None,
    ) -> None:
        if context_window is not None and (type(context_window) is not int or context_window <= 0):
            raise ValueError("llm_context_window must be a positive integer")
        self.context_window = context_window
        self._fallback_model = model_name
        self._default_temperature = default_temperature
        self._default_max_tokens = default_max_tokens
        self._fallback_api_key = api_key
        self._fallback_base_url = base_url or None  # 空串视作未配置 → 用官方端点
        self._timeout = timeout
        self._max_retries = max_retries
        # ssl_verify 只决定是否接管信任锚：关闭时完全不干预（http 明文直连、https
        # 仍走 SDK 默认的公共 CA 校验）；开启时按 ssl_ca_cert 覆盖，缺省回落系统 CA。
        self._ssl_verify = ssl_verify
        self._ssl_ca_cert = (ssl_ca_cert or "").strip() or None
        self._config_source = config_source
        self._config_namespace = config_namespace
        self._client_lock = RLock()
        self._client = None  # 惰性创建（见 client 属性）
        self._client_fingerprint: tuple[str, str | None, bool, str | None] | None = None

    @property
    def output_token_limit(self) -> int:
        return self._default_max_tokens

    @property
    def client(self) -> openai.OpenAI:
        """
        惰性创建 OpenAI 客户端：装配期不连、不校验凭证——缺 key 也能装配成功，
        只有真正 chat/health 时才要求凭证（与存储后端惰性连接的约定一致）。
        凭证经 ConfigSource 晚绑定；变化时重建客户端。
        """
        with self._client_lock:
            ep = self._endpoint()
            fingerprint = (ep.api_key, ep.base_url, self._ssl_verify, self._ssl_ca_cert)
            if self._client is None or self._client_fingerprint != fingerprint:
                client_kwargs: dict = {
                    "api_key": ep.api_key,
                    "timeout": openai.Timeout(
                        timeout=self._timeout,
                        connect=OUTBOUND_CONNECT_TIMEOUT_SECONDS
                    ),
                    "max_retries": self._max_retries,
                }
                if ep.base_url:
                    client_kwargs["base_url"] = ep.base_url
                if self._ssl_verify:
                    # 使用 SDK 提供的默认客户端，在注入信任锚的同时保留其
                    # 连接池和重定向等默认参数；等待策略由客户端参数显式管理。
                    client_kwargs["http_client"] = openai.DefaultHttpxClient(
                        verify=outbound_verify(self._ssl_ca_cert)
                    )
                self._client = openai.OpenAI(**client_kwargs)
                self._client_fingerprint = fingerprint
            return self._client

    def close(self):
        """Release this immutable client's connections after its final in-flight call."""
        if self._client is not None:
            self._client.close()
            self._client = None

    def plugin_type(self) -> PluginType:
        """返回插件类型 ``LLM``。"""
        return PluginType.LLM

    def health(self) -> None:
        """探活：调用一次极短 chat 测试 API 可达。"""
        try:
            model = self._endpoint().model
            create_kwargs: dict[str, object] = {
                "model": model,
                "messages": [{"role": "user", "content": "health check"}],
                "max_tokens": 1,
            }
            create_kwargs.update(self._provider_request_options())
            self.client.chat.completions.create(**create_kwargs)
        except Exception as exc:
            raise HealthCheckError(f"LLM health check failed: {exc}") from exc

    def chat(self, messages: list[ChatMessage], **options: object) -> str:
        """执行一次对话补全，返回助手回复文本。

        ``options`` 携带生成参数（temperature、max_tokens 等），
        未指定时使用构造参数中的默认值。后端忽略不认识的键。
        每次调用重新解析 ConfigSource 上的 model；client 随凭证指纹重建。
        """
        # 转换 ChatMessage → OpenAI dict 格式
        oa_messages = [{"role": m.role, "content": m.content} for m in messages]

        # 合合默认参数 + 调用方 override
        temperature = options.get("temperature", self._default_temperature)
        max_tokens = options.get("max_tokens", self._default_max_tokens)
        model = self._endpoint().model
        logger.info(
            "OpenAILLM chat started: model=%s timeout=%.3fs max_retries=%d",
            model,
            self._timeout,
            self._max_retries,
        )

        create_kwargs: dict[str, object] = {
            "model": model,
            "messages": oa_messages,
            "temperature": float(temperature),
            "max_tokens": int(max_tokens),
        }

        # 透传其他 options（如 top_p、stop、response_format 等）。
        self._merge_request_options(create_kwargs, options)

        started_at = time.monotonic()
        try:
            response_limit = options.get("max_response_bytes")
            if response_limit is None:
                response = self.client.chat.completions.create(**create_kwargs)
            else:
                from jiuwen_memory.common.errors import ValidationError
                from jiuwen_memory.common.ingest_cancellation import check_ingest_cancelled
                if type(response_limit) is not int or response_limit <= 0:
                    raise ValidationError("invalid model response budget")
                with self.client.chat.completions.with_streaming_response.create(
                    **create_kwargs
                ) as incoming:
                    body = bytearray()
                    for chunk in incoming.iter_bytes(chunk_size=65536):
                        check_ingest_cancelled()
                        if len(body) + len(chunk) > response_limit:
                            raise ValidationError("model response exceeds byte budget")
                        body.extend(chunk)
                    response = openai.types.chat.ChatCompletion.model_validate_json(bytes(body))
        except openai.APITimeoutError as exc:
            logger.error(
                "OpenAILLM chat timed out: model=%s elapsed=%.3fs timeout=%.3fs "
                "max_retries=%d",
                model,
                time.monotonic() - started_at,
                self._timeout,
                self._max_retries,
            )
            # 超时契约（common/llm/base.py）：适配器统一转换为 LLMTimeoutError，
            # 构建层据此做"超时不重试"，不感知 SDK 异常。
            raise LLMTimeoutError(
                f"OpenAILLM chat timed out: model={model} timeout={self._timeout}s"
            ) from exc
        except openai.APIConnectionError as exc:
            logger.error("OpenAILLM: model service connection failed")
            raise LLMServiceError() from exc
        except openai.APIStatusError as exc:
            logger.error("OpenAILLM: upstream HTTP %s", exc.status_code)
            raise LLMServiceError(exc.status_code) from exc
        except openai.APIError as exc:
            logger.error("OpenAILLM: invalid model service response")
            raise LLMServiceError(response_error=True) from exc

        if not response.choices:
            raise LLMServiceError(empty_response=True)

        content = response.choices[0].message.content
        finish_reason = getattr(response.choices[0], "finish_reason", None)
        if finish_reason not in ("stop", "length", "tool_calls", "content_filter", None):
            finish_reason = "other"
        usage = getattr(response, "usage", None)
        completion_tokens = getattr(usage, "completion_tokens", None)
        counters = chat_usage.get()
        if counters is not None:
            prompt_tokens = getattr(usage, "prompt_tokens", None)
            counters.input_tokens = prompt_tokens if type(prompt_tokens) is int else None
            counters.output_tokens = completion_tokens if type(completion_tokens) is int else None
            counters.finish_reason = finish_reason
        reasoning_tokens = getattr(
            getattr(usage, "completion_tokens_details", None), "reasoning_tokens", None
        )
        logger.debug(
            "OpenAILLM chat completed: model=%s elapsed=%.3fs finish_reason=%s "
            "max_tokens=%d completion_tokens=%s reasoning_tokens=%s content_chars=%d",
            model, time.monotonic() - started_at, finish_reason, int(max_tokens),
            completion_tokens if type(completion_tokens) is int else None,
            reasoning_tokens if type(reasoning_tokens) is int else None,
            len(content or ""),
        )
        if content is None or not content.strip():
            raise LLMServiceError(empty_response=True, empty_content=True)
        return content

    def _endpoint(self):
        """解析当前应生效的 model / api_key / base_url（ConfigSource 优先）。"""
        from jiuwen_memory.config.binding import resolve_endpoint

        return resolve_endpoint(
            self._config_source,
            namespace=self._config_namespace,
            fallback_model=self._fallback_model,
            fallback_api_key=self._fallback_api_key,
            fallback_base_url=self._fallback_base_url,
        )

    def _provider_request_options(self) -> dict[str, object]:
        """返回 Provider Adapter 的默认请求选项。

        通用 OpenAI 实现不注入任何厂商字段；兼容协议上的厂商差异由子类覆盖。
        """
        return {}

    def _merge_request_options(
        self,
        create_kwargs: dict[str, object],
        options: Mapping[str, object],
    ) -> None:
        """先合并 Provider 默认值，再让显式调用参数覆盖。"""
        create_kwargs.update(self._provider_request_options())
        for key, value in options.items():
            if key in ("temperature", "max_tokens", "max_response_bytes") or value is None:
                continue
            if (
                key == "extra_body"
                and isinstance(create_kwargs.get(key), Mapping)
                and isinstance(value, Mapping)
            ):
                create_kwargs[key] = {**create_kwargs[key], **value}
            else:
                create_kwargs[key] = value


# -- 注册到 LlmProducer（实现自注册，新增无需改 producer/make_plugins） ------ #


@LlmProducer.register("openai", config_inspectors={
    "portal_model_fields": lambda _: True, "host_managed_model": lambda _: True,
})
def _build(config):
    """从装配 ComponentConfig 构造；注入内核共享的 default ConfigSource（若已装配）。"""
    from jiuwen_memory.config.config_source import ConfigSourceProducer
    from jiuwen_memory.config.keys import NS_LLM, resolve_instance_namespace

    source = ConfigSourceProducer.get_cached("default")
    if config.name and callable(getattr(source, "build_model", None)):
        return source.build_model(config.name)
    base_url = config.get("llm_base_url", "")
    ssl = read_outbound_ssl(config, "llm")
    call_policy = read_outbound_call_policy(config, "llm")
    if ssl.verify:
        require_https(base_url, component="openai LLM", param="llm")
        require_ca_file(ssl.ca_cert, component="openai LLM", param="llm")
    config_namespace = resolve_instance_namespace(
        NS_LLM, config.name, config.params
    )
    frozen = source.for_model() if callable(getattr(source, "for_model", None)) else source
    return OpenAILLM(
        model_name=config.get("llm_model") or "gpt-4o",
        base_url=base_url,
        api_key=config.get("llm_api_key") or "",
        default_temperature=config.get("llm_temperature", 0.0),
        default_max_tokens=config.get("llm_max_tokens", 4096),
        context_window=config.get("llm_context_window"),
        timeout=call_policy.timeout,
        max_retries=call_policy.max_retries,
        ssl_verify=ssl.verify,
        ssl_ca_cert=ssl.ca_cert,
        config_source=frozen,
        config_namespace=config_namespace,
    )

# F17 D9: data-destination declaration (registered when this module loads).
declare('llm', "openai", remote=True, sends={"query"},
        endpoint_param="llm_base_url", note="chat completions receive prompts and text")
