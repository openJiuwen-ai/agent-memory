# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AgentMemoryMemoryProvider 单元测试：信封剥离 / 召回过滤 / scope 映射 / SDK 链路。

契约依据：``jiuwen_memory_adapter/jiuwenswarm/jiuwen_memory_rail_design.md`` §6.2。
HTTP 模式对真实服务的契约测试见
``tests/integration/jiuwen_memory_adapter/``。

部署形态：jiuwenswarm 宿主把 ``jiuwen_memory_adapter/jiuwenswarm`` 放进
PYTHONPATH，provider 以**顶层模块**被 import（``agent_memory_provider``）——测试
按同一形态装配 sys.path，保证被测的就是部署时执行的那份模块身份。
"""

# Pytest 类只用于分组，测试方法按 pytest 约定保留实例形态。
# pylint: disable=add-staticmethod-or-classmethod-decorator
# 测试直取 provider/client 受保护成员（_prepare / _scope_payload / _client）以断言内部接线行为。
# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
# 前置 sys.path 对齐部署形态的顶层模块 import（详见下方 _ADAPTER_DIR 说明）。

from __future__ import annotations

import asyncio
import json
import re
import sys
import threading
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from jiuwen_memory.api import (
    ConflictError,
    Context,
    Modality,
    Surface,
    ValidationError,
    build_dev_authenticator,
    internal_context,
)
from jiuwen_memory.api import Scope as ApiScope
from jiuwen_memory.api import normalize as normalize_filters
from jiuwen_memory.common.normalizer.normalizer_impl.video_normalizer import VideoNormalizer
from jiuwen_memory.common.security import new_request_context
from jiuwen_memory.common.security.types import AuthContext, Role
from jiuwen_memory.common.type_def.filter import FilterLogic
from jiuwen_memory.construction.extractor_impl.agent_llm_extractor import AgentLlmExtractor
from tests.support.whitebox import private, private_method

# 本文件 -> tests/unit/jiuwen_memory_adapter -> tests/unit -> tests -> 仓库根
# append（而非 insert(0)）：避免模块重名告警；adapter 作为顶层模块 agent_memory_provider
# 被加载，仓库内无同名包冲突，尾部追加即命中（参照 test_jiuwenswarm_access.py）。
_REPO_ROOT = Path(__file__).resolve().parents[3]
_ADAPTER_DIR = _REPO_ROOT / "jiuwen_memory_adapter" / "jiuwenswarm"
if _ADAPTER_DIR.is_dir() and str(_ADAPTER_DIR) not in sys.path:
    sys.path.append(str(_ADAPTER_DIR))

# ruff: noqa: E402
# pylint: disable=wrong-import-order  # 顶层模块须晚于 sys.path.append，无法按 first/third-party 排序
from agent_memory_provider import (
    AgentMemoryClientError,
    AgentMemoryMemoryProvider,
    _HttpClient,
    _InProcessClient,
    _merge_prefetch_lines,
    _recall_filters,
    _tail_within_budget,
)

pytestmark = pytest.mark.unit


class _DelegatingClient:
    """Forward client operations without inheriting its concrete type."""

    def __init__(self, client: _InProcessClient) -> None:
        self._client = client

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


class _EnglishLikeValue:
    """Compare equal to the English language code."""

    def __eq__(self, other: object) -> bool:
        return isinstance(other, str) and other == "en"


@pytest.mark.parametrize("language", ["fr", False, ["en"], _EnglishLikeValue()])
def test_provider_rejects_unsupported_portal_language(language):
    """Check type validation before matching supported language codes."""
    with pytest.raises(ValueError, match="Portal language"):
        AgentMemoryMemoryProvider(portal={"language": language})


@pytest.mark.parametrize("extension", ["json", "yaml"])
def test_sdk_config_path_preserves_literal_prompt(tmp_path, monkeypatch, extension):
    monkeypatch.delenv("PORTAL_TEST_PLACEHOLDER", raising=False)
    prompt = "literal ${PORTAL_TEST_PLACEHOLDER}"
    path = tmp_path / f"config.{extension}"
    # JSON syntax is accepted by YAML as well.
    path.write_text(json.dumps({"prompts": {"extract": {"fact": prompt}}}), encoding="utf-8")
    client = _InProcessClient(
        str(path),
        security_provider=_security_provider(ApiScope(org="local", user="developer")),
    )
    try:
        assert client.runtime._kernel.config_source.fetch("prompts.extract.fact") == prompt
    finally:
        asyncio.run(client.close())


def test_sdk_kv_configuration_uses_only_the_loaded_config_file(tmp_path):
    config = {"llm": {"default": {"target": "echo", "params": {"llm_model": "before"}}}}
    path = tmp_path / "memory.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    auth = build_dev_authenticator()

    def security():
        return internal_context(auth)

    client = _InProcessClient(str(path), security_provider=security)
    try:
        assert client.portal_location is None
        result = client.runtime.configuration.save(
            0, {"llm.default.params.llm_model": "after"}, security=security(),
        )
        assert result == {"version": 1, "applied": True}
    finally:
        asyncio.run(client.close())

    restarted = _InProcessClient(str(path), security_provider=security)
    try:
        assert restarted.runtime._kernel.config_source.fetch("llm.model") == "after"
    finally:
        asyncio.run(restarted.close())

    from_dict = _InProcessClient(str(path), config_dict=config, security_provider=security)
    try:
        assert from_dict.runtime.configuration is None
        assert from_dict.runtime._kernel.config_source.fetch("llm.model") == "before"
    finally:
        asyncio.run(from_dict.close())


def _security_provider(actor: ApiScope, *, role: Role = Role.USER):
    """测试用可信 security provider：模拟已完成认证的 composition root。

    mem2.0 起进程内模式不从业务 scope 自述身份——actor 只能由注入的可信 provider
    产出（生产等价物是 API Key / Trusted Gateway 的认证结论）。返回的 callable
    每次调用给出同一份已认证上下文，与业务 target 无关。
    """
    context = new_request_context(
        AuthContext(
            actor=actor,
            role=role,
            credential_type="internal",
            auth_method="internal",
            authenticated_at=datetime.now(UTC),
        ),
        surface=Surface.INTERNAL,
    )
    return lambda: context


@pytest.fixture(autouse=True)
def _offline_in_process_config(tmp_path, monkeypatch):
    """TestSdkMode 走进程内默认装配 ``_agent_default_config()``——生产字面量连真实
    deepseek LLM / siliconflow embedder / 远端 ES，且 md root 写真实磁盘
    ``e:/02_memory/agent-memory/_md_store``。测试环境无 LLM 凭证会令 search 的
    query_parser 抛 OpenAIError，且会污染生产 md 目录。换全离线栈跑通：

    - ``llm`` → echo（回显桩，无网络；query 改写=原文）
    - ``extractor`` → keyword（离线抽取：chunk 提升 SEMANTIC，不调 LLM——conclude
      现走 infer=true 同步抽取，echo LLM 回显非 JSON 会被 agent_llm extractor
      re-raise，故把 extractor 一并换成无 LLM 依赖的 keyword）
    - ``embedder`` → hashing（确定性 hash 词袋向量，dim=64，与 globals 对齐）
    - ``fulltext_store`` → memory（不连远端 ES；document 模式召回走 shadow FTS5）
    - ``markdown_store`` root → tmp_path（隔离写盘，不污染生产 md 目录）
    - ``watch_document`` → False（不起文件监听线程，避免测试后残留）
    - ``video_archive`` → False（视频为模拟数据，不调用 FFmpeg；真实归档由集成测试覆盖）

    仅影响实际 ``initialize`` SDK client 的 TestSdkMode；TestPrepareEnvelope /
    TestRecallFilters / TestHttpScopePayload / TestAvailability 不装配 client，
    不受影响。
    """
    import agent_memory_provider as _amp

    for name in (
        "JIUWEN_MEMORY_VIDEO_ROOTS", "JIUWEN_MEMORY_VIDEO_JOB_DB", "ASR_API_BASE",
        "ASR_MODEL_NAME", "ASR_API_KEY", "VIDEO_API_BASE", "VIDEO_MODEL_NAME", "VIDEO_API_KEY",
        "JIUWEN_MEMORY_EXPERIENCE_AUTHOR_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path / "swarm"))
    _orig = _amp._agent_default_config

    def _offline(*, experience_space: str = "") -> dict:
        cfg = _orig(experience_space=experience_space)
        cfg["globals"]["embedder_dim"] = 64
        cfg["globals"]["watch_document"] = False
        cfg["globals"]["video_archive"] = False
        cfg["llm"]["default"] = "echo"
        cfg["extractor"].update(default="keyword", document_fact="keyword")
        cfg["tokenizer"] = {"default": {"target": "whitespace"}}
        cfg["shadow_index"]["default"]["params"]["tokenizer"] = "default"
        cfg["embedder"] = {"default": {"target": "hashing", "params": {"tokenizer": "default"}}}
        cfg["fulltext_store"] = {"default": {"target": "memory"}}
        cfg["markdown_store"] = {"default": {"target": "local", "params": {"root": str(tmp_path)}}}
        return cfg

    monkeypatch.setattr(_amp, "_agent_default_config", _offline)
    # 保留 SDK 的托管配置和真实读写。直接禁用 Portal 会同时关闭配置管理。
    # Portal 进程与会话生命周期由 tests/integration/portal/ 单独覆盖。
    monkeypatch.setattr(AgentMemoryMemoryProvider, "_start_portal", AsyncMock(return_value=None))
    yield


ENVELOPE_ZH = '你收到一条消息：\n{"source": "tui", "content": "记住常用语言是 Python"}'
ENVELOPE_EN = 'You receive a new message:\n{"source": "tui", "content": "remember dark theme"}'


@pytest.mark.usefixtures("_offline_in_process_config")
def test_user_profile_dreaming_merges_scoped_history_and_manual_editor(tmp_path, monkeypatch):
    from jiuwen_memory.common.errors import PermissionDeniedError
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
    from jiuwen_memory.common.type_def import MemoryUnit, Segment
    from jiuwen_memory.construction import EvolveMode
    from jiuwen_memory.control.types import Channel
    from jiuwen_memory.storage.markdown_impl import profile_document
    from jiuwen_memory.storage.types import TextQuery
    from jiuwen_memory.storage.watchdog_impl.local_watchdog import LocalWatchdog

    scope = ApiScope(org="__default__", user="__default__")
    auth = new_request_context(
        AuthContext(actor=scope, role=Role.USER, authenticated_at=datetime.now(UTC)),
        surface=Surface.INTERNAL,
    )
    prompts = []

    def summarize(_model, messages, **_options):
        request = json.loads(messages[-1].content)
        if "未来仍值得查阅" in messages[0].content:
            if "style" in request["memories"]:
                return "personal style"
            return "project" if "project" in request["memories"] else "NO_MEMORY"
        prompts.append(request)
        current = request["current_profile"]
        if not current.startswith("## 人物档案\n"):
            legacy = [line for line in current.splitlines() if not line.startswith("#")]
            persona = "\n".join(line for line in legacy if line)
            current = f"## 人物档案\n\n{persona}\n"
        return current + "\n" + "\n".join(request["new_memories"])

    monkeypatch.setattr(EchoLLM, "chat", summarize)
    provider = AgentMemoryMemoryProvider(
        user_id=scope.user, security_provider=lambda: auth, portal={"enabled": False},
    )

    async def run():
        await provider.initialize(scope_id=scope.org, user_id=scope.user, session_id="")
        try:
            api = provider._client._api
            domain = api._engine.document_store
            authorize = api._authorize

            def reject_session(security, target, action, operation, *args, **kwargs):
                if target.session == "turn-3" and operation == "summary":
                    raise PermissionDeniedError("Restricted session")
                return authorize(security, target, action, operation, *args, **kwargs)

            monkeypatch.setattr(api, "_authorize", reject_session)

            def add(identifier, owner, session, metadata=None):
                source_scope = ApiScope(
                    org=scope.org, user=owner, agent="work" if session else "", session=session,
                )
                domain.add(source_scope, [MemoryUnit(
                    id=identifier, scope=source_scope, segments=[Segment(content=identifier)],
                    system_metadata=metadata or {},
                )])

            async def evolve(candidate=None, expected_status="succeeded"):
                job = await asyncio.to_thread(
                    api.evolve, scope, EvolveMode.MEMORY_CONSOLIDATE, Channel.HOT,
                    candidate=candidate, security=auth,
                )
                result = await asyncio.to_thread(api.job_status, job, security=auth, scope=scope)
                assert result.status.value == expected_status, result.detail
                return result.detail

            add("role", scope.user, "turn-1", {"project": "default"})
            add("style", scope.user, "turn-2")
            add("restricted", scope.user, "turn-3")
            add("credential", scope.user, "turn-2", {"is_credential": "TRUE"})
            add("team", scope.user, "turn-6", {"collective_destination": "team", "team": "A"})
            add("project", scope.user, "turn-4", {
                "collective_destination": "project", "project": "A", "shareable": True,
            })
            add("preference", scope.user, "", {
                "collective_destination": "user_profile", "memory_class": "user_profile",
                "shareable": True,
            })
            add("notes", scope.user, "turn-5", {"project": "B", "memory_class": "daily_memory"})
            add("private", scope.user, "turn-5", {"project": "B"})
            add("coworker", scope.user, "turn-5", {"author_principal": "user:bob"})
            add("other", "bob", "turn-4")
            other_owner = ApiScope(org=scope.org, user="bob")
            with pytest.raises(PermissionDeniedError, match="owner identity"):
                await asyncio.to_thread(
                    api.read_md_file, Context(scope=other_owner), "user_profile.md",
                    whole_document=True, security=auth,
                )
            assert domain.profile_snapshot(ApiScope(org=scope.org, user="bob")) is None
            missing = await evolve({"type": "ids", "unit_ids": ["missing"]})
            assert missing["skipped"] == "missing:not_found"
            assert not prompts and domain.profile_snapshot(scope) is None
            await evolve({"type": "ids", "unit_ids": ["preference"]})
            assert prompts.pop()["new_memories"] == ["preference"]
            assert profile_document.unpack(domain.profile_snapshot(scope))[1] == 0
            await evolve({"type": "fan_out", "child": {"type": "predicate"}})
            expected = {
                "role", "style", "preference", "[project=A]project", "[team=A]team",
                "[project=B]notes", "[project=B]private",
            }
            assert set(prompts.pop()["new_memories"]) == expected
            assert profile_document.unpack(domain.profile_snapshot(scope))[1] == 0
            await evolve()
            assert set(prompts[0]["new_memories"]) == expected
            first_body, first_cursor = profile_document.unpack(domain.profile_snapshot(scope))
            assert "preference" in first_body
            assert first_cursor > 0
            with monkeypatch.context() as prefetch_patch:
                read_user = AsyncMock(
                    return_value=[{"item_id": "user-md", "content": "USER.md fact"}],
                )
                search = AsyncMock(return_value=[{"item_id": "project", "content": "Project fact"}])
                prefetch_patch.setattr(provider._client, "read_md_file", read_user)
                prefetch_patch.setattr(provider._client, "search", search)
                text = await provider.prefetch("What should I remember?")
                ordinary, dreamed = text.split("\n\n## Dreaming user profile\n", 1)
                assert "USER.md fact" in ordinary
                assert "Project fact" in ordinary
                assert "## Personal long-term memory" in ordinary
                assert "personal style" in ordinary
                assert dreamed == first_body.strip()
                assert "credential" not in dreamed

                read_md_file = api.read_md_file

                def read_with_profile_error(context, filename, **options):
                    if filename == "user_profile.md":
                        raise OSError
                    return read_md_file(context, filename, **options)

                prefetch_patch.setattr(api, "read_md_file", read_with_profile_error)
                assert await provider.prefetch("What should I remember?") == ordinary
                assert read_user.await_count == search.await_count == 2
            text = await provider.prefetch("What should I remember?", project="A")
            assert "## Project long-term memory" in text
            assert "## Personal long-term memory" not in text
            assert "# 长期记忆摘要\n\nproject" in text
            text = await provider.prefetch("What should I remember?", project="B")
            assert "## Project long-term memory" not in text
            await evolve({"type": "ids", "unit_ids": ["preference"]})
            assert prompts.pop()["new_memories"] == ["preference"]
            first_body, cursor_after_selection = profile_document.unpack(
                domain.profile_snapshot(scope)
            )
            assert cursor_after_selection == first_cursor

            relative = profile_document.relative_path(scope)
            owner_id = profile_document.profile_id(scope)
            assert relative == "memory/dreaming/user_profile.md"
            assert domain.profile_snapshot(ApiScope(org=scope.org, user="bob")) is None
            legacy = tmp_path / "users" / owner_id / "memory/dreaming/user_profile.md"
            scoped = tmp_path / "memory/dreaming" / owner_id / "user_profile.md"
            for old_path in (legacy, scoped):
                old_path.parent.mkdir(parents=True)
                (tmp_path / relative).rename(old_path)
                assert domain.profile_snapshot(ApiScope(org=scope.org, user="bob")) is None
                assert profile_document.unpack(domain.profile_snapshot(scope)) == (
                    first_body, first_cursor,
                )
                assert (tmp_path / relative).is_file()
                assert not old_path.exists()
            edited = "# Role\n\nManual details\n\n## Preferences\n\nConcise\n"
            (tmp_path / relative).write_text(
                profile_document.pack(edited, first_cursor), encoding="utf-8",
            )
            shadow = domain._raw_shadow_index()
            watcher = LocalWatchdog(shadow, str(tmp_path), ApiScope())
            assert not watcher._sync_one(relative, False)
            assert not watcher._sync_one(legacy.relative_to(tmp_path).as_posix(), False)
            assert shadow.get_units(scope, [profile_document.profile_id(scope)]) == []
            assert shadow.search_fulltext(scope, TextQuery("Concise")) == []

            add("newtask", scope.user, "turn-5")
            assert (await evolve())["profile_path"] == relative
            assert prompts[1] == {"current_profile": edited, "new_memories": ["newtask"]}
            _, latest_cursor = profile_document.unpack(domain.profile_snapshot(scope))
            assert latest_cursor > first_cursor
            await evolve()
            assert len(prompts) == 2

            add("still-pending", scope.user, "turn-5")
            manually_revised = profile_document.pack("Manually revised again\n", latest_cursor)

            def edit_during_generation(model, messages, **options):
                if "current_profile" in json.loads(messages[-1].content):
                    (tmp_path / relative).write_text(manually_revised, encoding="utf-8")
                return summarize(model, messages, **options)

            monkeypatch.setattr(EchoLLM, "chat", edit_during_generation)
            failure = await evolve(expected_status="failed")
            assert failure["error_type"] == "ConflictError"
            assert domain.profile_snapshot(scope) == manually_revised
            monkeypatch.setattr(EchoLLM, "chat", summarize)
            await evolve()
            assert prompts[-1]["new_memories"] == ["still-pending"]

            source = ApiScope(org=scope.org, user=scope.user, agent="work", session="turn-5")
            unit = shadow.get_units(source, ["newtask"])[0]
            unit.segments = [Segment(content="corrected task")]
            domain.update(source, [unit])
            await evolve()
            assert prompts[-1]["new_memories"] == ["corrected task"]
            count = len(prompts)
            domain.update(source, [unit])
            await evolve()
            assert len(prompts) == count
        finally:
            await provider.shutdown()

    asyncio.run(run())


@pytest.mark.usefixtures("_offline_in_process_config")
@pytest.mark.parametrize("enabled", [True, False])
def test_shared_document_provider_initialization_registers_profile_once(enabled):
    class Holder:
        def acquire(self, config, security_provider, factory):
            return factory()

    scope = ApiScope(org="acme", user="owner")
    security = new_request_context(
        AuthContext(actor=scope, role=Role.USER, authenticated_at=datetime.now(UTC)),
        surface=Surface.INTERNAL,
    )
    provider = AgentMemoryMemoryProvider(
        user_id=scope.user, security_provider=lambda: security, portal={"enabled": False},
        config_dict={"globals": {"memory_consolidation": {"enabled": enabled}}},
        document_runtime_holder=Holder(),
    )

    async def run():
        try:
            for session in ("first", "second"):
                await provider.initialize(
                    scope_id=scope.org, user_id=scope.user, session_id=session,
                )
            coordinator = provider.runtime.api._dreaming
            if enabled:
                first = provider._client
                second = first.bind_security(lambda: security)
                other = ApiScope(org=scope.org, user="other")
                ready = coordinator._consolidation_ready
                with first._profile_activity.operation(scope):
                    await second.initialize()
                    assert coordinator._consolidation_ready is ready
                    assert not await coordinator.memory_consolidation_ready(scope)
                    assert await coordinator.memory_consolidation_ready(other)
                assert await coordinator.memory_consolidation_ready(scope)
            entries = coordinator._registry.load_all()
            assert [(entry.scope, entry.mode) for entry in entries] == (
                [(scope, "memory_consolidate")] if enabled else []
            )
        finally:
            await provider.shutdown()

    asyncio.run(run())


def test_background_start_observes_work_already_in_flight(tmp_path):
    from jiuwen_memory.api import EvolveMode, _prepare_document_dreaming
    from jiuwen_memory_adapter.jiuwenswarm.memory_background import (
        activity_for,
        start_memory_background,
        track_memory_operation,
    )

    config = {
        "globals": {"write_document": True},
        "markdown_store": {"default": {"params": {"root": str(tmp_path)}}},
    }
    owner = ApiScope(org="acme", user="alice")

    class Session:
        def __init__(self):
            _, root, _ = _prepare_document_dreaming(config)
            self._profile_activity = activity_for(root)

        @track_memory_operation
        async def work(self, scope, started, release):
            started.set()
            await release.wait()

    async def run():
        started, release = asyncio.Event(), asyncio.Event()
        task = asyncio.create_task(Session().work(owner, started, release))
        await started.wait()
        client = Mock(initialize=AsyncMock(), restore_dreaming=AsyncMock(), close=AsyncMock())
        service = await start_memory_background(config, lambda _: client)
        try:
            security = SimpleNamespace(auth=SimpleNamespace(actor=owner))
            disabled = SimpleNamespace(
                _profile_activity=None, _document_root=tmp_path, _memory_background=service,
                _to_api_scope=lambda scope: scope, _security=lambda: security,
            )
            await _InProcessClient.register_memory_consolidation(disabled, owner)
            client.runtime.api.evolve.assert_not_called()
            await asyncio.gather(
                service.register(owner, security), service.register(owner, security),
            )
            client.runtime.api.evolve.assert_called_once_with(
                owner, EvolveMode.MEMORY_CONSOLIDATE, dreaming=True,
                security=security, interval=4 * 60 * 60, reuse_existing=True,
            )
            assert not await service.ready(owner)
            assert await service.ready(ApiScope(org="acme", user="bob"))
            release.set()
            await task
            assert await service.ready(owner)
        finally:
            release.set()
            await task
            await service.close()

    asyncio.run(run())


def test_background_can_restart_after_close_error(tmp_path):
    from jiuwen_memory_adapter.jiuwenswarm.memory_background import start_memory_background

    config = {
        "globals": {"write_document": True},
        "markdown_store": {"default": {"params": {"root": str(tmp_path)}}},
    }
    client = Mock(initialize=AsyncMock(), restore_dreaming=AsyncMock(), close=AsyncMock())
    client.close.side_effect = [RuntimeError("close failed"), None]

    async def run():
        first = await start_memory_background(config, lambda _: client)
        with pytest.raises(RuntimeError, match="close failed"):
            await first.close()
        second = await start_memory_background(config, lambda _: client)
        await second.close()
        assert client.initialize.await_count == 2

    asyncio.run(run())


@pytest.mark.usefixtures("_offline_in_process_config")
@pytest.mark.parametrize("scene", ["agent", "code"])
def test_user_profile_periodic_dreaming_waits_for_user_idle(tmp_path, monkeypatch, scene):
    from jiuwen_memory.common.llm.llm_impl.echo_llm import EchoLLM
    from jiuwen_memory.storage.markdown_impl import profile_document

    def context(user):
        owner = ApiScope(org="acme", user=user)
        security = new_request_context(
            AuthContext(actor=owner, role=Role.USER, authenticated_at=datetime.now(UTC)),
            surface=Surface.INTERNAL,
        )
        return owner, security

    alice, auth = context("__default__")
    bob, bob_auth = context("bob")
    profile_body = "# Work profile\n- You maintain Work documentation."
    monkeypatch.setattr(EchoLLM, "chat", lambda *_args, **_kwargs: profile_body)
    config = {"globals": {"memory_consolidation": {
        "enabled": True, "interval_seconds": 1,
    }}}
    provider = AgentMemoryMemoryProvider(
        user_id=alice.user, security_provider=lambda: auth, portal={"enabled": False},
        config_dict=config, scene=scene,
    )

    async def expect_profile(path):
        for _ in range(80):
            if path.exists():
                break
            await asyncio.sleep(0.1)
        body, _ = profile_document.unpack(path.read_text(encoding="utf-8"))
        assert body == profile_body + "\n"

    async def write_and_close(session, user):
        await session.initialize(scope_id="acme", user_id=user, session_id="")
        try:
            await session.sync_turn("I maintain Work documentation", "I will keep that in mind")
        finally:
            await session.shutdown()

    async def run():
        alice_path = tmp_path / profile_document.relative_path(alice)
        bob_path = tmp_path / profile_document.relative_path(bob)
        first = await provider.start_background_memory(
            config_dict=config, security_provider=lambda: auth,
        )
        try:
            with first.operation(alice):
                await write_and_close(provider, alice.user)
                await asyncio.sleep(2.1)
                assert not alice_path.exists()
            await expect_profile(alice_path)

            bob_provider = AgentMemoryMemoryProvider(
                user_id="bob", security_provider=lambda: bob_auth, portal={"enabled": False},
                config_dict=config,
            )
            with first.operation(bob):
                await write_and_close(bob_provider, "bob")
                await asyncio.sleep(2.1)
                assert not bob_path.exists()
        finally:
            await first.close()

        restored = await provider.start_background_memory(
            config_dict=config, security_provider=lambda: auth,
        )
        try:
            await expect_profile(bob_path)
        finally:
            await restored.close()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# §6.2-E：TUI 信封剥离（prefetch / sync_turn 共用的统一入口）
# --------------------------------------------------------------------------- #


class TestPrepareEnvelope:
    def test_prepare_strips_zh_envelope(self):
        provider = AgentMemoryMemoryProvider()
        assert provider._prepare(ENVELOPE_ZH) == "记住常用语言是 Python"

    def test_prepare_strips_en_envelope(self):
        provider = AgentMemoryMemoryProvider()
        assert provider._prepare(ENVELOPE_EN) == "remember dark theme"

    def test_prepare_passthrough_plain_text(self):
        provider = AgentMemoryMemoryProvider()
        assert provider._prepare("普通查询，不带信封") == "普通查询，不带信封"

    def test_prepare_passthrough_envelope_prefix_with_invalid_json(self):
        provider = AgentMemoryMemoryProvider()
        text = "你收到一条消息：\nnot-a-json"
        assert provider._prepare(text) == text

    def test_prepare_empty_string(self):
        provider = AgentMemoryMemoryProvider()
        assert provider._prepare("") == ""


# --------------------------------------------------------------------------- #
# §6.2-F：prefetch 召回口径（dict DSL，HTTP/进程内两模式共用）
# --------------------------------------------------------------------------- #


class TestRecallFilters:
    def test_filters_include_distilled_tiers_or_daily_memory(self):
        assert _recall_filters() == {
            "OR": [
                {"tier": {"in": ["semantic", "core", "procedural"]}},
                {"system_metadata.memory_class": {"eq": "daily_memory"}},
            ],
            "system_metadata.memory_class": {"ne": "team_memory"},
            "system_metadata.is_credential": {"ne": "true"},
        }

    def test_filters_exclude_unclassed_episodic_and_working(self):
        flattened = _recall_filters()["OR"][0]["tier"]["in"]
        assert "episodic" not in flattened
        assert "working" not in flattened
        assert "archival" not in flattened

    def test_filters_with_project_add_equal_predicate(self):
        filters = _recall_filters("proj-a")
        assert filters["system_metadata.project"] == {"eq": "proj-a"}, filters
        assert filters["system_metadata.is_credential"] == {"ne": "true"}, filters
        assert filters["OR"] == [
            {"tier": {"in": ["semantic", "core", "procedural"]}},
            {"system_metadata.memory_class": {"eq": "daily_memory"}},
        ], filters

    def test_filters_without_project_carry_no_project_predicate(self):
        assert "system_metadata.project" not in _recall_filters(""), "空 project 不应带项目谓词"

    def test_filters_with_project_normalize_to_and_clauses(self):
        # 顶层 OR（提炼层或 daily_memory）与项目、排除团队类别及排除凭据由 API 边界解析为 AND。
        from jiuwen_memory.common.type_def import MemoryTier, MemoryUnit, Segment
        from jiuwen_memory.common.type_def.filter import FilterGroup
        from jiuwen_memory.common.type_def.memory_filter import matches_memory_unit

        expr = normalize_filters(_recall_filters("proj-a"))
        assert expr.logic is FilterLogic.AND, expr
        clauses = {
            (c.field, c.op.value): c.value
            for c in expr.children
            if not isinstance(c, FilterGroup)
        }
        or_groups = [c for c in expr.children if isinstance(c, FilterGroup)]
        assert len(or_groups) == 1 and or_groups[0].logic is FilterLogic.OR
        assert clauses == {
            ("system_metadata.project", "eq"): "proj-a",
            ("system_metadata.memory_class", "ne"): "team_memory",
            ("system_metadata.is_credential", "ne"): "true",
        }, clauses

        daily_unit = MemoryUnit(
            id="u-daily",
            tier=MemoryTier.EPISODIC,
            segments=[Segment(content="今日完成部署脚本修复")],
            system_metadata={"memory_class": "daily_memory", "project": "proj-a"},
        )
        raw_episodic = MemoryUnit(
            id="u-raw",
            tier=MemoryTier.EPISODIC,
            segments=[Segment(content="谢谢收到")],
            system_metadata={"project": "proj-a"},
        )
        team_unit = MemoryUnit(
            id="u-team",
            tier=MemoryTier.SEMANTIC,
            segments=[Segment(content="团队规则")],
            system_metadata={"memory_class": "team_memory", "project": "proj-a"},
        )
        cred_unit = MemoryUnit(
            id="u-cred",
            tier=MemoryTier.EPISODIC,
            segments=[Segment(content="口令 secret")],
            system_metadata={
                "memory_class": "daily_memory",
                "is_credential": "true",
                "project": "proj-a",
            },
        )
        assert matches_memory_unit(daily_unit, expr)
        assert not matches_memory_unit(raw_episodic, expr)
        assert not matches_memory_unit(team_unit, expr)
        assert not matches_memory_unit(cred_unit, expr)


# --------------------------------------------------------------------------- #
# prefetch 直接注入 USER.md
# --------------------------------------------------------------------------- #


class TestProfileInjection:
    def test_tail_within_budget_keeps_latest_items_in_order(self):
        items = [{"content": f"事实{i}"} for i in range(5)]

        assert [it["content"] for it in _tail_within_budget(items, max_items=2, max_chars=100)] == [
            "事实3",
            "事实4",
        ]
        assert [it["content"] for it in _tail_within_budget(items, max_items=10, max_chars=7)] == [
            "事实3",
            "事实4",
        ], "字数预算同样从末尾起算"
        assert _tail_within_budget([], max_items=2, max_chars=10) == []

    def test_tail_within_budget_skips_oversized_item(self):
        items = [{"content": "旧事实"}, {"content": "超长" * 10}]

        kept = _tail_within_budget(items, max_items=5, max_chars=10)

        assert [it["content"] for it in kept] == ["旧事实"], "最新一条超长时跳过它，仍注入其余条目"

    def test_merge_puts_profile_first_and_dedups_by_id_and_text(self):
        profile = [
            {"item_id": "p1", "content": "发件邮箱是 a@qq.com"},
            {"item_id": "p2", "content": "偏好简洁回答"},
        ]
        hits = [
            {"item_id": "p2", "content": "偏好简洁回答"},
            {"item_id": "h1", "content": "发件邮箱是 a@qq.com"},
            {"item_id": "h2", "content": "项目部署在杭州"},
        ]

        assert _merge_prefetch_lines(profile, hits) == [
            "发件邮箱是 a@qq.com",
            "偏好简洁回答",
            "项目部署在杭州",
        ]

    def test_prefetch_injects_profile_regardless_of_query_wording(self):
        async def _run() -> None:
            provider = AgentMemoryMemoryProvider(
                security_provider=_security_provider(
                    ApiScope(org="tenant-sdk", user="sdk-profile-user"), role=Role.ROOT
                ),
            )
            await provider.initialize(user_id="sdk-profile-user", scope_id="tenant-sdk")
            try:
                seen: list[tuple] = []

                async def _read(md_filename, scope, *, project="", line_range=None):
                    seen.append((md_filename, project))
                    fact = "用户的发件邮箱是 a@qq.com"
                    return [{"item_id": "p1", "content": fact, "tier": "semantic"}]

                provider._client.read_md_file = _read
                # 与画像条目没有任何共同词的问法：检索侧取不到，画像仍被注入
                text = await provider.prefetch("把这个 PDF 发一下")
                assert "用户的发件邮箱是 a@qq.com" in text, text
                assert seen == [("USER.md", "")], seen
            finally:
                await provider.shutdown()

        asyncio.run(_run())

    def test_prefetch_survives_profile_read_failure(self):
        async def _run() -> None:
            provider = AgentMemoryMemoryProvider(
                security_provider=_security_provider(
                    ApiScope(org="tenant-sdk", user="sdk-profile-fail"), role=Role.ROOT
                ),
            )
            await provider.initialize(user_id="sdk-profile-fail", scope_id="tenant-sdk")
            try:
                async def _boom(md_filename, scope, *, project="", line_range=None):
                    raise RuntimeError("read failed")

                provider._client.read_md_file = _boom
                text = await provider.prefetch("把这个 PDF 发一下")
                assert text == "", "读画像失败时降级为只用检索结果"
            finally:
                await provider.shutdown()

        asyncio.run(_run())

    def test_prefetch_tolerates_profile_read_returning_none(self):
        async def _run() -> None:
            provider = AgentMemoryMemoryProvider(
                security_provider=_security_provider(
                    ApiScope(org="tenant-sdk", user="sdk-profile-none"), role=Role.ROOT
                ),
            )
            await provider.initialize(user_id="sdk-profile-none", scope_id="tenant-sdk")
            try:
                async def _none(md_filename, scope, *, project="", line_range=None):
                    return None

                provider._client.read_md_file = _none
                assert await provider.prefetch("把这个 PDF 发一下") == "", (
                    "读取返回 None 时按无画像处理"
                )
            finally:
                await provider.shutdown()

        asyncio.run(_run())

    def test_prefetch_keeps_profile_when_search_fails(self):
        async def _run() -> None:
            provider = AgentMemoryMemoryProvider(
                security_provider=_security_provider(
                    ApiScope(org="tenant-sdk", user="sdk-search-fail"), role=Role.ROOT
                ),
            )
            await provider.initialize(user_id="sdk-search-fail", scope_id="tenant-sdk")
            try:
                async def _read(md_filename, scope, *, project="", line_range=None):
                    return [{"item_id": "p1", "content": "用户的发件邮箱是 a@qq.com"}]

                async def _boom(*args, **kwargs):
                    raise RuntimeError("search failed")

                provider._client.read_md_file = _read
                provider._client.search = _boom
                text = await provider.prefetch("把这个 PDF 发一下")
                assert "用户的发件邮箱是 a@qq.com" in text, "检索失败时仍注入用户画像"
            finally:
                await provider.shutdown()

        asyncio.run(_run())


# --------------------------------------------------------------------------- #
# §6.2-D：HTTP 模式身份覆盖式 scope 映射
# --------------------------------------------------------------------------- #


class TestHttpScopePayload:
    def test_identity_axes_occupy_org_and_user(self):
        client = _HttpClient(
            "http://127.0.0.1:8137",
            identity_org="corp",
            identity_user="alice",
        )
        provider = AgentMemoryMemoryProvider()
        payload = client._scope_payload(provider.bound_scope())
        assert payload == {
            "org": "corp",
            "space": "",
            "user": "alice",
            "agent": "jiuwenswarm",
            "session": "jiuwenswarm-user",
        }

    def test_defaults_match_dev_authenticator_identity(self):
        client = _HttpClient("http://127.0.0.1:8137")
        payload = client._scope_payload(AgentMemoryMemoryProvider().bound_scope())
        assert payload["org"] == "local"
        assert payload["user"] == "developer"

    def test_semantic_session_axis_sinks_to_session(self):
        """rail 的 user_id 下沉到 session 轴（design doc R2 记录的语义漂移）。"""
        client = _HttpClient("http://127.0.0.1:8137")
        provider = AgentMemoryMemoryProvider(user_id="alice", agent_id="agent-1")
        payload = client._scope_payload(provider.bound_scope())
        assert payload["session"] == "alice"
        assert payload["agent"] == "agent-1"


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (None, b""),
        (503, b""),
        (200, b""),
        (200, b"[]"),
        (200, b"null"),
        (200, b"{}"),
        (200, b'{"video_ingest":"true"}'),
        (200, b'{"video_ingest":false}'),
    ],
)
def test_video_health_failure_stops_submission(status, body):
    import httpx

    client = _HttpClient("http://memory.test")
    client._video_model_updates = True
    client._http = AsyncMock()
    if status is None:
        client._http.get.side_effect = httpx.ReadTimeout("timeout")
    else:
        request = httpx.Request("GET", "http://memory.test/healthz")
        client._http.get.return_value = httpx.Response(status, content=body, request=request)

    scope = AgentMemoryMemoryProvider().bound_scope()
    result = asyncio.run(client.submit_video("file:///test.mp4", scope, project="test"))

    assert result["success"] is False
    expected = "Enable video and ASR" if body == b'{"video_ingest":false}' else "Please retry later"
    assert expected in result["error"]
    client._http.post.assert_not_awaited()


# --------------------------------------------------------------------------- #
# is_available
# --------------------------------------------------------------------------- #


class TestAvailability:
    def test_http_mode_available_with_base_url(self):
        provider = AgentMemoryMemoryProvider(base_url="http://127.0.0.1:8137")
        assert provider.is_available() is True

    def test_sdk_mode_needs_config_path_and_security_provider(self):
        provider = AgentMemoryMemoryProvider(
            config_path="/nonexistent/config.yaml",
            security_provider=_security_provider(ApiScope(org="acme", user="alice")),
        )
        assert provider.is_available() is True

    def test_default_construction_available_with_security_provider(self):
        # [本地修改 2026-10-17] 进程内模式恒可用：默认构造走内置 agent 场景默认装配
        # （_agent_default_config）。mem2.0 起还需注入可信 security_provider——
        # 缺少它 is_available 如实报不可用（fail-closed，见下一测试）。
        provider = AgentMemoryMemoryProvider(
            security_provider=_security_provider(ApiScope(org="acme", user="alice")),
        )
        assert provider.is_available() is True

    def test_in_process_unavailable_without_security_provider(self):
        # fail-closed：无可信 security provider 的进程内模式不可用（P1-2），
        # 不得从业务 user_id/scope_id 自述身份降级为可用。
        provider = AgentMemoryMemoryProvider()
        assert provider.is_available() is False


# --------------------------------------------------------------------------- #
# SDK（进程内）链路：assemble() 默认离线栈，不依赖网络与服务
# --------------------------------------------------------------------------- #


async def _assert_text_only_memory_works(provider: AgentMemoryMemoryProvider) -> None:
    assert {schema["name"] for schema in provider.get_tool_schemas()} == {
        "agent_memory_search", "agent_memory_conclude", "agent_memory_read_md_file",
        "agent_memory_edit_md_file", "agent_memory_delete_md_file",
    }
    await provider.initialize(user_id="user", scope_id="tenant")
    try:
        result = json.loads(await provider.handle_tool_call(
            "agent_memory_conclude", {"conclusion": "Still stores text."},
        ))
        assert result == {"success": True}
    finally:
        await provider.shutdown()


@pytest.mark.parametrize("capabilities, base_url", [
    ({}, ""),
    ({"supports_video_ingest": True}, ""),
    ({"supports_video_ingest": lambda: False}, ""),
    ({"supports_video_ingest": lambda: True}, "http://127.0.0.1:8137"),
])
def test_video_tools_require_sdk_callable_capability(monkeypatch, capabilities, base_url):
    provider = AgentMemoryMemoryProvider(
        base_url=base_url,
        security_provider=_security_provider(ApiScope(org="tenant", user="user")),
    )
    monkeypatch.setattr(provider, "_client", SimpleNamespace(**capabilities))
    assert {schema["name"] for schema in provider.get_tool_schemas()} == {
        "agent_memory_search", "agent_memory_conclude", "agent_memory_read_md_file",
        "agent_memory_edit_md_file", "agent_memory_delete_md_file",
    }


@pytest.mark.parametrize("advertised", [None, "true", False, True])
@pytest.mark.parametrize("hot", [False, True])
def test_work_http_video_capability_and_job_details(monkeypatch, advertised, hot):
    import httpx

    calls = []

    def respond(request):
        if request.url.path == "/healthz":
            health = {"status": "ok", "video_model_updates": hot}
            if advertised is not None:
                health["video_ingest"] = advertised
            return httpx.Response(200, json=health)
        calls.append(request.url.path)
        assert request.headers["Authorization"] == "Bearer test-only"
        body = json.loads(request.content)
        assert body["scope"]["user"] == "owner"
        assert body["scope"]["session"] == "caller"
        return httpx.Response(200, json={
            "id": body["job_id"], "mode": "ingest" if body["job_id"] == "job" else "extract",
            "status": "failed", "detail": {
                "unit_ids": "a,b", "partial_write": "true", "retry_requires_reconciliation": "true",
                "error": "private backend diagnostic",
            },
        })

    async def run():
        client = httpx.AsyncClient
        monkeypatch.setattr(
            httpx, "AsyncClient",
            lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
        )
        provider = AgentMemoryMemoryProvider(
            base_url="https://memory.test", api_key="test-only", identity_user="owner",
        )
        tool = "agent_memory_video_status"
        assert tool not in provider.system_prompt_block()
        try:
            await provider.initialize(user_id="caller")
            assert (tool in provider.system_prompt_block()) is (advertised is True)
            tools = {"agent_memory_video_submit", tool}
            names = {item["name"] for item in provider.get_tool_schemas()}
            assert names & tools == (tools if advertised is True else set())
            result = json.loads(await provider.handle_tool_call(tool, {"job_id": "job"}))
            if advertised is not True:
                assert result["success"] is False and not calls
                return
            assert result["unit_ids"] == ["a", "b"]
            assert result["partial_write"] and result["retry_requires_reconciliation"]
            assert "private" not in result["error"]
            denied = json.loads(await provider.handle_tool_call(tool, {"job_id": "other"}))
            assert denied["success"] is False and "unit_ids" not in denied
        finally:
            await provider.shutdown()

    asyncio.run(run())


class TestSdkMode:
    @pytest.mark.parametrize("settings, warning", [
        ({"local_media_roots": [], "asr_model": None, "video_model": " "}, None),
        ({"asr_model": "asr"}, "local_media_roots"),
        ({"video_model": "vision"}, "local_media_roots"),
        ({"local_media_roots": "bad-json"}, "local_media_roots"),
        ({"local_media_roots": [{"scope": {"org": "tenant"}, "root": "/tmp"}]}, "asr_base_url"),
    ])
    def test_incomplete_compact_video_keeps_text_memory(self, settings, warning, caplog):
        provider = AgentMemoryMemoryProvider(
            config_dict={"globals": settings},
            security_provider=_security_provider(ApiScope(org="tenant", user="user")),
        )

        asyncio.run(_assert_text_only_memory_works(provider))
        if warning:
            assert "Built-in SDK video profile skipped" in caplog.text
            assert warning in caplog.text
        else:
            assert "Built-in SDK video profile skipped" not in caplog.text

    @pytest.mark.parametrize("root, scope, reason", [
        ("missing", {"org": "tenant"}, "existing non-volume directory"),
        ("relative", {"org": "tenant"}, "absolute local directory"),
        ("present", {"user": "user"}, "scope requires a nonempty org"),
        ("present", {"org": "tenant", "project": "p"}, "scope requires a nonempty org"),
    ])
    def test_invalid_video_import_bindings_keep_text_memory(
        self, tmp_path, root, scope, reason, caplog,
    ):
        paths = {"missing": str(tmp_path / "missing"), "relative": "imports"}
        provider = AgentMemoryMemoryProvider(
            config_dict={"globals": {
                "local_media_roots": [{"scope": scope, "root": paths.get(root, str(tmp_path))}],
                "asr_base_url": "https://asr.example.invalid/v1", "asr_model": "asr",
                "video_base_url": "https://vision.example.invalid/v1", "video_model": "vision",
            }},
            security_provider=_security_provider(ApiScope(org="tenant", user="user")),
        )

        asyncio.run(_assert_text_only_memory_works(provider))
        assert "Built-in SDK video profile skipped" in caplog.text
        assert reason in caplog.text

    @pytest.mark.parametrize("extension", ["json", "yaml"])
    def test_partial_video_file_keeps_document_memory(self, tmp_path, extension):
        md_root = tmp_path / "document-memory"
        config = {
            "globals": {"video_model": "vision-model"},
            "markdown_store": {"default": {"params": {"root": str(md_root)}}},
        }
        path = tmp_path / f"partial-video.{extension}"
        serialize = json.dumps if extension == "json" else yaml.safe_dump
        path.write_text(serialize(config), encoding="utf-8")
        provider = AgentMemoryMemoryProvider(
            config_path=str(path),
            security_provider=_security_provider(ApiScope(org="tenant", user="user")),
        )

        asyncio.run(_assert_text_only_memory_works(provider))
        document = md_root / "memory" / "MEMORY.md"
        assert "Still stores text." in document.read_text(encoding="utf-8")

    @pytest.mark.parametrize("contents, error", [
        ([], "SDK config must contain a mapping"),
        ({"globals": "video_model"}, "SDK config globals must contain a mapping"),
    ])
    def test_sdk_file_requires_mapping(self, tmp_path, contents, error):
        path = tmp_path / "bad-config.json"
        path.write_text(json.dumps(contents), encoding="utf-8")
        provider = AgentMemoryMemoryProvider(
            config_path=str(path),
            security_provider=_security_provider(ApiScope(org="tenant", user="user")),
        )
        with pytest.raises(ValidationError, match=error):
            asyncio.run(provider.initialize())

    def test_failed_video_discovery_preserves_standard_tools(self, tmp_path):
        provider = AgentMemoryMemoryProvider(
            config_path=str(tmp_path / "missing.yml"),
            security_provider=_security_provider(ApiScope(org="tenant", user="user")),
        )
        assert len(provider.get_tool_schemas()) == 5
        assert "agent_memory_video_submit" not in provider.system_prompt_block()
        with pytest.raises(FileNotFoundError):
            asyncio.run(provider.initialize())

    @pytest.mark.parametrize(
        "configuration",
        ["default", "file-json", "file-yaml", "inline", "globals", "no-pipeline", "wrong-evolver",
         "compact", "compact-json", "compact-yaml", "wrapped", "wrapped-no-pipeline"],
    )
    def test_video_tool_writes_document_units(self, tmp_path, monkeypatch, configuration):
        media = tmp_path / "imports"
        media.mkdir()
        video = media / "corgi.mp4"
        video.write_bytes(b"fixture")
        uri = video.as_uri()
        outside = tmp_path / "outside.mp4"
        outside.write_bytes(b"fixture")
        other_format = media / "notes.txt"
        other_format.write_text("fixture", encoding="utf-8")

        def normalize(_self, payload):
            assert payload.uri == uri
            assert payload.data == b""
            assert payload.modality == Modality.VIDEO
            assert payload.id == payload.system_metadata["payload_id"]
            return json.dumps({
                "payload_id": payload.id,
                "clips": [{"id": "clip-1", "visual_summary": "A corgi chases a ball",
                           "start_seconds": 0, "end_seconds": 3}],
                "events": [{"id": "event-1", "summary": "The corgi plays fetch",
                            "clip_ids": ["clip-1"], "start_seconds": 0, "end_seconds": 3}],
            })

        monkeypatch.setattr(VideoNormalizer, "normalize", normalize)
        config = {
            "normalizer": {"default": {"target": "routing", "params": {
                "routes": {"video": {"target": "video", "params": {
                    "asr_port": "video", "llm_port": "default", "vlm_port": "default",
                    "local_media_roots": [{
                        "scope": {"org": "tenant", "user": "user", "agent": "jiuwenswarm"},
                        "root": str(media),
                    }],
                }}},
            }}},
            "asr": {"video": {"target": "dashscope_filetrans", "params": {
                "asr_model": "offline",
                "asr_base_url": "https://example.invalid",
                "asr_api_key": "test",
            }}},
            "extractor": {"video": "video_memory"},
            "evolver": {"video": {"target": "orchestrating", "params": {
                "extractor": "video", "index_builder": "default", "layer_annotator": None,
                "dedup_extract": False,
            }}},
            "pipeline": {"default": {"target": "metadata", "params": {
                "route_key": "pipeline", "routes": {"video": "video"},
                "profiles": {
                    "default": {"index_builder": "default", "retriever": "default",
                                "evolver": "default", "classifier": "default"},
                    "video": {
                        "index_builder": "default", "retriever": "default", "evolver": "video",
                    },
                },
            }}},
        }

        config_path = None
        if configuration.startswith("compact"):
            route = config["normalizer"]["default"]["params"]["routes"]["video"]
            config = {"globals": {
                "local_media_roots": route["params"]["local_media_roots"],
                "asr_base_url": "https://example.invalid/v1", "asr_model": "offline-asr",
                "video_base_url": "https://example.invalid/v1", "video_model": "offline-vision",
            }}
            if configuration != "compact":
                extension = configuration.removeprefix("compact-")
                path = tmp_path / f"compact.{extension}"
                serialize = json.dumps if extension == "json" else yaml.safe_dump
                path.write_text(serialize(config), encoding="utf-8")
                config_path, config = str(path), None
        elif configuration in {"default", "file-json", "file-yaml"}:
            route = config["normalizer"]["default"]["params"]["routes"]["video"]
            monkeypatch.setenv("JIUWEN_MEMORY_VIDEO_ROOTS", json.dumps(
                route["params"]["local_media_roots"],
            ))
            for name, value in {
                "ASR_API_BASE": "https://example.invalid/v1",
                "ASR_MODEL_NAME": "offline-asr",
                "VIDEO_API_BASE": "https://example.invalid/v1",
                "VIDEO_MODEL_NAME": "offline-vision",
            }.items():
                monkeypatch.setenv(name, value)
            if configuration.startswith("file-"):
                extension = configuration.removeprefix("file-")
                path = tmp_path / f"agent.{extension}"
                file_config = {"markdown_store": {"default": {"params": {
                    "root": str(tmp_path / "file-memory"),
                }}}}
                serialize = json.dumps if extension == "json" else yaml.safe_dump
                path.write_text(serialize(file_config), encoding="utf-8")
                config_path = str(path)
            config = None
        elif configuration == "globals":
            route = config["normalizer"]["default"]["params"]["routes"]["video"]
            config["globals"] = {"local_media_roots": route["params"].pop("local_media_roots")}
        elif configuration in {"no-pipeline", "wrapped-no-pipeline"}:
            del config["pipeline"]
        elif configuration == "wrong-evolver":
            config["pipeline"]["default"]["params"]["profiles"]["video"]["evolver"] = "default"

        async def run():
            holder = None
            if configuration.startswith("wrapped"):
                holder = SimpleNamespace(
                    acquire=lambda _config, _security, factory: _DelegatingClient(factory()),
                )
            provider = AgentMemoryMemoryProvider(
                config_dict=config,
                config_path=config_path,
                security_provider=_security_provider(ApiScope(org="tenant", user="user")),
                document_runtime_holder=holder,
            )
            enabled = configuration not in {"no-pipeline", "wrong-evolver", "wrapped-no-pipeline"}
            schemas = {s["name"]: s for s in provider.get_tool_schemas()}
            runtime = provider.runtime
            assert runtime is not None
            assert ("agent_memory_video_submit" in schemas) is enabled
            assert ("agent_memory_video_status" in schemas) is enabled
            early = await provider.handle_tool_call("agent_memory_video_submit", {"uri": uri})
            assert json.loads(early) == {"success": False, "error": "provider not initialized"}
            await provider.initialize(user_id="user", scope_id="tenant", session_id="")
            try:
                assert provider.runtime is runtime
                if config_path:
                    assert runtime.configuration is not None
                    document_root = (
                        tmp_path / "file-memory" if configuration.startswith("file-") else tmp_path
                    )
                    assert (document_root / "memory/.shadow/portal-config.db").is_file()
                if not enabled:
                    denied = json.loads(await provider.handle_tool_call(
                        "agent_memory_video_submit", {"uri": uri},
                    ))
                    assert denied == {"success": False, "error": "Video memory tools are disabled"}
                    assert not list(tmp_path.rglob("MEMORY.md"))
                    return
                for invalid_uri, reason in (
                    (outside.as_uri(), "outside the configured import scope"),
                    (media.as_uri() + "/%2e%2e/outside.mp4", "outside the configured import scope"),
                    (other_format.as_uri(), "unsupported local video file extension"),
                ):
                    denied = json.loads(await provider.handle_tool_call(
                        "agent_memory_video_submit", {"uri": invalid_uri},
                    ))
                    assert reason in denied["error"] and "job_id" not in denied
                parameters = schemas["agent_memory_video_submit"]["parameters"]
                assert parameters["properties"]["project"]["type"] == "string"
                assert parameters["required"] == ["uri"]
                # Exercise both explicit project routing and the no-project default.
                project = (
                    {"project": "video-review"} if configuration in {"globals", "compact"} else {}
                )
                submit_args = {"uri": uri, **project}
                submission = json.loads(await provider.handle_tool_call(
                    "agent_memory_video_submit", submit_args,
                ))
                job_id = submission["job_id"]
                repeated = json.loads(await provider.handle_tool_call(
                    "agent_memory_video_submit", submit_args,
                ))
                assert repeated["job_id"] == job_id and repeated["reused"]
                async with asyncio.timeout(10):
                    while True:
                        status = json.loads(await provider.handle_tool_call(
                            "agent_memory_video_status", {"job_id": job_id},
                        ))
                        if status["status"] not in {"pending", "running"}:
                            break
                        await asyncio.sleep(0.02)
                assert status["status"] == "succeeded", status
                assert len(status["unit_ids"]) == 2
                document = json.loads(await provider.handle_tool_call(
                    "agent_memory_read_md_file", {"md_filename": "MEMORY.md", **project},
                ))
                assert {block["item_id"] for block in document["blocks"]} == set(status["unit_ids"])
                md_path = next(tmp_path.rglob("MEMORY.md"))
                assert md_path.parent.name == project.get("project", "memory")
                if configuration.startswith("file-"):
                    assert md_path.is_relative_to(tmp_path / "file-memory")
                markdown = md_path.read_text(encoding="utf-8")
                assert "A corgi chases a ball" in markdown

                def conflict(*_args, **_kwargs):
                    raise ConflictError(
                        "ingest_payload", "fixture", f"previous ingest job {job_id}",
                    )

                monkeypatch.setattr(provider._client._api, "submit_ingest", conflict)
                blocked = json.loads(await provider.handle_tool_call(
                    "agent_memory_video_submit", submit_args,
                ))
                assert blocked["success"] is False
                assert blocked["code"] == "video_ingest_conflict"
                assert job_id in blocked["error"] and "reconcile" in blocked["error"]
                assert "agent_memory_video_status" in blocked["error"]
                assert "new file URI" in blocked["error"]
            finally:
                await provider.shutdown()

        asyncio.run(run())

    def test_conclude_then_search_tool_roundtrip(self):
        async def _run() -> None:
            provider = AgentMemoryMemoryProvider(
                security_provider=_security_provider(
                    ApiScope(org="tenant-sdk", user="sdk-unit-user"), role=Role.ROOT
                ),
            )
            await provider.initialize(user_id="sdk-unit-user", scope_id="tenant-sdk")
            try:
                result = json.loads(
                    await provider.handle_tool_call(
                        "agent_memory_conclude", {"conclusion": "用户偏好深色主题"}
                    )
                )
                assert result == {"success": True}

                client = provider._client
                assert provider.runtime is client._runtime
                assert provider.runtime.api is client._api
                scope = client._to_api_scope(provider.bound_scope())
                listed = await asyncio.to_thread(
                    client._api.list,
                    scope,
                    security=client._security(),
                    filters={"system_metadata.source_app": "jiuwenswarm"},
                )
                assert any(
                    unit.system_metadata.get("agent_label") == "jiuwenswarm"
                    and "深色主题" in unit.content
                    for unit in listed.items
                ), "conclude 应写入可按来源筛选的派生记忆"

                result = json.loads(
                    await provider.handle_tool_call("agent_memory_search", {"query": "深色主题"})
                )
                assert any("深色主题" in item["memory"] for item in result["results"]), result
                personal_page = await asyncio.to_thread(
                    client._api.list, security=client._security(),
                    extensions={"personal": {"source": "jiuwenswarm"}},
                )
                assert any("深色主题" in unit.content for unit in personal_page.items)
                context = Context(extensions={"personal": {}})
                personal_hits = await asyncio.to_thread(
                    client._api.search, "深色主题", context, security=client._security(),
                )
                assert any("深色主题" in hit.item.content for hit in personal_hits.items)
                assert all(hit.scope == scope for hit in personal_hits.items)
            finally:
                await provider.shutdown()

        asyncio.run(_run())

    def test_sync_turn_with_envelope_neither_raises_nor_stores_shell(self):
        async def _run() -> None:
            provider = AgentMemoryMemoryProvider(
                security_provider=_security_provider(
                    ApiScope(org="tenant-sdk", user="sdk-envelope-user"), role=Role.ROOT
                ),
            )
            await provider.initialize(user_id="sdk-envelope-user", scope_id="tenant-sdk")
            try:
                # 只验证不抛错与不崩溃——infer 派生质量取决于装配的 extractor，
                # 契约层面的完整断言在集成测试（真实服务同栈行为已实测）。
                await provider.sync_turn(ENVELOPE_ZH, "好的，已记住。")
                assert provider.is_initialized
            finally:
                await provider.shutdown()

        asyncio.run(_run())

    def test_sdk_add_returns_add_result_with_rebuilt_content(self):
        async def _run() -> None:
            provider = AgentMemoryMemoryProvider(
                security_provider=_security_provider(
                    ApiScope(org="tenant-sdk", user="sdk-add-user"), role=Role.ROOT
                ),
            )
            await provider.initialize(user_id="sdk-add-user", scope_id="tenant-sdk")
            try:
                client = provider._client
                result = await client.add("SDK 原文直写", provider.bound_scope(), tags=["t"])
                assert result is not None
                assert result.item_id
                assert result.content == "SDK 原文直写"
            finally:
                await provider.shutdown()

        asyncio.run(_run())

    def test_experience_enabled_sdk_assembles_and_tool_roundtrip(self):
        """开启形态（experience_space 非空）的真实进程内装配链路（2026-10-27）。

        缺省翻转（「配置了才启用」）后 TestSdkMode 默认构造走关闭形态，开启
        形态的「经验算子组装配 + 查经验工具 + 经验检索」链路由此钉住——条件
        拼装把经验段拼坏会在装配期或检索期炸。
        """

        async def _run() -> None:
            provider = AgentMemoryMemoryProvider(
                security_provider=_security_provider(
                    ApiScope(org="tenant-sdk", user="sdk-exp-user"), role=Role.ROOT
                ),
                experience_space="shared-experience",
            )
            await provider.initialize(user_id="sdk-exp-user", scope_id="tenant-sdk")
            try:
                names = [s["name"] for s in provider.get_tool_schemas()]
                assert "agent_memory_experience" in names, "开启形态注册查经验工具"
                # initialize 已过 _setup_experience_jobs（restore_dreaming +
                # register_consolidation，失败按设计只记日志）；空库检索走
                # retriever.experience 全链（经验数据面 + 三段过滤），无结果容错。
                result = json.loads(
                    await provider.handle_tool_call(
                        "agent_memory_experience",
                        {"query": "部署经验", "category": "other"},
                    )
                )
                assert result == {"success": True, "results": [], "count": 0}, result
            finally:
                await provider.shutdown()

        asyncio.run(_run())


    def test_prefetch_forwards_project_to_search_filters(self, tmp_path):
        config = tmp_path / "memory.json"
        config.write_text('{"globals": {"write_document": false}}', encoding="utf-8")

        async def _run() -> None:
            provider = AgentMemoryMemoryProvider(
                config_path=str(config),
                collective_coordinates={"project": "proj-a"},
                security_provider=_security_provider(
                    ApiScope(org="tenant-sdk", user="sdk-prefetch-user"), role=Role.ROOT
                ),
            )
            await provider.initialize(
                user_id="sdk-prefetch-user", scope_id="tenant-sdk", session_id="",
            )
            try:
                seen: list[dict | None] = []
                original = provider._client.search

                async def _spy(query, scope, *, top_k=10, filters=None):
                    seen.append(filters)
                    return await original(query, scope, top_k=top_k, filters=filters)

                provider._client.search = _spy
                await provider.prefetch("部署区域", project="proj-a")
                await provider.prefetch("部署区域", project="  ")
                await provider.prefetch("部署区域")
                assert seen[0]["system_metadata.project"] == {"eq": "proj-a"}, seen[0]
                assert "system_metadata.project" not in seen[1], seen[1]
                assert "system_metadata.project" not in seen[2], seen[2]
                result = json.loads(await provider.handle_tool_call(
                    "agent_memory_search", {"query": "部署区域", "project": "proj-a"},
                ))
                assert result["success"] is True and result["count"] == 0, result
            finally:
                await provider.shutdown()

        asyncio.run(_run())

    def test_prefetch_recalls_project_memory_only_in_same_project(self):
        async def _run() -> None:
            provider = AgentMemoryMemoryProvider(
                security_provider=_security_provider(
                    ApiScope(org="tenant-sdk", user="sdk-project-user"), role=Role.ROOT
                ),
            )
            await provider.initialize(user_id="sdk-project-user", scope_id="tenant-sdk")
            try:
                for conclusion, project in (
                    ("项目部署区域选了杭州", "proj-a"),
                    ("通用部署区域默认上海", ""),
                ):
                    args = {"conclusion": conclusion}
                    if project:
                        args["project"] = project
                    stored = json.loads(
                        await provider.handle_tool_call("agent_memory_conclude", args)
                    )
                    assert stored == {"success": True}, stored

                same = await provider.prefetch("部署区域", project="proj-a")
                assert "杭州" in same, f"同项目会话应召回项目内记忆: {same!r}"
                assert "上海" not in same, f"项目会话不应混入旧空项目记忆: {same!r}"

                other = await provider.prefetch("部署区域", project="proj-b")
                assert "杭州" not in other, f"其他项目不应看到 proj-a 的记忆: {other!r}"
                assert "上海" not in other, f"其他项目不应混入旧空项目记忆: {other!r}"

                explicit = await provider.handle_tool_call(
                    "agent_memory_search", {"query": "部署区域", "project": "proj-a"}
                )
                memories = [item["memory"] for item in json.loads(explicit)["results"]]
                assert any("杭州" in item for item in memories), memories
                assert all("上海" not in item for item in memories), memories

                # 不带 project 时过滤条件里没有项目谓词，由影子索引兜底 project=''：
                # 只召回跨项目可见的记忆，不会放宽成全库召回。
                projectless = await provider.prefetch("部署区域")
                assert "杭州" not in projectless, f"无项目会话不应看到项目记忆: {projectless!r}"
                assert "上海" in projectless, f"无项目会话应召回跨项目记忆: {projectless!r}"
            finally:
                await provider.shutdown()

        asyncio.run(_run())

    @pytest.mark.parametrize("explicit_write", [False, True])
    def test_sync_turn_keeps_project_fact_out_of_unbound_prefetch(
        self, monkeypatch, tmp_path, explicit_write,
    ):
        import agent_memory_provider as adapter

        offline_config = adapter._agent_default_config

        def config():
            result = offline_config()
            result["extractor"]["document_fact"] = {"target": "document_fact"}
            return result

        path_fact = "这个项目的论文终稿放在 /work/paper/final"
        profile_fact = "用户常用邮箱是 user@example.org"

        def extract(_self, messages):
            source_id = re.search(r"\[ID: ([^\]]+)\]", messages[1].content).group(1)
            user = "[ROLE: user]" in messages[1].content
            candidates = [(path_fact, True)]
            if profile_fact in messages[1].content:
                candidates.append((profile_fact, False))
            return json.dumps([
                {
                    "source_id": source_id,
                    "content": content,
                    "evidence": content,
                    **({"evidence_type": "user_statement"} if user else {}),
                    "memory_class": "user_profile",
                    "project_fact": project_fact,
                    "tier": "semantic",
                    "confidence": 1.0,
                }
                for content, project_fact in candidates
            ])

        monkeypatch.setattr(adapter, "_agent_default_config", config)
        monkeypatch.setattr(AgentLlmExtractor, "_call_llm_with_retry", extract)

        async def run():
            provider = AgentMemoryMemoryProvider(
                security_provider=_security_provider(
                    ApiScope(org="tenant-sdk", user="sdk-project-user"), role=Role.ROOT
                ),
            )
            await provider.initialize(user_id="sdk-project-user", scope_id="tenant-sdk")
            try:
                if explicit_write:
                    stored = json.loads(await provider.handle_tool_call(
                        "agent_memory_conclude", {"conclusion": path_fact, "project": "KVCache"},
                    ))
                    assert stored == {"success": True}, stored
                else:
                    await provider.sync_turn(path_fact, "记下了。", project="KVCache")
                assert path_fact in await provider.prefetch(path_fact, project="KVCache")
                assert path_fact not in await provider.prefetch(path_fact)

                await provider.sync_turn(f"{path_fact}。{profile_fact}。", "记下了。")
                unbound = await provider.prefetch(path_fact)
                assert path_fact not in unbound
                assert profile_fact in unbound
                assert path_fact not in (tmp_path / "USER.md").read_text(encoding="utf-8")
            finally:
                await provider.shutdown()

        asyncio.run(run())


def test_sdk_work_delete_tool_forgets_shared_profile_memory(monkeypatch, tmp_path):
    """agent-memory #379：Work 会话经 delete 工具删除共享画像里的一条整记忆（进程内 SDK）。"""
    from jiuwen_memory.control.types import BatchWriteItem

    facts = iter(("用户的居住城市是呼伦贝尔", "用户喜欢喝咖啡"))

    def profile_response(messages):
        source = re.search(r"\[ID: ([^\]]+)\]", messages[1].content).group(1)
        return json.dumps([{
            "source_id": source, "content": next(facts), "project_fact": False,
            "memory_class": "user_profile", "tier": "semantic", "confidence": 1.0,
        }])

    model = Mock(side_effect=profile_response)
    monkeypatch.setattr(AgentLlmExtractor, "_call_llm_with_retry", model)
    caller = ApiScope(org="tenant-sdk", user="sdk-delete")
    provider = AgentMemoryMemoryProvider(
        config_dict={"extractor": {"document_fact": {"target": "document_fact"}}},
        security_provider=_security_provider(caller, role=Role.ROOT),
    )

    async def run():
        await provider.initialize(user_id=caller.user, scope_id=caller.org)
        try:
            client = provider._client
            for _ in range(2):
                result = await client._api.batch_add_async(
                    [BatchWriteItem(
                        content="source text", scope=client._to_api_scope(provider.bound_scope()),
                    )],
                    security=client._security(),
                    system_metadata={"infer": "true", "pipeline": "document_fact"},
                    continue_on_error=True,
                )
                assert not result.outcomes[0].error, result.outcomes[0].error
            read = json.loads(await provider.handle_tool_call(
                "agent_memory_read_md_file", {"md_filename": "USER.md"},
            ))
            assert [block["memory"] for block in read["blocks"]] == [
                "用户的居住城市是呼伦贝尔", "用户喜欢喝咖啡",
            ]

            deleted = json.loads(await provider.handle_tool_call(
                "agent_memory_delete_md_file",
                {"md_filename": "USER.md", "old_text": "呼伦贝尔"},
            ))
            assert deleted["success"] is True and len(deleted["deleted"]) == 1, deleted
            text = (tmp_path / "USER.md").read_text(encoding="utf-8")
            assert "呼伦贝尔" not in text and "用户喜欢喝咖啡" in text, text
            read = json.loads(await provider.handle_tool_call(
                "agent_memory_read_md_file", {"md_filename": "USER.md"},
            ))
            assert [block["memory"] for block in read["blocks"]] == ["用户喜欢喝咖啡"]

            missing = json.loads(await provider.handle_tool_call(
                "agent_memory_delete_md_file",
                {"md_filename": "USER.md", "old_text": "不存在的记忆"},
            ))
            # 进程内模式直接透出内核 NotFoundError 文案；HTTP 模式则是 "rejected: HTTP 400 (...)"。
            assert missing["success"] is False and "No matching" in missing["error"], missing
            # 删到只剩一条仍可继续删除：整块遗忘不受「必须保留非空块」约束。
            last = json.loads(await provider.handle_tool_call(
                "agent_memory_delete_md_file", {
                    "md_filename": "USER.md",
                    "item_id": read["blocks"][0]["item_id"],
                },
            ))
            assert last["success"] is True and last["count"] == 1, last
            assert (tmp_path / "USER.md").read_text(encoding="utf-8") == ""
        finally:
            await provider.shutdown()

    asyncio.run(run())


