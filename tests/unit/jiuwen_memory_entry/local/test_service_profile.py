"""Local Dreaming schedules use the connected installation's project."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import (
    EvolveMode,
    LocalTokenStore,
    PermissionDeniedError,
    Role,
    Scope,
    Surface,
    issue_token,
    new_request_context,
    token_digest,
)
from jiuwen_memory.control.types import JobStatus
from jiuwen_memory_entry.local.home import MemoryHome
from jiuwen_memory_entry.local.service import LocalService, _LocalHttpServer
from jiuwen_memory_entry.portal.requests import invoke_browser_api
from jiuwen_memory_entry.portal.sessions import BrowserSessions

pytestmark = pytest.mark.unit


class ProfileApi:
    video_resources = None

    def __init__(self):
        self.jobs = []
        self.reads = []

    def evolve(self, owner, mode, *, security, **options):
        self.jobs.append((owner, mode, security, options))
        return "profile-job"

    @staticmethod
    def job_status(job_id, *, scope, security):
        assert job_id == "profile-job"
        assert security.auth.actor == scope
        return SimpleNamespace(
            mode=EvolveMode.MEMORY_CONSOLIDATE.value, scope=scope,
            status=JobStatus.SUCCEEDED, detail={"participating_count": 0},
        )

    def memory_consolidation_activity(self, scope, *, security):
        job = self.job_status("profile-job", scope=scope, security=security)
        return {"completed": {"job": job, "at": "2026-12-14", "automatic": False}}

    def read_md_file(self, context, filename, *, whole_document, security):
        self.reads.append((context.scope, filename, whole_document, security))
        return {"body": "project profile", "revision": "1"}


@pytest.mark.parametrize(("state", "scheduled"), [("connected", True), ("disconnected", False)])
def test_swarm_profile_schedule_uses_install_project(tmp_path, state, scheduled):
    home = MemoryHome(tmp_path)
    install_id = "jiuwenswarm-profile"
    install_dir = home.installs_dir / install_id
    install_dir.mkdir(parents=True)
    (install_dir / "install.json").write_text(json.dumps({
        "host": "jiuwenswarm", "project": "project-a", "state": state,
    }), encoding="utf-8")
    home.data_dir.mkdir()
    actor = Scope(org="local", user="swarm-user")
    token = issue_token()
    store = LocalTokenStore(str(home.data_dir / "tokens.db"))
    try:
        store.register(install_id, token_digest(token), actor, Role.USER)
        security = new_request_context(store.resolve(token), surface=Surface.HTTP)
    finally:
        store.close()

    local = LocalService(home)
    api = ProfileApi()
    sessions = BrowserSessions()
    memory_config = {
        "markdown_store": {
            "default": {"target": "local", "params": {"root": str(tmp_path / "docs")}},
        },
        "globals": {
            "write_document": True,
            "memory_consolidation": {"enabled": True, "interval_seconds": 60},
        },
    }
    server = _LocalHttpServer(
        SimpleNamespace(settings={"memory_api": memory_config}), SimpleNamespace(api=api), None,
        service=local, portal_sessions=sessions,
    )
    server.restore_dreaming()
    try:
        if scheduled:
            scope = Scope(org="local", space="project-a", user="swarm-user")
            browser_security, profile_scope = server.browser_memory_context(
                "evolve", security, replace(scope, space=""), task_memory_scope=None,
            )
            assert browser_security.auth.actor == profile_scope == scope
            result = invoke_browser_api(
                api, "profile_summary", {}, security=browser_security, write_scope=scope,
            )
            assert result["body"] == "project profile"
            assert api.reads == [(scope, "user_profile.md", True, browser_security)]
            assert browser_security.surface is Surface.HTTP
            submitted = invoke_browser_api(
                api, "evolve", {}, security=browser_security, write_scope=scope,
            )
            for verb, payload in (
                ("job_status", submitted), ("dreaming_activity", {}),
            ):
                poll_security, poll_scope = server.browser_memory_context(
                    verb, security, replace(scope, space=""), task_memory_scope=None,
                )
                view = invoke_browser_api(
                    api, verb, payload, security=poll_security, write_scope=poll_scope,
                )
                detail = view["completed"] if verb == "dreaming_activity" else view
                assert detail["status"] == "succeeded"
                assert detail["participating_count"] == 0
            [(owner, mode, scoped, options)] = api.jobs
            assert (owner, mode, scoped, options) == (
                scope, EvolveMode.MEMORY_CONSOLIDATE, browser_security, {},
            )
            api.jobs.clear()
            other = Scope(org=scope.org, user=scope.user, space="other")
            with pytest.raises(PermissionDeniedError, match="outside the installed project"):
                server.browser_memory_context("profile_summary", security, other, None)
        else:
            with pytest.raises(PermissionDeniedError):
                server.browser_memory_context("evolve", security, None, None)
        server.register_profile_owner(security)
        server.register_profile_owner(security)
        if not scheduled:
            assert api.jobs == []
            return
        [(owner, mode, scoped, options)] = api.jobs
        assert owner == Scope(org="local", space="project-a", user="swarm-user")
        assert scoped.auth.actor == owner
        assert scoped.auth.credential_id == security.auth.credential_id
        assert mode is EvolveMode.MEMORY_CONSOLIDATE
        assert options == {"dreaming": True, "interval": 60, "reuse_existing": True}
    finally:
        sessions.close()
