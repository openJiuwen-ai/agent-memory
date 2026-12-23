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
    _core_tool_call,
    _create_server,
    _dispatch_tool,
    _local_tool_call,
    schemas_for,
)

pytestmark = pytest.mark.unit

LOCAL = SimpleNamespace(connector_id="mine")
LOCAL_SCOPE = {"org": "local", "space": "hook-project"}
TASK_MANAGE_EXAMPLES = {
    "find": {"operation": "find", "query": "calculator", "top_k": 3},
    "get": {"operation": "get", "task_id": "task-1"},
    "create": {
        "operation": "create", "request_id": "request-1",
        "title": "task", "description": "description", "parent_task_id": "parent-1",
    },
    "bind": {
        "operation": "bind", "request_id": "bind-1", "task_id": "task-1",
        "expected_revision": 1, "context_id": "context-1",
    },
    "unbind": {
        "operation": "unbind", "request_id": "unbind-1", "task_id": "task-1",
        "expected_revision": 2, "binding_id": "binding-1", "reason": "switch context",
    },
    "close": {
        "operation": "close", "request_id": "close-1", "task_id": "task-1",
        "expected_revision": 3, "binding_id": "binding-1", "reason": "delivered",
    },
}
TASK_MANAGE_OPERATION_FIELDS = {
    "find": {"operation", "query", "top_k", "context_id"},
    "get": {"operation", "task_id"},
    "create": {
        "operation", "request_id", "title", "description", "parent_task_id",
    },
    "bind": {
        "operation", "request_id", "task_id", "expected_revision",
        "context_id",
    },
    "unbind": {
        "operation", "request_id", "task_id", "expected_revision",
        "binding_id", "reason",
    },
    "close": {
        "operation", "request_id", "task_id", "expected_revision",
        "binding_id", "reason",
    },
}
TASK_MANAGE_REQUIRED_FIELDS = {
    "find": {"query"},
    "get": {"task_id"},
    "create": {"request_id", "title", "description"},
    "bind": {
        "request_id", "task_id", "expected_revision", "context_id",
    },
    "unbind": {"request_id", "task_id", "expected_revision", "binding_id"},
    "close": {
        "request_id", "task_id", "expected_revision", "binding_id", "reason",
    },
}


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


@pytest.mark.parametrize(("view", "cause"), [
    ({"status": "unknown", "error": "transport_unavailable"}, "transport_unavailable"),
    ({"status": "unknown", "error": "http_503"}, "http_503"),
    ({"status": "rejected", "error": "http_403"}, "http_403"),
    ({"bindings": None}, ""),
    (None, ""),
])
def test_task_add_reports_binding_lookup_failure_separately(view, cause):
    class LookupClient:
        def __init__(self):
            self.calls = []

        def call(self, verb, payload):
            self.calls.append((verb, payload))
            return view

    client = LookupClient()
    arguments = {
        "scope": LOCAL_SCOPE,
        "continuity": {
            "task_id": "task-1", "binding_id": "binding-1", "event_id": "event-1",
        },
    }
    with pytest.raises(ValueError) as raised:
        asyncio.run(_check_task_operation(client, LOCAL, arguments))

    message = str(raised.value)
    assert message.startswith("task_lookup_failed")
    assert cause in message
    assert "task event was not submitted" in message
    assert "same event_id" in message
    assert "invalid_binding" not in message
    assert [verb for verb, _ in client.calls] == ["continuity_task"]


@pytest.mark.parametrize("bindings", [
    [],
    [{"binding_id": "binding-2", "connector_id": "mine", "active": True}],
    [{"binding_id": "binding-1", "connector_id": "other", "active": True}],
    [{"binding_id": "binding-1", "connector_id": "mine", "active": False}],
])
def test_task_add_rejects_a_confirmed_missing_binding(bindings):
    with pytest.raises(ValueError, match="invalid_binding"):
        _run(
            {"scope": LOCAL_SCOPE, "continuity": {
                "task_id": "task-1", "binding_id": "binding-1", "event_id": "event-1",
            }},
            bindings=bindings,
        )


def test_task_add_accepts_confirmed_active_binding():
    _run(
        {"scope": LOCAL_SCOPE, "continuity": {
            "task_id": "task-1", "binding_id": "binding-1", "event_id": "event-1",
        }},
        bindings=[{
            "binding_id": "binding-1", "connector_id": "mine", "active": True,
        }],
    )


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


