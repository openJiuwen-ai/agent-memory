"""Task memory through authenticated HTTP and SDK Portal browser sessions."""

import asyncio
import json
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from http.server import ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jiuwen_memory.api import (
    PERSONAL_OPERATOR_VIEW,
    BatchWriteItem,
    ContinuityWrite,
    Scope,
    TaskRequest,
    assemble_runtime,
    internal_context,
    new_request_context,
)
from jiuwen_memory.common.security.types import Role
from jiuwen_memory.common.type_def.continuity import MemoryRef
from jiuwen_memory.config import Config
from jiuwen_memory.control import SpaceSpec
from jiuwen_memory_adapter.continuity.client import ContinuityClient
from jiuwen_memory_adapter.continuity.mcp import _create_server, _dispatch_tool
from jiuwen_memory_entry.core.profiles import Config as ServerConfig
from jiuwen_memory_entry.http_server.__main__ import HttpServer
from jiuwen_memory_entry.local.hooks import CaptureRequest, HookService, InstallPolicy
from jiuwen_memory_entry.local.turns import TurnKey, TurnStore
from jiuwen_memory_entry.portal.hosting import start_portal
from jiuwen_memory_entry.portal.shared import SharedPortalHandle, SharedPortalLocation
from jiuwen_memory_entry.portal.task_memory import read_task_memory
from tests.integration.portal.test_document_portal import Browser, requires_shared_portal
from tests.integration.portal.test_shared_sdk_portal import sdk_config
from tests.support.observed_config import ObservedConfig
from tests.support.scoped_authenticator import ScopedAuthenticator

pytestmark = pytest.mark.integration
SPACE = Scope(org="demo", space="role-project")
OWNER = Scope(org="demo", user="owner")


@pytest.fixture
def tasks_runtime_state(tmp_path):
    config_data = sdk_config(tmp_path)
    config_data["globals"]["continuity_connectors"] = {
        "codex": {
            "actor": asdict(OWNER),
            "projects": [SPACE.space],
            "enabled": True,
            "source_app": "codex",
        },
    }
    config = ObservedConfig(config_data)
    runtime = assemble_runtime(config=config)
    assert config.context_value is not None
    connectors = config.context_value.globals["continuity_connectors"]
    security = internal_context(ScopedAuthenticator(OWNER, role=Role.ROOT))
    try:
        yield runtime, security, connectors
    finally:
        runtime.close()


@pytest.fixture
def tasks_runtime(tasks_runtime_state):
    runtime, security, _ = tasks_runtime_state
    yield runtime, security


def create_tasks(api, security):
    task = api.continuity_task(
        SPACE, TaskRequest("create", "calculator", title="Web Calculator",
                           description="Calculator handoff"),
        security=security,
    )
    task_id = task["task_id"]
    bind = api.continuity_task(
        SPACE, TaskRequest(
            "bind", "bind", task_id, task["revision"], connector_id="codex", context_id="c1",
        ),
        security=security,
    )
    binding = bind["task"]["bindings"][0]["binding_id"]
    for index in range(2):
        unit, = api.add(
            f"Verify keyboard support {index}", SPACE, security=security,
            continuity=ContinuityWrite(task_id, binding, str(index)),
        )
        assert unit.system_metadata["source_app"] == "codex"
    unit, = api.add("Record validation passed", SPACE, security=security)
    closed = api.continuity_task(
        SPACE,
        TaskRequest("create", "done", title="Previous task", background=[MemoryRef.of(unit)]),
        security=security,
    )
    api.continuity_task(
        SPACE, TaskRequest("close", "close", closed["task_id"], closed["revision"]),
        security=security,
    )
    return task_id, closed["task_id"]


