"""Historical session dispatch through the Portal grant, preview and commit paths."""

import json
import os
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jiuwen_memory.api import Scope, ValidationError
from jiuwen_memory.construction.experience import verified_tool_results
from jiuwen_memory_entry.local.sync.readers.sessions import session_items
from jiuwen_memory_entry.local.trajectory import (
    experience_write,
    paired_steps,
    trajectory_id,
)
from tests.support.whitebox import private

pytestmark = pytest.mark.unit


# Recorded from running the same repository test through Hermes and Codex.
# The assertions stop at the candidate list, without a scripted model verdict.
_CHECK = (
    "python -m pytest -q -p no:cacheprovider tests/unit/api/test_access_api_boundary.py"
    " -k public_api_does_not_export_kernel_or_impl"
)
_CODEX_CALL = (
    'text(await tools.exec_command({cmd:"' + _CHECK
    + '",yield_time_ms:30000,max_output_tokens:350}))'
)
_CODEX_RESULT = {
    "chunk_id": "", "exit_code": 0, "wall_time_seconds": 2.7944846,
    "output": ".                                                                        [100%]\r\n",
}


def _tool_turn(tool, arguments, result):
    return [
        {"type": "message", "role": "user", "content": "fix"},
        {"type": "custom_tool_call", "name": tool, "call_id": "1", "input": arguments},
        {"type": "custom_tool_call_output", "call_id": "1", "output": result},
        {"type": "task_complete", "last_agent_message": "done"},
    ]


def _check_history_and_hook(host, events):
    item, = session_items(events, host, "log", "", {"trajectory"})
    payload = {"prompt": "fix", "answer": "done", "steps": paired_steps(events, host=host)}
    assert experience_write(host, payload, from_hook=True)["content"] == item.text
    return item, payload


@pytest.mark.parametrize(("host", "tool", "arguments", "result"), [
    ("hermes", "terminal", json.dumps({"command": _CHECK}), '{"exit_code":0,"error":null}'),
    ("codex", "exec", _CODEX_CALL, [{"type": "input_text", "text": json.dumps(_CODEX_RESULT)}]),
    ("codex", "exec_command", json.dumps({"cmd": _CHECK}), json.dumps(_CODEX_RESULT)),
])
def test_same_verified_command_across_history_hook_and_mcp(host, tool, arguments, result):
    events = _tool_turn(tool, arguments, result)
    item, payload = _check_history_and_hook(host, events)
    assert set(payload["steps"][0]) == {"tool", "input", "result", "error"}
    assert not payload["steps"][0]["error"]
    raw = json.dumps(result) if isinstance(result, list) else result
    payload["steps"] = [{"tool": tool, "input": arguments, "result": raw}]
    for content in (item.text, experience_write(host, payload)["content"]):
        messages = json.loads(content)["messages"]
        assert messages[1]["tool_calls"][0]["function"]["name"] == tool
        assert verified_tool_results(messages, framework=host) == {2: _CHECK}
        assert not verified_tool_results(messages, framework="workbuddy")
        assert not verified_tool_results(messages)
    events.insert(2, events[1])
    item, = session_items(events, host, "log", "", {"trajectory"})
    assert not verified_tool_results(json.loads(item.text)["messages"], framework=host)


@pytest.mark.parametrize("host", ["dsh", "codex", "hermes", "workbuddy"])
def test_full_step_survives_history_and_hook_transport_within_budget(host):
    command = "begin" + "x" * 5000 + "utf-8-sig"
    output = "test start\n" + "ok " * 4000 + "8 passed"
    item, payload = _check_history_and_hook(host, _tool_turn("run", command, output))
    messages = json.loads(item.text)["messages"]
    assert messages[1]["tool_calls"][0]["function"]["arguments"] == command
    assert messages[2]["content"] == output
    with pytest.raises(ValidationError, match="invalid tool step"):
        experience_write(host, payload)