def test_local_schemas_split_ordinary_and_task_tools():
    schemas = {
        schema["name"]: schema
        for schema in schemas_for("local", local_scope=LOCAL_SCOPE)
    }
    assert set(schemas) == {
        "memory_add",
        "memory_search",
        "task_add",
        "task_search",
        "task_manage",
    }
    assert "agent_memory_add" not in schemas
    assert "agent_memory_search" not in schemas
    assert "agent_memory_continuity_task" not in schemas
    assert "agent_memory_continuity_relation" not in schemas
    assert "agent_memory_continuity_recover" not in schemas

    operation = schemas["task_manage"]["parameters"]["properties"]["request"][
        "properties"
    ]["operation"]
    assert set(operation["enum"]) == {"create", "get", "find", "bind", "unbind", "close"}
    assert schemas["memory_add"]["parameters"]["required"] == ["content"]
    assert schemas["memory_search"]["parameters"]["required"] == ["query"]
    assert schemas["task_add"]["parameters"]["required"] == [
        "content", "task_id", "binding_id", "event_id",
    ]
    assert schemas["task_search"]["parameters"]["required"] == ["task_id", "query"]
    assert schemas["task_manage"]["parameters"]["required"] == ["request"]
    assert set(schemas["memory_add"]["parameters"]["properties"]) == {"content"}
    assert set(schemas["task_add"]["parameters"]["properties"]) == {
        "content", "task_id", "binding_id", "event_id",
    }
    assert set(schemas["task_search"]["parameters"]["properties"]) == {
        "task_id", "query", "top_k", "duty",
    }
    assert "scope" not in schemas["task_manage"]["parameters"]["properties"]
    assert "context" not in schemas["memory_search"]["parameters"]["properties"]
    for name in ("memory_add", "memory_search", "task_add", "task_search", "task_manage"):
        assert "managed automatically" in schemas[name]["description"]


@pytest.mark.parametrize(("operation", "missing"), [
    ("get", "task_id"),
    ("create", "title"),
    ("bind", "context_id"),
    ("unbind", "task_id"),
    ("close", "reason"),
])
def test_task_operation_schema_names_required_fields(operation, missing):
    schema = next(
        item for item in schemas_for("local", local_scope=LOCAL_SCOPE)
        if item["name"] == "task_manage"
    )["parameters"]
    request = schema["properties"]["request"]
    sample = {
        "operation": operation,
        "request_id": "request-1",
        "task_id": "task-1",
        "title": "task",
        "description": "description",
        "expected_revision": 1,
        "context_id": "context-1",
        "binding_id": "binding-1",
        "reason": "complete",
    }
    del sample[missing]
    errors = list(Draft202012Validator(request).iter_errors(sample))
    assert errors
    assert any(missing == field for error in errors for field in error.validator_value)


@pytest.mark.parametrize("operation", TASK_MANAGE_EXAMPLES)
def test_task_manage_schema_accepts_only_its_operation_fields(operation):
    request = next(
        item for item in schemas_for("local", local_scope=LOCAL_SCOPE)
        if item["name"] == "task_manage"
    )["parameters"]["properties"]["request"]
    validator = Draft202012Validator(request)
    example = TASK_MANAGE_EXAMPLES[operation]
    assert validator.is_valid(example), list(validator.iter_errors(example))

    for field in TASK_MANAGE_REQUIRED_FIELDS[operation]:
        missing = {key: value for key, value in example.items() if key != field}
        assert not validator.is_valid(missing), (operation, field)

    all_fields = set().union(*TASK_MANAGE_OPERATION_FIELDS.values())
    for field in all_fields - TASK_MANAGE_OPERATION_FIELDS[operation]:
        value = {"expected_revision": 1, "top_k": 3}.get(field, "unexpected")
        mixed = {**example, field: value}
        assert not validator.is_valid(mixed), (operation, field)


def test_task_create_accepts_optional_parent_task_id():
    request = next(
        item for item in schemas_for("local", local_scope=LOCAL_SCOPE)
        if item["name"] == "task_manage"
    )["parameters"]["properties"]["request"]
    validator = Draft202012Validator(request)
    create = {
        "operation": "create", "request_id": "create-1",
        "title": "child task", "description": "child work",
    }
    assert validator.is_valid(create)
    assert validator.is_valid({**create, "parent_task_id": None})
    assert validator.is_valid({**create, "parent_task_id": "parent-1"})
    assert not validator.is_valid({**create, "parent_task_id": 1})
    for parent in (None, "parent-1"):
        verb, payload = _local_tool_call("task_manage", {
            "request": {**create, "parent_task_id": parent},
        }, LOCAL_SCOPE)
        assert verb == "continuity_task"
        assert payload["request"]["parent_task_id"] == parent
    _, root = _local_tool_call(
        "task_manage", {"request": create}, LOCAL_SCOPE,
    )
    assert "parent_task_id" not in root["request"]


