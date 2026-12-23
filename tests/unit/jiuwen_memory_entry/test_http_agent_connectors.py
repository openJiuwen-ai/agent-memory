"""HTTP Agent task connectors track the currently connected installations."""

from __future__ import annotations

from dataclasses import asdict

import pytest

from jiuwen_memory.api import Scope
from jiuwen_memory_entry.http_server.__main__ import sync_agent_connectors
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    STATE_DISCONNECTED,
    Installation,
)

pytestmark = pytest.mark.unit


class _ContinuityApi:
    def __init__(self, connectors):
        self.connectors = connectors
        self.replacements = []

    def continuity_connectors_snapshot(self):
        return dict(self.connectors)

    def replace_continuity_connectors(self, connectors):
        self.replacements.append(dict(connectors))
        self.connectors = dict(connectors)


def test_agent_task_connector_sync_removes_disconnected_installations():
    owner = Scope(org="local", user="developer")
    installs = []
    for install_id, state in (
        ("codex-1111111111111111", STATE_DISCONNECTED),
        ("codex-2222222222222222", STATE_CONNECTED),
    ):
        installs.append(Installation(
            install_id, "codex", install_id, Scope(org="local", user=install_id),
            "tasks", state=state,
        ))
    api = _ContinuityApi({
        "codex-1111111111111111": {
            "actor": asdict(owner),
            "projects": ["tasks"],
            "enabled": True,
            "source_app": "codex",
            "http_agent": True,
        },
        "external": {"enabled": False},
    })

    connected = sync_agent_connectors(
        api, owner=owner, space="tasks", installs=installs,
    )

    assert connected == frozenset({"codex-2222222222222222"})
    assert set(api.connectors) == {"codex-2222222222222222", "external"}
    assert api.connectors["external"] == {"enabled": False}
    assert api.replacements[-1]["codex-2222222222222222"]["http_agent"] is True
