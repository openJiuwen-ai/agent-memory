# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""LLM — 大模型调用能力（vLLM 部署 / OpenAI 兼容 chat 后端）。

**共用说明**：通用生成端口。构建层用于信息提取/摘要/抽象升华；检索层
用于 query 改写/答案合成；自演进用于冲突消解。任务相关的 prompt 由
调用方负责——本接口保持通用，才可被各层复用。
"""

from __future__ import annotations

from abc import abstractmethod
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..base import Plugin
from ..factory.factory import Factory
from ..type_def import ChatMessage

if TYPE_CHECKING:
    from jiuwen_memory.config.context import ComponentConfig


def uses_chat_token_default(config: ComponentConfig) -> bool:
    """A host-wide chat default never overrides an explicit per-model output limit."""
    return (
        config.ctx.globals.get("llm_max_tokens_as_default") is True
        and "llm_max_tokens" not in config.params
    )


@dataclass
class ChatUsage:
    """Optional, request-local counters. Never retain prompt or response content."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    finish_reason: str | None = None


chat_usage: ContextVar[ChatUsage | None] = ContextVar("chat_usage", default=None)


class LlmProducer(Factory):
    """LLM 的注册式工厂（与契约同处接口层，消费方只依赖接口即可取实例）。

    ``name`` 即实现名。各实现在 ``llm_impl`` 下以 ``@LlmProducer.register("<名>")`` 自注册——
    注册发生在 import 实现模块时，由 :func:`common.bootstrap.register_plugins` 统一触发。
    """

    TOP_NAME = "llm"


class LLM(Plugin):
    """可选的 max_output_tokens 表示端点已知的输出硬上限，未知时保留 None。"""

    max_output_tokens: int | None = None

    @abstractmethod
    def chat(self, messages: list[ChatMessage], **options: object) -> str:
        """执行一次对话补全，返回助手回复文本。

        ``options`` 携带生成参数（``temperature``、``max_tokens`` 等），
        后端忽略不认识的键。

        超时契约：实现必须把自家 SDK 的超时异常转换为
        common.errors.LLMTimeoutError（或内建 TimeoutError 子类）后抛出——
        调用方据此统一做"超时不重试"，不感知具体 SDK 异常。
        服务错误契约：连接、HTTP 状态及 SDK 响应校验异常转换为
        common.errors.LLMServiceError，原异常保留为 __cause__，不向调用方暴露正文。
        retryable 由领域异常统一分类，消费方不得重新按具体 SDK 异常判定。
        空 choices 或空白正文标记 empty_response，构建层在总预算内仅重试一次，
        耗尽后置 retryable=False；有效文本 "[]" 不属于空响应。
        有 choice 的空正文另标记 empty_content，允许经验抽取保留空结果语义。
        """

    def generate(self, prompt: str, **options: object) -> str:
        """单 prompt 便捷方法；默认包装为一轮 user 消息调用 :meth:`chat`。"""
        return self.chat([ChatMessage(role="user", content=prompt)], **options)
