"""MCP bridge: self-binding allowed, cross-connection blocked, receipts preserved."""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from jsonschema import Draft202012Validator

from jiuwen_memory_adapter.continuity import tool_schemas
from jiuwen_memory_adapter.continuity.client import (
    ContinuityClient,
    PortalAgentClient,
    _LocalAgentClient,
)
from jiuwen_memory_adapter.continuity.mcp import (
    _apply_local_scope,
    _check_task_operation,
    _create_server,
    _local_tool_call,
    schemas_for,
)

pytestmark = pytest.mark.unit

LOCAL = SimpleNamespace(connector_id="mine")
LOCAL_SCOPE = {"org": "local", "space": "hook-project"}


class FakeClient:
    def __init__(self, bindings=None):
        self.bindings = bindings or []
        self.calls = []

    def call(self, verb, payload):
        self.calls.append((verb, payload))
        return {"bindings": self.bindings}


def _run(arguments, bindings=None):
    return asyncio.run(
        _check_task_operation(FakeClient(bindings), LOCAL, arguments)
    )


def test_agent_may_bind_its_own_connection():
    _run({"scope": {"org": "o", "space": "p"},
          "request": {"operation": "bind", "connector_id": "mine"}})


def test_agent_may_not_bind_another_connection():
    with pytest.raises(ValueError):
        _run({"scope": {"org": "o", "space": "p"},
              "request": {"operation": "bind", "connector_id": "other"}})


def test_agent_may_unbind_its_own_binding():
    _run(
        {"scope": {"org": "o", "space": "p"},
         "request": {"operation": "unbind", "task_id": "t", "binding_id": "b1"}},
        bindings=[{"binding_id": "b1", "connector_id": "mine"}],
    )


def test_agent_may_not_unbind_another_binding():
    with pytest.raises(ValueError):
        _run(
            {"scope": {"org": "o", "space": "p"},
             "request": {"operation": "unbind", "task_id": "t", "binding_id": "b2"}},
            bindings=[{"binding_id": "b2", "connector_id": "other"}],
        )


def test_attach_stays_unavailable_to_agents():
    with pytest.raises(ValueError):
        _run({"scope": {"org": "o", "space": "p"},
              "request": {"operation": "attach", "task_id": "t"}})


def test_agent_may_close_through_its_own_active_binding():
    _run(
        {"scope": LOCAL_SCOPE, "request": {
            "operation": "close", "task_id": "t", "binding_id": "b1",
            "request_id": "close-final", "expected_revision": 7, "reason": "delivered",
        }},
        bindings=[{"binding_id": "b1", "connector_id": "mine", "active": True}],
    )


@pytest.mark.parametrize("binding", [
    {"binding_id": "b1", "connector_id": "other", "active": True},
    {"binding_id": "b1", "connector_id": "mine", "active": False},
    {"binding_id": "b1", "connector_id": "mine"},
    {"binding_id": "b2", "connector_id": "mine", "active": True},
])
def test_agent_cannot_close_without_an_owned_active_binding(binding):
    with pytest.raises(ValueError):
        _run(
            {"scope": LOCAL_SCOPE, "request": {
                "operation": "close", "task_id": "t", "binding_id": "b1",
            }}, bindings=[binding],
        )


def test_agent_cannot_close_without_specifying_a_binding():
    with pytest.raises(ValueError):
        _run({"scope": LOCAL_SCOPE, "request": {"operation": "close", "task_id": "t"}})


@pytest.mark.parametrize("field,value", [
    ("background", [{"unit_id": "unrelated"}]), ("title", "changed"),
    ("description", "changed"), ("parent_task_id", "another-task"),
])
def test_agent_completion_cannot_smuggle_task_management_fields(field, value):
    with pytest.raises(ValueError, match="metadata or background"):
        _run(
            {"scope": LOCAL_SCOPE, "request": {
                "operation": "close", "task_id": "t", "binding_id": "b1", field: value,
            }}, bindings=[{"binding_id": "b1", "connector_id": "mine", "active": True}],
        )


def test_tool_schemas_include_add_and_search():
    names = {schema["name"] for schema in tool_schemas(include_io=True)}
    assert {"agent_memory_add", "agent_memory_search"} <= names
    base = {schema["name"] for schema in tool_schemas()}
    assert "agent_memory_add" not in base