def test_large_verified_result_keeps_exit_metadata_and_both_ends():
    output = "begin" + "行" * 160000 + "8 passed"
    result = {"exit_code": 0, "output": output}
    data = _tool_turn("terminal", json.dumps({"command": _CHECK}), result)
    item, payload = _check_history_and_hook("hermes", data)
    assert len(json.dumps(payload["steps"]).encode()) <= 640 * 1024
    messages = json.loads(item.text)["messages"]
    assert "begin" in messages[2]["content"] and "8 passed" in messages[2]["content"]
    assert verified_tool_results(messages, framework="hermes") == {2: _CHECK}


def test_only_a_matching_completed_foreground_check_can_be_cited():
    def verified(host, tool, arguments, result):
        events = _tool_turn(tool, arguments, result)
        item, = session_items(events, host, "log", "", {"trajectory"})
        message = json.loads(item.text)["messages"][2]
        return message.get("command_result")

    args = json.dumps({"command": _CHECK})
    for result in (
        {"exit_code": 124, "error": None}, {"exit_code": None}, {"exit_code": False},
        {"exit_code": 0, "status": "running"}, {"exit_code": 0, "background": True},
        {"exit_code": 0, "command": "pytest"}, {"exit_code": 0, "isError": True},
    ):
        assert not verified("hermes", "terminal", args, result), "unsafe evidence"
    ok = {"exit_code": 0, "error": None}
    for command in ("echo pytest", "pytest && echo done", "pytest | cat", "pytest\nls"):
        assert not verified("hermes", "terminal", json.dumps({"command": command}), ok)
    assert not verified("hermes", "terminal", json.dumps({
        "command": _CHECK, "background": True,
    }), ok)
    assert not verified("dsh", "bash", args, json.dumps(ok)), "stdout is not metadata"
    assert not verified("codex", "exec", _CODEX_CALL, [_CODEX_RESULT] * 2)
    assert not verified("codex", "exec", _CODEX_CALL * 2, _CODEX_RESULT)
    assert not verified("codex", "wait", args, _CODEX_RESULT)
    assert not verified("hermes", "read_file", args, ok)


@pytest.mark.parametrize(("host", "tool", "result", "failed"), [
    ("hermes", "terminal", '{"exit_code": 127, "error": null}\n\n[Tool loop warning: …]', True),
    ("codex", "exec", [{"type": "input_text", "text":
                       '{"chunk_id":"","wall_time_seconds":0.3413599,"exit_code":1}'}], True),
    ("codex", "exec", {"is_error": True, "output": "aborted"}, True),
    ("codex", "wait", {"status": "failed", "exit_code": 1}, True),
    ("codex", "exec", {"command": _CHECK, "exit_code": 1}, True),
    ("codex", "exec", {"output": "exit_code: 1"}, False),
    ("codex", "wait", [{"type": "input_text", "text":
                       '{"chunk_id":"","wall_time_seconds":10.0151895}'}], False),
    ("workbuddy", "Bash", {"type": "text", "text":
                          "Command:\nStdout:\nStderr:\nExit Code: 127\nSignal: (none)"}, True),
    ("workbuddy", "Bash", {"type": "text", "text":
                          "Command:\nStdout:\nStderr:\nExit Code: 0\nSignal: (none)"}, False),
])
def test_recorded_tool_result_flags(host, tool, result, failed):
    step, = paired_steps(_tool_turn(tool, "{}", result), host=host)
    assert step["error"] is failed, "按宿主返回的执行状态判断报错"


@pytest.mark.parametrize("actor", [Scope(org="local", user="owner"),
                                   Scope(org="local", agent="hermes")])