def test_task_find_schema_and_bridge_share_conditional_fields():
    schema = next(
        item for item in schemas_for("local", local_scope=LOCAL_SCOPE)
        if item["name"] == "task_manage"
    )["parameters"]
    request = schema["properties"]["request"]
    validator = Draft202012Validator(request)
    for values in ({}, {"connector_id": "mine"}):
        assert not validator.is_valid({"operation": "find", **values})
        with pytest.raises(ValueError, match="requires|does not accept"):
            _local_tool_call("task_manage", {"request": {
                "operation": "find", **values,
            }}, LOCAL_SCOPE)
    assert validator.is_valid({"operation": "find", "query": "calculator"})
    assert validator.is_valid({"operation": "find", "context_id": "context-1"})
    spoofed = {**TASK_MANAGE_EXAMPLES["bind"], "connector_id": "mine"}
    assert not validator.is_valid(spoofed)
    with pytest.raises(ValueError, match="connector_id"):
        _local_tool_call("task_manage", {"request": spoofed}, LOCAL_SCOPE)


def test_local_schemas_reject_cross_category_fields_before_http():
    schemas = {
        schema["name"]: schema
        for schema in schemas_for("local", local_scope=LOCAL_SCOPE)
    }
    ordinary = Draft202012Validator(schemas["memory_add"]["parameters"])
    ordinary.validate({"content": "Verified the migration"})
    assert not ordinary.is_valid({"content": "Verified", "continuity": {}})
    assert not ordinary.is_valid({"content": "Verified", "task_id": "task-1"})

    task = Draft202012Validator(schemas["task_add"]["parameters"])
    valid = {
        "content": "Verified the migration", "task_id": "task-1",
        "binding_id": "binding-1", "event_id": "event-1",
    }
    task.validate(valid)
    for field in ("task_id", "binding_id", "event_id"):
        assert not task.is_valid({**valid, field: ""}), field


def test_local_mcp_rejects_invalid_task_write_before_http():
    from mcp.shared.memory import create_connected_server_and_client_session

    sent = []

    def record(request):
        body = json.loads(request.content)
        sent.append((body, request.headers.get("X-Jiuwen-Local-MCP")))
        if body.get("request", {}).get("operation") == "get":
            return httpx.Response(200, json={"bindings": [{
                "binding_id": "binding-1", "connector_id": "mine", "active": True,
            }]})
        return httpx.Response(200, json={})

    client = _LocalAgentClient("http://127.0.0.1:1", "token", transport=httpx.MockTransport(record))
    local = SimpleNamespace(connector_id="mine", default_scope=LOCAL_SCOPE, source_app="dsh")
    ids = {"task_id": "task-1", "binding_id": "binding-1", "event_id": "event-1"}

    async def exercise():
        server = _create_server(client, "local", local)
        async with create_connected_server_and_client_session(server) as session:
            for name, arguments in (
                ("task_add", {"content": "progress", "task_id": "task-1", "event_id": "event-1"}),
                ("task_add", {"content": "progress", **ids, "binding_id": " "}),
                ("memory_add", {"content": "progress", "continuity": {}}),
                ("task_manage", {"request": {"operation": "bind"}}),
                ("task_manage", {"request": {"operation": "close", "task_id": "task-1"}}),
            ):
                result = await session.call_tool(name, arguments)
                assert result.isError
            assert not sent
            assert not (await session.call_tool("memory_add", {"content": "remember"})).isError
            assert not (await session.call_tool(
                "task_add", {"content": "progress", **ids},
            )).isError

    try:
        asyncio.run(exercise())
    finally:
        client.close()

    source = {"source_app": "dsh"}
    assert sent == [
        ({"content": "remember", "scope": LOCAL_SCOPE, "system_metadata": source}, "add"),
        ({
            "scope": LOCAL_SCOPE,
            "request": {"operation": "get", "task_id": "task-1"},
        }, "continuity_task"),
        ({
            "content": "progress", "continuity": ids, "scope": LOCAL_SCOPE,
            "system_metadata": source,
        }, None),
    ]