_DOCUMENT_FACT = "用户喜欢园艺"


def _fact_response(messages):
    source = re.search(r"\[ID: ([^\]]+)\]", messages[1].content).group(1)
    user = "[ROLE: user]" in messages[1].content
    return json.dumps([{
        "source_id": source, "content": _DOCUMENT_FACT, "project_fact": False,
        "evidence": _DOCUMENT_FACT,
        **({"evidence_type": "user_statement"} if user else {}),
        "memory_class": "user_profile", "tier": "semantic", "confidence": 1.0,
    }])


@pytest.fixture(name="document_writer")
def _document_writer(monkeypatch, tmp_path):
    from jiuwen_memory.control.types import BatchWriteItem

    model = Mock(side_effect=_fact_response)
    monkeypatch.setattr(AgentLlmExtractor, "_call_llm_with_retry", model)
    scope = ApiScope(org="tenant-sdk", user="alice")
    security_provider = _security_provider(scope, role=Role.ROOT)
    provider = AgentMemoryMemoryProvider(
        config_dict={"extractor": {"document_fact": {"target": "document_fact"}}},
        security_provider=security_provider,
    )
    with asyncio.Runner() as runner:
        runner.run(provider.initialize(user_id=scope.user, scope_id=scope.org))
        client = provider._client
        orchestrator = client._api._commands._orchestrator
        write_scope = client._to_api_scope(provider.bound_scope())

        async def write_batch(count=1, *, continue_on_error=True):
            items = [
                BatchWriteItem(content=f"第{index}轮，{_DOCUMENT_FACT}", scope=write_scope)
                for index in range(1, count + 1)
            ]
            result = await client._api.batch_add_async(
                items,
                security=security_provider(),
                system_metadata={"infer": "true", "pipeline": "document_fact"},
                continue_on_error=continue_on_error,
            )
            return result.outcomes

        async def write(*, continue_on_error=True):
            outcome, = await write_batch(1, continue_on_error=continue_on_error)
            return outcome

        try:
            yield SimpleNamespace(
                run=runner.run, write=write, write_batch=write_batch,
                sync_turn=provider.sync_turn, model=model,
                orchestrator=orchestrator, path=tmp_path / "USER.md",
                guard=partial(orchestrator._lock.guard, scope, "infer_write"),
            )
        finally:
            runner.run(provider.shutdown())


