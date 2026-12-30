"""Scene-specific routing and profile enrichment for Local Hook recall."""

from __future__ import annotations

import asyncio
import threading
from contextlib import closing

import pytest

from jiuwen_memory.api import Scope
from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.security import internal_context
from jiuwen_memory_entry.local.hooks import (
    RecallExecutor,
    SceneRecallOptions,
    SceneRecallQuery,
)
from jiuwen_memory_entry.local.hosts import swarm_hook_scene as hook_scene
from tests.support.scoped_authenticator import ScopedAuthenticator

pytestmark = pytest.mark.unit


class _ProfileApi:
    def __init__(
        self, body="prefers concise answers", *, failure=None, release=None, summaries=None,
    ):
        self.reads = []
        self.body = body
        self.failure = failure
        self.release = release
        self.summaries = summaries or {}

    def read_md_file(self, context, filename, *, whole_document, security):
        self.reads.append((context, filename, whole_document, security.auth.actor))
        if filename == "memory_summary.md":
            project = context.extensions.get("coords", {}).get("project", "")
            target = context.extensions.get("collective_target", project)
            return {"body": self.summaries.get(target, "")}
        if self.failure is not None:
            raise self.failure
        if self.release is not None:
            assert self.release.wait(5)
        return {"body": self.body, "revision": "r1"}


@pytest.fixture(name="recall_scene")
def _recall_scene_fixture(monkeypatch):
    actor = Scope(org="local", user="swarm-install")
    security = internal_context(ScopedAuthenticator(actor))
    monkeypatch.setattr(
        hook_scene, "create_memory_scene", lambda *_: object(),
    )

    async def prefetch(*_args, **_kwargs):
        return "## Scene memories\n- project fact"

    monkeypatch.setattr(hook_scene, "prefetch_scene_memories", prefetch)
    scope = Scope(org="local", space="selected-project", user="swarm-install", agent="expert")

    def recall(api, *, timeout=0.5, top_k=None, scene=None):
        if scene is None:
            scene = {"name": "agent", "project": "repo-a"}
        with (
            closing(RecallExecutor(max_workers=1)) as profile_executor,
            closing(RecallExecutor(max_workers=2)) as summary_executor,
            closing(RecallExecutor(max_workers=1)) as space_executor,
        ):
            try:
                return asyncio.run(hook_scene.recall_scene(
                    api,
                    security,
                    SceneRecallQuery(scope=scope, scene=scene, query="query", top_k=top_k),
                    SceneRecallOptions(
                        profile_executor=profile_executor,
                        summary_executor=summary_executor,
                        space_executor=space_executor,
                        profile_timeout=timeout,
                        bind_collective=lambda *_: security,
                    ),
                ))
            finally:
                if api.release is not None:
                    api.release.set()

    return recall


def test_scene_recall_includes_profile_from_the_installed_project(recall_scene):
    api = _ProfileApi()
    result = recall_scene(api)

    assert "project fact" in result
    assert "## Dreaming user profile\nprefers concise answers" in result
    [(context, filename, whole_document, profile_actor)] = [
        read for read in api.reads if read[1] == "user_profile.md"
    ]
    assert context.scope == Scope(org="local", space="selected-project", user="swarm-install")
    assert filename == "user_profile.md" and whole_document is True
    assert profile_actor == Scope(org="local", space="selected-project", user="swarm-install")


def test_scene_recall_includes_only_the_current_project_summary(recall_scene):
    api = _ProfileApi(summaries={
        "repo-a": "ship on Fridays",
        "selected-project": "wrong space fallback",
        "repo-b": "ship on Mondays",
    })

    result = recall_scene(api)

    assert "## Project long-term memory\nship on Fridays" in result
    assert "ship on Mondays" not in result
    assert "wrong space fallback" not in result
    assert "## Dreaming user profile\nprefers concise answers" in result
    [(context, _, whole_document, actor)] = [
        read for read in api.reads if read[1] == "memory_summary.md"
    ]
    assert whole_document and context.scope == actor
    assert context.scope.space == "selected-project"
    assert context.extensions == {"coords": {"project": "repo-a"}}