def test_swarm_final_capture_updates_registry_and_portal_completed_filter(tasks_runtime, tmp_path):
    runtime, security = tasks_runtime
    api = runtime.api
    api.create_space(SpaceSpec(org=SPACE.org, space=SPACE.space), security=security)
    task = api.continuity_task(
        SPACE, TaskRequest("create", "complete-article", title="智能家居系列文章"),
        security=security,
    )
    task_id = task["task_id"]
    bound = api.continuity_task(
        SPACE, TaskRequest("bind", "article-session", task_id, task["revision"],
                           connector_id="codex", context_id="article-session"),
        security=security,
    )
    binding = bound["task"]["bindings"][0]["binding_id"]
    key = TurnKey("codex", SPACE.space, "article-session", "final-turn")
    policy = InstallPolicy(
        "codex", "codex", "task", SPACE.space, (SPACE.space,), SPACE.org, OWNER,
        host="jiuwenswarm",
    )
    portal_binding = SimpleNamespace(org=SPACE.org, space=SPACE.space)

    def catalog(state):
        return read_task_memory(
            api, "task_memory_catalog", {"state": state}, security, portal_binding,
        )

    with ExitStack() as stack:
        store = TurnStore(tmp_path / "completion-turns.db")
        stack.callback(store.close)
        service = HookService(api, store, policy)
        store.put_pending(key, task_id, binding, "该任务已完成")
        queued = service.complete_swarm_task(
            security,
            SPACE.space,
            key.host_session_id,
            task_id,
            key.turn_id,
            "用户确认全部文章已交付",
        )
        assert queued["status"] == "completion_pending"
        assert catalog("open")["tasks"]["count"] == 1
        result = service.capture(
            security,
            CaptureRequest(
                key.host_session_id,
                key.turn_id,
                "该任务已完成",
                "四篇文章已交付",
                project=SPACE.space,
            ),
        )
        assert result.status == "committed", result

    saved = api.continuity_read_task_records(SPACE, task_id, security=security)
    assert saved.task.state == "closed"
    assert any("四篇文章已交付" in record.content for record in saved.records)
    assert catalog("open")["tasks"]["count"] == 0
    completed = catalog("closed")
    assert completed["status_counts"] == {"all": 1, "open": 0, "closed": 1}
    assert completed["tasks"]["items"][0]["task_id"] == task_id
    assert api.continuity_task(
        SPACE, TaskRequest("find", connector_id="codex", context_id=key.host_session_id),
        security=security,
    )["tasks"] == []


def test_local_mcp_saves_final_result_before_close_and_updates_portal(tasks_runtime):
    runtime, security = tasks_runtime
    task_id, _closed_id = create_tasks(runtime.api, security)
    local_scope = {"org": SPACE.org, "space": SPACE.space}
    local = SimpleNamespace(
        connector_id="codex", default_scope=local_scope, source_app="codex",
    )
    with http_portal(runtime) as origin:
        client = ContinuityClient(origin, "test-installation", trust_env=False)
        try:
            current = client.call("continuity_task", {
                "scope": local_scope, "request": {"operation": "get", "task_id": task_id},
            })
            binding_id = current["bindings"][0]["binding_id"]
            before_records = len(
                runtime.api.continuity_read_task_records(
                    SPACE, task_id, security=security,
                ).records
            )
            before_units = runtime.api.list(SPACE, security=security).count
            with pytest.raises(ValueError, match="invalid_binding"):
                asyncio.run(_dispatch_tool("task_add", {
                    "content": "This must not fall back to ordinary memory",
                    "task_id": task_id,
                    "binding_id": "not-my-binding",
                    "event_id": "rejected",
                }, client, "local", local))
            assert len(runtime.api.continuity_read_task_records(
                SPACE, task_id, security=security,
            ).records) == before_records
            assert runtime.api.list(SPACE, security=security).count == before_units

            saved = asyncio.run(_dispatch_tool("task_add", {
                "content": "All calculator deliverables verified and delivered",
                "task_id": task_id,
                "binding_id": binding_id,
                "event_id": "final",
            }, client, "local", local))
            assert "error" not in saved, saved
            records = runtime.api.continuity_read_task_records(SPACE, task_id, security=security)
            assert records.task.state == "open"
            assert any(
                "All calculator deliverables" in record.content for record in records.records
            )
            latest = client.call("continuity_task", {
                "scope": local_scope, "request": {"operation": "get", "task_id": task_id},
            })
            assert latest["revision"] > current["revision"]
            close = {"request": {
                "operation": "close", "request_id": "close-final", "task_id": task_id,
                "binding_id": binding_id, "expected_revision": latest["revision"],
                "reason": "All deliverables verified",
            }}
            closed = asyncio.run(_dispatch_tool(
                "task_manage", close, client, "local", local,
            ))
            assert closed["task"]["state"] == "closed", closed
            replayed = asyncio.run(_dispatch_tool(
                "task_manage", close, client, "local", local,
            ))
            assert replayed["revision"] == closed["revision"]
        finally:
            client.close()

    catalog = read_task_memory(runtime.api, "task_memory_catalog", {"state": "closed"}, security,
                               SimpleNamespace(org=SPACE.org, space=SPACE.space))
    assert catalog["status_counts"] == {"all": 2, "open": 0, "closed": 2}
    assert task_id in {task["task_id"] for task in catalog["tasks"]["items"]}