def test_local_schemas_split_memory_and_task_tools():
    schemas = {
        schema["name"]: schema
        for schema in schemas_for("local", local_scope=LOCAL_SCOPE)
    }
    assert set(schemas) == {
        "memory_add", "memory_search", "task_add", "task_search", "task_manage",
    }
    operation = schemas["task_manage"]["parameters"]["properties"][
        "request"
    ]["properties"]["operation"]
    assert set(operation["enum"]) == {"create", "get", "find", "bind", "unbind", "close"}
    assert schemas["memory_add"]["parameters"]["required"] == ["content"]
    assert schemas["memory_search"]["parameters"]["required"] == ["query"]
    assert schemas["task_add"]["parameters"]["required"] == [
        "content", "task_id", "binding_id", "event_id",
    ]
    assert schemas["task_search"]["parameters"]["required"] == ["task_id"]
    assert "minLength" not in schemas["task_search"]["parameters"]["properties"]["query"]
    assert schemas["task_manage"]["parameters"]["required"] == ["request"]
    assert schemas["memory_search"]["parameters"]["properties"]["top_k"]["default"] == 10
    assert schemas["memory_search"]["parameters"]["properties"]["query"]["minLength"] == 1
    assert schemas["task_manage"]["parameters"]["properties"]["request"]["properties"][
        "top_k"
    ]["default"] == 5
    assert "Do not use for task progress" in schemas["memory_add"]["description"]
    assert "task_manage get" in schemas["task_add"]["description"]
    assert "installation is selected automatically" in schemas[
        "task_manage"
    ]["description"]
    request_schema = schemas["task_manage"]["parameters"]["properties"]["request"]
    assert "Operation-specific task request" in request_schema["description"]
    assert "unless context_id" in request_schema["properties"]["query"]["description"]
    for name, schema in schemas.items():
        parameters = schema["parameters"]["properties"]
        assert "scope" not in parameters, name
        assert "context" not in parameters, name
        assert "managed automatically" in schemas[name]["description"]
    hooked = {
        schema["name"]: schema
        for schema in schemas_for("local", hooks=True, local_scope=LOCAL_SCOPE)
    }
    assert "hook already injects background" in hooked["task_manage"]["description"]


def test_portal_http_exposes_only_shared_memory_tools():
    schemas = {
        schema["name"]: schema
        for schema in schemas_for("portal_http")
    }
    assert set(schemas) == {"memory_add", "memory_search"}
    assert schemas["memory_add"]["parameters"]["required"] == ["content"]
    assert schemas["memory_search"]["parameters"]["required"] == ["query"]
    assert schemas["memory_add"]["parameters"]["properties"]["content"]["minLength"] == 1
    assert schemas["memory_search"]["parameters"]["properties"]["query"]["minLength"] == 1
    for name, schema in schemas.items():
        assert "scope" not in schema["parameters"]["properties"], name
        assert "context" not in schema["parameters"]["properties"], name
        assert "HTTP Portal" in schema["description"]
        assert "managed automatically" in schema["description"]


@pytest.mark.parametrize(("task_request", "valid"), [
    ({"operation": "find", "query": "calculator"}, True),
    ({"operation": "find", "context_id": "context-1"}, True),
    ({"operation": "find", "connector_id": "mine", "context_id": "context-1"}, False),
    ({"operation": "find"}, False),
    ({"operation": "get", "task_id": "task-1"}, True),
    ({"operation": "get", "task_id": "task-1", "request_id": "not-allowed"}, False),
    ({
        "operation": "create", "request_id": "create-1",
        "title": "Calculator", "description": "Build it",
    }, True),
    ({
        "operation": "bind", "request_id": "bind-1", "task_id": "task-1",
        "expected_revision": 1, "context_id": "context-1",
    }, True),
    ({
        "operation": "bind", "request_id": "bind-1", "task_id": "task-1",
        "expected_revision": 1, "connector_id": "mine", "context_id": "context-1",
    }, False),
    ({
        "operation": "unbind", "request_id": "unbind-1", "task_id": "task-1",
        "expected_revision": 2, "binding_id": "binding-1",
    }, True),
    ({
        "operation": "close", "request_id": "close-1", "task_id": "task-1",
        "expected_revision": 3, "binding_id": "binding-1",
    }, False),
])
def test_task_manage_schema_names_operation_specific_fields(task_request, valid):
    schema = next(
        item for item in schemas_for("local", local_scope=LOCAL_SCOPE)
        if item["name"] == "task_manage"
    )["parameters"]
    validator = Draft202012Validator(schema)
    assert validator.is_valid({"request": task_request}) is valid, list(validator.iter_errors({
        "request": task_request,
    }))


