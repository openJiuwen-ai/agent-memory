"""Relative dates use the matching source's message date in both extractors."""

import json
from datetime import UTC, datetime, timedelta, timezone

import pytest

from jiuwen_memory.common import time_utils
from jiuwen_memory.construction.extractor_impl import llm_extractor, observation_time
from jiuwen_memory.construction.extractor_impl.dynamic_llm_extractor import DynamicLLMExtractor
from jiuwen_memory.construction.extractor_impl.llm_extractor import ExtractorImpl, _parse_event_date
from jiuwen_memory.construction.extractor_impl.observation_time import (
    observation_date,
    observation_sources,
)
from jiuwen_memory.retrieval.query_parser_impl import time_parse
from tests.unit.construction.test_dynamic_extraction_consolidation import (
    _FallbackExtractor,
    _ScriptedLLM,
    _unit,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("dynamic", [False, True])
def test_each_source_has_its_own_date(dynamic):
    # pylint: disable=protected-access  # 白盒验证内部阶段与异常恢复，不扩大生产接口
    first, second = _unit("first", "昨天迁居北京"), _unit("second", "昨天迁居上海")
    first.temporal.t_message = datetime(2026, 5, 1, tzinfo=timezone(timedelta(hours=8)))
    second.temporal.t_message = datetime(2026, 6, 1, tzinfo=timezone(timedelta(hours=8)))
    llm = _ScriptedLLM(["[]"])
    if dynamic:
        extractor = DynamicLLMExtractor(llm, _FallbackExtractor())
        extractor._extract_strategy([first, second], None, "test", "extract facts")
    else:
        extractor = ExtractorImpl(llm, max_attempts=1)
        extractor._llm_extract_batch([first, second])
    prompt = llm.messages[0][1].content
    assert "observation_date: 2026-05-01" in prompt
    assert "observation_date: 2026-06-01" in prompt
    first_marker, second_marker = (
        ("[ID: first]", "[ID: second]") if dynamic else ("[ID: 1]", "[ID: 2]")
    )
    assert prompt.index("2026-05-01") < prompt.index(first_marker)
    assert prompt.index("2026-06-01") < prompt.index(second_marker)


def test_explicit_observation_date_wins_and_preserves_day_precision():
    source = _unit("source", "yesterday")
    source.system_metadata["observation_date"] = "2026-04-09T03:30:00+08:00"
    assert observation_date(source) == "2026-04-09"


def test_explicit_source_labels_keep_ordinary_extraction_ids_short():
    source = _unit("11111111-1111-1111-1111-111111111111", "fact")
    rendered = observation_sources(
        [source],
        "[ID: {unit_id}]\n{unit_content}",
        labels=["1"],
    )
    assert "[ID: 1]" in rendered
    assert source.id not in rendered


def test_source_local_calendar_day_is_not_shifted_to_utc():
    source = _unit("source", "yesterday")
    source.temporal.t_message = datetime.fromisoformat("2026-04-09T00:30:00+08:00")
    assert observation_date(source) == "2026-04-09"


def test_custom_date_prefix_is_applied_to_each_source():
    # pylint: disable=protected-access  # 白盒验证子类日期模板与逐来源日期同时生效
    class CustomExtractor(ExtractorImpl):
        OBSERVATION_DATE_PREFIX = "Date context [{date}]\n"

    first, second = _unit("first", "yesterday"), _unit("second", "yesterday")
    first.temporal.t_message = datetime(2026, 5, 1, tzinfo=timezone(timedelta(hours=8)))
    second.temporal.t_message = datetime(2026, 6, 1, tzinfo=timezone(timedelta(hours=8)))
    llm = _ScriptedLLM(["[]"])

    CustomExtractor(llm, max_attempts=1)._llm_extract_batch([first, second])

    prompt = llm.messages[0][1].content
    assert "Date context [2026-05-01]" in prompt
    assert "Date context [2026-06-01]" in prompt
    assert prompt.index("2026-05-01") < prompt.index("[ID: 1]")
    assert prompt.index("2026-06-01") < prompt.index("[ID: 2]")


@pytest.mark.parametrize("dynamic", [False, True])
def test_oversized_source_keeps_date_and_complete_content_across_chunks(dynamic):
    # pylint: disable=protected-access
    from jiuwen_memory.construction.prompt_guard import CONTENT_MAX_UNIT_CHARS

    source = _unit("large-source", "x" * (CONTENT_MAX_UNIT_CHARS + 100) + "SOURCE_TAIL")
    source.temporal.t_message = datetime(2026, 5, 1, tzinfo=timezone(timedelta(hours=8)))
    llm = _ScriptedLLM(["[]"])
    if dynamic:
        DynamicLLMExtractor(llm, _FallbackExtractor())._extract_strategy(
            [source], None, "test", "extract facts",
        )
    else:
        ExtractorImpl(llm, max_attempts=1)._llm_extract_batch([source])
    prompts = [messages[1].content for messages in llm.messages]
    assert len(prompts) == 2, "oversized source must be consumed in bounded chunks"
    assert all("observation_date: 2026-05-01" in prompt for prompt in prompts)
    marker = "[ID: large-source]" if dynamic else "[ID: 1]"
    assert all(marker in prompt for prompt in prompts)
    assert sum(prompt.count("x") for prompt in prompts) >= CONTENT_MAX_UNIT_CHARS + 100
    assert "SOURCE_TAIL" in prompts[-1], "the final chunk must retain the source tail"
    assert all("[TRUNCATED" not in prompt for prompt in prompts)
    assert source.content.endswith("SOURCE_TAIL"), "prompt guard must not mutate the source"


@pytest.mark.parametrize("offset", [8, -5])
@pytest.mark.parametrize("has_message_time", [False, True])
def test_date_only_extraction_matches_local_search_window(monkeypatch, offset, has_message_time):
    local_zone = timezone(timedelta(hours=offset))
    local_hour = 4 if offset > 0 else 22
    now = datetime(2026, 12, 8, local_hour, tzinfo=local_zone).astimezone(UTC)

    class LocalClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(now.timestamp(), tz or local_zone)

        def astimezone(self, tz=None):
            value = self.replace(tzinfo=local_zone) if self.tzinfo is None else self
            return datetime.astimezone(value, tz or local_zone)

    for module in (observation_time, llm_extractor, time_parse, time_utils):
        monkeypatch.setattr(module, "datetime", LocalClock)
    source = _unit("source", "今天吃了麦当劳")
    source.temporal.t_message = LocalClock.now(UTC) if has_message_time else None
    event_day = observation_date(source)
    assert event_day == "2026-12-08"
    llm = _ScriptedLLM([json.dumps([{
        "source_id": "1", "content": "吃了麦当劳", "event_date": event_day, "confidence": 1.0,
    }])])
    extracted, = ExtractorImpl(llm, max_attempts=1).extract([source])
    assert f"observation_date: {event_day}" in llm.messages[0][1].content
    event = extracted.temporal.t_event
    assert event == datetime(2026, 12, 8, tzinfo=local_zone).astimezone(UTC)
    for query in ("今天", "2026年12月8日"):
        start, end = time_parse.parse_time(query)
        assert start <= event < end
    start, end = time_parse.parse_time("昨天")
    assert not start <= event < end
    precise = "2026-12-08T00:00:00Z"
    assert _parse_event_date(precise) == datetime.fromisoformat(precise)


def test_pre_epoch_message_uses_standard_offset_when_platform_rejects_date(monkeypatch):
    class LimitedClock(datetime):
        def astimezone(self, tz=None):
            if tz is None or self.tzinfo is None:
                raise OSError(22, "unsupported local time")
            return super().astimezone(tz)

    monkeypatch.setattr(time_utils.time, "timezone", -8 * 3600)
    source = _unit("source", "今天")
    source.temporal.t_message = LimitedClock(1949, 9, 30, 16, tzinfo=UTC)
    assert observation_date(source) == "1949-10-01"
    assert time_utils.local_calendar_boundary(LimitedClock(1949, 10, 1)) == (
        datetime(1949, 9, 30, 16, tzinfo=UTC)
    )