def test_local_mcp_rejects_bad_binding_and_same_session_can_write(tasks_runtime):
    from mcp.shared.memory import create_connected_server_and_client_session

    runtime, security = tasks_runtime
    task_id, _closed_id = create_tasks(runtime.api, security)
    local_scope = {"org": SPACE.org, "space": SPACE.space}
    local = SimpleNamespace(
        connector_id="codex", default_scope=local_scope, source_app="codex",
    )
    with http_portal(runtime) as origin:
        client = ContinuityClient(origin, "test-installation", trust_env=False)
        try:
            current = client.call("continuity_task", {
                "scope": local_scope,
                "request": {"operation": "get", "task_id": task_id},
            })
            binding_id = current["bindings"][0]["binding_id"]
            before_records = len(runtime.api.continuity_read_task_records(
                SPACE, task_id, security=security,
            ).records)
            before_units = runtime.api.list(SPACE, security=security).count

            async def exercise():
                server = _create_server(client, "local", local)
                async with create_connected_server_and_client_session(server) as session:
                    rejected = await session.call_tool("task_add", {
                        "content": "invalid binding must not be saved",
                        "task_id": task_id,
                        "binding_id": "not-my-binding",
                        "event_id": "rejected-binding",
                    })
                    assert rejected.isError
                    if rejected.isError:
                        assert len(runtime.api.continuity_read_task_records(
                            SPACE, task_id, security=security,
                        ).records) == before_records
                        assert runtime.api.list(SPACE, security=security).count == before_units
                    saved = await session.call_tool("task_add", {
                        "content": "valid binding progress",
                        "task_id": task_id,
                        "binding_id": binding_id,
                        "event_id": "accepted-binding",
                    })
                    assert not saved.isError

            asyncio.run(exercise())
            records = runtime.api.continuity_read_task_records(
                SPACE, task_id, security=security,
            )
            assert len(records.records) == before_records + 1
            assert any("valid binding progress" in record.content for record in records.records)
        finally:
            client.close()


