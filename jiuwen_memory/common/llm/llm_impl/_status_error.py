# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Translate provider errors without retaining the response body in public fields."""

import re

from jiuwen_memory.common.errors import LLMServiceError

_OUTPUT_PARAM = re.compile(r"\bmax_(?:completion_|output_)?tokens\b", re.ASCII)
_UPPER_BOUND = re.compile(
    r"(?:at most|cannot exceed|must not exceed|less than or equal to|<=|不能超过|上限为|"
    r"maximum(?: allowed)?(?: (?:value|limit))?(?: is| of)?|"
    r"between \d+ and|[\[(]\s*\d+\s*,|:\s*\d+\s*>)\s*[:=]?\s*(\d{1,9})(?!\d|[.,]\d)"
)
_TOO_LARGE = re.compile(
    r"too (?:large|high)|above (?:the )?maximum|exceeds? (?:the )?(?:limit|maximum)|过大|超过上限"
)


def _is_output_parameter(error: dict, message: str) -> bool:
    param = error.get("param")
    if param is not None:
        return isinstance(param, str) and bool(_OUTPUT_PARAM.fullmatch(param))
    if error.get("code") == "max_tokens_too_large":
        return True
    return bool(_OUTPUT_PARAM.search(message))


def model_status_error(status: int, body: object) -> LLMServiceError:
    """Only identify explicit output parameter rejections, never context overflow."""
    if status not in (400, 422) or not isinstance(body, dict):
        return LLMServiceError(status)
    error = body.get("error", body)
    if not isinstance(error, dict):
        return LLMServiceError(status)
    raw = error.get("message")
    message = raw[:1024].lower() if isinstance(raw, str) else ""
    if not _is_output_parameter(error, message):
        return LLMServiceError(status)
    if error.get("code") == "context_length_exceeded" or any(
        term in message for term in ("context", "input", "prompt", "上下文", "输入")
    ):
        return LLMServiceError(status)

    cap = error.get("max_output_tokens")
    if type(cap) is not int or cap <= 0:
        match = _UPPER_BOUND.search(message)
        cap = int(match[1]) if match else None
    above_max = error.get("code") in ("integer_above_max_value", "max_tokens_too_large")
    exceeded = bool(cap or _TOO_LARGE.search(message) or above_max)
    return LLMServiceError(status, output_limit_exceeded=exceeded, max_output_tokens=cap)