def test_team_recall_uses_both_collective_summaries_and_the_member_scope(recall_scene):
    api = _ProfileApi(summaries={
        "repo-a": "personal project", "project": "release checklist", "team": "team review",
        "agent": "expert workflow",
    })
    scene = {
        "name": "team", "project": "repo-a", "coordinates": {"project": "repo-a", "team": "qa"},
    }
    result = recall_scene(api, scene=scene)
    assert "## Project long-term memory\nrelease checklist" in result
    assert "## Team long-term memory\nteam review" in result
    assert "personal project" not in result
    assert "prefers concise answers" in result
    reads = [c for c, name, whole, _ in api.reads if whole and name == "memory_summary.md"]
    assert "expert workflow" not in result
    assert {c.extensions["collective_target"] for c in reads} == {"team", "project"}
    assert all(c.scope.agent == "expert" for c in reads)


@pytest.mark.parametrize("has_hits", [True, False])
def test_unprojected_work_reads_root_summary_without_install_project_fallback(
    monkeypatch, has_hits,
):
    actor = Scope(org="local", user="swarm-install")
    security = internal_context(ScopedAuthenticator(actor))
    scope = Scope(org="local", space="selected-project", user=actor.user)
    api = _ProfileApi(summaries={"": "ship on Fridays", scope.space: "wrong summary"})
    reads = []
    searches = []

    def invoke(_api, verb, payload, _security):
        if verb == "search":
            searches.append(payload)
            return {"items": [{"content": "matching project fact"}] if has_hits else []}
        assert verb == "read_md_file"
        filename = payload["md_filename"]
        project = payload["context"].get("extensions", {}).get("coords", {}).get("project", "")
        reads.append((filename, project))
        content = "USER preferences" if filename == "USER.md" else "fallback project fact"
        return [{"id": filename, "segments": [{"content": content}]}]

    monkeypatch.setattr(hook_scene, "invoke_api", invoke)
    with (
        closing(RecallExecutor(max_workers=1)) as profile_executor,
        closing(RecallExecutor(max_workers=1)) as summary_executor,
        closing(RecallExecutor(max_workers=1)) as space_executor,
    ):
        result = asyncio.run(hook_scene.recall_scene(
            api,
            security,
            SceneRecallQuery(scope=scope, scene={"name": "agent"}, query="query"),
            SceneRecallOptions(
                profile_executor=profile_executor,
                summary_executor=summary_executor,
                space_executor=space_executor,
                profile_timeout=0.5,
                bind_collective=lambda *_: security,
            ),
        ))

    personal_searches = [s for s in searches if s["context"]["scope"]["user"] == actor.user]
    space_searches = [s for s in searches if not s["context"]["scope"]["user"]]
    assert len(personal_searches) == 1
    assert "system_metadata.project" not in personal_searches[0]["filters"]
    assert len(space_searches) == 1
    assert space_searches[0]["context"]["scope"]["space"] == scope.space
    assert space_searches[0]["context"]["extensions"] == {}
    assert reads == [("USER.md", "")]
    assert "wrong summary" not in result
    assert "USER preferences" in result
    assert "## Personal long-term memory\nship on Fridays" in result
    assert "## Dreaming user profile\nprefers concise answers" in result
    assert ("matching project fact" in result) == has_hits
    assert "fallback project fact" not in result


def test_profile_read_error_preserves_scene_recall(recall_scene):
    api = _ProfileApi(failure=RuntimeError("profile temporarily unavailable"))

    assert recall_scene(api) == "## Scene memories\n- project fact"
    assert api.reads


def test_profile_timeout_preserves_project_summary(recall_scene):
    api = _ProfileApi(
        release=threading.Event(), summaries={"repo-a": "ship on Fridays"},
    )
    result = recall_scene(api, timeout=0.05)

    assert "## Project long-term memory\nship on Fridays" in result
    assert "## Dreaming user profile" not in result


def test_profile_read_timeout_preserves_scene_recall(recall_scene):
    api = _ProfileApi(release=threading.Event())

    assert recall_scene(api, timeout=0.05) == "## Scene memories\n- project fact"
    assert api.reads


def test_scene_recall_truncates_profile(recall_scene):
    api = _ProfileApi(body="x" * 2500)

    assert recall_scene(api).split("## Dreaming user profile\n")[1] == "x" * 2000