def test_shared_history_receipt_uses_same_author_as_trajectory(actor, tmp_path):
    from jiuwen_memory_entry.local.sync.engine import SyncEngine
    from jiuwen_memory_entry.local.sync.ledger import SourceRow, SyncLedger

    security = SimpleNamespace(auth=SimpleNamespace(actor=actor))
    shared = Scope(org="local", space="default")
    scoped = Scope(org="local", space="default", user=actor.user, agent=actor.agent)
    api = Mock()
    api.supports_operation_receipt.return_value = True
    api.operation_receipt.return_value = SimpleNamespace(
        outputs=[{"unit_id": "lesson", "created": True}],
    )
    source = SourceRow("host", "root", "trajectory|a", "default", "hash",
                       op_id="op", state="unconfirmed")
    with closing(SyncLedger(tmp_path / "sync.db")) as ledger:
        engine = SyncEngine(api, ledger, write_scope=shared)
        assert engine.target_scope("local", "default") == shared
        result = engine.recover_source(source, security)
    api.operation_receipt.assert_called_once_with("op", scoped, security=security)
    assert result.refs == ("lesson",), "recover committed output without replay"


def session_events(host, key="A"):
    records = [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "fix"}]},
        {"type": "reasoning", "content": "discard this"},
        {"type": "function_call", "call_id": key, "name": "test", "arguments": "check"},
        {"type": "function_call_output", "call_id": key, "output": "verified"},
        {"type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "fixed"}]},
    ]
    if host == "codex":
        return [{"type": "response_item", "payload": item} for item in records] + [
            {"type": "event_msg", "payload": {"type": "task_complete"}},
        ]
    for item in records:
        if "call_id" in item:
            item["callId"] = item.pop("call_id")
            if "output" in item:
                item["type"] = "function_call_result"
    return records


@pytest.mark.parametrize("types", [{"session_turn"}, {"session_turn", "trajectory"}])
def test_workbuddy_intermediate_answer_does_not_complete_a_turn(types):
    events = session_events("workbuddy")
    events.insert(2, events.pop())
    assert not list(session_items(events, "workbuddy", "log", "", types))


@pytest.mark.parametrize("host", ["workbuddy", "codex"])
def test_session_trajectory_requires_a_matched_result_and_completion(host):
    data = session_events(host)

    def read():
        return list(session_items(map(json.dumps, data), host, "session", "root", {"trajectory"}))

    item, = read()
    assert item.tool_call_count == 1
    assert "discard this" not in item.text
    assert json.loads(item.text)["messages"][2]["content"] == "verified"
    last = data.pop()
    assert not read()
    data.append(last)
    data.pop(3)
    assert not read()


