"""End-to-end verification for Issue #457: task continuity and ordinary memory interoperability."""

from __future__ import annotations

import pytest
import yaml

from jiuwen_memory.api import (
    Context,
    ContinuityWrite,
    LocalTokenStore,
    Role,
    Scope,
    TaskRequest,
    issue_token,
    token_digest,
)
from jiuwen_memory.api.memory_api_impl.assembly import assemble_runtime
from jiuwen_memory.common.errors import PermissionDeniedError
from jiuwen_memory.common.security import new_request_context
from jiuwen_memory.common.security.types import Surface
from jiuwen_memory.common.type_def import MemoryTier, MemoryUnit, Segment
from jiuwen_memory.control.types import SpaceMember, SpaceSpec
from jiuwen_memory.storage.store_manager import StoreManagerProducer
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.hooks import (
    CaptureRequest,
    HookService,
    InstallPolicy,
    RecallRequest,
)
from jiuwen_memory_entry.local.hosts import swarm_hook_scene
from jiuwen_memory_entry.local.turns import TurnStore

pytestmark = pytest.mark.integration

MODEL = ModelSettings(
    llm_base_url="http://127.0.0.1:1/v1",
    llm_model="offline",
    llm_api_key_ref="env:OFFLINE_KEY",
    embedder_base_url="http://127.0.0.1:1/v1",
    embedder_model="offline",
    embedder_api_key_ref="env:OFFLINE_KEY",
)


def _offline_local_config(home: MemoryHome, actor: Scope) -> dict:
    settings = yaml.safe_load(home.service_config.read_text(encoding="utf-8"))
    api = settings["memory_api"]
    api["globals"]["watch_document"] = False
    api["globals"]["continuity_connectors"] = {
        "jiuwenswarm-1": {
            "actor": {
                "org": actor.org,
                "space": actor.space,
                "user": actor.user,
                "agent": actor.agent,
                "session": actor.session,
            },
            "projects": ["proj-a", "proj-b"],
            "enabled": True,
            "source_app": "jiuwenswarm",
        }
    }
    api["tokenizer"] = {"default": {"target": "whitespace"}}
    api["shadow_index"]["default"]["params"]["tokenizer"] = "default"
    api["llm"] = {"default": "echo"}
    api["embedder"] = {
        "default": {"target": "hashing", "params": {"tokenizer": "default", "embedder_dim": 64}}
    }
    api["extractor"] = {"default": {"target": "keyword", "params": {"tokenizer": "default"}}}
    api["reranker"] = {"default": {"target": "overlap", "params": {"tokenizer": "default"}}}
    return settings


def _make_security(home: MemoryHome, actor: Scope, *, role: Role = Role.USER):
    token = issue_token()
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    try:
        store.register(f"test-{role.value}-{actor.user}", token_digest(token), actor, role)
        auth = store.resolve(token)
    finally:
        store.close()
    return new_request_context(auth, surface=Surface.HTTP)