@pytest.mark.parametrize(("name", "project"), [
    ("agent", "repo-a"), ("agent", "repo-b"), ("agent", ""),
    ("code", "中文.a-1"), ("code", "界" * 85),
    ("code", "repo-a"), ("code", "repo-b"), ("code", "default"),
])
def test_ordinary_project_routes_writes_inside_install_space(name, project):
    scene = hook_scene.parse_scene({"name": name, "project": project})
    scope = hook_scene.scene_scope(Scope(org="local", user="u"), "installed-project", scene)
    assert scope.space == "installed-project"
    verb, payload = hook_scene.build_scene_write(scope, scene, "query", "answer", None)
    assert verb == "batch_add"
    assert payload["system_metadata"].get("project", "") == project


@pytest.mark.parametrize("project", ["..", ".", "../a", "a/b", r"a\b", "C:drive", "x\0", " ",
    "MEMORY.md", "Memory_Summary.md", "long_term_memory.md", "VIDEO.md", "MEDIA.md",
    "CON", "nul.txt", "COM0", "LPT9.foo", "a\x7f", "界" * 86,
    "dreaming", "DREAMING", "x\x85", "x\ud800", "a" * 256,
])
def test_unsafe_business_project_is_rejected(project):
    with pytest.raises(ValidationError, match="project"):
        hook_scene.parse_scene({"name": "agent", "project": project})


def test_team_scene_cannot_claim_another_collective_project():
    with pytest.raises(ValidationError, match="project"):
        hook_scene.parse_scene({
            "name": "team", "project": "repo-a",
            "coordinates": {"team": "team-1", "project": "repo-b"},
        })


def test_start_task_profile_reads_user_md_and_dreaming_and_filters_credentials(monkeypatch):
    import time

    from jiuwen_memory_entry.local.hooks import TaskProfileOptions

    actor = Scope(org="local", user="swarm-install")
    security = internal_context(ScopedAuthenticator(actor))
    scope = Scope(org="local", space="selected-project", user=actor.user, agent="main")
    api = _ProfileApi(body="concise Chinese answers")

    def invoke(_api, verb, payload, _security):
        assert verb == "read_md_file" and payload["md_filename"] == "USER.md"
        return [
            {"id": "u-pref", "segments": [{"content": "prefers pytest"}]},
            {
                "id": "u-secret",
                "segments": [{"content": "api token sk-123"}],
                "system_metadata": {"is_credential": "true"},
            },
        ]

    monkeypatch.setattr(hook_scene, "invoke_api", invoke)
    with (
        closing(RecallExecutor(max_workers=1)) as profile_executor,
        closing(RecallExecutor(max_workers=1)) as dreaming_executor,
    ):
        collect = hook_scene.start_task_profile(
            api,
            security,
            scope,
            {"name": "agent", "project": "selected-project"},
            TaskProfileOptions(
                profile_executor=profile_executor,
                dreaming_executor=dreaming_executor,
            ),
        )
        entries = collect(time.monotonic() + 0.5)

    assert [entry["unit_id"] for entry in entries] == ["u-pref", "dreaming:user_profile.md"]
    assert entries[0]["content"] == "prefers pytest"
    assert entries[1]["content"] == "## Dreaming user profile\nconcise Chinese answers"


