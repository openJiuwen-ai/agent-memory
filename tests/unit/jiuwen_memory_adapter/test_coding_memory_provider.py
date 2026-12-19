# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Code tools bind projects; document and shadow persistence survive provider restart."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from jiuwen_memory_adapter.jiuwenswarm.coding_memory import TOOL_PREFIX

# Re-export the autouse fixture so pytest installs the offline SDK configuration.
from tests.unit.jiuwen_memory_adapter.test_agent_memory_provider_unit import (
    AgentMemoryMemoryProvider,
)
from tests.unit.jiuwen_memory_adapter.test_agent_memory_provider_unit import (
    _offline_in_process_config as _offline_in_process_config,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def code_provider(monkeypatch):
    provider = AgentMemoryMemoryProvider(scene="code", project="repo-a")
    client = SimpleNamespace(
        initialize=AsyncMock(),
        is_unavailable=lambda: False,
        search=AsyncMock(return_value=[{"content": "match", "score": 1}]),
        add=AsyncMock(return_value=SimpleNamespace(item_id="new")),
        batch_add=AsyncMock(return_value=SimpleNamespace(item_id="new")),
        read_md_file=AsyncMock(return_value=[]), edit_md_file=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        f"{AgentMemoryMemoryProvider.__module__}._build_client", lambda *args, **kwargs: client,
    )
    asyncio.run(provider.initialize(agent_id="coding-agent"))
    return provider, client


def test_code_tools_bind_project_and_report_actual_write_result(code_provider, monkeypatch):
    provider, client = code_provider
    video_enabled = Mock(return_value=True)
    monkeypatch.setattr(provider, "_video_tools_enabled", video_enabled)

    async def run():
        schemas = {tool["name"]: tool for tool in provider.get_tool_schemas()}
        assert set(schemas) == {
            TOOL_PREFIX + action for action in ("read", "write", "edit", "delete", "search")}
        assert all("project" not in tool["parameters"]["properties"] for tool in schemas.values())
        await provider.handle_tool_call(
            TOOL_PREFIX + "search", {"query": "fact", "project": "other"},
        )
        assert client.search.call_args.kwargs["filters"] == {
            "system_metadata.project": {"eq": "repo-a"},
            "system_metadata.memory_class": {"in": ["long_term_memory", "daily_memory"]}}
        for outcome, expected in [(None, {"success": False}),
                                  (SimpleNamespace(item_id=None), {"success": True}),
                                  (SimpleNamespace(item_id="new"), {"success": True})]:
            client.add.return_value = outcome
            result = json.loads(await provider.handle_tool_call(
                TOOL_PREFIX + "write", {"content": "fact", "project": "other"}))
            assert result["success"] is expected["success"]
            assert "stored" not in result and "item_id" not in result
            if outcome is None:
                assert "error" in result
            assert client.add.call_args.kwargs["system_metadata"] == {
                "infer": "true",
                "project": "repo-a",
                "pipeline": "document_fact",
                "source_app": "jiuwenswarm",
                "agent_label": "coding-agent",
            }
        for name in (
            "agent_memory_conclude", "agent_memory_video_submit", "agent_memory_video_status",
        ):
            result = json.loads(await provider.handle_tool_call(name, {}))
            assert "error" in result
        video_enabled.assert_not_called()

    asyncio.run(run())


def test_code_read_edit_allow_only_bound_document_basenames(code_provider):
    provider, client = code_provider

    async def run():
        await provider.handle_tool_call(TOOL_PREFIX + "read", {
            "md_filename": "USER.md", "project": "other", "offset": 2, "limit": 3})
        assert client.read_md_file.call_args.kwargs == {
            "project": "", "line_range": (2, 4),
        }
        await provider.handle_tool_call(TOOL_PREFIX + "edit", {
            "md_filename": "MEMORY.md", "old_text": "before", "new_text": "after"})
        assert client.edit_md_file.call_args.kwargs["project"] == "repo-a"
        for name in ("../USER.md", "other/MEMORY.md", "topic.md"):
            response = await provider.handle_tool_call(TOOL_PREFIX + "read", {"md_filename": name})
            assert "error" in json.loads(response)

    asyncio.run(run())


def test_prefetch_profile_search_fallback_and_background(code_provider):
    provider, client = code_provider

    async def run():
        async def read(filename, scope, **kw):
            return [{"content": "profile" if filename == "USER.md" else "fallback"}]
        client.read_md_file.side_effect = read
        assert "match" in await provider.prefetch("question")
        client.search.side_effect = TimeoutError()
        content = await provider.prefetch("question")
        assert "profile" in content and "fallback" in content
        client.search.reset_mock()
        for query, background in [("", False), ("heartbeat", True)]:
            assert "fallback" in await provider.prefetch(query, background=background)
            client.search.assert_not_called()
        await provider.sync_turn("user", "assistant", project="other")
        assert client.batch_add.call_args.kwargs["system_metadata"]["project"] == "repo-a"
        assert client.batch_add.call_args.args[0] == [
            {"content": "user", "system_metadata": {"message_role": "user"}},
            {"content": "assistant", "system_metadata": {"message_role": "assistant"}},
        ]

    asyncio.run(run())


@pytest.mark.parametrize("source", ["json", "yaml", "inline", "empty-inline", "default"])
@pytest.mark.parametrize("document_mode", [False, "false", True, "true"])
def test_document_profiles_follow_effective_scene_configuration(
    tmp_path, monkeypatch, source, document_mode,
):
    config = {"globals": {"write_document": document_mode, "custom_option": "kept"}}
    path = tmp_path / f"config.{source}"
    path.write_text(json.dumps(config) if source != "yaml" else yaml.safe_dump(config))
    options = {"config_path": str(path)} if source != "default" else {}
    if source == "inline":
        options["config_dict"] = config
    if source == "empty-inline":
        options["config_dict"] = {}
    expected = {"builtin": True} if source in {"inline", "default"} else {}
    if source != "default":
        expected["custom_option"] = "kept"
    module = AgentMemoryMemoryProvider.__module__
    monkeypatch.setattr(f"{module}._agent_default_config",
                        lambda: {"globals": {"builtin": True, "write_document": document_mode}})
    assemble = Mock(return_value=SimpleNamespace(api=object(), start_background=AsyncMock()))
    monkeypatch.setattr(f"{module}.assemble_runtime", assemble)
    for scene in ("agent", "code", "team"):
        # This unit test isolates configuration assembly from the optional Portal.
        coordinates = {"project": "repo", "team": "test-team"} if scene == "team" else None
        provider = AgentMemoryMemoryProvider(
            scene=scene, project="repo", security_provider=lambda: None,
            collective_coordinates=coordinates, portal={"enabled": False}, **options,
        )
        asyncio.run(provider.initialize(session_id=""))
        assembled = assemble.call_args.kwargs["config"]
        effective_mode = document_mode if scene == "agent" else True
        assert assembled["globals"] == {**expected, "write_document": effective_mode}
        if effective_mode in {False, "false"}:
            assert "pipeline" not in assembled
            assert "dedup" not in assembled
        else:
            assert assembled["pipeline"]["default"]["params"]["profiles"]
            assert assembled["extractor"]["collective_turn"]["target"] == "team_llm"
    assert config["globals"]["write_document"] == document_mode


def test_coding_search_propagates_errors_and_prefetch_enforces_tail_budget():
    from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import AgentMemoryClientError

    async def run():
        provider = AgentMemoryMemoryProvider(scene="code", project="repo-a")

        async def _boom(*_args, **_kwargs):
            raise AgentMemoryClientError("search backend unavailable")

        async def _read(filename, _scope, **_kwargs):
            items = [{"content": f"{filename}-{i}"} for i in range(25)]
            items.append({"content": "oversized-" + ("x" * 2050)})
            items.append({"content": "secret-item", "is_credential": True})
            return items

        client = SimpleNamespace(
            initialize=AsyncMock(),
            is_unavailable=lambda: False,
            search=AsyncMock(side_effect=_boom),
            add=AsyncMock(),
            batch_add=AsyncMock(),
            read_md_file=AsyncMock(side_effect=_read),
            edit_md_file=AsyncMock(return_value=[]),
        )
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                f"{AgentMemoryMemoryProvider.__module__}._build_client",
                lambda *args, **kwargs: client,
            )
            await provider.initialize()

        search_err = json.loads(await provider.handle_tool_call(
            TOOL_PREFIX + "search", {"query": "architecture"},
        ))
        assert search_err == {"success": False, "error": "search backend unavailable"}

        prefetched = await provider.prefetch("architecture")
        lines = set(prefetched.splitlines())
        assert "USER.md-24" in lines and "USER.md-5" in lines
        assert "USER.md-0" not in lines
        assert "MEMORY.md-24" in lines and "MEMORY.md-5" in lines
        assert "MEMORY.md-0" not in lines
        assert "oversized-" not in prefetched
        assert "secret-item" not in prefetched

        schemas = {s["name"]: s["description"] for s in provider.get_tool_schemas()}
        assert "ONLY when the user explicitly asks" in schemas[TOOL_PREFIX + "write"]
        assert "ONLY when the user explicitly asks" in schemas[TOOL_PREFIX + "edit"]
        prompt = provider.system_prompt_block()
        assert "ONLY when the user explicitly asks" in prompt
        assert "empty extraction or errors" not in prompt

    asyncio.run(run())
