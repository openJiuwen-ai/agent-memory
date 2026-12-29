# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise Work and Cluster against the same authenticated EE document service."""

import asyncio
import json
import runpy
from contextlib import asynccontextmanager, closing
from dataclasses import asdict, replace
from datetime import date
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from jiuwen_memory.api import Dimension, Member, Scope
from jiuwen_memory.api.collective import COLLECTIVE_CONTEXT_HEADER
from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import AgentMemoryMemoryProvider
from jiuwen_memory_entry.core.config_loader import load_layer
from jiuwen_memory_entry.core.profiles import OFFLINE, load_config
from tests.support.whitebox import private

pytestmark = pytest.mark.integration
_EE = Path(__file__).resolve().parents[3] / "docker/jiuwenswarm-ee"
_KEY = "test-gateway"
_COORDS = {"project": "alice:default", "team": "alice:team"}
_SCHEDULE = "我今年年底要去杭州参加青屿项目评审会，议题是电池定价。"
_EXISTING = "我明天去苏州参加研讨会。"
_PREFERENCE = "写周报时以星辰计划开头，先写风险再写进度。"


@pytest.fixture(name="ee_service")
def _enterprise_service(tmp_path):
    """Use one isolated enterprise gateway and its document store."""
    layer = load_layer(str(_EE / "config.example.yml"))
    memory = layer["memory_api"]
    memory["markdown_store"]["default"]["params"]["root"] = str(tmp_path)
    memory["tokenizer"]["default"] = {"target": "whitespace"}
    params = memory["security"]["default"]["params"]
    params["authenticator"]["params"]["gateway_key"] = _KEY
    params["rate_limiter"] = {"target": "token_bucket", "params": {"capacity": 100}}
    server_class = runpy.run_path(str(_EE / "serve.py"))["EnterpriseHttpServer"]
    with closing(server_class.build(load_config([OFFLINE, layer]))) as server:
        server.gateway_key = _KEY
        server.portal_enabled = False
        with ThreadingHTTPServer(("127.0.0.1", 0), server.handler_cls()) as httpd:
            thread = Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01})
            thread.start()
            try:
                yield f"http://127.0.0.1:{httpd.server_port}", server.api
            finally:
                httpd.shutdown()
                thread.join(timeout=5)
                assert not thread.is_alive()


@asynccontextmanager
async def _provider(url, *, user="alice", bot="bot", agent="main_agent", source=None):
    team = source is not None
    provider = AgentMemoryMemoryProvider(
        base_url=url, api_key=_KEY, identity_org="org", identity_user=user,
        space=bot, agent_id=agent, managed_http=True, portal={"enabled": False},
        scene="team" if team else "agent", sidebar="work",
        project="alice:default" if team else "default",
        collective_coordinates=_COORDS if team else None,
        ordinary_project="default" if team else "",
        personal_daily_source=source,
    )
    try:
        await provider.initialize(scope_id="org", user_id=user, agent_id=agent, session_id="")
        private(private(provider, "_client"), "_http").headers.update({
            "X-Org-Id": "org", "X-Space-Id": bot,
            "X-Principal-Type": "user", "X-Principal-Id": user,
        })
        yield provider
    finally:
        await provider.shutdown()


async def _call(provider, tool, **args):
    result = json.loads(await provider.handle_tool_call(tool, args))
    assert result["success"], result
    return result


async def _register_owner(team):
    transport = private(private(team, "_client"), "_http")
    owner = Scope(org="org", space="bot", user="alice", agent="main_agent")
    for kind, key in _COORDS.items():
        result = await transport.post("/v1/init_collective_dimension", json={
            "dimension": asdict(Dimension("org", "bot", kind, key)),
            "members": [asdict(Member(owner))],
        })
        assert result.is_success, result.text
    return transport, owner


def test_work_and_cluster_share_only_the_owners_explicit_schedule_and_facts(ee_service):
    """Check both recall directions and the tenant, member and source boundaries."""
    url, _ = ee_service
    asyncio.run(_exercise_recall(url))