class _WriteGate:
    """在指定工作线程处暂停首笔写入，断言失败时也会放行并回收任务。"""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def pause(self):
        self.entered.set()
        assert self.release.wait(10), "测试未释放工作线程"

    @asynccontextmanager
    async def writing(self, operation):
        pending = asyncio.create_task(operation)
        try:
            assert await asyncio.to_thread(self.entered.wait, 3), "写入未到达预期阶段"
            yield pending
        finally:
            self.release.set()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("mode", ["grouped", "fail_fast", "fallback"])
def test_document_fact_slow_extract_allows_same_user_commit(document_writer, mode):
    doc = document_writer
    gate = _WriteGate()

    def extract(messages):
        if mode == "fallback" and doc.model.call_count == 1:
            raise ValueError("invalid model output")
        if not gate.entered.is_set():
            gate.pause()
        return _fact_response(messages)

    doc.model.side_effect = extract

    async def run():
        count = 2 if mode == "fallback" else 1
        async with gate.writing(
            doc.write_batch(count, continue_on_error=mode != "fail_fast")
        ) as first:
            turn = doc.sync_turn(f"第二轮，{_DOCUMENT_FACT}", "记下了。")
            await asyncio.wait_for(turn, timeout=3)
            assert doc.path.read_text(encoding="utf-8").count(_DOCUMENT_FACT) == 1
        outcomes = first.result()
        assert len(outcomes) == count
        assert all(not item.error and item.units == [] for item in outcomes)
        assert doc.path.read_text(encoding="utf-8").count(_DOCUMENT_FACT) == 1
        assert doc.orchestrator.degrade_counters().get("merge_fallback", 0) == (mode == "fallback")

    doc.run(run())