def test_bound_task_and_ordinary_memories_interoperate_within_project_space(tmp_path):
    """Bound-task & ordinary Swarm Hooks interoperate within project space with strict guards."""
    home = MemoryHome(tmp_path / "home")
    init_home(home, document_root=tmp_path / "docs", model=MODEL)
    actor = Scope(org="local", user="jiuwenswarm-1")
    settings = _offline_local_config(home, actor)
    assert settings["memory_api"]["retriever"]["default"]["target"] == "pipeline"

    runtime = assemble_runtime(config=settings["memory_api"])
    try:
        api = runtime.api
        admin_sec = _make_security(home, Scope(org="local", user="local-admin"), role=Role.ADMIN)
        user_sec = _make_security(home, actor, role=Role.USER)

        for project in ("proj-a", "proj-b"):
            api.create_space(SpaceSpec(org="local", space=project), security=admin_sec)
            api.add_space_member(
                "local",
                project,
                SpaceMember(scope=actor),
                security=admin_sec,
            )

        ordinary_a = Scope(
            org="local", space="proj-a", user=actor.user, agent="main_agent", session="s-ordinary",
        )
        profile_scope_a = Scope(
            org="local", space="proj-a", user=actor.user, agent="main_agent", session="__default__",
        )
        ordinary_b = Scope(
            org="local", space="proj-b", user=actor.user, agent="main_agent", session="s-other",
        )
        project_a = Scope(org="local", space="proj-a")

        # Seed ordinary document memories (daily, long_term, USER.md, credential, other project)
        # pylint: disable=protected-access
        domain = StoreManagerProducer.build_named("default", runtime._kernel.ctx).domain_store(
            "default"
        )
        domain.add(
            ordinary_a,
            [
                MemoryUnit(
                    id="ord-daily-a",
                    scope=ordinary_a,
                    tier=MemoryTier.EPISODIC,
                    segments=[Segment(content="release checklist daily progress updated")],
                    system_metadata={
                        "memory_class": "daily_memory",
                        "project": "proj-a",
                    },
                ),
                MemoryUnit(
                    id="ord-ltm-a",
                    scope=ordinary_a,
                    tier=MemoryTier.SEMANTIC,
                    segments=[Segment(content="release checklist long term architecture rule")],
                    system_metadata={
                        "memory_class": "long_term_memory",
                        "project": "proj-a",
                    },
                ),
                MemoryUnit(
                    id="ord-cred-a",
                    scope=ordinary_a,
                    tier=MemoryTier.SEMANTIC,
                    segments=[Segment(content="release checklist secret token sk-live-9999")],
                    system_metadata={
                        "memory_class": "long_term_memory",
                        "project": "proj-a",
                        "is_credential": "true",
                    },
                ),
            ],
        )
        domain.add(
            profile_scope_a,
            [
                MemoryUnit(
                    id="ord-profile-a",
                    scope=profile_scope_a,
                    tier=MemoryTier.SEMANTIC,
                    segments=[Segment(content="user prefers concise Chinese notes")],
                    system_metadata={"memory_class": "user_profile"},
                ),
            ],
        )
        domain.add(
            ordinary_b,
            [
                MemoryUnit(
                    id="ord-ltm-b",
                    scope=ordinary_b,
                    tier=MemoryTier.SEMANTIC,
                    segments=[Segment(content="release checklist belongs strictly to proj-b")],
                    system_metadata={
                        "memory_class": "long_term_memory",
                        "project": "proj-b",
                    },
                ),
            ],
        )

        created = api.continuity_task(
            project_a,
            TaskRequest("create", title="Release Checklist Task", request_id="req-create"),
            security=user_sec,
        )
        task_id = created["task"]["task_id"]
        bound = api.continuity_task(
            project_a,
            TaskRequest(
                "bind",
                task_id=task_id,
                connector_id="jiuwenswarm-1",
                context_id="s-task",
                expected_revision=created["task"]["revision"],
                request_id="req-bind",
            ),
            security=user_sec,
        )
        binding_id = bound["task"]["bindings"][0]["binding_id"]
        api.add(
            "release checklist task milestone completed",
            project_a,
            security=user_sec,
            continuity=ContinuityWrite(task_id=task_id, binding_id=binding_id, event_id="evt-1"),
        )

        turns = TurnStore(tmp_path / "turns.db")
        try:
            hook = HookService(
                api,
                turns,
                InstallPolicy(
                    install_id="jiuwenswarm-1",
                    connector_id="jiuwenswarm-1",
                    capture="all",
                    fixed_project="proj-a",
                    projects=("proj-a",),
                    org="local",
                    actor=actor,
                    host="jiuwenswarm",
                ),
                scene_backend=swarm_hook_scene,
            )
            # 1. Bound-task Hook recall sees task + daily + long_term + USER.md; blocks cred/proj-b
            result = hook.recall(
                user_sec,
                RecallRequest(
                    host_session_id="s-task",
                    turn_id="turn-1",
                    prompt="release checklist",
                    project="proj-a",
                    scene={
                        "name": "agent",
                        "project": "proj-a",
                        "agent": "main_agent",
                        "session": "__default__",
                        "coordinates": {},
                        "background": False,
                    },
                ),
            )
            assert result.status == "ok"
            contents = [item["content"] for item in result.view["items"]]
            joined = "\n".join(contents)
            assert "release checklist task milestone completed" in joined
            assert "release checklist daily progress updated" in joined
            assert "release checklist long term architecture rule" in joined
            assert "user prefers concise Chinese notes" in joined
            assert "sk-live-9999" not in joined
            assert "belongs strictly to proj-b" not in joined

            # 2. Reverse: ordinary Swarm Hook explicitly supplements Scope(org, space)
            ordinary_hook = hook.recall(
                user_sec,
                RecallRequest(
                    host_session_id="s-ordinary-unbound",
                    turn_id="turn-2",
                    prompt="release checklist task milestone",
                    project="proj-a",
                    scene={
                        "name": "agent",
                        "project": "proj-a",
                        "agent": "main_agent",
                        "session": "s-ordinary-unbound",
                        "coordinates": {},
                        "background": False,
                    },
                ),
            )
            assert ordinary_hook.status == "unbound"
            ordinary_text = ordinary_hook.view["text"]
            assert "release checklist task milestone completed" in ordinary_text
            assert "sk-live-9999" not in ordinary_text
            assert "belongs strictly to proj-b" not in ordinary_text

            # 3. Direct api.search on personal scope stays within principal scope (no rewrite)
            direct_personal = api.search(
                "release checklist task milestone",
                Context(ordinary_a, {"coords": {"project": "proj-a"}}),
                security=user_sec,
                top_k=10,
            )
            direct_personal_texts = [item.content for item in direct_personal.items]
            assert not any(
                "release checklist task milestone completed" in text
                for text in direct_personal_texts
            ), "直接传细粒度个人 Scope 时内核严禁隐式放宽到空间级"
            assert any(
                "release checklist long term architecture rule" in text
                for text in direct_personal_texts
            )

            # 4. Quarantine guard: quarantining connector blocks task memories on Scope(org, space)
            #    both in direct space search and in ordinary Swarm Hook supplement.
            api.quarantine_source(
                project_a, "jiuwenswarm-1", "compromised connector", security=admin_sec
            )
            quarantined_space = api.search(
                "release checklist task milestone",
                Context(project_a, {"coords": {"project": "proj-a"}}),
                security=user_sec,
                top_k=10,
            )
            quarantined_texts = [item.content for item in quarantined_space.items]
            assert not any(
                "release checklist task milestone completed" in text for text in quarantined_texts
            ), "被隔离来源的任务记忆在空间召回中必须被拦截"
            assert any(
                err.error_type == "dependency_check_required" for err in quarantined_space.errors
            )
            assert any(
                "release checklist long term architecture rule" in text
                for text in quarantined_texts
            )

            quarantined_hook = hook.recall(
                user_sec,
                RecallRequest(
                    host_session_id="s-ordinary-unbound",
                    turn_id="turn-3",
                    prompt="release checklist task milestone",
                    project="proj-a",
                    scene={
                        "name": "agent",
                        "project": "proj-a",
                        "agent": "main_agent",
                        "session": "s-ordinary-unbound",
                        "coordinates": {},
                        "background": False,
                    },
                ),
            )
            assert "release checklist task milestone completed" not in quarantined_hook.view["text"]
        finally:
            turns.close()
    finally:
        runtime.close(wait=True)


