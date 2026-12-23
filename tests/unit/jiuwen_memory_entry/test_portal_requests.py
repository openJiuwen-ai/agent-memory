"""Portal request binding must carry the verified project-only view."""

from unittest.mock import Mock

import pytest

from jiuwen_memory.api import (
    PERSONAL_PROJECT_SPACE,
    Credentials,
    PermissionDeniedError,
    RateLimitedError,
    Scope,
    Surface,
    ValidationError,
    build_dev_authenticator,
    new_request_context,
)
from jiuwen_memory_entry.portal.hosting import request_error
from jiuwen_memory_entry.portal.requests import invoke_agent_mcp, invoke_browser_api
from tests.unit.jiuwen_memory_entry.fixtures import upstream_api_error

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (upstream_api_error(), "RateLimitError"),
        (RateLimitedError("provider-private-detail"), "RateLimitedError"),
    ],
)
def test_portal_rate_limit_errors_use_the_fixed_public_response(error, kind):
    status, body = request_error(error)

    assert status == 429
    assert body == {"error": kind, "message": "too many requests", "retryable": True}


def test_project_bound_portal_search_uses_the_verified_space():
    auth = build_dev_authenticator(identities={
        "owner": {"actor": {"org": "local", "user": "alice"}, "role": "root"},
    })
    security = new_request_context(
        auth.authenticate(Credentials(api_key="owner")),
        surface=Surface.HTTP,
        peer="127.0.0.1",
    )
    api = Mock()
    api.search.return_value = {"items": []}

    result = invoke_browser_api(
        api,
        "search",
        {
            "query": "shared memory",
            "context": {
                "extensions": {"personal": {"source": "codex", "space": "attacker"}},
            },
        },
        security=security,
        write_scope=Scope(org="local", user="alice", space="project"),
    )

    assert result == {"items": []}
    arguments = api.search.call_args.kwargs
    assert arguments["security"].attributes[PERSONAL_PROJECT_SPACE] == "project"
    assert arguments["context"].extensions["personal"]["space"] == "project"
    assert arguments["context"].extensions["personal"]["source"] == "codex"


def test_installed_agent_search_uses_the_same_project_as_imports_and_new_writes():
    scope = Scope(org="local", user="alice", space="project")
    auth = build_dev_authenticator(identities={
        "owner": {"actor": {"org": scope.org, "user": scope.user}, "role": "root"},
    })
    security = new_request_context(
        auth.authenticate(Credentials(api_key="owner")),
        surface=Surface.HTTP,
        peer="127.0.0.1",
    )
    api = Mock()
    api.search.return_value = {"items": []}
    invoke_agent_mcp(
        api, "search", {"query": "shared memory"}, security,
        source_app="codex", write_scope=scope,
    )

    arguments = api.search.call_args.kwargs
    assert arguments["security"].attributes[PERSONAL_PROJECT_SPACE] == scope.space
    assert arguments["context"].extensions["personal"]["space"] == scope.space


def _root_security(user="alice"):
    auth = build_dev_authenticator(identities={
        "owner": {"actor": {"org": "local", "user": user}, "role": "root"},
    })
    return new_request_context(
        auth.authenticate(Credentials(api_key="owner")),
        surface=Surface.HTTP,
        peer="127.0.0.1",
    )


def test_agent_task_search_uses_fixed_task_space():
    api = Mock()
    api.search.return_value = {"items": []}
    task_scope = Scope(org="local", space="tasks")

    invoke_agent_mcp(
        api,
        "search",
        {"task_id": "task-1", "query": "next", "top_k": 3, "duty": ["execution"]},
        _root_security(),
        source_app="codex",
        task_scope=task_scope,
        install_id="codex-0123456789abcdef",
    )

    arguments = api.search.call_args.kwargs
    assert arguments["task_id"] == "task-1"
    assert arguments["query"] == "next"
    assert arguments["top_k"] == 3
    assert arguments["duty"] == ["execution"]
    assert arguments["context"].scope == task_scope
    api.continuity_task.assert_not_called()


def test_agent_task_requires_fixed_task_space():
    api = Mock()

    with pytest.raises(PermissionDeniedError):
        invoke_agent_mcp(
            api,
            "continuity_task",
            {"request": {"operation": "get", "task_id": "task-1"}},
            _root_security(),
            source_app="codex",
            task_scope=None,
            install_id="codex-0123456789abcdef",
        )
    api.continuity_task.assert_not_called()