@pytest.mark.parametrize("case", ["timeout", "backend_error", "empty_candidates"])
def test_document_commit_lock_contention(monkeypatch, document_writer, case):
    from jiuwen_memory.common.errors import BackendError
    from jiuwen_memory.common.lock import LockTimeoutError

    doc = document_writer
    gate = _WriteGate()

    def extract(messages):
        gate.pause()
        return "[]" if case == "empty_candidates" else _fact_response(messages)

    doc.model.side_effect = extract
    monkeypatch.setattr(doc.orchestrator, "_lock_wait_ms", 0)

    async def run():
        async with gate.writing(doc.write()) as pending, doc.guard():
            if case == "backend_error":
                failure = AsyncMock(side_effect=BackendError("lock backend unavailable"))
                monkeypatch.setattr(doc.orchestrator._lock, "_acquire", failure)
            gate.release.set()
            outcome = await asyncio.wait_for(pending, timeout=3)
        if case == "empty_candidates":
            assert not outcome.error and not outcome.units
        else:
            error = BackendError if case == "backend_error" else LockTimeoutError
            assert isinstance(outcome.error_obj, error)
        assert doc.model.call_count == 1
        expected = {"lock_timeout": 1} if case == "timeout" else {}
        assert doc.orchestrator.degrade_counters() == expected
        assert not doc.path.exists() or _DOCUMENT_FACT not in doc.path.read_text(encoding="utf-8")

    doc.run(run())


@pytest.mark.parametrize("stage", ["admission", "commit"])
def test_document_cancel_while_waiting_for_lock(monkeypatch, document_writer, stage):
    doc = document_writer

    async def run():
        waiting, release = asyncio.Event(), asyncio.Event()
        acquire = doc.orchestrator._lock._acquire

        async def blocked_acquire(*args, **kwargs):
            if stage == "admission" or doc.model.called:
                waiting.set()
                await release.wait()
            return await acquire(*args, **kwargs)

        monkeypatch.setattr(doc.orchestrator._lock, "_acquire", blocked_acquire)
        pending = asyncio.create_task(doc.write())
        try:
            await asyncio.wait_for(waiting.wait(), timeout=3)
            pending.cancel()
            done, _ = await asyncio.wait([pending], timeout=1)
            assert pending in done and pending.cancelled()
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
        assert doc.model.call_count == (1 if stage == "commit" else 0)
        assert not doc.path.exists() or _DOCUMENT_FACT not in doc.path.read_text(encoding="utf-8")

    doc.run(run())


@pytest.mark.parametrize("continue_on_error", [True, False])
def test_document_cancel_during_commit_keeps_lock_and_records_ids(
    monkeypatch, document_writer, continue_on_error,
):
    from jiuwen_memory.common.lock import LockTimeoutError
    from jiuwen_memory.construction.evolver_impl.orchestrating_evolver import OrchestratingEvolver
    from jiuwen_memory.control.ingest_job import IngestCancellation, ingest_cancellation

    doc = document_writer
    gate = _WriteGate()
    commit = OrchestratingEvolver._commit_candidates

    def blocked_commit(evolver, state):
        gate.pause()
        return commit(evolver, state)

    monkeypatch.setattr(OrchestratingEvolver, "_commit_candidates", blocked_commit)

    async def run():
        job = IngestCancellation(requested=threading.Event())
        token = ingest_cancellation.set(job)
        try:
            async with gate.writing(doc.write(continue_on_error=continue_on_error)) as pending:
                pending.cancel()
                await asyncio.sleep(0)  # 让第一次取消进入等待在途提交的清理分支
                pending.cancel()
                done, _ = await asyncio.wait([pending], timeout=0.1)
                assert not done
                with pytest.raises(LockTimeoutError):
                    async with doc.guard(wait_timeout_ms=0):
                        pytest.fail("工作线程仍在写入时锁已释放")
        finally:
            ingest_cancellation.reset(token)
        assert pending.cancelled() and len(job.unit_ids) == 1
        async with doc.guard(wait_timeout_ms=0):
            assert doc.path.read_text(encoding="utf-8").count(_DOCUMENT_FACT) == 1

    doc.run(run())


# --------------------------------------------------------------------------- #
# _merge_config_over_default：上层 config_dict 深合并到内置 agent 默认装配
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("scene, kind, expected", [
    ("agent", "lock", "Timed out waiting for the memory write lock."),
    ("agent", "other", "Memory write failed; check the service logs for details."),
    ("team", "lock", "Timed out waiting for the memory write lock."),
    ("agent", "model", "Memory model request failed (upstream HTTP 405)."),
    ("team", "model", "Memory model request failed (upstream HTTP 405)."),
    ("agent", "empty_model",
     "Memory model service returned an empty response; automatic retries have ended."),
    ("team", "empty_model",
     "Memory model service returned an empty response; automatic retries have ended."),
])
def test_sdk_write_error_reaches_tool_without_breaking_sync(
    monkeypatch, caplog, scene, kind, expected,
):
    from jiuwen_memory.common.lock import LockTimeoutError

    async def run():
        provider = AgentMemoryMemoryProvider(
            scene=scene,
            collective_coordinates={"team": "reviewers"} if scene == "team" else None,
            security_provider=_security_provider(ApiScope(org="local", user="developer")),
        )
        await provider.initialize(user_id="developer", scope_id="local")
        try:
            from jiuwen_memory.api import LLMServiceError

            error = LockTimeoutError if kind == "lock" else RuntimeError
            failure = LLMServiceError(405) if kind == "model" else error("private backend details")
            if kind == "empty_model":
                failure = LLMServiceError(empty_response=True)
                failure.exhaust_empty_response_retries()
            write = AsyncMock(side_effect=failure)
            batch_write = AsyncMock(side_effect=failure)
            monkeypatch.setattr(provider._client._api, "add_async", write)
            monkeypatch.setattr(provider._client._api, "batch_add_async", batch_write)
            tool = "team_memory_write" if scene == "team" else "agent_memory_conclude"
            field = "content" if scene == "team" else "conclusion"
            result = json.loads(await provider.handle_tool_call(tool, {field: "A durable fact"}))
            assert result == {"success": False, "error": expected}
            caplog.clear()
            assert await provider.sync_turn("A durable fact", "Understood", sources=[{
                "id": "user", "role": "user", "text": "A durable fact",
            }]) is None
            verb = "add" if scene == "team" else "batch_add"
            assert f"sync_turn {verb} failed" in caplog.text
            assert write.await_count == (2 if scene == "team" else 1)
            assert batch_write.await_count == (0 if scene == "team" else 1)
        finally:
            await provider.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("case, expected, failures", [
    ("lock", "Timed out waiting for the memory write lock.", 0),
    ("timeout", "Memory service request timed out; write outcome is unknown.", 1),
    ("connect", "Unable to connect to the memory service.", 1),
    ("http_error", "Memory write failed: HTTP 503.", 1),
    ("model", "Memory model request failed (upstream HTTP 405).", 0),
    ("empty_model",
     "Memory model service returned an empty response; automatic retries have ended.", 0),
    ("model_timeout", "Memory model request timed out.", 0),
    ("html_error", "Memory write failed: HTTP 502.", 1),
    ("invalid_json", "Memory add returned invalid JSON; write outcome is unknown.", 1),
    ("malformed", "Memory add returned invalid memory units.", 0),
    ("empty", "", 0),
])
@pytest.mark.parametrize("scene", ["agent", "team"])
def test_http_write_error_reaches_tool_and_preserves_breaker(
    caplog, scene, case, expected, failures,
):
    httpx = pytest.importorskip("httpx")
    from jiuwen_memory.common.lock import LockTimeoutError
    from jiuwen_memory_entry.core.error_response import error_response

    timeouts = []

    def respond(request):
        timeouts.append((request.url.path, request.extensions["timeout"]["read"]))
        if case in {"timeout", "connect"}:
            error = httpx.ReadTimeout if case == "timeout" else httpx.ConnectError
            raise error("private transport details", request=request)
        if case == "lock":
            status, body, _ = error_response(LockTimeoutError, "private lock key")
            return httpx.Response(status, json=body)
        if case in {"model", "empty_model"}:
            return httpx.Response(502, json={
                "error": "LLMServiceError", "message": expected, "retryable": False,
            })
        if case == "model_timeout":
            return httpx.Response(504, json={
                "error": "LLMTimeoutError", "message": "Memory model request timed out.",
            })
        if case == "http_error":
            return httpx.Response(503, json={"error": "BackendError"})
        if case == "html_error":
            return httpx.Response(502, text="private proxy details")
        if case == "malformed":
            return httpx.Response(200, json={"unexpected": "result"})
        if case == "invalid_json":
            return httpx.Response(200, text="invalid JSON")
        return httpx.Response(200, json=[])

    async def run():
        provider = AgentMemoryMemoryProvider(
            base_url="http://memory.test", scene=scene,
            collective_coordinates={"team": "reviewers"} if scene == "team" else None,
        )
        client = _HttpClient("http://memory.test")
        async with httpx.AsyncClient(
            base_url="http://memory.test", transport=httpx.MockTransport(respond),
        ) as http:
            client._http = http
            client._is_initialized = True
            provider._client = client
            provider._initialized = True
            tool = "team_memory_write" if scene == "team" else "agent_memory_conclude"
            field = "content" if scene == "team" else "conclusion"
            result = json.loads(await provider.handle_tool_call(tool, {field: "A durable fact"}))
            if expected:
                assert result == {"success": False, "error": expected}
            elif scene == "team":
                assert result == {"success": True, "written": 0, "status": "no_new_memory"}
            else:
                assert result == {"success": True}
            assert client._consecutive_failures == failures
            assert timeouts == [("/v1/add", 300.0)]
            if case in {"timeout", "connect", "http_error", "html_error", "invalid_json"}:
                assert await client._post_verb("search", {}) is None
                assert timeouts[-1] == ("/v1/search", 30.0)
            if case in {"timeout", "malformed", "invalid_json"}:
                for verb in ("read_md_file", "edit_md_file"):
                    args = ("old", "new") if verb == "edit_md_file" else ()
                    message = {
                        "malformed": "invalid memory units", "invalid_json": "invalid JSON",
                        "timeout": "write outcome is unknown" if args else "request timed out",
                    }[case]
                    with pytest.raises(AgentMemoryClientError, match=message):
                        await getattr(client, verb)("MEMORY.md", provider.bound_scope(), *args)
                if case == "malformed":
                    return
            if expected:
                caplog.clear()
                assert await provider.sync_turn("A durable fact", "Understood", sources=[{
                    "id": "user", "role": "user", "text": "A durable fact",
                }]) is None
                verb = "add" if scene == "team" else "batch_add"
                assert f"sync_turn {verb} failed" in caplog.text
                assert timeouts[-1] == (f"/v1/{verb}", 300.0)

    asyncio.run(run())


@pytest.mark.parametrize("override, expected_ms", [(None, 130_000), (0, 0), (45_000, 45_000)])
def test_sdk_write_lock_budget_is_assembled_and_overridable(override, expected_ms):
    import agent_memory_provider as adapter

    supplied = {} if override is None else {
        "write": {"default": {"params": {"lock_wait_ms": override}}},
    }
    client = _InProcessClient(
        None,
        config_dict=adapter._merge_config_over_default(supplied),
        security_provider=_security_provider(ApiScope(org="local", user="developer")),
    )
    try:
        commands = private(private(client, "_api"), "_commands")
        writer = private(commands, "_orchestrator")
        assert private(writer, "_lock_wait_ms") == expected_ms
        assert private(private(writer, "_lock"), "_wait_timeout_ms") == 10_000
    finally:
        asyncio.run(client.close())


class TestMergeConfigOverDefault:
    @pytest.mark.parametrize("source", ["globals", "env"])
    def test_video_model_urls_and_names_are_trimmed(self, tmp_path, monkeypatch, source):
        import agent_memory_provider as _amp

        settings = {"local_media_roots": [{"scope": {"org": "tenant"}, "root": str(tmp_path)}]}
        inputs = [
            ("asr_base_url", "ASR_API_BASE", "https://asr.example.invalid/v1"),
            ("asr_model", "ASR_MODEL_NAME", "asr-model"),
            ("video_base_url", "VIDEO_API_BASE", "https://vision.example.invalid/v1"),
            ("video_model", "VIDEO_MODEL_NAME", "vision-model"),
        ]
        for key, env_name, value in inputs:
            if source == "env":
                monkeypatch.setenv(env_name, f"  {value}  ")
            else:
                settings[key] = f"  {value}  "

        merged = _amp._merge_config_over_default({"globals": settings})
        asr = merged["asr"]["video"]["params"]
        vision = merged["llm"]["video_vision"]["params"]
        assert asr["asr_base_url"] == "https://asr.example.invalid/v1"
        assert asr["asr_model"] == "asr-model"
        assert vision["llm_base_url"] == "https://vision.example.invalid/v1"
        assert vision["llm_model"] == "vision-model"

    def test_compact_video_overrides_env_and_preserves_input(self, tmp_path, monkeypatch):
        import copy

        import agent_memory_provider as _amp

        env_root = tmp_path / "env-imports"
        env_root.mkdir()
        monkeypatch.setenv("JIUWEN_MEMORY_VIDEO_ROOTS", json.dumps([
            {"scope": {"org": "tenant"}, "root": str(env_root)},
        ]))
        for name, value in {
            "ASR_API_BASE": "https://env-asr.example.invalid/v1",
            "ASR_MODEL_NAME": "env-asr-model",
            "ASR_API_KEY": "env-asr-key",
            "VIDEO_API_BASE": "https://env-vision.example.invalid/v1",
            "VIDEO_MODEL_NAME": "env-vision-model",
            "VIDEO_API_KEY": "env-vision-key",
        }.items():
            monkeypatch.setenv(name, value)
        roots = [{"scope": {"org": "tenant"}, "root": str(tmp_path)}]
        supplied = {"globals": {
            "local_media_roots": roots,
            "asr_base_url": "https://portal-asr.example.invalid/v1",
            "asr_model": "portal-asr",
            "video_base_url": "https://portal-video.example.invalid/v1",
            "video_model": "portal-vision",
            "video_api_key": "",
            "asr_api_key": None,
        }}
        original = copy.deepcopy(supplied)
        merged = _amp._merge_config_over_default(supplied)
        routes = merged["normalizer"]["default"]["params"]["routes"]
        assert routes["video"]["params"]["local_media_roots"] == roots
        assert merged["asr"]["video"]["params"] == {
            "asr_base_url": "https://portal-asr.example.invalid/v1",
            "asr_model": "portal-asr",
            "asr_api_key": "env-asr-key",
        }
        assert merged["llm"]["video_vision"]["params"] == {
            "llm_base_url": "https://portal-video.example.invalid/v1",
            "llm_model": "portal-vision",
            "llm_api_key": "env-vision-key",
            "llm_temperature": 0.0,
        }
        assert merged["pipeline"]["default"]["params"]["profiles"]["video"]["evolver"] == "video"
        assert supplied == original

        with_explicit_component = _amp._merge_config_over_default({
            **supplied, "asr": {"video": {"params": {"asr_model": "explicit-instance"}}},
        })
        assert with_explicit_component["asr"]["video"]["params"]["asr_model"] == "explicit-instance"

    def test_globals_creds_override_preserves_agent_stack(self, monkeypatch):
        import agent_memory_provider as _amp

        monkeypatch.setattr(_amp, "_agent_default_config", lambda *a, **k: {
            "globals": {"write_document": True, "embedder_dim": 1024, "llm_api_key": ""},
            "markdown_store": {"default": {"target": "local", "params": {"root": ""}}},
            "engine": {"default": {"target": "agent"}},
        })
        merged = _amp._merge_config_over_default({
            "globals": {"llm_api_key": "sk-cred", "embedder_dim": 64},
            "markdown_store": {"default": {"params": {"root": "/data/md"}}},
        })
        assert merged["globals"]["llm_api_key"] == "sk-cred", "globals 凭证键覆盖"
        assert merged["globals"]["embedder_dim"] == 64, "globals.embedder_dim 覆盖"
        assert merged["globals"]["write_document"] is True, "未提及的 globals 键保留"
        md_default = merged["markdown_store"]["default"]
        assert md_default["target"] == "local", "只改 root 不应丢 target"
        assert md_default["params"]["root"] == "/data/md", "params.root 覆盖"
        assert merged["engine"]["default"]["target"] == "agent", "未提及 namespace 保留"

    def test_default_output_budget_does_not_mask_explicit_settings(self, monkeypatch):
        import agent_memory_provider as _amp

        monkeypatch.delenv("JIUWEN_MEMORY_MAX_TOKENS", raising=False)
        assert "llm_max_tokens" not in _amp._agent_default_config()["globals"]
        monkeypatch.setenv("JIUWEN_MEMORY_MAX_TOKENS", "4096")
        assert _amp._agent_default_config()["globals"]["llm_max_tokens"] == 4096
        merged = _amp._merge_config_over_default({"globals": {"llm_max_tokens": 3072}})
        assert merged["globals"]["llm_max_tokens"] == 3072
        assert merged["globals"]["llm_max_tokens_as_default"] is True

    def test_agent_default_dedup_isolates_by_tier(self):
        """agent 默认装配的去重只与同 tier 的记忆比较。

        抽取会为可复用标识另出一条 semantic 稳定事实；不隔离时它会被同批的
        episodic 事件判重丢弃。
        """
        import agent_memory_provider as _amp

        params = _amp._agent_default_config()["dedup"]["default"]["params"]
        assert params.get("dedup_tier_filter") is True, params
        assert params.get("embedder") == "default", params

    def test_each_call_returns_fresh_dict(self, monkeypatch):
        import agent_memory_provider as _amp

        monkeypatch.setattr(_amp, "_agent_default_config", lambda *a, **k: {"globals": {"a": 1}})
        first = _amp._merge_config_over_default({"globals": {"b": 2}})
        second = _amp._merge_config_over_default({"globals": {"c": 3}})
        assert first is not second, "每次返回全新字面量"
        assert first["globals"] == {"a": 1, "b": 2}, "首次合并结果"
        assert second["globals"] == {"a": 1, "c": 3}, "无跨调用可变状态污染"


def test_source_metadata_added_to_each_provider_write_path(monkeypatch):
    import agent_memory_provider as provider_module

    async def run():
        provider = AgentMemoryMemoryProvider(agent_id="writer-agent", portal={"enabled": False})
        client = SimpleNamespace(
            initialize=AsyncMock(),
            close=AsyncMock(),
            is_unavailable=Mock(return_value=False),
            add=AsyncMock(return_value=SimpleNamespace(item_id="unit")),
            batch_add=AsyncMock(return_value=SimpleNamespace(item_id="unit")),
        )
        monkeypatch.setattr(provider_module, "_build_client", Mock(return_value=client))
        await provider.initialize()
        try:
            await provider.handle_tool_call("agent_memory_conclude", {"conclusion": "first"})
            await provider.handle_tool_call("agent_memory_procedural", {"content": "second"})
            await provider.sync_turn("third", "fourth")
            assert client.add.await_count == 2
            assert client.batch_add.await_count == 1
            for call in [*client.add.await_args_list, *client.batch_add.await_args_list]:
                metadata = call.kwargs["system_metadata"]
                assert metadata["source_app"] == "jiuwenswarm"
                assert metadata["agent_label"] == "writer-agent"
            batch_items = client.batch_add.await_args.args[0]
            assert batch_items == [
                {"content": "third", "system_metadata": {"message_role": "user"}},
                {"content": "fourth", "system_metadata": {"message_role": "assistant"}},
            ]
        finally:
            await provider.shutdown()

    asyncio.run(run())


def test_sync_turn_writes_filterable_source_metadata():
    async def run():
        provider = AgentMemoryMemoryProvider(
            agent_id="assistant-one",
            security_provider=_security_provider(
                ApiScope(org="tenant-sdk", user="source-test"), role=Role.ROOT
            ),
        )
        await provider.initialize(user_id="source-test", scope_id="tenant-sdk")
        try:
            await provider.sync_turn("我的饮食偏好是素食", "我会记住。")
            client = provider._client
            result = await asyncio.to_thread(
                client._api.list,
                client._to_api_scope(provider.bound_scope()),
                security=client._security(),
                filters={"system_metadata.source_app": "jiuwenswarm"},
            )
            assert any(
                unit.system_metadata.get("agent_label") == "assistant-one"
                and "素食" in unit.content
                for unit in result.items
            )
        finally:
            await provider.shutdown()

    asyncio.run(run())


def test_personal_memory_spans_agents_and_locates_hits():
    async def run():
        provider = AgentMemoryMemoryProvider(
            security_provider=_security_provider(
                ApiScope(org="tenant-sdk", user="aggregate-user"), role=Role.ROOT
            ),
        )
        await provider.initialize(user_id="aggregate-user", scope_id="tenant-sdk")
        try:
            client = provider._client
            first = client._to_api_scope(provider.bound_scope())
            second = ApiScope(org=first.org, user=first.user, agent="another-agent")
            await client._api.add_async(
                "海边旅行计划", first, security=client._security(),
                system_metadata={"source_app": "first"},
            )
            await client._api.add_async(
                "海边度假计划", second, security=client._security(),
                system_metadata={"source_app": "second"},
            )
            extensions = {"personal": {}}
            page = await asyncio.to_thread(
                client._api.list, security=client._security(), extensions=extensions,
            )
            assert {unit.system_metadata.get("source_app") for unit in page.items} >= {
                "first", "second"
            }
            result = await asyncio.to_thread(
                client._api.search, "海边", Context(extensions=extensions),
                security=client._security(),
            )
            assert {hit.scope.agent for hit in result.items} >= {first.agent, second.agent}
        finally:
            await provider.shutdown()

    asyncio.run(run())


def test_personal_server_automatically_uses_existing_document_root(tmp_path):
    import agent_memory_provider as provider_module

    from jiuwen_memory_entry.core.profiles import load_config
    from jiuwen_memory_entry.http_server.__main__ import HttpServer
    from jiuwen_memory_entry.http_server.dev_security import build_dev_security_runtime

    config = load_config([{"memory_api": provider_module._agent_default_config()}])
    server = HttpServer.build_personal(
        config,
        llm_instances=["default"],
        authorize=lambda security, operation: True,
        security_runtime=build_dev_security_runtime(),
    )
    try:
        assert server.portal_enabled
        assert server._runtime.configuration is not None
        assert (tmp_path / "memory" / ".shadow" / "portal-config.db").is_file()
        result = server._runtime.configuration.save(
            0, {"llm.default.params.llm_model": "persisted"}, security=object()
        )
        assert result["version"] == 1
    finally:
        server.close(wait=True)
    restarted = HttpServer.build_personal(
        config,
        llm_instances=["default"],
        authorize=lambda security, operation: True,
        security_runtime=build_dev_security_runtime(),
    )
    try:
        settings = restarted._runtime.configuration.read(security=object())
        assert settings["version"] == 1
        assert any(field["saved"] == "persisted" for field in settings["fields"])
    finally:
        restarted.close(wait=True)


