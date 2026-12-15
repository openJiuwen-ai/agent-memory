"""Scene-specific routing and profile enrichment for Local Hook recall."""

from __future__ import annotations

import asyncio
import threading
from contextlib import closing

import pytest

from jiuwen_memory.api import Scope
from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.security import internal_context
from jiuwen_memory_entry.local.hooks import RecallExecutor
from jiuwen_memory_entry.local.hosts import swarm_hook_scene as hook_scene
from tests.support.scoped_authenticator import ScopedAuthenticator

pytestmark = pytest.mark.unit


class _ProfileApi:
    def __init__(
        self, body="prefers concise answers", *, failure=None, release=None, summaries=None,
    ):
        self.reads = []
        self.body = body
        self.failure = failure
        self.release = release
        self.summaries = summaries or {}

    def read_md_file(self, context, filename, *, whole_document, security):
        self.reads.append((context, filename, whole_document, security.auth.actor))
        if filename == "memory_summary.md":
            return {"body": self.summaries.get(context.extensions["coords"]["project"], "")}
        if self.failure is not None:
            raise self.failure
        if self.release is not None:
            assert self.release.wait(5)
        return {"body": self.body, "revision": "r1"}


@pytest.fixture
def recall_scene(monkeypatch):
    actor = Scope(org="local", user="swarm-install")
    security = internal_context(ScopedAuthenticator(actor))
    monkeypatch.setattr(
        hook_scene, "create_memory_scene", lambda *_: object(),
    )

    async def prefetch(*_args, **_kwargs):
        return "## Scene memories\n- project fact"

    monkeypatch.setattr(hook_scene, "prefetch_scene_memories", prefetch)
    scope = Scope(org="local", space="selected-project", user="swarm-install", agent="expert")
    scene = {"name": "agent", "project": "selected-project"}

    def recall(api, *, timeout=0.5):
        with closing(RecallExecutor(max_workers=1)) as profile_executor, closing(
            RecallExecutor(max_workers=1),
        ) as summary_executor:
            try:
                return asyncio.run(hook_scene.recall_scene(
                    api, security, lambda *_: security, scope, scene, "query",
                    profile_executor=profile_executor, summary_executor=summary_executor,
                    profile_timeout=timeout,
                ))
            finally:
                if api.release is not None:
                    api.release.set()

    return recall


def test_scene_recall_includes_profile_from_the_installed_project(recall_scene):
    api = _ProfileApi()
    result = recall_scene(api)

    assert "project fact" in result
    assert "## Dreaming user profile\nprefers concise answers" in result
    [(context, filename, whole_document, profile_actor)] = [
        read for read in api.reads if read[1] == "user_profile.md"
    ]
    assert context.scope == Scope(org="local", space="selected-project", user="swarm-install")
    assert filename == "user_profile.md" and whole_document is True
    assert profile_actor == Scope(org="local", space="selected-project", user="swarm-install")


def test_scene_recall_includes_only_the_current_project_summary(recall_scene):
    api = _ProfileApi(summaries={
        "selected-project": "ship on Fridays",
        "other-project": "ship on Mondays",
    })

    result = recall_scene(api)

    assert "## Project long-term memory\nship on Fridays" in result
    assert "ship on Mondays" not in result
    assert "## Dreaming user profile\nprefers concise answers" in result
    [(context, _, whole_document, actor)] = [
        read for read in api.reads if read[1] == "memory_summary.md"
    ]
    assert whole_document and context.scope == actor
    assert context.extensions == {"coords": {"project": "selected-project"}}


@pytest.mark.parametrize("has_hits", [True, False])
def test_local_work_recalls_both_dreaming_documents_and_uses_memory_as_fallback(
    monkeypatch, has_hits,
):
    actor = Scope(org="local", user="swarm-install")
    security = internal_context(ScopedAuthenticator(actor))
    scope = Scope(org="local", space="selected-project", user=actor.user)
    api = _ProfileApi(summaries={scope.space: "ship on Fridays"})
    reads = []
    searches = []

    def invoke(_api, verb, payload, _security):
        if verb == "search":
            searches.append(payload["filters"])
            return {"items": [{"content": "matching project fact"}] if has_hits else []}
        assert verb == "read_md_file"
        filename = payload["md_filename"]
        project = payload["context"].get("extensions", {}).get("coords", {}).get("project", "")
        reads.append((filename, project))
        content = "USER preferences" if filename == "USER.md" else "fallback project fact"
        return [{"id": filename, "segments": [{"content": content}]}]

    monkeypatch.setattr(hook_scene, "invoke_api", invoke)
    with closing(RecallExecutor(max_workers=1)) as profile_executor, closing(
        RecallExecutor(max_workers=1),
    ) as summary_executor:
        result = asyncio.run(hook_scene.recall_scene(
            api, security, lambda *_: security, scope, {"name": "agent"}, "query",
            profile_executor=profile_executor, summary_executor=summary_executor,
            profile_timeout=0.5,
        ))

    [filters] = searches
    assert "system_metadata.project" not in filters
    assert sorted(reads) == [("MEMORY.md", scope.space), ("USER.md", "")]
    assert "USER preferences" in result
    assert "## Project long-term memory\nship on Fridays" in result
    assert "## Dreaming user profile\nprefers concise answers" in result
    assert ("matching project fact" in result) == has_hits
    assert ("fallback project fact" in result) != has_hits


def test_profile_read_error_preserves_scene_recall(recall_scene):
    api = _ProfileApi(failure=RuntimeError("profile temporarily unavailable"))

    assert recall_scene(api) == "## Scene memories\n- project fact"
    assert api.reads


def test_profile_timeout_preserves_project_summary(recall_scene):
    api = _ProfileApi(
        release=threading.Event(), summaries={"selected-project": "ship on Fridays"},
    )
    result = recall_scene(api, timeout=0.05)

    assert "## Project long-term memory\nship on Fridays" in result
    assert "## Dreaming user profile" not in result


def test_profile_read_timeout_preserves_scene_recall(recall_scene):
    api = _ProfileApi(release=threading.Event())

    assert recall_scene(api, timeout=0.05) == "## Scene memories\n- project fact"
    assert api.reads


def test_scene_recall_truncates_profile(recall_scene):
    api = _ProfileApi(body="x" * 2500)

    assert recall_scene(api).split("## Dreaming user profile\n")[1] == "x" * 2000


def test_scene_project_must_match_install_project():
    scene = hook_scene.parse_scene({"name": "agent", "project": "other-project"})

    with pytest.raises(ValidationError, match="scene.project"):
        hook_scene.validate_scene_project(scene, "installed-project")

    hook_scene.validate_scene_project({"name": "agent", "project": ""}, "installed-project")
