# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Test Worker exit against the Local service and MCP bridge using isolated client files."""

import json
import os
import queue
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from tomllib import load as load_toml

import pytest
import yaml

from jiuwen_memory.api import ConflictError, Scope
from jiuwen_memory_entry.local import cli, discovery, install, swarm
from jiuwen_memory_entry.local._swarm import _held, _read
from jiuwen_memory_entry.local.client import ServiceClient
from jiuwen_memory_entry.local.discovery import _SWARM_GENERATION, _SWARM_SESSION, _confirm_stopping
from jiuwen_memory_entry.local.home import MemoryHome, init_home
from jiuwen_memory_entry.local.hosts.codex import codex_home
from jiuwen_memory_entry.local.install import _load_install
from jiuwen_memory_entry.local.locks import file_lock
from jiuwen_memory_entry.local.portal_agents import operator_url
from jiuwen_memory_entry.local.portal_catalog import save_snapshot
from jiuwen_memory_entry.local.scan import HOST_HOME_VARIABLES
from jiuwen_memory_entry.local.service import LocalService
from jiuwen_memory_entry.local.sync.tasks import SyncTaskStore
from tests.integration.jiuwen_memory_entry.local import portal_server
from tests.integration.jiuwen_memory_entry.local.fixtures import (
    MODEL,
    offline_local_config,
    running_local_service,
    start_pair,
)
from tests.integration.jiuwen_memory_entry.local.portal_server import check_launch
from tests.integration.jiuwen_memory_entry.local.test_portal_connections import (
    Browser,
    agent_launcher,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = MemoryHome(tmp_path / "swarm" / "agent-memory")
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(home.root))
    for name in HOST_HOME_VARIABLES:
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setenv("JIUWEN_CODEX_HOME", str(tmp_path / "codex"))
    assert codex_home() == tmp_path / "codex"
    _initialize(home)
    return home


def _initialize(home, *, swarm_managed=False):
    init_home(
        home, document_root=home.root / "documents", model=MODEL, swarm_managed=swarm_managed,
    )
    config = offline_local_config(home, Scope(org="local", agent="swarm"))
    config["memory_api"]["globals"]["continuity_connectors"] = {}
    home.service_config.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")


def _wait_closed(home, instance=None):
    """Test host waits after releasing the Worker lock. AM close() only signals."""
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if not home.discovery_file.exists() and not _held(home, "local-server.lock"):
            result = _read(home, "swarm-result.json")
            assert result["state"] == "closed"
            if instance is not None:
                assert result["instance_nonce"] == instance.instance_nonce
            return result["pending"]
        time.sleep(0.05)
    raise AssertionError("the service did not complete shutdown")