@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("transport", ["history", "mcp"])
def test_local_experience_writes_and_filters_by_host(
    tmp_path, monkeypatch, managed, request, transport,
):
    import yaml

    from jiuwen_memory.api import Role, SpaceSpec, assemble
    from jiuwen_memory.common.security import internal_context
    from jiuwen_memory.common.type_def import MemoryTier, MemoryUnit, Segment
    from jiuwen_memory.construction import EvolveMode
    from jiuwen_memory_adapter.continuity.mcp import _apply_local_scope
    from jiuwen_memory_adapter.jiuwenswarm.pipeline_profiles import (
        configure_document_pipelines,
        configure_local_experience,
    )
    from jiuwen_memory_entry.core.profiles import load_config
    from jiuwen_memory_entry.local.home import MemoryHome, init_home
    from jiuwen_memory_entry.local.sync.engine import _add_sync
    from jiuwen_memory_entry.portal.requests import _read_experience, invoke_agent_mcp
    from tests.integration.jiuwen_memory_entry.local.test_sync_endpoints import MODEL, _local_only
    from tests.support.scoped_authenticator import ScopedAuthenticator

    def auth(principal, role=Role.USER):
        return internal_context(ScopedAuthenticator(principal, role=role))

    if managed:
        from jiuwen_memory.api import (
            PermissionDeniedError,
            build_configured_security_runtime,
            document_llm_instances,
            register_trusted_principal,
        )
        from jiuwen_memory_entry.http_server.__main__ import HttpServer
        from tests.integration.portal.test_document_portal import document_config

        monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(tmp_path / "swarm"))
        actor = Scope(org="local", user="developer")
        security = auth(actor)
        baseline = document_config(tmp_path / "managed")
        config = load_config([{
            "memory_api": baseline,
            "http": {"agent_write_target": {"space": "", "agent": "main_agent", "session": ""}},
        }])
        runtime = build_configured_security_runtime({
            "security": {"default": {"target": "standard", "params": {"authenticator": {
                "target": "trusted", "params": {
                    "gateway_key": "test-only-gateway-key", "key_store": {"target": "memory"},
                },
            }}}},
        })
        register_trusted_principal(runtime.authenticator, actor)
        server = HttpServer.build_personal(
            config, llm_instances=document_llm_instances(baseline),
            authorize=lambda *_: True, security_runtime=runtime,
            agent_owner=actor,
        )
        request.addfinalizer(server.close)
        api = server.api
        destination = server.agent_portal_write_scope(actor)
        scope = Scope(org="local", space=server.portal_experience_default(security, destination))
        admin = security
    else:
        home = MemoryHome(tmp_path / "home")
        init_home(home, document_root=tmp_path / "docs", model=MODEL)
        _local_only(home.service_config)
        settings = yaml.safe_load(home.service_config.read_text(encoding="utf8"))
        memory = configure_document_pipelines(settings["memory_api"])
        configure_local_experience(memory, home.data_dir)
        settings["memory_api"] = memory
        api = assemble(config=load_config([settings]).settings["memory_api"])
        actor = Scope(org="local", agent="codex-agent")
        scope = Scope(org="local", space="default")
        admin = auth(Scope(org="local", user="ops"), Role.ROOT)
        security = auth(actor)
        api.create_space(SpaceSpec(org="local", space="default", owner=actor), security=admin)
        destination = Scope(org="local", agent=actor.agent, space="default")
    modes = private(private(api, "_engine"), "_mode_evolvers")
    binding = modes[EvolveMode.EXPERIENCE_CONSOLIDATE]

    def extract(units, context):
        assert units[0].system_metadata["tool_call_count"] == "1"
        return [MemoryUnit(
            id="lesson", scope=scope, tier=MemoryTier.PROCEDURAL,
            segments=[Segment(content="verify test results")],
            system_metadata={"memory_type": "experience", "source_app": "codex",
                             "category": "other", "sync_created_by": "op-1"},
        )]

    def appraise(scope, digest, record, request):
        assert record.messages[2]["role"] == "tool"
        assert record.messages[2]["content"] == "verified"
        assert record.tool_call_count == 1
        assert record.retrieved == (refs if transport == "mcp" else None), "使用记录到达归因步骤"

    refs = [{"id": "previous-lesson", "ref": "0.n"}]
    monkeypatch.setattr(private(binding.evolver, "_appraiser"), "_appraise_steps", appraise)
    monkeypatch.setattr(private(binding.evolver, "_extractor"), "extract", extract)
    payload = {"prompt": "test", "answer": "done", "retrieved": refs,
               "steps": [{"tool": "run", "result": "verified"}]}
    if transport == "history":
        lines = map(json.dumps, session_events("codex"))
        item, = session_items(lines, "codex", "file", "", {"trajectory"})
        units = _add_sync(api, item.text, destination if managed else scope,
                          security=security, item=item, digest="a" * 64,
                          source_key=item.source_key, host="codex", op_id="op-1")
        assert [unit.id for unit in units] == ["lesson"]
    elif managed:
        response = invoke_agent_mcp(
            api, "submit_experience", payload, security,
            source_app="codex", write_scope=destination,
        )
        assert response == {"created": 1}
    else:
        write = _apply_local_scope(
            "agent_memory_submit_experience", payload,
            {"org": "local", "space": "default", "agent": actor.agent}, local_source="codex",
        )
        write["scope"] = Scope(**write["scope"])
        assert [unit.id for unit in api.add(security=security, **write)] == ["lesson"]
    if managed:
        result = invoke_agent_mcp(
            api, "search", {"query": "verify test results", "memory_type": "experience"},
            security, source_app="dsh", write_scope=destination, experience_space=scope.space,
        )
        assert any(it["unit_id"] == "lesson" for it in result["items"]), result
    else:
        from jiuwen_memory.control.types import SpaceContentRole, SpaceGovernanceRole, SpaceMember
        from jiuwen_memory_entry.local.hooks import HookService, InstallPolicy, RecallRequest

        reader = Scope(org="local", agent="dsh-agent")
        api.add_space_member(
            "local", "default",
            SpaceMember(scope=reader, content_role=SpaceContentRole.CONTRIBUTOR,
                        governance_role=SpaceGovernanceRole.NONE),
            security=admin,
        )
        reader_security = auth(reader)
        policy = InstallPolicy("dsh", "dsh", "off", "default", ("default",), "local", reader, "dsh")
        hook = HookService(api, None, policy, experience_enabled=True)
        query = RecallRequest("session", "turn", "verify test results")
        assert not private(hook, "_project_experiences")(reader_security, "unrelated", query)
        view = private(hook, "_recall_ordinary")(reader_security, query, "default", []).view
        assert any(it["unit_id"] == "lesson" for it in view["items"]), view

        from jiuwen_memory_entry.core.api_contract import parse_request

        arguments = _apply_local_scope(
            "agent_memory_experience", {"query": "verify test results"},
            {"org": "local", "space": "default"},
        )
        result = api.search(**parse_request("search", arguments), security=reader_security)
        assert any(it.unit_id == "lesson" for it in result.items)
    for host, expected in (("codex", 1), ("workbuddy", 0)):
        page = _read_experience(api, "experience_list", {"source": host}, admin, scope.space)
        assert page["count"] == expected
    if managed:
        stranger = auth(Scope(org="local", user="unrelated"))
        with pytest.raises(PermissionDeniedError):
            _read_experience(api, "experience_list", {}, stranger, scope.space)


