"""Installation defaults, migration, candidate selection and native action boundaries."""

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from jiuwen_memory_adapter.agent_security.hooks import Hook
from jiuwen_memory_adapter.agent_security.policy import TargetRule
from jiuwen_memory_adapter.agent_security.runtime import (
    Actor,
    ApprovalBroker,
    ApprovalChoice,
    EgressGuard,
    Operation,
    PayloadInspector,
    SecurityDenied,
)
from jiuwen_memory_adapter.agent_security.sources import SourceLedger
from jiuwen_memory_adapter.jiuwenswarm.security_control import SwarmProtectionStore
from jiuwen_memory_adapter.jiuwenswarm.security_memory_tools import (
    MEMORY_TARGET,
    ReadToolProjection,
    execute_action,
)
from jiuwen_memory_adapter.jiuwenswarm.security_policy import (
    STRATEGIES,
    SwarmEgressPolicy,
    SwarmPolicySettings,
)

pytestmark = pytest.mark.integration

ACTOR = Actor("local", "fixture", "test", "main", "turn")
PHONE = "13900139009"


def test_new_and_legacy_policy(tmp_path):
    path = tmp_path / "state.db"
    store = SwarmProtectionStore(path)
    enabled, revision, policy = store.snapshot()
    assert enabled and revision == 0
    assert policy.read_enabled and policy.original_levels == {"S2"}
    assert policy.credential_use and not policy.read_s3 and policy.tools and policy.model
    assert all(policy.mapping()[key] == "continue" for key in STRATEGIES)
    with pytest.raises(ValueError):
        store.set_policy({**policy.mapping(), "tools_s2": "unknown"}, revision)
    store.set_enabled(False, 0)
    legacy = store.snapshot()[2].mapping()
    assert not any(legacy[key] for key in ("read_enabled", "read_s2", "read_s3"))
    for key in STRATEGIES:
        del legacy[key]
    legacy.pop("responses")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE policy_settings SET value=?", (json.dumps(legacy),))
    enabled, _, migrated = SwarmProtectionStore(path).snapshot()
    assert not enabled and not migrated.original_levels
    assert all(migrated.mapping()[key] == "ask" for key in STRATEGIES)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM policy_settings")
    store = SwarmProtectionStore(path)
    store.set_enabled(True, 1)
    migrated = store.snapshot()[2]
    assert not migrated.original_levels and not migrated.credential_use
    assert migrated.model_s2 == "ask"


def _guard(settings):
    policy = SwarmEgressPolicy(
        [TargetRule(MEMORY_TARGET)], settings, lambda who: who == ACTOR,
    )
    return EgressGuard(
        PayloadInspector(settings.inspector(), frozenset({"body"})), policy, ApprovalBroker(),
        authorize=lambda op: settings.permits_use(op.hook, op.source_level),
    )


def _operation(hook, level, text=PHONE):
    return Operation.create(
        operation_id="op", actor=ACTOR, hook=hook, target=MEMORY_TARGET, action="write",
        payload={"body": text}, source_level=level, source_version="v1",
    )


@pytest.mark.parametrize("key", STRATEGIES)
@pytest.mark.parametrize("mode", ["ask", "continue", "redact", "abort"])
def test_matrix_uses_highest_level_and_current_authority(key, mode):
    outlet, level = key.split("_")
    hook = {
        "model": Hook.BEFORE_LLM_CALL, "tools": Hook.BEFORE_TOOL_CALL,
        "agents": Hook.BEFORE_AGENT_MESSAGE, "responses": Hook.BEFORE_AGENT_RESPONSE,
    }[outlet]
    settings = replace(SwarmPolicySettings.defaults(), **{key: mode})
    operation = _operation(hook, level.upper())
    guard = _guard(settings)
    if mode == "abort":
        with pytest.raises(SecurityDenied):
            guard.plan(operation)
    else:
        pending, selected = guard.plan(operation)
        assert (pending is not None) is (mode == "ask")
        if pending:
            assert PHONE not in str(pending.public())
            assert set(pending.choices) == set(ApprovalChoice)
        else:
            assert (PHONE in selected) is (mode == "continue")
    with pytest.raises(SecurityDenied):
        _guard(replace(settings, **{outlet: False})).plan(operation)


@pytest.mark.parametrize("hook", [
    Hook.BEFORE_LLM_CALL, Hook.BEFORE_TOOL_CALL,
    Hook.BEFORE_AGENT_RESPONSE, Hook.BEFORE_AGENT_MESSAGE,
])
def test_default_continue_sends_only_an_authorized_candidate(hook):
    guard = _guard(SwarmPolicySettings.defaults())
    password = _operation(hook, "S3", "密码：SyntheticOnly_42")
    pending, selected = guard.plan(password)
    assert pending is None
    assert json.loads(selected) == {"body": "密码：[PRIVATE]"}

    phone = _operation(hook, "S2")
    assert guard.plan(phone) == (None, phone.payload_json)