def test_cross_user_reads_blocked_without_space_authorization_and_swarm_hook_degrades(tmp_path):
    """Non-member with personal grant cannot read via Scope(org, space); Hook degrades."""
    from dataclasses import replace

    from jiuwen_memory.common.security.types import Action, Grant

    home = MemoryHome(tmp_path / "home")
    init_home(home, document_root=tmp_path / "docs", model=MODEL)
    alice = Scope(org="local", user="alice")
    bob = Scope(org="local", user="bob")
    settings = _offline_local_config(home, alice)
    settings["memory_api"]["authorizer"]["default"] = {
        "target": "standard",
        "params": {"grant_store": "default", "delegation_store": "default"},
    }

    runtime = assemble_runtime(config=settings["memory_api"])
    try:
        api = runtime.api
        admin_sec = _make_security(home, Scope(org="local", user="local-admin"), role=Role.ADMIN)
        root_sec = new_request_context(
            replace(admin_sec.auth, role=Role.ROOT), surface=Surface.HTTP
        )
        alice_sec = _make_security(home, alice, role=Role.USER)
        bob_sec = _make_security(home, bob, role=Role.USER)

        # Bob only has a personal-scope READ grant; Alice has a space-wide READ grant.
        bob_personal = Scope(org="local", space="proj-a", user="bob", agent="main")
        alice_personal = Scope(org="local", space="proj-a", user="alice", agent="main")
        project_a = Scope(org="local", space="proj-a")
        api.grant(
            Grant(grantor=bob_personal, grantee=bob, actions=frozenset({Action.READ})),
            security=root_sec,
        )
        api.grant(
            Grant(grantor=project_a, grantee=alice, actions=frozenset({Action.READ})),
            security=root_sec,
        )

        # pylint: disable=protected-access
        domain = StoreManagerProducer.build_named("default", runtime._kernel.ctx).domain_store(
            "default"
        )
        domain.add(
            alice_personal,
            [
                MemoryUnit(
                    id="alice-secret",
                    scope=alice_personal,
                    tier=MemoryTier.SEMANTIC,
                    segments=[Segment(content="shared keyword alice private architecture note")],
                    system_metadata={"memory_class": "long_term_memory", "project": "proj-a"},
                ),
            ],
        )
        domain.add(
            bob_personal,
            [
                MemoryUnit(
                    id="bob-own",
                    scope=bob_personal,
                    tier=MemoryTier.SEMANTIC,
                    segments=[Segment(content="shared keyword bob own personal note")],
                    system_metadata={"memory_class": "long_term_memory", "project": "proj-a"},
                ),
            ],
        )

        # 1. Bob cannot query Scope(org, space) directly (PEP rejects)
        with pytest.raises(PermissionDeniedError):
            api.search(
                "shared keyword",
                Context(project_a, {"coords": {"project": "proj-a"}}),
                security=bob_sec,
                top_k=10,
            )

        # 2. Bob's personal query sees only Bob's memory
        bob_res = api.search(
            "shared keyword",
            Context(bob_personal, {"coords": {"project": "proj-a"}}),
            security=bob_sec,
            top_k=10,
        )
        bob_contents = [item.content for item in bob_res.items]
        assert any("bob own personal note" in c for c in bob_contents)
        assert not any("alice private architecture note" in c for c in bob_contents)

        # 3. Bob's Swarm scene recall gracefully degrades when explicit space supplement is denied
        import asyncio
        from contextlib import closing

        from jiuwen_memory_entry.local.hooks import (
            RecallExecutor,
            SceneRecallOptions,
            SceneRecallQuery,
        )

        with (
            closing(RecallExecutor(max_workers=1)) as profile_executor,
            closing(RecallExecutor(max_workers=1)) as summary_executor,
            closing(RecallExecutor(max_workers=1)) as space_executor,
        ):
            bob_scene_text = asyncio.run(swarm_hook_scene.recall_scene(
                api,
                bob_sec,
                SceneRecallQuery(
                    scope=bob_personal,
                    scene={
                        "name": "agent",
                        "project": "proj-a",
                        "agent": "main",
                        "session": "bob-s1",
                        "coordinates": {},
                        "background": False,
                    },
                    query="shared keyword",
                ),
                SceneRecallOptions(
                    profile_executor=profile_executor,
                    summary_executor=summary_executor,
                    space_executor=space_executor,
                    profile_timeout=0.5,
                    bind_collective=lambda *_: bob_sec,
                ),
            ))
        assert "bob own personal note" in bob_scene_text
        assert "alice private architecture note" not in bob_scene_text

        # 4. Alice IS a space member: explicit Scope(org, space) sees project memories
        alice_space = api.search(
            "shared keyword",
            Context(project_a, {"coords": {"project": "proj-a"}}),
            security=alice_sec,
            top_k=10,
        )
        assert any("alice private architecture note" in item.content for item in alice_space.items)
        assert any("bob own personal note" in item.content for item in alice_space.items)

        # 5. Multi-member space: bound-task Hook search on Scope(org, space) must not leak
        #    another member's USER.md (user_profile) or non-collective team_memory.
        alice_profile = Scope(
            org="local", space="proj-a", user="alice", agent="main", session="__default__",
        )
        domain.add(
            alice_profile,
            [
                MemoryUnit(
                    id="alice-profile-private",
                    scope=alice_profile,
                    tier=MemoryTier.SEMANTIC,
                    segments=[Segment(content="shared keyword alice personal profile preference")],
                    system_metadata={"memory_class": "user_profile"},
                ),
            ],
        )
        api.grant(
            Grant(grantor=project_a, grantee=bob, actions=frozenset({Action.READ})),
            security=root_sec,
        )
        turns = TurnStore(tmp_path / "multi-member-turns.db")
        try:
            bob_hook = HookService(
                api,
                turns,
                InstallPolicy(
                    install_id="bob-install",
                    connector_id="bob-install",
                    capture="all",
                    fixed_project="proj-a",
                    projects=("proj-a",),
                    org="local",
                    actor=bob,
                    host="jiuwenswarm",
                ),
            )
            # pylint: disable=protected-access
            view = bob_hook._search(
                bob_sec,
                project_a,
                RecallRequest(
                    host_session_id="bob-task-s1",
                    turn_id="turn-mm-1",
                    prompt="shared keyword",
                    project="proj-a",
                    top_k=10,
                ),
                task_id=None,
                ordinary=False,
            )
            recalled_contents = [item["content"] for item in view["items"]]
            assert any("bob own personal note" in c for c in recalled_contents)
            assert not any("alice personal profile preference" in c for c in recalled_contents), (
                "多成员空间纯空间 Hook 召回严禁跨用户泄露他人的 user_profile"
            )
        finally:
            turns.close()
    finally:
        runtime.close(wait=True)