def test_experience_recall_limits_for_hook_and_mcp():
    from jiuwen_memory.api import RetrievalResult
    from jiuwen_memory_adapter.continuity.mcp import _apply_local_scope
    from jiuwen_memory_entry.local.hooks import HookService, InstallPolicy, RecallRequest
    from jiuwen_memory_entry.portal.requests import invoke_agent_mcp

    actor = Scope(org="local", agent="dsh-agent")
    security = SimpleNamespace(auth=SimpleNamespace(actor=actor, delegation_id=""))
    policy = InstallPolicy("dsh", "dsh", "off", "default", ("default",), "local", actor, "dsh")
    api = Mock()
    api.search.return_value = RetrievalResult()
    hook = HookService(api, None, policy, experience_enabled=True)
    for requested in (None, 2, 10):
        query = RecallRequest("session", "turn", "verify", top_k=requested)
        private(hook, "_project_experiences")(security, "default", query)
    limits = [call.kwargs["top_k"] for call in api.search.call_args_list]
    assert limits == [5, 2, 5], "Hook 默认最多请求 5 条经验，同时遵守更小的请求上限"

    arguments = _apply_local_scope(
        "agent_memory_experience", {"query": "verify"}, {"org": "local", "space": "default"},
    )
    assert arguments["top_k"] == 5, "Local MCP 应最多请求 5 条经验"
    api.search.reset_mock()
    invoke_agent_mcp(
        api, "search", {"query": "verify", "memory_type": "experience"},
        security, source_app="dsh", experience_space="default",
    )
    assert api.search.call_args.kwargs["top_k"] == 5, "HTTP MCP 应最多请求 5 条经验"