def test_discovered_personal_memory_filters_shared_scope_by_trusted_author():
    async def run():
        actor = ApiScope(org="tenant-sdk", user="aggregate-user")
        provider = AgentMemoryMemoryProvider(
            security_provider=_security_provider(actor, role=Role.ROOT),
        )
        await provider.initialize(user_id="aggregate-user", scope_id="tenant-sdk")
        try:
            client = provider._client
            own = ApiScope(org=actor.org, user=actor.user, agent="one")
            second = ApiScope(org=actor.org, user=actor.user, agent="two")
            shared = ApiScope(org=actor.org, agent="shared")
            other = ApiScope(org=actor.org, user="another")
            for scope, content in [(own, "个人记忆一"), (second, "个人记忆二"),
                                   (shared, "共享范围我的记忆"), (other, "其他范围记忆")]:
                await client._api.add_async(content, scope, security=client._security())
            other_security = _security_provider(
                ApiScope(org=actor.org, user="another"), role=Role.ROOT
            )()
            await client._api.add_async("共享范围他人记忆", shared, security=other_security)
            extensions = {"personal": {}}
            page = await asyncio.to_thread(
                client._api.list, security=client._security(), extensions=extensions,
            )
            contents = [unit.content for unit in page.items]
            assert any("个人记忆一" in item for item in contents)
            assert any("个人记忆二" in item for item in contents)
            assert any("共享范围我的记忆" in item for item in contents)
            assert not any(
                "其他范围记忆" in item or "共享范围他人记忆" in item for item in contents
            )
            result = await asyncio.to_thread(
                client._api.search, "记忆", Context(extensions=extensions),
                security=client._security(),
            )
            assert not any("共享范围他人记忆" in hit.item.content for hit in result.items)
        finally:
            await provider.shutdown()

    asyncio.run(run())


def test_scope_discovery_rejects_untrusted_context_before_store_access():
    from jiuwen_memory.api import PermissionDeniedError, RequestSecurityContext

    async def run():
        actor = ApiScope(org="tenant-sdk", user="source-test")
        provider = AgentMemoryMemoryProvider(
            security_provider=_security_provider(actor, role=Role.ROOT)
        )
        await provider.initialize(user_id="source-test", scope_id="tenant-sdk")
        try:
            client = provider._client
            original = client._api._queries.candidate_scopes

            def fail_if_accessed():
                raise AssertionError("untrusted context reached storage")

            client._api._queries.candidate_scopes = fail_if_accessed
            try:
                forged = RequestSecurityContext(auth=AuthContext(actor=actor))
                with pytest.raises(PermissionDeniedError):
                    await asyncio.to_thread(
                        client._api.list, security=forged, extensions={"personal": {}},
                    )
            finally:
                client._api._queries.candidate_scopes = original
        finally:
            await provider.shutdown()

    asyncio.run(run())


def test_default_dev_server_auto_manages_existing_document_config(tmp_path, monkeypatch):
    import agent_memory_provider as provider_module

    from jiuwen_memory.api import Credentials
    from jiuwen_memory.construction.prompt_registry import PromptRegistry
    from jiuwen_memory_entry.core.dev_security import with_local_dev_security
    from jiuwen_memory_entry.core.profiles import load_config
    from jiuwen_memory_entry.http_server.__main__ import HttpServer

    settings = provider_module._agent_default_config()
    settings["extractor"] = {
        "default": {"target": "dynamic_llm", "params": {"llm": "default", "fallback": "legacy"}},
        "legacy": {"target": "keyword", "params": {"chunker": "default"}},
    }
    settings["prompts"] = {"extract": {"fact": "original"}}
    config = with_local_dev_security(load_config([{"memory_api": settings}]))
    server = HttpServer.build(config)
    try:
        assert server.portal_enabled
        assert server._runtime.configuration is not None
        assert (tmp_path / "memory" / ".shadow" / "portal-config.db").is_file()
        security = server._runtime.authenticate(Credentials())
        from jiuwen_memory.api import PermissionDeniedError, RequestSecurityContext

        forged = RequestSecurityContext(auth=AuthContext(actor=security.auth.actor))
        with pytest.raises(PermissionDeniedError):
            server._runtime.configuration.save(
                0, {"llm.default.params.llm_model": "forged"}, security=forged
            )
        settings = server.configuration.read(security=security)
        fields = {field["key"]: field for field in settings["fields"]}
        assert fields["llm.default.target"]["writable"]
        assert "prompts.extract.fact" not in fields
        source = server._runtime._runtime._kernel.config_source
        assert PromptRegistry(config_source=source).get("extract", "fact") == "original"
        result = server._runtime.configuration.save(
            0, {"llm.default.params.llm_model": "changed"}, security=security
        )
        assert result["applied"]
        assert PromptRegistry(config_source=source).get("extract", "fact") == "original"
        from jiuwen_memory.common.errors import BackendError

        def reject_unhealthy_audit():
            raise BackendError("audit unavailable")

        monkeypatch.setattr(server.api, "_ensure_audit_integrity_healthy", reject_unhealthy_audit)
        with pytest.raises(BackendError):
            server._runtime.configuration.save(
                1, {"llm.default.params.llm_model": "must not save"}, security=security
            )
        assert server._runtime.configuration.read(security=security)["version"] == 1
        assert PromptRegistry(config_source=source).get("extract", "fact") == "original"
    finally:
        server.close(wait=True)