def test_role_view_discovers_ordinary_memories_under_project_space(tmp_path):
    """continuity.mode='role' on Scope(org, space) discovers ordinary units via get_for_recall."""
    home = MemoryHome(tmp_path / "home")
    init_home(home, document_root=tmp_path / "docs", model=MODEL)
    actor = Scope(org="local", user="jiuwenswarm-1")
    settings = _offline_local_config(home, actor)
    settings["memory_api"]["globals"]["continuity"] = {"enabled": True, "mode": "role"}

    runtime = assemble_runtime(config=settings["memory_api"])
    try:
        api = runtime.api
        admin_sec = _make_security(home, Scope(org="local", user="local-admin"), role=Role.ADMIN)
        user_sec = _make_security(home, actor, role=Role.USER)
        api.create_space(SpaceSpec(org="local", space="proj-a"), security=admin_sec)
        api.add_space_member("local", "proj-a", SpaceMember(scope=actor), security=admin_sec)

        ordinary_a = Scope(
            org="local", space="proj-a", user=actor.user, agent="main_agent", session="s-role",
        )
        project_a = Scope(org="local", space="proj-a")
        # pylint: disable=protected-access
        domain = StoreManagerProducer.build_named("default", runtime._kernel.ctx).domain_store(
            "default"
        )
        domain.add(
            ordinary_a,
            [
                MemoryUnit(
                    id="ord-role-1",
                    scope=ordinary_a,
                    tier=MemoryTier.SEMANTIC,
                    segments=[Segment(content="diagnosis rollback checklist verified")],
                    system_metadata={"memory_class": "long_term_memory", "project": "proj-a"},
                ),
            ],
        )

        role_view = api.search(
            "diagnosis rollback checklist",
            Context(project_a, {"coords": {"project": "proj-a"}}),
            security=user_sec,
            duty="diagnosis",
            top_k=10,
        )
        assert any(
            "diagnosis rollback checklist verified" in item.content for item in role_view.items
        ), f"role 视图语义发现应通过 get_for_recall 读回普通记忆，实际：{role_view.items}"
    finally:
        runtime.close(wait=True)


