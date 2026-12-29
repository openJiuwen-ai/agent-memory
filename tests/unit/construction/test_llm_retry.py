# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""构建层 LLM 统一重试入口单测：超时是确定性失败，不重试（BUG2026092802777）。

3x300s=900s 无响应的根因之一就是超时叠加重试；重试分叉只认 LLM 契约的
LLMTimeoutError（由各适配器转换）、内建 TimeoutError 与 LLMServiceError.retryable，
不感知具体 SDK。
"""

import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Lock, get_ident
from unittest.mock import Mock

import pytest

from jiuwen_memory.common.errors import LLMServiceError, LLMTimeoutError
from jiuwen_memory.common.llm.base import chat_usage
from jiuwen_memory.common.trace.runtime import current_job_id
from jiuwen_memory.common.type_def import ChatMessage
from jiuwen_memory.construction.dreaming import parallel
from jiuwen_memory.construction.extractor import InvalidExtractionJSONError
from jiuwen_memory.construction.llm_retry import (
    ReplyCheck,
    call_llm_with_retry,
    is_timeout_error,
    track_llm_calls,
)

pytestmark = pytest.mark.unit


class _ScriptedChat:
    """按脚本抛异常/返回值的 chat 桩，记录调用次数（超出脚本重复最后一项）。"""

    def __init__(self, outcomes: list) -> None:
        self._outcomes = list(outcomes)
        self.calls = 0

    def __call__(self, messages, **options):
        outcome = self._outcomes[min(self.calls, len(self._outcomes) - 1)]
        self.calls += 1
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _logger() -> logging.Logger:
    return logging.getLogger("test_llm_retry")


def test_llm_timeout_error_not_retried() -> None:
    """契约超时（适配器转换后的 LLMTimeoutError）只调 1 次，原样抛出。"""
    chat = _ScriptedChat([LLMTimeoutError("contract timeout")])
    with pytest.raises(LLMTimeoutError):
        call_llm_with_retry(chat, [], max_attempts=3, backoff_ms=0,
                            logger=_logger(), label="T")
    assert chat.calls == 1


def test_builtin_timeout_not_retried() -> None:
    """内建 TimeoutError 兜底同样不重试。"""
    chat = _ScriptedChat([TimeoutError("builtin timeout")])
    with pytest.raises(TimeoutError):
        call_llm_with_retry(chat, [], max_attempts=3, backoff_ms=0,
                            logger=_logger(), label="T")
    assert chat.calls == 1


def test_timeout_subclass_not_retried() -> None:
    class PluginTimeout(TimeoutError):
        """模拟未转换的插件超时（内建 TimeoutError 子类兜底捕获）。"""

    chat = _ScriptedChat([PluginTimeout()])
    with pytest.raises(PluginTimeout):
        call_llm_with_retry(chat, [], max_attempts=3, backoff_ms=0,
                            logger=_logger(), label="T")
    assert chat.calls == 1


def test_non_timeout_retried_up_to_max_attempts() -> None:
    chat = _ScriptedChat([ValueError("transient")])
    with pytest.raises(ValueError):
        call_llm_with_retry(chat, [], max_attempts=3, backoff_ms=0,
                            logger=_logger(), label="T")
    assert chat.calls == 3


def test_recovers_after_transient_failure() -> None:
    chat = _ScriptedChat([ValueError("blip"), "ok"])
    assert call_llm_with_retry(chat, [], max_attempts=3, backoff_ms=0,
                               logger=_logger(), label="T") == "ok"
    assert chat.calls == 2


def test_correction_preserves_user_message_and_logs_only_failure_type(caplog):
    user = ChatMessage(role="user", content="private input")
    chat = Mock(side_effect=["private response", "[]"])
    parse = Mock(side_effect=[InvalidExtractionJSONError("private error"), []])
    assert call_llm_with_retry(
        chat, [user], max_attempts=2, backoff_ms=0, logger=_logger(), label="Extractor",
        parse_items=parse, correction="Return JSON.",
    ) == []
    first, second = chat.call_args_list
    assert first.args[0] == [user]
    assert second.args[0] == [ChatMessage(role="system", content="Return JSON."), user]
    assert caplog.messages == [
        "Extractor: invalid response (InvalidExtractionJSONError), requesting correction",
    ]


def test_reply_parsers_are_mutually_exclusive():
    chat = Mock()
    with pytest.raises(ValueError, match="reply_check.*parse_items"):
        call_llm_with_retry(
            chat, [], max_attempts=1, backoff_ms=0, logger=_logger(), label="T",
            reply_check=ReplyCheck(str.strip, "personal", 1), parse_items=str.strip,
        )
    chat.assert_not_called()


def test_options_forwarded_to_chat() -> None:
    seen: dict = {}

    def chat(messages, **options):
        seen.update(options)
        return "ok"

    call_llm_with_retry(chat, [], max_attempts=1, backoff_ms=0,
                        logger=_logger(), label="T",
                        temperature=0, max_tokens=4096, batch=4, target="model")
    assert seen == {"temperature": 0, "max_tokens": 4096, "batch": 4, "target": "model"}


def test_is_timeout_error_contract() -> None:
    assert is_timeout_error(LLMTimeoutError("x"))
    assert is_timeout_error(TimeoutError("x"))
    assert not is_timeout_error(ValueError("x"))


@pytest.mark.parametrize("status, attempts", [
    (400, 1), (401, 1), (403, 1), (404, 1), (422, 1),
    (408, 3), (409, 3), (429, 3), (503, 3), (None, 3),
])
def test_model_service_retry_policy(status, attempts):
    chat = _ScriptedChat([LLMServiceError(status)])
    with pytest.raises(LLMServiceError):
        call_llm_with_retry(chat, [], max_attempts=3, backoff_ms=0,
                            logger=_logger(), label="T")
    assert chat.calls == attempts


@pytest.mark.parametrize("enabled,requested,expected", [
    (False, 16384, [16384]), (True, 4096, [4096]), (True, 16384, [16384, 8192]),
])
def test_output_fallback_never_increases_budget_or_retries_twice(enabled, requested, expected):
    chat = Mock(side_effect=LLMServiceError(400, output_limit_exceeded=True))
    with pytest.raises(LLMServiceError):
        call_llm_with_retry(
            chat, [], max_attempts=3, backoff_ms=0, logger=_logger(), label="test",
            max_tokens=requested, allow_output_fallback=enabled,
        )
    assert [call.kwargs["max_tokens"] for call in chat.call_args_list] == expected


def test_invalid_model_response_is_not_retried():
    chat = _ScriptedChat([LLMServiceError(response_error=True)])
    with pytest.raises(LLMServiceError):
        call_llm_with_retry(chat, [], max_attempts=3, backoff_ms=0,
                            logger=_logger(), label="T")
    assert chat.calls == 1


@pytest.mark.parametrize("kinds, max_attempts, expected_calls", [
    (["empty"], 3, 2),
    (["empty"], 1, 1),
    (["empty", "network", "empty"], 5, 3),
    (["network", "network", "empty"], 3, 3),
])
def test_empty_response_budget_is_shared_and_capped(kinds, max_attempts, expected_calls):
    outcomes = [LLMServiceError(empty_response=kind == "empty") for kind in kinds]
    cause = RuntimeError("private response details")
    outcomes[-1].__cause__ = cause
    chat = _ScriptedChat(outcomes)
    with pytest.raises(LLMServiceError) as caught:
        call_llm_with_retry(chat, [], max_attempts=max_attempts, backoff_ms=0,
                            logger=_logger(), label="T")
    assert chat.calls == expected_calls
    assert caught.value is outcomes[-1] and caught.value.__cause__ is cause
    assert not caught.value.retryable
    assert "automatic retries have ended" in str(caught.value)
    assert "private" not in str(caught.value)


@pytest.mark.parametrize("kinds", [["empty"], ["network", "empty"], ["empty", "network"]])
def test_mixed_transient_errors_can_recover_with_original_backoff(monkeypatch, kinds):
    waits = []
    monkeypatch.setattr("jiuwen_memory.construction.llm_retry.time.sleep", waits.append)
    chat = _ScriptedChat([
        *(LLMServiceError(empty_response=kind == "empty") for kind in kinds), "ok",
    ])
    assert call_llm_with_retry(chat, [], max_attempts=3, backoff_ms=1000,
                               logger=_logger(), label="T") == "ok"
    assert chat.calls == len(kinds) + 1
    assert waits == [1, 2][:len(kinds)]


def test_first_parent_keeps_a_worker_available_for_the_next_parent(monkeypatch):
    # Force both children to start before the caller submits the second parent.
    caller = get_ident()
    ready = Event()
    started = set()
    lock = Lock()
    gate = Barrier(3, timeout=5)
    submit = ThreadPoolExecutor.submit

    def stagger(pool, *args, **kwargs):
        future = submit(pool, *args, **kwargs)
        if get_ident() == caller:
            assert ready.wait(5)
        return future

    def child(index):
        with lock:
            started.add(index)
            if len(started) == 2:
                ready.set()
        gate.wait()
        return index

    monkeypatch.setattr(ThreadPoolExecutor, "submit", stagger)
    assert parallel(lambda batch: parallel(child, batch), [[1, 2], [3]]) == [[1, 2], [3]]


@pytest.mark.parametrize("sizes", [[2, 1], [2, 2, 2], [3, 0, 0]])
def test_nested_calls_share_limit_and_propagate_job_id(caplog, sizes):
    gate = Barrier(3, timeout=5)
    lock = Lock()
    threads = set()
    active = peak = 0

    def respond(_messages):
        nonlocal active, peak
        assert current_job_id.get() == "test-job"
        with lock:
            threads.add(get_ident())
            active += 1
            peak = max(peak, active)
        gate.wait()
        with lock:
            active -= 1
        usage = chat_usage.get()
        usage.input_tokens = 11
        usage.output_tokens = 7
        usage.finish_reason = "stop"
        return "secret-output"

    model = Mock()
    model.chat.side_effect = respond
    token = current_job_id.set("test-job")
    try:
        with caplog.at_level(logging.INFO), track_llm_calls("documents", lambda: None):
            parallel(lambda n: parallel(lambda _: _ask(model), list(range(n))), sizes)
    finally:
        current_job_id.reset(token)
    assert peak == len(threads) == 3
    assert f"calls={sum(sizes)} retries=0 success=True" in caplog.text
    assert "secret" not in caplog.text
    assert "input_tokens=11 output_tokens=7" in caplog.text
    assert "finish_reason=stop" in caplog.text
    assert "job_id=test-job stage=user_profile" in caplog.text


def _ask(model):
    return call_llm_with_retry(
        model.chat, [ChatMessage(role="user", content="secret-input")],
        label="user_profile", reply_check=ReplyCheck(str.strip, "personal", 2),
        max_attempts=2, backoff_ms=0, logger=logging.getLogger(__name__),
    )


@pytest.mark.parametrize(("error", "attempts"), [
    (LLMServiceError(503), 2), (LLMServiceError(401), 1),
    (LLMTimeoutError("timeout"), 1), (LLMServiceError(empty_response=True), 2),
])
def test_retry_budget(error, attempts):
    model = Mock()
    model.chat.side_effect = error
    with pytest.raises(type(error)):
        _ask(model)
    assert model.chat.call_count == attempts
