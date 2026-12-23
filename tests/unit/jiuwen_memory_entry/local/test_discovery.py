"""Discovery file and service environment (F17 D2 / D6)."""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from jiuwen_memory_entry.local.discovery import (
    PROTOCOL_VERSION,
    Discovery,
    ServiceUnavailable,
    clear_discovery,
    ensure_service,
    live_discovery,
    probe,
    read_discovery,
    service_env,
    write_discovery,
)
from jiuwen_memory_entry.local.home import MemoryHome

pytestmark = pytest.mark.unit


def _home(tmp_path) -> MemoryHome:
    home = MemoryHome(tmp_path / "home")
    home.run_dir.mkdir(parents=True)
    return home


def _discovery(**overrides) -> Discovery:
    values = {
        "pid": 42,
        "port": 5000,
        "protocol": PROTOCOL_VERSION,
        "instance_nonce": "nonce-a",
        "home": "/tmp/home",
        "started_at": 1.0,
    }
    values.update(overrides)
    return Discovery(**values)


def test_discovery_roundtrip_and_clear(tmp_path):
    home = _home(tmp_path)
    assert read_discovery(home) is None
    write_discovery(home, _discovery(home=str(home.root)))
    loaded = read_discovery(home)
    assert loaded is not None and loaded.instance_nonce == "nonce-a"
    if os.name != "nt":
        assert home.discovery_file.stat().st_mode & 0o777 == 0o600
    clear_discovery(home, nonce="other")
    assert read_discovery(home) is not None, "nonce mismatch must not delete the file"
    clear_discovery(home, nonce="nonce-a")
    assert read_discovery(home) is None


def test_malformed_discovery_is_ignored(tmp_path):
    home = _home(tmp_path)
    home.discovery_file.write_text("{not json", encoding="utf-8")
    assert read_discovery(home) is None
    home.discovery_file.write_text(json.dumps({"pid": "x"}), encoding="utf-8")
    assert read_discovery(home) is None


class _HealthStub:
    def __init__(self, payload: dict):
        stub = self
        self.payload = payload

        class Handler(BaseHTTPRequestHandler):
            def do_get(self):
                body = json.dumps(stub.payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):  # noqa: D401
                pass

        setattr(Handler, "do_GET", Handler.do_get)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def test_probe_requires_matching_nonce_and_home(tmp_path):
    home = _home(tmp_path)
    with _HealthStub(
        {"home": str(home.root.resolve()), "instance_nonce": "nonce-a", "protocol": 1}
    ) as stub:
        matching = _discovery(port=stub.port, home=str(home.root.resolve()))
        assert probe(matching) is True
        assert probe(
            _discovery(port=stub.port, home=str(home.root.resolve()), instance_nonce="other")
        ) is False
    with _HealthStub({"home": "/somewhere/else", "instance_nonce": "nonce-a"}) as stub:
        assert probe(
            _discovery(port=stub.port, home=str(home.root.resolve()), instance_nonce="nonce-a")
        ) is False


