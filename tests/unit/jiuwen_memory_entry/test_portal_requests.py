"""Portal request binding must carry the verified project-only view."""

from unittest.mock import Mock

import pytest

from jiuwen_memory.api import (
    PERSONAL_PROJECT_SPACE,
    Credentials,
    RateLimitedError,
    Scope,
    Surface,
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
