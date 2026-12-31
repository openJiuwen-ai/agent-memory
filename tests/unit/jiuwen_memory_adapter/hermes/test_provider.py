"""Hermes MemoryProvider: recalled memory is wrapped so sync can drop reflow."""

from __future__ import annotations

import json
from functools import partial

import pytest

from jiuwen_memory_adapter.hermes.__main__ import dispatch
from jiuwen_memory_adapter.hermes.provider import (
    CONTEXT_CLOSE,
    CONTEXT_OPEN,
    HermesBridge,
    JiuwenMemoryProvider,
)
from jiuwen_memory_entry.local import client as client_module
from jiuwen_memory_entry.local import discovery
from jiuwen_memory_entry.local.home import MemoryHome

pytestmark = pytest.mark.unit


class FakeClient:
    def __init__(self, status=200, body=None):
        self.status = status
        self.body = body or {}
        self.posts = []

    def post(self, path, body):
        self.posts.append((path, body))
        return self.status, self.body


def _provider(monkeypatch, client):
    provider = JiuwenMemoryProvider(home="/unused", install_id="hermes-1")
    monkeypatch.setattr(provider, "_connection", lambda: (client, "hermes-1"))
    return provider


def test_prefetch_wraps_recalled_items_in_context_markers(monkeypatch):
    client = FakeClient(
        body={"view": {"items": [{"content": "prefers dark theme"}, {"content": "uses uv"}]}}
    )
    provider = _provider(monkeypatch, client)
    text = provider.prefetch("theme?", session_id="s1", project="p1")
    assert text == f"{CONTEXT_OPEN}\nprefers dark theme\nuses uv\n{CONTEXT_CLOSE}", (
        "recalled memory is wrapped in the context markers"
    )
    assert client.posts[0][0] == "/local/hook/recall", "recall still goes to the service"


def test_prefetch_neutralizes_marker_literals_in_items(monkeypatch):
    client = FakeClient(
        body={
            "view": {
                "items": [
                    {"content": f"fact {CONTEXT_OPEN} inner {CONTEXT_CLOSE}"}
                ]
            }
        }
    )
    provider = _provider(monkeypatch, client)
    text = provider.prefetch("q", session_id="s1")
    assert text.count(CONTEXT_OPEN) == 1, "only the wrapper opens a context"
    assert text.count(CONTEXT_CLOSE) == 1, "only the wrapper closes a context"
    assert "‹agent-memory-context›" in text, "an embedded open marker is neutralized"
    assert "‹/agent-memory-context›" in text, "an embedded close marker is neutralized"


def test_prefetch_without_items_has_no_markers(monkeypatch):
    provider = _provider(monkeypatch, FakeClient(body={"view": {"items": []}}))
    assert provider.prefetch("anything", session_id="s1") == "", "nothing to inject"


def test_prefetch_failure_returns_empty(monkeypatch):
    provider = _provider(monkeypatch, FakeClient(status=500))
    assert provider.prefetch("anything", session_id="s1") == "", "failures stay empty"


def test_hermes_bridge_mirrors_native_writes_with_provider_profile(monkeypatch):
    client = FakeClient()
    provider = JiuwenMemoryProvider(
        home="/unused", install_id="hermes-1", profile="dev", project="p1"
    )
    monkeypatch.setattr(provider, "_connection", lambda: (client, "hermes-1"))
    bridge = HermesBridge()
    monkeypatch.setattr(bridge, "_call", partial(dispatch, provider))

    bridge.on_memory_write("add", "memory", "a fact")
    bridge.on_memory_write("replace", "user", "updated", metadata={"previous_content": "old"})
    bridge.on_memory_write("remove", "user", "updated")

    common = {"profile": "dev", "project": "p1", "action": "add"}
    assert client.posts == [
        ("/local/sync/mirror", {**common, "target": "memory", "content": "a fact"}),
        ("/local/sync/mirror", {**common, "target": "user", "content": "updated"}),
    ], "mirror committed entries even without a turn, leaving deletion to the authorized scan"


def _write_install(home: MemoryHome, install_id: str, profile: str, state: str) -> None:
    directory = home.installs_dir / install_id
    directory.mkdir(parents=True)
    record = {"host": "hermes", "profile": profile, "state": state}
    (directory / "install.json").write_text(json.dumps(record), encoding="utf-8")
    (directory / "token").write_text(f"{install_id}-token", encoding="utf-8")


class _RecordingClient:
    """Records the install token each connection is built with; posts return an empty view."""

    tokens: list[str] = []

    def __init__(self, entry, token: str) -> None:
        self.token = token
        _RecordingClient.tokens.append(token)

    @staticmethod
    def post(_path, _body):
        return 200, {"view": {"items": []}}


def test_prefetch_picks_the_only_matching_install(tmp_path, monkeypatch):
    """The token proves which install was used: no private member needed to observe it."""
    home = MemoryHome(tmp_path / "home")
    _write_install(home, "hermes-default", "default", "connected")
    _write_install(home, "hermes-dev", "dev", "connected")
    _write_install(home, "hermes-old", "default", "disconnected")
    monkeypatch.setattr(discovery, "live_discovery", lambda *args, **kwargs: object())
    monkeypatch.setattr(client_module, "ServiceClient", _RecordingClient)
    _RecordingClient.tokens = []

    JiuwenMemoryProvider(home=str(home.root)).prefetch("query", session_id="s")

    assert _RecordingClient.tokens == ["hermes-default-token"], (
        "other profiles and disconnected installs must not be selected"
    )


def test_unselected_install_touches_no_service(tmp_path):
    """No matching install means an empty view, not a call to a service that may start."""
    provider = JiuwenMemoryProvider(home=str(tmp_path / "home"))

    assert provider.prefetch("query", session_id="s") == ""


def test_hermes_bridge_captures_only_the_primary_turn_with_matched_tools(monkeypatch):
    client = FakeClient()
    bridge = HermesBridge()

    def call(action, **data):
        # Hermes launches a fresh provider for each callback.
        provider = _provider(monkeypatch, client)
        return dispatch(provider, action, **data)

    monkeypatch.setattr(bridge, "_call", call)
    bridge.initialize("main", agent_context="primary")
    bridge.prefetch("run")
    bridge.sync_turn("run", "done", messages=[
        {"role": "assistant", "tool_calls": [
            {"id": "1", "function": {"name": "test", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "1", "content": "passed"},
    ])
    bridge.sync_turn("run", "done")
    bridge.initialize("child", agent_context="subagent")
    bridge.prefetch("child question")
    bridge.sync_turn("child question", "child answer")
    (recall, before), (capture, after), (child, _) = client.posts
    assert recall == child == "/local/hook/recall" and capture == "/local/hook/capture"
    assert before["turn_id"] == after["turn_id"] and after["steps"][0]["result"] == "passed"