def test_service_follows_worker_even_when_it_exits_without_closing(home):
    code = """
import os
from contextlib import ExitStack
from jiuwen_memory_entry.local.discovery import ensure_service
from jiuwen_memory_entry.local.home import resolve_home
worker = ExitStack()
ensure_service(resolve_home(), swarm_worker=worker)
os._exit(42)
"""
    worker = subprocess.run(
        [sys.executable, "-c", code], timeout=150, check=False, capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    assert worker.returncode == 42, worker.stderr
    assert not _wait_closed(home)
    assert not (home.run_dir / _SWARM_SESSION).exists()


def _wait_for_child(child, condition):
    deadline = time.monotonic() + 60
    while not condition():
        assert child.poll() is None, child.returncode
        assert time.monotonic() < deadline, "child did not reach the expected state"
        time.sleep(0.05)


def test_worker_crash_while_reload_waits_for_shared_recall(home):
    """Kill the lock owner only after the service enters a real blocking executor close."""
    worker_code = """
import sys
from pathlib import Path
from jiuwen_memory_entry.local.locks import file_lock

run = Path(sys.argv[1])
with file_lock(run / "swarm-worker.lock"):
    (run / "worker-session.json").write_text('{"generation":"reload"}', encoding="utf-8")
    sys.stdin.buffer.read()
"""
    service_code = """
import runpy
import sys
import threading
from pathlib import Path
from unittest.mock import patch
from jiuwen_memory_entry.local.hooks import RecallExecutor

marker = Path(sys.argv[1]) / "run" / "closing"
close = RecallExecutor.close


def stalled_close(self, *, wait=False):
    if wait:
        self.start(lambda: threading.Event().wait(60))
        patch("__main__._SWARM_SHUTDOWN_SECONDS", 1).start()
        marker.touch()
    close(self, wait=wait)


RecallExecutor.close = stalled_close
runpy.run_module("jiuwen_memory_entry.local.service", run_name="__main__", alter_sys=True)
"""
    token = install.step_token(home, install.Installation(
        "reload-test", "jiuwenswarm", "reload-test", Scope(org="local", user="test"), "default",
    ))
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    # Keep the actual process handles, not the Windows venv redirector's handles.
    python = sys.executable
    worker_env = os.environ.copy()
    if os.name == "nt" and sys.base_prefix != sys.prefix:
        python = str(Path(sys.base_prefix) / "python.exe")
        worker_env["__PYVENV_LAUNCHER__"] = sys.executable
    with subprocess.Popen(
        [python, "-c", worker_code, str(home.run_dir)], env=worker_env, stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL, creationflags=flags,
    ) as worker:
        _wait_for_child(worker, (home.run_dir / _SWARM_SESSION).exists)
        env = discovery.service_env(home)
        env[_SWARM_GENERATION] = "reload"
        if python != sys.executable:
            env["__PYVENV_LAUNCHER__"] = sys.executable
        with subprocess.Popen(
            [python, "-c", service_code, str(home.root)], env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, creationflags=flags,
        ) as child:
            try:
                _wait_for_child(
                    child, lambda: _read(home, "swarm-result.json").get("state") == "ready",
                )
                live = discovery.live_discovery(home)
                assert live and live.pid == child.pid
                ServiceClient(live, token).reload()
                _wait_for_child(child, (home.run_dir / "closing").exists)
                assert _held(home, "local-server.lock")
                worker.kill()
                worker.wait(timeout=5)
                assert child.wait(timeout=5) == 1
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)
    result = _read(home, "swarm-result.json")
    assert result.get("instance_nonce") == live.instance_nonce
    assert result.get("state") == "failed"
    assert {"shutdown_timeout", "runtime_close"} <= set(result.get("pending", []))
    assert not _held(home, "local-server.lock")


def test_stalled_sync_exits_at_worker_deadline_and_recovers_on_restart(home):
    """Exercise the dedicated process and real shutdown timer with a non-returning call."""
    # A crashed Dreaming scheduler would make restart wait for its unrelated lease.
    config = yaml.safe_load(home.service_config.read_text(encoding="utf-8"))
    config["memory_api"]["globals"]["memory_consolidation"] = {"enabled": False}
    home.service_config.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    code = """
import runpy
import threading
from unittest.mock import patch
from jiuwen_memory_entry.local.sync import tasks


def stalled(progress):
    progress(1, 2)
    threading.Event().wait(90)
    return {}


class StalledManager(tasks.SyncTaskManager):
    def __init__(self, *args, **kwargs):
        # runpy installs the service as __main__. Shorten both waits only in this child.
        from __main__ import _SWARM_SHUTDOWN_SECONDS

        assert _SWARM_SHUTDOWN_SECONDS == 30
        patch.multiple("__main__", _SWARM_SHUTDOWN_SECONDS=3, _AGENT_DRAIN_SECONDS=1).start()
        super().__init__(*args, **kwargs)
        self.submit("a" * 32, "codex-test", "plan", stalled)


tasks.SyncTaskManager = StalledManager
runpy.run_module("jiuwen_memory_entry.local.service", run_name="__main__", alter_sys=True)
"""
    env = discovery.service_env(home)
    env[_SWARM_GENERATION] = "stalled"
    (home.run_dir / _SWARM_SESSION).write_text('{"generation":"stalled"}', encoding="utf-8")
    store = SyncTaskStore(home.data_dir / "local_sync_tasks.db")
    with ExitStack() as owner:
        owner.enter_context(file_lock(home.run_dir / "swarm-worker.lock"))
        with subprocess.Popen(
            [sys.executable, "-c", code, str(home.root)], env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        ) as child:
            try:
                _wait_for_child(
                    child, lambda: _read(home, "swarm-result.json").get("state") == "ready",
                )
                live = discovery.live_discovery(home)
                assert live and live.home == home.canonical
                assert store.get("a" * 32, "codex-test").get("state") == "running"
                start = time.monotonic()
                owner.close()
                assert child.wait(timeout=10) == 1
                assert time.monotonic() - start >= 2.9
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=10)
    result = _read(home, "swarm-result.json")
    assert result.get("instance_nonce") == live.instance_nonce
    assert result.get("state") == "failed"
    assert {"shutdown_timeout", "sync_tasks"} <= set(result.get("pending", []))
    assert not _held(home, "local-server.lock")
    with ExitStack() as worker:
        restarted = discovery.ensure_service(home, swarm_worker=worker)
        assert restarted.instance_nonce != live.instance_nonce
    assert not _wait_closed(home, restarted)
    record = store.get("a" * 32, "codex-test")
    assert record.get("state") == "interrupted"