def test_scoped_add_distinguishes_task_events_from_ordinary_writes():
    add = next(
        tool for tool in tool_schemas(include_io=True)
        if tool["name"] == "agent_memory_add"
    )
    validator = Draft202012Validator(add["parameters"])
    content = {"content": "Verified the migration", "scope": LOCAL_SCOPE}
    ids = {"task_id": "t", "binding_id": "b", "event_id": "e"}
    validator.validate(content)
    validator.validate({**content, "continuity": ids})
    assert not validator.is_valid({**content, **ids})
    for field in ids:
        incomplete = {**ids, field: " "}
        assert not validator.is_valid({**content, "continuity": incomplete}), field


@pytest.mark.parametrize(("name", "arguments", "field"), [
    ("memory_add", {}, "content"),
    ("memory_add", {"content": " \t"}, "content"),
    ("memory_search", {}, "query"),
    ("memory_search", {"query": " \t"}, "query"),
    ("task_add", {"content": "x", "task_id": "t", "event_id": "e"}, "binding_id"),
    ("task_add", {
        "content": "x", "task_id": "t", "binding_id": " ", "event_id": "e",
    }, "binding_id"),
    ("task_search", {"query": "background"}, "task_id"),
    ("task_manage", {"request": {}}, "operation"),
    ("task_manage", {"request": {"operation": "bind", "request_id": "r",
                                 "task_id": "t", "expected_revision": 1}}, "context_id"),
    ("task_manage", {"request": {
        "operation": "find", "connector_id": "mine", "context_id": "context-1",
    }}, "connector_id"),
])
def test_local_mcp_rejects_invalid_fields_before_http(name, arguments, field):
    from mcp.shared.memory import create_connected_server_and_client_session

    sent = []

    def record(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={})

    client = _LocalAgentClient("http://127.0.0.1:1", "token", transport=httpx.MockTransport(record))
    local = SimpleNamespace(
        connector_id="mine", default_scope=LOCAL_SCOPE, source_app="dsh",
    )

    async def exercise():
        server = _create_server(client, "local", local)
        async with create_connected_server_and_client_session(server) as session:
            result = await session.call_tool(name, arguments)
            assert result.isError
            assert field in result.content[0].text
            assert not sent

    try:
        asyncio.run(exercise())
    finally:
        client.close()


def test_local_mcp_routes_memory_and_task_calls_to_existing_service_verbs():
    from mcp.shared.memory import create_connected_server_and_client_session

    sent = []

    def record(request):
        body = json.loads(request.content)
        sent.append((request.url.path, body, request.headers.get("X-Jiuwen-Local-MCP")))
        if request.url.path.endswith("/continuity_task"):
            return httpx.Response(200, json={"bindings": [{
                "binding_id": "binding-1", "connector_id": "mine", "active": True,
            }]})
        return httpx.Response(200, json={"items": []})

    client = _LocalAgentClient("http://127.0.0.1:1", "token", transport=httpx.MockTransport(record))
    local = SimpleNamespace(
        connector_id="mine", default_scope=LOCAL_SCOPE, source_app="dsh",
    )
    ids = {"task_id": "task-1", "binding_id": "binding-1", "event_id": "event-1"}

    async def exercise():
        server = _create_server(client, "local", local)
        async with create_connected_server_and_client_session(server) as session:
            for name, arguments in (
                ("memory_add", {"content": "remember"}),
                ("memory_search", {"query": "remember", "top_k": 3}),
                ("task_add", {"content": "progress", **ids}),
                ("task_search", {"task_id": "task-1"}),
                ("task_search", {"task_id": "task-1", "query": "background"}),
                ("task_manage", {"request": {"operation": "get", "task_id": "task-1"}}),
                ("task_manage", {"request": {
                    "operation": "bind", "request_id": "bind-1", "task_id": "task-1",
                    "expected_revision": 1, "context_id": "context-1",
                }}),
            ):
                assert not (await session.call_tool(name, arguments)).isError, name

    try:
        asyncio.run(exercise())
    finally:
        client.close()

    metadata = {"source_app": "dsh"}
    assert sent == [
        ("/v1/add", {
            "content": "remember", "scope": LOCAL_SCOPE, "system_metadata": metadata,
        }, "add"),
        ("/v1/search", {
            "query": "remember", "top_k": 3, "context": {"scope": LOCAL_SCOPE},
        }, None),
        ("/v1/add", {
            "content": "progress", "continuity": ids, "scope": LOCAL_SCOPE,
            "system_metadata": metadata,
        }, None),
        ("/v1/search", {
            "task_id": "task-1", "query": "",
            "context": {"scope": LOCAL_SCOPE},
        }, None),
        ("/v1/search", {
            "task_id": "task-1", "query": "background",
            "context": {"scope": LOCAL_SCOPE},
        }, None),
        ("/v1/continuity_task", {
            "request": {"operation": "get", "task_id": "task-1"}, "scope": LOCAL_SCOPE,
        }, None),
        ("/v1/continuity_task", {
            "request": {
                "operation": "bind", "request_id": "bind-1", "task_id": "task-1",
                "expected_revision": 1, "context_id": "context-1",
                "connector_id": "mine",
            },
            "scope": LOCAL_SCOPE,
        }, None),
    ]


