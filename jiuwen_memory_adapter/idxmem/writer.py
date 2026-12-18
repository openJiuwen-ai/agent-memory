# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded retries for malformed descriptions, with usage summed across attempts."""

from collections.abc import Sequence

from idxmem import LanguageModel, ModelResponse, TokenUsage
from idxmem.index import AGGREGATE, EXTRACT, parse_description


class ValidatedWriter:
    """Keep successful outputs unchanged. Never publish a fabricated fallback summary."""

    def __init__(self, model: LanguageModel, *, retry_tokens: int = 4096) -> None:
        if not isinstance(retry_tokens, int) or isinstance(retry_tokens, bool) or retry_tokens < 1:
            raise ValueError("retry_tokens must be positive")
        self.model = model
        self.retry_tokens = retry_tokens
        self.identity = f"{model.identity}:validated-v1:{retry_tokens}"

    def complete(
        self, messages: Sequence[dict[str, str]], *, max_tokens: int, json_mode: bool = False,
    ) -> ModelResponse:
        first = self.model.complete(messages, max_tokens=max_tokens, json_mode=json_mode)
        if not json_mode or not messages or messages[0]["content"] not in (EXTRACT, AGGREGATE):
            return first
        try:
            parse_description(first.text)
            return first
        except (ValueError, TypeError, KeyError):
            pass
        prompt = dict(messages[0])
        prompt["content"] += (
            "\nUse concise JSON. Only include events with valid YYYY-MM-DD calendar dates. "
            "Omit uncertain events. Do not repeat entries. Close all arrays and the object."
        )
        retry = self.model.complete(
            [prompt, *messages[1:]], max_tokens=max(max_tokens, self.retry_tokens), json_mode=True,
        )
        # The runtime records the combined usage before parsing the final response.
        a, b = first.usage, retry.usage
        usage = None
        if a and b:
            usage = TokenUsage(a.input_tokens + b.input_tokens, a.output_tokens + b.output_tokens,
                               a.cached_input_tokens + b.cached_input_tokens)
        return ModelResponse(retry.text, usage)
