# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""构建层 LLM 调用的统一重试入口。

超时是确定性失败（prompt 过大或后端饱和），原样重试只会把等待时间叠加成
N×timeout（BUG2026092802777：实测 3×300s=900s 无响应）——因此对 LLM 契约的
统一超时类型 LLMTimeoutError（由各适配器转换，见 common/llm/base.py 的 chat
契约）与内建 TimeoutError 直接抛出，不重试。确定性拒绝不重发原请求。
普通记忆整理遇到明确的输出超限时，可在原尝试预算内降低额度后再请求一次。
空响应在总尝试预算内共用一次重试机会。抽取和对话分类可用剩余预算立即纠错一次。
其余可重试异常按指数退避重试至 max_attempts。
各算子的 ``_call_llm_with_retry``
一律委托本入口，不再各自复制重试循环，也不感知具体 SDK 异常。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import Lock
from typing import Any, Generic, TypeVar

from jiuwen_memory.common.errors import LLMServiceError, LLMTimeoutError, ValidationError
from jiuwen_memory.common.llm.base import ChatUsage, chat_usage
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.trace.runtime import current_job_id
from jiuwen_memory.common.type_def import ChatMessage
from jiuwen_memory.construction.extractor import (
    InvalidExtractionCandidateError,
    InvalidExtractionJSONError,
)
from jiuwen_memory.construction.message_role import InvalidDialogueAction

_T = TypeVar("_T")


def is_timeout_error(exc: BaseException) -> bool:
    """契约判定：LLMTimeoutError（适配器转换后）或内建 TimeoutError 子类。

    ConnectTimeout 等连接建立超时应由适配器自行取舍（可能是瞬时抖动，
    保留重试语义），不在此兜底。
    """
    return isinstance(exc, LLMTimeoutError) or isinstance(exc, TimeoutError)


@dataclass(frozen=True)
class ReplyCheck(Generic[_T]):
    """Optional text validation and diagnostics within the original retry budget."""

    parse: Callable[[str], _T]
    target: str
    memory_count: int
    batch: str = ""


def _reduce_output_budget(exc: LLMServiceError, options: dict[str, Any]) -> bool:
    if not exc.output_limit_exceeded:
        return False
    current = options.get("max_tokens")
    reduced = exc.max_output_tokens if exc.max_output_tokens is not None else 8192
    if type(current) is not int or type(reduced) is not int or not 0 < reduced < current:
        return False
    options["max_tokens"] = reduced
    return True


def call_llm_with_retry(
    chat: Callable[..., Any],
    messages: list,
    *,
    max_attempts: int,
    backoff_ms: int,
    logger: logging.Logger,
    label: str,
    reply_check: ReplyCheck[_T] | None = None,
    allow_output_fallback: bool = False,
    parse_items: Callable[[str], _T] | None = None,
    correction: str = "",
    **options: Any,
) -> _T:
    """模型调用和解析共享尝试预算。仅显式启用时才允许超限后降低请求额度。"""
    if reply_check is not None and parse_items is not None:
        raise ValueError("reply_check and parse_items are mutually exclusive")
    empty_response_retries = 0
    batch = reply_check.batch if reply_check else ""
    record = _record_call.get() if reply_check else None
    for attempt in range(max_attempts):
        last_attempt = attempt == max_attempts - 1
        if record:
            batch = record(batch, attempt)
        try:
            if reply_check:
                with _attempt(logger, label, reply_check, batch, messages, attempt) as usage:
                    reply = chat(messages, **options)
                    if not reply or not reply.strip():
                        raise LLMServiceError(empty_response=True, empty_content=True)
                    if usage.finish_reason == "content_filter":
                        raise LLMServiceError(response_error=True)
                    if usage.finish_reason == "length":
                        raise ValidationError("Incomplete model response")
                    return reply_check.parse(reply)
            reply = chat(messages, **options)
        except Exception as exc:
            if is_timeout_error(exc):
                raise
            if isinstance(exc, LLMServiceError) and not exc.retryable:
                if not allow_output_fallback or attempt or not _reduce_output_budget(exc, options):
                    raise exc
            if isinstance(exc, LLMServiceError) and exc.empty_response:
                if last_attempt or empty_response_retries >= 1:
                    exc.exhaust_empty_response_retries()
                    raise exc
                empty_response_retries += 1
            if last_attempt:
                raise
            wait = backoff_ms * (2**attempt) / 1000.0
            logger.warning(
                "%s: LLM call failed (attempt %d), retrying in %.1fs",
                label,
                attempt + 1,
                wait,
            )
            time.sleep(wait)
            continue

        # 解析错误不走服务退避。纠错沿用原预算，只改系统指令，不回传错误或模型原文。
        if parse_items is None:
            return reply
        try:
            return parse_items(reply)
        except (
            InvalidExtractionJSONError, InvalidExtractionCandidateError, InvalidDialogueAction,
        ) as exc:
            if not correction or last_attempt:
                raise
            logger.warning(
                "%s: invalid response (%s), requesting correction", label, type(exc).__name__,
            )
            if messages and messages[0].role == "system":
                correction = messages[0].content + "\n" + correction
                messages = messages[1:]
            messages = [ChatMessage(role="system", content=correction), *messages]
            correction = ""
    raise RuntimeError(f"{label}: LLM call did not execute")


_record_call: ContextVar[Callable[[str, int], str] | None] = ContextVar("record_call", default=None)


@contextmanager
def track_llm_calls(name: str, check_cancelled: Callable[[], None]) -> Iterator[None]:
    started = time.monotonic()
    calls = retries = unnumbered = 0
    lock = Lock()

    def record(batch: str, attempt: int) -> str:
        nonlocal calls, retries, unnumbered
        check_cancelled()
        with lock:
            calls += 1
            retries += int(attempt > 0)
            if not batch:
                unnumbered += 1
            return batch or str(unnumbered)

    token = _record_call.set(record)
    success = False
    try:
        yield
        success = True
    finally:
        _record_call.reset(token)
        get_logger(__name__).info(
            "job_id=%s phase=%s duration_ms=%d calls=%d retries=%d success=%s",
            current_job_id.get(), name, (time.monotonic() - started) * 1000,
            calls, retries, success,
        )


@contextmanager
def _attempt(
    logger: logging.Logger, label: str, check: ReplyCheck, batch: str,
    messages: list, attempt: int,
) -> Iterator[ChatUsage]:
    usage = ChatUsage()
    token = chat_usage.set(usage)
    started = time.monotonic()
    error = "-"
    try:
        yield usage
    except Exception as exc:
        error = type(exc).__name__
        if isinstance(exc, LLMServiceError):
            if exc.empty_response:
                error = "empty_content" if exc.empty_content else "empty_choices"
            elif exc.upstream_status:
                error = f"http_{exc.upstream_status}"
        raise
    finally:
        chat_usage.reset(token)
        logger.info(
            "job_id=%s stage=%s target=%s batch=%s memory_count=%d "
            "input_tokens=%s output_tokens=%s input_chars=%d "
            "duration_ms=%d finish_reason=%s retry_count=%d error_type=%s",
            current_job_id.get(), label, check.target, batch or "1", check.memory_count,
            usage.input_tokens, usage.output_tokens, sum(len(m.content) for m in messages),
            (time.monotonic() - started) * 1000, usage.finish_reason, attempt, error,
        )
