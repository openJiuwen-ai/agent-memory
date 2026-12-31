"""Portal request binding must carry the verified project-only view."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from jiuwen_memory.api import (
    PERSONAL_PROJECT_SPACE,
    Credentials,
    JobInfo,
    JobStatus,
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


def test_only_successful_new_skills_expose_the_host_directory():
    job = JobInfo(status=JobStatus.SUCCEEDED, detail={
        "experience_counts": {"skills_created": 2}, "skill_directory": "untrusted",
    })
    activity = {"latest": {"job": job, "at": "2026-12-25", "automatic": False}}
    security = Mock(auth=Mock(actor=Scope(org="local", user="alice")))

    def read():
        return invoke_browser_api(
            Mock(), "experience_activity", {}, security=security, experience_space="project",
            experience_dreaming=Mock(return_value=activity),
        )

    assert "skill_directory" not in read(), "任务明细不能指定本地目录"
    activity["skill_directory"] = "/local/skills/distilled"
    directory = Path(read()["skill_directory"])
    assert directory.parent == Path(activity["skill_directory"]) and len(directory.name) == 64
    job.status = JobStatus.FAILED
    assert "skill_directory" not in read()
    job.status = JobStatus.SUCCEEDED
    job.detail["experience_counts"].clear()
    assert "skill_directory" not in read()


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
