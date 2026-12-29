# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the Work tool contract without starting an EE service or model."""

import asyncio
import json
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from jiuwen_memory.api import Scope
from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import AgentMemoryMemoryProvider
from jiuwen_memory_adapter.jiuwenswarm.memory_scene import MemorySceneContext
from jiuwen_memory_adapter.jiuwenswarm.team_memory import TeamMemoryScene

pytestmark = pytest.mark.unit
_COORDS = {"project": "a%2Fb%40org:repo", "team": "a%2Fb%40org:team"}
_OWNER = Scope(user="a/b@org", agent="main_agent")
_PLAN = "我明天去苏州参加研讨会。"
_SCENE = TeamMemoryScene(_COORDS["project"])


def _context(message):
    client = SimpleNamespace(
        add=AsyncMock(return_value=SimpleNamespace(written=1)),
        ordinary_request=Mock(side_effect=nullcontext),
        search=AsyncMock(return_value=[]), read_md_file=AsyncMock(return_value=[]),
    )
    return MemorySceneContext(
        client=client, scope=_OWNER, prepare=str, video_enabled=lambda: False,
        continuity_enabled=False, continuity_mode="", sidebar="work", collective=_COORDS,
        ordinary_project="repo", personal_daily_source=lambda: message,
    )


def _write(context, content):
    return _SCENE.handle_tool_call(
        context, "team_memory_write", {"kind": "personal_daily", "content": content},
    )


def _schema(tools):
    return next(tool for tool in tools if tool["name"] == "team_memory_write")


def _kinds(schema):
    return schema["parameters"]["properties"]["kind"]["enum"]


@pytest.mark.parametrize("message", [
    "请记住，我明天需要参加评审",
    "请记住，我明天去不来梅参加会议",
    "请记住，我明天下午三点和客户开会。",
    "记录仪培训我明天参加，帮我记一下。",
    "我明天有一场评审，麻烦帮我记一下。",
    "帮忙记一下：下周三下午两点是我的牙医复诊。",
    "Remember that I will attend the project review tomorrow.",
    "J’ai rendez-vous chez le médecin mardi. Note-le pour moi.",
])
def test_selected_schedule_keeps_the_whole_statement(message):
    context = _context(message)
    assert json.loads(asyncio.run(_write(context, message)))["written"] == 1
    metadata = context.client.add.await_args.kwargs["system_metadata"]
    assert metadata["sources"] == [{"id": "tool", "role": "user", "text": message}]


@pytest.mark.parametrize(("message", "excerpt"), [
    ("", _PLAN),
    (None, _PLAN),
    ("请记住，" + _PLAN, _PLAN),
    ("Remember that I will attend tomorrow.", "I will attend tomorrow."),
    ("小王明天去杭州参加评审会，我不参加。", "明天去杭州参加评审会"),
    ("请记住，我在杭州的同事明天去苏州开会。", "明天去苏州开会。"),
    ("请记住，我要求小王明天去杭州参会。", "明天去杭州参会。"),
    ("请记住，我会提醒小王明天去杭州开会。", "我明天去杭州开会。"),
    ("请记住，我计划让小王明天去杭州参加评审。", "我计划明天去杭州参加评审。"),
    ("请记住，我明天去杭州开会。算了，别保存了。", "我明天去杭州开会。"),
    ("不要记住我明天去杭州开会的事情。", "我明天去杭州开会的事情。"),
    ("请记住，我取消了明天去杭州开会的安排。", "明天去杭州开会"),
    ("请记住，我明天去杭州的行程取消了。", "我明天去杭州的行程"),
    ("请记住，我明天的会议延期了。", "我明天的会议"),
    ("请记住，我的会议从明天改期到周五。", "我明天开会。"),
    ("请记住，我明天去苏州参加研讨会。", "我明天去苏州"),
    ("Remember that I won't attend tomorrow.", "attend tomorrow."),
])
def test_missing_or_edited_evidence_never_reaches_add(message, excerpt):
    context = _context(message)
    with pytest.raises(ValueError, match="entire current user message"):
        asyncio.run(_write(context, excerpt))
    context.client.add.assert_not_called()