def test_local_task_search_accepts_omitted_or_explicit_empty_query():
    verb, omitted = _local_tool_call(
        "task_search", {"task_id": "task-1"}, LOCAL_SCOPE, connector_id="mine",
    )
    assert verb == "search"
    assert omitted["task_id"] == "task-1"
    assert omitted["query"] == ""
    assert omitted["context"] == {"scope": LOCAL_SCOPE}

    _, explicit_empty = _local_tool_call(
        "task_search", {"task_id": "task-1", "query": ""}, LOCAL_SCOPE,
        connector_id="mine",
    )
    assert explicit_empty["query"] == ""

    _, semantic = _local_tool_call(
        "task_search", {"task_id": "task-1", "query": "decisions"}, LOCAL_SCOPE,
        connector_id="mine",
    )
    assert semantic["query"] == "decisions"

    with pytest.raises(ValueError, match="'query' must be a string"):
        _local_tool_call(
            "task_search", {"task_id": "task-1", "query": 5}, LOCAL_SCOPE,
            connector_id="mine",
        )


def test_portal_http_routes_shared_memory_tools_without_local_scope():
    from mcp.shared.memory import create_connected_server_and_client_session

    class PortalClient:
        def __init__(self):
            self.calls = []

        def call(self, verb, payload):
            self.calls.append((verb, payload))
            return {"status": "ok"}

    client = PortalClient()

    async def exercise():
        server = _create_server(client, "portal_http", None)
        async with create_connected_server_and_client_session(server) as session:
            saved = await session.call_tool("memory_add", {"content": "portal memory"})
            found = await session.call_tool("memory_search", {"query": "portal"})
            assert not saved.isError and not found.isError
            invalid = await session.call_tool("memory_add", {})
            assert invalid.isError

    asyncio.run(exercise())
    assert client.calls == [
        ("add", {"content": "portal memory"}),
        ("search", {"query": "portal"}),
    ]


@pytest.mark.parametrize("operation", [
    "agent_memory_continuity_relation", "agent_memory_continuity_recover",
])
def test_local_does_not_expose_relation_or_recovery(operation):
    with pytest.raises(ValueError, match="unknown tool"):
        _local_tool_call(operation, {}, LOCAL_SCOPE)


@pytest.mark.parametrize("task_request", [
    {"operation": "find", "query": "calculator", "top_k": 3},
    {"operation": "get", "task_id": "task-1"},
    {
        "operation": "create", "request_id": "create-1",
        "title": "Calculator", "description": "Build it",
    },
    {
        "operation": "bind", "request_id": "bind-1", "task_id": "task-1",
        "expected_revision": 1, "context_id": "context-1",
    },
    {
        "operation": "unbind", "request_id": "unbind-1", "task_id": "task-1",
        "expected_revision": 2, "binding_id": "binding-1",
    },
    {
        "operation": "close", "request_id": "close-1", "task_id": "task-1",
        "expected_revision": 3, "binding_id": "binding-1", "reason": "delivered",
    },
])
def test_task_manage_maps_every_operation_to_continuity_task(task_request):
    verb, payload = _local_tool_call(
        "task_manage", {"request": task_request}, LOCAL_SCOPE, connector_id="mine",
    )
    expected = dict(task_request)
    if expected["operation"] == "bind":
        expected["connector_id"] = "mine"
    assert verb == "continuity_task"
    assert payload == {"request": expected, "scope": LOCAL_SCOPE}


