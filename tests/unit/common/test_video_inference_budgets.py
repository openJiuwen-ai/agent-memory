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
def test_chapter_model_can_recover_on_last_attempt():
    success = json.dumps({
        "segmentation_confidence": "high",
        "chapters": [{"start_time": "00:00:00", "title": "Arrival", "summary": "Arrival."}],
    })
    replies = [LLMServiceError(429)] * (pipeline.JSON_API_MAX_ATTEMPTS - 1) + [success]
    chat = MagicMock(side_effect=replies)
    result = pipeline._segment_chapters(
        [{"text": "example"}], 2, llm_port=SimpleNamespace(chat=chat),
    )
    assert result["segmentation_confidence"] == "high"
    assert result["chapters"][0]["title"] == "Arrival"
    assert chat.call_count == pipeline.JSON_API_MAX_ATTEMPTS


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


def _boundary_request(candidate=390.0):
    def clip(start, summary):
        return SimpleNamespace(
            id=str(start), time_range=(start, start + 30), visual_summary=summary,
            detailed_caption=f"private caption {start}", asr=f"speech at {start}",
        )

    return pipeline.EventLinkRequest(
        pre_event={"event_identity": "history", "event_summary": "museum"},
        anchor=clip(390, "street"), pending=clip(420, ""),
        segmentation_confidence="high", chapters=[{"title": "private chapter"}],
        candidate_source="ET", candidate_time_s=candidate,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "failure", ["length", "empty_length", "empty", "service", "json", "schema"],
)
def test_boundary_retries_preserve_evidence_by_failure_type(failure, caplog):
    from jiuwen_memory.common.llm.base import ChatUsage, chat_usage

    attempts = []
    outer = ChatUsage(finish_reason="stop")
    split = {"t": "00:06:30", "reason": "scene_break"}

    def chat(messages, **options):
        attempts.append((messages[0].content, options["max_tokens"]))
        usage = chat_usage.get()
        assert usage is not outer and usage.finish_reason is None
        if len(attempts) == 1:
            if failure in ("length", "empty_length"):
                usage.finish_reason = "length"
            if failure in ("empty", "empty_length"):
                raise LLMServiceError(empty_response=True, empty_content=True)
            if failure == "service":
                raise TimeoutError("private transport details")
            if failure == "schema":
                return '{"is_same_event":"false"}'
            return '{"private response":'
        return json.dumps({"is_same_event": False, "split_point": [split]})

    token = chat_usage.set(outer)
    try:
        result = pipeline._judge_event_with_et(
            _boundary_request(), llm_port=SimpleNamespace(chat=chat),
        )
        assert chat_usage.get() is outer and outer.finish_reason == "stop"
    finally:
        chat_usage.reset(token)
    assert result == (False, [split])
    assert [budget for _, budget in attempts] == [4096, 8192]
    first, second = [prompt for prompt, _ in attempts]
    assert "private caption 390" in first and "private chapter" in first
    for prompt in [first, second]:
        assert '"candidate_t":"00:06:30"' in prompt and "[390,420]" in prompt
        assert "speech at 390" in prompt and "speech at 420" in prompt
        assert "street" in prompt and "private caption 420" in prompt
        assert "museum" in prompt
    if failure in ("length", "empty_length"):
        assert "private caption 390" not in second and "private chapter" not in second
        assert len(second) < len(first)
    elif failure in ("json", "schema"):
        assert second.startswith(first) and "Return valid JSON" in second
    else:
        assert first == second
    assert "private" not in caplog.text
    cause = "length" if failure == "empty_length" else failure
    assert f"cause={cause}" in caplog.text


@pytest.mark.unit
def test_boundary_default_prompt_and_valid_reply_with_length_finish():
    from jiuwen_memory.common.llm.base import chat_usage

    request = _boundary_request(None)
    chat = MagicMock(return_value='{"is_same_event":true,"split_point":[]}')
    assert pipeline._judge_event_with_et(request, llm_port=SimpleNamespace(chat=chat)) == (True, [])
    assert chat.call_args.args[0][0].content == pipeline._build_event_link_prompt(request)

    def valid(messages, **options):
        chat_usage.get().finish_reason = "length"
        return '{"is_same_event":true,"split_point":[]}'

    valid_chat = MagicMock(side_effect=valid)
    assert pipeline._judge_event_with_et(
        _boundary_request(), llm_port=SimpleNamespace(chat=valid_chat),
    ) == (True, [])
    assert valid_chat.call_count == 1


@pytest.mark.unit
def test_boundary_exhaustion_and_cancellation_restore_usage():
    from jiuwen_memory.common.ingest_cancellation import IngestCancelled
    from jiuwen_memory.common.llm.base import chat_usage

    outer = chat_usage.get()
    budgets = []

    def truncated(messages, **options):
        budgets.append(options["max_tokens"])
        chat_usage.get().finish_reason = "length"
        return ""

    assert pipeline._judge_event_with_et(
        _boundary_request(), llm_port=SimpleNamespace(chat=truncated),
    ) == (False, [])
    assert budgets == [4096, 8192, 16384]
    assert chat_usage.get() is outer
    cancelled = MagicMock(side_effect=IngestCancelled("aborted"))
    with pytest.raises(IngestCancelled):
        pipeline._judge_event_with_et(_boundary_request(), llm_port=SimpleNamespace(chat=cancelled))
    assert cancelled.call_count == 1
    assert chat_usage.get() is outer