@pytest.mark.parametrize("changes", [
    {"ordinary_project": "another"},
    *[{"ordinary_project": name, "collective": {**_COORDS, "project": "a%2Fb%40org:" + name}}
      for name in ("", "  ", " repo", ".", "..", "a/b", "a\\b", "a\0b")],
    {"collective": {**_COORDS, "project": "bob:repo"}},
    {"collective": {**_COORDS, "team": "bob:team"}},
    {"collective": {**_COORDS, "group": "group"}},
    {"scope": replace(_OWNER, agent="expert")},
    {"scope": replace(_OWNER, session="private")},
    {"sidebar": "code"},
    {"personal_daily_source": None},
    {"personal_daily_source": "not callable"},
])
def test_invalid_work_binding_disables_private_reads_and_writes(changes):
    context = replace(_context(_PLAN), **changes)
    assert "personal_daily" not in _kinds(_schema(_SCENE.get_tool_schemas(context)))
    assert "personal_daily" not in _SCENE.system_prompt(context)

    async def run():
        with pytest.raises(ValueError, match="Work owner"):
            await _write(context, _PLAN)
        await _SCENE.handle_tool_call(context, "team_memory_search", {"query": "trip"})
        await _SCENE.prefetch(context, "trip")

    asyncio.run(run())
    context.client.add.assert_not_called()
    context.client.ordinary_request.assert_not_called()
    assert context.client.search.await_count > 0  # Collective search still works.


def test_default_team_keeps_original_tool_contract():
    context = replace(_context(""), ordinary_project="", personal_daily_source=None)
    assert _kinds(_schema(_SCENE.get_tool_schemas(context))) == ["auto", "daily"]
    assert "personal_daily" not in _SCENE.system_prompt(context)
    assert "Use kind=daily" in _SCENE.system_prompt(context)


def test_registration_then_binding_to_an_encoded_owner_and_isolated_session(monkeypatch):
    provider = AgentMemoryMemoryProvider(
        scene="team", base_url="http://localhost", managed_http=True,
        identity_user=_OWNER.user, agent_id=_OWNER.agent, sidebar="work",
        project=_COORDS["project"], collective_coordinates=_COORDS,
        ordinary_project="repo", personal_daily_source=lambda: _PLAN,
    )
    client = _context(_PLAN).client
    client.is_unavailable = Mock(return_value=False)
    client.initialize = AsyncMock()
    client.close = AsyncMock()
    monkeypatch.setattr(provider, "_client", client)
    schema = _schema(provider.get_tool_schemas())
    assert "personal_daily" in _kinds(schema)
    assert "Apply relevant saved user preferences" in provider.system_prompt_block()
    for guidance in (provider.system_prompt_block(), schema["description"]):
        assert "personal_daily" in guidance
        assert "other people's plans" in guidance and "preferences" in guidance
        assert "cancelled plans" in guidance and "withdrawn request" in guidance
        assert "ask for confirmation" in guidance

    async def run():
        try:
            await provider.initialize(user_id=_OWNER.user, session_id="")
            assert _schema(provider.get_tool_schemas()) == schema
            assert "personal_daily" in provider.system_prompt_block()
            await provider.handle_tool_call("team_memory_search", {"query": "trip"})
            await provider.prefetch("trip")
            filters = [call.kwargs["filters"] or {} for call in client.search.await_args_list]
            projects = [
                f["system_metadata.project"] for f in filters if "system_metadata.project" in f
            ]
            assert projects == [{"eq": "repo"}, {"eq": "repo"}]
            await provider.initialize(user_id=_OWNER.user, session_id="isolated")
            assert "personal_daily" not in _kinds(_schema(provider.get_tool_schemas()))
            assert "personal_daily" not in provider.system_prompt_block()
        finally:
            await provider.shutdown()

    asyncio.run(run())
    client.close.assert_awaited_once()
