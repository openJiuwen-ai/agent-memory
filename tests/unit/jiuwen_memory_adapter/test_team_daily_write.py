# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit daily records persist without LLM extraction and retain collective isolation."""

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from jiuwen_memory.api import Context, PermissionDeniedError, Scope, ValidationError
from jiuwen_memory.api.collective import Dimension, Member, bind_collective_context
from jiuwen_memory.common.security.basic_sec.types import Role
from jiuwen_memory.common.type_def import MemoryUnit, Segment
from tests.unit.jiuwen_memory_adapter.test_agent_memory_provider_unit import (
    AgentMemoryMemoryProvider,
    _security_provider,
)
from tests.unit.jiuwen_memory_adapter.test_agent_memory_provider_unit import (
    _offline_in_process_config as _offline_in_process_config,
)
from tests.unit.jiuwen_memory_adapter.test_team_memory_provider import _initialized_team_provider

pytestmark = pytest.mark.unit


async def _team():
    actor = Scope(org="org", user="user")
    scope = Scope(org="org", user="user", agent="main_agent")
    coords = {"project": "repo", "team": "reviewers"}
    provider = AgentMemoryMemoryProvider(
        scene="team",
        project="repo",
        collective_coordinates=coords,
        security_provider=_security_provider(actor),
        portal={"enabled": False},
    )
    await provider.initialize(scope_id="org", user_id="user", agent_id="main_agent", session_id="")
    api = provider.runtime.api
    admin = _security_provider(Scope(org="org", user="admin"), role=Role.ADMIN)()
    for kind, key in coords.items():
        await asyncio.to_thread(
            api.init_collective_dimension,
            Dimension("org", "", kind, key),
            [Member(scope), Member(Scope(org="org", user="user", agent="manager"), "manager")],
            security=admin,
        )
    return provider, api, scope, bind_collective_context(_security_provider(actor)(), coords), admin


@pytest.mark.parametrize("text", ["今晚8点我们进行项目回归验证", "今天我们完成了项目回归验证"])
def test_daily_tool_persists_searches_and_deduplicates_without_extractor(tmp_path, text):
    async def run():
        provider, api, scope, security, admin = await _team()
        try:
            with patch.object(
                api, "_collective_extractor", side_effect=AssertionError("LLM called")
            ):
                args = {"content": text, "kind": "daily"}
                result = json.loads(await provider.handle_tool_call("team_memory_write", args))
                assert result == {"success": True, "written": 1, "status": "written"}
                again = json.loads(await provider.handle_tool_call("team_memory_write", args))
                assert again == {"success": True, "written": 0, "status": "no_new_memory"}
            files = list((tmp_path / "memory/team_memory/projects/repo/daily_memory").glob("*.md"))
            assert len(files) == 1 and files[0].read_text(encoding="utf8").count(text) == 1
            today = datetime.now(UTC).astimezone().date().isoformat()
            assert f"[{today}] {text}" in files[0].read_text(
                encoding="utf8"
            ), "anchor must keep the same local calendar day as the daily file"
            read = json.loads(
                await provider.handle_tool_call(
                    "team_memory_read",
                    {
                        "target": "project",
                        "name": files[0].name,
                    },
                )
            )
            assert len(read["units"]) == 1 and text in read["units"][0]["content"]
            hits = json.loads(
                await provider.handle_tool_call("team_memory_search", {"query": text})
            )
            assert any(text in hit["content"] for hit in hits["hits"])
            assert text in await provider.prefetch(text)
            elsewhere = bind_collective_context(
                _security_provider(Scope(org="org", user="user"))(),
                {"project": "repo", "team": "other"},
            )
            assert not (
                await asyncio.to_thread(api.search, text, Context(scope), security=elsewhere)
            ).items
            await asyncio.to_thread(
                api.remove_collective_members,
                Dimension("org", "", "team", "reviewers"),
                [scope],
                security=admin,
            )
            denied = json.loads(
                await provider.handle_tool_call(
                    "team_memory_write",
                    {
                        "content": "明天9点项目发布",
                        "kind": "daily",
                    },
                )
            )
            assert denied["success"] is False
        finally:
            await provider.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("role", ["user", "agent", "assistant"])