def test_agent_task_rejects_foreign_connector_before_service_call():
    api = Mock()

    with pytest.raises(ValidationError):
        invoke_agent_mcp(
            api,
            "continuity_task",
            {"request": {
                "operation": "bind",
                "request_id": "bind-1",
                "task_id": "task-1",
                "connector_id": "codex-fedcba9876543210",
                "context_id": "context-1",
                "expected_revision": 0,
            }},
            _root_security(),
            source_app="codex",
            task_scope=Scope(org="local", space="tasks"),
            install_id="codex-0123456789abcdef",
        )
    api.continuity_task.assert_not_called()


def test_agent_task_add_rejects_binding_owned_by_another_install():
    api = Mock()
    api.continuity_task.return_value = {"bindings": [
        {"binding_id": "binding-1", "connector_id": "dsh-fedcba9876543210", "active": True},
    ]}

    with pytest.raises(PermissionDeniedError):
        invoke_agent_mcp(
            api,
            "add",
            {"content": "progress", "continuity": {
                "task_id": "task-1", "binding_id": "binding-1", "event_id": "event-1",
            }},
            _root_security(),
            source_app="codex",
            task_scope=Scope(org="local", space="tasks"),
            install_id="codex-0123456789abcdef",
        )
    api.add.assert_not_called()


def test_agent_task_close_rejects_binding_owned_by_another_install():
    api = Mock()
    api.continuity_task.return_value = {"bindings": [
        {"binding_id": "binding-1", "connector_id": "dsh-fedcba9876543210", "active": True},
    ]}

    with pytest.raises(PermissionDeniedError):
        invoke_agent_mcp(
            api,
            "continuity_task",
            {"request": {
                "operation": "close",
                "request_id": "close-1",
                "task_id": "task-1",
                "binding_id": "binding-1",
                "expected_revision": 1,
                "reason": "done",
            }},
            _root_security(),
            source_app="codex",
            task_scope=Scope(org="local", space="tasks"),
            install_id="codex-0123456789abcdef",
        )
    assert api.continuity_task.call_count == 1


def test_agent_task_find_injects_the_authenticated_connector():
    api = Mock()
    api.continuity_task.return_value = {"tasks": []}
    install_id = "codex-0123456789abcdef"

    result = invoke_agent_mcp(
        api,
        "continuity_task",
        {"request": {"operation": "find", "context_id": "context-1"}},
        _root_security(),
        source_app="codex",
        task_scope=Scope(org="local", space="tasks"),
        install_id=install_id,
    )

    assert result == {"tasks": []}
    request = api.continuity_task.call_args.kwargs["request"]
    assert request.connector_id == install_id


def test_agent_task_payload_rejects_caller_scope():
    api = Mock()

    with pytest.raises(ValidationError):
        invoke_agent_mcp(
            api,
            "continuity_task",
            {
                "scope": {"org": "local", "space": "attacker"},
                "request": {"operation": "get", "task_id": "task-1"},
            },
            _root_security(),
            source_app="codex",
            task_scope=Scope(org="local", space="tasks"),
            install_id="codex-0123456789abcdef",
        )
    api.continuity_task.assert_not_called()


def test_unbound_portal_opens_its_own_two_dimensional_memory():
    from jiuwen_memory.api import Action, Grant, assemble_runtime, internal_context
    from jiuwen_memory.common.security.types import Role
    from jiuwen_memory.config import Config
    from tests.support.scoped_authenticator import ScopedAuthenticator

    components = (
        "ingestor", "retriever", "evolver", "index_builder", "classifier", "scheduler", "policy",
    )
    runtime = assemble_runtime(config=Config.from_dict({
        "engine": {
            "default": {
                "target": "cloud",
                "params": dict.fromkeys(components, "default"),
            },
        },
    }))
    actor = Scope(org="local", user="developer")
    shared = Scope(org="local", space="project")
    marker = "unbound Portal two-dimensional memory"
    try:
        root = internal_context(ScopedAuthenticator(actor, role=Role.ROOT))
        runtime.api.grant(
            Grant(grantor=shared, grantee=actor, actions=frozenset({Action.READ})),
            security=root,
        )
        added = runtime.api.add(marker, shared, security=root)[0]
        user = ScopedAuthenticator(actor, role=Role.USER).authenticate(Credentials(api_key=""))
        portal = new_request_context(user, surface=Surface.HTTP, peer="127.0.0.1")

        page = invoke_browser_api(
            runtime.api, "list", {"extensions": {"personal": {}}}, security=portal,
        )
        assert [item["id"] for item in page["items"]] == [added.id]
        item = page["items"][0]
        assert item["scope"] == {
            "org": "local",
            "space": "project",
            "user": "",
            "agent": "",
            "session": "",
        }

        detail = invoke_browser_api(
            runtime.api,
            "get",
            {"scope": item["scope"], "unit_id": item["id"]},
            security=portal,
        )
        assert detail["id"] == added.id
        assert detail["segments"][0]["content"] == marker
    finally:
        runtime.close()