@pytest.mark.parametrize("receipt", [
    {
        "status": "partial", "operation_id": "op-1",
        "refs": [{"unit_id": "u1"}], "retry_action": "retry_original_write",
    },
    {
        "status": "unknown", "operation_id": "op-2",
        "refs": [], "retry_action": "recover_then_retry",
    },
])
def test_local_mcp_keeps_recoverable_receipts_visible(receipt):
    from mcp.shared.memory import create_connected_server_and_client_session

    def respond(request):
        if json.loads(request.content).get("request"):
            return httpx.Response(200, json={"bindings": [{
                "binding_id": "binding-1", "connector_id": "mine", "active": True,
            }]})
        return httpx.Response(409, json=receipt)

    client = _LocalAgentClient(
        "http://127.0.0.1:1", "token", transport=httpx.MockTransport(respond),
    )
    local = SimpleNamespace(
        connector_id="mine", default_scope=LOCAL_SCOPE, source_app="codex",
    )

    async def exercise():
        server = _create_server(client, "local", local)
        async with create_connected_server_and_client_session(server) as session:
            result = await session.call_tool("task_add", {
                "content": "progress", "task_id": "task-1",
                "binding_id": "binding-1", "event_id": "event-1",
            })
            assert not result.isError
            detail = json.loads(result.content[0].text)
            assert detail.items() >= receipt.items()

    try:
        asyncio.run(exercise())
    finally:
        client.close()


def test_task_add_lookup_503_preserves_session_for_same_event():
    from mcp.shared.memory import create_connected_server_and_client_session

    lookup_attempts = 0
    requests = []

    def respond(request):
        nonlocal lookup_attempts
        body = json.loads(request.content)
        if "request" in body:
            lookup_attempts += 1
            requests.append("lookup")
            if lookup_attempts == 1:
                return httpx.Response(503, json={"message": "private backend detail"})
            return httpx.Response(200, json={"bindings": [{
                "binding_id": "binding-1", "connector_id": "mine", "active": True,
            }]})
        requests.append("add")
        assert body["continuity"]["event_id"] == "event-1"
        return httpx.Response(200, json={"items": []})

    client = _LocalAgentClient(
        "http://127.0.0.1:1", "token", transport=httpx.MockTransport(respond),
    )
    local = SimpleNamespace(
        connector_id="mine", default_scope=LOCAL_SCOPE, source_app="codex",
    )
    arguments = {
        "content": "progress", "task_id": "task-1",
        "binding_id": "binding-1", "event_id": "event-1",
    }

    async def exercise():
        server = _create_server(client, "local", local)
        async with create_connected_server_and_client_session(server) as session:
            failed = await session.call_tool("task_add", arguments)
            assert failed.isError
            message = failed.content[0].text
            assert "task_lookup_failed (http_503)" in message
            assert "task event was not submitted" in message
            assert "same event_id" in message
            assert "invalid_binding" not in message
            assert "private backend detail" not in message
            assert requests == ["lookup"]

            saved = await session.call_tool("task_add", arguments)
            assert not saved.isError
            assert requests == ["lookup", "lookup", "add"]

    try:
        asyncio.run(exercise())
    finally:
        client.close()


@pytest.mark.parametrize(("status", "error"), [(401, "http_401"), (403, "http_403")])
def test_task_add_lookup_rejection_is_not_a_binding_mismatch(status, error):
    from mcp.shared.memory import create_connected_server_and_client_session

    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(status, json={"message": "private backend detail"})

    client = _LocalAgentClient(
        "http://127.0.0.1:1", "token", transport=httpx.MockTransport(respond),
    )
    local = SimpleNamespace(
        connector_id="mine", default_scope=LOCAL_SCOPE, source_app="codex",
    )

    async def exercise():
        server = _create_server(client, "local", local)
        async with create_connected_server_and_client_session(server) as session:
            failed = await session.call_tool("task_add", {
                "content": "progress", "task_id": "task-1",
                "binding_id": "binding-1", "event_id": "event-1",
            })
            assert failed.isError
            message = failed.content[0].text
            assert f"task_lookup_failed ({error})" in message
            assert "task event was not submitted" in message
            assert "invalid_binding" not in message
            assert "private backend detail" not in message

    try:
        asyncio.run(exercise())
    finally:
        client.close()

    assert len(requests) == 1
    assert requests[0]["request"]["operation"] == "get"