async def _exercise_recall(url):
    message = "请记住，" + _SCHEDULE
    async with _provider(url, source=lambda: message) as team, _provider(url) as work:
        await _register_owner(team)
        await _call(work, "agent_memory_conclude", conclusion=_PREFERENCE, project="default")
        assert _PREFERENCE in await team.prefetch("帮我写一份周报")
        hits = await _call(team, "team_memory_search", query="周报", target="project")
        assert _PREFERENCE in str(hits)
        shared = "团队内部联调日程"
        assert (await _call(team, "team_memory_write", kind="daily", content=shared))["written"]
        assert shared in str(await _call(team, "team_memory_search", query=shared))
        args = {"kind": "personal_daily", "content": message}
        assert (await _call(team, "team_memory_write", **args))["written"] == 1
        assert (await _call(team, "team_memory_write", **args))["written"] == 0
        assert message in await team.prefetch("会议安排")
        assert _SCHEDULE in str(await _call(team, "team_memory_search", query="青屿"))
        diary = await _call(
            team, "team_memory_read", target="project", name=f"{date.today()}.md",
        )
        assert shared in str(diary) and _SCHEDULE not in str(diary)
        forged = await team.handle_tool_call("team_memory_write", {**args, "content": "invented"})
        assert json.loads(forged)["success"] is False

    for identity in ({}, {"user": "bob"}, {"bot": "other"}, {"agent": "reviewer"}):
        async with _provider(url, **identity) as fresh:
            query = "我今年年底有什么会议安排？"
            prompt = await fresh.prefetch(query, project="default")
            search = await _call(fresh, "agent_memory_search", query="杭州", project="default")
            for text in (prompt, str(search)):
                assert (_SCHEDULE in text) == (not identity)
                assert shared not in text
            other = await _call(fresh, "agent_memory_search", query="杭州", project="elsewhere")
            assert _SCHEDULE not in str(other)
            assert shared not in str(await _call(
                fresh, "agent_memory_search", query=shared, project="default",
            ))


def test_personal_schedule_and_same_day_diary_edits(ee_service):
    """An ordinary diary with the same text must remain independently addressable."""
    asyncio.run(_exercise_schedules(*ee_service))


async def _exercise_schedules(url, api):
    message = "请记住，" + _EXISTING
    async with _provider(url, source=lambda: message) as team, _provider(url) as work:
        _, owner = await _register_owner(team)
        await _check_diary_collision(api, owner, team, work, message)


async def _check_diary_collision(api, owner, team, work, message):
    """Unmarked and other-project copies must not win the personal schedule dedup check."""
    commands = private(api, "_commands")
    anchor = f"[{date.today().isoformat()}]"
    ordinary = f"{anchor} {message}"
    schedule = f"{anchor} [个人日程] {message}"
    for text, metadata in (
        (ordinary, {"project": "default"}),
        (schedule, {"project": "", "personal_daily": "true"}),
        (schedule, {"project": "another", "personal_daily": "true"}),
        (f"{anchor} [个人日程] 普通日记样例", {"project": "default"}),
    ):
        unit, = await commands.write(
            text, owner, system_metadata={"memory_class": "daily_memory", **metadata},
        )
        assert unit.content == text
        assert unit.system_metadata["memory_class"] == "daily_memory"
    assert _EXISTING not in str(await _call(team, "team_memory_search", query="苏州"))
    assert "普通日记样例" not in str(await _call(team, "team_memory_search", query="普通日记样例"))
    saved = await _call(team, "team_memory_write", kind="personal_daily", content=message)
    assert saved["written"] == 1
    repeated = await _call(team, "team_memory_write", kind="personal_daily", content=message)
    assert repeated["written"] == 0
    assert _EXISTING in str(await _call(team, "team_memory_search", query="苏州"))
    assert _EXISTING in await team.prefetch("苏州")
    await _check_independent_diary_edits(work, team, ordinary, schedule)