def test_mcp_submission_uses_bound_identity_and_references():
    from jiuwen_memory_adapter.continuity.mcp import (
        _apply_local_scope,
        _ExperienceReferences,
        schemas_for,
    )
    from jiuwen_memory_entry.portal.requests import invoke_agent_mcp

    name = "agent_memory_submit_experience"
    bound = {"org": "org", "space": "project", "agent": "dsh-1"}
    for mode in ("local", "portal_http"):
        schemas = {s["name"]: s["parameters"] for s in schemas_for(mode, local_scope=bound)}
        assert "agent_memory_experience" in schemas
        assert "retrieved" in schemas[name]["properties"]
        assert "retrieved" not in schemas[name]["required"]

    refs = [{"id": "lesson", "ref": "0.e"}, {"id": "tip", "ref": "0.n"}]
    bridge = _ExperienceReferences()
    bridge.record({"items": [
        {"unit_id": r["id"], "system_metadata": {"usage_ref": r["ref"]}} for r in refs
    ]})
    bridge.check(refs)
    with pytest.raises(ValueError, match="this MCP connection"):
        _ExperienceReferences().check(refs)
    with pytest.raises(ValueError, match="this MCP connection"):
        bridge.check([{"id": "lesson", "ref": "0.n"}])

    payload = {"prompt": "verify", "answer": "done", "steps": [{"tool": "test", "result": "ok"}]}
    submission = {**payload, "retrieved": [*refs, refs[0]]}
    local = _apply_local_scope(name, submission, bound, local_source="dsh")
    assert local["scope"] == bound
    api = Mock()
    api.add.return_value = [object()]
    actor = Scope(org="org", user="u", space="project")
    security = SimpleNamespace(auth=SimpleNamespace(actor=actor))

    def submit(data):
        return invoke_agent_mcp(api, "submit_experience", data, security, source_app="dsh")

    assert submit(submission) == {"created": 1}
    write = api.add.call_args.kwargs
    assert write["scope"] == actor and write["system_metadata"]["source_app"] == "dsh"
    assert write["content"] == local["content"]
    trace = json.loads(write["content"])
    assert trace.pop("retrieved") == refs, "同一引用只归因一次"
    original = experience_write("dsh", payload)
    assert trace == json.loads(original["content"])
    assert write["system_metadata"] == original["system_metadata"]
    assert trajectory_id(local["content"]) == original["system_metadata"]["trajectory_id"]
    for extra in ({"scope": {}}, {"source_app": "other"}, {"steps": []}, {"steps": [{}]}):
        with pytest.raises(ValidationError):
            submit(payload | extra)
    for invalid in (None, "lesson", [{}], [{**refs[0], "verdict": "helpful"}],
                    [{"id": "x\n[y]", "ref": "0.e"}], [{"id": "lesson", "ref": "helpful"}],
                    [refs[0]] * 65):
        with pytest.raises(ValidationError):
            submit(payload | {"retrieved": invalid})
    api.add.assert_called_once()