def test_local_finds_own_context_by_injecting_installation_connector():
    verb, payload = _local_tool_call(
        "task_manage",
        {"request": {"operation": "find", "context_id": "context-1"}},
        LOCAL_SCOPE,
        connector_id="mine",
    )
    assert verb == "continuity_task"
    assert payload == {
        "request": {
            "operation": "find", "context_id": "context-1", "connector_id": "mine",
        },
        "scope": LOCAL_SCOPE,
    }


def test_local_scope_is_injected_without_mutating_arguments():
    add_arguments = {"content": "remember this"}
    assert _apply_local_scope(
        "add", add_arguments, LOCAL_SCOPE
    ) == {"content": "remember this", "scope": LOCAL_SCOPE}
    assert add_arguments == {"content": "remember this"}

    search_arguments = {"query": "remember"}
    assert _apply_local_scope(
        "search", search_arguments, LOCAL_SCOPE
    ) == {"query": "remember", "context": {"scope": LOCAL_SCOPE}}
    assert search_arguments == {"query": "remember"}


def test_local_add_injects_installation_source():
    result = _apply_local_scope(
        "add",
        {"content": "remember this"},
        LOCAL_SCOPE,
        local_source="codex",
    )

    assert result == {
        "content": "remember this",
        "scope": LOCAL_SCOPE,
        "system_metadata": {"source_app": "codex"},
    }


def test_local_scope_rejects_caller_supplied_scope_and_search_context():
    with pytest.raises(ValueError, match="scope is managed automatically"):
        _apply_local_scope(
            "add",
            {"content": "x", "scope": {"org": "other", "space": "project"}},
            LOCAL_SCOPE,
        )
    with pytest.raises(ValueError, match="context is managed automatically"):
        _apply_local_scope(
            "search",
            {"query": "x", "context": {"scope": {"org": "other", "space": "project"}}},
            LOCAL_SCOPE,
        )


@pytest.mark.parametrize(
    "verb",
    ("add", "continuity_task"),
)
def test_local_scope_is_injected_for_write_and_task_verbs(verb):
    assert _apply_local_scope(verb, {}, LOCAL_SCOPE) == {"scope": LOCAL_SCOPE}


def _client(handler):
    return ContinuityClient(
        "http://127.0.0.1:1", "token", transport=httpx.MockTransport(handler)
    )


@pytest.mark.parametrize("client_type", [ContinuityClient, _LocalAgentClient, PortalAgentClient])
def test_only_local_ordinary_add_marks_the_request(client_type):
    seen = []

    def record(request):
        seen.append(request.headers.get("X-Jiuwen-Local-MCP"))
        return httpx.Response(200, json={})

    client = client_type("http://127.0.0.1:1", "token", transport=httpx.MockTransport(record))
    try:
        payload = _apply_local_scope(
            "add", {"content": "x"}, LOCAL_SCOPE, local_source="dsh",
        )
        client.call("add", payload)
        client.call("add", {**payload, "continuity": {"task_id": "t"}})
        client.call("search", {"query": "x"})
        client.call("add", {"content": "x"})
    finally:
        client.close()
    expected = "add" if client_type is _LocalAgentClient else None
    assert seen == [expected, None, None, None]


def test_409_receipt_fields_are_passed_through():
    body = {
        "error": "WriteIncompleteError",
        "status": "partial",
        "operation_id": "op-1",
        "refs": [{"unit_id": "u1"}],
        "retry_action": "retry_original_write",
    }
    client = _client(lambda request: httpx.Response(409, json=body))
    result = client.call("add", {"content": "x", "scope": {}})
    assert result["status"] == "partial"
    assert result["operation_id"] == "op-1"
    assert result["refs"] == [{"unit_id": "u1"}]
    assert result["retry_action"] == "retry_original_write"