def test_local_mcp_task_add_recovers_lookup_failure_with_same_event(tasks_runtime):
    from mcp.shared.memory import create_connected_server_and_client_session

    runtime, security = tasks_runtime
    task_id, _closed_id = create_tasks(runtime.api, security)
    local_scope = {"org": SPACE.org, "space": SPACE.space}
    local = SimpleNamespace(
        connector_id="codex", default_scope=local_scope, source_app="codex",
    )
    with http_portal(runtime) as origin:
        client = ContinuityClient(origin, "test-installation", trust_env=False)
        try:
            current = client.call("continuity_task", {
                "scope": local_scope,
                "request": {"operation": "get", "task_id": task_id},
            })
            binding_id = current["bindings"][0]["binding_id"]
            before_records = len(runtime.api.continuity_read_task_records(
                SPACE, task_id, security=security,
            ).records)
            before_units = runtime.api.list(SPACE, security=security).count

            original_call = client.call
            lookup_failed = False

            def fail_first_lookup(verb, payload):
                nonlocal lookup_failed
                request = payload.get("request", {})
                if (
                    verb == "continuity_task"
                    and request.get("operation") == "get"
                    and not lookup_failed
                ):
                    lookup_failed = True
                    return {"status": "unknown", "error": "http_503"}
                return original_call(verb, payload)

            client.call = fail_first_lookup
            arguments = {
                "content": "recover task progress after lookup outage",
                "task_id": task_id,
                "binding_id": binding_id,
                "event_id": "lookup-recovery-event",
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
                    assert len(runtime.api.continuity_read_task_records(
                        SPACE, task_id, security=security,
                    ).records) == before_records
                    assert runtime.api.list(SPACE, security=security).count == before_units

                    saved = await session.call_tool("task_add", arguments)
                    assert not saved.isError
                    assert not (await session.call_tool("task_add", arguments)).isError

            asyncio.run(exercise())
            records = runtime.api.continuity_read_task_records(
                SPACE, task_id, security=security,
            ).records
            assert len(records) == before_records + 1
            assert sum(
                record.content == arguments["content"] for record in records
            ) == 1
        finally:
            client.close()


def test_task_add_retry_after_response_loss_is_idempotent(tasks_runtime):
    from mcp.shared.memory import create_connected_server_and_client_session

    runtime, security = tasks_runtime
    task_id, _closed_id = create_tasks(runtime.api, security)
    local_scope = {"org": SPACE.org, "space": SPACE.space}
    local = SimpleNamespace(
        connector_id="codex", default_scope=local_scope, source_app="codex",
    )
    with http_portal(runtime) as origin:
        client = ContinuityClient(origin, "test-installation", trust_env=False)
        try:
            current = client.call("continuity_task", {
                "scope": local_scope,
                "request": {"operation": "get", "task_id": task_id},
            })
            binding_id = current["bindings"][0]["binding_id"]
            before_background = len(current["background"])
            before_records = len(runtime.api.continuity_read_task_records(
                SPACE, task_id, security=security,
            ).records)
            before_units = runtime.api.list(SPACE, security=security).count
            original_call = client.call
            response_lost = False

            def lose_first_response(verb, payload):
                nonlocal response_lost
                result = original_call(verb, payload)
                task_write = verb == "add" and "continuity" in payload
                if task_write and not response_lost:
                    response_lost = True
                    return {"status": "unknown", "error": "transport_unavailable"}
                return result

            client.call = lose_first_response
            arguments = {
                "content": "reconcile task progress exactly once",
                "task_id": task_id,
                "binding_id": binding_id,
                "event_id": "unknown-reconciles-on-retry",
            }

            async def exercise():
                server = _create_server(client, "local", local)
                async with create_connected_server_and_client_session(server) as session:
                    first = await session.call_tool("task_add", arguments)
                    assert not first.isError
                    unknown = json.loads(first.content[0].text)
                    assert unknown["status"] == "unknown"
                    assert unknown["error"] == "transport_unavailable"

                    recovered = await session.call_tool("task_add", arguments)
                    assert not recovered.isError
                    saved = json.loads(recovered.content[0].text)
                    assert isinstance(saved, list)
                    assert len(saved) == 1
                    assert not (await session.call_tool("task_add", arguments)).isError

            asyncio.run(exercise())
            records = runtime.api.continuity_read_task_records(
                SPACE, task_id, security=security,
            ).records
            latest = client.call("continuity_task", {
                "scope": local_scope,
                "request": {"operation": "get", "task_id": task_id},
            })
            assert len(latest["background"]) == before_background + 1
            assert len(records) == before_records + 1
            assert runtime.api.list(SPACE, security=security).count == before_units + 1
            assert sum(
                record.content == arguments["content"] for record in records
            ) == 1
        finally:
            client.close()


def test_local_mcp_create_parent_and_search_with_duty(tasks_runtime):
    from mcp.shared.memory import create_connected_server_and_client_session

    runtime, security = tasks_runtime
    task_id, _closed_id = create_tasks(runtime.api, security)
    local_scope = {"org": SPACE.org, "space": SPACE.space}
    local = SimpleNamespace(
        connector_id="codex", default_scope=local_scope, source_app="codex",
    )
    with http_portal(runtime) as origin:
        client = ContinuityClient(origin, "test-installation", trust_env=False)
        try:
            async def exercise():
                server = _create_server(client, "local", local)
                async with create_connected_server_and_client_session(server) as session:
                    created = await session.call_tool("task_manage", {"request": {
                        "operation": "create",
                        "request_id": "child-create",
                        "title": "Verify keyboard layout",
                        "description": "Child work under the calculator task",
                        "parent_task_id": task_id,
                    }})
                    assert not created.isError
                    created_detail = json.loads(created.content[0].text)
                    assert created_detail["task"]["parent_task_id"] == task_id

                    searched = await session.call_tool("task_search", {
                        "task_id": task_id,
                        "query": "validation evidence",
                        "duty": ["execution"],
                    })
                    assert not searched.isError
                    search_detail = json.loads(searched.content[0].text)
                    assert "error" not in search_detail
                    assert "items" in search_detail
                    duty = search_detail.get("meta", {}).get("duty")
                    if duty is None:
                        duty = search_detail.get("view_meta", {}).get("duty")
                    assert duty == ["execution"]

            asyncio.run(exercise())
        finally:
            client.close()


def test_operator_task_memory_aggregates_all_spaces(tasks_runtime):
    runtime, security = tasks_runtime
    runtime.api.create_space(SpaceSpec(org=SPACE.org, space=SPACE.space), security=security)
    create_tasks(runtime.api, security)
    other = Scope(org=SPACE.org, space="operator-other")
    runtime.api.create_space(SpaceSpec(org=other.org, space=other.space), security=security)
    other_task = runtime.api.continuity_task(
        other, TaskRequest("create", "other", title="Other calculator"),
        security=security,
    )
    operator = new_request_context(
        security.auth, surface=security.surface, peer=security.peer,
        request_id=security.request_id,
        attributes={PERSONAL_OPERATOR_VIEW: "true"},
    )

    catalog = read_task_memory(
        runtime.api, "task_memory_catalog", {}, operator, None,
    )
    assert catalog["available"] is True
    assert catalog["tasks"]["count"] == 3
    assert {task["space"] for task in catalog["tasks"]["items"]} == {
        SPACE.space, other.space,
    }

    records = read_task_memory(
        runtime.api, "task_memory_records", {
            "task_id": other_task["task_id"], "space": other.space,
        },
        operator, None,
    )
    assert records["task"]["task_id"] == other_task["task_id"]


def test_task_records_keep_history_after_connector_is_removed(tasks_runtime_state):
    runtime, security, connectors = tasks_runtime_state
    connector = "hermes-0123456789abcdef"
    connectors[connector] = {
        "actor": asdict(OWNER),
        "projects": [SPACE.space],
        "enabled": True,
    }
    task = runtime.api.continuity_task(
        SPACE, TaskRequest("create", "disconnected-history", title="Calculator history"),
        security=security,
    )
    binding_ids = {}
    for name in ("codex", connector):
        task = runtime.api.continuity_task(
            SPACE,
            TaskRequest(
                "bind", f"bind-{name}", task["task_id"], task["revision"],
                connector_id=name, context_id=f"context-{name}",
            ),
            security=security,
        )
        binding_ids[name] = task["task"]["bindings"][-1]["binding_id"]
    for name, content in (
        ("codex", "Codex background"),
        (connector, "Hermes background"),
    ):
        runtime.api.add(
            content,
            SPACE,
            security=security,
            continuity=ContinuityWrite(task["task_id"], binding_ids[name], content),
        )

    connectors.pop(connector)
    operator = new_request_context(
        security.auth,
        surface=security.surface,
        peer=security.peer,
        request_id=security.request_id,
        attributes={PERSONAL_OPERATOR_VIEW: "true"},
    )
    records = read_task_memory(
        runtime.api,
        "task_memory_records",
        {"task_id": task["task_id"], "space": SPACE.space},
        operator,
        None,
    )

    assert records["memory_count"] == 2
    assert records["source_count"] == 2
    assert {item["source"]["label"] for item in records["items"]} == {"Codex", "Hermes"}


def test_continuity_batch_add_uses_connector_source_app(tasks_runtime):
    runtime, security = tasks_runtime
    task = runtime.api.continuity_task(
        SPACE, TaskRequest("create", "batch-source", title="Batch source"),
        security=security,
    )
    bind = runtime.api.continuity_task(
        SPACE,
        TaskRequest(
            "bind", "batch-bind", task["task_id"], task["revision"],
            connector_id="codex", context_id="batch-context",
        ),
        security=security,
    )
    binding_id = bind["task"]["bindings"][0]["binding_id"]

    result = runtime.api.batch_add(
        [BatchWriteItem(
            content="Batch continuity memory",
            scope=SPACE,
            continuity=ContinuityWrite(task["task_id"], binding_id, "batch-event"),
        )],
        SPACE,
        security=security,
    )

    assert not result.outcomes[0].error
    assert result.outcomes[0].units[0].system_metadata["source_app"] == "codex"


@pytest.mark.parametrize("batch", [False, True])
def test_continuity_source_attribution_does_not_change_event_identity(tasks_runtime, batch):
    runtime, security = tasks_runtime
    task = runtime.api.continuity_task(
        SPACE, TaskRequest("create", "retry-source", title="Retry source"),
        security=security,
    )
    bind = runtime.api.continuity_task(
        SPACE,
        TaskRequest(
            "bind", "retry-bind", task["task_id"], task["revision"],
            connector_id="codex", context_id="retry-context",
        ),
        security=security,
    )
    binding_id = bind["task"]["bindings"][0]["binding_id"]
    continuity = ContinuityWrite(task["task_id"], binding_id, "retry-event")

    def write():
        if batch:
            result = runtime.api.batch_add(
                [BatchWriteItem(content="Retry memory", scope=SPACE, continuity=continuity)],
                SPACE,
                security=security,
            )
            assert not result.outcomes[0].error
            return result.outcomes[0].units
        return runtime.api.add("Retry memory", SPACE, security=security, continuity=continuity)

    first = write()
    second = write()

    assert [unit.id for unit in second] == [unit.id for unit in first]
    assert second[0].system_metadata["source_app"] == "codex"


@contextmanager
def http_portal(runtime):
    host = HttpServer(
        ServerConfig(settings={"http": {"portal_task_space": SPACE.space}}), runtime,
        SimpleNamespace(authenticator=ScopedAuthenticator(OWNER, role=Role.ROOT)),
    )
    host.portal_enabled = True
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), host.handler_cls())
    thread = Thread(target=httpd.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


def check_task_views(browser, task_id, closed_id):
    status, page = browser.call("task_memory_catalog", {})
    assert status == 200, page
    assert page["status_counts"] == {"all": 2, "open": 1, "closed": 1}
    assert page["tasks"]["count"] == 2
    status, page = browser.call("task_memory_catalog", {"state": "closed", "query": closed_id})
    assert status == 200
    assert [task["task_id"] for task in page["tasks"]["items"]] == [closed_id]

    status, page = browser.call(
        "task_memory_catalog", {"query": "keyboard", "search_records": True, "limit": 1},
    )
    assert status == 200
    assert page["tasks"]["count"] == 0 and page["record_hits"]["count"] == 2
    newest = page["record_hits"]["items"][0]
    cursor = page["record_hits"]["next_cursor"]
    status, page = browser.call(
        "task_memory_catalog",
        {"query": "keyboard", "search_records": True, "limit": 1, "record_cursor": cursor},
    )
    assert status == 200
    target = page["record_hits"]["items"][0]
    assert target["task_id"] == task_id
    with_focus = {"task_id": task_id, "limit": 1, "focus_record_key": target["record_key"]}
    status, page = browser.call("task_memory_records", with_focus)
    assert status == 200
    assert page["items"][0]["record_key"] == target["record_key"]
    assert page["source_count"] == 1 and page["memory_count"] == 2
    assert page["source_facets"] == [{"key": "Codex", "label": "Codex", "count": 2}]
    assert "content" not in page["items"][0]
    status, second = browser.call(
        "task_memory_records", {**with_focus, "focus_record_key": newest["record_key"]},
    )
    assert status == 200 and second["start"] == 1
    assert second["items"][0]["record_key"] == newest["record_key"]

    detail = {"task_id": task_id, "record_key": target["record_key"]}
    status, record = browser.call("task_memory_record", detail)
    assert status == 200 and "Verify keyboard support" in record["content"]
    status, _ = browser.call("task_memory_record", {**detail, "task_id": closed_id})
    assert status == 404
    status, _ = browser.call("task_memory_catalog", {"scope": asdict(SPACE)})
    assert status == 400
    status, _ = browser.call("continuity_task", {"operation": "close"})
    assert status == 404


def test_task_memory_http_browser_session(tasks_runtime):
    import httpx

    runtime, security = tasks_runtime
    task_id, closed_id = create_tasks(runtime.api, security)
    with http_portal(runtime) as origin, httpx.Client(base_url=origin, trust_env=False) as client:
        assert client.post("/v1/task_memory_catalog", json={}).status_code == 404
        assert client.post("/v1/task_memory_catalog", json={}, headers={
            "Origin": origin, "X-Memory-Portal-Browser": "1",
        }).status_code == 401
        response = client.post("/portal/api/launch", json={}, headers={"Origin": origin})
        assert response.status_code == 200, response.text
        browser = Browser(response.json()["portal_url"])
        assert "X-Memory-Portal-Session" in browser.headers
        second_launch = client.post(
            "/portal/api/launch", json={}, headers={"Origin": origin},
        )
        assert second_launch.status_code == 200
        second = Browser(second_launch.json()["portal_url"], opener=browser.opener)
        assert second.headers != browser.headers
        assert second.call("task_memory_catalog", {})[1]["status_counts"]["all"] == 2
        assert browser.call("task_memory_catalog", {}, origin="https://invalid.example")[0] == 404
        assert client.get("/portal/task_memory.js").status_code == 200
        check_task_views(browser, task_id, closed_id)
        browser.headers.clear()
        assert browser.call("task_memory_catalog", {})[0] == 401


def test_task_memory_sdk_browser_session(tasks_runtime):
    runtime, security = tasks_runtime
    task_id, closed_id = create_tasks(runtime.api, security)
    handle = start_portal(runtime, security_provider=lambda: security)
    try:
        unbound = Browser(handle.launch_url(write_scope=SPACE))
        assert unbound.call("task_memory_catalog", {}) == (
            200, {"available": False, "reason": "space_unbound"},
        )
        browser = Browser(handle.launch_url(task_space=SPACE.space), opener=unbound.opener)
        other = Scope(org=SPACE.org, space="other-space")
        other_task = runtime.api.continuity_task(
            other, TaskRequest("create", "other", title="Other task"), security=security,
        )
        second = Browser(handle.launch_url(task_space=other.space), opener=browser.opener)
        status, page = second.call("task_memory_catalog", {})
        assert status == 200
        assert [item["task_id"] for item in page["tasks"]["items"]] == [other_task["task_id"]]
        check_task_views(browser, task_id, closed_id)
    finally:
        handle.close()


def test_task_memory_exact_reads_bypass_bulk_budgets(tasks_runtime, monkeypatch):
    from jiuwen_memory.control.continuity_impl import task_memory

    runtime, security = tasks_runtime
    api = runtime.api
    task_id, closed_id = create_tasks(api, security)
    key = api.continuity_read_task_records(SPACE, task_id, security=security).records[0].key
    for index in range(499):
        api.continuity_task(
            SPACE, TaskRequest("create", f"other-{index}", title=f"Other task {index}"),
            security=security,
        )
    monkeypatch.setattr(task_memory, "_MAX_REFERENCES", 1)
    handle = start_portal(runtime, security_provider=lambda: security)
    try:
        browser = Browser(handle.launch_url(task_space=SPACE.space))
        status, data = browser.call("task_memory_catalog", {"query": task_id})
        assert status == 200
        assert [task["task_id"] for task in data["tasks"]["items"]] == [task_id]
        assert data["status_counts"] is None
        status, data = browser.call("task_memory_catalog", {"query": task_id, "state": "closed"})
        assert status == 200 and not data["tasks"]["items"]
        status, data = browser.call("task_memory_catalog", {})
        assert status == 200 and data["reason"] == "catalog_budget_exceeded"
        assert data["status_counts"] is None and not data["tasks"]["items"]
        status, data = browser.call("task_memory_records", {"task_id": task_id})
        assert status == 422 and data["error"] == "TaskMemoryBudgetError"
        status, data = browser.call("task_memory_record", {"task_id": task_id, "record_key": key})
        assert status == 200 and data["content"].startswith("Verify keyboard support")
        assert browser.call(
            "task_memory_record", {"task_id": closed_id, "record_key": key},
        )[0] == 404
    finally:
        handle.close()


def test_task_catalog_reads_summaries_and_preserves_them_at_search_limit(
    tasks_runtime, monkeypatch,
):
    from jiuwen_memory_entry.portal import task_memory

    runtime, security = tasks_runtime
    task_id, _ = create_tasks(runtime.api, security)
    read = Mock(wraps=runtime.api.continuity_read_task_records)
    monkeypatch.setattr(runtime.api, "continuity_read_task_records", read)
    monkeypatch.setattr(task_memory, "_MAX_SEARCH_RECORDS", 1)
    with http_portal(runtime) as origin:
        import httpx

        with httpx.Client(base_url=origin, trust_env=False) as client:
            launch = client.post("/portal/api/launch", json={}, headers={"Origin": origin})
        browser = Browser(launch.json()["portal_url"])
        status, page = browser.call("task_memory_catalog", {"limit": 1})
        assert status == 200 and page["tasks"]["count"] == 2
        status, page = browser.call(
            "task_memory_catalog", {"limit": 1, "task_cursor": page["tasks"]["next_cursor"]},
        )
        assert status == 200 and page["tasks"]["start"] == 1
        query = {"query": "calculator", "state": "open"}
        status, page = browser.call("task_memory_catalog", query)
        assert status == 200 and [item["task_id"] for item in page["tasks"]["items"]] == [task_id]
        read.assert_not_called()
        status, page = browser.call("task_memory_catalog", {**query, "search_records": True})
        assert status == 200 and page["reason"] == "record_search_budget_exceeded"
        assert [item["task_id"] for item in page["tasks"]["items"]] == [task_id]
        assert page["record_hits"]["count"] == 0
        read.assert_called_once_with(SPACE, task_id, security=read.call_args.kwargs["security"])


@requires_shared_portal
def test_task_memory_shared_sdk_browser_session(tasks_runtime, tmp_path):
    runtime, security = tasks_runtime
    task_id, closed_id = create_tasks(runtime.api, security)
    location = SharedPortalLocation((str(tmp_path / "docs"), str(tmp_path / "index.db")))
    peer_dir = tmp_path / "peer"
    peer_dir.mkdir()
    peer = assemble_runtime(config=Config.from_dict(sdk_config(peer_dir)))
    with ExitStack() as stack:
        stack.callback(peer.close)
        handle = SharedPortalHandle(runtime, lambda: security, location, "task-test", port=0)
        stack.callback(handle.close)
        backup = SharedPortalHandle(peer, lambda: security, location, "task-peer", port=0)
        stack.callback(backup.close)
        browser = Browser(handle.launch_url(task_space=SPACE.space))
        peer_browser = Browser(backup.launch_url(task_space=SPACE.space), opener=browser.opener)
        check_task_views(browser, task_id, closed_id)
        assert peer_browser.call("task_memory_catalog", {})[1]["status_counts"]["all"] == 0
        handle.close()
        assert browser.call("task_memory_catalog", {})[0] == 401
        assert peer_browser.call("task_memory_catalog", {})[0] == 200


def test_task_memory_unavailable_without_continuity(tmp_path):
    config = sdk_config(tmp_path)
    config.pop("continuity")
    runtime = assemble_runtime(config=Config.from_dict(config))
    security = internal_context(ScopedAuthenticator(OWNER, role=Role.ROOT))
    try:
        handle = start_portal(runtime, security_provider=lambda: security)
        try:
            browser = Browser(handle.launch_url(task_space=SPACE.space))
            assert browser.call("task_memory_catalog", {}) == (
                200, {"available": False, "reason": "task_memory_unsupported"},
            )
            assert browser.call("list", {"extensions": {"personal": {}}})[0] == 200
        finally:
            handle.close()
    finally:
        runtime.close()
