"""MCP bridge local discovery (F17 Task 14)."""

from __future__ import annotations

import threading

import httpx

# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
import pytest

from jiuwen_memory.api import Scope
from jiuwen_memory_entry.local import discovery as discovery_module
from jiuwen_memory_entry.local.home import MemoryHome
from jiuwen_memory_entry.local.install import Installation, _write_record

pytestmark = pytest.mark.unit


def test_local_mode_reads_install_token_and_port(tmp_path, monkeypatch):
    home = MemoryHome(tmp_path / "home")
    home.root.mkdir(parents=True)
    home.service_config.write_text("local:\n  org: local\n", encoding="utf-8")
    install = home.installs_dir / "codex-x"
    install.mkdir(parents=True)
    (install / "token").write_text("token-x\n", encoding="utf-8")
    _write_record(
        home,
        Installation(
            install_id="codex-x",
            host="codex",
            connector_id="codex-x",
            actor=Scope(org="local", agent="codex-x"),
            project="project-x",
        ),
    )
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(home.root))
    monkeypatch.delenv("AGENT_MEMORY_URL", raising=False)
    monkeypatch.setenv("JIUWEN_MEMORY_INSTALL", "codex-x")
    discovery = discovery_module.Discovery(
        pid=1, port=4321, protocol=1, instance_nonce="n", home=str(home), started_at=0.0
    )
    monkeypatch.setattr(discovery_module, "live_discovery", lambda *a, **k: discovery)
    import jiuwen_memory_adapter.continuity.mcp as mcp

    client, mode, local = mcp._connect()
    assert mode == "local"
    assert local is not None
    assert local.base_url == "http://127.0.0.1:4321"
    assert local.token == "token-x"
    assert local.default_scope == {"org": "local", "space": "project-x"}
    assert local.experience_scope == {**local.default_scope, "agent": "codex-x"}
    client.close()


def test_local_mode_requires_install(tmp_path, monkeypatch):
    home = MemoryHome(tmp_path / "home")
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(home.root))
    monkeypatch.delenv("AGENT_MEMORY_URL", raising=False)
    monkeypatch.delenv("JIUWEN_MEMORY_INSTALL", raising=False)
    import jiuwen_memory_adapter.continuity.mcp as mcp

    with pytest.raises(RuntimeError):
        mcp._connect()


def test_local_connection_rediscovers_service_after_port_change(tmp_path, monkeypatch):
    home = MemoryHome(tmp_path / "home")
    install = home.installs_dir / "codex-x"
    install.mkdir(parents=True)
    (install / "token").write_text("token-x\n", encoding="utf-8")
    first = discovery_module.Discovery(
        pid=1, port=4321, protocol=1, instance_nonce="first", home=str(home), started_at=0.0,
    )
    second = discovery_module.Discovery(
        pid=1, port=4322, protocol=1, instance_nonce="first", home=str(home), started_at=0.0,
    )
    monkeypatch.setattr(discovery_module, "live_discovery", lambda *a, **k: second)
    import jiuwen_memory_adapter.continuity.mcp as mcp

    clients = []

    class FakeContinuity:
        def __init__(self, base_url, token, **kwargs):
            self.base_url = base_url
            self.closed = False
            clients.append(self)

        def call(self, verb, payload, *, raise_on_connect_error=False):
            if self.base_url.endswith(":4321"):
                url = httpx.URL(self.base_url).copy_with(path="/v1/search")
                request = httpx.Request("POST", url)
                raise httpx.ConnectError("service moved", request=request)
            return {"status": "ok", "base_url": self.base_url}

        def close(self):
            self.closed = True

    monkeypatch.setattr(mcp, "ContinuityClient", FakeContinuity)
    connection = mcp._LocalConnection(first, home, "token-x", "codex-x")

    assert connection.call("search", {}) == {
        "status": "ok", "base_url": "http://127.0.0.1:4322",
    }
    assert [client.base_url for client in clients] == [
        "http://127.0.0.1:4321",
        "http://127.0.0.1:4322",
    ]
    assert clients[0].closed is True
    connection.close()
    assert clients[1].closed is True


