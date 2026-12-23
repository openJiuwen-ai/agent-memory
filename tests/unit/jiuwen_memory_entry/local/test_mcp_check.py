"""Exercise client bridge failures without starting a resident memory service."""

import sys
from types import SimpleNamespace

import pytest

from jiuwen_memory_entry.local import mcp_check
from jiuwen_memory_entry.local.hosts import HostInstall

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("source", "issue"),
    [
        ("import sys\nsys.path.clear()\nimport mcp", "mcp_missing"),
        ("raise RuntimeError('bridge exited')", "mcp_handshake_failed"),
        ("import time\ntime.sleep(60)", "mcp_timeout"),
        ("from mcp.server.fastmcp import FastMCP\nFastMCP('empty').run()", "mcp_handshake_failed"),
    ],
)
def test_bridge_check_rejects_unusable_stdio_server(tmp_path, monkeypatch, caplog, source, issue):
    install = HostInstall("probe", "dsh", "probe", "default", sys.executable)
    monkeypatch.setattr(HostInstall, "mcp_server", lambda self: {
        "command": self.interpreter, "args": ["-c", source], "env": {},
    })
    if issue == "mcp_timeout":
        monkeypatch.setattr(mcp_check, "CHECK_TIMEOUT", 0.5)
    with pytest.raises(mcp_check.BridgeCheckError) as error:
        mcp_check.check_bridge(install, tmp_path)
    assert error.value.code == issue
    assert "stderr=" in caplog.text
    if "bridge exited" in source:
        assert "stderr=RuntimeError" in caplog.text
        assert "bridge exited" not in caplog.text


def test_bridge_check_reports_missing_executable(tmp_path, caplog):
    install = HostInstall("probe", "dsh", "probe", "default", str(tmp_path / "missing-python"))
    with pytest.raises(mcp_check.BridgeCheckError) as error:
        mcp_check.check_bridge(install, tmp_path)
    assert error.value.code == "mcp_start_failed"
    assert "FileNotFoundError" in caplog.text


@pytest.mark.parametrize(("http_url", "tool_names", "accepted"), [
    ("", {
        "memory_add", "memory_search", "task_add", "task_search", "task_manage",
    }, True),
    ("http://127.0.0.1:8137/portal/agent-mcp", {
        "memory_add", "memory_search", "task_add", "task_search", "task_manage",
    }, True),
    ("http://127.0.0.1:8137/portal/agent-mcp", {
        "memory_add", "memory_search", "task_add", "task_search", "task_manage",
        "agent_memory_continuity_recover",
    }, False),
    ("", {"agent_memory_add", "agent_memory_search"}, False),
])
def test_bridge_check_requires_the_tools_for_the_installed_mode(
    tmp_path, monkeypatch, http_url, tool_names, accepted,
):
    import mcp
    install = HostInstall(
        "probe", "codex", "probe", "project", sys.executable, http_url=http_url,
    )
    expected = mcp_check.expected_contract(install)

    class Streams:
        async def __aenter__(self):
            return None, None

        async def __aexit__(self, *_exception):
            return False

    class Session:
        def __init__(self, *_args):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exception):
            return False

        @staticmethod
        async def initialize():
            return None

        @staticmethod
        async def list_tools():
            return SimpleNamespace(tools=[
                SimpleNamespace(name=name, inputSchema=expected.get(name, {}))
                for name in tool_names
            ])

    monkeypatch.setattr(mcp, "ClientSession", Session)
    monkeypatch.setattr("mcp.client.stdio.stdio_client", lambda *_args, **_kwargs: Streams())
    if accepted:
        assert mcp_check.check_bridge(install, tmp_path) == (
            mcp_check.expected_contract_digest(install)
        )
        return
    with pytest.raises(mcp_check.BridgeCheckError) as error:
        mcp_check.check_bridge(install, tmp_path)
    assert error.value.code == "mcp_handshake_failed"


def test_bridge_check_rejects_a_same_name_tool_with_a_changed_schema(tmp_path, monkeypatch):
    import mcp
    install = HostInstall(
        "probe", "codex", "probe", "project", sys.executable,
    )
    expected = mcp_check.expected_contract(install)
    changed = {**expected["memory_search"], "required": ["query", "scope"]}

    class Streams:
        async def __aenter__(self):
            return None, None

        async def __aexit__(self, *_exception):
            return False

    class Session:
        def __init__(self, *_args):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exception):
            return False

        @staticmethod
        async def initialize():
            return None

        @staticmethod
        async def list_tools():
            return SimpleNamespace(tools=[
                SimpleNamespace(
                    name=name,
                    inputSchema=changed if name == "memory_search" else schema,
                )
                for name, schema in expected.items()
            ])

    monkeypatch.setattr(mcp, "ClientSession", Session)
    monkeypatch.setattr("mcp.client.stdio.stdio_client", lambda *_args, **_kwargs: Streams())

    with pytest.raises(mcp_check.BridgeCheckError) as error:
        mcp_check.check_bridge(install, tmp_path)
    assert error.value.code == "mcp_handshake_failed"


@pytest.mark.parametrize(
    ("failure", "issue"), [(OSError, "mcp_start_failed"), (TimeoutError, "mcp_timeout")],
)
def test_bridge_check_classifies_nested_task_errors(tmp_path, monkeypatch, failure, issue):
    class FailedStdio:
        async def __aenter__(self):
            raise ExceptionGroup("stdio", [ExceptionGroup("task", [failure()])])

        async def __aexit__(self, *_exception):
            return False

    monkeypatch.setattr("mcp.client.stdio.stdio_client", lambda *_args, **_kwargs: FailedStdio())
    install = HostInstall("probe", "dsh", "probe", "default", sys.executable)
    with pytest.raises(mcp_check.BridgeCheckError) as error:
        mcp_check.check_bridge(install, tmp_path)
    assert error.value.code == issue
