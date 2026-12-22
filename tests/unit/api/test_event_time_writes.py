"""Explicit event_time across batch, background ingest and verbatim publication."""

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from jiuwen_memory.api import (
    BatchWriteItem,
    Context,
    MemoryPatch,
    Modality,
    Scope,
    UpdateMode,
    assemble_runtime,
)
from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.security import internal_context
from jiuwen_memory.common.security.basic_sec.types import Role
from jiuwen_memory.control.engine_impl.agent_engine import AgentEngine
from jiuwen_memory.control.engine_impl.cloud_engine import CloudEngine
from jiuwen_memory.control.engine_impl.in_memory_engine import InMemoryEngine
from jiuwen_memory.control.types import SpaceSpec
from jiuwen_memory.retrieval.query_parser_impl import time_parse
from tests.support.scoped_authenticator import ScopedAuthenticator

pytestmark = pytest.mark.unit

EVENT_TIME = datetime(2024, 2, 3, 12, tzinfo=UTC)
OTHER_TIME = datetime(2023, 1, 1, tzinfo=UTC)
NAIVE_TIME = datetime(2024, 2, 3, 12)


def _security(actor, role=Role.USER):
    return internal_context(ScopedAuthenticator(actor, role=role))


@pytest.fixture
def env(tmp_path):
    config = yaml.safe_load(Path("examples/role_memory/server.yaml").read_text())
    for name, spec in config["kv_store"].items():
        spec["params"]["db_path"] = str(tmp_path / f"{name}.db")
    config["permission"]["default"]["params"]["db_path"] = str(tmp_path / "permissions.db")
    runtime = assemble_runtime(config=config)
    project = Scope(org="demo", space="role-project")
    owner = Scope(org="demo", user="owner")
    runtime.api.create_space(
        SpaceSpec(org="demo", space="role-project", owner=owner),
        security=_security(Scope(org="demo", user="ops"), Role.ADMIN),
    )
    yield runtime.api, project, _security(owner)
    runtime.close()


def test_batch_item_event_time_overrides_batch_default(env):
    api, project, security = env
    result = api.batch_add(
        [
            BatchWriteItem(content="uses default"),
            BatchWriteItem(content="uses own", event_time=OTHER_TIME),
        ],
        project,
        security=security,
        event_time=EVENT_TIME,
    )
    actual_times = [outcome.units[0].temporal.t_event for outcome in result.outcomes]
    assert actual_times == [EVENT_TIME, OTHER_TIME]


def test_search_bare_month_excludes_other_month(env):
    api, project, security = env
    august, september = api.batch_add(
        [
            BatchWriteItem(content="8月活动 团建 徒步", system_metadata={"infer": False}),
            BatchWriteItem(content="9月活动 体检 运动", system_metadata={"infer": False}),
        ],
        project,
        security=security,
    ).outcomes
    august_unit = august.units[0]
    september_unit = september.units[0]
    local_event = august_unit.temporal.t_event.astimezone()
    assert (local_event.month, local_event.day) == (8, 1)
    local_event = september_unit.temporal.t_event.astimezone()
    assert (local_event.month, local_event.day) == (9, 1)

    result = api.search("8月活动", Context(project), security=security)
    assert {item.unit_id for item in result.items} == {august_unit.id}


@pytest.mark.parametrize(
    ("content", "query", "day"),
    [
        ("8月龄宝宝于9月12日体检", "9月12日体检", 12),
        ("9月12日宝宝满8月龄体检", "8月龄体检", 12),
        ("2025-2月 29，2026年9月7日团建", "2026年9月7日团建", 7),
    ],
)
def test_search_skips_non_calendar_months(env, content, query, day):
    api, project, security = env
    result = api.batch_add(
        [BatchWriteItem(content=content, system_metadata={"infer": False})],
        project,
        security=security,
    )
    unit = result.outcomes[0].units[0]
    local_event = unit.temporal.t_event.astimezone()
    assert (local_event.month, local_event.day) == (9, day)
    hits = api.search(query, Context(project), security=security)
    assert {item.unit_id for item in hits.items} == {unit.id}