def test_local_connection_retry_does_not_block_lease_renewal(tmp_path, monkeypatch):
    home = MemoryHome(tmp_path / "home")
    install = home.installs_dir / "codex-x"
    install.mkdir(parents=True)
    (install / "token").write_text("token-x\n", encoding="utf-8")
    first = discovery_module.Discovery(
        pid=1, port=4321, protocol=1, instance_nonce="first", home=str(home), started_at=0.0,
    )
    second = discovery_module.Discovery(
        pid=1, port=4322, protocol=1, instance_nonce="first", home=str(home), started_at=0.0,
    )
    monkeypatch.setattr(discovery_module, "live_discovery", lambda *a, **k: second)
    import jiuwen_memory_adapter.continuity.mcp as mcp

    retry_started = threading.Event()
    finish_retry = threading.Event()

    class FakeContinuity:
        def __init__(self, base_url, token, **kwargs):
            self.base_url = base_url

        def call(self, verb, payload, *, raise_on_connect_error=False):
            if self.base_url.endswith(":4321"):
                url = httpx.URL(self.base_url).copy_with(path="/v1/search")
                raise httpx.ConnectError(
                    "service moved", request=httpx.Request("POST", url),
                )
            retry_started.set()
            assert finish_retry.wait(5)
            return {"status": "ok"}

        def close(self):
            pass

    class FakeService:
        def __init__(self):
            self.leases = []

        def lease(self, client_id):
            self.leases.append(client_id)

    monkeypatch.setattr(mcp, "ContinuityClient", FakeContinuity)
    connection = mcp._LocalConnection(first, home, "token-x", "codex-x")
    errors = []

    def search():
        try:
            connection.call("search", {})
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=search)
    thread.start()
    try:
        assert retry_started.wait(2)
        service = FakeService()
        connection._service = service
        connection.lease_service("lease-x")
        assert service.leases == ["lease-x"]
    finally:
        finish_retry.set()
        thread.join(5)
        connection.close()

    assert not thread.is_alive()
    assert errors == []


def test_local_connection_does_not_close_a_client_in_use(tmp_path, monkeypatch):
    home = MemoryHome(tmp_path / "home")
    install = home.installs_dir / "codex-x"
    install.mkdir(parents=True)
    (install / "token").write_text("token-x\n", encoding="utf-8")
    first = discovery_module.Discovery(
        pid=1, port=4321, protocol=1, instance_nonce="first", home=str(home), started_at=0.0,
    )
    second = discovery_module.Discovery(
        pid=1, port=4322, protocol=1, instance_nonce="first", home=str(home), started_at=0.0,
    )
    import jiuwen_memory_adapter.continuity.mcp as mcp

    call_started = threading.Event()
    finish_call = threading.Event()
    clients = []

    class FakeContinuity:
        def __init__(self, base_url, token, **kwargs):
            self.base_url = base_url
            self.closed = False
            clients.append(self)

        def call(self, verb, payload, *, raise_on_connect_error=False):
            call_started.set()
            assert finish_call.wait(5)
            return {"status": "ok", "base_url": self.base_url}

        def close(self):
            self.closed = True

    monkeypatch.setattr(mcp, "ContinuityClient", FakeContinuity)
    connection = mcp._LocalConnection(first, home, "token-x", "codex-x")
    errors = []

    def search():
        try:
            connection.call("search", {})
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=search)
    thread.start()
    try:
        assert call_started.wait(2)
        with connection._lock:
            connection._replace_clients(second, "token-x")
        assert clients[0].closed is False
    finally:
        finish_call.set()
        thread.join(5)
        connection.close()

    assert not thread.is_alive()
    assert errors == []
    assert clients[0].closed is True


def test_local_connection_refresh_failure_degrades_to_transport_unknown(tmp_path, monkeypatch):
    from urllib.error import URLError

    from jiuwen_memory_entry.local.discovery import ServiceUnavailable

    home = MemoryHome(tmp_path / "home")
    install = home.installs_dir / "codex-x"
    install.mkdir(parents=True)
    (install / "token").write_text("token-x\n", encoding="utf-8")
    first = discovery_module.Discovery(
        pid=1, port=4321, protocol=1, instance_nonce="first", home=str(home), started_at=0.0,
    )

    def unavailable(*_args, **_kwargs):
        raise ServiceUnavailable("service unavailable") from URLError(
            ConnectionRefusedError("service stopped")
        )

    monkeypatch.setattr(discovery_module, "live_discovery", unavailable)
    import jiuwen_memory_adapter.continuity.mcp as mcp

    class FakeContinuity:
        def __init__(self, base_url, token, **kwargs):
            self.base_url = base_url

        def call(self, verb, payload, *, raise_on_connect_error=False):
            url = httpx.URL(self.base_url).copy_with(path="/v1/search")
            raise httpx.ConnectError(
                "service stopped", request=httpx.Request("POST", url),
            )

        def close(self):
            pass

    monkeypatch.setattr(mcp, "ContinuityClient", FakeContinuity)
    connection = mcp._LocalConnection(first, home, "token-x", "codex-x")

    assert connection.call("search", {}) == {
        "status": "unknown",
        "error": "transport_unavailable",
    }
    connection.close()


