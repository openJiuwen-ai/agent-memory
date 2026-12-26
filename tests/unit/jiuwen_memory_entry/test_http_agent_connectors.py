"""HTTP Agent task connectors track the currently connected installations."""

from __future__ import annotations

import threading
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import Scope
from jiuwen_memory_entry.http_server.__main__ import HttpServer
from jiuwen_memory_entry.local.home import MemoryHome
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    STATE_DISCONNECTED,
    Installation,
    _write_record,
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


def test_agent_task_connector_sync_removes_disconnected_installations(tmp_path):
    owner = Scope(org="local", user="developer")
    home = MemoryHome(tmp_path / "agents")
    for install_id, state in (
        ("codex-1111111111111111", STATE_DISCONNECTED),
        ("codex-2222222222222222", STATE_CONNECTED),
    ):
        _write_record(
            home,
            Installation(
                install_id,
                "codex",
                install_id,
                Scope(org="local", user=install_id),
                "tasks",
                state=state,
            ),
        )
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
    server = object.__new__(HttpServer)
    server._http_agent_owner = owner
    server._portal_task_space = "tasks"
    server._agent_lock = threading.Lock()
    server._runtime = SimpleNamespace(api=api)

    connected = server.sync_agent_task_connectors(SimpleNamespace(home=home))

    assert connected == frozenset({"codex-2222222222222222"})
    assert set(api.connectors) == {"codex-2222222222222222", "external"}
    assert api.connectors["external"] == {"enabled": False}
    assert api.replacements[-1]["codex-2222222222222222"]["http_agent"] is True