def test_automatic_decision_is_not_a_read_grant():
    settings = SwarmPolicySettings.defaults()
    op = _operation(Hook.BEFORE_TOOL_CALL, "S3", "密码：SyntheticOnly_42")
    guard = _guard(settings)
    # A second scan that still detects protected text must fail closed.
    unsafe = guard.inspector.inspect(op.payload)
    guard.inspector.inspect = Mock(return_value=unsafe)
    with pytest.raises(SecurityDenied):
        guard.plan(op)
    with pytest.raises(SecurityDenied):
        _guard(replace(settings, tools=False)).plan(op)
    selector = replace(op, payload_json=json.dumps({"selector": PHONE}))
    with pytest.raises(SecurityDenied):
        _guard(settings).plan(replace(op, payload_json=json.dumps({"selector": op.payload})))
    with pytest.raises(SecurityDenied):
        _guard(replace(settings, tools_s3="redact")).plan(selector)
    with pytest.raises(SecurityDenied):
        _guard(replace(settings, tools_s3="abort")).plan(op)
    pending, _ = _guard(settings).plan(_operation(Hook.BEFORE_AGENT_MESSAGE, "S2"))
    assert pending is None


@pytest.mark.parametrize("name, arguments", [
    ("agent_memory_conclude", {"conclusion": PHONE}),
    ("agent_memory_edit_md_file", {"md_filename": "USER.md", "old_text": "a", "new_text": PHONE}),
    ("agent_memory_coding_memory_write", {"content": PHONE}),
    ("agent_memory_coding_memory_edit", {
        "md_filename": "MEMORY.md", "old_text": "a", "new_text": PHONE,
    }),
    ("agent_memory_video_submit", {"uri": "file:///demo.mp4"}),
    ("agent_memory_video_submit", {"uri": "file:///fixture.mp4"}),
    ("team_memory_write", {"content": PHONE}),
    ("team_memory_edit", {
        "name": "MEMORY.md", "target": "team", "old_text": "a", "new_text": PHONE,
    }),
])
def test_native_action_checks_schema_and_masks_only_mutable_text(name, arguments):
    from jiuwen_memory_adapter.jiuwenswarm.coding_memory import CodingMemoryScene
    from jiuwen_memory_adapter.jiuwenswarm.team_memory import TeamMemoryScene
    from jiuwen_memory_adapter.jiuwenswarm.work_memory import WorkMemoryScene

    context = SimpleNamespace(
        video_enabled=lambda: True, continuity_enabled=False,
        collective={"team": "fixture"}, scope=SimpleNamespace(agent="main_agent"),
    )
    schemas = [
        schema for scene in (CodingMemoryScene("demo"), WorkMemoryScene(), TeamMemoryScene("demo"))
        for schema in scene.get_tool_schemas(context)
    ]
    provider = SimpleNamespace(
        get_tool_schemas=lambda: schemas,
        handle_tool_call=AsyncMock(return_value=json.dumps({
            "success": True, "count": 1, "units": [{"content": PHONE}], "error": PHONE,
        })),
    )
    settings = replace(SwarmPolicySettings.defaults(), tools_s2="redact")
    sources = SourceLedger()
    sources.begin(ACTOR, fresh=True)
    plugin = SimpleNamespace(sources=sources, execution=SimpleNamespace(guard=_guard(settings)))
    run = SimpleNamespace(actor=ACTOR)

    def execute(args):
        return asyncio.run(execute_action(
            plugin, run, name, args, lambda: (provider, "demo", "owner"),
        ))

    with pytest.raises(SecurityDenied):
        execute({**arguments, "user_id": "other"})
    assert PHONE not in execute(arguments)
    sent = provider.handle_tool_call.await_args.args[1]
    assert PHONE not in str(sent)
    for key in ("md_filename", "old_text", "target", "name", "uri", "job_id"):
        if key in arguments:
            assert sent[key] == arguments[key]
    provider.handle_tool_call.assert_awaited_once()


@pytest.mark.parametrize("name, field, args", [
    ("team_memory_search", "hits", {"query": "联系", "target": "team"}),
    ("team_memory_read", "units", {"name": "MEMORY.md", "target": "team"}),
])
def test_collective_results_require_matching_source_and_scope(sdk_source, name, field, args):
    from jiuwen_memory_adapter.jiuwenswarm.security_memory_tools import team_views
    from jiuwen_memory_adapter.jiuwenswarm.team_memory import TeamMemoryScene

    from ..agent_security.fixtures import sdk_security

    runtime, sources, reader, _, actor, scope, _ = sdk_source
    with pytest.raises(SecurityDenied):
        reader.confirm_scope(actor, scope)
    ref, = sources.snapshot(actor).references
    unit = runtime.api.get(ref.unit_id, scope, security=sdk_security(scope))
    item = {"item_id": ref.unit_id, "content": unit.content}
    context = SimpleNamespace(collective={"team": "fixture"}, scope=scope)
    provider = SimpleNamespace(
        get_tool_schemas=lambda: TeamMemoryScene.get_tool_schemas(context),
        handle_tool_call=AsyncMock(),
    )

    def read(target, owner="member"):
        provider.handle_tool_call.return_value = json.dumps({"success": True, field: [item]})
        owners = iter(("member", owner))
        return asyncio.run(team_views(
            reader, actor, name, {**args, "target": target},
            lambda: (provider, "", next(owners)),
        ))

    result, = read("team")
    assert result.content == sdk_source[-1].content
    with pytest.raises(SecurityDenied):
        read("group")
    with pytest.raises(SecurityDenied):
        read("team", "other")
    item["content"] = "different document"
    with pytest.raises(SecurityDenied):
        read("team")


