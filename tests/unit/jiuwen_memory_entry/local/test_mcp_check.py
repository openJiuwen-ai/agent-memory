"""Exercise client bridge failures without starting a resident memory service."""

import sys
from types import SimpleNamespace

import pytest

from jiuwen_memory_entry.local import mcp_check
from jiuwen_memory_entry.local.hosts import HostInstall

pytestmark = pytest.mark.unit


def test_required_tools_follow_connection_mode():
    assert mcp_check.required_tools(SimpleNamespace(http_url="")) == {
        "memory_add", "memory_search", "task_add", "task_search", "task_manage",
    }
    assert mcp_check.required_tools(
        SimpleNamespace(http_url="http://127.0.0.1/portal/agent-mcp")
    ) == {"memory_add", "memory_search"}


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