def test_start_task_profile_degrades_independently_when_either_source_times_out(monkeypatch):
    import time

    from jiuwen_memory_entry.local.hooks import TaskProfileOptions

    actor = Scope(org="local", user="swarm-install")
    security = internal_context(ScopedAuthenticator(actor))
    scope = Scope(org="local", space="selected-project", user=actor.user)

    # 1. Dreaming 挂起：及时返回且保留已读出的 USER.md
    slow_dreaming_api = _ProfileApi(release=threading.Event())

    def fast_invoke(_api, verb, payload, _security):
        _ = (verb, payload)
        return [{"id": "u-pref", "segments": [{"content": "prefers pytest"}]}]

    monkeypatch.setattr(hook_scene, "invoke_api", fast_invoke)
    with (
        closing(RecallExecutor(max_workers=1)) as profile_executor,
        closing(RecallExecutor(max_workers=1)) as dreaming_executor,
    ):
        try:
            started = time.monotonic()
            collect = hook_scene.start_task_profile(
                slow_dreaming_api,
                security,
                scope,
                {"name": "agent", "project": "selected-project"},
                TaskProfileOptions(
                    profile_executor=profile_executor,
                    dreaming_executor=dreaming_executor,
                ),
            )
            entries = collect(started + 0.05)
            elapsed = time.monotonic() - started
        finally:
            slow_dreaming_api.release.set()

    assert [entry["unit_id"] for entry in entries] == ["u-pref"]
    assert elapsed < 0.25, f"Dreaming 超时不得阻塞退出: elapsed={elapsed:.3f}s"

    # 2. USER.md 挂起：及时返回且保留已读出的 Dreaming user_profile.md
    user_gate = threading.Event()
    fast_dreaming_api = _ProfileApi(body="concise answers")

    def slow_invoke(_api, verb, payload, _security):
        _ = (verb, payload)
        user_gate.wait(2.0)
        return [{"id": "u-late", "segments": [{"content": "too late"}]}]

    monkeypatch.setattr(hook_scene, "invoke_api", slow_invoke)
    with (
        closing(RecallExecutor(max_workers=1)) as profile_executor,
        closing(RecallExecutor(max_workers=1)) as dreaming_executor,
    ):
        try:
            started = time.monotonic()
            collect = hook_scene.start_task_profile(
                fast_dreaming_api,
                security,
                scope,
                {"name": "agent", "project": "selected-project"},
                TaskProfileOptions(
                    profile_executor=profile_executor,
                    dreaming_executor=dreaming_executor,
                ),
            )
            entries = collect(started + 0.05)
            elapsed = time.monotonic() - started
        finally:
            user_gate.set()

    assert [entry["unit_id"] for entry in entries] == ["dreaming:user_profile.md"]
    assert elapsed < 0.25, f"USER.md 超时不得阻塞退出: elapsed={elapsed:.3f}s"


def test_start_task_profile_team_scene_uses_collective_profile_target(monkeypatch):
    import time

    from jiuwen_memory_entry.local.hooks import TaskProfileOptions

    actor = Scope(org="local", user="swarm-install")
    security = internal_context(ScopedAuthenticator(actor))
    # team 场景下 scene_scope 会清空 session，必须走 bind_collective + target="profile" 读 USER.md
    team_scene = {
        "name": "team",
        "project": "selected-project",
        "agent": "main_agent",
        "session": "__default__",
        "coordinates": {"team": "team-alpha", "project": "selected-project"},
        "background": False,
    }
    scope = hook_scene.scene_scope(actor, "selected-project", team_scene)
    assert scope.session == ""

    bound_calls = []

    def fake_bind(sec, _scope, coords, verb, payload):
        bound_calls.append((coords, verb, payload["context"].get("extensions")))
        return sec

    def invoke(_api, verb, payload, _security):
        assert verb == "read_md_file"
        assert payload["md_filename"] == "USER.md"
        assert payload["context"]["extensions"] == {"collective_target": "profile"}
        return [
            {"id": "team-prof", "segments": [{"content": "prefers bullet summaries"}]},
            {
                "id": "team-secret",
                "segments": [{"content": "secret sk-team"}],
                "system_metadata": {"is_credential": "true"},
            },
        ]

    monkeypatch.setattr(hook_scene, "invoke_api", invoke)
    api = _ProfileApi(body="team dreaming summary")
    with (
        closing(RecallExecutor(max_workers=1)) as profile_executor,
        closing(RecallExecutor(max_workers=1)) as dreaming_executor,
    ):
        collect = hook_scene.start_task_profile(
            api,
            security,
            scope,
            team_scene,
            TaskProfileOptions(
                profile_executor=profile_executor,
                dreaming_executor=dreaming_executor,
                bind_collective=fake_bind,
            ),
        )
        entries = collect(time.monotonic() + 0.5)

    assert len(bound_calls) == 1
    assert bound_calls[0][0] == {"team": "team-alpha", "project": "selected-project"}
    assert [entry["unit_id"] for entry in entries] == ["team-prof", "dreaming:user_profile.md"]
    assert entries[0]["content"] == "prefers bullet summaries"