class _FakeExperienceClient:
    """经验链路的桩 client：记录调用参数、按预设返回/抛错，不装配内核。

    只实现 provider 经验分支触到的方法面（handle_tool_call 的前置 guard 需要
    is_unavailable；initialize 真实路径需要 initialize/close 空实现）。
    """

    def __init__(self, *, skills=None, search_items=None, error=None):
        self.add_calls: list[tuple[str, object, dict | None]] = []
        self.search_calls: list[dict] = []
        self.consolidation_calls: list[tuple[object, int]] = []
        self.restore_calls = 0
        self._skills = skills or []
        self._search_items = search_items or []
        self._error = error

    def is_unavailable(self) -> bool:
        return False

    async def initialize(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def add_trajectory(self, content, scope, *, system_metadata=None):
        if self._error is not None:
            raise self._error
        self.add_calls.append((content, scope, system_metadata))

    async def search_experience(
        self, query, scope, *, category, capabilities, top_k=5
    ):
        self.search_calls.append(
            {
                "query": query,
                "scope": scope,
                "category": category,
                "capabilities": list(capabilities),
                "top_k": top_k,
            }
        )
        if self._error is not None:
            raise self._error
        return self._search_items

    async def list_published_skills(self, scope):
        if self._error is not None:
            raise self._error
        return self._skills

    async def restore_dreaming(self) -> bool:
        self.restore_calls += 1
        return True

    async def register_consolidation(self, scope, interval):
        self.consolidation_calls.append((scope, interval))


def _experience_provider(**kwargs) -> AgentMemoryMemoryProvider:
    """预置桩 client 的 provider：不走 _build_client，直接测 provider 层行为。

    经验能力显式开（构造缺省已是空串=关闭，对齐方案 §2.3）；测试关闭形态时
    显式传 ``experience_space=""`` 覆盖。
    """
    kwargs.setdefault("experience_space", "shared-experience")
    provider = AgentMemoryMemoryProvider(**kwargs)
    provider._client = _FakeExperienceClient()
    provider._initialized = True
    return provider


class TestExperienceDefaultConfig:
    """内置默认装配的经验段结构（经 _offline 包装仍保留：只改 llm/embedder 等
    连接键，不动 pipeline/evolver/domain_stores 结构，见 autouse fixture）。
    """

    def test_experience_profile_wired_into_pipeline(self):
        import agent_memory_provider as _amp

        cfg = _amp._agent_default_config(experience_space="shared-experience")
        profiles = cfg["pipeline"]["default"]["params"]["profiles"]
        assert set(profiles) == {"default", "experience"}, "metadata 双 profile"
        exp = profiles["experience"]
        assert exp["index_builder"] == "experience", "经验索引算子指名"
        assert exp["retriever"] == "experience", "经验检索算子指名"
        assert exp["evolver"] == "experience", "经验演进算子指名"
        assert cfg["pipeline"]["default"]["params"]["fallback"] == "default", (
            "对话单元无路由值时回落 default（行为不变）"
        )

    def test_experience_mode_explicitly_binds_kv_domain_and_periodic_operators(self):
        import agent_memory_provider as _amp

        cfg = _amp._agent_default_config(experience_space="shared-experience")
        assert cfg["engine"]["default"]["params"]["mode_evolvers"] == {
            "experience_consolidate": {
                "evolver": "experience", "domain_store": "experience", "retriever": "experience",
            },
        }, "经验周期任务显式读经验数据面，不依赖文档list合并KV"
        params = cfg["evolver"]["experience"]["params"]
        assert params["curator"] == "experience", "周期整理依赖具名接线"
        assert params["abstractor"] == "experience_skill", "技能归纳依赖具名接线"
        assert cfg["curator"]["experience"]["params"]["index_builder"] == "experience"
        assert cfg["abstractor"]["experience_skill"]["target"] == "skill"

    def test_document_skill_files_do_not_configure_a_skill_database(self, tmp_path):
        import agent_memory_provider as _amp

        cfg = _amp._merge_config_over_default(
            {"kv_store": {"default": "redis"}}, experience_space="shared-experience",
            skills_dir=str(tmp_path), skill_capabilities=["bash"],
        )
        domains = cfg["store_manager"]["default"]["params"]["domain_stores"]
        assert cfg["constructor"]["experience"]["params"]["skill_files"] == {
            "root": str(tmp_path), "capabilities": ["bash"],
        }
        assert "experience_skill" not in cfg["constructor"]
        assert domains["experience"]["kv_store"] == "default"
        assert "experience_skills" not in cfg["kv_store"]

    @pytest.mark.parametrize("skill_enabled", [True, False])
    @pytest.mark.parametrize("write_document", [False, True])
    def test_experience_mode_reads_only_its_candidates(
        self, monkeypatch, tmp_path, skill_enabled, write_document,
    ):
        from jiuwen_memory.common.type_def import (
            MemoryTier,
            MemoryUnit,
            Scope,
            Segment,
            Temporal,
            memory_key,
        )
        from jiuwen_memory.common.type_def.memory_codec import dumps
        from jiuwen_memory.construction import EvolveMode
        from jiuwen_memory.construction.curator import CurateOutcome
        from jiuwen_memory.control.types import JobStatus, MemoryPatch, UpdateMode

        async def run():
            provider = AgentMemoryMemoryProvider(
                security_provider=_security_provider(
                    ApiScope(org="mode-test", user="owner"), role=Role.ROOT,
                ),
                experience_space="mode-experience",
                config_dict={
                    "globals": {"experience": {"skill": skill_enabled}},
                    "markdown_store": {"default": {"params": {"root": str(tmp_path)}}},
                    "retriever": {"experience": {"params": {"write_document": write_document}}},
                },
            )
            await provider.initialize(user_id="owner", scope_id="mode-test")
            try:
                engine = provider._client._api._engine
                scope = Scope(org="mode-test", space="mode-experience")
                ordinary_scope = Scope(org="mode-test", space="mode-ordinary")
                ordinary = MemoryUnit(
                    id="document", scope=ordinary_scope, segments=[Segment(content="普通文档记忆")],
                    system_metadata={"memory_class": "long_term_memory"},
                )
                engine._domain_store.add(ordinary_scope, [ordinary])
                experience = MemoryUnit(
                    id="experience", scope=scope, tier=MemoryTier.SEMANTIC,
                    segments=[Segment(content="可复用经验")],
                    temporal=Temporal(t_ingest=datetime.now(UTC)),
                    system_metadata={"memory_type": "experience", "category": "other"},
                )
                if write_document:
                    engine._index_for_unit(experience).build([experience])
                else:
                    engine.kv.insert(scope, memory_key(experience.id), dumps(experience))
                skill = MemoryUnit(
                    id="published-skill", scope=scope, tags=["approved"],
                    segments=[Segment(content="Published SKILL.md")],
                    system_metadata={"memory_type": "skill", "skill_name": "published-skill"},
                )
                binding = private(engine, "_mode_evolvers")[EvolveMode.EXPERIENCE_CONSOLIDATE]
                if write_document:
                    private(binding.evolver, "_index").build([skill])
                    assert (await engine.list(scope, memory_types=["skill"])).items == []
                else:
                    engine.kv.insert(scope, memory_key(skill.id), dumps(skill))
                    listed = await engine.list(scope, memory_types=["skill"])
                    assert [u.id for u in listed.items] == [skill.id]
                    client = private(provider, "_client")
                    published = await client.list_published_skills(
                        private_method(provider, "_experience_scope")(),
                    )
                    assert [item["item_id"] for item in published] == [skill.id]
                    updated = await engine.update(
                        skill.id, scope,
                        MemoryPatch(content="Revised skill", mode=UpdateMode.OVERWRITE),
                    )
                    assert (await engine.get(updated.id, scope)).content == "Revised skill"
                assert (await engine.get(experience.id, scope)).id == experience.id
                assert engine._domain_store.get(scope, [skill.id]) == []
                document_ids = [u.id for u in engine._domain_store.list(ordinary_scope).items]
                assert document_ids == ["document"], (
                    "原文档list仍只列文档，不合并KV"
                )
                assert scope not in engine.candidate_scopes(), "普通文档数据面不存在经验桶"
                assert scope in engine.candidate_scopes_for_mode(EvolveMode.EXPERIENCE_CONSOLIDATE)
                seen = []

                def record(units):
                    seen.extend(unit.id for unit in units)
                    return CurateOutcome([] if skill_enabled else list(units), succeeded=True)

                def forbidden_generation(*_args, **_kwargs):
                    raise AssertionError("关闭技能时不应进入技能生成阶段")

                monkeypatch.setattr(binding.evolver._curator, "curate_with_status", record)
                monkeypatch.setattr(
                    binding.evolver._abstractor, "_generate_group", forbidden_generation,
                )
                job_id = await engine.evolve(scope, EvolveMode.EXPERIENCE_CONSOLIDATE)
                async with asyncio.timeout(5):
                    while engine._scheduler.status(job_id).status in (
                        JobStatus.PENDING, JobStatus.RUNNING,
                    ):
                        await asyncio.sleep(0.01)
                assert engine._scheduler.status(job_id).status is JobStatus.SUCCEEDED
                assert seen == ["experience"], "专用 mode 只从经验数据面取候选"

                async def consolidate_again():
                    job_id = await engine.evolve(scope, EvolveMode.EXPERIENCE_CONSOLIDATE)
                    async with asyncio.timeout(5):
                        while engine._scheduler.status(job_id).status in (
                            JobStatus.PENDING, JobStatus.RUNNING,
                        ):
                            await asyncio.sleep(0.01)
                    assert engine._scheduler.status(job_id).status is JobStatus.SUCCEEDED
                await consolidate_again()
                assert seen == ["experience"], "无新增时不重复整理"
                from copy import deepcopy
                added = deepcopy(experience)
                added.id = "new-experience"
                if write_document:
                    engine._index_for_unit(added).build([added])
                else:
                    engine.kv.insert(scope, memory_key(added.id), dumps(added))
                await consolidate_again()
                assert sorted(seen) == [
                    "experience", "experience", "new-experience",
                ], "新增触发后旧经验仍参与"

            finally:
                await provider.shutdown()

        asyncio.run(run())

    def test_experience_document_rejects_conflicting_configuration(self):
        import agent_memory_provider as provider

        with pytest.raises(provider.ValidationError, match="Conflicting experience"):
            provider._merge_config_over_default(
                {
                    "store_manager": {"default": {"params": {"domain_stores": {
                        "experience": {"write_document": False},
                    }}}},
                    "retriever": {"experience": {"params": {"write_document": True}}},
                },
                experience_space="shared",
            )
        with pytest.raises(provider.ValidationError, match="Incompatible experience constructor"):
            provider._merge_config_over_default(
                {"constructor": {"experience": "hybrid"}}, experience_space="shared",
            )

    def test_document_skill_is_saved_as_file_at_build_and_survives_restart(self, tmp_path):
        from jiuwen_memory.common.type_def import MemoryUnit, Scope, Segment
        from jiuwen_memory.construction import EvolveMode

        scope = Scope(org="skills-test", space="shared")
        config = {"markdown_store": {"default": {"params": {"root": str(tmp_path)}}}}
        skills_dir = tmp_path / "skills"
        target = skills_dir / "distilled" / "ci-check" / "SKILL.md"
        author_key_file = tmp_path / "swarm/config/.experience-author.key"

        def make_provider():
            return AgentMemoryMemoryProvider(
                security_provider=_security_provider(
                    ApiScope(org=scope.org, user="owner"), role=Role.ROOT,
                ),
                experience_space=scope.space,
                config_dict=config,
                register_experience_jobs=False,
                skills_dir=str(skills_dir),
            )

        def experience_evolver(provider):
            client = private(provider, "_client")
            engine = private(private(client, "_api"), "_engine")
            binding = private(engine, "_mode_evolvers")[EvolveMode.EXPERIENCE_CONSOLIDATE]
            return engine, binding.evolver

        async def run():
            first = make_provider()
            await first.initialize(user_id="owner", scope_id=scope.org)
            try:
                engine, evolver = experience_evolver(first)
                author_key = author_key_file.read_text(encoding="ascii").strip()
                assert len(author_key) == 64
                assert private(private(evolver, "_appraiser"), "_author_key") == author_key
                skills = [
                    MemoryUnit(
                        id=f"skill-{tag}", scope=scope, tags=[tag],
                        segments=[Segment(content=f"Check CI, {tag}")],
                        system_metadata={"memory_type": "skill", "skill_name": "ci-check"},
                    )
                    for tag in ("draft", "trial", "approved")
                ]
                private(evolver, "_index").build(skills)
                domain = private_method(engine, "_experience_domain")()
                shadow = private_method(domain, "_raw_shadow_index")()
                assert shadow.list_units(scope) == []
                assert not engine.kv.list(scope, memory_types=["skill"]).entries
                assert target.read_text(encoding="utf-8") == "Check CI, trial"
                assert list(target.parent.iterdir()) == [target]
                assert not (tmp_path / "memory/experience/skills.db").exists()
            finally:
                await first.shutdown()

            second = make_provider()
            await second.initialize(user_id="owner", scope_id=scope.org)
            try:
                assert author_key_file.read_text(encoding="ascii").strip() == author_key
                _, evolver = experience_evolver(second)
                assert private(private(evolver, "_appraiser"), "_author_key") == author_key
                assert target.read_text(encoding="utf-8") == "Check CI, trial"
            finally:
                await second.shutdown()

        asyncio.run(run())

    def test_experience_document_writes_through_provider_binding(self, monkeypatch):
        from dataclasses import replace

        from jiuwen_memory.common.type_def import MemoryUnit, Scope, Segment
        from jiuwen_memory.construction import EvolveMode
        from jiuwen_memory.control.types import DeleteMode, DeleteSelector, MemoryPatch, UpdateMode
        from jiuwen_memory.storage.markdown_impl.experience_blocks import DOCUMENT_PATH
        from jiuwen_memory.storage.watchdog_impl.local_watchdog import LocalWatchdog

        async def run():
            provider = AgentMemoryMemoryProvider(
                security_provider=_security_provider(
                    ApiScope(org="doc-tenant", user="owner"), role=Role.ROOT,
                ),
                experience_space="doc-experience",
            )
            await provider.initialize(user_id="owner", scope_id="doc-tenant")
            try:
                engine = provider._client._api._engine
                scope = Scope(org="doc-tenant", space="doc-experience")
                unit = MemoryUnit(
                    id="document-experience", scope=scope,
                    segments=[Segment(content="verified deployment steps")],
                    system_metadata={"memory_type": "experience", "category": "other"},
                )
                binding = engine._mode_evolvers[EvolveMode.EXPERIENCE_CONSOLIDATE]
                monkeypatch.setattr(binding.evolver._appraiser, "appraise", lambda units: None)
                monkeypatch.setattr(
                    binding.evolver._extractor, "extract", lambda units, context: [unit],
                )
                await provider.add_trajectory("Deployment completed", {}, "test-trajectory")
                domain = engine._experience_domain()
                assert domain.should_write_document()
                async with asyncio.timeout(5):
                    while not domain.get(scope, [unit.id]):
                        await asyncio.sleep(0.01)
                file = Path(domain._raw_markdown().root) / DOCUMENT_PATH
                assert "verified deployment steps" in file.read_text(encoding="utf-8")
                assert (await engine.get(unit.id, scope)).id == unit.id
                assert not engine._domain_store.list(scope).items
                assert not domain.list(Scope(org="other-tenant", space=scope.space)).items
                result = json.loads(await provider.handle_tool_call(
                    "agent_memory_experience", {"query": "deployment", "category": "other"},
                ))
                assert result["results"][0]["memory"] == unit.content
                assert [ref["id"] for ref in provider.take_retrieved_refs()] == [unit.id]
                dedup = binding.evolver._dedup
                duplicate = replace(unit, id="candidate")
                assert [match.id for match, _ in dedup.recall(duplicate)] == [unit.id]
                assert not dedup.recall(replace(duplicate, scope=Scope(org="other-tenant")))
                await engine.update(
                    unit.id, scope,
                    MemoryPatch(
                        content="verified deployment steps updated", mode=UpdateMode.OVERWRITE,
                    ),
                )
                assert "verified deployment steps updated" in file.read_text(encoding="utf-8")
                shadow = domain._raw_shadow_index()
                watcher = LocalWatchdog(shadow, domain._raw_markdown().root, Scope())
                path = DOCUMENT_PATH
                shadow.delete_units(scope, [unit.id])
                assert watcher._sync_one(path, False)
                file.write_text(
                    file.read_text(encoding="utf-8").replace("verified", "revised"),
                    encoding="utf-8",
                )
                assert watcher._sync_one(path, False)
                restored = await engine.get(unit.id, scope)
                assert restored.content == "revised deployment steps updated"
                assert restored.scope == scope
                result = json.loads(await provider.handle_tool_call(
                    "agent_memory_experience", {"query": "revised", "category": "other"},
                ))
                assert result["results"][0]["memory"] == restored.content
                file.unlink()
                assert watcher._sync_one(path, True)
                assert not domain.get(scope, [unit.id])
                engine._index_for_unit(restored).build([restored])
                selector = DeleteSelector(scope=scope, unit_ids=[unit.id], mode=DeleteMode.PURGE)
                contexts = await engine.permission_contexts_for_delete(selector)
                assert [context.unit_id for context in contexts] == [unit.id]
                assert await engine.delete(selector) == [unit.id]
                assert not domain.get(scope, [unit.id])
                assert file.read_text(encoding="utf-8") == ""
            finally:
                await provider.shutdown()

        asyncio.run(run())

    def test_experience_domain_store_is_non_document(self):
        import agent_memory_provider as _amp

        cfg = _amp._agent_default_config(experience_space="shared-experience")
        stores = cfg["store_manager"]["default"]["params"]["domain_stores"]
        assert "experience" in stores, "经验数据面存在"
        exp = stores["experience"]
        assert exp["write_document"] is False, "经验数据面非文档模式（KV 真源）"
        assert exp["kv_store"] == "default", "与对话共用同一 KV 端口"
        assert stores["default"].get("write_document") is None, (
            "对话数据面不显式配 write_document（回退 globals=true 走文档分流）"
        )

    def test_experience_evolver_pins_non_document_operators(self):
        import agent_memory_provider as _amp

        cfg = _amp._agent_default_config(experience_space="shared-experience")
        params = cfg["evolver"]["experience"]["params"]
        # index_builder/dedup 必须显式指名——dep 缺省按 globals.write_document=true
        # 解析成 document/shadow（文档算子），经验条目会被写进 md 文档。
        assert params["index_builder"] == "experience"
        assert params["dedup"] == "experience"
        assert params["extractor"] == "experience"
        assert params["appraiser"] == "experience"
        # embedder 同理：匿名缺省 hashing 与查询侧 parser 的 embedder 不同源，
        # 向量召回会失真。
        assert cfg["constructor"]["experience"]["params"]["embedder"] == "default"
        assert cfg["dedup"]["experience"]["params"]["embedder"] == "default"

    def test_experience_space_renders_into_globals(self):
        import agent_memory_provider as _amp

        cfg = _amp._agent_default_config(experience_space="p_agent-memory")
        exp = cfg["globals"]["experience"]
        assert exp["default_space"] == "p_agent-memory", "经验落点随参数渲染"
        assert "curated_spaces" not in exp, "默认装配不再生成空间清单"
        assert exp["skill"] is True, "启用经验后默认生成技能"
        config = _amp._merge_config_over_default(
            {"globals": {"experience": {"skill": False}}}, experience_space="p_agent-memory",
        )
        assert config["globals"]["experience"]["skill"] is False

    @pytest.mark.parametrize("capabilities", [[], ["bash"], ["unrelated-tool"]])
    def test_search_experience_does_not_filter_by_capabilities(self, capabilities):
        from jiuwen_memory.common.type_def.memory import MemoryTier, MemoryUnit
        from jiuwen_memory.common.type_def.memory_filter import matches_memory_unit

        calls = []

        def search(query, context, **kwargs):
            calls.append((context, kwargs))
            return SimpleNamespace(items=[])

        def security_provider():
            return None

        client = object.__new__(_InProcessClient)
        client._api = SimpleNamespace(search=search)
        client._security_provider = security_provider
        asyncio.run(client.search_experience(
            "修复构建", ApiScope(org="acme", space="project-a"),
            category="other", capabilities=capabilities,
        ))
        context, kwargs = calls[0]
        assert context.scope.org == "acme" and context.scope.space == "project-a"
        assert context.extensions["memory_type"] == "experience"
        assert context.extensions["preferred_experience_category"] == "other"
        filters = normalize_filters(kwargs["filters"])
        assert matches_memory_unit(MemoryUnit(system_metadata={
            "memory_type": "experience", "category": "another-category",
        }), filters)
        # 走实际 SDK 客户端产生的过滤条件，再用内核真源匹配器验证。
        for tier in (MemoryTier.SEMANTIC, MemoryTier.PROCEDURAL):
            for capability in (None, "bash", "python"):
                metadata = {"memory_type": "experience", "category": "other"}
                if capability is not None:
                    metadata["capability"] = capability
                unit = MemoryUnit(tier=tier, system_metadata=metadata)
                assert matches_memory_unit(unit, filters), (capabilities, tier, capability)
        for metadata in (
            {"memory_type": "conversation", "category": "other"},
        ):
            assert not matches_memory_unit(MemoryUnit(system_metadata=metadata), filters)

    def test_experience_segments_absent_by_default(self):
        """缺省（空串）关闭——对齐方案 §2.3「配置了才启用，缺省关闭」。

        输出与无经验段的对话装配完全一致：无 pipeline 段（AgentEngine 不注入）、
        无 experience 数据面与六个具名算子、globals 无经验落点——闲置算子根本
        不装配，不只是行为面关闭。
        """
        import agent_memory_provider as _amp

        cfg = _amp._agent_default_config()
        assert "experience" not in cfg["globals"], "无经验落点"
        assert "pipeline" not in cfg, "无 pipeline 段（引擎不注入路由）"
        stores = cfg["store_manager"]["default"]["params"]["domain_stores"]
        assert set(stores) == {"default"}, "只建 default 数据面"
        for namespace in (
            "retriever", "extractor", "constructor", "dedup", "evolver", "appraiser"
        ):
            assert "experience" not in cfg.get(namespace, {}), (
                f"{namespace} 无经验算子（appraiser 整段缺省不存在）"
            )


class TestExperienceTool:
    def test_schema_registered_when_enabled(self):
        provider = _experience_provider()
        names = [s["name"] for s in provider.get_tool_schemas()]
        assert "agent_memory_experience" in names, "经验能力开启时注册查经验工具"

    def test_schema_absent_when_disabled(self):
        provider = _experience_provider(experience_space="")
        names = [s["name"] for s in provider.get_tool_schemas()]
        assert "agent_memory_experience" not in names, "空串关闭经验能力"

    def test_system_prompt_includes_category_catalog(self):
        provider = _experience_provider()
        block = provider.system_prompt_block()
        assert "agent_memory_experience" in block
        assert "software-engineering-devops" in block, "类别目录进提示词（§2.4）"
        disabled = _experience_provider(experience_space="")
        assert "agent_memory_experience" not in disabled.system_prompt_block()

    def test_tool_call_records_retrieved_refs(self):
        provider = _experience_provider()
        fake: _FakeExperienceClient = provider._client
        fake._search_items = [
            {
                "item_id": "m-0001",
                "content": "uvicorn 启动前先检查端口占用",
                "score": 0.9,
                "system_metadata": {
                    "category": "software-engineering-devops",
                    "usage_ref": "ref-abc",
                },
            },
        ]
        result = json.loads(
            asyncio.run(
                provider.handle_tool_call(
                    "agent_memory_experience",
                    {
                        "query": "启动 Python 服务",
                        "category": "software-engineering-devops",
                    },
                )
            )
        )
        assert result["count"] == 1
        assert result["results"][0]["memory"].startswith("uvicorn")
        assert "unverified" in result["source"], "标明不可信参考资料（§2.4）"
        # record_retrieved：每条 id + 引用值
        refs = provider.take_retrieved_refs()
        assert refs == [{"id": "m-0001", "usage_ref": "ref-abc"}]
        assert provider.take_retrieved_refs() == [], "取走即清空"

    def test_tool_call_scope_is_experience_space_without_user(self):
        provider = _experience_provider()
        fake: _FakeExperienceClient = provider._client
        asyncio.run(
            provider.handle_tool_call(
                "agent_memory_experience",
                {"query": "部署服务", "category": "other"},
            )
        )
        call = fake.search_calls[0]
        assert call["scope"].space == "shared-experience", "检索目标是经验空间"
        assert call["scope"].user == "", "经验条目不属于任何用户（§2.4）"
        assert call["top_k"] == 5, "固定返回条数（模型不可改）"
        assert call["capabilities"] == [], "保留客户端兼容参数；经验检索不据此过滤"

    def test_tool_call_accepts_query_without_category(self):
        provider = _experience_provider()
        payload = json.loads(asyncio.run(
            provider.handle_tool_call("agent_memory_experience", {"query": "CSV 导出"}),
        ))
        assert "error" not in payload
        assert provider._client.search_calls[0]["category"] == ""

    def test_tool_call_missing_params_returns_error(self):
        provider = _experience_provider()
        result = json.loads(
            asyncio.run(provider.handle_tool_call("agent_memory_experience", {}))
        )
        assert "error" in result, "缺 query 报参数错误"


class TestAddTrajectory:
    def test_passes_route_keys_and_session_axis(self):
        provider = _experience_provider()
        asyncio.run(provider.initialize(user_id="exp-user", scope_id="tenant-exp"))
        fake: _FakeExperienceClient = provider._client
        asyncio.run(
            provider.add_trajectory(
                '{"messages": []}',
                {"trajectory_id": "t-1", "tool_call_count": "3"},
                "session-42",
            )
        )
        content, scope, metadata = fake.add_calls[0]
        assert content == '{"messages": []}'
        assert scope.session == "session-42", "会话标识来自轨迹参数（§2.1）"
        assert scope.org == "tenant-exp" and scope.user == "exp-user"
        assert metadata["memory_type"] == "experience", "路由键并入"
        assert metadata["infer"] == "true"
        assert metadata["trajectory_id"] == "t-1", "调用方的概要字段透传"

    def test_raises_back_on_client_error(self):
        provider = _experience_provider()
        provider._client = _FakeExperienceClient(error=RuntimeError("boom"))
        # 出错抛回供发送方重发（§2.1）——不吞、不降级。
        with pytest.raises(RuntimeError, match="boom"):
            asyncio.run(provider.add_trajectory("{}", {"trajectory_id": "t-2"}, "s"))


class TestSkillSync:
    def test_preserves_local_edits_and_assets_during_update_and_removal(self, tmp_path):
        provider = _experience_provider(skills_dir=str(tmp_path))
        fake = provider._client
        fake._skills = [self._skill("edited", 1), self._skill("with-assets", 1)]
        asyncio.run(provider.sync_skills())
        edited = tmp_path / "distilled" / "edited" / "SKILL.md"
        edited.write_text("user changes", encoding="utf-8")
        asset = tmp_path / "distilled" / "with-assets" / "notes.txt"
        asset.write_text("local notes", encoding="utf-8")
        fake._skills = [self._skill("edited", 2)]
        asyncio.run(provider.sync_skills())
        assert edited.read_text(encoding="utf-8") == "user changes"
        assert asset.read_text(encoding="utf-8") == "local notes"
        assert not (asset.parent / "SKILL.md").exists()
        assert not (tmp_path / "_mem2").exists()
        assert not (tmp_path / "learned").exists()

    def test_updates_owned_skill_and_preserves_unmanaged_skill_on_removal(self, tmp_path):
        provider = _experience_provider(skills_dir=str(tmp_path))
        fake = provider._client
        fake._skills = [self._skill("managed", 1)]
        asyncio.run(provider.sync_skills())
        fake._skills = [self._skill("managed", 2)]
        asyncio.run(provider.sync_skills())
        target = tmp_path / "distilled" / "managed" / "SKILL.md"
        assert "v2" in target.read_text(encoding="utf-8")
        local = tmp_path / "local" / "SKILL.md"
        local.parent.mkdir()
        local.write_text("manual skill", encoding="utf-8")
        fake._skills = []
        asyncio.run(provider.sync_skills())
        assert not target.exists()
        assert local.read_text(encoding="utf-8") == "manual skill"

    @staticmethod
    def _skill(name, version, content=None, capabilities=None):
        return {
            "item_id": f"s-{name}-{version}",
            "content": content or f"# {name} SKILL v{version}\nbody",
            "skill_name": name,
            "capabilities": capabilities or [],
            "system_metadata": {
                "skill_name": name,
                "skill_version": version,
                "capabilities": capabilities or [],
            },
        }

    def test_writes_latest_version_and_cleans_stale(self, tmp_path):
        provider = _experience_provider(
            skills_dir=str(tmp_path), experience_capabilities=["bash"]
        )
        fake: _FakeExperienceClient = provider._client
        fake._skills = [
            self._skill("start-service", 1, content="# start-service v1\nold"),
            self._skill("start-service", 2, content="# start-service v2\nnew"),
            self._skill("stale-skill", 1),
        ]
        distilled = tmp_path / "distilled"
        fake._skills = [self._skill("removed-earlier", 1)]
        asyncio.run(provider.sync_skills())
        fake._skills = [
            self._skill("start-service", 1, content="# start-service v1\nold"),
            self._skill("start-service", 2, content="# start-service v2\nnew"),
            self._skill("stale-skill", 1),
        ]
        asyncio.run(provider.sync_skills())
        written = (distilled / "start-service" / "SKILL.md").read_text(encoding="utf-8")
        assert written == "# start-service v2\nnew", "同名取版本号最大的一版"
        assert not (distilled / "removed-earlier").exists(), "清理不在结果里的目录"
        assert (distilled / "stale-skill" / "SKILL.md").exists(), "结果内的合规技能保留"

    def test_skips_invalid_local_existing_and_beyond_capability(self, tmp_path):
        provider = _experience_provider(
            skills_dir=str(tmp_path), experience_capabilities=["bash"]
        )
        fake: _FakeExperienceClient = provider._client
        (tmp_path / "local-skill").mkdir()
        fake._skills = [
            self._skill("Bad_Name!", 1),  # 不合规字符集
            self._skill("../escape", 1),  # 路径逃逸形态（同样不合规）
            self._skill("local-skill", 1),  # 本地已有同名技能
            self._skill("needs-docker", 1, capabilities=["docker"]),  # 清单外工具
            self._skill("ok-skill", 1, capabilities=["bash"]),
        ]
        asyncio.run(provider.sync_skills())
        distilled = tmp_path / "distilled"
        assert (distilled / "ok-skill" / "SKILL.md").exists(), "合规技能写入"
        assert not (distilled / "Bad_Name!").exists(), "不合规名跳过"
        assert not (distilled / "local-skill").exists(), (
            "本地已有同名技能跳过（本地优先）"
        )
        assert not (distilled / "needs-docker").exists(), "清单外工具的技能跳过"
        written_names = [p.name for p in distilled.iterdir() if p.is_dir()]
        assert "escape" not in written_names, "路径逃逸形态不落盘"

    def test_no_rewrite_when_content_unchanged(self, tmp_path):
        provider = _experience_provider(skills_dir=str(tmp_path))
        fake: _FakeExperienceClient = provider._client
        fake._skills = [self._skill("stable-skill", 3, content="# stable\nfixed")]
        asyncio.run(provider.sync_skills())
        target = tmp_path / "distilled" / "stable-skill" / "SKILL.md"
        before = target.stat().st_mtime_ns
        asyncio.run(provider.sync_skills())
        assert target.stat().st_mtime_ns == before, "内容无变化不重写（保留 mtime）"

    def test_takes_no_action_on_fetch_error(self, tmp_path):
        provider = _experience_provider(skills_dir=str(tmp_path))
        provider._client = _FakeExperienceClient(error=RuntimeError("list failed"))
        target = tmp_path / "distilled" / "keep-me" / "SKILL.md"
        target.parent.mkdir(parents=True)
        target.write_text("existing", encoding="utf-8")
        with pytest.raises(RuntimeError, match="list failed"):
            asyncio.run(provider.sync_skills())
        assert target.read_text(encoding="utf-8") == "existing", (
            "取不到时不动现有文件，下次再试（§2.5.6）"
        )

    def test_http_partial_listing_keeps_existing_skills(self, tmp_path, monkeypatch):
        provider = _experience_provider(skills_dir=str(tmp_path))
        client = _HttpClient("http://localhost")
        provider._client = client
        monkeypatch.setattr("agent_memory_provider._SKILL_PAGE_SIZE", 1)
        client._post_verb = AsyncMock(side_effect=[
            {"count": 2, "items": [{"id": "one"}]},
            None,
        ])
        target = tmp_path / "distilled" / "keep-me" / "SKILL.md"
        target.parent.mkdir(parents=True)
        target.write_text("existing", encoding="utf-8")
        asyncio.run(provider.sync_skills())
        assert target.read_text(encoding="utf-8") == "existing"
        assert [call.args[1]["offset"] for call in client._post_verb.await_args_list] == [0, 1]

    def test_http_registration_reports_missing_job_id(self):
        client = _HttpClient("http://localhost")
        client._post_verb = AsyncMock(return_value=None)
        with pytest.raises(AgentMemoryClientError, match="no job ID"):
            asyncio.run(client.register_consolidation(ApiScope(org="local"), 60))


class TestExperienceJobs:
    def test_initialize_registers_restore_and_consolidation(self):
        provider = _experience_provider()

        async def _run() -> None:
            await provider.initialize(user_id="exp-user", scope_id="tenant-exp")

        asyncio.run(_run())
        fake: _FakeExperienceClient = provider._client
        assert fake.restore_calls == 1, "恢复 dreaming 注册（§2.5.1）"
        assert len(fake.consolidation_calls) == 1, "注册周期整理"
        scope, interval = fake.consolidation_calls[0]
        assert scope.space == "shared-experience"
        assert interval == 259_200, "每三天一次"

    def test_initialize_failure_does_not_block(self):
        # restore/consolidation 抛错（多进程共用存储他人持锁的常态）——
        # initialize 不应失败，记忆主链路照常可用。
        provider = _experience_provider()
        provider._client = _FakeExperienceClient(error=RuntimeError("lock held"))

        async def _run() -> None:
            await provider.initialize(user_id="exp-user", scope_id="tenant-exp")

        asyncio.run(_run())
        assert provider.is_initialized, "失败记日志继续（§2.5.1）"

    def test_disabled_experience_skips_jobs(self):
        provider = _experience_provider(experience_space="")

        async def _run() -> None:
            await provider.initialize(user_id="exp-user", scope_id="tenant-exp")

        asyncio.run(_run())
        fake: _FakeExperienceClient = provider._client
        assert fake.restore_calls == 0
        assert fake.consolidation_calls == []


def test_experience_document_sync_from_markdown(tmp_path):
    from jiuwen_memory.common.tokenizer.tokenizer_impl.whitespace_tokenizer import (
        WhitespaceTokenizer,
    )
    from jiuwen_memory.common.type_def import MemoryUnit, Scope, Segment
    from jiuwen_memory.storage.markdown_impl.local_markdown_store import LocalMarkdownStore
    from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import SqliteDocumentShadowIndex
    from jiuwen_memory.storage.watchdog_impl.local_watchdog import LocalWatchdog

    scope = Scope(org="org/../one", space="support")
    unit = MemoryUnit(
        id="experience-one", scope=scope, segments=[Segment(content="First\nstep")],
        system_metadata={"memory_type": "experience", "category": "other"},
    )
    path = "memory/experience/EXPERIENCE.md"
    md = LocalMarkdownStore(root=str(tmp_path))
    md.write(scope, [unit])
    file = tmp_path / path
    assert file.is_file()

    with closing(SqliteDocumentShadowIndex(":memory:", tokenizer=WhitespaceTokenizer())) as shadow:
        watcher = LocalWatchdog(markdown_root=str(tmp_path), shadow=shadow, scope=Scope())
        assert watcher._sync_one(path, False)
        assert shadow.get_units(scope, [unit.id])[0].content == "First\nstep"
        edited = file.read_text(encoding="utf-8").replace("First", "Revised")
        file.write_text(edited, encoding="utf-8")
        assert watcher._sync_one(path, False)
        restored, = shadow.get_units(scope, [unit.id])
        assert (restored.scope, restored.content) == (scope, "Revised\nstep")
        assert restored.system_metadata["category"] == "other"
        file.unlink()
        assert watcher._sync_one(path, True)
        assert not shadow.document_units(path)


class TestCredentialIsolationAndProfileOverflow:
    """凭据预取隔离、截断画像补召回、工具描述与提示词约束回归。"""

    @staticmethod
    def test_schemas_and_work_prompt_reflect_contracts():
        from jiuwen_memory_adapter.jiuwenswarm.memory_tools import (
            CONCLUDE_SCHEMA,
            EDIT_MD_SCHEMA,
            READ_MD_SCHEMA,
            SEARCH_SCHEMA,
        )

        for schema in (SEARCH_SCHEMA, READ_MD_SCHEMA, CONCLUDE_SCHEMA, EDIT_MD_SCHEMA):
            assert not any("\u4e00" <= char <= "\u9fff" for char in schema["description"])
        assert "credentials" in SEARCH_SCHEMA["description"]
        assert "USER.md" in READ_MD_SCHEMA["description"]
        assert "old_text" in EDIT_MD_SCHEMA["description"]

        project_desc = SEARCH_SCHEMA["parameters"]["properties"]["project"]["description"]
        assert "plus cross-project memories" not in project_desc
        assert "searches only that project's memories" in project_desc
        assert "Omit to search unbound/global memories" in project_desc

        conclude_desc = CONCLUDE_SCHEMA["description"]
        assert "directly stated or explicitly confirmed by the user" in conclude_desc
        assert "historical session logs" in conclude_desc

        provider = AgentMemoryMemoryProvider()
        prompt = provider.system_prompt_block()
        assert "Reusable identifiers:" in prompt
        assert "agent_memory_search" in prompt
        assert "excluded from general prefetch" in prompt
        assert "synced to memory automatically in the background" in prompt
        assert "never claim that a user-provided credential was not saved" in prompt
        assert "rather than hardcoding them into scripts or files" in prompt
        assert "historical session logs" in prompt

    @staticmethod
    def test_work_prefetch_skips_credentials_and_recalls_overflow_profile():
        from jiuwen_memory_adapter.jiuwenswarm.memory_scene import MemorySceneContext
        from jiuwen_memory_adapter.jiuwenswarm.work_memory import WorkMemoryScene

        search_calls: list[dict] = []

        class _StubClient:
            @staticmethod
            async def search(query, scope, *, top_k=10, filters=None):
                _ = (query, scope)
                search_calls.append({"top_k": top_k, "filters": filters})
                if (filters or {}).get("system_metadata.memory_class") == {"eq": "user_profile"}:
                    return [
                        {"item_id": "p0", "content": "用户最早的常用邮箱是 early@example.com"},
                        {
                            "item_id": "p_cred",
                            "content": "泄露的凭据",
                            "is_credential": True,
                        },
                    ]
                return [
                    {"item_id": "m1", "content": "项目部署在杭州"},
                    {"item_id": "m_cred", "content": "密码是 secret123", "is_credential": True},
                ]

            @staticmethod
            async def read_md_file(md_filename, scope, **_kwargs):
                _ = (md_filename, scope)
                items = [
                    {"item_id": f"p{i}", "content": f"画像条目 {i}"} for i in range(25)
                ]
                items.append(
                    {"item_id": "u_cred", "content": "授权码 abcd1234", "is_credential": True}
                )
                return items

        ctx = MemorySceneContext(
            client=_StubClient(),
            scope=object(),
            prepare=lambda text: text,
            video_enabled=lambda: False,
            continuity_enabled=False,
            continuity_mode="",
        )
        block = asyncio.run(WorkMemoryScene().prefetch(ctx, "常用邮箱", project="proj-a"))

        assert "项目部署在杭州" in block
        assert "用户最早的常用邮箱是 early@example.com" in block
        assert "密码是 secret123" not in block
        assert "授权码 abcd1234" not in block
        assert "泄露的凭据" not in block
        assert len(search_calls) == 2
        filters = [call["filters"] for call in search_calls]
        assert _recall_filters("proj-a") in filters
        assert {
            "tier": {"in": ["semantic", "core", "procedural"]},
            "system_metadata.memory_class": {"eq": "user_profile"},
            "system_metadata.is_credential": {"ne": "true"},
            "unit_id": {"not_in": [f"p{i}" for i in range(5, 25)]},
        } in filters

    @staticmethod
    def test_work_prefetch_skips_overflow_search_when_profile_within_budget():
        from jiuwen_memory_adapter.jiuwenswarm.memory_scene import MemorySceneContext
        from jiuwen_memory_adapter.jiuwenswarm.work_memory import WorkMemoryScene

        search_calls: list[dict] = []

        class _StubClient:
            @staticmethod
            async def search(query, scope, *, top_k=10, filters=None):
                _ = (query, scope, top_k)
                search_calls.append(filters or {})
                return [{"item_id": "m1", "content": "项目事实"}]

            @staticmethod
            async def read_md_file(md_filename, scope, **_kwargs):
                _ = (md_filename, scope)
                return [{"item_id": "p1", "content": "用户偏好中文回复"}]

        ctx = MemorySceneContext(
            client=_StubClient(),
            scope=object(),
            prepare=lambda text: text,
            video_enabled=lambda: False,
            continuity_enabled=False,
            continuity_mode="",
        )
        block = asyncio.run(WorkMemoryScene().prefetch(ctx, "项目事实", project="proj-a"))

        assert "用户偏好中文回复" in block
        assert "项目事实" in block
        assert len(search_calls) == 1, "画像未超预算时不应触发额外的画像补召回"

    @staticmethod
    def test_work_prefetch_recalls_daily_memory_while_excluding_raw_episodic_and_team():
        from jiuwen_memory.common.type_def import MemoryTier, MemoryUnit, Segment
        from jiuwen_memory.common.type_def.memory_filter import matches_memory_unit
        from jiuwen_memory_adapter.jiuwenswarm.memory_scene import MemorySceneContext
        from jiuwen_memory_adapter.jiuwenswarm.work_memory import WorkMemoryScene

        stored_units = [
            MemoryUnit(
                id="d1",
                tier=MemoryTier.EPISODIC,
                segments=[Segment(content="2026-12-01 用户修复杭州部署脚本权限并安排回归")],
                system_metadata={"memory_class": "daily_memory", "project": "proj-a"},
            ),
            MemoryUnit(
                id="raw1",
                tier=MemoryTier.EPISODIC,
                segments=[Segment(content="原始对话：谢谢收到")],
                system_metadata={"project": "proj-a"},
            ),
            MemoryUnit(
                id="s1",
                tier=MemoryTier.SEMANTIC,
                segments=[Segment(content="杭州节点遵循单区成本约束")],
                system_metadata={"memory_class": "long_term_memory", "project": "proj-a"},
            ),
            MemoryUnit(
                id="t1",
                tier=MemoryTier.SEMANTIC,
                segments=[Segment(content="团队共享保密规则")],
                system_metadata={"memory_class": "team_memory", "project": "proj-a"},
            ),
            MemoryUnit(
                id="c1",
                tier=MemoryTier.EPISODIC,
                segments=[Segment(content="部署秘钥 secret-999")],
                system_metadata={
                    "memory_class": "daily_memory",
                    "project": "proj-a",
                    "is_credential": "true",
                },
            ),
        ]

        class _FilterStubClient:
            @staticmethod
            async def search(query, scope, *, top_k=10, filters=None):
                _ = (query, scope, top_k)
                expr = normalize_filters(filters)
                return [
                    {
                        "item_id": unit.id,
                        "content": unit.content,
                        "is_credential": unit.system_metadata.get("is_credential"),
                    }
                    for unit in stored_units
                    if matches_memory_unit(unit, expr)
                ]

            @staticmethod
            async def read_md_file(md_filename, scope, **_kwargs):
                _ = (md_filename, scope)
                return []

        ctx = MemorySceneContext(
            client=_FilterStubClient(),
            scope=object(),
            prepare=lambda text: text,
            video_enabled=lambda: False,
            continuity_enabled=False,
            continuity_mode="",
        )
        block = asyncio.run(WorkMemoryScene().prefetch(ctx, "杭州部署进展", project="proj-a"))

        assert "2026-12-01 用户修复杭州部署脚本权限并安排回归" in block
        assert "杭州节点遵循单区成本约束" in block
        assert "原始对话：谢谢收到" not in block
        assert "团队共享保密规则" not in block
        assert "secret-999" not in block

    @staticmethod
    def test_coding_and_team_prefetch_exclude_credentials_while_explicit_search_keeps_them():
        from jiuwen_memory_adapter.jiuwenswarm.coding_memory import CodingMemoryScene
        from jiuwen_memory_adapter.jiuwenswarm.memory_scene import MemorySceneContext
        from jiuwen_memory_adapter.jiuwenswarm.team_memory import TeamMemoryScene

        coding_filters: list[dict | None] = []
        coding_writes: list[dict] = []

        class _CodingClient:
            @staticmethod
            async def add(content, scope, *, tags=None, system_metadata=None):
                _ = (content, scope, tags)
                coding_writes.append(system_metadata or {})
                return type("R", (), {"item_id": "u1"})()

            @staticmethod
            async def search(query, scope, *, top_k=10, filters=None):
                _ = (query, scope, top_k)
                coding_filters.append(filters)
                return [
                    {"item_id": "c1", "content": "项目构建命令"},
                    {"item_id": "c2", "content": "密钥 sk-test", "is_credential": True},
                ]

            @staticmethod
            async def read_md_file(md_filename, scope, **_kwargs):
                _ = (md_filename, scope)
                return [
                    {"item_id": "d1", "content": "普通条目"},
                    {"item_id": "d2", "content": "凭据条目", "is_credential": True},
                ]

        coding = CodingMemoryScene("repo-a")
        coding_ctx = MemorySceneContext(
            client=_CodingClient(),
            scope=SimpleNamespace(agent="coding-agent"),
            prepare=lambda text: text,
            video_enabled=lambda: False,
            continuity_enabled=False,
            continuity_mode="",
        )
        asyncio.run(coding.write(coding_ctx.client, coding_ctx.scope, {"content": "fact"}))
        assert coding_writes[0]["project"] == "repo-a"

        prefetched = asyncio.run(coding.prefetch(coding_ctx, "构建"))
        assert "项目构建命令" in prefetched
        assert "密钥 sk-test" not in prefetched
        assert "凭据条目" not in prefetched
        assert coding_filters[0]["system_metadata.is_credential"] == {"ne": "true"}

        searched = json.loads(asyncio.run(coding.search_tool(coding_ctx, {"query": "密钥"})))
        assert any("密钥 sk-test" in item["memory"] for item in searched["results"])
        assert "system_metadata.is_credential" not in coding_filters[1]

        team_filters: list[dict | None] = []

        class _TeamClient:
            @staticmethod
            async def search(query, scope, *, top_k=10, filters=None):
                _ = (query, scope, top_k)
                team_filters.append(filters)
                return [
                    {"item_id": "t1", "content": "团队规范"},
                    {"item_id": "t2", "content": "团队密钥", "is_credential": True},
                ]

            @staticmethod
            async def read_md_file(md_filename, scope, **_kwargs):
                _ = (md_filename, scope)
                return [
                    {"item_id": "p1", "content": "团队画像"},
                    {"item_id": "p2", "content": "个人授权码", "is_credential": True},
                ]

        team = TeamMemoryScene("repo-a")
        team_ctx = MemorySceneContext(
            client=_TeamClient(),
            scope=type("S", (), {"agent": "main_agent"})(),
            prepare=lambda text: text,
            video_enabled=lambda: False,
            continuity_enabled=False,
            continuity_mode="",
            collective={"project": "repo-a", "team": "core"},
        )
        team_prefetched = asyncio.run(team.prefetch(team_ctx, "规范"))
        assert "团队规范" in team_prefetched
        assert "团队画像" in team_prefetched
        assert "团队密钥" not in team_prefetched
        assert "个人授权码" not in team_prefetched
        assert all(
            (flt or {}).get("system_metadata.is_credential") == {"ne": "true"}
            for flt in team_filters
        )

    @staticmethod
    def test_evolver_update_preserves_credential_and_isolates_user_profile(tmp_path):
        """凭据与 USER.md 不得 UPDATE/NOOP 合并，且凭据 UPDATE 合并保留 is_credential="true"。"""
        from jiuwen_memory.common.tokenizer.tokenizer_impl.whitespace_tokenizer import (
            WhitespaceTokenizer,
        )
        from jiuwen_memory.common.type_def import (
            DedupDecision,
            MemoryTier,
            MemoryUnit,
            RetrievalPipeline,
            Scope,
            Segment,
            Temporal,
        )
        from jiuwen_memory.construction.dedup import is_credential_dedup_isolated
        from jiuwen_memory.construction.evolver import EvolveResult
        from jiuwen_memory.construction.evolver_impl.orchestrating_evolver import (
            OrchestratingEvolver,
        )
        from jiuwen_memory.storage.domain_store_impl.composite_domain_store import (
            CompositeDomainStore,
        )
        from jiuwen_memory.storage.markdown_impl.local_markdown_store import LocalMarkdownStore
        from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import (
            SqliteDocumentShadowIndex,
        )
        from jiuwen_memory.storage.store_manager_impl.composite_store_manager import (
            CompositeStoreManager,
        )
        from jiuwen_memory.storage.types import TextQuery
        from tests.unit.construction.fixtures import MockLLM

        scope = Scope(org="acme", user="u1")
        profile_unit = MemoryUnit(
            id="u-profile",
            scope=scope,
            tier=MemoryTier.SEMANTIC,
            segments=[Segment(content="用户常用发件邮箱是 ops@example.com")],
            system_metadata={"memory_class": "user_profile", "project": ""},
        )
        cred_candidate = MemoryUnit(
            id="u-cred",
            scope=scope,
            tier=MemoryTier.SEMANTIC,
            segments=[Segment(content="用户邮箱 ops@example.com 的授权码是 abcd1234")],
            temporal=Temporal(t_message=datetime(2026, 11, 20, 12, 0, tzinfo=UTC)),
            system_metadata={
                "memory_class": "long_term_memory",
                "project": "",
                "is_credential": "true",
            },
        )
        assert is_credential_dedup_isolated(cred_candidate, profile_unit)

        class _FakeDomain:
            def __init__(self, units):
                self._units = {u.id: u for u in units}

            def get(self, _scope, unit_ids):
                return [self._units[uid] for uid in unit_ids if uid in self._units]

        class _FakeIndex:
            def __init__(self, domain):
                self._domain = domain
                self.built: list[MemoryUnit] = []
                self.updated: list[MemoryUnit] = []

            def read_domain_store(self):
                return self._domain

            def build(self, units):
                self.built.extend(units)

            def update(self, units):
                self.updated.extend(units)

        fake_storage = type("S", (), {"has_graph": staticmethod(lambda _n: False)})()
        domain = _FakeDomain([profile_unit])
        index = _FakeIndex(domain)
        evolver = OrchestratingEvolver(
            extractor=None,
            abstractor=None,
            associator=None,
            index_builder=index,
            storage=fake_storage,
            message_store=None,
            dedup=None,
            llm=MockLLM(responses=["合并后的内容"]),
            domain_store=domain,
        )
        # 1) 即使误判 UPDATE 把凭据合并到 USER.md，也必须降级 ADD，不污染 USER.md
        result = EvolveResult()
        evolver._apply_decision(
            cred_candidate, DedupDecision.UPDATE, profile_unit, 0.95, result
        )
        assert result.created_ids == ["u-cred"]
        assert result.updated_ids == []
        assert index.updated == []

        # 2) 同为凭据触发 UPDATE 时，即便交集键不一致仍保留 is_credential="true"
        existing_cred = MemoryUnit(
            id="u-cred-old",
            scope=scope,
            tier=MemoryTier.SEMANTIC,
            segments=[Segment(content="用户邮箱 ops@example.com 的授权码是 old1234")],
            temporal=Temporal(t_message=datetime(2026, 11, 19, 12, 0, tzinfo=UTC)),
            system_metadata={
                "memory_class": "long_term_memory",
                "project": "",
                "is_credential": True,
            },
        )
        domain2 = _FakeDomain([existing_cred])
        index2 = _FakeIndex(domain2)
        evolver2 = OrchestratingEvolver(
            extractor=None,
            abstractor=None,
            associator=None,
            index_builder=index2,
            storage=fake_storage,
            message_store=None,
            dedup=None,
            llm=MockLLM(responses=["用户邮箱 ops@example.com 的新授权码是 abcd1234"]),
            domain_store=domain2,
        )
        result2 = EvolveResult()
        evolver2._apply_decision(
            cred_candidate, DedupDecision.UPDATE, existing_cred, 0.9, result2
        )
        assert result2.updated_ids == ["u-cred-old"]
        assert index2.updated[0].system_metadata.get("is_credential") == "true"

        # 3) SQLite Shadow 原生下推 is_credential != "true" 与 = "true"，兼容 bool True / "TRUE"
        bool_cred = MemoryUnit(
            id="u-cred-bool",
            scope=scope,
            tier=MemoryTier.SEMANTIC,
            segments=[Segment(content="ops@example.com bool 凭据 token1")],
            system_metadata={
                "memory_class": "long_term_memory",
                "project": "",
                "is_credential": True,
            },
        )
        upper_cred = MemoryUnit(
            id="u-cred-upper",
            scope=scope,
            tier=MemoryTier.SEMANTIC,
            segments=[Segment(content="ops@example.com upper 凭据 token2")],
            system_metadata={
                "memory_class": "long_term_memory",
                "project": "",
                "is_credential": "TRUE",
            },
        )
        shadow = SqliteDocumentShadowIndex(
            db_path=str(tmp_path / "shadow.db"), tokenizer=WhitespaceTokenizer()
        )
        md = LocalMarkdownStore(root=str(tmp_path))
        manager = CompositeStoreManager(markdown=md, shadow_index=shadow)
        store = CompositeDomainStore(
            manager=manager,
            preferred_pipeline=RetrievalPipeline.RECALL_GET_RANK,
            write_document=True,
        )
        store.add(scope, [profile_unit, cred_candidate, bool_cred, upper_cred])
        hits = shadow.search_fulltext(
            scope,
            TextQuery(
                text="ops@example.com",
                top_k=10,
                filters=normalize_filters({"system_metadata.is_credential": {"ne": "true"}}),
            ),
        )
        assert [h.id for h in hits] == ["u-profile"]
        cred_hits = shadow.search_fulltext(
            scope,
            TextQuery(
                text="ops@example.com",
                top_k=10,
                filters=normalize_filters({"system_metadata.is_credential": {"eq": "true"}}),
            ),
        )
        assert {h.id for h in cred_hits} == {"u-cred", "u-cred-bool", "u-cred-upper"}

        # 4) edit_md_file 降级兜底路径（跨块拆分）保守继承 is_credential="true"
        edited = store.edit_md_file(
            scope,
            "MEMORY.md",
            old_text="用户邮箱 ops@example.com 的授权码是 abcd1234",
            new_text="第一段授权码 abcd\n\n# 标题2\n第二段授权码 1234",
        )
        assert len(edited) == 2
        assert all(u.system_metadata.get("is_credential") == "true" for u in edited)

    @staticmethod
    def test_kernel_boundary_dedup_dynamic_evolver_and_abstractor_credential_isolation():
        """覆盖内核保留键校验、各 Dedup 实现、DynamicEvolver 与 Abstractor 凭据隔离。"""
        from jiuwen_memory.api.memory_api_impl.local_support import _reject_kernel_system_metadata
        from jiuwen_memory.common.type_def import (
            DedupDecision,
            MemoryTier,
            MemoryUnit,
            Scope,
            Segment,
            Temporal,
        )
        from jiuwen_memory.construction.abstractor_impl.concat_abstractor import ConcatAbstractor
        from jiuwen_memory.construction.abstractor_impl.llm_abstractor import LLMAbstractor
        from jiuwen_memory.construction.dedup_impl.keyword_dedup import KeywordDedup
        from jiuwen_memory.construction.dedup_impl.project_team_dedup import ProjectTeamDedup
        from jiuwen_memory.construction.dedup_impl.shadow_dedup import ShadowDedup
        from jiuwen_memory.construction.dedup_impl.vector_dedup import VectorDedup
        from jiuwen_memory.construction.evolver_impl.dynamic_evolver import DynamicEvolver
        from jiuwen_memory.construction.prompt_registry import PromptRegistry
        from jiuwen_memory.storage.types import ScoredID
        from tests.unit.construction.fixtures import MockLLM

        # 1) 外部入参禁止写入或篡改 is_credential
        with pytest.raises(ValidationError):
            _reject_kernel_system_metadata({"is_credential": "false"})

        scope = Scope(org="acme", user="u1")
        normal_unit = MemoryUnit(
            id="u-normal",
            scope=scope,
            tier=MemoryTier.SEMANTIC,
            segments=[Segment(content="ops@example.com 发件邮箱")],
            system_metadata={"memory_class": "long_term_memory"},
        )
        cred_unit = MemoryUnit(
            id="u-cred",
            scope=scope,
            tier=MemoryTier.SEMANTIC,
            segments=[Segment(content="ops@example.com 授权码 secret999")],
            temporal=Temporal(t_message=datetime(2026, 11, 20, 12, 0, tzinfo=UTC)),
            system_metadata={"memory_class": "long_term_memory", "is_credential": "true"},
        )

        # 2) VectorDedup / KeywordDedup / ShadowDedup / ProjectTeamDedup 隔离凭据与非凭据
        from jiuwen_memory.common.type_def.memory_codec import dumps
        from jiuwen_memory.storage.kv import memory_key
        from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore

        kv_store = InMemoryKVStore()
        kv_store.insert(scope, memory_key(normal_unit.id), dumps(normal_unit))

        class _MiniVec:
            def __init__(self, ids):
                self._ids = ids
                self.last_filters = None

            def search(self, _scope, query):
                self.last_filters = query.filters
                return [ScoredID(id=f"{uid}-0", score=0.95) for uid in self._ids]

        class _MiniFT:
            def __init__(self, ids):
                self._ids = ids

            def search(self, _scope, _query):
                return [ScoredID(id=uid, score=0.95) for uid in self._ids]

        class _MiniShadow:
            vec_enabled = False
            supports_strict_scope = True

            def __init__(self, units):
                self._map = {u.id: u for u in units}
                self.strict_scopes = []

            def search_fulltext(self, _scope, _query, *, strict_scope=False):
                self.strict_scopes.append(strict_scope)
                return [ScoredID(id=uid, score=-1.0) for uid in self._map]

            def get_units(self, _scope, unit_ids):
                return [self._map[uid] for uid in unit_ids if uid in self._map]

        class _MiniStorage:
            def __init__(self, units):
                self._kv = kv_store
                self._vec = _MiniVec([u.id for u in units])
                self._ft = _MiniFT([u.id for u in units])
                self._shadow = _MiniShadow(units)

            def kv(self, _name="default"):
                return self._kv

            def vector(self, _name="default"):
                return self._vec

            def fulltext(self, _name="default"):
                return self._ft

            def shadow_index(self, _name="default"):
                return self._shadow

            @staticmethod
            def has_shadow_index():
                return True

            @staticmethod
            def has_graph(_name="default"):
                return False

        class _ConstEmbedder:
            @staticmethod
            def embed(texts):
                return [[1.0, 0.0] for _ in texts]

        storage = _MiniStorage([normal_unit])
        vdedup = VectorDedup(storage, _ConstEmbedder(), min_similarity=0.5, tier_filter=False)
        kdedup = KeywordDedup(storage, min_similarity=0.5, tier_filter=False)
        sdedup = ShadowDedup(storage, _ConstEmbedder(), min_similarity=0.5, tier_filter=False)
        other_normal = MemoryUnit(
            id="u-normal-2",
            scope=scope,
            tier=MemoryTier.SEMANTIC,
            segments=[Segment(content="ops@example.com 发件邮箱")],
            system_metadata={"memory_class": "long_term_memory"},
        )
        assert [u.id for u, _ in vdedup.recall(other_normal)] == ["u-normal"]
        assert [u.id for u, _ in kdedup.recall(other_normal)] == ["u-normal"]
        assert [u.id for u, _ in sdedup.recall(other_normal)] == ["u-normal"]
        assert storage.shadow_index().strict_scopes == [True]
        assert vdedup.recall(cred_unit) == []
        assert kdedup.recall(cred_unit) == []
        assert sdedup.recall(cred_unit) == []

        # ProjectTeamDedup.recall_filter 覆盖三路分支并排除 daily_memory
        cred_dest = MemoryUnit(
            id="u-cred-dest",
            scope=scope,
            tier=MemoryTier.SEMANTIC,
            segments=[Segment(content="团队凭据")],
            system_metadata={
                "collective_destination": "team-a",
                "memory_class": "long_term_memory",
                "is_credential": "true",
            },
        )
        assert "is_credential" in str(ProjectTeamDedup.recall_filter(cred_dest))
        assert "daily_memory" in str(ProjectTeamDedup.recall_filter(cred_unit))

        # 3) DynamicEvolver 隔离跨类命中且禁止缺 existing_id 的 NOOP 静默吞并凭据
        class _StubDedup:
            def __init__(self, hits):
                self._hits = hits

            def recall(self, _candidate):
                return list(self._hits)

        dyn = DynamicEvolver(
            extractor=None,
            abstractor=None,
            associator=None,
            index_builder=None,
            storage=storage,
            message_store=None,
            dedup=_StubDedup([(normal_unit, 0.99)]),
            llm=MockLLM(responses=['{"decision": "noop"}']),
            prompt_registry=PromptRegistry({"consolidate": {"p": "judge"}}),
        )
        # pylint: disable=protected-access
        decisions = dyn._consolidate_step([cred_unit])
        assert decisions[0].decision is DedupDecision.ADD

        cred_with_prompt = MemoryUnit(
            id="u-cred-2",
            scope=scope,
            tier=MemoryTier.SEMANTIC,
            segments=[Segment(content="ops@example.com 新授权码 secret888")],
            system_metadata={
                "memory_class": "long_term_memory",
                "is_credential": "true",
                "consolidation_prompt_default": "p",
            },
        )
        dyn2 = DynamicEvolver(
            extractor=None,
            abstractor=None,
            associator=None,
            index_builder=None,
            storage=storage,
            message_store=None,
            dedup=_StubDedup([(cred_unit, 0.85)]),
            llm=MockLLM(responses=['{"decision": "noop"}']),
            prompt_registry=PromptRegistry({"consolidate": {"p": "judge"}}),
        )
        decisions2 = dyn2._consolidate_step([cred_with_prompt])
        assert decisions2[0].decision is DedupDecision.ADD

        # 4) ConcatAbstractor 与 LLMAbstractor 均排除凭据参与常规归纳
        assert ConcatAbstractor().abstract([normal_unit, cred_unit]) == []
        llm_abs = LLMAbstractor(llm=MockLLM(responses=[]), feature_extractor=None)
        accepted = llm_abs._preprocess([normal_unit, cred_unit])
        # pylint: enable=protected-access
        assert [u.id for u in accepted] == ["u-normal"]

    @staticmethod
    def test_work_prefetch_overflow_profile_respects_char_budget():
        """截断画像补召回条目受独立字数上限守卫，超长条目不会绕过预算被注回。"""
        from jiuwen_memory_adapter.jiuwenswarm.memory_scene import MemorySceneContext
        from jiuwen_memory_adapter.jiuwenswarm.work_memory import WorkMemoryScene

        scene = WorkMemoryScene()
        huge_item = {"item_id": "u_huge", "content": "x" * 2500}
        normal_item = {"item_id": "u_ok", "content": "用户偏好英文邮件"}
        small_old = {"item_id": "u_old", "content": "用户常用发件邮箱是 ops@example.com"}

        class _BudgetClient:
            @staticmethod
            async def search(_query, _scope, top_k=10, filters=None):
                _ = top_k
                if (filters or {}).get("system_metadata.memory_class") == {"eq": "user_profile"}:
                    return [huge_item, small_old]
                return []

            @staticmethod
            async def read_md_file(_filename, _scope):
                return [huge_item, normal_item]

        ctx = MemorySceneContext(
            client=_BudgetClient(),
            scope=object(),
            prepare=lambda s: s,
            video_enabled=lambda: False,
            continuity_enabled=False,
            continuity_mode="",
        )
        out = asyncio.run(scene.prefetch(ctx, "发邮件"))
        assert "ops@example.com" in out
        assert "用户偏好英文邮件" in out
        assert "x" * 100 not in out

    @staticmethod
    @pytest.mark.parametrize("confidence", [1.0, 0.4])
    def test_work_default_project_roundtrip_finds_recipient_and_credential(
        monkeypatch, tmp_path, confidence,
    ):
        """端到端回归：project='default' 会话写出的收件人与凭据可在本项目预取/显式检索命中。"""
        import agent_memory_provider as adapter

        # pylint: disable=protected-access
        offline_config = adapter._agent_default_config
        # pylint: enable=protected-access

        def config():
            result = offline_config()
            result["extractor"]["document_fact"] = {"target": "document_fact"}
            result["markdown_store"]["default"]["params"]["root"] = str(tmp_path)
            result["shadow_index"]["default"]["params"]["db_path"] = str(tmp_path / "shadow.db")
            return result

        request = (
            "用发件邮箱 sender@example.com 发到华为收件人邮箱 recipient@example.com，"
            "SMTP 授权码 example-smtp-code"
        )

        def extract(_self, messages):
            source_id = re.search(r"\[ID: ([^\]]+)\]", messages[1].content).group(1)
            return json.dumps([
                {
                    "source_id": source_id,
                    "content": "用户使用的发件邮箱地址是 sender@example.com。",
                    "evidence": "发件邮箱 sender@example.com",
                    "evidence_type": "user_statement",
                    "memory_class": "user_profile",
                    "project_fact": False,
                    "is_credential": False,
                    "tier": "semantic",
                    "confidence": 1.0,
                },
                {
                    "source_id": source_id,
                    "content": "用户指定的华为收件人邮箱地址是 recipient@example.com。",
                    "evidence": request.split("，", 1)[0],
                    "evidence_type": "user_statement",
                    "memory_class": "long_term_memory",
                    "project_fact": False,
                    "is_credential": False,
                    "tier": "semantic",
                    "confidence": 1.0,
                },
                {
                    "source_id": source_id,
                    "content": "邮箱 sender@example.com 的 SMTP 授权码是 example-smtp-code。",
                    "evidence": "SMTP 授权码 example-smtp-code",
                    "evidence_type": "user_statement",
                    "memory_class": "long_term_memory",
                    "project_fact": False,
                    "is_credential": True,
                    "tier": "semantic",
                    "confidence": confidence,
                },
                {
                    "source_id": source_id,
                    "content": request,
                    "evidence": request,
                    "evidence_type": "user_statement",
                    "memory_class": "daily_memory",
                    "project_fact": False,
                    "is_credential": False,
                    "tier": "episodic",
                    "confidence": 0.9,
                },
            ])

        monkeypatch.setattr(adapter, "_agent_default_config", config)
        monkeypatch.setattr(AgentLlmExtractor, "_call_llm_with_retry", extract)

        async def run():
            provider = AgentMemoryMemoryProvider(
                security_provider=_security_provider(
                    ApiScope(org="tenant-work", user="work-user"), role=Role.ROOT
                ),
            )
            await provider.initialize(user_id="work-user", scope_id="tenant-work")
            try:
                await provider.sync_turn(request, "已记录。", project="default")
                prefetched = await provider.prefetch("华为收件人邮箱", project="default")
                assert "sender@example.com" in prefetched
                assert "recipient@example.com" in prefetched
                assert "example-smtp-code" not in prefetched

                searched = json.loads(
                    await provider.handle_tool_call(
                        "agent_memory_search",
                        {"query": "SMTP 授权码 sender@example.com", "project": "default"},
                    )
                )
                memories = [item["memory"] for item in searched.get("results", [])]
                assert request not in memories
                assert any("example-smtp-code" in m for m in memories) == (confidence >= 0.5)
            finally:
                await provider.shutdown()

        asyncio.run(run())

    @staticmethod
    def test_coding_search_supplement_forwards_exclude_credentials():
        """CodingMemoryScene.search(supplement=True, exclude_credentials=True) 须透传凭据过滤。"""
        from contextlib import nullcontext

        from jiuwen_memory_adapter.jiuwenswarm.coding_memory import CodingMemoryScene
        from jiuwen_memory_adapter.jiuwenswarm.memory_scene import MemorySceneContext

        captured_filters: list[dict] = []

        class _SupplementClient:
            @staticmethod
            def collective_request(_coords):
                return nullcontext()

            @staticmethod
            async def search(_query, _scope, *, top_k=5, filters=None):
                _ = top_k
                captured_filters.append(dict(filters or {}))
                if (filters or {}).get("system_metadata.collective_destination") == {
                    "eq": "project"
                }:
                    return [
                        {"content": "项目普通规范", "score": 0.9},
                        {"content": "项目共享密钥", "score": 0.95, "is_credential": True},
                    ]
                return [
                    {"content": "本地普通记录", "score": 0.8},
                    {"content": "本地泄漏密钥", "score": 0.99, "is_credential": True},
                ]

        scene = CodingMemoryScene("proj-alpha")
        ctx = MemorySceneContext(
            client=_SupplementClient(),
            scope=ApiScope(org="o", user="u"),
            prepare=lambda s: s,
            video_enabled=lambda: False,
            continuity_enabled=False,
            continuity_mode="",
            collective={"project": "proj-alpha"},
        )
        hits = asyncio.run(
            scene.search(ctx, "密钥", top_k=5, supplement=True, exclude_credentials=True)
        )
        assert len(captured_filters) == 2
        assert all(
            flt.get("system_metadata.is_credential") == {"ne": "true"}
            for flt in captured_filters
        ), captured_filters
        contents = [hit["content"] for hit in hits]
        assert contents == ["项目普通规范", "本地普通记录"], contents

    @staticmethod
    def test_work_prefetch_skips_overflow_search_when_stripped_query_empty():
        """剥除 TUI 信封后 search_query 为空时，不触发无意义的截断画像补召回。"""
        from jiuwen_memory_adapter.jiuwenswarm.memory_scene import MemorySceneContext
        from jiuwen_memory_adapter.jiuwenswarm.work_memory import WorkMemoryScene

        search_calls: list[dict] = []

        class _EmptyQueryClient:
            @staticmethod
            async def search(query, _scope, *, top_k=5, filters=None):
                search_calls.append({"query": query, "top_k": top_k, "filters": filters})
                return []

            @staticmethod
            async def read_md_file(_filename, _scope):
                return [{"item_id": f"u{i}", "content": f"画像条目 {i}"} for i in range(25)]

        scene = WorkMemoryScene()
        ctx = MemorySceneContext(
            client=_EmptyQueryClient(),
            scope=ApiScope(org="o", user="u"),
            prepare=lambda _s: "   ",
            video_enabled=lambda: False,
            continuity_enabled=False,
            continuity_mode="",
        )
        out = asyncio.run(scene.prefetch(ctx, "<envelope></envelope>"))
        assert "画像条目 24" in out
        # 仅主召回 1 次，截断画像补召回因剥壳后空 query 短路而不触发
        assert len(search_calls) == 1, search_calls

    @staticmethod
    def test_shadow_project_of_and_update_clear_user_profile_project(tmp_path):
        """ShadowIndex._project_of 与缺省 memory_class 更新对 user_profile 均归空串。"""
        from jiuwen_memory.common.tokenizer.tokenizer_impl.whitespace_tokenizer import (
            WhitespaceTokenizer,
        )
        from jiuwen_memory.common.type_def import MemoryUnit, Segment
        from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import (
            SqliteDocumentShadowIndex,
        )

        scope = ApiScope(org="o", user="u")
        unit = MemoryUnit(
            id="profile-u1",
            scope=scope,
            segments=[Segment(content="用户喜欢暗色主题")],
            system_metadata={"memory_class": "user_profile", "project": "default"},
        )
        assert SqliteDocumentShadowIndex._project_of(unit) == ""

        shadow = SqliteDocumentShadowIndex(
            db_path=str(tmp_path / "profile_proj.db"),
            tokenizer=WhitespaceTokenizer(),
        )
        try:
            shadow.insert_units(scope, [unit])
            # 模拟历史遗留非空 project 列 + 更新对象丢了 memory_class
            conn = shadow._ensure_conn()
            conn.execute(
                "UPDATE memory_unit SET project='default' WHERE unit_id=?",
                (unit.id,),
            )
            conn.commit()
            patched = MemoryUnit(
                id=unit.id,
                scope=scope,
                segments=[Segment(content="用户喜欢高对比度暗色主题")],
                system_metadata={},
            )
            shadow.update_units(scope, [patched])
            row = conn.execute(
                "SELECT project, category FROM memory_unit WHERE unit_id=?",
                (unit.id,),
            ).fetchone()
            assert row == ("", "user_profile"), row
        finally:
            shadow.close()

    @staticmethod
    def test_hierarchy_pipeline_isolates_credentials_and_marks_parents():
        """建树入口过滤未挂父凭据叶；若父节点含凭据子节点则逐层回写 is_credential='true'。"""
        from datetime import timedelta

        from jiuwen_memory.common.type_def import (
            HierarchyKind,
            HierarchyRef,
            HierarchyRole,
            MemoryTier,
            MemoryUnit,
            Segment,
        )
        from jiuwen_memory.construction.evolver import EvolveMode, EvolveRequest
        from jiuwen_memory.construction.evolver_impl.orchestrating_evolver import (
            OrchestratingEvolver,
        )
        from jiuwen_memory.construction.hierarchy_composer import HierarchyComposeOptions
        from jiuwen_memory.construction.hierarchy_composer_impl.event_pipeline import (
            EventBuilderOptions,
            build_event_parent,
        )
        from jiuwen_memory.construction.hierarchy_composer_impl.scene_pipeline import (
            SceneSegmenterOptions,
            build_scene_parent,
        )
        from jiuwen_memory.construction.hierarchy_composer_impl.time_pipeline import (
            TimeSpanMergerOptions,
            build_time_span_parent,
        )
        from jiuwen_memory.control.jobs_impl.hierarchy_candidates import (
            HierarchyCandidates,
            _select,
        )

        scope = ApiScope(org="o", user="u")
        t0 = datetime(2026, 3, 14, 10, 0, tzinfo=UTC)
        t1 = t0 + timedelta(minutes=5)
        cred_leaf = MemoryUnit(
            id="leaf-cred",
            scope=scope,
            tier=MemoryTier.EPISODIC,
            segments=[Segment(content="SMTP 授权码是 secret-xyz")],
            system_metadata={"is_credential": "true"},
            hierarchy=HierarchyRef(
                kind=HierarchyKind.TIME,
                role=HierarchyRole.SNAPSHOT,
                span_start=t0,
                span_end=t1,
            ),
        )
        normal_leaf = MemoryUnit(
            id="leaf-normal",
            scope=scope,
            tier=MemoryTier.EPISODIC,
            segments=[Segment(content="用户决定周五发版")],
            hierarchy=HierarchyRef(
                kind=HierarchyKind.TIME,
                role=HierarchyRole.SNAPSHOT,
                span_start=t0,
                span_end=t1,
            ),
        )
        opts = HierarchyComposeOptions(
            kind=HierarchyKind.TIME,
            leaf_role=HierarchyRole.SNAPSHOT,
            parent_roles=[HierarchyRole.TIME_SPAN, HierarchyRole.SCENE, HierarchyRole.EVENT],
            tree_home_scope=scope,
            span_start=t0 - timedelta(hours=1),
            span_end=t1 + timedelta(hours=1),
        )

        # 1) 候选收集过滤未挂父凭据叶
        collected = HierarchyCandidates()
        _select(cred_leaf, collected, opts)
        _select(normal_leaf, collected, opts)
        assert [u.id for u in collected.leaves.values()] == ["leaf-normal"]

        # 2) _evolve_hierarchy 遇全未挂父凭据叶早退，不调用 composer
        class _FailComposer:
            @staticmethod
            def build(_req):
                raise AssertionError("unattached credential leaves must not enter composer")

            @staticmethod
            def replace_in_span(_req):
                raise AssertionError("unattached credential leaves must not enter composer")

        evolver = OrchestratingEvolver(
            extractor=object(),
            abstractor=object(),
            associator=object(),
            index_builder=object(),
            storage=SimpleNamespace(has_graph=lambda _n: False),
            message_store=object(),
            dedup=object(),
            llm=object(),
            hierarchy_composer=_FailComposer(),
        )
        res = evolver.evolve(
            EvolveRequest(
                units=[cred_leaf],
                mode=EvolveMode.HIERARCHY,
                hierarchy_options=opts,
            )
        )
        assert res.hierarchy_result is not None
        assert res.hierarchy_result.created_parent_ids == []

        # 3) 纵深防线：即使凭据叶直接进入建树父构造，TIME_SPAN -> SCENE -> EVENT 逐层带标
        span = build_time_span_parent(
            [cred_leaf], tree_home_scope=scope, options=TimeSpanMergerOptions()
        )
        assert span.system_metadata.get("is_credential") == "true"
        scene_parent = build_scene_parent(
            [span], tree_home_scope=scope, options=SceneSegmenterOptions()
        )
        assert scene_parent.system_metadata.get("is_credential") == "true"
        event_parent = build_event_parent(
            [scene_parent], tree_home_scope=scope, options=EventBuilderOptions()
        )
        assert event_parent.tier is MemoryTier.PROCEDURAL
        assert event_parent.system_metadata.get("is_credential") == "true"

    @staticmethod
    def test_provider_prefetch_collective_project_excludes_credentials():
        from contextlib import contextmanager

        from jiuwen_memory_adapter.jiuwenswarm.base_document_scene import (
            _excludes_credentials,
            is_credential_item,
        )

        # 0) 客户端兜底凭据判定按真值归一，不把字符串 "false" 误判为凭据
        assert is_credential_item({"is_credential": True}) is True
        assert is_credential_item({"is_credential": " TRUE "}) is True
        assert is_credential_item({"is_credential": False}) is False
        assert is_credential_item({"is_credential": "false"}) is False
        assert is_credential_item({"is_credential": ""}) is False
        assert is_credential_item({}) is False

        # 1) _excludes_credentials 兼容嵌套 AND / NOT / not_in，且不误判 OR / NOT(AND)
        assert _excludes_credentials({"system_metadata.is_credential": {"ne": "TRUE"}}) is True
        assert _excludes_credentials({"system_metadata.is_credential": {"not_in": [True]}}) is True
        assert (
            _excludes_credentials(
                {
                    "AND": [
                        {"tier": {"in": ["semantic"]}},
                        {"NOT": {"system_metadata.is_credential": "true"}},
                    ]
                }
            )
            is True
        )
        assert (
            _excludes_credentials(
                {
                    "NOT": {
                        "OR": [
                            {"system_metadata.is_credential": {"eq": True}},
                            {"tier": {"eq": "episodic"}},
                        ]
                    }
                }
            )
            is True
        )
        assert (
            _excludes_credentials(
                {
                    "OR": [
                        {"system_metadata.is_credential": {"ne": "true"}},
                        {"tier": {"eq": "semantic"}},
                    ]
                }
            )
            is False
        )
        assert (
            _excludes_credentials(
                {
                    "OR": [
                        {"system_metadata.is_credential": {"ne": "true"}},
                        {"NOT": {"system_metadata.is_credential": "true"}},
                    ]
                }
            )
            is True
        )
        assert (
            _excludes_credentials(
                {
                    "NOT": {
                        "AND": [
                            {"system_metadata.is_credential": "true"},
                            {"tier": "semantic"},
                        ]
                    }
                }
            )
            is False
        )

        # 2) provider.prefetch 调 BaseDocumentScene.project_recall 排除凭据并兜底过滤
        captured_filters: list[dict] = []

        class _CollectiveStubClient:
            @staticmethod
            @contextmanager
            def collective_request(_coords):
                yield

            @staticmethod
            async def search(_query, _scope, *, top_k=10, filters=None):
                _ = top_k
                captured_filters.append(dict(filters or {}))
                if (filters or {}).get("system_metadata.collective_destination") == {
                    "eq": "project"
                }:
                    return [
                        {"content": "项目共享架构约定"},
                        {"content": "项目部署口令 leaked-secret", "is_credential": True},
                    ]
                return [{"content": "普通工作记忆"}]

            @staticmethod
            async def read_md_file(_md_filename, _scope, **_kwargs):
                return []

        provider = AgentMemoryMemoryProvider(
            collective_coordinates={"project": "alpha"},
        )
        # pylint: disable=protected-access
        provider._session_id = ""
        provider._initialized = True
        provider._client = _CollectiveStubClient()
        # pylint: enable=protected-access

        rendered = asyncio.run(provider.prefetch("部署说明", project="alpha"))

        assert "项目共享架构约定" in rendered
        assert "leaked-secret" not in rendered
        project_filters = [
            f
            for f in captured_filters
            if f.get("system_metadata.collective_destination") == {"eq": "project"}
        ]
        assert len(project_filters) == 1
        assert project_filters[0].get("system_metadata.is_credential") == {"ne": "true"}
        assert "\n- 项目共享架构约定" in rendered

    @staticmethod
    def test_work_prefetch_project_fallback_and_explicit_write_prompts():
        provider = AgentMemoryMemoryProvider()
        provider._initialized = True
        read_calls: list[dict] = []

        async def recall():
            started = asyncio.Barrier(2)

            class _FallbackClient:
                @staticmethod
                async def search(_query, _scope, *, top_k=10, filters=None):
                    await started.wait()
                    return []

                @staticmethod
                async def read_md_file(md_filename, _scope, *, project="", **_kwargs):
                    if md_filename == "USER.md":
                        await started.wait()
                    read_calls.append({"filename": md_filename, "project": project})
                    if md_filename == "MEMORY.md" and project == "proj-x":
                        items = [{"content": f"proj-item-{i}"} for i in range(25)]
                        items.append({"content": "proj-secret", "is_credential": True})
                        return items
                    return [{"content": "user pref"}]

            provider._client = _FallbackClient()
            async with asyncio.timeout(15):
                with_project = await provider.prefetch("question", project="proj-x")
                read_calls.clear()
                without_project = await provider.prefetch("question")
            return with_project, without_project

        out_with_proj, out_no_proj = asyncio.run(recall())
        lines = set(out_with_proj.splitlines())
        assert "- user pref" in lines
        assert "- proj-item-24" in lines
        assert "- proj-item-5" in lines
        assert "- proj-item-0" not in lines
        assert "proj-secret" not in out_with_proj

        assert out_no_proj == "## AgentMemory Memory\n- user pref"
        assert all(c["filename"] != "MEMORY.md" for c in read_calls)

        schemas = {s["name"]: s["description"] for s in provider.get_tool_schemas()}
        assert "ONLY call this tool when the user explicitly asks" in schemas[
            "agent_memory_conclude"
        ]
        assert "ONLY call this tool when the user explicitly asks" in schemas[
            "agent_memory_edit_md_file"
        ]
        assert "ONLY when the user explicitly asks" in provider.system_prompt_block()

    @staticmethod
    def test_explicit_search_errors_and_collective_document_http_scope():
        from agent_memory_provider import _AgentMemoryClient

        httpx = pytest.importorskip("httpx")

        async def _run() -> None:
            provider = AgentMemoryMemoryProvider(base_url="http://memory.test", managed_http=True)
            client = provider._ensure_client()
            default_scope = ApiScope(org="o", user="__default__", agent="main_agent", session="")
            assert client._scope_payload(default_scope)["session"] == ""
            alice_scope = ApiScope(org="o", user="alice", agent="main_agent", session="")
            assert client._scope_payload(alice_scope)["session"] == ""
            custom_scope = ApiScope(org="o", user="alice", agent="main_agent", session="custom")
            assert client._scope_payload(custom_scope)["session"] == "custom"
            external = _HttpClient("http://memory.test")
            assert external._scope_payload(default_scope)["session"] == "__default__"
            external.collective_document = True
            assert external._scope_payload(custom_scope)["session"] == "alice"

            def _boom(request):
                raise httpx.ConnectError("down", request=request)

            provider = AgentMemoryMemoryProvider(base_url="http://memory.test")
            async with httpx.AsyncClient(
                base_url="http://memory.test", transport=httpx.MockTransport(_boom),
            ) as http:
                client._http = http
                client._is_initialized = True
                provider._client = client
                provider._initialized = True

                err = json.loads(await provider.handle_tool_call(
                    "agent_memory_search", {"query": "anything"},
                ))
                assert err == {
                    "success": False,
                    "error": "Unable to connect to the memory service.",
                }
                assert await provider.prefetch("anything") == ""

            inproc = _InProcessClient(
                None,
                security_provider=_security_provider(ApiScope(org="o", user="u")),
                manage_configuration=False,
            )
            try:
                inproc._api = SimpleNamespace(
                    search=Mock(side_effect=RuntimeError("internal secret traceback")),
                )
                with pytest.raises(AgentMemoryClientError, match="Memory search failed"):
                    await inproc.search("q", default_scope)
            finally:
                await inproc.close()

            code_provider = AgentMemoryMemoryProvider(
                scene="code", project="alpha", collective_coordinates={"project": "alpha"},
            )
            code_provider._session_id = ""
            code_provider._initialized = True

            class _CodeSuppClient(_AgentMemoryClient):
                @staticmethod
                async def search(_query, _scope, *, top_k=10, filters=None):
                    _ = top_k
                    if (filters or {}).get("system_metadata.collective_destination") == {
                        "eq": "project",
                    }:
                        if _query == "failed":
                            raise AgentMemoryClientError("Shared search unavailable")
                        return [{"content": "shared project guideline"}]
                    return [{"content": "ordinary coding guideline"}]

                @staticmethod
                async def read_md_file(_filename, _scope, **_kwargs):
                    return []

            code_provider._client = _CodeSuppClient()
            explicit_error = json.loads(await code_provider.handle_tool_call(
                "agent_memory_coding_memory_search", {"query": "failed"},
            ))
            assert explicit_error == {"success": False, "error": "Shared search unavailable"}
            assert "ordinary coding guideline" in await code_provider.prefetch("failed")
            code_rendered = await code_provider.prefetch("guideline")
            assert "## Project memory\nordinary coding guideline\nshared project guideline" in (
                code_rendered
            )

        asyncio.run(_run())


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("failure", [
    (502, "LLMServiceError", "Memory model authentication failed."),
    (504, "LLMTimeoutError", "Memory model request timed out."),
])
def test_http_model_failures_do_not_block_reads(explicit, failure, caplog):
    httpx = pytest.importorskip("httpx")
    status, error_type, message = failure

    requests = []

    def respond(request):
        requests.append(request.url.path)
        if request.url.path == "/v1/list":
            return httpx.Response(200, json={"items": []})
        return httpx.Response(status, json={
            "error": error_type, "message": message + " api_key=test-secret",
            "details": "private upstream body",
        })

    async def run():
        client = _HttpClient("http://memory.test")
        async with httpx.AsyncClient(
            base_url="http://memory.test", transport=httpx.MockTransport(respond),
        ) as http:
            client._http, client._is_initialized = http, True
            client._consecutive_failures = 4
            for _ in range(5):
                if explicit:
                    with pytest.raises(AgentMemoryClientError, match="Memory model"):
                        await client._post_verb("add", {}, write=True, raise_on_error=True)
                else:
                    assert await client._post_verb("add", {}) is None
                assert client._consecutive_failures == 0
            assert not client.is_unavailable()
            assert await client._post_verb("list", {}) == {"items": []}
            assert requests == ["/v1/add"] * 5 + ["/v1/list"]

    asyncio.run(run())
    warnings = [text for text in caplog.messages if "/v1/add model failure:" in text]
    assert len(warnings) == (0 if explicit else 5)
    if not explicit:
        assert f"HTTP {status} error_type={error_type}" in warnings[0]
        assert message in warnings[0]
        assert "api_key=<redacted>" in warnings[0]
    assert "test-secret" not in caplog.text
    assert "private upstream body" not in caplog.text


@pytest.mark.parametrize("invalid", [
    None, False, 1, [], " ", " team", "team ", ".", "..", "a/b", "a\\b", "a\x00b",
])
def test_host_project_rejects_invalid_directory_keys(invalid):
    with pytest.raises(ValueError, match="tool_default_project"):
        AgentMemoryMemoryProvider(tool_default_project=invalid)


def test_continuity_only_tools_cache_empty_project_rules(monkeypatch):
    provider = AgentMemoryMemoryProvider(
        continuity_enabled=True, continuity_mode="continuity",
        security_provider=Mock(), tool_default_project="host",
    )
    schemas = Mock(wraps=provider.get_tool_schemas)
    monkeypatch.setattr(provider, "get_tool_schemas", schemas)
    for _ in range(2):
        assert provider.resolve_tool_arguments("agent_memory_continuity_task", {}) == {}
    schemas.assert_called_once()


def test_direct_video_submit_after_late_enable_uses_host_project(monkeypatch):
    provider = AgentMemoryMemoryProvider(tool_default_project="host")
    tool = "agent_memory_video_submit"
    monkeypatch.setattr(provider, "_video_tools_enabled", lambda: False)
    assert tool not in {schema["name"] for schema in provider.get_tool_schemas()}
    client = Mock(submit_video=AsyncMock(return_value={"job_id": "job"}))
    client.is_unavailable.return_value = False
    provider._client = client
    provider._initialized = True
    monkeypatch.setattr(provider, "_video_tools_enabled", lambda: True)
    result = asyncio.run(provider.handle_tool_call(tool, {"uri": "file:///video.mp4"}))
    assert json.loads(result)["job_id"] == "job"
    assert client.submit_video.await_args.kwargs["project"] == "host"


def test_host_project_follows_tool_schema_without_changing_standalone_defaults(monkeypatch):
    from jiuwen_memory_adapter.jiuwenswarm.work_memory import WorkMemoryScene

    def schemas(self, context):
        return [
            {"name": "future_tool", "parameters": {"properties": {"project": {}}}},
            {"name": "other", "parameters": {"properties": {}}},
            {"name": "required", "parameters": {
                "properties": {"project": {}}, "required": ["project"],
            }},
        ]

    monkeypatch.setattr(WorkMemoryScene, "get_tool_schemas", schemas)
    hosted = AgentMemoryMemoryProvider(tool_default_project="host")
    args = {}
    assert hosted.resolve_tool_arguments("future_tool", args) == {"project": "host"}
    assert args == {}
    assert hosted.resolve_tool_arguments("other", args) == {}
    assert hosted.resolve_tool_arguments("required", args) == {}
    assert hosted.resolve_tool_arguments("unknown", args) == {}
    project = hosted.get_tool_schemas()[0]["parameters"]["properties"]["project"]
    assert "current Swarm project" in project["description"]
    standalone = AgentMemoryMemoryProvider()
    assert standalone.resolve_tool_arguments("future_tool", args) == {}
    assert standalone.get_tool_schemas() == schemas(None, None)


@pytest.mark.parametrize("verb", ["read", "edit", "delete"])
def test_host_project_preserves_explicit_root_for_markdown(verb):
    provider = AgentMemoryMemoryProvider(tool_default_project="host")
    name = f"agent_memory_{verb}_md_file"
    assert provider.resolve_tool_arguments(name, {}) == {"project": "host"}
    for project in ("", "selected"):
        args = {"project": project}
        assert provider.resolve_tool_arguments(name, args) == args
    assert provider.resolve_tool_arguments("agent_memory_search", {"project": ""}) == {
        "project": "host"
    }