def test_force_only_stops_verified_draining_service_after_worker_exit(home):
    code = """
import threading
from jiuwen_memory_entry.local import service
from jiuwen_memory_entry.local.home import resolve_home


def blocked_cleanup(home, *, before_start=False):
    if not before_start:
        threading.Event().wait(30)
    return []


service._suspend_clients = blocked_cleanup
raise SystemExit(service.LocalService(resolve_home()).serve())
"""
    args = ["service", "stop", "--force", "--home", str(home.root)]
    env = discovery.service_env(home)
    env["JIUWEN_MEMORY_HOME"] = str(home.root)
    env[_SWARM_GENERATION] = "test-force"
    (home.run_dir / _SWARM_SESSION).write_text('{"generation":"test-force"}', encoding="utf-8")
    with ExitStack() as owner:
        owner.enter_context(file_lock(home.run_dir / "swarm-worker.lock"))
        with subprocess.Popen(
            [sys.executable, "-c", code], env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        ) as child:
            try:
                deadline = time.monotonic() + 60
                live = discovery.live_discovery(home)
                while live is None and child.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                    live = discovery.live_discovery(home)
                assert live and live.home == home.canonical
                assert cli.main(args) == 1
                owner.close()
                deadline = time.monotonic() + 10
                while not _confirm_stopping(home, live) and time.monotonic() < deadline:
                    time.sleep(0.05)
                assert _confirm_stopping(home, live)
                assert not _confirm_stopping(home, replace(live, instance_nonce="wrong"))
                assert not _confirm_stopping(home, replace(live, pid=live.pid + 1))
                assert discovery.live_discovery(home) is None
                assert cli.main(args) == 0
                assert child.wait(timeout=10) != 0
            finally:
                owner.close()
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=10)


@pytest.fixture
def codex_config(home, tmp_path, monkeypatch):
    # The probe checks for the command, but must never launch the user's client.
    # On POSIX the command and the configuration directory are both named "codex".
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = bin_dir / ("codex.exe" if os.name == "nt" else "codex")
    executable.touch(mode=0o700)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    codex_home().mkdir()
    config = codex_home() / "config.toml"
    config.write_text('model = "user-choice"\n', encoding="utf-8")
    return config


@contextmanager
def _independent_service(directory):
    """Only the independent service's own launcher can request its shutdown."""
    code = """
import sys
import threading
import time
from pathlib import Path
from jiuwen_memory_entry.local.home import MemoryHome
from jiuwen_memory_entry.local.service import LocalService
service = LocalService(MemoryHome(Path(sys.argv[1])).enter_background_directory())


def stop_on_request():
    while not Path(sys.argv[2]).exists():
        time.sleep(0.1)
    service.request_stop()


threading.Thread(target=stop_on_request, daemon=True).start()
raise SystemExit(service.serve())
"""
    signal = directory.run_dir / f"test-stop-{time.monotonic_ns()}"
    with (directory.run_dir / "test.log").open("wb") as log, subprocess.Popen(
        [sys.executable, "-c", code, str(directory.root), str(signal)],
        env=discovery.service_env(directory),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    ) as process:
        try:
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline and process.poll() is None:
                live = discovery.live_discovery(directory)
                if live is not None:
                    yield live
                    return
                time.sleep(0.05)
            pytest.fail("independent service did not start")
        finally:
            signal.touch()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
                raise