def test_local_lease_rediscovers_service_after_service_unavailable(tmp_path, monkeypatch):
    from urllib.error import URLError

    from jiuwen_memory_entry.local.discovery import ServiceUnavailable

    home = MemoryHome(tmp_path / "home")
    discovery = discovery_module.Discovery(
        pid=1, port=4321, protocol=1, instance_nonce="first", home=str(home), started_at=0.0,
    )
    import jiuwen_memory_adapter.continuity.mcp as mcp

    class MovedService:
        @staticmethod
        def lease(client_id):
            raise ServiceUnavailable("service moved") from URLError(
                ConnectionRefusedError("connection refused")
            )

    class CurrentService:
        def __init__(self):
            self.leases = []

        def lease(self, client_id):
            self.leases.append(client_id)

    connection = mcp._LocalConnection(discovery, home, "token-x", "codex-x")
    connection._service = MovedService()
    current = CurrentService()

    def refresh(expected):
        assert expected is connection._service
        connection._service = current

    monkeypatch.setattr(connection, "_refresh", refresh)
    connection.lease_service("lease-x")

    assert current.leases == ["lease-x"]
    connection.close()


def test_local_lease_does_not_retry_a_read_timeout(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.discovery import ServiceUnavailable

    home = MemoryHome(tmp_path / "home")
    discovery = discovery_module.Discovery(
        pid=1, port=4321, protocol=1, instance_nonce="first", home=str(home), started_at=0.0,
    )
    import jiuwen_memory_adapter.continuity.mcp as mcp

    class TimedOutService:
        @staticmethod
        def lease(client_id):
            raise ServiceUnavailable("lease timed out") from TimeoutError("read timed out")

    connection = mcp._LocalConnection(discovery, home, "token-x", "codex-x")
    connection._service = TimedOutService()
    monkeypatch.setattr(connection, "_refresh", lambda expected: pytest.fail("must not retry"))

    with pytest.raises(ServiceUnavailable, match="timed out"):
        connection.lease_service("lease-x")
    connection.close()


def test_local_lease_does_not_retry_a_malformed_response(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.discovery import ServiceUnavailable

    home = MemoryHome(tmp_path / "home")
    discovery = discovery_module.Discovery(
        pid=1, port=4321, protocol=1, instance_nonce="first", home=str(home), started_at=0.0,
    )
    import jiuwen_memory_adapter.continuity.mcp as mcp

    class MalformedService:
        @staticmethod
        def lease(client_id):
            raise ServiceUnavailable(
                "memory service returned invalid JSON"
            ) from ValueError("invalid response JSON")

    connection = mcp._LocalConnection(discovery, home, "token-x", "codex-x")
    connection._service = MalformedService()
    monkeypatch.setattr(connection, "_refresh", lambda expected: pytest.fail("must not retry"))

    with pytest.raises(ServiceUnavailable, match="invalid JSON"):
        connection.lease_service("lease-x")
    connection.close()


@pytest.mark.parametrize("url", [
    "http://[2001:db8::1]:8137/portal/agent-mcp",
    "http://user@[::1]:8137/portal/agent-mcp",
    "http://localhost:8137/portal/agent-mcp",
])
def test_portal_mode_requires_a_literal_loopback_endpoint(monkeypatch, url):
    from jiuwen_memory_adapter.continuity.mcp import _connect

    monkeypatch.setenv("JIUWEN_MEMORY_HTTP_URL", url)
    with pytest.raises(ValueError, match="invalid HTTP Portal Agent endpoint"):
        _connect()


def test_refresh_refuses_replacement_service(tmp_path, monkeypatch):
    from dataclasses import replace

    from jiuwen_memory_adapter.continuity.mcp import _LocalConnection

    home = MemoryHome(tmp_path)
    install = home.installs_dir / "codex-x"
    install.mkdir(parents=True)
    (install / "token").write_text("token-y", encoding="utf-8")
    first = discovery_module.Discovery(1, 4321, 1, "old", home.canonical, 0)
    second = replace(first, instance_nonce="new")
    monkeypatch.setattr(discovery_module, "live_discovery", lambda _: second)

    def unavailable(*args, **kwargs):
        raise httpx.ConnectError("service stopped")

    local = _LocalConnection(first, home, "token-x", "codex-x")
    monkeypatch.setattr("jiuwen_memory_adapter.continuity.mcp.ContinuityClient.call", unavailable)
    try:
        assert local.call("search", {})["error"] == "transport_unavailable"
        assert local.discovery == first
        assert local.token == "token-x"
    finally:
        local.close()
