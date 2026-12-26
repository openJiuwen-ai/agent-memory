# White-box regression tests exercise internal recovery and failure paths.
# pylint: disable=protected-access
"""Bounded video inference retries and safe completion diagnostics."""

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from jiuwen_memory.common.errors import LLMServiceError
from jiuwen_memory.common.llm.llm_impl.openai_llm import OpenAILLM
from jiuwen_memory.common.media.video_errors import VideoFailure
from jiuwen_memory.common.normalizer.normalizer_impl import video_pipeline as pipeline
from jiuwen_memory.common.type_def import ChatMessage


@pytest.mark.unit
def test_chapter_model_failure_is_distinct_from_asr():
    chat = MagicMock(side_effect=LLMServiceError(429))
    with pytest.raises(VideoFailure, match="^video_main_limit$"):
        pipeline._segment_chapters([{"text": "example"}], 2, llm_port=SimpleNamespace(chat=chat))
    assert chat.call_count == pipeline.JSON_API_MAX_ATTEMPTS, "retain the existing retry budget"


@pytest.mark.unit
def test_vlm_increases_budget_for_incomplete_outputs(monkeypatch):
    monkeypatch.setattr(pipeline, "_video_data_url", lambda *args: "data:synthetic")
    expected = {
        "visual_summary": "A red screen",
        "detailed_caption": "The screen stays red.",
        "environment": "A plain background",
    }
    responses = iter(['{"visual_summary":', "[]", json.dumps(expected)])
    budgets = []

    def chat(messages, **options):
        budgets.append(options["max_tokens"])
        return next(responses)

    assert (
        pipeline._offline_vu(Path("fake.mp4"), "describe", SimpleNamespace(chat=chat)) == expected
    )
    assert budgets == [4096, 8192, 16384]


@pytest.mark.unit
def test_invalid_vlm_schema_has_bounded_failure(monkeypatch):
    monkeypatch.setattr(pipeline, "_video_data_url", lambda *args: "data:synthetic")
    chat = MagicMock(return_value='{"detailed_caption": ""}')
    with pytest.raises(RuntimeError, match="after retries"):
        pipeline._offline_vu(Path("fake.mp4"), "describe", SimpleNamespace(chat=chat))
    assert chat.call_count == 3


@pytest.mark.unit
def test_event_table_retries_truncated_json_with_more_tokens(monkeypatch):
    monkeypatch.setattr(pipeline, "_stm_to_event_payload", lambda stm: {})
    expected = {
        "event_identity": "Arrival",
        "event_summary": "A traveler arrives.",
        "entities": [],
        "open_questions": [],
        "delta": "CONTINUE",
    }
    replies = iter(['{"event_identity":', json.dumps(expected)])
    budgets = []

    def chat(messages, **options):
        budgets.append(options["max_tokens"])
        return next(replies)

    result = pipeline._update_event_table(
        None, SimpleNamespace(), llm_port=SimpleNamespace(chat=chat)
    )
    assert result["event_identity"] == "Arrival"
    assert budgets == [2048, 4096]


@pytest.mark.unit
def test_completion_diagnostics_report_truncation_without_content(caplog):
    llm = OpenAILLM(api_key="private-key")
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(finish_reason="length", message=SimpleNamespace(content="PRIVATE"))
        ],
        usage=SimpleNamespace(
            completion_tokens=512, completion_tokens_details=SimpleNamespace(reasoning_tokens=500)
        ),
    )
    llm.client.chat.completions.create = MagicMock(return_value=response)
    with caplog.at_level(logging.DEBUG):
        assert llm.chat([ChatMessage(role="user", content="PRIVATE_PROMPT")]) == "PRIVATE"
    assert "finish_reason=length" in caplog.text
    assert "reasoning_tokens=500" in caplog.text
    assert "PRIVATE" not in caplog.text and "private-key" not in caplog.text

    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert llm.chat([ChatMessage(role="user", content="PRIVATE_PROMPT")]) == "PRIVATE"
    assert "finish_reason=" not in caplog.text
    assert "reasoning_tokens=" not in caplog.text
    assert "PRIVATE" not in caplog.text and "private-key" not in caplog.text
    llm.close()
