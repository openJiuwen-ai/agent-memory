"""Event summaries must not persist malformed or truncated model responses."""

import json
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.ingest_cancellation import IngestCancelled
from jiuwen_memory.common.normalizer.normalizer_impl.video_pipeline import (
    _call_openai_json_with_retry,
    _summarize_session,
)


@pytest.mark.unit
def test_summary_grows_budget_until_valid_result():
    budgets = []
    expected = {"topic_label": "旅行", "full_narrative": "先抵达机场，再介绍冰盖。",
                "semantic_inference": ""}
    replies = iter(["", '{"topic_label":', json.dumps(expected)])

    def chat(messages, **options):
        budgets.append(options["max_tokens"])
        return next(replies)

    result = _summarize_session(["抵达机场", "介绍冰盖"], llm_port=SimpleNamespace(chat=chat))
    assert result == expected
    assert budgets == [4096, 8192, 16384]


@pytest.mark.unit
@pytest.mark.parametrize("response", [
    '{"topic_label": "unfinished',
    '{"topic_label":"旅行","full_narrative":" ","semantic_inference":""}',
    '{"topic_label":"旅行","full_narrative":null,"semantic_inference":""}',
])
def test_summary_failure_uses_existing_details(response):
    calls = []

    def chat(messages, **options):
        calls.append(options)
        return response

    result = _summarize_session(["机场画面", "", "冰盖介绍"],
                                llm_port=SimpleNamespace(chat=chat))
    assert result == {"topic_label": "", "full_narrative": "机场画面\n冰盖介绍",
                      "semantic_inference": ""}
    assert len(calls) == 3


@pytest.mark.unit
def test_other_json_calls_keep_fixed_budget():
    budgets = []

    def chat(messages, **options):
        budgets.append(options["max_tokens"])
        return "broken"

    _call_openai_json_with_retry(llm_port=SimpleNamespace(chat=chat), prompt="test",
                                max_tokens=1024)
    assert budgets == [1024, 1024, 1024]


@pytest.mark.unit
def test_summary_cancellation_propagates_without_fallback():
    calls = []

    def chat(messages, **options):
        calls.append(options)
        raise IngestCancelled("cancelled")

    with pytest.raises(IngestCancelled):
        _summarize_session(["机场画面"], llm_port=SimpleNamespace(chat=chat))
    assert len(calls) == 1