def test_standalone_keeps_its_service_and_codex_when_worker_exits(home, codex_config, monkeypatch):
    # The two live bridges below exercise the launch command and the actual handshake.
    monkeypatch.setattr(install, "check_bridge", check_launch)
    with _independent_service(home) as original:
        result = install.connect(home, "codex", hooks=False, confirm=lambda _: True)
        assert result.state == "complete", result
        before = codex_config.read_bytes()
        token_file = home.installs_dir / result.install_id / "token"
        token = token_file.read_text(encoding="utf-8").strip()
        with start_pair(
            _open_bridge(home, result.install_id),
            _open_bridge(home, result.install_id, frozen=True),
        ) as (external, packaged):
            with monkeypatch.context() as runtime, ExitStack() as worker:
                # Simulate the packaging flag. Both bridges are real stdio child processes.
                runtime.setattr(sys, "frozen", True, raising=False)
                borrowed = discovery.ensure_service(home, swarm_worker=worker)
                assert not borrowed.started_by_worker
                assert borrowed.instance_nonce == original.instance_nonce
                assert borrowed.pid == original.pid
            assert packaged.wait(timeout=15) == 0
            assert not packaged.stdin.closed
            assert external.poll() is None
        assert not (home.run_dir / _SWARM_SESSION).exists()
        assert discovery.live_discovery(home) == borrowed
        assert ServiceClient(original, token).authenticates_installation(result.install_id)
        assert codex_config.read_bytes() == before

    # The same library is now started by a Worker, not a fresh or reserved directory.
    with ExitStack() as worker:
        owned = discovery.ensure_service(home, swarm_worker=worker)
        assert owned.started_by_worker
        assert owned.instance_nonce != original.instance_nonce
        assert ServiceClient(owned, token).authenticates_installation(result.install_id)
        assert not _load_install(home, result.install_id).worker_scoped
    assert not _wait_closed(home, owned)
    assert codex_config.read_bytes() == before
    assert token_file.read_text(encoding="utf-8").strip() == token
    with _independent_service(home) as manual:
        assert ServiceClient(manual, token).authenticates_installation(result.install_id)


def _bridge_reply(process, request_id, deadline):
    responses = queue.Queue()
    threading.Thread(
        target=lambda: responses.put(process.stdout.readline()), daemon=True,
    ).start()
    response = responses.get(timeout=max(0, deadline - time.monotonic()))
    assert response, "MCP bridge closed before replying"
    reply = json.loads(response)
    assert reply.get("id") == request_id and "result" in reply
    return reply.get("result")


@contextmanager
def _open_bridge(home, key, *, frozen=False):
    """Simulate a host that keeps stdin open even after its settings are restored."""
    with (codex_home() / "config.toml").open("rb") as config:
        launch = load_toml(config)["mcp_servers"]["jiuwen-memory"]
    assert launch["env"]["JIUWEN_MEMORY_INSTALL"] == key
    assert launch["command"] == sys.executable
    assert launch["args"] == ["-m", "jiuwen_memory_adapter.continuity.mcp"]
    args = launch["args"]
    if frozen:
        # Load the SDK's native Windows dependencies from the real test environment.
        # Only the AM bridge should observe the simulated frozen entry point.
        args = [
            "-c", "import sys,runpy,mcp; sys.frozen=True; "
            "runpy.run_module('jiuwen_memory_adapter.continuity.mcp', run_name='__main__')",
        ]
    request = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                   "clientInfo": {"name": "test", "version": "1"}},
    }
    with (home.run_dir / f"bridge-{frozen}.log").open("wb") as log, subprocess.Popen(
        [launch["command"], *args], env={**os.environ, **launch["env"]}, cwd=home.run_dir,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    ) as process:
        try:
            deadline = time.monotonic() + 60
            process.stdin.write((json.dumps(request) + "\n").encode())
            process.stdin.flush()
            _bridge_reply(process, 1, deadline)
            process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            process.stdin.write(b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n')
            process.stdin.flush()
            listed = _bridge_reply(process, 2, deadline)
            tools = {tool.get("name") for tool in listed.get("tools", [])}
            assert {"agent_memory_add", "agent_memory_search"} <= tools
            yield process
        finally:
            if process.poll() is None:
                process.stdin.close()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)
                    raise