def test_task_lookup_failure_rejection_keeps_original_operation_identity():
    from mcp.shared.memory import create_connected_server_and_client_session

    class LookupFailureClient:
        @staticmethod
        def call(verb, _payload):
            if verb == "continuity_task":
                return {"bindings": [{
                    "binding_id": "binding-1", "connector_id": "mine", "active": True,
                }]}
            return {"status": "rejected", "error": "task_lookup_failed"}

    client = LookupFailureClient()
    local = SimpleNamespace(
        connector_id="mine", default_scope=LOCAL_SCOPE, source_app="codex",
    )

    async def exercise():
        server = _create_server(client, "local", local)
        async with create_connected_server_and_client_session(server) as session:
            result = await session.call_tool("task_add", {
                "content": "progress", "task_id": "task-1",
                "binding_id": "binding-1", "event_id": "event-1",
            })
            assert result.isError
            assert json.loads(result.content[0].text) == {
                "status": "rejected",
                "error": "task_lookup_failed",
                "next_action": (
                    "Task binding lookup did not complete. Retry the original operation "
                    "with its original event ID after lookup recovers."
                ),
            }

    asyncio.run(exercise())


def test_local_mcp_marks_server_rejection_as_error_and_session_recovers():
    from mcp.shared.memory import create_connected_server_and_client_session

    get_calls = 0

    def respond(request):
        nonlocal get_calls
        body = json.loads(request.content)
        if "request" in body:
            if body["request"].get("operation") == "get":
                get_calls += 1
                if get_calls == 1:
                    return httpx.Response(200, json={"bindings": [{
                        "binding_id": "not-mine", "connector_id": "mine", "active": True,
                    }]})
            return httpx.Response(409, json={
                "error": "ConflictError",
                "message": "revision details must stay on the server",
            })
        if "continuity" in body:
            return httpx.Response(403, json={
                "error": "PermissionDeniedError",
                "message": "private backend diagnostic must not reach the model",
            })
        return httpx.Response(200, json={"items": []})

    client = _LocalAgentClient(
        "http://127.0.0.1:1", "token", transport=httpx.MockTransport(respond),
    )
    local = SimpleNamespace(
        connector_id="mine", default_scope=LOCAL_SCOPE, source_app="codex",
    )

    async def exercise():
        server = _create_server(client, "local", local)
        async with create_connected_server_and_client_session(server) as session:
            rejected = await session.call_tool("task_add", {
                "content": "progress", "task_id": "task-1",
                "binding_id": "not-mine", "event_id": "event-1",
            })
            assert rejected.isError
            detail = json.loads(rejected.content[0].text)
            assert detail == {
                "status": "rejected",
                "error": "http_403",
                "next_action": (
                    "Read the task and your active binding with task_manage get, then retry."
                ),
            }
            managed = await session.call_tool("task_manage", {
                "request": {"operation": "get", "task_id": "task-1"},
            })
            assert managed.isError
            assert json.loads(managed.content[0].text) == {
                "status": "rejected",
                "error": "http_409",
                "next_action": (
                    "Read the task state with task_manage get before retrying this operation."
                ),
            }
            assert not (await session.call_tool(
                "memory_search", {"query": "remembered"},
            )).isError

    try:
        asyncio.run(exercise())
    finally:
        client.close()


@pytest.mark.parametrize(("name", "arguments", "status", "action"), [
    (
        "memory_add", {"content": "remember"}, 400,
        "Correct the memory request fields, then retry.",
    ),
    (
        "memory_search", {"query": "remember"}, 400,
        "Correct the memory request fields, then retry.",
    ),
    (
        "memory_add", {"content": "remember"}, 429,
        "The memory service is rate limiting requests; wait before retrying.",
    ),
    (
        "memory_search", {"query": "remember"}, 429,
        "The memory service is rate limiting requests; wait before retrying.",
    ),
])
def test_memory_tool_rejections_do_not_refer_to_tasks(name, arguments, status, action):
    from mcp.shared.memory import create_connected_server_and_client_session

    def respond(_request):
        return httpx.Response(status, json={"message": "private backend detail"})

    client = _LocalAgentClient(
        "http://127.0.0.1:1", "token", transport=httpx.MockTransport(respond),
    )
    local = SimpleNamespace(
        connector_id="mine", default_scope=LOCAL_SCOPE, source_app="codex",
    )

    async def exercise():
        server = _create_server(client, "local", local)
        async with create_connected_server_and_client_session(server) as session:
            result = await session.call_tool(name, arguments)
            assert result.isError
            assert json.loads(result.content[0].text) == {
                "status": "rejected",
                "error": f"http_{status}",
                "next_action": action,
            }

    try:
        asyncio.run(exercise())
    finally:
        client.close()