@pytest.mark.parametrize("host", ["dsh", "codex", "workbuddy"])
def test_history_keeps_dialogue_text_and_keys_with_or_without_tools(tmp_path, host):
    import zstandard

    from jiuwen_memory_entry.local.sync.access import SourceAccess
    from jiuwen_memory_entry.local.sync.grant import new_grant
    from jiuwen_memory_entry.local.sync.readers import READERS

    if host == "dsh":
        path = tmp_path / "sessions/p/session-x/session.v4.jsonl.zstd"
        rows = [
            {"type": "user/message", "source": "user", "text": "fix"},
            {"type": "tool/call", "callId": "a", "name": "test"},
            {"type": "tool/result", "message": {"toolCallId": "a", "content": "verified"}},
            {"type": "assistant/message", "text": "fixed"},
            {"type": "turn/end"},
        ]
        raw = zstandard.ZstdCompressor().compress("\n".join(map(json.dumps, rows)).encode())
        expected_key = "session_turn|sessions/p/session-x/session.v4.jsonl.zstd|turn:0"
    else:
        if host == "codex":
            path = tmp_path / "sessions/p/rollout-x.jsonl"
            expected_key = "session_turn|rollout-x.jsonl|turn:0"
        else:
            path = tmp_path / "projects/p/log.jsonl"
            expected_key = "session_turn|projects/p/log.jsonl|turn:1"
        raw = "\n".join(map(json.dumps, session_events(host))).encode()
    path.parent.mkdir(parents=True)
    path.write_bytes(raw)

    def scan(types, limit=None):
        grant = new_grant([str(tmp_path)], types=types, target_space="space")
        return READERS[host]().scan(
            SourceAccess(grant), types=grant.types, since=None, limit=limit,
        ).items

    ordinary, = scan({"session_turn"})
    assert str(ordinary.item_id) == expected_key
    assert ordinary.text == "user: fix\nassistant: fixed"
    both = {"session_turn", "trajectory"}
    dialogue, evidence = scan(both)
    assert dialogue == ordinary
    assert evidence.kind == "trajectory" and evidence.tool_call_count == 1
    assert scan(both, limit=1) == [ordinary], "工具轨迹不能抢占普通问答的导入名额"


def test_dsh_v4_trajectory_uses_only_matching_completed_calls():
    from jiuwen_memory_entry.local.sync.readers.dsh import _session_events

    data = [
        ("user/message", {"source": {"kind": "user"}, "content": "run"}),
        ("tool/call", {"callId": "a", "name": "test", "arguments": {}}),
        ("tool/result", {"message": {"toolCallId": "a", "content": "verified"}}),
        ("assistant/message", {"message": {"content": "done"}}),
        ("turn/end", {"reason": {"kind": "completed"}}),
    ]

    def read():
        raw = "\n".join(json.dumps({"type": k, "data": v}) for k, v in data).encode()
        events = _session_events(raw, tools=True)
        return list(session_items(events, "dsh", "v4", "", {"trajectory"}))

    item, = read()
    assert not json.loads(item.text)["messages"][2]["is_error"]
    data[2][1]["message"].pop("content")
    data[2][1]["result"] = {"output": "verified", "exitCode": 0}
    item, = read()
    assert "verified" in json.loads(item.text)["messages"][2]["content"]
    data[0][1]["source"] = "USER"
    data[2][1]["message"]["isError"] = True
    item, = read()
    assert json.loads(item.text)["messages"][2]["is_error"]
    data[2][1]["message"]["toolCallId"] = "other"
    assert not read()
    data[1][1].update(name="bash", arguments={"command": "pytest", "cwd": "."})
    for output in ("8 passed", ""):
        data[2] = ("tool/result", {"callId": "a", "exitCode": 0, "message": {"output": output}})
        item, = read()
        step = {"tool": "bash", "input": '{"cwd":".","command":"pytest"}',
                "result": json.dumps({"kind": "foreground", "exitCode": 0, "output": output})}
        live = experience_write("dsh", {"prompt": "run", "answer": "done", "steps": [step]},
                                from_hook=True)
        assert trajectory_id(item.text) == live["system_metadata"]["trajectory_id"]
        assert json.loads(item.text)["messages"][2]["command_result"]["exit_code"] == 0


