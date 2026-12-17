"""Unit tests for TeamLlmExtractor prompt and candidate parsing hardening."""

import json
import logging
from datetime import UTC, datetime, timedelta, timezone

import pytest

from jiuwen_memory.common.errors import BackendError
from jiuwen_memory.common.type_def import MD_TITLE_KEY, MemoryUnit, Segment
from jiuwen_memory.construction.base import ExtractContext
from jiuwen_memory.construction.extractor_impl import observation_time
from jiuwen_memory.construction.extractor_impl.team_llm_extractor import (
    TeamLlmExtractor,
    logger,
    parse_candidates,
)
from tests.unit.construction.fixtures import ScriptedLLM

pytestmark = pytest.mark.unit


def _source(unit_id: str, role: str, content: str) -> MemoryUnit:
    return MemoryUnit(
        id=unit_id,
        segments=[Segment(content=content)],
        system_metadata={"source_role": role},
    )


def test_parse_candidates_normalizes_label_as_kind_and_backfills_label():
    source = _source("team", "assistant", "Use pytest -q before merging any Python change.")
    response = json.dumps([
        {
            "kind": "decision",
            "content": "Run pytest -q before merging any Python change.",
            "title": "Pre-merge test gate",
            "source_id": 1,
            "evidence": "Use pytest -q before merging any Python change.",
            "destination": "team",
        }
    ])

    parsed = parse_candidates(
        response, [source], {"team", "project"}, prompt_to_id={"1": source.id},
    )
    assert len(parsed) == 1
    assert parsed[0].content == "Run pytest -q before merging any Python change."
    assert parsed[0].system_metadata["collective_destination"] == "team"
    assert parsed[0].system_metadata["team_label"] == "decision"
    assert parsed[0].system_metadata[MD_TITLE_KEY] == "Pre-merge test gate"


def test_parse_candidates_requires_original_source_and_literal_evidence():
    text = "The team runs deploy --force."
    source = _source("delivery", "assistant", text)
    row = dict(kind="experience", content=text, source_id="[ID: 1]",
               evidence=text, destination="team")
    refs = {"1": source.id}
    assert parse_candidates(json.dumps([row]), [source], {"team"}, prompt_to_id=refs)
    for invalid in (dict(row, source_id=source.id), dict(row, evidence="deploy -force")):
        assert parse_candidates(json.dumps([invalid]), [source], {"team"}, prompt_to_id=refs) == []


def test_parse_candidates_logs_sanitized_counts_without_plaintext(caplog):
    secret_phrase = "CONFIDENTIAL_XYZ_CONTENT"
    title_phrase = "SENSITIVE_TITLE_999"
    source = _source("team", "assistant", secret_phrase)
    rows = [
        {
            "kind": "experience",
            "content": secret_phrase,
            "title": title_phrase,
            "source_id": 1,
            "evidence": secret_phrase,
            "destination": "team",
        },
        {
            "kind": "experience",
            "content": "dropped secret",
            "title": "dropped title",
            "source_id": "unknown-source",
            "evidence": "dropped secret",
            "destination": "team",
        },
    ]

    caplog.set_level(logging.INFO, logger=logger.name)
    refs = {"1": source.id}
    parsed = parse_candidates(
        json.dumps([rows[0], *([rows[1]] * 32)]), [source], {"team"}, prompt_to_id=refs,
    )
    assert len(parsed) == 1
    assert "raw=33 accepted=1" in caplog.text
    assert "'bad_source_id': 31" in caplog.text and "'over_limit': 1" in caplog.text
    assert secret_phrase not in caplog.text
    assert title_phrase not in caplog.text
    assert "dropped secret" not in caplog.text

    assert parse_candidates("[]", [source], {"team"}, prompt_to_id=refs) == []
    invalid = ((secret_phrase, "invalid_json"), ('{"private": 1}', "non_list_response"))
    for response, reason in invalid:
        caplog.clear()
        with pytest.raises(BackendError) as error:
            parse_candidates(response, [source], {"team"}, prompt_to_id=refs)
        assert reason in caplog.text
        assert response not in caplog.text and response not in str(error.value)


def test_parse_candidates_allows_holistic_daily_and_durable_experience_from_same_source():
    source_text = (
        "Due to cross-AZ egress cost constraints, the team agreed to enforce "
        "single-region deployment in Hangzhou; today's migration dry run passed."
    )
    source = _source("s1", "assistant", source_text)
    rows = [
        {
            "kind": "daily",
            "content": (
                "Team completed the migration dry run under cross-AZ egress cost constraints "
                "and kept single-region deployment in Hangzhou."
            ),
            "title": "Migration dry run",
            "source_id": 1,
            "evidence": "today's migration dry run passed.",
            "destination": "project",
        },
        {
            "kind": "experience",
            "content": (
                "Enforce single-region deployment in Hangzhou to stay within cross-AZ "
                "egress cost constraints."
            ),
            "title": "Single-region rule",
            "source_id": 1,
            "evidence": "the team agreed to enforce single-region deployment in Hangzhou",
            "destination": "team",
            "label": "decision",
        },
    ]

    parsed = parse_candidates(
        json.dumps(rows), [source], {"project", "team"}, prompt_to_id={"1": source.id},
    )
    assert len(parsed) == 2
    assert parsed[0].system_metadata["memory_class"] == "daily_memory"
    assert parsed[0].system_metadata["collective_destination"] == "project"
    assert parsed[1].system_metadata["collective_destination"] == "team"
    assert parsed[1].system_metadata["team_label"] == "decision"
    assert "memory_class" not in parsed[1].system_metadata


def test_team_extraction_uses_local_observation_date_across_utc_midnight(monkeypatch):
    local_zone = timezone(timedelta(hours=8))
    instant = datetime(2026, 12, 16, 18, 35, 53, tzinfo=UTC)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(instant.timestamp(), tz or local_zone)

        def astimezone(self, tz=None):
            return datetime.astimezone(self, tz or local_zone)

    monkeypatch.setattr(observation_time, "datetime", FixedClock)
    llm = ScriptedLLM(["[]"])
    source = _source("source", "assistant", "Verify dated backups")
    TeamLlmExtractor(llm=llm).extract(
        [source], context=ExtractContext(collective_destinations={"team": "team-id"}),
    )
    payload = json.loads(llm.calls[0][-1].content)
    assert payload["observation_date"] == "2026-12-17"
