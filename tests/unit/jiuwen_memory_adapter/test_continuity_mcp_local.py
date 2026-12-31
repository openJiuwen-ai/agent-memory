"""MCP bridge local discovery (F17 Task 14)."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict

import httpx

# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
import pytest

from jiuwen_memory.api import Scope
from jiuwen_memory_entry.local import discovery as discovery_module
from jiuwen_memory_entry.local.home import MemoryHome
from jiuwen_memory_entry.local.install import Installation, _write_record

pytestmark = pytest.mark.unit


@pytest.fixture
def rotating_install(tmp_path, monkeypatch):
    from jiuwen_memory_adapter.continuity import mcp
    from jiuwen_memory_entry.local.client import ServiceClient

    home = MemoryHome(tmp_path)
    home.service_config.write_text("local:\n  org: local\n", encoding="utf-8")
    actor = Scope(org="local", agent="hermes-1")
    _write_record(home, Installation("hermes-1", "hermes", "hermes-1", actor, "proj"))
    path = home.installs_dir / "hermes-1" / "token"
    path.write_text("old", encoding="utf-8")
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(home.root))
    monkeypatch.setenv("JIUWEN_MEMORY_INSTALL", "hermes-1")
    monkeypatch.delenv("JIUWEN_MEMORY_HTTP_URL", raising=False)
    live = discovery_module.Discovery(1, 4321, 1, "nonce", home.canonical, 0)
    monkeypatch.setattr(discovery_module, "live_discovery", lambda _: live)
    identity = dict(
        actor=asdict(actor), connector_id="hermes-1", project="proj",
        install_id="hermes-1", instance_nonce="nonce",
    )
    calls = []

    def service_request(self, method, endpoint, payload=None):
        calls.append((endpoint, self._token))
        if self._token != "new":
            return 401, {"error": "AuthenticationError"}
        return 200, identity if endpoint == "/local/status" else {}

    def request(self, req, **kwargs):
        token = req.headers["authorization"].split()[1]
        calls.append((req.url.path, token))
        if token != "new":
            return httpx.Response(401, json={"before_dispatch": True})
        return httpx.Response(200, json={"status": "ok"}, request=req)

    monkeypatch.setattr(ServiceClient, "_call", service_request)
    monkeypatch.setattr(httpx.Client, "send", request)
    local, _, _ = mcp._connect()
    path.write_text("new", encoding="utf-8")
    try:
        yield local, calls, path, identity
    finally:
        local.close()


@pytest.mark.parametrize("lease_first", [True, False])
def test_rotation_refreshes_both_clients(rotating_install, lease_first):
    local, calls, _, _ = rotating_install
    if lease_first:
        local.lease_service("bridge")
    assert local.call("add", {}) == {"status": "ok"}
    if not lease_first:
        local.lease_service("bridge")
    assert [path for path, token in calls if token == "old"] == [
        "/local/lease" if lease_first else "/v1/add"
    ]
    assert calls.count(("/v1/add", "new")) == calls.count(("/local/lease", "new")) == 1


@pytest.mark.parametrize("change", [
    "missing", "empty", "unchanged", "revoked", "actor", "project",
    "connector_id", "instance_nonce", "install_id",
])
def test_rotation_preserves_rejection_without_valid_replacement(rotating_install, change):
    local, calls, path, identity = rotating_install
    if change == "missing":
        path.unlink()
    elif change in {"empty", "unchanged", "revoked"}:
        path.write_text({"empty": "", "unchanged": "old", "revoked": "invalid"}[change])
    else:
        identity[change] = "different"
    assert local.call("add", {}) == {"status": "rejected", "error": "http_401"}
    assert [item for item in calls if item[0] == "/v1/add"] == [("/v1/add", "old")]
    assert local.token == "old"


def test_rejected_identity_stays_rejected_on_reconnect(rotating_install, monkeypatch):
    local, _, _, identity = rotating_install
    identity["install_id"] = "different"
    assert local.call("search", {})["error"] == "http_401"

    def refuse(self, request, **kwargs):
        raise httpx.ConnectError("dropped", request=request)

    monkeypatch.setattr(httpx.Client, "send", refuse)
    assert local.call("search", {})["error"] == "transport_unavailable"
    assert local.token == "old"


@pytest.mark.parametrize("status", [200, 401, 403, 409, 500])
def test_rotation_only_replays_actual_401_once(rotating_install, monkeypatch, status):
    local, _, _, _ = rotating_install
    sent = []

    def send(self, request, **kwargs):
        sent.append(request.headers["authorization"])
        body = {"error": "http_401", "before_dispatch": True}
        return httpx.Response(status, json=body, request=request)

    monkeypatch.setattr(httpx.Client, "send", send)
    result = local.call("add", {})
    assert sent == (["Bearer old", "Bearer new"] if status == 401 else ["Bearer old"])
    if status == 401:
        assert result["error"] == "http_401"


def test_rotation_never_replays_an_unmarked_write(rotating_install, monkeypatch):
    local, calls, _, _ = rotating_install

    def send(self, request, **kwargs):
        calls.append(request.url.path)
        return httpx.Response(401, json={"error": "AuthenticationError"})

    monkeypatch.setattr(httpx.Client, "send", send)
    assert local.call("add", {})["error"] == "http_401"
    assert calls == ["/v1/add"]


def test_rotation_lease_waits_for_new_token_without_repeated_denials(rotating_install):
    from jiuwen_memory_entry.local.client import LeaseUnauthorized

    local, calls, path, _ = rotating_install
    path.write_text("old")
    for _ in range(3):
        with pytest.raises(LeaseUnauthorized):
            local.lease_service("bridge")
    assert calls == [("/local/lease", "old")]
    path.write_text("new")
    local.lease_service("bridge")
    assert calls[-1] == ("/local/lease", "new")


def test_rotation_recovers_when_same_token_is_registered_again(rotating_install, monkeypatch):
    from jiuwen_memory_entry.local.client import LeaseUnauthorized, ServiceClient

    local, calls, path, _ = rotating_install
    path.write_text("old")
    with pytest.raises(LeaseUnauthorized):
        local.lease_service("bridge")

    def accepted(self, request, **kwargs):
        return httpx.Response(200, json={"items": []}, request=request)

    def lease(self, client_id):
        calls.append(("recovered", client_id))

    monkeypatch.setattr(httpx.Client, "send", accepted)
    monkeypatch.setattr(ServiceClient, "lease", lease)
    assert local.call("search", {}) == {"items": []}
    local.lease_service("bridge")
    assert calls[-1] == ("recovered", "bridge")


def test_rotation_rejected_candidate_is_checked_once(rotating_install, monkeypatch):
    local, calls, path, _ = rotating_install
    clock = 0
    monkeypatch.setattr("jiuwen_memory_entry.local.client.monotonic", lambda: clock)
    path.write_text("invalid")
    for _ in range(3):
        assert local.call("search", {})["error"] == "http_401"
    assert calls.count(("/local/status", "invalid")) == 1
    for clock in (20, 40, 60):
        assert local.call("search", {})["error"] == "http_401"
    assert calls.count(("/local/status", "invalid")) == 2
    path.write_text("new")
    assert local.call("search", {}) == {"status": "ok"}


@pytest.mark.parametrize("reloading", [False, True])
def test_rotation_pending_registration_recovers_on_next_lease(
    rotating_install, monkeypatch, reloading,
):
    from jiuwen_memory_entry.local.client import LeaseUnauthorized, ServiceClient

    local, calls, _, _ = rotating_install
    clock = 0 if reloading else 5
    monkeypatch.setattr("jiuwen_memory_entry.local.client.monotonic", lambda: clock)
    call = ServiceClient._call

    def register_later(self, method, endpoint, payload=None):
        if endpoint == "/local/status" and clock == 0:
            return 503, {"error": "Reloading"}
        if endpoint == "/local/status" and clock == 5:
            return 401, {"error": "AuthenticationError"}
        return call(self, method, endpoint, payload)

    monkeypatch.setattr(ServiceClient, "_call", register_later)
    if reloading:
        with pytest.raises(LeaseUnauthorized):
            local.lease_service("bridge")
        clock = 5
    with pytest.raises(LeaseUnauthorized):
        local.lease_service("bridge")
    clock = 20
    local.lease_service("bridge")
    assert calls[-1] == ("/local/lease", "new")
    assert calls.count(("/local/lease", "old")) == 1


@pytest.mark.parametrize("interruption", ["close", "reconnect", "truncated"])
def test_rotation_interrupted_validation(rotating_install, monkeypatch, interruption):
    from http.client import IncompleteRead

    from jiuwen_memory_entry.local.client import ServiceClient

    local, calls, _, _ = rotating_install
    call = ServiceClient._call

    def verify(self, method, path):
        if interruption == "truncated":
            raise IncompleteRead(b"")
        if interruption == "close":
            local.close()
        else:
            local._replace_clients(local.discovery, "unrelated")
        return call(self, method, path)

    monkeypatch.setattr(ServiceClient, "_call", verify)
    assert local.call("add", {})["error"] == "http_401"
    assert [item for item in calls if item[0] == "/v1/add"] == [("/v1/add", "old")]
    assert local.token != "new"


def test_rotation_concurrent_401s_share_one_refresh(rotating_install, monkeypatch):
    local, calls, _, _ = rotating_install
    barrier = threading.Barrier(2)
    original = httpx.Client.send

    def send(self, request, **kwargs):
        if request.headers["authorization"] == "Bearer old":
            barrier.wait(timeout=3)
        return original(self, request, **kwargs)

    monkeypatch.setattr(httpx.Client, "send", send)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: local.call("search", {}), range(2)))
    assert results == [{"status": "ok"}] * 2
    assert calls.count(("/local/status", "new")) == 1


def test_rotation_lease_refresh_does_not_close_inflight_search(rotating_install, monkeypatch):
    local, calls, _, _ = rotating_install
    original = httpx.Client.send

    def send(self, request, **kwargs):
        if request.headers["authorization"] == "Bearer old":
            local.lease_service("bridge")
            assert not self.is_closed
        return original(self, request, **kwargs)

    monkeypatch.setattr(httpx.Client, "send", send)
    assert local.call("search", {}) == {"status": "ok"}
    assert calls.count(("/local/status", "new")) == 1
    assert calls.count(("/local/lease", "new")) == 1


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


def _local_bridge_install(tmp_path, monkeypatch):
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
    monkeypatch.setenv("JIUWEN_MEMORY_INSTALL", "codex-x")
    monkeypatch.delenv("AGENT_MEMORY_URL", raising=False)
    monkeypatch.delenv("JIUWEN_MEMORY_HTTP_URL", raising=False)
    return home


class _Clock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.mark.parametrize("failure", ["missing", "unavailable"])
def test_connect_waits_for_restarting_service_then_succeeds(
    tmp_path, monkeypatch, failure,
):
    from jiuwen_memory_entry.local.discovery import ServiceUnavailable

    home = _local_bridge_install(tmp_path, monkeypatch)
    discovery = discovery_module.Discovery(
        pid=1, port=4321, protocol=1, instance_nonce="n",
        home=home.canonical, started_at=0.0,
    )
    responses = iter([failure, failure, discovery])
    calls = []

    def live(_home):
        calls.append(_home)
        response = next(responses)
        if response == "missing":
            return None
        if response == "unavailable":
            raise ServiceUnavailable("service is still restarting")
        return response

    monkeypatch.setattr(discovery_module, "live_discovery", live)
    import jiuwen_memory_adapter.continuity.mcp as mcp

    clock = _Clock()
    monkeypatch.setattr(mcp, "time", clock)
    monkeypatch.setenv("JIUWEN_MEMORY_MCP_CONNECT_WAIT", "12")
    monkeypatch.setattr(mcp, "_CONNECT_RETRY_SECONDS", 0.25)

    client, mode, local = mcp._connect()
    try:
        assert mode == "local"
        assert local.discovery == discovery
        assert local.base_url == "http://127.0.0.1:4321"
        assert local.token == "token-x"
        assert local.default_scope == {"org": "local", "space": "project-x"}
    finally:
        client.close()
    assert len(calls) == 3
    assert clock.sleeps == [0.25, 0.25]


def test_connect_gives_up_with_original_error_after_bounded_wait(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.discovery import ServiceUnavailable

    _local_bridge_install(tmp_path, monkeypatch)
    calls = []

    def live(_home):
        calls.append(_home)
        return None

    monkeypatch.setattr(discovery_module, "live_discovery", live)
    import jiuwen_memory_adapter.continuity.mcp as mcp

    clock = _Clock()
    monkeypatch.setattr(mcp, "time", clock)
    monkeypatch.setenv("JIUWEN_MEMORY_MCP_CONNECT_WAIT", "5")
    monkeypatch.setattr(mcp, "_CONNECT_RETRY_SECONDS", 0.25)
    start = clock.now

    with pytest.raises(
        ServiceUnavailable,
        match="^start the memory service before connecting the MCP bridge$",
    ):
        mcp._connect()
    assert len(calls) > 1
    assert clock.now - start == pytest.approx(5.0)
    assert clock.sleeps == [0.25] * 20


def test_connect_keeps_discovery_failure_message_after_timeout(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.discovery import ServiceUnavailable

    _local_bridge_install(tmp_path, monkeypatch)

    def live(_home):
        raise ServiceUnavailable("service discovery is restarting")

    monkeypatch.setattr(discovery_module, "live_discovery", live)
    import jiuwen_memory_adapter.continuity.mcp as mcp

    clock = _Clock()
    monkeypatch.setattr(mcp, "time", clock)
    monkeypatch.setenv("JIUWEN_MEMORY_MCP_CONNECT_WAIT", "1")
    monkeypatch.setattr(mcp, "_CONNECT_RETRY_SECONDS", 0.25)

    with pytest.raises(ServiceUnavailable, match="^service discovery is restarting$"):
        mcp._connect()
    assert clock.sleeps == [0.25] * 4


@pytest.mark.parametrize("raw", ["inf", "1e309", "nan", "-inf", "abc"])
def test_connect_invalid_wait_falls_back_to_default(tmp_path, monkeypatch, raw):
    from jiuwen_memory_entry.local.discovery import ServiceUnavailable

    _local_bridge_install(tmp_path, monkeypatch)

    def live(_home):
        return None

    monkeypatch.setattr(discovery_module, "live_discovery", live)
    import jiuwen_memory_adapter.continuity.mcp as mcp

    clock = _Clock()
    monkeypatch.setattr(mcp, "time", clock)
    monkeypatch.setenv("JIUWEN_MEMORY_MCP_CONNECT_WAIT", raw)
    monkeypatch.setattr(mcp, "_CONNECT_RETRY_SECONDS", 0.25)
    start = clock.now

    with pytest.raises(
        ServiceUnavailable,
        match="^start the memory service before connecting the MCP bridge$",
    ):
        mcp._connect()
    assert clock.now - start == pytest.approx(15.0)
    assert clock.sleeps == [0.25] * 60


def test_connect_does_not_wait_when_service_is_already_live(tmp_path, monkeypatch):
    home = _local_bridge_install(tmp_path, monkeypatch)
    discovery = discovery_module.Discovery(
        pid=1, port=4321, protocol=1, instance_nonce="n",
        home=home.canonical, started_at=0.0,
    )
    calls = []
    monkeypatch.setattr(
        discovery_module, "live_discovery", lambda _home: calls.append(_home) or discovery,
    )
    import jiuwen_memory_adapter.continuity.mcp as mcp

    clock = _Clock()
    monkeypatch.setattr(mcp, "time", clock)
    monkeypatch.setenv("JIUWEN_MEMORY_MCP_CONNECT_WAIT", "12")

    client, mode, local = mcp._connect()
    try:
        assert mode == "local"
        assert local.discovery == discovery
    finally:
        client.close()
    assert len(calls) == 1
    assert clock.sleeps == []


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

        def call(self, verb, payload, *, raise_on_connect_error=False, raise_on_auth_error=False):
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

        def call(self, verb, payload, *, raise_on_connect_error=False, raise_on_auth_error=False):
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

        def call(self, verb, payload, *, raise_on_connect_error=False, raise_on_auth_error=False):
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

        def call(self, verb, payload, *, raise_on_connect_error=False, raise_on_auth_error=False):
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