def test_hermes_tools_are_optional_and_session_scoped():
    import sqlite3

    from jiuwen_memory_entry.local.sync.readers.hermes import _trajectories

    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE messages(session_id,role,content,timestamp)")
        assert not list(_trajectories(db, "root", None))
        db.execute("ALTER TABLE messages ADD COLUMN tool_calls")
        db.execute("ALTER TABLE messages ADD COLUMN tool_call_id")
        calls = json.dumps([{"id": "a", "function": {"name": "test", "arguments": "{}"}}])
        db.executemany("INSERT INTO messages VALUES(?,?,?,?,?,?)", [
            ("s", "user", "test", 1, None, None), ("s", "assistant", None, 2, calls, None),
            ("other", "tool", "ok", 3, None, "a"), ("s", "assistant", "done", 4, None, None),
        ])
        assert not list(_trajectories(db, "root", None))
        db.execute("UPDATE messages SET session_id='s' WHERE role='tool'")
        item, = _trajectories(db, "root", None)
        assert item.tool_call_count == 1


def test_long_rollout_keeps_late_tool_evidence_in_both_paths(tmp_path, monkeypatch):
    from jiuwen_memory_adapter.codex.hooks import completed_steps
    from jiuwen_memory_entry.local.hosts import codex
    from jiuwen_memory_entry.local.sync.access import MAX_READ_BYTES, SourceAccess
    from jiuwen_memory_entry.local.sync.grant import new_grant
    from jiuwen_memory_entry.local.sync.readers.codex import CodexReader

    monkeypatch.setattr(codex, "codex_home", lambda: tmp_path)
    suffix = "00000000-0000-7000-8000-000000000002"
    path = tmp_path / "sessions" / f"rollout-long-s_{suffix}.jsonl"
    path.parent.mkdir()
    records = [
        {"type": "session_meta", "payload": {"id": "s"}},
        {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t"}},
        session_events("codex")[0],
    ]
    for i in range(219):
        records.extend(session_events("codex", str(i))[2:4])
        records[-1]["payload"]["output"] = "x" * 10000
        records[-1]["payload"]["is_error"] = i >= 192
    records.extend(session_events("codex")[-2:])
    path.write_text("\n".join(map(json.dumps, records)), encoding="utf8")
    grant = new_grant([str(tmp_path)], types={"session_turn", "trajectory"}, target_space="p")
    access = SourceAccess(grant, skip_truncated=True)
    result = CodexReader().scan(access, types=grant.types, since=None, limit=None)
    assert path.stat().st_size > MAX_READ_BYTES and not access.truncated
    dialogue, item = result.items
    assert dialogue.kind == "session_turn" and item.host_session_id == "s"
    stop = {"transcript_path": str(path), "session_id": "s", "turn_id": "t"}
    steps = completed_steps(stop)
    assert not completed_steps(stop | {"session_id": suffix})
    assert not completed_steps(stop | {"turn_id": "other"})
    # The same bytes must be rejected outside sessions or under an invalid desktop suffix.
    for other in (tmp_path / path.name, path.with_name("rollout-long-s_invalid.jsonl")):
        other.hardlink_to(path)
        assert not completed_steps(stop | {"transcript_path": str(other)})
        other.unlink()
    if os.name == "nt":
        prefix = "\\\\?\\"
        assert completed_steps(stop | {"transcript_path": prefix + str(path)}) == steps
        outside = prefix + str(tmp_path / path.name)
        assert not completed_steps(stop | {"transcript_path": outside})
    assert item.tool_call_count == len(steps) == 219
    assert sum(s["error"] for s in steps) == 27 and steps[-1]["error"]
    live = experience_write(
        "codex", {"prompt": "fix", "answer": "fixed", "steps": steps}, from_hook=True,
    )
    assert live["system_metadata"]["trajectory_id"] == trajectory_id(item.text)
    with path.open("ab") as stream:
        stream.write(b"\n" + b"x" * (MAX_READ_BYTES + 1))
    repeated = CodexReader().scan(access, types=grant.types, since=None, limit=None)
    assert repeated.items == result.items
    assert not access.truncated and not completed_steps(stop)
    for header in ([], [{"type": "session_meta", "payload": {"id": suffix}}]):
        rows = [*header, *records[1:5], *records[-2:]]
        path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
        assert not completed_steps(stop), "desktop suffix requires a matching session header"