def test_batch_event_time_is_independent_of_message_time(env):
    api, project, security = env
    result = api.batch_add(
        [BatchWriteItem(content="x", occurred_at=OTHER_TIME, event_time=EVENT_TIME)],
        project,
        security=security,
    )
    temporal = result.outcomes[0].units[0].temporal
    assert temporal.t_event == EVENT_TIME
    assert temporal.t_message == OTHER_TIME


def test_batch_rejects_naive_item_without_failing_other_items(env):
    api, project, security = env
    result = api.batch_add(
        [BatchWriteItem(content="bad", event_time=NAIVE_TIME), BatchWriteItem(content="good")],
        project,
        security=security,
    )
    assert result.outcomes[0].error_type == "ValidationError"
    assert result.outcomes[1].units, "one invalid item must not fail the batch"


@pytest.mark.parametrize("value", [NAIVE_TIME, "2024-02-03T12:00:00+00:00"])
def test_batch_rejects_invalid_default_event_time(env, value):
    api, project, security = env
    with pytest.raises(ValidationError, match="event_time"):
        api.batch_add([BatchWriteItem(content="x")], project, security=security, event_time=value)


@pytest.mark.parametrize("engine", [AgentEngine, CloudEngine, InMemoryEngine])
def test_engine_batch_write_forwards_event_time(engine):
    stub = Mock(write=AsyncMock(return_value=[]))
    item = BatchWriteItem(content="x", scope=Scope(org="o"), event_time=EVENT_TIME)
    asyncio.run(engine.batch_write(stub, [item]))
    assert stub.write.await_args.kwargs["event_time"] == EVENT_TIME


def test_submit_ingest_rejects_naive_event_time_before_enqueue(env, monkeypatch):
    api, project, security = env
    submit = Mock()
    # White-box fixture/fault injection; do not expose a production test API.
    # pylint: disable-next=protected-access
    monkeypatch.setattr(api._ingest_jobs, "submit", submit)
    with pytest.raises(ValidationError, match="event_time"):
        api.submit_ingest(
            "x", project, Modality.TEXT, security=security,
            payload_id="p", source_ref="file:///x", event_time=NAIVE_TIME,
        )
    submit.assert_not_called()


def test_submit_ingest_passes_event_time_to_background_add(env, monkeypatch):
    api, project, security = env
    submit = Mock()
    # White-box fixture/fault injection; do not expose a production test API.
    # pylint: disable-next=protected-access
    monkeypatch.setattr(api._ingest_jobs, "submit", submit)
    api.submit_ingest(
        "x", project, Modality.TEXT, security=security,
        payload_id="p", source_ref="file:///x", event_time=EVENT_TIME,
    )
    units = submit.call_args.kwargs["task"]()
    assert units[0].temporal.t_event == EVENT_TIME


@pytest.mark.parametrize("text", ["去年（8月）杭州团建", "去年：8月杭州团建"])
def test_relative_month_punctuation_does_not_assign_current_year(env, text):
    api, project, security = env
    result = api.batch_add(
        [BatchWriteItem(content=text, system_metadata={"infer": False})],
        project,
        security=security,
    )
    unit = result.outcomes[0].units[0]
    assert unit.temporal.t_event is None
    for query in (text, "去年8月杭州团建"):
        hits = api.search(query, Context(project), security=security)
        assert unit.id in {item.unit_id for item in hits.items}


def test_month_after_invalid_month_filters_unrelated_search(env):
    api, project, security = env
    result = api.batch_add(
        [BatchWriteItem(content="2026年13月，8月活动", system_metadata={"infer": False})],
        project,
        security=security,
    )
    unit = result.outcomes[0].units[0]
    assert unit.temporal.t_event.astimezone().month == 8
    hits = api.search("9月活动", Context(project), security=security)
    assert unit.id not in {item.unit_id for item in hits.items}