def test_portal_http_marks_rejected_result_as_tool_error():
    from mcp.shared.memory import create_connected_server_and_client_session

    class RejectedClient:
        @staticmethod
        def call(_verb, _payload):
            return {"status": "rejected", "error": "http_403"}

    async def exercise():
        server = _create_server(RejectedClient(), "portal_http", None)
        async with create_connected_server_and_client_session(server) as session:
            result = await session.call_tool("memory_add", {"content": "remember"})
            assert result.isError
            assert json.loads(result.content[0].text) == {
                "status": "rejected",
                "error": "http_403",
                "next_action": (
                    "Check this installation's memory access, then retry."
                ),
            }

    asyncio.run(exercise())


def test_local_tools_map_to_existing_service_operations_without_mutating_arguments():
    memory_add = {"content": "remember this"}
    assert _local_tool_call("memory_add", memory_add, LOCAL_SCOPE) == (
        "add",
        {"content": "remember this", "scope": LOCAL_SCOPE},
    )
    assert memory_add == {"content": "remember this"}

    memory_search = {"query": "remember"}
    assert _local_tool_call("memory_search", memory_search, LOCAL_SCOPE) == (
        "search",
        {"query": "remember", "context": {"scope": LOCAL_SCOPE}},
    )
    assert memory_search == {"query": "remember"}

    assert _local_tool_call("task_add", {
        "content": "progress", "task_id": "task-1", "binding_id": "binding-1",
        "event_id": "event-1",
    }, LOCAL_SCOPE) == (
        "add",
        {
            "content": "progress",
            "continuity": {
                "task_id": "task-1", "binding_id": "binding-1", "event_id": "event-1",
            },
            "scope": LOCAL_SCOPE,
        },
    )
    assert _local_tool_call("task_search", {
        "task_id": "task-1", "query": "background", "top_k": 3,
    }, LOCAL_SCOPE) == (
        "search",
        {
            "task_id": "task-1", "query": "background", "top_k": 3,
            "context": {"scope": LOCAL_SCOPE},
        },
    )


def test_local_add_injects_installation_source():
    verb, result = _local_tool_call(
        "memory_add",
        {"content": "remember this"},
        LOCAL_SCOPE,
        local_source="codex",
    )

    assert verb == "add"
    assert result == {
        "content": "remember this",
        "scope": LOCAL_SCOPE,
        "system_metadata": {"source_app": "codex"},
    }


