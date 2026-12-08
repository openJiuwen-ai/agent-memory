# White-box regression tests exercise internal recovery and failure paths.
# pylint: disable=protected-access
"""Video tags tolerate exhausted reasoning budgets without losing video results."""

from types import SimpleNamespace

import pytest

from jiuwen_memory.common.ingest_cancellation import IngestCancelled
from jiuwen_memory.common.normalizer.normalizer_impl.video_normalizer import VideoNormalizer


@pytest.mark.unit
@pytest.mark.parametrize("first", ["", '["unfinished', '{}', '[42]'])
def test_invalid_tag_response_retries_with_larger_budget(first):
    budgets = []
    replies = iter([first, '["猫", "雪地", "猫"]'])

    def generate(prompt, **options):
        budgets.append(options["max_tokens"])
        return next(replies)

    normalizer = VideoNormalizer(llm_port=SimpleNamespace(generate=generate))
    assert normalizer._video_tags([], [{"topic": "雪地里的猫"}]) == ["猫", "雪地"]
    assert budgets == [2048, 4096]


@pytest.mark.unit
def test_valid_empty_tag_array_is_not_retried():
    budgets = []

    def generate(prompt, **options):
        budgets.append(options["max_tokens"])
        return '```json\n[]\n```'

    normalizer = VideoNormalizer(llm_port=SimpleNamespace(generate=generate))
    assert normalizer._video_tags([], [{"topic": "无可用描述"}]) == []
    assert budgets == [2048]


@pytest.mark.unit
def test_tag_failure_is_bounded_and_logs_no_model_content(caplog):
    budgets = []

    def generate(prompt, **options):
        budgets.append(options["max_tokens"])
        raise RuntimeError("PRIVATE_MODEL_RESPONSE")

    normalizer = VideoNormalizer(llm_port=SimpleNamespace(generate=generate))
    assert normalizer._video_tags([], [{"topic": "猫"}]) == []
    assert budgets == [2048, 4096]
    assert "PRIVATE_MODEL_RESPONSE" not in caplog.text


@pytest.mark.unit
def test_tag_cancellation_is_not_retried():
    budgets = []

    def generate(prompt, **options):
        budgets.append(options["max_tokens"])
        raise IngestCancelled("cancelled")

    normalizer = VideoNormalizer(llm_port=SimpleNamespace(generate=generate))
    with pytest.raises(IngestCancelled):
        normalizer._video_tags([], [{"topic": "猫"}])
    assert budgets == [2048]