@pytest.mark.parametrize("hour", [4, 12])
def test_search_relative_day_uses_local_calendar(env, monkeypatch, hour):
    api, project, security = env
    local_zone = timezone(timedelta(hours=8))
    clock_utc = datetime(2026, 12, 8, hour, 3, tzinfo=local_zone).astimezone(UTC)

    class LocalClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(clock_utc.timestamp(), tz or local_zone)

        def astimezone(self, tz=None):
            value = self.replace(tzinfo=local_zone) if self.tzinfo is None else self
            return datetime.astimezone(value, tz or local_zone)

    monkeypatch.setattr(time_parse, "datetime", LocalClock)
    dates = [
        datetime(2026, 12, 7, tzinfo=UTC),
        datetime(2026, 12, 8, tzinfo=UTC),
        datetime(2026, 12, 8, 16, tzinfo=UTC),
    ]
    outcomes = api.batch_add(
        [
            BatchWriteItem(
                content=f"meal record {index}", system_metadata={"infer": False}, event_time=stamp,
            )
            for index, stamp in enumerate(dates)
        ],
        project,
        security=security,
    ).outcomes

    for day_word, expected in (("今天", 1), ("昨天", 0)):
        result = api.search(f"{day_word} meal record", Context(project), security=security)
        assert {item.unit_id for item in result.items} == {outcomes[expected].units[0].id}


@pytest.mark.parametrize("day", ["1949-10-01", "1970-01-01"])
def test_pre_epoch_date_write_and_search(env, day):
    api, project, security = env
    content = f"{day} 历史纪念活动"
    result = api.batch_add(
        [BatchWriteItem(content=content, system_metadata={"infer": False})],
        project,
        security=security,
    )
    unit = result.outcomes[0].units[0]
    start, end = time_parse.parse_time(content)
    assert start == unit.temporal.t_event < end
    hits = api.search(content, Context(project), security=security)
    assert {item.unit_id for item in hits.items} == {unit.id}


def test_update_overwrite_rederives_event_time_from_new_content(env):
    api, project, security = env
    unit = api.batch_add(
        [BatchWriteItem(content="项目deadline是6月", system_metadata={"infer": False})],
        project,
        security=security,
    ).outcomes[0].units[0]
    assert unit.temporal.t_event.astimezone().month == 6

    updated = api.update(
        unit.id,
        project,
        MemoryPatch(content="项目deadline改为8月", mode=UpdateMode.OVERWRITE),
        security=security,
    )
    assert updated.id == unit.id
    assert updated.temporal.t_event.astimezone().month == 8, (
        "OVERWRITE 改写月份后 t_event 应随新内容重推导"
    )
    august = api.search("8月", Context(project), security=security)
    assert {item.unit_id for item in august.items} == {unit.id}, "按新月份查询应命中改期后的条目"
    june = api.search("6月", Context(project), security=security)
    assert unit.id not in {item.unit_id for item in june.items}, (
        "按旧月份查询不应再命中改期后的条目"
    )


@pytest.mark.parametrize("mode", [UpdateMode.OVERWRITE, UpdateMode.SUPERSEDE])
def test_update_keeps_explicit_event_time_when_content_mentions_date(env, mode):
    api, project, security = env
    unit = api.batch_add(
        [
            BatchWriteItem(
                content="会议讨论8月项目",
                event_time=EVENT_TIME,
                system_metadata={"infer": False},
            )
        ],
        project,
        security=security,
    ).outcomes[0].units[0]
    assert unit.temporal.t_event == EVENT_TIME

    updated = api.update(
        unit.id,
        project,
        MemoryPatch(content="会议讨论8月项目计划", mode=mode),
        security=security,
    )
    assert updated.temporal.t_event == EVENT_TIME, "显式 event_time 不应被正文日期覆盖"
