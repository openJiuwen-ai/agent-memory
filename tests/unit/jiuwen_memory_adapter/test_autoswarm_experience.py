"""AutoSwarm-only experience configuration, identity binding and real local assembly."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jiuwen_memory.api import (
    Scope,
    Surface,
    ValidationError,
    new_request_context,
)
from jiuwen_memory.common.llm.base import LlmProducer
from jiuwen_memory.common.security import internal_context
from jiuwen_memory_adapter.autoswarm import experience
from jiuwen_memory_adapter.autoswarm.http import HTTPMemory
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.install import _settings, _write_settings
from jiuwen_memory_entry.portal.requests import invoke_browser_api
from tests.support.scoped_authenticator import ScopedAuthenticator
from tests.unit.construction.fixtures import ScriptedLLM

pytestmark = pytest.mark.unit


def test_configuration_is_idempotent_and_preserves_host_model(tmp_path):
    home = MemoryHome(tmp_path / "home")
    init_home(
        home, document_root=tmp_path / "documents", model=ModelSettings(use_hashing_embedder=True)
    )
    before = _settings(home)["memory_api"]["llm"]
    assert experience.configure(home)
    settings = _settings(home)
    assert settings["memory_api"]["llm"] == before
    assert not experience.configure(home)
    assert settings["memory_api"]["globals"]["experience"]["default_space"] == experience.SPACE
    assert len((home.data_dir / "autoswarm-experience-author.key").read_text()) == 64


def server(monkeypatch):
    actor = Scope(org="local", user="installed-user", agent="installed-agent")
    security = SimpleNamespace(auth=SimpleNamespace(actor=actor))
    service = SimpleNamespace(
        _install_policy=lambda _: SimpleNamespace(fixed_project="project-a"),
        _settings={"memory_api": {"globals": {"experience": {"default_space": experience.SPACE}}}},
    )
    api = Mock()
    api.add.return_value = []
    return SimpleNamespace(_service=service, api=api), security


def payload():
    return {
        "trajectory_id": "call_a",
        "session_id": "agent_a",
        "trajectory": {
            "messages": [
                {"role": "user", "content": "repair"},
                {
                    "role": "assistant",
                    "tool_calls": [{"id": "t", "function": {"name": "read", "arguments": "{}"}}],
                },
                {"role": "assistant", "content": "done"},
            ]
        },
    }


def invoke(host, security, body):
    return experience.handle_http(
        host.api, security, body, project="project-a", capture="all",
        deployment={"default_space": experience.SPACE},
    )


def test_scope_producer_and_tool_count_are_bound_by_server(monkeypatch):
    host, security = server(monkeypatch)
    body = payload()
    body["previous_trajectory_id"] = "call_previous"
    assert invoke(host, security, body)["status"] == "processed"
    args, kwargs = host.api.add.call_args
    assert args[1] == Scope(
        org="local",
        space="project-a",
        user="installed-user",
        agent="installed-agent",
        session="agent_a",
    )
    assert kwargs["system_metadata"]["tool_call_count"] == 1
    assert kwargs["system_metadata"]["previous_trajectory_id"] == "call_previous"
    assert "external_score" not in kwargs["system_metadata"]
    assert kwargs["security"] is security


@pytest.mark.parametrize("extra", [{"scope": {}}, {"external_score": 1}, {"system_metadata": {}}])
def test_caller_cannot_override_identity_or_success(monkeypatch, extra):
    host, security = server(monkeypatch)
    with pytest.raises(ValidationError):
        invoke(host, security, {**payload(), **extra})
    host.api.add.assert_not_called()


def test_real_http_configuration_assembles(tmp_path):
    home = MemoryHome(tmp_path / "home")
    init_home(
        home, document_root=tmp_path / "documents", model=ModelSettings(use_hashing_embedder=True)
    )
    experience.configure(home)
    settings = _settings(home)
    settings["memory_api"]["globals"]["watch_document"] = False
    settings["memory_api"]["llm"]["default"] = "echo"
    _write_settings(home, settings)
    local = HTTPMemory(home.root)
    host = SimpleNamespace(api=local.runtime.api, _runtime=local.runtime)
    try:
        assert host.api is not None
        assert (
            local.settings["memory_api"]["globals"]["experience"]["default_space"]
            == experience.SPACE
        )
    finally:
        local.close()
        import gc
        gc.collect()


def test_real_http_experience_write_persists_and_replay_does_not_duplicate(tmp_path, monkeypatch):
    home = MemoryHome(tmp_path / "home")
    init_home(
        home, document_root=tmp_path / "documents", model=ModelSettings(use_hashing_embedder=True)
    )
    experience.configure(home)
    llm = ScriptedLLM(
        [
            json.dumps({"outcome": "success", "verified_result_index": 2}),
            json.dumps({"facts": [{"title": "Python 项目测试入口",
                                   "content": "在 Python 项目中可以通过 pytest 运行单元测试。"}],
                        "tips": []}),
            json.dumps({"categories": {"e0": "software-engineering-devops"}}),
            json.dumps({"previous": "correction", "internal": "none"}),
            json.dumps({"outcome": "partial"}),
            json.dumps({"facts": [], "tips": []}),
        ]
    )
    LlmProducer.register("autoswarm_experience_test")(lambda _: llm)
    settings = _settings(home)
    settings["memory_api"]["globals"]["watch_document"] = False
    settings["memory_api"]["llm"]["default"] = "autoswarm_experience_test"
    _write_settings(home, settings)
    local = HTTPMemory(home.root)
    host = SimpleNamespace(api=local.runtime.api, _runtime=local.runtime)
    actor = Scope(org="local", user="test-user")
    security = internal_context(ScopedAuthenticator(actor))
    try:
        for space in ("project-a", experience.SPACE):
            local.runtime.space_maintenance.ensure_membership("local", space, actor)
        body = {
            "trajectory_id": "call_verified",
            "session_id": "agent_test",
            "trajectory": {
                "messages": [
                    {"role": "user", "content": "运行项目测试"},
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "test",
                                "function": {
                                    "name": "mcp_exec_command",
                                    "arguments": json.dumps({"command": "pytest"}),
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "test",
                        "content": json.dumps(
                            {
                                "command": "pytest",
                                "exit_code": 0,
                                "background": False,
                            }
                        ),
                    },
                    {"role": "assistant", "content": "测试已通过"},
                ],
                "context": {"turn": 1, "end_state": "completed"},
            },
        }
        result = invoke(host, security, body)
        assert result["created"] == 1
        document = tmp_path / "documents" / "memory" / "experience" / "EXPERIENCE.md"
        assert "pytest" in document.read_text(encoding="utf-8")
        browser_list = invoke_browser_api(
            host.api,
            "experience_list",
            {},
            security=new_request_context(security.auth, surface=Surface.HTTP, peer="127.0.0.1"),
            experience_space=experience.SPACE,
        )
        assert browser_list["count"] == 1
        assert browser_list["items"][0]["title"] == "Python 项目测试入口"
        assert invoke(host, security, body)["created"] == 0
        assert len(llm.calls) == 3
        recalled = invoke(host, security, {"query": "pytest 测试"})
        assert recalled["items"]
        assert recalled["items"][0]["unit_id"] == result["unit_ids"][0]
        assert recalled["items"][0]["usage_ref"]
        correction = {
            "trajectory_id": "call_correction",
            "previous_trajectory_id": "call_verified",
            "session_id": "agent_test",
            "trajectory": {
                "messages": [
                    {"role": "user", "content": "刚才的结果不对，还需要修复"},
                    {"role": "assistant", "content": "继续排查"},
                ],
                "context": {"turn": 2, "end_state": "completed"},
            },
        }
        assert invoke(host, security, correction)["created"] == 0
        assert len(llm.calls) == 6
    finally:
        local.close()
        import gc
        gc.collect()