def test_daily_api_preserves_observation_date_and_event_time(role):
    async def run():
        provider, api, scope, security, _admin = await _team()
        try:
            observed = datetime.fromisoformat("2026-12-07T21:00:00+08:00")
            event = datetime(2026, 12, 8, 12, tzinfo=UTC)
            with patch.object(
                api, "_collective_extractor", side_effect=AssertionError("LLM called")
            ):
                units = await api.add_async(
                    "",
                    scope,
                    security=security,
                    occurred_at=observed,
                    event_time=event,
                    system_metadata={
                        "infer": False,
                        "record_kind": "daily",
                        "shareable": True,
                        "sources": [{"id": "schedule", "role": role, "text": "明天项目发布"}],
                    },
                )
            [unit] = units
            assert unit.content == "[2026-12-07] 明天项目发布"
            assert unit.temporal.t_event == event
            assert unit.system_metadata["shareable"] is False
            assert unit.system_metadata["collective_destination"] == "project"
            assert unit.system_metadata["memory_class"] == "daily_memory"
            assert "record_kind" not in unit.system_metadata
        finally:
            await provider.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize(
    "metadata",
    [
        {"infer": True, "record_kind": "daily"},
        {"infer": False},
        {"infer": False, "record_kind": "team"},
        {"infer": False, "record_kind": "daily", "memory_class": "daily_memory"},
    ],
)
def test_daily_api_rejects_invalid_write_contract(metadata):
    async def run():
        provider, api, scope, security, _admin = await _team()
        try:
            with pytest.raises(ValidationError):
                await api.add_async(
                    "",
                    scope,
                    security=security,
                    system_metadata={
                        **metadata,
                        "sources": [{"id": "tool", "role": "assistant", "text": "daily"}],
                    },
                )
        finally:
            await provider.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("written", [0, 3])
def test_team_tool_reports_actual_count_including_zero(written):
    async def run():
        provider, client = await _initialized_team_provider()
        client.close = AsyncMock()
        client.add = AsyncMock(
            return_value=SimpleNamespace(item_id="id" if written else None, written=written)
        )
        try:
            response = json.loads(
                await provider.handle_tool_call("team_memory_write", {"content": "fact"})
            )
            assert response == {
                "success": True,
                "written": written,
                "status": "written" if written else "no_new_memory",
            }
        finally:
            await provider.shutdown()

    asyncio.run(run())


def test_team_tool_counts_all_actual_extracted_records():
    async def run():
        provider, api, _scope, _security, _admin = await _team()
        rules = (("project test rule", "project"), ("team release rule", "team"))
        candidates = [
            MemoryUnit(
                segments=[Segment(content=text)],
                system_metadata={"collective_destination": destination},
            )
            for text, destination in rules
        ]
        try:
            with patch.object(api, "_collective_extractor", return_value=candidates):
                response = json.loads(
                    await provider.handle_tool_call(
                        "team_memory_write",
                        {
                            "content": "confirmed reusable rules",
                        },
                    )
                )
            assert response == {"success": True, "written": 2, "status": "written"}
        finally:
            await provider.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize(
    "sources",
    [
        [17],
        [{"id": "x", "role": "user", "text": "daily", "selection": {}}],
        [{"id": "x", "role": "assistant", "text": "daily"}] * 2,
    ],
)
def test_explicit_daily_rejects_non_plain_or_multiple_sources(sources):
    async def run():
        provider, api, scope, security, _admin = await _team()
        try:
            with pytest.raises(ValidationError, match="one plain source"):
                await api.add_async(
                    "",
                    scope,
                    security=security,
                    system_metadata={
                        "infer": False,
                        "record_kind": "daily",
                        "sources": sources,
                    },
                )
        finally:
            await provider.shutdown()

    asyncio.run(run())


def test_explicit_daily_requires_bound_project_and_rejects_invalid_tool_kind():
    async def run():
        provider, api, scope, _security, _admin = await _team()
        try:
            security = bind_collective_context(
                _security_provider(Scope(org="org", user="user"))(), {"team": "reviewers"}
            )
            with pytest.raises(PermissionDeniedError, match="active membership"):
                await api.add_async(
                    "",
                    scope,
                    security=security,
                    system_metadata={
                        "infer": False,
                        "record_kind": "daily",
                        "sources": [{"id": "tool", "role": "assistant", "text": "daily"}],
                    },
                )
            invalid = json.loads(
                await provider.handle_tool_call(
                    "team_memory_write",
                    {
                        "content": "daily",
                        "kind": "unknown",
                    },
                )
            )
            assert invalid["success"] is False
        finally:
            await provider.shutdown()

    asyncio.run(run())