@pytest.fixture
def swarm_hooks(tmp_path, monkeypatch):
    import json

    from jiuwen_memory.common.llm.base import LlmProducer

    home = MemoryHome(tmp_path / "home")
    init_home(home, document_root=tmp_path / "docs", model=MODEL)
    actor = Scope(org="local", user="jiuwenswarm-1")
    settings = _offline_local_config(home, actor)
    settings["memory_api"]["extractor"] = {
        "default": {"target": "agent_llm", "params": {"llm": "default", "extractor_language": "cn"}}
    }

    runtime = assemble_runtime(config=settings["memory_api"])
    try:
        # pylint: disable=protected-access
        llm = LlmProducer.build_named("default", runtime._kernel.ctx)

        def _scripted_extract(messages, **_options):
            import re

            user_msg = str(getattr(messages[-1], "content", messages[-1]))
            match = re.search(r"\[ID:\s*([^\]]+)\]", user_msg)
            src_id = match.group(1).strip() if match else "1"
            if "proj-b" in user_msg or "gamma-secret" in user_msg:
                return json.dumps([
                    {
                        "source_id": src_id,
                        "target": "fact",
                        "title": "其他项目架构",
                        "content": "nebula gamma-secret belongs strictly to proj-b",
                        "memory_class": "long_term_memory",
                        "tier": "semantic",
                        "confidence": 1.0,
                    },
                ])
            return json.dumps([
                {
                    "source_id": src_id,
                    "target": "fact",
                    "title": "日常进展",
                    "content": "nebula daily progress checkpoint recorded via hook",
                    "memory_class": "daily_memory",
                    "tier": "episodic",
                    "confidence": 1.0,
                },
                {
                    "source_id": src_id,
                    "target": "fact",
                    "title": "长期存储约束",
                    "content": "nebula long term storage requires postgres16",
                    "memory_class": "long_term_memory",
                    "tier": "semantic",
                    "confidence": 1.0,
                },
                {
                    "source_id": src_id,
                    "target": "fact",
                    "title": "个人偏好",
                    "content": "nebula user prefers concise table answers",
                    "memory_class": "user_profile",
                    "tier": "semantic",
                    "confidence": 1.0,
                },
                {
                    "source_id": src_id,
                    "target": "fact",
                    "title": "访问凭据",
                    "content": "nebula api secret token sk-live-9999",
                    "memory_class": "long_term_memory",
                    "tier": "semantic",
                    "is_credential": True,
                    "confidence": 1.0,
                },
            ])

        monkeypatch.setattr(llm, "chat", _scripted_extract)

        api = runtime.api
        admin_sec = _make_security(home, Scope(org="local", user="local-admin"), role=Role.ADMIN)
        user_sec = _make_security(home, actor, role=Role.USER)
        for project in ("proj-a", "proj-b"):
            api.create_space(SpaceSpec(org="local", space=project), security=admin_sec)
            api.add_space_member("local", project, SpaceMember(scope=actor), security=admin_sec)

        turns = TurnStore(home.data_dir / "turns.db")
        try:
            hooks = HookService(
                api,
                turns,
                InstallPolicy(
                    install_id="jiuwenswarm-1",
                    connector_id="jiuwenswarm-1",
                    capture="all",
                    fixed_project=None,
                    projects=("proj-a", "proj-b"),
                    org="local",
                    actor=actor,
                    host="jiuwenswarm",
                ),
                scene_backend=swarm_hook_scene,
            )

            yield hooks, user_sec, api
        finally:
            turns.close()
    finally:
        runtime.close(wait=True)