@pytest.mark.parametrize("project", ["repo-b", "default", ""])
def test_scene_recall_explicit_project_space_supplement_forwards_top_k_and_deduplicates(
    monkeypatch, project,
):
    """普通 Swarm 场景应并发显式补查 Scope(org, space)，透传 top_k 并去重合并非凭据条目。"""
    actor = Scope(org="local", user="swarm-install")
    security = internal_context(ScopedAuthenticator(actor))
    scope = Scope(org="local", space="proj-a", user=actor.user, agent="main", session="s1")
    api = _ProfileApi(body="", summaries={})
    seen_space_payloads = []

    async def fake_prefetch(*_args, **kwargs):
        assert kwargs["project"] == project
        return "## AgentMemory Memory\n- personal note"

    def invoke(_api, verb, payload, _security):
        assert verb == "search"
        seen_space_payloads.append(payload)
        return {
            "items": [
                {"unit_id": "dup", "content": "personal note"},
                {"unit_id": "t1", "content": "shared task milestone"},
                {
                    "unit_id": "cred",
                    "content": "secret sk-999",
                    "system_metadata": {"is_credential": "true"},
                },
            ]
        }

    monkeypatch.setattr(hook_scene, "create_memory_scene", lambda *_: object())
    monkeypatch.setattr(hook_scene, "prefetch_scene_memories", fake_prefetch)
    monkeypatch.setattr(hook_scene, "invoke_api", invoke)
    with (
        closing(RecallExecutor(max_workers=1)) as profile_executor,
        closing(RecallExecutor(max_workers=1)) as summary_executor,
        closing(RecallExecutor(max_workers=1)) as space_executor,
    ):
        result = asyncio.run(hook_scene.recall_scene(
            api,
            security,
            SceneRecallQuery(
                scope=scope,
                scene={"name": "agent", "project": project},
                query="milestone",
                top_k=8,
            ),
            SceneRecallOptions(
                profile_executor=profile_executor,
                summary_executor=summary_executor,
                space_executor=space_executor,
                profile_timeout=0.5,
                bind_collective=lambda *_: security,
            ),
        ))

    assert len(seen_space_payloads) == 1
    space_req = seen_space_payloads[0]
    assert space_req["top_k"] == 8
    assert space_req["context"]["scope"] == {
        "org": "local", "space": "proj-a", "user": "", "agent": "", "session": "",
    }
    assert space_req["context"]["extensions"] == (
        {"coords": {"project": project}} if project else {}
    )
    assert space_req["filters"] == {
        "system_metadata.is_credential": {"ne": "true"},
        "system_metadata.memory_class": {"not_in": ["team_memory", "user_profile"]},
    }
    assert result.count("personal note") == 1
    assert "- shared task milestone" in result
    assert "sk-999" not in result


def test_scene_recall_project_space_supplement_degrades_on_permission_denied_and_skips_team(
    monkeypatch,
):
    """无空间读权时自动降级保留个人召回；team 场景不发起非集体空间补查。"""
    from jiuwen_memory.common.errors import PermissionDeniedError

    actor = Scope(org="local", user="swarm-install")
    security = internal_context(ScopedAuthenticator(actor))
    scope = Scope(org="local", space="proj-a", user=actor.user, agent="main")
    api = _ProfileApi(body="", summaries={})
    calls = []

    async def fake_prefetch(*_args, **_kwargs):
        return "## AgentMemory Memory\n- personal only"

    def deny_invoke(_api, verb, payload, _security):
        calls.append((verb, payload))
        raise PermissionDeniedError("no space-wide read")

    monkeypatch.setattr(hook_scene, "create_memory_scene", lambda *_: object())
    monkeypatch.setattr(hook_scene, "prefetch_scene_memories", fake_prefetch)
    monkeypatch.setattr(hook_scene, "invoke_api", deny_invoke)
    with (
        closing(RecallExecutor(max_workers=1)) as profile_executor,
        closing(RecallExecutor(max_workers=1)) as summary_executor,
        closing(RecallExecutor(max_workers=1)) as space_executor,
    ):
        denied_result = asyncio.run(hook_scene.recall_scene(
            api,
            security,
            SceneRecallQuery(
                scope=scope, scene={"name": "agent", "project": "proj-a"}, query="q",
            ),
            SceneRecallOptions(
                profile_executor=profile_executor,
                summary_executor=summary_executor,
                space_executor=space_executor,
                profile_timeout=0.5,
                bind_collective=lambda *_: security,
            ),
        ))
        assert denied_result == "## AgentMemory Memory\n- personal only"
        assert len(calls) == 1

        team_result = asyncio.run(hook_scene.recall_scene(
            api,
            security,
            SceneRecallQuery(
                scope=scope,
                scene={
                    "name": "team",
                    "project": "proj-a",
                    "coordinates": {"team": "t1", "project": "proj-a"},
                },
                query="q",
            ),
            SceneRecallOptions(
                profile_executor=profile_executor,
                summary_executor=summary_executor,
                space_executor=space_executor,
                profile_timeout=0.5,
                bind_collective=lambda *_: security,
            ),
        ))
        assert team_result == "## AgentMemory Memory\n- personal only"
        assert len(calls) == 1, "team 场景不得触发非集体空间补查"