@pytest.mark.parametrize("task_request", [
    {"operation": "find", "query": "calculator", "top_k": 3},
    {"operation": "find", "context_id": "context-1"},
    {"operation": "get", "task_id": "task-1"},
    {
        "operation": "create", "request_id": "create-1",
        "title": "Calculator", "description": "Build the calculator",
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
def test_task_manage_keeps_only_operation_specific_fields(task_request):
    verb, payload = _local_tool_call("task_manage", {"request": task_request}, LOCAL_SCOPE)

    assert verb == "continuity_task"
    assert payload == {"request": task_request, "scope": LOCAL_SCOPE}


@pytest.mark.parametrize(("name", "arguments"), [
    ("memory_search", {"query": "wide search", "top_k": 101}),
    ("task_search", {"task_id": "task-1", "query": "wide search", "top_k": 101}),
])
def test_search_tools_preserve_existing_top_k_range(name, arguments):
    verb, payload = _local_tool_call(name, arguments, LOCAL_SCOPE)
    assert verb == "search"
    assert payload["top_k"] == 101


@pytest.mark.parametrize("duty", ["execution", ["diagnosis", "testing"]])
def test_task_search_forwards_duty_to_search(duty):
    verb, payload = _local_tool_call("task_search", {
        "task_id": "task-1", "query": "background", "duty": duty,
    }, LOCAL_SCOPE)

    assert verb == "search"
    assert payload == {
        "task_id": "task-1",
        "query": "background",
        "duty": duty,
        "context": {"scope": LOCAL_SCOPE},
    }


@pytest.mark.parametrize("duty", [1, ["execution", 2]])
def test_task_search_rejects_invalid_duty_shape(duty):
    schema = next(
        item for item in schemas_for("local", local_scope=LOCAL_SCOPE)
        if item["name"] == "task_search"
    )["parameters"]
    assert not Draft202012Validator(schema).is_valid({
        "task_id": "task-1", "query": "background", "duty": duty,
    })
    with pytest.raises(ValueError, match="duty"):
        _local_tool_call("task_search", {
            "task_id": "task-1", "query": "background", "duty": duty,
        }, LOCAL_SCOPE)


def test_task_find_keeps_the_service_top_k_limit():
    with pytest.raises(ValueError, match="between 1 and 100"):
        _local_tool_call("task_manage", {"request": {
            "operation": "find", "query": "calculator", "top_k": 101,
        }}, LOCAL_SCOPE)


@pytest.mark.parametrize(("name", "arguments", "field"), [
    ("memory_add", {"content": "x", "continuity": {}}, "continuity"),
    ("memory_add", {"content": "x", "task_id": "task-1"}, "task_id"),
    ("memory_add", {"content": "x", "scope": LOCAL_SCOPE}, "scope"),
    ("memory_search", {
        "query": "x", "context": {"scope": LOCAL_SCOPE},
    }, "context"),
    ("memory_search", {"query": "x", "task_id": "task-1"}, "task_id"),
    ("memory_search", {"query": "x", "duty": "execution"}, "duty"),
])
def test_local_general_tools_reject_task_and_injected_fields(name, arguments, field):
    with pytest.raises(ValueError, match=rf"{name}.*{field}"):
        _local_tool_call(name, arguments, LOCAL_SCOPE)


@pytest.mark.parametrize(("name", "arguments", "field"), [
    ("task_add", {"content": "x", "task_id": "t", "event_id": "e"}, "binding_id"),
    ("task_add", {
        "content": "x", "task_id": "t", "binding_id": " ", "event_id": "e",
    }, "binding_id"),
    ("task_add", {
        "content": 1, "task_id": "t", "binding_id": "b", "event_id": "e",
    }, "content"),
    ("task_search", {"query": "x"}, "task_id"),
    ("task_manage", {"request": {
        "operation": "get", "task_id": "t", "request_id": "r",
    }}, "request_id"),
    ("task_manage", {"request": {
        "operation": "bind", "request_id": "r", "task_id": "t",
        "expected_revision": 1,
    }}, "context_id"),
    ("task_manage", {"request": {
        "operation": "close", "request_id": "r", "task_id": "t",
        "expected_revision": 1, "binding_id": "b",
    }}, "reason"),
])
def test_local_task_tools_reject_incomplete_or_mixed_arguments(name, arguments, field):
    with pytest.raises(ValueError, match=rf"invalid_arguments: {name}.*{field}"):
        _local_tool_call(name, arguments, LOCAL_SCOPE, local_source="codex")


@pytest.mark.parametrize(("name", "arguments"), [
    (
        "task_add",
        {"content": "progress", "task_id": "task-1", "event_id": "event-1"},
    ),
    ("task_search", {"query": "task background"}),
    ("memory_add", {"content": "progress", "continuity": {}}),
])
def test_invalid_local_memory_or_task_call_never_reaches_the_backend(name, arguments):
    client = FakeClient()
    local = SimpleNamespace(
        connector_id="mine", default_scope=LOCAL_SCOPE, source_app="codex",
    )
    with pytest.raises(ValueError, match="invalid_arguments"):
        asyncio.run(_dispatch_tool(
            name,
            arguments,
            client,
            "local",
            local,
        ))
    assert client.calls == []


def test_local_task_dispatch_maps_and_preserves_write_receipt():
    receipt = {
        "status": "partial", "operation_id": "op-1",
        "refs": [{"unit_id": "u1"}], "retry_action": "retry_original_write",
    }

    class ReceiptClient:
        def __init__(self):
            self.calls = []

        def call(self, verb, payload):
            self.calls.append((verb, payload))
            if verb == "continuity_task":
                return {"bindings": [{
                    "binding_id": "binding-1", "connector_id": "mine", "active": True,
                }]}
            return receipt

    client = ReceiptClient()
    local = SimpleNamespace(
        connector_id="mine", default_scope=LOCAL_SCOPE, source_app="codex",
    )
    result = asyncio.run(_dispatch_tool(
        "task_add",
        {
            "content": "progress", "task_id": "task-1",
            "binding_id": "binding-1", "event_id": "event-1",
        },
        client,
        "local",
        local,
    ))

    assert result == receipt
    assert client.calls == [
        ("continuity_task", {
            "scope": LOCAL_SCOPE,
            "request": {"operation": "get", "task_id": "task-1"},
        }),
        (
        "add",
        {
            "content": "progress",
            "continuity": {
                "task_id": "task-1", "binding_id": "binding-1", "event_id": "event-1",
            },
            "scope": LOCAL_SCOPE,
            "system_metadata": {"source_app": "codex"},
        },
        ),
    ]


def test_local_scope_is_injected_for_task_management():
    verb, payload = _local_tool_call(
        "task_manage", {"request": {"operation": "get", "task_id": "task-1"}}, LOCAL_SCOPE,
    )
    assert verb == "continuity_task"
    assert payload["scope"] == LOCAL_SCOPE


@pytest.mark.parametrize("name", [
    "agent_memory_continuity_relation",
    "agent_memory_continuity_recover",
])
def test_local_does_not_expose_relation_or_recovery(name):
    with pytest.raises(ValueError, match="unknown tool"):
        _local_tool_call(name, {}, LOCAL_SCOPE)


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
    assert {"memory_add", "memory_search", "task_add", "task_search", "task_manage"} <= local
    assert not {
        "agent_memory_add", "agent_memory_search", "agent_memory_continuity_task",
    } & local
    assert remote == {schema["name"] for schema in tool_schemas()}


def test_local_and_portal_http_share_the_five_core_tool_schemas():
    local = schemas_for("local", local_scope=LOCAL_SCOPE)
    portal = schemas_for("portal_http")
    assert portal == local
    assert {schema["name"] for schema in portal} == {
        "memory_add", "memory_search", "task_add", "task_search", "task_manage",
    }


def test_core_search_schemas_declare_service_defaults():
    schemas = {item["name"]: item for item in schemas_for("portal_http")}
    for name in ("memory_search", "task_search"):
        top_k = schemas[name]["parameters"]["properties"]["top_k"]
        assert top_k["default"] == 10
        assert top_k["description"] == "Maximum number of results; defaults to 10."
    request = schemas["task_manage"]["parameters"]["properties"]["request"]
    task_top_k = request["properties"]["top_k"]
    assert task_top_k["default"] == 5
    assert task_top_k["description"] == "Maximum number of results; defaults to 5."
    find_rule = next(
        rule for rule in request["allOf"]
        if rule["if"]["properties"]["operation"]["const"] == "find"
    )
    assert "top_k" not in find_rule["then"]["properties"]
    assert _core_tool_call("memory_search", {"query": "x"})[1] == {"query": "x"}
    assert _core_tool_call("task_search", {"task_id": "t", "query": "x"})[1] == {
        "task_id": "t", "query": "x",
    }
    _, payload = _core_tool_call(
        "task_manage", {"request": {"operation": "find", "query": "x"}},
    )
    assert payload == {"request": {"operation": "find", "query": "x"}}


def test_remote_dispatch_keeps_existing_names_and_payload():
    client = FakeClient()
    arguments = {"request": {"operation": "bind", "connector_id": "mine"}}
    asyncio.run(_dispatch_tool(
        "agent_memory_continuity_task", arguments, client, "remote", None,
    ))
    assert client.calls == [("continuity_task", arguments)]


@pytest.mark.parametrize(("name", "arguments", "verb", "payload"), [
    ("memory_add", {"content": "remember"}, "add", {"content": "remember"}),
    (
        "memory_search", {"query": "remember", "top_k": 3}, "search",
        {"query": "remember", "top_k": 3},
    ),
    (
        "task_add",
        {"content": "progress", "task_id": "task-1", "binding_id": "b1", "event_id": "e1"},
        "add",
        {"content": "progress", "continuity": {
            "task_id": "task-1", "binding_id": "b1", "event_id": "e1",
        }},
    ),
    (
        "task_search",
        {"task_id": "task-1", "query": "next", "top_k": 3, "duty": ["execution"]},
        "search",
        {"task_id": "task-1", "query": "next", "top_k": 3, "duty": ["execution"]},
    ),
    (
        "task_manage", {"request": {"operation": "get", "task_id": "task-1"}},
        "continuity_task", {"request": {"operation": "get", "task_id": "task-1"}},
    ),
])
def test_portal_http_dispatch_uses_the_shared_core_translation(
    name, arguments, verb, payload,
):
    client = FakeClient()
    asyncio.run(_dispatch_tool(name, arguments, client, "portal_http", None))
    assert client.calls == [(verb, payload)]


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