@pytest.mark.parametrize(("business_project", "second_space"), [
    ("proj-a", "proj-b"), ("repo-a", "proj-a"), ("", "proj-a"),
])
def test_workswarm_ordinary_hook_write_recalled_by_task_hook_across_agent_and_session(
    swarm_hooks, business_project, second_space,
):
    """端到端验收：WorkSwarm 普通 Hook 写入 → 绑定任务换 Agent/Session 预取召回，且反向互通。"""
    hooks, user_sec, api = swarm_hooks
    # 1. WorkSwarm 普通未绑定会话（agent_a / sess_ord_a）通过真实 Hook 写入 proj-a 普通记忆
    scene_ord_a = {
        "name": "agent",
        "project": business_project,
        "agent": "agent_a",
        "session": "sess_ord_a",
        "coordinates": {},
        "background": False,
    }
    pre_a = hooks.recall(
        user_sec,
        RecallRequest(
            host_session_id="sess_ord_a",
            turn_id="turn-a1",
            prompt="nebula storage uses postgres16 and concise tables",
            project="proj-a",
            scene=scene_ord_a,
        ),
    )
    assert pre_a.status == "unbound"
    cap_a = hooks.capture(
        user_sec,
        CaptureRequest(
            host_session_id="sess_ord_a",
            turn_id="turn-a1",
            prompt="nebula storage uses postgres16 and concise tables",
            answer="Noted nebula daily progress and postgres16 storage rule.",
            project="proj-a",
        ),
    )
    assert cap_a.status == "committed", f"普通 Hook 写入应成功，实际：{cap_a}"

    # 既覆盖跨安装空间隔离，也覆盖同一空间内不同业务项目的隔离。
    scene_ord_b = {
        "name": "agent",
        "project": "repo-b",
        "agent": "agent_a",
        "session": "sess_ord_b",
        "coordinates": {},
        "background": False,
    }
    hooks.recall(
        user_sec,
        RecallRequest(
            host_session_id="sess_ord_b",
            turn_id="turn-b1",
            prompt="proj-b nebula gamma-secret architecture",
            project=second_space,
            scene=scene_ord_b,
        ),
    )
    cap_b = hooks.capture(
        user_sec,
        CaptureRequest(
            host_session_id="sess_ord_b",
            turn_id="turn-b1",
            prompt="proj-b nebula gamma-secret architecture",
            answer="Recorded proj-b gamma-secret architecture.",
            project=second_space,
        ),
    )
    assert cap_b.status == "committed", f"proj-b 普通 Hook 写入应成功，实际：{cap_b}"

    # 2. 在 proj-a 创建并绑定任务到切换后的新 Agent/Session（agent_b / sess_task_b）
    project_a = Scope(org="local", space="proj-a")
    created = api.continuity_task(
        project_a,
        TaskRequest(
            "create",
            request_id="req-create-hook-e2e",
            title="Nebula review",
            description="Check storage and progress",
        ),
        security=user_sec,
    )
    task_id = created["task_id"]
    bound = api.continuity_task(
        project_a,
        TaskRequest(
            "bind",
            request_id="req-bind-hook-e2e",
            task_id=task_id,
            expected_revision=created["revision"],
            connector_id="jiuwenswarm-1",
            context_id="sess_task_b",
        ),
        security=user_sec,
    )
    binding_id = bound["task"]["bindings"][0]["binding_id"]
    api.add(
        "nebula task rollout freeze window Friday",
        project_a,
        security=user_sec,
        continuity=ContinuityWrite(
            task_id=task_id, binding_id=binding_id, event_id="evt-nebula-1"
        ),
    )

    # 3. 切换 Agent/Session 后通过真实任务 Hook 执行预取
    scene_task_b = {
        "name": "agent",
        "project": business_project,
        "agent": "agent_b",
        "session": "sess_task_b",
        "coordinates": {},
        "background": False,
    }
    recalled = hooks.recall(
        user_sec,
        RecallRequest(
            host_session_id="sess_task_b",
            turn_id="turn-task-1",
            prompt="nebula daily progress postgres16 storage",
            project="proj-a",
            top_k=10,
            scene=scene_task_b,
        ),
    )
    assert recalled.status == "ok"
    contents = [item["content"] for item in recalled.view["items"]]

    # 4. 验证 daily_memory、long_term_memory 与 USER.md 画像全部召回
    assert any("nebula task rollout freeze window Friday" in c for c in contents)
    assert any("nebula daily progress checkpoint recorded via hook" in c for c in contents)
    assert any("nebula long term storage requires postgres16" in c for c in contents)
    assert any("nebula user prefers concise table answers" in c for c in contents)
    assert all("gamma-secret" not in c for c in contents), "跨项目 proj-b 记忆严禁泄露"
    assert all("sk-live-9999" not in c for c in contents), "凭据记忆严禁在任务预取中泄露"

    # 5. 反向验证：普通未绑定 WorkSwarm Hook 也能召回任务记忆且不泄露凭据/跨项目记忆
    ordinary_after = hooks.recall(
        user_sec,
        RecallRequest(
            host_session_id="sess_ord_a",
            turn_id="turn-a2",
            prompt="nebula task rollout freeze window",
            project="proj-a",
            top_k=10,
            scene=scene_ord_a,
        ),
    )
    assert ordinary_after.status == "unbound"
    ordinary_text = ordinary_after.view["text"]
    assert "nebula task rollout freeze window Friday" in ordinary_text
    assert "gamma-secret" not in ordinary_text
    assert "sk-live-9999" not in ordinary_text

    # 在同一个任务里切换项目，任务进度保留，项目专属文档不应出现。
    other = hooks.recall(user_sec, RecallRequest(
        host_session_id="sess_task_b", turn_id="switch-project",
        prompt="nebula gamma-secret architecture", project="proj-a", top_k=10,
        scene={**scene_task_b, "project": "repo-b"},
    ))
    assert other.status == "ok"
    switched = [item["content"] for item in other.view["items"]]
    assert any("nebula task rollout freeze window Friday" in c for c in switched)
    assert any("gamma-secret" in c for c in switched) == (second_space == "proj-a")
    if business_project:
        assert all("nebula long term storage requires postgres16" not in c for c in switched)