def test_running_bridge_recovers_after_install_token_rotation(home, codex_config, monkeypatch):
    monkeypatch.setattr(install, "check_bridge", check_launch)
    service = LocalService(home)
    with running_local_service(service) as live:
        connected = install.connect(home, "codex", hooks=False, confirm=lambda _: True)
        assert connected.state == "complete"
        key = connected.install_id
        record = _load_install(home, key)
        old_token = (home.installs_dir / key / "token").read_text(encoding="utf-8").strip()
        with _open_bridge(home, key) as bridge:
            new_token = install.step_token(home, record, replace_token=True)
            assert not ServiceClient(live, old_token).authenticates_installation(key)
            assert ServiceClient(live, new_token).authenticates_installation(key)

            def call(request_id, name, arguments):
                request = {
                    "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                }
                bridge.stdin.write((json.dumps(request) + "\n").encode())
                bridge.stdin.flush()
                reply = _bridge_reply(bridge, request_id, time.monotonic() + 10)
                assert not reply.get("isError")
                return json.loads(reply["content"][0]["text"])

            marker = "rotationcheck546"
            written = call(3, "agent_memory_add", {"content": marker})
            assert isinstance(written, list) and len(written) == 1, written
            install.step_token(home, record, replace_token=True)
            found = call(4, "agent_memory_search", {"query": marker})
            assert [item["content"] for item in found["items"]] == [marker]
            files = (home.root / "documents").rglob("*.md")
            assert sum(path.read_text(encoding="utf-8").count(marker) for path in files) == 1

            install.disconnect(home, key)

            def decline(_prompt):
                assert _load_install(home, key).state == install.STATE_INSTALLING
                assert call(5, "agent_memory_search", {"query": marker})["error"] == "http_401"
                return False

            generation = service.reload_generation
            aborted = install.connect(home, "codex", hooks=False, confirm=decline)
            assert aborted.state == "aborted" and aborted.install_id == key
            # Wait for the actual reload instead of racing the HTTP port rebind with searches.
            deadline = time.monotonic() + 10
            while service.reload_generation <= generation or service.reloading:
                assert time.monotonic() < deadline, "service did not reload after cancellation"
                time.sleep(0.05)
            assert call(6, "agent_memory_search", {"query": marker})["error"] == "http_401"
        assert bridge.returncode == 0


def test_shutdown_revokes_codex_and_reconnects_only_with_consent(home, codex_config, monkeypatch):
    # Check startup with the live bridge held open through shutdown, then verify real recovery.
    monkeypatch.setattr(install, "check_bridge", check_launch)
    config = codex_config
    skill = config.parent / "skills" / "jiuwen-memory"
    with ExitStack() as worker:
        service = discovery.ensure_service(home, swarm_worker=worker)
        assert isinstance(service, discovery.Discovery)
        assert discovery.ensure_service(home).pid == service.pid
        assert not discovery.ensure_service(home).started_by_worker
        with pytest.raises(ConflictError), ExitStack() as duplicate:
            discovery.ensure_service(home, swarm_worker=duplicate)
        connected = install.connect(home, "codex", hooks=False, confirm=lambda _: True)
        assert connected.state == "complete", connected
        key = connected.install_id
        record = _load_install(home, key)
        assert not record.swarm_restore
        assert (skill / "SKILL.md").is_file() and (skill / ".jiuwen-memory.json").is_file()
        browser = Browser(f"http://127.0.0.1:{service.port}")
        browser.bootstrap(operator_url(home))
        assert browser.agents()["swarm_managed"]
        chosen = browser.agents("set_restore", target=key, swarm_restore=True)
        assert chosen["swarm_restore"] == [key]
        token_path = home.installs_dir / key / "token"
        token = token_path.read_text(encoding="utf-8").strip()
        client = ServiceClient(service, token)
        client.lease("provider-one")
        client.release("provider-one")
        assert discovery.ensure_service(home).instance_nonce == service.instance_nonce
        assert client.authenticates_installation(key)
        scope = asdict(replace(record.actor, space=record.project))
        content = "remember the Swarm shutdown test"
        status, result = client.post("/v1/add", {"scope": scope, "content": content})
        assert status == 200, result
        other_home = home.root.parent / "other-codex"
        with monkeypatch.context() as other:
            other.setenv("JIUWEN_CODEX_HOME", str(other_home))
            operator_url(home)
        with _open_bridge(home, key) as bridge:
            assert bridge.poll() is None
            worker.close()
            assert bridge.wait(timeout=15) == 0
            assert not bridge.stdin.closed
    worker.close()  # Idempotent, even with an active Portal session at shutdown.
    assert not _wait_closed(home, service)
    with pytest.raises(discovery.ServiceUnavailable, match="jiuwen-memory service start"):
        discovery.ensure_service(home, timeout=5.0)
    assert not home.discovery_file.exists()
    assert _load_install(home, key).swarm_pending == "paused"
    assert config.read_text(encoding="utf-8").strip() == 'model = "user-choice"'
    assert not skill.exists()
    assert not (home.run_dir / _SWARM_SESSION).exists()

    with ExitStack() as next_worker:
        # A GUI Worker inherits no shell home, and another Portal may have updated
        # the last operator snapshot. Only the original authorized directory may change.
        with monkeypatch.context() as gui:
            gui.delenv("JIUWEN_CODEX_HOME")
            gui.delenv("CODEX_HOME", raising=False)
            restarted = discovery.ensure_service(home, swarm_worker=next_worker)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            current = _load_install(home, key)
            if current.swarm_pending in {"", "restore_failed"}:
                break
            time.sleep(0.1)
        assert current.state == "connected" and current.actor == record.actor
        assert (skill / "SKILL.md").is_file() and (skill / ".jiuwen-memory.json").is_file()
        assert not other_home.exists()
        assert "mcp_servers" in config.read_text(encoding="utf-8")
        assert not ServiceClient(restarted, token).authenticates_installation(key)
        fresh = ServiceClient(restarted, token_path.read_text(encoding="utf-8").strip())
        assert fresh.authenticates_installation(key)
        browser = Browser(f"http://127.0.0.1:{restarted.port}")
        browser.bootstrap(operator_url(home))
        restored = browser.perform("status")["codex", ""]
        assert restored["status"] == "connected" and restored["verify_target"] == key
        # A second Portal can replace this launch before the first full scan.
        original = config.read_text(encoding="utf-8")
        config.write_text(original.replace(key, "codex-ffffffffffffffff"), encoding="utf-8")
        switched = browser.perform("status")["codex", ""]
        assert switched["status"] == "not_connected" and "verify_target" not in switched
        config.write_text(original, encoding="utf-8")
        # A background scan publishes to disk without touching the Portal's own snapshot.
        found = {"host": "codex", "instance": asdict(current.instance)}
        save_snapshot(home, {"at": time.time_ns(), "instances": [found]})
        scanned = browser.perform("status")["codex", ""]
        assert scanned["status"] == "connected" and scanned["verify_target"] == key
        assert browser.agents()["worker_connections"] == [key]
        assert browser.agents("set_restore", target=key, swarm_restore=False)["swarm_restore"] == []
        enabled = browser.agents("set_restore", target=key, swarm_restore=True)
        assert enabled["swarm_restore"] == [key]
        save_snapshot(home, {"at": time.time_ns(), "instances": []})
        assert browser.perform("status")["codex", ""]["status"] == "unverified"
        status, result = fresh.post("/v1/list", {"scope": scope})
        assert status == 200 and content in str(result), result
        install.disconnect(home, key)
        assert not skill.exists()
        assert not _load_install(home, key).swarm_restore
    assert not _wait_closed(home, restarted)
    assert not home.discovery_file.exists()
    assert not _load_install(home, key).swarm_pending


def test_portal_confirms_dsh_web_replacement_during_swarm_restore(home, tmp_path, monkeypatch):
    """Replace an edited DSH Web UI entry only after the Portal confirms the current plan."""
    monkeypatch.setenv("PATH", str(tmp_path))
    with portal_server.isolated_launchers():
        agent_launcher(tmp_path, "dsh")
    web = tmp_path / "JIUWEN_DSH_HOME" / "profiles" / "web"
    web.mkdir(parents=True)
    (web / "cordis.yml").write_text("[]\n", encoding="utf-8")
    patch_file = web / "cordis.patch.yml"
    unrelated = {"id": "user", "name": "user-plugin"}
    patch_file.write_text(yaml.safe_dump([unrelated]), encoding="utf-8")

    worker = ExitStack()
    try:
        service = discovery.ensure_service(home, swarm_worker=worker)
        browser = Browser(f"http://127.0.0.1:{service.port}")
        browser.bootstrap(operator_url(home))
        available = browser.perform("scan")["dsh", "web"]
        assert available["status"] == "available"
        connected = browser.perform(
            "connect", target=available["target"], swarm_restore=True,
        )["dsh", "web"]
        key = connected["target"]
        assert browser.agents()["swarm_restore"] == [key]
        before = _load_install(home, key)
        patches = yaml.safe_load(patch_file.read_text(encoding="utf-8"))
        plugin = None
        for item in patches:
            if not isinstance(item, dict):
                continue
            inserts = item.get("insert")
            if not inserts:
                continue
            candidate = inserts[0]
            if candidate.get("config", {}).get("serverName") == "jiuwen-memory":
                plugin = candidate
                break
        assert plugin is not None
        plugin["config"]["user_note"] = "edited"
        patch_file.write_text(yaml.safe_dump(patches), encoding="utf-8")
        edited = patch_file.read_bytes()
    finally:
        worker.close()
    assert _wait_closed(home, service) == [key]
    assert patch_file.read_bytes() == edited

    with ExitStack() as next_worker:
        restarted = discovery.ensure_service(home, swarm_worker=next_worker)
        browser = Browser(f"http://127.0.0.1:{restarted.port}")
        browser.bootstrap(operator_url(home))
        agents = browser.agents()
        pending = next(
            card for card in agents["clients"]
            if card["host"] == "dsh" and card["variant"] == "web"
        )
        assert pending["status"] == "cleanup"
        assert not pending["target"] and "verify_target" not in pending
        confirmation = agents["confirmation"]
        assert agents["swarm_pending"] == [
            {"host": "dsh", "target": key, "state": "cleanup"}
        ]
        assert confirmation["operation"] == "restore"
        assert confirmation["install_id"] == key
        assert confirmation["variant"] == "web"
        assert len(confirmation["items"]) == 1
        replacement = confirmation["items"][0]
        assert replacement["layer"] == "mcp"
        assert replacement["action"] == "replace"
        assert replacement["name"].startswith("jiuwen-memory-")
        assert replacement["path"] == str(patch_file.resolve())
        assert patch_file.read_bytes() == edited

        plugin["config"]["user_note"] = "changed-again"
        patch_file.write_text(yaml.safe_dump(patches), encoding="utf-8")
        changed = patch_file.read_bytes()
        stale = browser.wait_for_agent_action(
            "retry_swarm",
            browser.agents(
                "retry_swarm",
                target=key,
                replace=True,
                replacement_token=confirmation["replacement_token"],
            ),
        )
        assert not stale["busy"]
        assert stale["confirmation"]["operation"] == "restore"
        assert stale["confirmation"]["replacement_token"] != confirmation["replacement_token"]
        assert patch_file.read_bytes() == changed

        latest = stale["confirmation"]["replacement_token"]
        confirmed = browser.wait_for_agent_action(
            "retry_swarm",
            browser.agents(
                "retry_swarm", target=key, replace=True, replacement_token=latest,
            ),
        )
        assert not confirmed["busy"]
        assert "replacement_required" not in confirmed["issues"]
        assert confirmed["confirmation"] is None
        assert not browser.agents()["swarm_pending"]
        assert _load_install(home, key).state == "connected"
        final = yaml.safe_load(patch_file.read_text(encoding="utf-8"))
        assert unrelated in final
        restored = _load_install(home, key)
        assert (
            restored.install_id,
            restored.actor,
            restored.project,
            restored.capture,
            restored.hooks,
            restored.sync,
            restored.swarm_restore,
        ) == (
            before.install_id,
            before.actor,
            before.project,
            before.capture,
            before.hooks,
            before.sync,
            before.swarm_restore,
        )
        restored_plugins = []
        for patch in final:
            if not isinstance(patch, dict):
                continue
            restored_plugins.extend(patch.get("insert", []))
        assert all(
            "user_note" not in item.get("config", {})
            for item in restored_plugins
        )
    assert not _wait_closed(home, restarted)
    assert patch_file.is_file()


def test_portal_restores_only_after_conflicting_config_is_resolved(home, codex_config):
    """Exercise the same operator session and Portal actions as the Agents page."""
    worker = ExitStack()
    try:
        service = discovery.ensure_service(home, swarm_worker=worker)
        browser = Browser(f"http://127.0.0.1:{service.port}")
        browser.bootstrap(operator_url(home))
        available = browser.perform("scan")["codex", ""]
        assert available["status"] == "available"
        connected = browser.perform(
            "connect", target=available["target"], swarm_restore=True,
        )["codex", ""]
        key = connected["target"]
        assert browser.agents()["swarm_restore"] == [key]
        original = codex_config.read_text(encoding="utf-8")
        edited = original.replace("command =", 'extra = "custom"\ncommand =')
        assert edited != original
        codex_config.write_text(edited, encoding="utf-8")
    finally:
        worker.close()
    assert _wait_closed(home, service) == [key]
    assert codex_config.read_text(encoding="utf-8") == edited
    with ExitStack() as next_worker:
        restarted = discovery.ensure_service(home, swarm_worker=next_worker)
        browser = Browser(f"http://127.0.0.1:{restarted.port}")
        browser.bootstrap(operator_url(home))
        pending = browser.perform("status", expected_issues=("replacement_required",))["codex", ""]
        assert pending["status"] == "cleanup"
        assert not pending["target"] and "verify_target" not in pending
        assert browser.agents()["swarm_pending"] == [
            {"host": "codex", "target": key, "state": "cleanup"}
        ]
        assert codex_config.read_text(encoding="utf-8") == edited
        assert browser.perform("scan")["codex", ""]["status"] == "cleanup"
        codex_config.write_text(original, encoding="utf-8")
        assert browser.perform("scan")["codex", ""]["status"] == "connected"
        assert not browser.agents()["swarm_pending"]
        assert _load_install(home, key).state == "connected"
        assert "mcp_servers" in codex_config.read_text(encoding="utf-8")
    assert not _wait_closed(home, restarted)
    assert codex_config.read_text(encoding="utf-8").strip() == 'model = "user-choice"'


def test_swarm_timeout_kills_only_owned_server(home, monkeypatch):
    children = []

    def track_launch(directory, *, swarm_process, **options):
        def register(child):
            children.append(child)
            swarm_process(child)

        return discovery.ensure_service(directory, swarm_process=register, **options)

    monkeypatch.setattr(swarm, "ensure_service", track_launch)
    home = MemoryHome(home.root.with_name("managed-agent-memory"))
    _initialize(home, swarm_managed=True)
    owner = swarm.SwarmLocalService(home)
    instance = owner.start()
    child = children[-1]
    assert child.pid == instance.pid and child.poll() is None
    outcome = owner.close(timeout=0)
    assert outcome.get("state") == "killed"
    assert child.poll() is not None
    assert not _held(home, "local-server.lock")
