"""Scene-specific routing and profile enrichment for Local Hook recall."""

from __future__ import annotations

import asyncio
import threading

import pytest

from jiuwen_memory.api import Scope
from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.security import internal_context
from jiuwen_memory_entry.local.hosts import swarm_hook_scene as hook_scene
from jiuwen_memory_entry.local.hooks import RecallExecutor
from tests.support.scoped_authenticator import ScopedAuthenticator

pytestmark = pytest.mark.unit


class _ProfileApi:
    def __init__(self, body="prefers concise answers", *, failure=None, release=None):
        self.reads = []
        self.body = body
        self.failure = failure
        self.release = release

    def read_md_file(self, context, filename, *, whole_document, security):
        self.reads.append((context.scope, filename, whole_document, security.auth.actor))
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
        executor = RecallExecutor(max_workers=1)
        try:
            return asyncio.run(hook_scene.recall_scene(
                api, security, lambda *_: security, scope, scene, "query",
                profile_executor=executor, profile_timeout=timeout,
            ))
        finally:
            if api.release is not None:
                api.release.set()
            executor.close()

    return recall


def test_scene_recall_includes_profile_from_the_installed_project(recall_scene):
    api = _ProfileApi()
    result = recall_scene(api)

    assert "project fact" in result
    assert "## Dreaming user profile\nprefers concise answers" in result
    [(profile_scope, filename, whole_document, profile_actor)] = api.reads
    assert profile_scope == Scope(org="local", space="selected-project", user="swarm-install")
    assert filename == "user_profile.md" and whole_document is True
    assert profile_actor == Scope(org="local", space="selected-project", user="swarm-install")


def test_profile_read_error_preserves_scene_recall(recall_scene):
    api = _ProfileApi(failure=RuntimeError("profile temporarily unavailable"))

    assert recall_scene(api) == "## Scene memories\n- project fact"
    assert api.reads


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