async def _check_independent_diary_edits(work, team, ordinary, personal):
    """Editing and deleting a schedule must leave the same day's ordinary diary intact."""
    document = {"md_filename": f"{date.today()}.md", "project": "default"}
    before = await _call(work, "agent_memory_read_md_file", **document)
    matching = [block["memory"] for block in before["blocks"] if _EXISTING in block["memory"]]
    assert sorted(matching) == sorted([ordinary, personal])
    changed = personal.replace("苏州", "宁波")
    await _call(
        work, "agent_memory_edit_md_file", **document, old_text=personal, new_text=changed,
    )
    assert "宁波" in str(await _call(team, "team_memory_search", query="宁波"))
    assert _EXISTING not in str(await _call(team, "team_memory_search", query="苏州"))
    edited = await _call(work, "agent_memory_read_md_file", **document)
    target, = [block for block in edited["blocks"] if block["memory"] == changed]
    removed = await _call(
        work, "agent_memory_delete_md_file", **document, item_id=target["item_id"],
    )
    assert removed["count"] == 1
    after = await _call(work, "agent_memory_read_md_file", **document)
    assert ordinary in [block["memory"] for block in after["blocks"]]
    assert changed not in [block["memory"] for block in after["blocks"]]
    assert "宁波" not in str(await _call(team, "team_memory_search", query="宁波"))


def test_personal_schedule_write_contract_and_membership(ee_service):
    """Exercise the gateway and kernel without relying on tool-side checks."""
    url, _ = ee_service
    asyncio.run(_exercise_write_contract(url))


async def _exercise_write_contract(url):
    async with _provider(url, source=lambda: "") as team:
        transport, owner = await _register_owner(team)
        source = {"id": "tool", "role": "user", "text": "私人预约"}
        metadata = {"record_kind": "personal_daily", "infer": False, "sources": [source]}

        async def write(status, *, scope=owner, coordinates=None, **updates):
            if coordinates is None:
                coordinates = _COORDS.copy()
            response = await transport.post(
                "/v1/add", headers={COLLECTIVE_CONTEXT_HEADER: json.dumps(coordinates)},
                json={
                    "scope": asdict(scope), "content": "",
                    "system_metadata": {**metadata, **updates},
                },
            )
            assert response.status_code == status, response.text
            return response.json()

        await write(403, scope=replace(owner, agent="reviewer"))
        await write(403, scope=replace(owner, session="private"))
        await write(403, coordinates={**_COORDS, "project": "bob:default"})
        await write(403, coordinates={**_COORDS, "project": "alice:unjoined"})
        await write(403, coordinates={**_COORDS, "team": "alice:unjoined"})
        await write(400, sources=[{**source, "role": "assistant"}])
        await write(400, sources=[source, {**source, "id": "second"}])
        selection = {"question": "何时？", "description": "明天"}
        await write(400, sources=[{**source, "selection": selection}])
        await write(400, shareable=True)
        await write(400, shareable=False)
        await write(400, infer=True)
        await write(400, project="elsewhere")
        await write(400, record_kind="private")

        record, = await write(200)
        stored = await transport.post("/v1/get", json={
            "scope": asdict(owner), "unit_id": record["id"],
        })
        assert stored.is_success, stored.text
        _check_owner_metadata(stored.json()["system_metadata"])

        result = await transport.post("/v1/remove_collective_members", json={
            "dimension": asdict(Dimension("org", "bot", "team", _COORDS["team"])),
            "targets": [asdict(owner)],
        })
        assert result.is_success, result.text
        await write(403)


def _check_owner_metadata(metadata):
    assert metadata["project"] == "default"
    assert metadata["memory_class"] == "daily_memory"
    assert metadata["personal_daily"] == "true"
    assert metadata["author_principal"] == "user:alice"
    assert metadata["author_agent"] == "main_agent"
    assert not {"team", "group", "shareable", "collective_destination"} & metadata.keys()
    assert not any(key.startswith("collective_parent_") for key in metadata)