def test_service_env_inherits_only_declared_variables(tmp_path, monkeypatch):
    home = _home(tmp_path)
    home.service_config.write_text(
        "memory_api:\n  globals:\n    llm_api_key: '${JIUWEN_TEST_KEY}'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("JIUWEN_TEST_KEY", "secret")
    monkeypatch.setenv("UNRELATED_VARIABLE", "must-not-leak")
    env = service_env(home)
    assert env["JIUWEN_TEST_KEY"] == "secret"
    assert "UNRELATED_VARIABLE" not in env
    assert env["PYTHONUNBUFFERED"] == "1"


def test_live_discovery_uses_probe(tmp_path):
    home = _home(tmp_path)
    with _HealthStub(
        {"home": str(home.root.resolve()), "instance_nonce": "nonce-a", "protocol": 1}
    ) as stub:
        write_discovery(
            home, _discovery(port=stub.port, home=str(home.root.resolve()))
        )
        assert live_discovery(home) is not None
        assert ensure_service(home).port == stub.port
    assert live_discovery(home) is None, "stale discovery must not count as live"


@pytest.mark.parametrize("stale", [False, True])
def test_default_discovery_never_starts_or_replaces_a_service(tmp_path, monkeypatch, stale):
    from jiuwen_memory_entry.local import discovery

    home = _home(tmp_path)
    if stale:
        write_discovery(home, _discovery(home=home.canonical))
    before = read_discovery(home)
    monkeypatch.setattr(discovery, "probe", lambda _: False)
    monkeypatch.setattr(discovery, "_start_locked", lambda *_: pytest.fail("unexpected startup"))
    with pytest.raises(ServiceUnavailable, match="jiuwen-memory service start"):
        ensure_service(home, timeout=5.0)
    assert not home.start_lock.exists()
    assert read_discovery(home) == before


def test_local_service_prefers_the_previous_published_port(tmp_path):
    from jiuwen_memory_entry.local.service import LocalService, write_preferred_port

    home = _home(tmp_path)
    write_preferred_port(home, 43210)

    assert LocalService(home).preferred_port == 43210


def test_local_service_falls_back_and_republishes_when_preferred_port_is_busy(
    tmp_path, monkeypatch,
):
    from jiuwen_memory_entry.local import service as service_module

    home = _home(tmp_path)
    service_module.write_preferred_port(home, 43210)
    attempts = []

    class FakeServer:
        server_address = ("127.0.0.1", 54321)

    def bind(address, _handler):
        attempts.append(address[1])
        if address[1]:
            raise OSError("address already in use")
        return FakeServer()

    monkeypatch.setattr(service_module, "_BoundedThreadingHTTPServer", bind)
    service = service_module.LocalService(home)
    bound = service.bind_server(SimpleNamespace(handler_cls=lambda: None))

    assert attempts == [43210, 0]
    assert bound.server_address[1] == 54321
    assert service_module.read_preferred_port(home) == 54321


def test_local_service_recreates_run_directory_when_recording_its_port(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local import service as service_module

    home = MemoryHome(tmp_path / "home")

    class FakeServer:
        server_address = ("127.0.0.1", 54321)

    monkeypatch.setattr(
        service_module, "_BoundedThreadingHTTPServer",
        lambda _address, _handler: FakeServer(),
    )
    service = service_module.LocalService(home)
    service.bind_server(SimpleNamespace(handler_cls=lambda: None))

    assert service_module.read_preferred_port(home) == 54321


def test_local_service_starts_when_recording_its_port_fails(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local import service as service_module

    home = _home(tmp_path)

    def fail_to_record_port(*_args):
        raise OSError("read-only")

    class FakeServer:
        server_address = ("127.0.0.1", 54321)

    monkeypatch.setattr(
        service_module, "_BoundedThreadingHTTPServer",
        lambda _address, _handler: FakeServer(),
    )
    monkeypatch.setattr(
        service_module, "write_preferred_port",
        fail_to_record_port,
    )
    service = service_module.LocalService(home)

    bound = service.bind_server(SimpleNamespace(handler_cls=lambda: None))

    assert bound.server_address[1] == 54321
    assert service.preferred_port == 54321


@pytest.mark.parametrize("exit_code", [0, 1, 3])
def test_failed_start_leaves_a_diagnosable_service_log(tmp_path, monkeypatch, exit_code):
    """A start failure must keep the service's stderr instead of discarding it."""
    from jiuwen_memory_entry.local import discovery as discovery_module

    home = MemoryHome(tmp_path / "home")
    home.run_dir.mkdir(parents=True)
    home.service_config.write_text("memory_api: {}\n", encoding="utf-8")

    class _Dead:
        returncode = exit_code

        @staticmethod
        def poll():
            return exit_code

    def fake_spawn(home_arg, command_arg, kwargs, detached, allow_systemd_arg):
        os.write(kwargs["stderr"], b"Traceback: service failed to assemble\n")
        return _Dead(), detached, None

    monkeypatch.setattr(discovery_module, "_spawn", fake_spawn)
    with pytest.raises(discovery_module.ServiceUnavailable) as error:
        discovery_module.ensure_service(home, timeout=30, allow_start=True)
    log = discovery_module.service_log_path(home)
    assert log.is_file(), "no service log was written"
    assert "Traceback" in log.read_text(encoding="utf-8")
    if os.name != "nt":
        assert log.stat().st_mode & 0o777 == 0o600
    assert str(log) in str(error.value)
    assert log.read_text(encoding="utf-8").count("service failed to assemble") == 1


def test_successful_systemd_handoff_waits_for_same_service(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local import discovery as discovery_module

    home = _home(tmp_path)
    launched = []
    process = SimpleNamespace(poll=lambda: 0, returncode=0)
    expected = _discovery(home=str(home.root))

    def launch(*args, **kwargs):
        launched.append(process)
        return process, "systemd", "memory.service"

    probes = iter([None, None, None, expected])
    monkeypatch.setattr(discovery_module, "live_discovery", lambda _: next(probes))
    monkeypatch.setattr(discovery_module, "_launch", launch)
    assert discovery_module.ensure_service(home, allow_start=True) == expected
    assert launched == [process]


@pytest.mark.parametrize("state", [b"failed", b"inactive", b"active", b""])
def test_systemd_start_failure_reports_log_without_relaunch(tmp_path, monkeypatch, state):
    from jiuwen_memory_entry.local import discovery as discovery_module

    home = _home(tmp_path)
    log = discovery_module.service_log_path(home)
    launches = []
    probes = []
    elapsed = []

    def launch(command, **kwargs):
        launches.append(command)
        return SimpleNamespace(poll=lambda: 0, returncode=0)

    def status(command, **kwargs):
        probes.append(command)
        return SimpleNamespace(stdout=state + b"\n")

    clock = SimpleNamespace(monotonic=lambda: sum(elapsed), sleep=elapsed.append)
    monkeypatch.setattr(discovery_module, "time", clock)
    monkeypatch.setattr(discovery_module, "_windows", lambda: False)
    linux = SimpleNamespace(platform="linux", executable="python")
    monkeypatch.setattr(discovery_module, "sys", linux)
    monkeypatch.setattr(discovery_module.shutil, "which", lambda name: name)
    monkeypatch.setattr(discovery_module.subprocess, "Popen", launch)
    monkeypatch.setattr(discovery_module.subprocess, "run", status)
    with pytest.raises(discovery_module.ServiceUnavailable) as error:
        discovery_module.ensure_service(home, timeout=2, allow_start=True)

    assert str(log) in str(error.value)
    assert len(launches) == 1
    launcher = launches[0]
    assert f"--property=StandardError=append:{log}" in launcher
    unit = launcher[launcher.index("--unit") + 1]
    assert probes[0] == ["systemctl", "--user", "is-active", unit]
    if state in (b"failed", b"inactive"):
        assert not elapsed, "a stopped unit should not consume the readiness timeout"
        assert unit in str(error.value)
    else:
        assert sum(elapsed) >= 2, "a running unit or unavailable user bus needs a readiness wait"
        assert len(probes) == 2
        assert "did not become ready" in str(error.value)


def test_launch_anchors_relative_home_without_changing_caller_cwd(tmp_path, monkeypatch):
    from pathlib import Path

    from jiuwen_memory_entry.local import discovery

    home = _home(tmp_path)
    monkeypatch.chdir(tmp_path)
    relative = MemoryHome(Path(home.root.name))
    commands = []

    def spawn(_home, command, _kwargs, detached, _allow_systemd):
        commands.append(command)
        return None, detached, None

    monkeypatch.setattr(discovery, "_spawn", spawn)
    ready = _discovery(home=str(home.root))
    monkeypatch.setattr(discovery, "live_discovery", lambda _: ready if commands else None)
    assert discovery.ensure_service(relative, timeout=5, allow_start=True) == ready
    assert commands[0][-1] == str(home.root), "detached launcher must receive an absolute home"
    assert Path.cwd() == tmp_path, "launching the service changed the host directory"


def test_windows_service_prefers_pythonw(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local import discovery as discovery_module
    from jiuwen_memory_entry.local.discovery import _service_interpreter

    home = MemoryHome(tmp_path / "home")
    home.run_dir.mkdir(parents=True)
    python = tmp_path / "python.exe"
    pythonw = tmp_path / "pythonw.exe"
    python.write_text("", encoding="utf-8")
    pythonw.write_text("", encoding="utf-8")
    home.interpreter_file.write_text(str(python), encoding="utf-8")
    monkeypatch.setattr(discovery_module, "_windows", lambda: True)

    assert _service_interpreter(home) == str(pythonw)


def test_windows_service_stays_detached_when_breakaway_is_denied(
    tmp_path, monkeypatch
):
    from jiuwen_memory_entry.local import discovery as discovery_module
    from jiuwen_memory_entry.local.discovery import _spawn

    home = MemoryHome(tmp_path / "home")
    seen: list[int] = []

    class _Process:
        pass

    def popen(_command, *, creationflags, **_kwargs):
        seen.append(creationflags)
        if len(seen) == 1:
            raise OSError("breakaway denied")
        return _Process()

    monkeypatch.setattr(discovery_module, "_windows", lambda: True)
    monkeypatch.setattr(discovery_module.subprocess, "Popen", popen)
    monkeypatch.setattr(
        discovery_module.subprocess, "DETACHED_PROCESS", 0x8, raising=False
    )
    monkeypatch.setattr(
        discovery_module.subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x100, raising=False
    )

    process, state, unit = _spawn(
        home, ["pythonw.exe", "-m", "service"], {"env": {}}, "session", True
    )

    assert isinstance(process, _Process)
    assert state == "degraded"
    assert unit is None
    assert seen == [0x108, 0x8]