def test_scene_recall_slow_project_space_supplement_does_not_block_asyncio_run(monkeypatch):
    """慢空间补查经有界 RecallExecutor 执行，超时后 asyncio.run 立即返回且保留普通召回。"""
    import time

    actor = Scope(org="local", user="swarm-install")
    security = internal_context(ScopedAuthenticator(actor))
    scope = Scope(org="local", space="proj-a", user=actor.user, agent="main")
    api = _ProfileApi(body="", summaries={})
    release = threading.Event()

    async def fast_prefetch(*_args, **_kwargs):
        return "## AgentMemory Memory\n- fast ordinary hit"

    def slow_invoke(_api, verb, _payload, _security):
        assert verb == "search"
        release.wait(2.0)
        return {"items": [{"unit_id": "late", "content": "too late"}]}

    monkeypatch.setattr(hook_scene, "create_memory_scene", lambda *_: object())
    monkeypatch.setattr(hook_scene, "prefetch_scene_memories", fast_prefetch)
    monkeypatch.setattr(hook_scene, "invoke_api", slow_invoke)
    space_executor = RecallExecutor(max_workers=1)
    try:
        with (
            closing(RecallExecutor(max_workers=1)) as profile_executor,
            closing(RecallExecutor(max_workers=1)) as summary_executor,
        ):
            started = time.monotonic()
            result = asyncio.run(hook_scene.recall_scene(
                api,
                security,
                SceneRecallQuery(
                    scope=scope,
                    scene={"name": "agent", "project": "proj-a"},
                    query="slow query",
                ),
                SceneRecallOptions(
                    profile_executor=profile_executor,
                    summary_executor=summary_executor,
                    profile_timeout=0.05,
                    bind_collective=lambda *_: security,
                    space_executor=space_executor,
                ),
            ))
            elapsed = time.monotonic() - started
    finally:
        release.set()
        space_executor.close()

    assert result == "## AgentMemory Memory\n- fast ordinary hit"
    assert elapsed < 0.35, f"asyncio.run 不得被慢空间补查阻塞: elapsed={elapsed:.3f}s"


