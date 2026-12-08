"""Local Dreaming schedules use the connected installation's project."""

import json
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import (
    EvolveMode,
    LocalTokenStore,
    Role,
    Scope,
    Surface,
    issue_token,
    new_request_context,
    token_digest,
)
from jiuwen_memory_entry.local.home import MemoryHome
from jiuwen_memory_entry.local.service import LocalService, _LocalHttpServer
from jiuwen_memory_entry.portal.sessions import BrowserSessions

pytestmark = pytest.mark.unit


class ProfileApi:
    video_resources = None

    def __init__(self):
        self.jobs = []

    def evolve(self, owner, mode, *, security, **options):
        self.jobs.append((owner, mode, security, options))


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