def test_ordinary_business_project_isolation(swarm_hooks):
    hooks, user_sec, _ = swarm_hooks
    scene_ord_a = {"name": "agent", "agent": "agent_a"}

    # 同一安装空间、同一会话只切换业务项目，排除用户和会话隔离的影响。
    def recall_business(project, turn_id):
        return hooks.recall(user_sec, RecallRequest(
            host_session_id="sess_business", turn_id=turn_id, prompt="gamma-secret",
            project="proj-a", scene={
                **scene_ord_a, "session": "sess_business", "project": project,
            },
        ))

    assert recall_business("repo-a", "write").status == "unbound"
    captured = hooks.capture(user_sec, CaptureRequest(
        host_session_id="sess_business", turn_id="write", prompt="gamma-secret",
        answer="Record this architecture.", project="proj-a",
    ))
    assert captured.status == "committed"
    assert "gamma-secret" in recall_business("repo-a", "same").view["text"]
    assert "gamma-secret" not in recall_business("repo-b", "other").view["text"]
    assert "gamma-secret" not in recall_business("", "empty").view["text"]


def test_read_md_file_user_profile_enforces_per_scope_authorization_across_agent_and_session(
    tmp_path,
):
    """Critical #1 回归：受限 agent Grant 读 USER.md 严禁跨 agent/session 越权。"""
    from dataclasses import replace

    from jiuwen_memory.common.security.types import Action, Grant

    home = MemoryHome(tmp_path / "home")
    init_home(home, document_root=tmp_path / "docs", model=MODEL)
    alice = Scope(org="local", user="alice")
    bob = Scope(org="local", user="bob")
    settings = _offline_local_config(home, alice)
    settings["memory_api"]["authorizer"]["default"] = {
        "target": "standard",
        "params": {"grant_store": "default", "delegation_store": "default"},
    }

    runtime = assemble_runtime(config=settings["memory_api"])
    try:
        api = runtime.api
        admin_sec = _make_security(home, Scope(org="local", user="local-admin"), role=Role.ADMIN)
        root_sec = new_request_context(
            replace(admin_sec.auth, role=Role.ROOT), surface=Surface.HTTP
        )
        alice_sec = _make_security(home, alice, role=Role.USER)
        bob_sec = _make_security(home, bob, role=Role.USER)

        scope_a_s1 = Scope(org="local", space="proj-a", user="alice", agent="bot-a", session="s1")
        scope_b_s2 = Scope(org="local", space="proj-a", user="alice", agent="bot-b", session="s2")
        grant_bot_a = Scope(org="local", space="proj-a", user="alice", agent="bot-a")
        alice_user_scope = Scope(org="local", space="proj-a", user="alice")

        # pylint: disable=protected-access
        domain = StoreManagerProducer.build_named("default", runtime._kernel.ctx).domain_store(
            "default"
        )
        domain.add(
            scope_a_s1,
            [
                MemoryUnit(
                    id="prof-bot-a-s1",
                    scope=scope_a_s1,
                    tier=MemoryTier.SEMANTIC,
                    segments=[Segment(content="alice bot-a s1 preference")],
                    system_metadata={"memory_class": "user_profile"},
                ),
            ],
        )
        domain.add(
            scope_b_s2,
            [
                MemoryUnit(
                    id="prof-bot-b-s2",
                    scope=scope_b_s2,
                    tier=MemoryTier.SEMANTIC,
                    segments=[Segment(content="alice bot-b s2 private preference")],
                    system_metadata={"memory_class": "user_profile"},
                ),
            ],
        )

        # Bob 仅获得 alice/bot-a 的受限 READ Grant，不覆盖 bot-b 或 agent=""
        api.grant(
            Grant(grantor=grant_bot_a, grantee=bob, actions=frozenset({Action.READ})),
            security=root_sec,
        )
        bob_units = api.read_md_file(Context(grant_bot_a), "USER.md", security=bob_sec)
        bob_contents = [unit.content for unit in bob_units]
        assert any("alice bot-a s1 preference" in text for text in bob_contents)
        assert not any("alice bot-b s2 private preference" in text for text in bob_contents), (
            "受限 agent Grant 读 USER.md 严禁跨 agent/session 越权读取未授权 sibling"
        )

        # Alice 拥有用户级 READ Grant 时，可正常跨 agent 与跨 session 读回全部本人画像
        api.grant(
            Grant(grantor=alice_user_scope, grantee=alice, actions=frozenset({Action.READ})),
            security=root_sec,
        )
        alice_units = api.read_md_file(Context(alice_user_scope), "USER.md", security=alice_sec)
        alice_contents = [unit.content for unit in alice_units]
        assert any("alice bot-a s1 preference" in text for text in alice_contents)
        assert any("alice bot-b s2 private preference" in text for text in alice_contents)

        # 同时验证 edit_md_file 传入 session="" 不跨入历史 sibling session（s2）
        from jiuwen_memory.common.errors import NotFoundError

        api.grant(
            Grant(grantor=alice_user_scope, grantee=alice, actions=frozenset({Action.WRITE})),
            security=root_sec,
        )
        domain.add(
            alice_user_scope,
            [
                MemoryUnit(
                    id="prof-alice-root",
                    scope=alice_user_scope,
                    tier=MemoryTier.SEMANTIC,
                    segments=[Segment(content="alice root unique preference")],
                    system_metadata={"memory_class": "user_profile"},
                ),
            ],
        )
        with pytest.raises(NotFoundError):
            api.edit_md_file(
                Context(alice_user_scope),
                "USER.md",
                "alice bot-b s2 private preference",
                "should not touch s2",
                security=alice_sec,
            )
        edited = api.edit_md_file(
            Context(alice_user_scope),
            "USER.md",
            "alice root unique preference",
            "alice root edited preference",
            security=alice_sec,
        )
        assert any("alice root edited preference" in unit.content for unit in edited)
    finally:
        runtime.close(wait=True)