def test_tool_original_only_matches_one_turn_and_one_actor():
    name, call_id = "agent_memory_search", "tool-1"
    allowed = Mock(return_value=True)
    projection = ReadToolProjection(allowed)
    views = [SimpleNamespace(content=PHONE)]
    public = projection.record(ACTOR, call_id, name, views, lambda _: "[PRIVATE]")
    assert PHONE not in public

    def project(actor=ACTOR, tool=name, content=public):
        messages = [
            {"role": "assistant", "tool_calls": [{"id": call_id, "function": {"name": tool}}]},
            {"role": "tool", "tool_call_id": call_id, "content": content},
        ]
        projection.apply(actor, messages)
        return messages[-1]["content"]

    assert json.loads(project())["results"] == [{"content": PHONE}]
    assert project(actor=replace(ACTOR, session_id="other")) == public
    assert project(tool="spoof") == public
    assert project(content="changed") == "changed"
    with pytest.raises(SecurityDenied):
        projection.record(ACTOR, call_id, name, views, lambda _: "[PRIVATE]")
    allowed.return_value = False
    with pytest.raises(SecurityDenied):
        project()
    projection.clear()
    assert project() == public


def test_team_rail_checks_tenant_member_and_exact_reader_scope(sdk_source, monkeypatch):
    pytest.importorskip("openjiuwen.harness.factory")
    from openjiuwen.harness.rails.memory.jiuwen_team_memory_rail import JiuwenTeamMemoryRail

    from jiuwen_memory_adapter.jiuwenswarm.security_binding import _NativeProvider

    _, _, reader, _, actor, scope, _ = sdk_source
    bound = replace(scope, agent="main_agent")
    context = SimpleNamespace(team="support", member="operator", collective={"team": "support"})
    provider = SimpleNamespace(bound_scope=lambda: bound, _scene_context=lambda: context)
    rail = JiuwenTeamMemoryRail(provider)
    proxy = _NativeProvider(rail, coding=True)
    try:
        with pytest.raises(SecurityDenied):
            proxy.resolve("team_memory_read", "", reader, actor)
        monkeypatch.setattr(reader, "_scope_for", lambda _: bound)
        assert proxy.resolve("team_memory_read", "", reader, actor)[0] is provider
        for other in (replace(actor, tenant_id="other"), replace(actor, user_id="other")):
            with pytest.raises(SecurityDenied):
                proxy.resolve("team_memory_read", "", reader, other)
        context.member = ""
        with pytest.raises(SecurityDenied):
            proxy.resolve("team_memory_read", "", reader, actor)
    finally:
        proxy.restore()


@pytest.mark.parametrize("change", ["target", "provider", "principal", "authorization"])
def test_changed_native_destination_cannot_consume_approval(change):
    from jiuwen_memory_adapter.jiuwenswarm.memory_tools import CONCLUDE_SCHEMA

    sources = SourceLedger()
    sources.begin(ACTOR, fresh=True)
    guard = _guard(replace(SwarmPolicySettings.defaults(), tools_s2="ask"))
    provider = SimpleNamespace(
        get_tool_schemas=lambda: [CONCLUDE_SCHEMA], handle_tool_call=AsyncMock(),
    )
    route = [provider, "project", "member"]

    def approve(public, *, actor):
        assert PHONE not in str(public)
        if change == "authorization":
            guard.authorize = Mock(return_value=False)
        else:
            route[{"target": 1, "provider": 0, "principal": 2}[change]] = "other"
        guard.broker.submit(
            public["approval_id"], public["version"], ApprovalChoice.CONTINUE_ORIGINAL,
            reviewer=actor,
        )

    plugin = SimpleNamespace(
        sources=sources, inbox=SimpleNamespace(present=approve),
        execution=SimpleNamespace(guard=guard),
    )
    with pytest.raises(SecurityDenied):
        asyncio.run(execute_action(
            plugin, SimpleNamespace(actor=ACTOR), "agent_memory_conclude",
            {"conclusion": PHONE}, lambda: tuple(route),
        ))
    provider.handle_tool_call.assert_not_called()
