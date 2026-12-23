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


def test_local_schemas_hide_scope_and_describe_the_installation():
    schemas = {
        schema["name"]: schema
        for schema in schemas_for("local", local_scope=LOCAL_SCOPE)
    }
    operation = schemas["agent_memory_continuity_task"]["parameters"]["properties"][
        "request"
    ]["properties"]["operation"]
    assert set(operation["enum"]) == {"create", "get", "find", "bind", "unbind", "close"}
    assert "scope" not in schemas["agent_memory_add"]["parameters"]["properties"]
    assert "scope" not in schemas["agent_memory_continuity_task"]["parameters"]["properties"]
    assert "scope" not in schemas["agent_memory_continuity_relation"]["parameters"][
        "properties"
    ]
    assert "scope" not in schemas["agent_memory_continuity_recover"]["parameters"]["properties"]
    assert "context" not in schemas["agent_memory_search"]["parameters"]["properties"]
    assert schemas["agent_memory_add"]["parameters"]["required"] == ["content"]
    assert schemas["agent_memory_search"]["parameters"]["required"] == ["query"]
    for name in ("agent_memory_add", "agent_memory_search"):
        assert (
            "org=local, space=hook-project" in schemas[name]["description"]
        ), schemas[name]["description"]
        assert "managed automatically" in schemas[name]["description"]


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


def test_local_mcp_rejects_invalid_task_events_before_http():
    from mcp.shared.memory import create_connected_server_and_client_session

    content = {"content": "Verified the migration"}
    ids = {"task_id": "t", "binding_id": "b", "event_id": "e"}
    sent = []

    def record(request):
        sent.append((json.loads(request.content), request.headers.get("X-Jiuwen-Local-MCP")))
        return httpx.Response(200, json={})

    client = _LocalAgentClient("http://127.0.0.1:1", "token", transport=httpx.MockTransport(record))
    local = SimpleNamespace(default_scope=LOCAL_SCOPE, source_app="dsh")

    async def exercise():
        server = _create_server(client, "local", local)
        async with create_connected_server_and_client_session(server) as session:
            invalid = [None, {}, *({**ids, field: " \t"} for field in ids)]
            for value in invalid:
                result = await session.call_tool(
                    "agent_memory_add", {**content, "continuity": value}
                )
                assert result.isError
            assert not sent
            for args in (content, {**content, "continuity": ids}):
                assert not (await session.call_tool("agent_memory_add", args)).isError

    try:
        asyncio.run(exercise())
    finally:
        client.close()
    ordinary = {**content, "scope": LOCAL_SCOPE, "system_metadata": {"source_app": "dsh"}}
    assert sent == [(ordinary, "add"), ({**ordinary, "continuity": ids}, None)]


def test_local_scope_is_injected_without_mutating_arguments():
    add_arguments = {"content": "remember this"}
    assert _apply_local_scope(
        "agent_memory_add", add_arguments, LOCAL_SCOPE
    ) == {"content": "remember this", "scope": LOCAL_SCOPE}
    assert add_arguments == {"content": "remember this"}

    search_arguments = {"query": "remember"}
    assert _apply_local_scope(
        "agent_memory_search", search_arguments, LOCAL_SCOPE
    ) == {"query": "remember", "context": {"scope": LOCAL_SCOPE}}
    assert search_arguments == {"query": "remember"}


def test_local_add_injects_installation_source():
    result = _apply_local_scope(
        "agent_memory_add",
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
            "agent_memory_add",
            {"content": "x", "scope": {"org": "other", "space": "project"}},
            LOCAL_SCOPE,
        )
    with pytest.raises(ValueError, match="context is managed automatically"):
        _apply_local_scope(
            "agent_memory_search",
            {"query": "x", "context": {"scope": {"org": "other", "space": "project"}}},
            LOCAL_SCOPE,
        )


@pytest.mark.parametrize(
    "name",
    (
        "agent_memory_continuity_task",
        "agent_memory_continuity_relation",
        "agent_memory_continuity_recover",
    ),
)
def test_local_scope_is_injected_for_every_scope_tool(name):
    assert _apply_local_scope(name, {}, LOCAL_SCOPE) == {"scope": LOCAL_SCOPE}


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
            "agent_memory_add", {"content": "x"}, LOCAL_SCOPE, local_source="dsh",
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
    assert "agent_memory_add" not in remote and "agent_memory_search" not in remote
    assert {"agent_memory_add", "agent_memory_search"} <= local
    assert remote == {schema["name"] for schema in tool_schemas()}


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