def test_start_task_profile_queries_user_scope_first_and_falls_back_on_denied(monkeypatch):
    """Required #2 回归：跨会话 USER.md 优先查 user_scope，无权时回退精确 scope。"""
    import time

    from jiuwen_memory.common.errors import PermissionDeniedError
    from jiuwen_memory_entry.local.hooks import TaskProfileOptions

    actor = Scope(org="local", user="swarm-install")
    security = internal_context(ScopedAuthenticator(actor))
    scope = Scope(org="local", space="proj-a", user=actor.user, agent="bot-b", session="s2")
    api = _ProfileApi(body="")

    # 1. user_scope 成功时，返回跨会话全部非凭据画像（不被 s2 单条凭据或单条新画像遮蔽）
    called_scopes = []

    def invoke_user_scope(_api, verb, payload, _security):
        assert verb == "read_md_file" and payload["md_filename"] == "USER.md"
        called_scopes.append(payload["context"]["scope"])
        return [
            {"id": "s1-pref", "segments": [{"content": "s1 historical preference"}]},
            {
                "id": "s2-cred",
                "segments": [{"content": "s2 secret sk-123"}],
                "system_metadata": {"is_credential": "true"},
            },
            {"id": "s2-pref", "segments": [{"content": "s2 new preference"}]},
        ]

    monkeypatch.setattr(hook_scene, "invoke_api", invoke_user_scope)
    with (
        closing(RecallExecutor(max_workers=1)) as profile_executor,
        closing(RecallExecutor(max_workers=1)) as dreaming_executor,
    ):
        collect = hook_scene.start_task_profile(
            api,
            security,
            scope,
            {"name": "agent", "project": "proj-a", "session": "s2"},
            TaskProfileOptions(
                profile_executor=profile_executor,
                dreaming_executor=dreaming_executor,
            ),
        )
        entries = collect(time.monotonic() + 0.5)

    assert len(called_scopes) == 1
    assert called_scopes[0] == {
        "org": "local", "space": "proj-a", "user": "swarm-install", "agent": "bot-b", "session": "",
    }
    assert [entry["unit_id"] for entry in entries] == ["s1-pref", "s2-pref"]

    # 2. 受限令牌查 user_scope 被拒时，自动回退精确 target_scope
    fallback_scopes = []

    def invoke_deny_wide(_api, verb, payload, _security):
        assert verb == "read_md_file"
        req_scope = payload["context"]["scope"]
        fallback_scopes.append(req_scope)
        if not req_scope["session"]:
            raise PermissionDeniedError("narrow token cannot read user-wide scope")
        return [{"id": "s2-only", "segments": [{"content": "narrow session preference"}]}]

    monkeypatch.setattr(hook_scene, "invoke_api", invoke_deny_wide)
    with (
        closing(RecallExecutor(max_workers=1)) as profile_executor,
        closing(RecallExecutor(max_workers=1)) as dreaming_executor,
    ):
        collect_fb = hook_scene.start_task_profile(
            api,
            security,
            scope,
            {"name": "agent", "project": "proj-a", "session": "s2"},
            TaskProfileOptions(
                profile_executor=profile_executor,
                dreaming_executor=dreaming_executor,
            ),
        )
        fb_entries = collect_fb(time.monotonic() + 0.5)

    assert len(fallback_scopes) == 2
    assert fallback_scopes[1]["session"] == "s2"
    assert [entry["unit_id"] for entry in fb_entries] == ["s2-only"]


def test_team_scene_without_coordinates_still_skips_project_space_supplement(monkeypatch):
    """Optional #4 防御加固：即使绕过 parse_scene 传空 coordinates 的 team 场景也不补查纯空间。"""
    actor = Scope(org="local", user="swarm-install")
    security = internal_context(ScopedAuthenticator(actor))
    scope = Scope(org="local", space="proj-a", user=actor.user, agent="main")
    api = _ProfileApi(body="", summaries={})
    calls = []

    async def fake_prefetch(*_args, **_kwargs):
        return "## Team memories\n- team item"

    monkeypatch.setattr(hook_scene, "create_memory_scene", lambda *_: object())
    monkeypatch.setattr(hook_scene, "prefetch_scene_memories", fake_prefetch)
    monkeypatch.setattr(hook_scene, "invoke_api", lambda *args: calls.append(args))
    with (
        closing(RecallExecutor(max_workers=1)) as profile_executor,
        closing(RecallExecutor(max_workers=1)) as summary_executor,
        closing(RecallExecutor(max_workers=1)) as space_executor,
    ):
        result = asyncio.run(hook_scene.recall_scene(
            api,
            security,
            SceneRecallQuery(
                scope=scope,
                scene={"name": "team", "project": "proj-a", "coordinates": {}},
                query="q",
            ),
            SceneRecallOptions(
                profile_executor=profile_executor,
                summary_executor=summary_executor,
                space_executor=space_executor,
                profile_timeout=0.5,
                bind_collective=lambda *_: security,
            ),
        ))
    assert result == "## Team memories\n- team item"
    assert calls == []
