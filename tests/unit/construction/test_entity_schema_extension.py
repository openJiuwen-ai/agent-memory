"""Focused contracts for the opt-in Schema extraction extension."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from jiuwen_memory.api.memory_api_impl.assembly import _build_kernel as build_kernel
from jiuwen_memory.common import time_utils
from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.errors import NotFoundError, ValidationError
from jiuwen_memory.common.llm.base import LLM, LlmProducer
from jiuwen_memory.common.security import internal_context
from jiuwen_memory.common.type_def import (
    ChatMessage,
    EntityBatchResult,
    EntityOperation,
    EntityOpType,
    EntityRecord,
    EntityStoreFilters,
    MemoryTier,
    MemoryUnit,
    ParsedQuery,
    Scope,
    Segment,
    Temporal,
)
from jiuwen_memory.common.type_def.entity import EntitySearchResult
from jiuwen_memory.common.type_def.memory_codec import dumps
from jiuwen_memory.config import Config
from jiuwen_memory.config.defaults import default_config_dict
from jiuwen_memory.construction.entity_schema import EntitySchemaCatalog
from jiuwen_memory.construction.evolver import EvolveMode
from jiuwen_memory.construction.evolver_impl.schema_orchestrating_evolver import (
    SchemaOrchestratingEvolver,
)
from jiuwen_memory.construction.evolver_impl.schema_property_merge import SchemaPropertyMergePlan
from jiuwen_memory.construction.extractor_impl import entity_schema_extractor
from jiuwen_memory.construction.extractor_impl.entity_schema_extractor import (
    EntitySchemaExtractor,
    InvalidSchemaExtractionError,
    SchemaExtractionNormalizer,
    _parse_json_object,
)
from jiuwen_memory.construction.index_builder_impl.entity_index_builder import EntityLinkService
from jiuwen_memory.construction.schema_prompts import (
    ENTITY_GENERATION_PROMPT,
    SCHEMA_SELECTION_FOR_GENERATION_PROMPT,
)
from jiuwen_memory.retrieval.query_parser_impl.time_parse import parse_time
from jiuwen_memory.retrieval.schema_temporal import (
    EventTimePrecision,
    TemporalEntityAssembler,
    resolve_temporal_query,
    time_extractor,
)
from jiuwen_memory.storage.base import StoreType
from jiuwen_memory.storage.entity_store import EntityStore
from jiuwen_memory.storage.types import IndexWriteMode
from tests.support.scoped_authenticator import ScopedAuthenticator
from tests.unit.construction.fixtures import capture_created

pytestmark = pytest.mark.unit


def test_schema_prompts_keep_high_recall_rules_and_minimal_output_contract() -> None:
    selection_prompt = SCHEMA_SELECTION_FOR_GENERATION_PROMPT.format(
        dialogue_text="speaker=Alice: I will perform next month",
        entity_schema="person: plan_event, default_property",
    )
    generation_prompt = (
        ENTITY_GENERATION_PROMPT.replace("{entity_schema}", "person schema")
        .replace("{dialogue_timestamp}", "2023-01-20")
        .replace("{chat_chunk}", "unit_id=source-1")
    )

    assert "{{" not in selection_prompt
    assert "false negatives are worse" in selection_prompt
    assert "Zero fact loss check" in generation_prompt
    assert '"perform next month"' in generation_prompt
    assert '"entities"' in generation_prompt
    assert '"edges":' not in generation_prompt
    assert '"message_mapping":' not in generation_prompt


def test_locomo_person_schema_matches_high_recall_profile() -> None:
    schema_path = Path(__file__).resolve().parents[3] / "examples" / (
        "entity_schema_locomo_person.json"
    )
    catalog = EntitySchemaCatalog.from_file(schema_path)
    person = catalog.get("person")

    assert catalog.list_types() == ["person"]
    assert person is not None
    assert len(person.dynamic_property) == 42
    assert {
        "achievement_event",
        "business_event",
        "default_property",
        "recommendation_given",
        "skills_event",
        "travel_event",
    }.issubset(person.dynamic_property)


def _catalog() -> EntitySchemaCatalog:
    return EntitySchemaCatalog.from_data(
        [
            {
                "entity_type": "person",
                "dynamic_property": {
                    "default_property": {"desc": "fallback"},
                    "occupation": {"desc": "job"},
                    "birthday": {"desc": "birth date"},
                },
            }
        ]
    )


def _source(unit_id: str = "source-1") -> MemoryUnit:
    return MemoryUnit(
        id=unit_id,
        scope=Scope(org="org", user="user"),
        tier=MemoryTier.EPISODIC,
        segments=[Segment(content="speaker=Alice: I became an engineer in 2023-08")],
        temporal=Temporal(),
        user_metadata={"dataset": "test"},
    )


class _ConstantResponseLLM(LLM):
    def __init__(self, response: str) -> None:
        self.response = response

    def plugin_type(self) -> PluginType:
        return PluginType.LLM

    def health(self) -> None:
        return None

    def chat(self, messages: list[ChatMessage], **options: object) -> str:
        del messages, options
        return self.response


class _SequenceResponseLLM(LLM):
    def __init__(self, responses: list[str]) -> None:
        self._responses = responses
        self.call_count = 0

    def plugin_type(self) -> PluginType:
        return PluginType.LLM

    def health(self) -> None:
        return None

    def chat(self, messages: list[ChatMessage], **options: object) -> str:
        del messages, options
        response = self._responses[self.call_count]
        self.call_count += 1
        return response


class _CapturingResponseLLM(_ConstantResponseLLM):
    def __init__(self, response: str) -> None:
        super().__init__(response)
        self.messages: list[ChatMessage] = []

    def chat(self, messages: list[ChatMessage], **options: object) -> str:
        del options
        self.messages.extend(messages)
        return self.response


def _property_response(
    source_id: str,
    *,
    entity_type: str = "person",
    property_name: str = "occupation",
) -> str:
    return json.dumps(
        {
            "entities": [
                {
                    "name": "Alice",
                    "entity_type": entity_type,
                    "properties": [
                        {
                            "property_name": property_name,
                            "value": "Alice is an engineer",
                            "time": "",
                            "source_unit_ids": [source_id],
                        }
                    ],
                }
            ]
        }
    )


def test_selected_schema_is_the_validation_allowlist() -> None:
    normalizer = SchemaExtractionNormalizer(_catalog())
    selected = [
        {
            "entity_type": "person",
            "dynamic_property": {
                "default_property": {"desc": "fallback"},
                "occupation": {"desc": "job"},
            },
        }
    ]
    normalized, errors = normalizer.normalize_and_validate(
        {
            "entities": [
                {
                    "name": "Alice",
                    "entity_type": "person",
                    "properties": [
                        {
                            "property_name": "birthday",
                            "value": "Alice was born on 1990-01-01",
                            "time": "1990-01-01",
                        }
                    ],
                }
            ]
        },
        "2026-08-19",
        entity_schema=selected,
    )

    assert normalized["entities"][0]["properties"] == []
    assert any("was not selected" in error for error in errors)


def test_entity_name_uniqueness_uses_persisted_stripped_names() -> None:
    normalizer = SchemaExtractionNormalizer(_catalog())

    normalized, errors = normalizer.normalize_and_validate(
        {
            "entities": [
                {"name": "Alice", "entity_type": "person", "properties": []},
                {"name": " Alice ", "entity_type": "person", "properties": []},
            ]
        },
        "2026-08-19",
    )

    assert [entity["name"] for entity in normalized["entities"]] == ["Alice", "Alice"]
    assert "entity names must be unique within one response" in errors


def test_episode_entity_is_rejected_instead_of_silently_dropped() -> None:
    catalog = EntitySchemaCatalog.from_data(
        [
            {
                "entity_type": "person",
                "dynamic_property": {"default_property": {"desc": "fallback"}},
            },
            {
                "entity_type": "episodes",
                "dynamic_property": {"default_property": {"desc": "raw episode"}},
            },
        ]
    )
    normalizer = SchemaExtractionNormalizer(catalog)

    normalized, errors = normalizer.normalize_and_validate(
        {
            "entities": [
                {
                    "name": "Conversation episode",
                    "entity_type": "episodes",
                    "properties": [],
                }
            ]
        },
        "2026-08-19",
        entity_schema=catalog.schema_for_generation(),
    )

    assert normalized["entities"] == []
    assert any("type 'episodes' was not selected" in error for error in errors)


def test_schema_selection_filters_static_and_dynamic_properties() -> None:
    catalog = EntitySchemaCatalog.from_data(
        [
            {
                "entity_type": "person",
                "static_property": {"name": {}, "birthday": {}},
                "dynamic_property": {
                    "default_property": {},
                    "occupation": {},
                    "employer": {},
                },
            }
        ]
    )

    selected = catalog.filter_selected(
        catalog.schema_for_generation(),
        [{"entity_type": "person", "relevant_properties": ["occupation"]}],
    )

    assert selected[0]["static_property"] == {}
    assert set(selected[0]["dynamic_property"]) == {"default_property", "occupation"}


@pytest.mark.parametrize(
    "selection",
    [
        {"entity_type": "person"},
        {"entity_type": "person", "relevant_properties": []},
        {"entity_type": "person", "relevant_properties": "all"},
    ],
)
def test_schema_selection_does_not_expand_missing_or_empty_properties(selection) -> None:
    catalog = _catalog()

    selected = catalog.filter_selected(catalog.schema_for_generation(), [selection])

    assert selected == []


def test_empty_schema_selection_skips_property_generation() -> None:
    llm = _SequenceResponseLLM([json.dumps({"selected_entities": []})])
    extractor = EntitySchemaExtractor(
        llm=llm,
        schema=_catalog(),
        enable_schema_selection=True,
    )

    units = extractor.extract([_source()])

    assert units == []
    assert llm.call_count == 1


def test_schema_selection_prompt_render_failure_falls_back_to_full_schema(monkeypatch) -> None:
    source = _source()
    llm = _SequenceResponseLLM([_property_response("u1")])
    extractor = EntitySchemaExtractor(
        llm=llm,
        schema=_catalog(),
        enable_schema_selection=True,
    )
    monkeypatch.setattr(
        "jiuwen_memory.construction.extractor_impl.entity_schema_extractor."
        "_SCHEMA_SELECTION_SYSTEM_PROMPT",
        "{missing_template_field}",
    )

    units = extractor.extract([source])

    assert len(units) == 1
    assert units[0].system_metadata["schema_property_name"] == "occupation"
    assert llm.call_count == 1


def test_schema_json_parser_requires_one_root_object() -> None:
    assert _parse_json_object('```json\n{"entities": []}\n```')["entities"] == []
    with pytest.raises(ValueError, match="not valid JSON"):
        _parse_json_object('example: {"entities": []}')


def test_rendered_entity_generation_prompt_has_no_escaped_json_braces() -> None:
    source = _source()
    llm = _CapturingResponseLLM(_property_response("u1"))
    extractor = EntitySchemaExtractor(llm=llm, schema=_catalog())

    units = extractor.extract([source])

    assert len(units) == 1
    assert llm.messages
    rendered_prompt = llm.messages[-1].content
    assert "{{" not in rendered_prompt


@pytest.mark.parametrize(
    ("property_time", "expected_precision", "expected_start", "expected_end"),
    [
        (
            "2023",
            "year",
            "2023-01-01T00:00:00+00:00",
            "2024-01-01T00:00:00+00:00",
        ),
        (
            "2023-08",
            "month",
            "2023-08-01T00:00:00+00:00",
            "2023-09-01T00:00:00+00:00",
        ),
    ],
)
def test_partial_event_time_uses_half_open_metadata_interval(
    property_time: str,
    expected_precision: str,
    expected_start: str,
    expected_end: str,
) -> None:
    source = _source()
    response = json.dumps(
        {
            "entities": [
                {
                    "name": "Alice",
                    "entity_type": "person",
                    "properties": [
                        {
                            "property_name": "occupation",
                            "value": f"Alice became an engineer in {property_time}",
                            "time": property_time,
                            "source_unit_ids": ["u1"],
                        }
                    ],
                }
            ]
        }
    )
    extractor = EntitySchemaExtractor(
        llm=_ConstantResponseLLM(response),
        schema=_catalog(),
    )

    units = extractor.extract([source])

    assert len(units) == 1
    assert units[0].temporal.t_event is None
    assert units[0].system_metadata["schema_event_precision"] == expected_precision
    assert units[0].system_metadata["schema_event_start"] == expected_start
    assert units[0].system_metadata["schema_event_end"] == expected_end
    assert units[0].user_metadata == {"dataset": "test"}


def test_undated_property_content_carries_source_message_date_without_event_time() -> None:
    source = _source()
    source.temporal = Temporal(t_message=datetime(2023, 8, 4).astimezone(UTC))
    response = _property_response("u1")
    extractor = EntitySchemaExtractor(
        llm=_ConstantResponseLLM(response),
        schema=_catalog(),
    )

    unit = extractor.extract([source])[0]

    assert unit.content == (
        "Alice is an engineer (Source message date: 2023-08-04; property event time: not stated.)"
    )
    assert unit.temporal.t_message == source.temporal.t_message
    assert unit.temporal.t_event is None
    assert "schema_event_precision" not in unit.system_metadata


def _dated_source(unit_id: str, date: str, content: str) -> MemoryUnit:
    source = _source(unit_id)
    # The fixture specifies a deployment calendar date, not midnight in UTC.
    source.temporal = Temporal(t_message=datetime.fromisoformat(date).astimezone(UTC))
    source.segments = [Segment(content=f"speaker=Alice: {content}")]
    return source


def _extract_relative_property(
    sources: list[MemoryUnit], value: str, property_time: str
) -> list[MemoryUnit]:
    response = json.loads(_property_response("u1", property_name="default_property"))
    prop = response["entities"][0]["properties"][0]
    prop.update(
        value=value,
        time=property_time,
        source_unit_ids=[f"u{index}" for index in range(1, len(sources) + 1)],
    )
    extractor = EntitySchemaExtractor(
        llm=_ConstantResponseLLM(json.dumps(response)),
        schema=_catalog(),
        validation_attempts=1,
    )
    return extractor.extract(sources)


@pytest.mark.parametrize(
    ("message_date", "source_text", "value", "property_time", "expected_day"),
    [
        (
            "2023-08-04", "上个月15号去了医院",
            "On 2023-07-15 (上个月15号), Alice went to hospital",
            "2023-07-15", "2023-07-15",
        ),
        (
            "2023-08-04", "上个月15号去了医院",
            "On 2023-07-15 (上个月15号), Alice went to hospital",
            "2023-07", None,
        ),
        (
            "2023-07-15", "上周五去了医院", "On 2023-07-07 (上周五), Alice went to hospital",
            "2023-07-07", "2023-07-07",
        ),
        (
            "2023-07-15", "last week on Friday I went to hospital",
            "On 2023-07-07 (last week on Friday), Alice went to hospital",
            "2023-07-07", "2023-07-07",
        ),
        (
            "2023-07-15", "今年5月7日去了医院",
            "On 2023-05-07 (今年5月7日), Alice went to hospital", "2023-05-07", "2023-05-07",
        ),
        (
            "2023-07-15", "last Friday I went to hospital",
            "On 2023-07-14 (last Friday), Alice went to hospital",
            "2023-07-14", "2023-07-14",
        ),
    ],
)
def test_specific_relative_time_preserves_supported_precision(
    message_date: str,
    source_text: str,
    value: str,
    property_time: str,
    expected_day: str | None,
) -> None:
    source = _dated_source("dated-source", message_date, source_text)

    unit = _extract_relative_property([source], value, property_time)[0]

    assert unit.source_ref == source.id
    assert unit.temporal.t_event == (
        datetime.fromisoformat(expected_day).astimezone(UTC)
        if expected_day else None
    )
    if expected_day is None:
        assert unit.system_metadata["schema_event_precision"] == "month"


@pytest.mark.parametrize("property_time", ["2023-07-20", "2023-07"])
def test_month_day_rejects_a_conflicting_date_even_with_coarse_time(property_time: str) -> None:
    source = _dated_source("dated-source", "2023-08-04", "上个月15号去了医院")
    value = "On 2023-07-20 (上个月15号), Alice went to hospital"

    with pytest.raises(InvalidSchemaExtractionError):
        _extract_relative_property([source], value, property_time)


@pytest.mark.parametrize(
    ("message_date", "phrase", "event_date"),
    [
        ("2023-07-03", "上周", "2023-07-01"),
        ("2023-07-03", "last week", "2023-07-01"),
        ("2023-07-30", "next week", "2023-08-01"),
    ],
)
def test_week_accepts_source_supported_date_across_month_boundary(
    message_date: str, phrase: str, event_date: str
) -> None:
    source_text = (
        f"{phrase} I went to hospital on {event_date}"
        if phrase.isascii() else f"{phrase}去了医院，日期是 {event_date}"
    )
    source = _dated_source("source", message_date, source_text)
    value = f"On {event_date} ({phrase}), Alice went to hospital"

    unit = _extract_relative_property([source], value, event_date)[0]

    assert unit.temporal.t_event == datetime.fromisoformat(event_date).astimezone(UTC)


@pytest.mark.parametrize(
    ("phrase", "event_date"),
    [("上周末", "2023-07-08"), ("上周末", "2023-07-09"), ("last weekend", "2023-07-09")],
)
def test_last_weekend_accepts_either_weekend_day(phrase: str, event_date: str) -> None:
    source_text = "上周末去了医院" if phrase == "上周末" else "last weekend I went to hospital"
    source = _dated_source("source", "2023-07-10", source_text)
    value = f"On {event_date} ({phrase}), Alice went to hospital"

    unit = _extract_relative_property([source], value, event_date)[0]

    assert unit.temporal.t_event == datetime.fromisoformat(event_date).astimezone(UTC)


def test_last_weekend_rejects_a_weekday() -> None:
    source = _dated_source("source", "2023-07-10", "上周末去了医院")

    with pytest.raises(InvalidSchemaExtractionError):
        _extract_relative_property(
            [source], "On 2023-07-07 (上周末), Alice went to hospital", "2023-07-07"
        )


def test_next_weekend_uses_following_calendar_week() -> None:
    source = _dated_source("source", "2023-07-10", "下周末去医院")

    unit = _extract_relative_property(
        [source], "On 2023-07-22 (下周末), Alice will visit hospital", "2023-07-22"
    )[0]

    assert unit.temporal.t_event == datetime(2023, 7, 22).astimezone(UTC)


def test_week_rejects_month_conflicting_with_source_date() -> None:
    source = _dated_source("source", "2023-07-03", "上周去了医院，日期是 2023-07-01")

    with pytest.raises(InvalidSchemaExtractionError):
        _extract_relative_property([source], "In 2023-06 (上周), Alice went to hospital", "2023-06")


def test_relative_time_uses_the_source_with_matching_expression() -> None:
    unrelated = _dated_source("unrelated", "2023-01-20", "hello there")
    supporting = _dated_source("supporting", "2023-03-01", "I will perform tomorrow")

    unit = _extract_relative_property(
        [unrelated, supporting], "On 2023-03-02 (tomorrow), Alice will perform", "2023-03-02"
    )[0]

    assert unit.source_ref == supporting.id
    assert unit.temporal.t_message == supporting.temporal.t_message
    assert unit.provenance == [unrelated.id, supporting.id]


def test_relative_time_cannot_borrow_date_from_unrelated_source() -> None:
    unrelated = _dated_source("unrelated", "2023-01-20", "hello there")
    supporting = _dated_source("supporting", "2023-03-01", "I will perform tomorrow")

    with pytest.raises(InvalidSchemaExtractionError):
        _extract_relative_property(
            [unrelated, supporting], "On 2023-01-21 (tomorrow), Alice will perform", "2023-01-21"
        )


def test_conflicting_relative_source_dates_require_correction() -> None:
    early = _dated_source("early", "2023-01-20", "I will perform tomorrow")
    late = _dated_source("late", "2023-03-01", "I will perform tomorrow")

    with pytest.raises(InvalidSchemaExtractionError):
        _extract_relative_property(
            [early, late], "On 2023-03-02 (tomorrow), Alice will perform", "2023-03-02"
        )


def test_bare_just_is_undated_but_just_now_requires_an_event_time() -> None:
    emphatic = _dated_source("emphatic", "2023-08-04", "I just like pizza")
    immediate = _dated_source("immediate", "2023-08-04", "I moved just now")

    unit = _extract_relative_property([emphatic], "Alice just likes pizza", "")[0]
    assert unit.temporal.t_event is None
    with pytest.raises(InvalidSchemaExtractionError):
        _extract_relative_property([immediate], "Alice moved just now", "")


def test_relative_event_time_selects_the_supporting_primary_source() -> None:
    early = _source("source-early")
    early.segments = [Segment(content="speaker=Alice: I am rehearsing after work")]
    early.temporal = Temporal(t_message=datetime(2023, 1, 1, tzinfo=UTC))
    supporting = _source("source-supporting")
    supporting.segments = [
        Segment(content="speaker=Alice: I will perform at the festival next month")
    ]
    supporting.temporal = Temporal(t_message=datetime(2023, 1, 20, tzinfo=UTC))
    response = json.dumps(
        {
            "entities": [
                {
                    "name": "Alice",
                    "entity_type": "person",
                    "properties": [
                        {
                            "property_name": "default_property",
                            "value": (
                                "In 2023-02 (next month from 2023-01-20), Alice will perform "
                                "at the festival"
                            ),
                            "time": "2023-02",
                            "source_unit_ids": ["u1", "u2"],
                        }
                    ],
                }
            ]
        }
    )
    extractor = EntitySchemaExtractor(
        llm=_ConstantResponseLLM(response),
        schema=_catalog(),
    )

    unit = extractor.extract([early, supporting])[0]

    assert unit.source_ref == supporting.id
    assert unit.temporal.t_message == supporting.temporal.t_message
    assert "next month from 2023-01-20" in unit.content


def test_inconsistent_property_time_is_rejected_instead_of_silently_repaired() -> None:
    source = _source()
    response = json.dumps(
        {
            "entities": [
                {
                    "name": "Alice",
                    "entity_type": "person",
                    "properties": [
                        {
                            "property_name": "default_property",
                            "value": "On 2023-08-03, Alice started a new job",
                            "time": "2022-08",
                            "source_unit_ids": ["u1"],
                        }
                    ],
                }
            ]
        }
    )
    extractor = EntitySchemaExtractor(
        llm=_ConstantResponseLLM(response),
        schema=_catalog(),
        validation_attempts=1,
    )

    with pytest.raises(InvalidSchemaExtractionError, match="inconsistent with value times"):
        extractor.extract([source])


def test_schema_property_does_not_inherit_previous_schema_state() -> None:
    source = _source()
    source.system_metadata = {
        "pipeline": "schema-regression",
        "extraction_mode": "schema",
        "schema_entity_id": "old-entity",
        "schema_property_name": "old-property",
        "property_merge_action": "update",
    }
    response = json.dumps(
        {
            "entities": [
                {
                    "name": "Alice",
                    "entity_type": "person",
                    "properties": [
                        {
                            "property_name": "occupation",
                            "value": "Alice is an engineer",
                            "time": "",
                            "source_unit_ids": ["u1"],
                        }
                    ],
                }
            ]
        }
    )
    extractor = EntitySchemaExtractor(
        llm=_ConstantResponseLLM(response),
        schema=_catalog(),
    )

    unit = extractor.extract([source])[0]

    assert unit.system_metadata["pipeline"] == "schema-regression"
    assert unit.system_metadata["schema_property_name"] == "occupation"
    assert "schema_entity_id" not in unit.system_metadata
    assert "property_merge_action" not in unit.system_metadata


def test_each_property_becomes_one_unit_and_named_speaker_owns_it() -> None:
    response = json.dumps(
        {
            "entities": [
                {
                    "name": "User",
                    "entity_type": "person",
                    "properties": [
                        {
                            "property_name": "occupation",
                            "value": "User became an engineer in 2023-08",
                            "time": "2023-08",
                            "source_unit_ids": ["u1"],
                        },
                        {
                            "property_name": "default_property",
                            "value": "User enjoys solving backend problems",
                            "time": "",
                            "source_unit_ids": ["u1"],
                        },
                    ],
                }
            ]
        }
    )
    extractor = EntitySchemaExtractor(
        llm=_ConstantResponseLLM(response),
        schema=_catalog(),
    )

    units = extractor.extract([_source()])

    assert len(units) == 2
    assert {unit.system_metadata["schema_property_name"] for unit in units} == {
        "occupation",
        "default_property",
    }
    for unit in units:
        assert unit.entities == []
        assert unit.system_metadata["schema_entity_name"] == "Alice"
        assert unit.system_metadata["schema_entity_type"] == "person"
        assert unit.system_metadata["schema_name"] == "inline-schema"
        assert unit.provenance == ["source-1"]
        assert unit.source_ref == "source-1"


def test_property_units_write_origin_inferred_and_table_importance() -> None:
    """F12：属性记忆 origin=inferred，重要度按 default 类别查表，覆盖源继承值。"""
    response = json.dumps(
        {
            "entities": [
                {
                    "name": "User",
                    "entity_type": "person",
                    "properties": [
                        {
                            "property_name": "occupation",
                            "value": "User became an engineer in 2023-08",
                            "time": "2023-08",
                            "source_unit_ids": ["u1"],
                        }
                    ],
                }
            ]
        }
    )
    source = _source()
    source.system_metadata = {"origin": "original", "importance": "0.95"}
    extractor = EntitySchemaExtractor(
        llm=_ConstantResponseLLM(response),
        schema=_catalog(),
        importance_category_map={"default": "0.35"},
    )

    [unit] = extractor.extract([source])

    assert unit.system_metadata["origin"] == "inferred"
    assert unit.system_metadata["importance"] == "0.35"


def test_invalid_source_binding_is_corrected_inside_validation_retries() -> None:
    source = _source()
    llm = _SequenceResponseLLM(
        [
            _property_response(source.id),
            _property_response("u1"),
        ]
    )
    extractor = EntitySchemaExtractor(llm=llm, schema=_catalog())

    units = extractor.extract([source])

    assert len(units) == 1
    assert units[0].provenance == [source.id]
    assert llm.call_count == 2


@pytest.mark.parametrize("use_short_ref", [False, True])
def test_source_update_requires_short_reference_even_for_its_only_source(use_short_ref):
    source = _source()
    response = json.loads(_property_response("u1" if use_short_ref else source.id))
    response.update(update_complete=True, unresolved_retractions=[])
    extractor = EntitySchemaExtractor(
        llm=_ConstantResponseLLM(json.dumps(response)),
        schema=_catalog(),
        validation_attempts=1,
    )

    if not use_short_ref:
        with pytest.raises(InvalidSchemaExtractionError, match="invalid source_unit_ids"):
            extractor.extract_for_update(source)
        return

    [unit] = extractor.extract_for_update(source).properties
    assert unit.source_ref == source.id
    assert unit.provenance == [source.id]


def test_valid_properties_survive_invalid_siblings_after_retries() -> None:
    source = _source()
    response = json.dumps(
        {
            "entities": [
                {
                    "name": "Alice",
                    "entity_type": "person",
                    "properties": [
                        {
                            "property_name": "occupation",
                            "value": "Alice is an engineer",
                            "time": "",
                            "source_unit_ids": ["u1"],
                        },
                        {
                            "property_name": "birthday",
                            "value": "Alice was born on 1990-01-01",
                            "time": "1990-01-01",
                            "source_unit_ids": ["unknown-source"],
                        },
                    ],
                }
            ]
        }
    )
    llm = _SequenceResponseLLM([response, response, response])
    extractor = EntitySchemaExtractor(llm=llm, schema=_catalog())

    units = extractor.extract([source])

    assert len(units) == 1
    assert units[0].system_metadata["schema_property_name"] == "occupation"
    assert llm.call_count == 3


def test_unsupported_entity_type_is_corrected_instead_of_retyped() -> None:
    source = _source()
    llm = _SequenceResponseLLM(
        [
            _property_response("u1", entity_type="unsupported-person"),
            _property_response("u1"),
        ]
    )
    extractor = EntitySchemaExtractor(llm=llm, schema=_catalog())

    units = extractor.extract([source])

    assert len(units) == 1
    assert units[0].system_metadata["schema_entity_type"] == "person"
    assert llm.call_count == 2


class _Storage:
    """Fake StoreManager：kv 端口暴露真源（memory_key → dumps(unit)），无 graph。

    F07 双面结构下 evolver 经 ``storage.has_graph(name)`` 查端口、经
    ``storage.kv(name)`` 取点读 KV（``load_units`` 消费 KVStore.get 形态）；
    写入仍经 _Index 替身的 add/update 落 ``units``，两侧同源。
    """

    def __init__(self) -> None:
        self.units: dict[str, MemoryUnit] = {}

    @staticmethod
    def has_graph(name: str = "default") -> bool:
        return False

    def kv(self, name: str = "default") -> _Storage:
        return self

    def get(self, scope, key):
        unit_id = key.rsplit("/", 1)[-1]
        if unit_id not in self.units:
            raise NotFoundError(key)
        return dumps(self.units[unit_id])

    def add(self, _scope, units):
        for unit in units:
            self.units[unit.id] = unit

    def update(self, _scope, units):
        for unit in units:
            self.units[unit.id] = unit


class _Index:
    def __init__(self, storage: _Storage) -> None:
        self._storage = storage
        self.ids: list[str] = []
        self.updated_ids: list[str] = []
        self.update_modes: list[IndexWriteMode] = []

    def build(self, units, *, mode: IndexWriteMode = IndexWriteMode.ALL):
        self.ids.extend(unit.id for unit in units)
        if mode is IndexWriteMode.RETRIEVAL_ONLY:
            return
        for unit in units:
            self._storage.add(unit.scope, [unit])

    def update(self, units, *, mode: IndexWriteMode = IndexWriteMode.ALL):
        self.updated_ids.extend(unit.id for unit in units)
        self.update_modes.append(mode)
        if mode is IndexWriteMode.RETRIEVAL_ONLY:
            return
        for unit in units:
            self._storage.update(unit.scope, [unit])


class _SchemaEvolverHarness(SchemaOrchestratingEvolver):
    def _persist_and_maintain_messages(self, _units):
        return []

    def _maybe_collect_extract_context(self, _units, _recent):
        return None

    @staticmethod
    def _is_procedural(_units):
        return False

    @staticmethod
    def _annotate_layers(_units):
        return None


def _evolver(extractor, **options) -> tuple[SchemaOrchestratingEvolver, _Storage, _Index]:
    storage = _Storage()
    index = _Index(storage)
    evolver = _SchemaEvolverHarness(
        extractor=extractor,
        abstractor=SimpleNamespace(),
        associator=SimpleNamespace(),
        index_builder=index,
        storage=storage,
        message_store=SimpleNamespace(),
        dedup=SimpleNamespace(),
        llm=SimpleNamespace(),
        **options,
    )
    return evolver, storage, index


def test_schema_second_source_fails(monkeypatch) -> None:
    evolver, storage, index = _evolver(SimpleNamespace())
    build = index.build

    def fail_second(units):
        if units[0].id == "two":
            raise RuntimeError("second source")
        build(units)

    monkeypatch.setattr(index, "build", fail_second)
    with capture_created() as created, pytest.raises(RuntimeError, match="second source"):
        evolver.evolve_grouped([_source("one"), _source("two")])
    assert list(storage.units) == ["one"]
    assert created == [(Scope(org="org", user="user"), "one")]


def test_schema_writeback_fails(monkeypatch) -> None:
    source = _source()
    prop = _source("prop")
    prop.provenance = [source.id]
    prop.system_metadata["schema_entity_name"] = "Alice"
    evolver, storage, index = _evolver(SimpleNamespace(extract=lambda units, context: [prop]))

    def fail_update(units, *, mode):
        raise RuntimeError("source writeback")

    monkeypatch.setattr(index, "update", fail_update)
    with capture_created() as created, pytest.raises(RuntimeError, match="source writeback"):
        evolver.evolve_grouped([source])
    assert list(storage.units) == ["source-1", "prop"]
    assert created == [(source.scope, "source-1"), (source.scope, "prop")]


def test_schema_failure_keeps_searchable_source_memory() -> None:
    class FailingExtractor:
        @staticmethod
        def extract(_units, *, context=None):
            del context
            raise RuntimeError("three validation attempts exhausted")

    evolver, storage, index = _evolver(FailingExtractor())
    source = _source()
    created_ids = evolver.evolve([source], EvolveMode.EXTRACT).created_ids

    assert created_ids == [source.id]
    assert index.ids == [source.id]
    assert storage.units[source.id].system_metadata["schema_source_evidence"] is True
    assert storage.units[source.id].user_metadata == {"dataset": "test"}
    assert source.system_metadata == {}
    assert "RuntimeError" in evolver.last_schema_error


def test_invalid_sources_after_all_retries_keep_only_source_memory() -> None:
    source = _source()
    response = _property_response("unknown-source")
    llm = _SequenceResponseLLM([response, response, response])
    extractor = EntitySchemaExtractor(llm=llm, schema=_catalog())
    evolver, storage, index = _evolver(extractor)

    created_ids = evolver.evolve([source], EvolveMode.EXTRACT).created_ids

    assert created_ids == [source.id]
    assert set(storage.units) == {source.id}
    assert index.ids == [source.id]
    assert llm.call_count == 3
    assert "invalid source_unit_ids" in evolver.last_schema_error


def test_unsupported_entity_type_after_all_retries_is_not_persisted() -> None:
    source = _source()
    response = _property_response("u1", entity_type="unsupported-person")
    llm = _SequenceResponseLLM([response, response, response])
    extractor = EntitySchemaExtractor(llm=llm, schema=_catalog())
    evolver, storage, index = _evolver(extractor)

    created_ids = evolver.evolve([source], EvolveMode.EXTRACT).created_ids

    assert created_ids == [source.id]
    assert set(storage.units) == {source.id}
    assert index.ids == [source.id]
    assert llm.call_count == 3
    assert "unsupported type" in evolver.last_schema_error


def test_unsupported_entity_type_without_source_first_raises() -> None:
    source = _source()
    response = _property_response("u1", entity_type="unsupported-person")
    llm = _SequenceResponseLLM([response, response, response])
    extractor = EntitySchemaExtractor(llm=llm, schema=_catalog())

    with pytest.raises(InvalidSchemaExtractionError, match="unsupported type"):
        extractor.extract([source])


def test_schema_properties_are_added_without_ordinary_dedup() -> None:
    source = _source()
    source.entities = ["ExistingEntity"]
    property_unit = MemoryUnit(
        id="property-1",
        scope=source.scope,
        tier=MemoryTier.CORE,
        segments=[Segment(content="Alice is an engineer")],
        provenance=[source.id],
        entities=[],
        system_metadata={
            "extraction_mode": "schema",
            "schema_entity_name": "Alice",
            "schema_property_name": "occupation",
        },
    )

    class SuccessfulExtractor:
        @staticmethod
        def extract(_units, *, context=None):
            del context
            return [property_unit]

    evolver, storage, index = _evolver(SuccessfulExtractor())
    created_ids = evolver.evolve([source], EvolveMode.EXTRACT).created_ids

    assert created_ids == [source.id, property_unit.id]
    assert set(storage.units) == {source.id, property_unit.id}
    assert index.ids == [source.id, property_unit.id]
    assert index.updated_ids == [source.id]
    assert index.update_modes == [IndexWriteMode.ALL]
    # schema_entity_name 写回 source.entities；schema_property_name 刻意排除，
    # 避免共享属性名被当实体建链（BUG-ERC-1001），它仍保留在 property unit 自身元数据上。
    assert storage.units[source.id].entities == ["ExistingEntity", "Alice"]
    assert storage.units[property_unit.id].entities == []
    assert storage.units[property_unit.id].system_metadata["schema_property_name"] == "occupation"


def test_delete_command_is_not_synced_to_entity_registry() -> None:
    source = _source()
    set_unit = MemoryUnit(
        id="set-property",
        scope=source.scope,
        tier=MemoryTier.SEMANTIC,
        segments=[Segment(content="Alice is an engineer")],
        provenance=[source.id],
        system_metadata={
            "extraction_mode": "schema",
            "schema_entity_name": "Alice",
            "schema_property_name": "occupation",
        },
    )
    delete_command = MemoryUnit(
        id="delete-command",
        scope=source.scope,
        tier=MemoryTier.SEMANTIC,
        segments=[Segment(content="Alice no longer has the old occupation")],
        provenance=[source.id],
        system_metadata={
            "extraction_mode": "schema",
            "schema_entity_name": "Alice",
            "schema_entity_description": "Obsolete description from delete command",
            "schema_property_name": "occupation",
            "schema_property_operation": "delete",
        },
    )

    class Extractor:
        @staticmethod
        def extract(_units, *, context=None):
            del context
            return [set_unit, delete_command]

    class Resolver:
        def __init__(self) -> None:
            self.synced_ids: list[str] = []

        @staticmethod
        def resolve(_units) -> None:
            return None

        def sync(self, units) -> None:
            self.synced_ids.extend(unit.id for unit in units)

    class Planner:
        @staticmethod
        def plan(_units) -> SchemaPropertyMergePlan:
            return SchemaPropertyMergePlan(additions=[set_unit])

    resolver = Resolver()
    evolver, storage, _index = _evolver(
        Extractor(),
        schema_entity_resolver=resolver,
        schema_property_merge_planner=Planner(),
    )

    created_ids = evolver.evolve([source], EvolveMode.EXTRACT).created_ids

    assert created_ids == [source.id, set_unit.id]
    assert set(storage.units) == {source.id, set_unit.id}
    assert resolver.synced_ids == [set_unit.id]


class _MemoryEntityStore(EntityStore):
    def __init__(self) -> None:
        self.records: dict[str, EntityRecord] = {}

    def store_type(self) -> StoreType:
        return StoreType.ENTITY

    def health(self) -> None:
        return None

    def ensure_index(self) -> None:
        return None

    def find_by_entity_text_hash(
        self,
        _space_id: str,
        entity_text_hashes: tuple[str, ...],
        *,
        filters: EntityStoreFilters,
        limit: int = 500,
    ) -> list[EntityRecord]:
        del filters
        hashes = set(entity_text_hashes)
        return [record for record in self.records.values() if record.entity_text_hash in hashes][
            :limit
        ]

    def find_by_linked_memory_id(
        self,
        _space_id: str,
        memory_id: str,
        *,
        filters: EntityStoreFilters,
    ) -> list[EntityRecord]:
        del filters
        return [record for record in self.records.values() if memory_id in record.linked_memory_ids]

    def execute_operations(
        self,
        _space_id: str,
        operations: list[EntityOperation],
    ) -> EntityBatchResult:
        successful: list[str] = []
        for operation in operations:
            if operation.type is EntityOpType.INSERT and operation.record is not None:
                self.records[operation.record.id] = operation.record
                successful.append(operation.record.id)
            elif operation.type is EntityOpType.LINK and operation.record_id is not None:
                existing = self.records[operation.record_id]
                linked = tuple(
                    dict.fromkeys([*existing.linked_memory_ids, *operation.link_memory_ids])
                )
                self.records[existing.id] = EntityRecord(
                    id=existing.id,
                    space_id=existing.space_id,
                    entity_text=existing.entity_text,
                    entity_type=existing.entity_type,
                    linked_memory_ids=linked,
                    filters=existing.filters,
                    entity_text_hash=existing.entity_text_hash,
                )
                successful.append(existing.id)
        return EntityBatchResult(successful_ids=successful, failed_ids=[])

    def search(
        self,
        _space_id: str,
        _query_vector: list[float],
        *,
        top_k: int,
        filters: EntityStoreFilters,
    ) -> list[EntitySearchResult]:
        del top_k, filters
        return []


def test_source_entities_feed_the_official_entity_reverse_index() -> None:
    store = _MemoryEntityStore()
    linker = EntityLinkService(entity_store=store)
    unit = MemoryUnit(
        id="source-1",
        scope=Scope(org="org", user="alice"),
        tier=MemoryTier.CORE,
        segments=[Segment(content="Alice is an engineer")],
        entities=["Alice", "occupation"],
    )

    result = linker.link_memories([unit])

    assert result.inserted_count == 2
    records_by_text = {record.entity_text: record for record in store.records.values()}
    assert set(records_by_text) == {"Alice", "occupation"}
    assert records_by_text["Alice"].linked_memory_ids == (unit.id,)
    assert records_by_text["occupation"].linked_memory_ids == (unit.id,)


def test_schema_is_disabled_in_default_assembly_config() -> None:
    defaults = default_config_dict()
    assert defaults["globals"]["schema_enabled"] is False
    assert defaults["extractor"]["default"]["target"] == "dynamic_llm"
    assert defaults["evolver"]["default"]["target"] == "orchestrating"
    assert defaults["store_manager"]["default"]["target"] == "composite"


def test_schema_target_requires_enabled_assembly_switch() -> None:
    config = Config.from_dict(
        {
            "extractor": {
                "default": {
                    "target": "entity_schema",
                    "params": {"schema_path": "examples/persona.json"},
                }
            }
        }
    )

    with pytest.raises(ValidationError, match="schema_enabled=true"):
        build_kernel(config=config)


class _StaticSchemaLLM(LLM):
    def __init__(self, response: str) -> None:
        self.response = response

    def plugin_type(self) -> PluginType:
        return PluginType.LLM

    def health(self) -> None:
        return None

    def chat(self, messages: list[ChatMessage], **options: object) -> str:
        del options
        match = re.search(r"unit_id=([^\]\r\n]+)", messages[-1].content)
        source_id = match.group(1).strip() if match else ""
        return self.response.replace("__SOURCE_ID__", source_id)


def _build_static_schema_llm(config) -> _StaticSchemaLLM:
    return _StaticSchemaLLM(config.get("response"))


def _noop_setup_logging(config) -> None:
    del config


def _raise_unexpected_schema_registration() -> None:
    raise AssertionError("default assembly must not register Schema constructors")


def test_default_assembly_does_not_register_schema(monkeypatch) -> None:
    monkeypatch.setattr(
        "jiuwen_memory.api.memory_api_impl.assembly.setup_logging",
        _noop_setup_logging,
    )
    monkeypatch.setattr(
        "jiuwen_memory.construction.schema_bootstrap.register_schema_constructors",
        _raise_unexpected_schema_registration,
    )

    kernel = build_kernel()

    assert kernel.api is not None


def test_schema_enabled_assembly_runs_source_first_property_extraction(monkeypatch) -> None:
    monkeypatch.setattr(
        "jiuwen_memory.api.memory_api_impl.assembly.setup_logging",
        _noop_setup_logging,
    )
    target = "schema_extension_test_static"
    if target not in LlmProducer.known():
        LlmProducer.register(target)(_build_static_schema_llm)
    response = json.dumps(
        {
            "entities": [
                {
                    "name": "User",
                    "entity_type": "user",
                    "properties": [
                        {
                            "property_name": "position_event",
                            "value": "On 2023-08-03, Alice became a software engineer",
                            "time": "2023-08-03",
                            "source_unit_ids": ["__SOURCE_ID__"],
                        }
                    ],
                }
            ]
        }
    )
    schema_path = Path(__file__).resolve().parents[3] / "examples" / "persona.json"
    kernel = build_kernel(
        config=Config.from_dict(
            {
                "globals": {
                    "schema_enabled": True,
                    "vector_enabled": True,
                    "graph_enabled": False,
                    "rerank_enabled": False,
                },
                "llm": {
                    "default": {
                        "target": target,
                        "params": {"response": response},
                    }
                },
                "extractor": {
                    "default": {
                        "target": "entity_schema",
                        "params": {
                            "schema_path": str(schema_path),
                            "llm": "default",
                            "schema_validation_attempts": 1,
                        },
                    }
                },
                "evolver": {
                    "default": {
                        "target": "schema_orchestrating",
                        "params": {
                            "extractor": "default",
                            "llm": "default",
                        },
                    }
                },
            }
        )
    )
    scope = Scope(org="schema-e2e", user="alice")

    created = kernel.api.add(
        "speaker=Alice: On 2023-08-03, I became a software engineer.",
        scope,
        security=internal_context(ScopedAuthenticator(scope)),
        system_metadata={"infer": True},
    )

    assert len(created) == 2
    source = next(unit for unit in created if unit.system_metadata.get("memory_role"))
    property_unit = next(
        unit for unit in created if unit.system_metadata.get("extraction_mode") == "schema"
    )
    assert source.system_metadata["schema_source_evidence"] is True
    assert property_unit.content == "On 2023-08-03, Alice became a software engineer"
    assert source.entities == ["Alice"]
    assert property_unit.entities == []
    assert property_unit.system_metadata["schema_entity_name"] == "Alice"
    assert property_unit.system_metadata["schema_entity_type"] == "user"
    assert property_unit.system_metadata["schema_property_name"] == "position_event"
    assert property_unit.temporal.t_event is not None
    assert property_unit.system_metadata["schema_entity_id"]
    entity_key = property_unit.system_metadata["schema_entity_key"]
    assert entity_key == property_unit.system_metadata["schema_entity_id"]
    assert property_unit.system_metadata["schema_entity_resolution"] == "create"


@pytest.mark.parametrize("offset", [8, -5])
def test_day_property_excludes_adjacent_dates(monkeypatch, offset):
    zone = timezone(timedelta(hours=offset))

    class LocalClock(datetime):
        def astimezone(self, tz=None):
            value = self if self.tzinfo else self.replace(tzinfo=zone)
            return datetime.astimezone(value, tz or zone)

    monkeypatch.setattr(time_utils, "datetime", LocalClock)
    monkeypatch.setattr(entity_schema_extractor, "datetime", LocalClock)
    monkeypatch.setattr(time_extractor, "datetime", LocalClock)
    units = []
    for day in ("2026-05-20", "2026-05-21", "2026-05-22"):
        source = _dated_source(day, day, f"Alice visited hospital on {day}")
        units.extend(_extract_relative_property([source], source.content, day))
        assert units[-1].system_metadata["schema_event_date"] == day

    start, end = parse_time("2026年5月21日")
    assert start == datetime(2026, 5, 21, tzinfo=zone).astimezone(UTC)
    assert [unit.id for unit in units if start <= unit.temporal.t_event < end] == [units[1].id]
    entity_key = units[0].system_metadata["schema_entity_key"]
    entity = TemporalEntityAssembler().assemble(entity_key, units)
    matches = entity.values_in_range(start, end)
    entries = [entry for timeline in matches.values() for entry in timeline]
    assert [entry.unit_id for entry in entries] == [units[1].id]
    assert entries[0].event_precision is EventTimePrecision.DAY
    assert (entries[0].event_start, entries[0].event_end) == (start, end)
    for text in ("May 21, 2026", "21 May 2026"):
        assert parse_time(text) == (None, None)
        plan = resolve_temporal_query(None, ParsedQuery(raw=text), auto_enabled=True)
        assert plan.precision is EventTimePrecision.DAY
        assert (plan.query.event_from, plan.query.event_to) == (start, end)
        selected = entity.select(plan.query)
        assert [entry.unit_id for group in selected.values() for entry in group] == [units[1].id]


@pytest.mark.parametrize(
    ("offset", "stamp", "expected"),
    [
        (8, "2026-12-07T20:00:00Z", "2026-12-08"),
        (-5, "2026-12-09T02:00:00Z", "2026-12-08"),
        (-5, "2026-12-08T04:00:00+08:00", "2026-12-08"),
    ],
)
def test_schema_today_uses_source_calendar_for_prompt_and_validation(
    offset, stamp, expected,
):
    zone = timezone(timedelta(hours=offset))

    class LocalClock(datetime):
        def astimezone(self, tz=None):
            return super().astimezone(tz or zone)

    source = _dated_source("today", expected, "今天去了医院")
    original = LocalClock.fromisoformat(stamp)
    source.temporal.t_message = original
    response = json.loads(_property_response("u1", property_name="default_property"))
    response["entities"][0]["properties"][0].update(
        value=f"On {expected} (今天), Alice visited hospital", time=expected,
    )
    llm = _CapturingResponseLLM(json.dumps(response))
    extractor = EntitySchemaExtractor(llm=llm, schema=_catalog(), validation_attempts=1)
    unit, = extractor.extract([source])
    assert f"[message_time={expected}]" in llm.messages[-1].content
    assert unit.temporal.t_event == datetime.fromisoformat(expected).astimezone(UTC)
    assert unit.temporal.t_message == original
    with pytest.raises(InvalidSchemaExtractionError):
        _extract_relative_property(
            [source], "On 2026-12-07 (今天), Alice visited hospital", "2026-12-07"
        )