@pytest.mark.parametrize(
    "retry_action", ["recover_then_retry", "recovery_conflict", "recovery_unavailable"],
)
def test_409_unknown_retry_actions_are_passed_through(retry_action):
    body = {
        "error": "WriteIncompleteError",
        "status": "unknown",
        "operation_id": "op-1",
        "refs": [],
        "retry_action": retry_action,
    }
    client = _client(lambda request: httpx.Response(409, json=body))
    result = client.call("add", {"content": "x", "scope": {}})
    assert result["status"] == "unknown"
    assert result["operation_id"] == "op-1"
    assert result["retry_action"] == retry_action


def test_conflict_without_receipt_stays_rejected():
    client = _client(lambda request: httpx.Response(409, json={"error": "ConflictError"}))
    assert client.call("continuity_task", {})["status"] == "rejected"


def test_add_accepts_a_top_level_array_response():
    client = _client(lambda request: httpx.Response(200, json=[{"id": "u1"}]))
    assert client.call("add", {"content": "x"}) == [{"id": "u1"}]


def test_connect_failure_can_be_raised_for_safe_local_retry():
    def transport(request):
        raise httpx.ConnectError("service moved", request=request)

    client = _client(transport)
    with pytest.raises(httpx.ConnectError):
        client.call("search", {"query": "x"}, raise_on_connect_error=True)
    assert client.call("search", {"query": "x"}) == {
        "status": "unknown", "error": "transport_unavailable",
    }


def test_remote_mode_tool_list_is_unchanged():
    remote = {schema["name"] for schema in schemas_for("remote")}
    local = {schema["name"] for schema in schemas_for("local", local_scope=LOCAL_SCOPE)}
    portal = {schema["name"] for schema in schemas_for("portal_http")}
    assert "agent_memory_add" not in remote and "agent_memory_search" not in remote
    assert local == {
        "memory_add", "memory_search", "task_add", "task_search", "task_manage",
    }
    assert portal == {"memory_add", "memory_search"}
    assert remote == {schema["name"] for schema in tool_schemas()}


def test_installed_skill_matches_all_exposed_memory_and_task_tools():
    source = (
        Path(__file__).parents[4]
        / "jiuwen_memory_adapter/continuity/skills/jiuwen-memory/SKILL.md"
    ).read_text(encoding="utf-8")
    for name in ("memory_add", "memory_search", "task_add", "task_search", "task_manage"):
        assert f"`{name}`" in source, name
    assert "HTTP Portal 只提供 `memory_search`、`memory_add`" in source
    assert "当前会话没有任务工具时" in source
    assert "agent_memory_" not in source
    assert "一次性的解释、闲聊和简单查询" in source
    assert '"task_id": "<已绑定的任务ID>"' in source
    assert "省略时只返回任务登记背景" in source
    assert "只重试**完全相同**的四个字段" in source
    assert "recovery_conflict" in source
    assert "recovery_unavailable" in source
    for operation in ("find", "bind", "create", "close"):
        assert f'"operation":"{operation}"' in source.replace(": ", ":")
    assert "expected_revision" in source
    assert "不能改用 `memory_add`" in source


def test_remote_schemas_still_require_scope():
    schemas = {schema["name"]: schema for schema in schemas_for("remote")}
    assert "agent_memory_add" not in schemas
    assert schemas["agent_memory_continuity_task"]["parameters"]["required"] == [
        "scope",
        "request",
    ]
    assert schemas["agent_memory_continuity_recover"]["parameters"]["required"] == ["scope"]


@pytest.mark.parametrize("operation", ["unbind", "close"])
def test_binding_lookup_failure_says_lookup_failed(operation):
    class BrokenClient:
        @staticmethod
        def call(verb, payload):
            return {"status": "unknown", "error": "transport_unavailable"}

    with pytest.raises(ValueError, match="lookup failed"):
        asyncio.run(
            _check_task_operation(
                BrokenClient(),
                LOCAL,
                {"scope": {"org": "o", "space": "p"},
                 "request": {"operation": operation, "task_id": "t", "binding_id": "b1"}},
            )
        )


def test_main_guard_is_the_last_statement():
    """The bridge must define every used function before asyncio.run blocks the module."""
    source = Path(__file__).parents[4] / "jiuwen_memory_adapter/continuity/mcp.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    last = tree.body[-1]
    assert isinstance(last, ast.If), "python -m would block before later definitions"
    test = last.test
    assert isinstance(test, ast.Compare)
    assert isinstance(test.left, ast.Name) and test.left.id == "__name__"
