# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""HTTP readiness, request logging, and standalone process shutdown."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jiuwen_memory_entry.http_server import __main__ as http

pytestmark = pytest.mark.unit


@contextmanager
def _endpoint(*, dev=True):
    config = http.load_config([http.OFFLINE])
    if dev:
        config = http.with_local_dev_security(config)
    srv = http.HttpServer.build(config)
    try:
        with srv.open_listener("127.0.0.1", 0) as server:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                yield server.server_port
            finally:
                server.shutdown()
                worker.join()
    finally:
        srv.close()


def _request(port, method, path, body=None):
    client = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        client.request(method, path, body=body)
        response = client.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        client.close()


def test_unconfigured_server_is_live_but_unready():
    with _endpoint(dev=False) as port:
        assert _request(port, "GET", "/healthz")[0] == 200
        status, _, body = _request(port, "GET", "/readyz")
        assert (status, json.loads(body)) == (503, {"status": "unavailable"})


def test_readyz_reports_installed_authentication_and_storage():
    with _endpoint() as port:
        status, _, body = _request(port, "GET", "/readyz")
        assert (status, json.loads(body)) == (200, {"status": "ready"})


def test_readyz_aggregates_installed_storage_failure(monkeypatch):
    from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore

    def unavailable(_store):
        raise RuntimeError("internal backend details")

    with _endpoint() as port:
        monkeypatch.setattr(InMemoryKVStore, "health", unavailable)
        status, _, body = _request(port, "GET", "/readyz")
        assert (status, json.loads(body)) == (503, {"status": "unavailable"})


def test_readiness_single_flight_and_timeout_recovery():
    gate = threading.Event()
    calls = []

    def check():
        calls.append(1)
        assert gate.wait(5)

    probe = http.ReadinessProbe(check, check_timeout=0.1, cache_ttl=0)
    try:
        with ThreadPoolExecutor(max_workers=6) as clients:
            results = list(clients.map(lambda _: probe.run(), range(6)))
        assert results == [False] * 6
        assert len(calls) == 1
    finally:
        gate.set()
    # A caller may still observe the original, overdue check as it completes.
    deadline = time.monotonic() + 2
    while not probe.run():
        assert time.monotonic() < deadline, "the probe did not recover after the gate opened"
    assert len(calls) == 2


def test_cancelled_probe_settles_future_and_permits_recovery():
    calls = 0

    def check():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise asyncio.CancelledError("backend check cancelled")

    probe = http.ReadinessProbe(check, check_timeout=0.05, cache_ttl=0)
    assert not probe.run()
    assert probe.run()
    assert calls == 2


@pytest.mark.parametrize("wait", [False, True])
def test_close_is_bounded_and_releases_runtime_after_active_probe(wait):
    release = threading.Event()
    closed = threading.Event()
    checks = []
    runtime = Mock()

    def check():
        checks.append(1)
        assert release.wait(15)

    def close_runtime(**_):
        assert release.is_set(), "shared storage closed under an active check"
        closed.set()

    def close_host():
        try:
            srv.close(wait=wait)
        except TimeoutError as exc:
            return exc
        return None

    runtime.close.side_effect = close_runtime
    runtime.check_storage_health.side_effect = check
    srv = http.HttpServer(
        http.load_config([http.OFFLINE]), runtime, SimpleNamespace(authenticator=Mock())
    )
    assert not srv.is_ready()
    with ThreadPoolExecutor(max_workers=1) as caller:
        shutdown = caller.submit(close_host)
        try:
            # The caller's timeout is independent of the exception returned by close_host.
            error = shutdown.result(timeout=5)
            if wait:
                assert isinstance(error, TimeoutError) and "readiness" in str(error)
            else:
                assert error is None
            assert not closed.is_set()
            assert not srv.is_ready()
            srv.close(wait=False)
            assert not closed.is_set()
        finally:
            release.set()
    assert closed.wait(2), "the last probe owner must start deferred cleanup"
    assert not srv.is_ready()
    assert len(checks) == 1
    runtime.close.assert_called_once_with(wait=False)


def test_cli_reports_incomplete_readiness_shutdown(monkeypatch, caplog):
    config = http.load_config([http.OFFLINE])
    srv = Mock()
    srv.serve.side_effect = http.ReadinessShutdownTimeout("readiness did not drain")
    monkeypatch.setattr(http.HttpServer, "build", lambda _config: srv)
    monkeypatch.setattr(http, "load_config", lambda _layers: config)

    assert http.main([]) == 1
    assert "HTTP shutdown incomplete" in caplog.text
    assert "refused to start" not in caplog.text


def test_cached_readiness_expires_and_reflects_recovery(monkeypatch):
    now = [0.0]
    calls = []

    def check():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("temporary failure")

    monkeypatch.setattr(http.time, "monotonic", lambda: now[0])
    probe = http.ReadinessProbe(check, cache_ttl=5)
    assert not probe.run()
    now[0] = 4.9
    assert not probe.run()
    assert len(calls) == 1
    now[0] = 5.1
    assert probe.run()


def test_json_response_request_id_matches_access_log_and_urls_are_redacted(caplog):
    with _endpoint() as port, caplog.at_level(logging.INFO, logger=http.access_logger.name):
        status, headers, _ = _request(
            port,
            "POST",
            "/v1/list",
            json.dumps({"scope": {"org": "local", "user": "developer"}}),
        )
        assert status == 200
        assert _request(port, "GET", "/unused/private-value?token=sensitive-query")[0] == 404
        records = [r.getMessage() for r in caplog.records if r.name == http.access_logger.name]
        assert any(
            "route=/v1/list status=200" in line and headers["X-Request-ID"] in line
            for line in records
        )
        assert any("route=other status=404" in line for line in records)
        assert "sensitive-query" not in "\n".join(records)
        assert "private-value" not in "\n".join(records)


def test_head_sends_only_headers():
    with _endpoint() as port:
        client = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            client.request("HEAD", "/v1/list")
            response = client.getresponse()
            assert response.status == 405
            assert int(response.getheader("Content-Length")) > 0
            # HTTPResponse.read() suppresses HEAD bodies client-side. Inspect wire bytes instead.
            assert response.fp.read() == b""
        finally:
            client.close()


@pytest.mark.integration
def test_sigterm_drains_accepted_rpc_and_exits(tmp_path):
    # Exercise the CLI signal handler with an admitted request held at the API boundary.
    # A marker after listener creation provides the ephemeral port and avoids free-port races.
    root = Path(__file__).resolve().parents[3]
    program = """
import sys, time
from pathlib import Path
from jiuwen_memory_entry.http_server import __main__ as http

markers = Path(sys.argv[1])
original = http.invoke_api
open_listener = http.HttpServer.open_listener

def marked_listener(server, host, port):
    listener = open_listener(server, host, port)
    (markers / "port").write_text(str(listener.server_port))
    return listener

def gated_call(*args, **kwargs):
    (markers / "accepted").touch()
    deadline = time.monotonic() + 15
    while not (markers / "release").exists():
        if time.monotonic() >= deadline:
            raise TimeoutError()
        time.sleep(0.02)
    return original(*args, **kwargs)

http.HttpServer.open_listener = marked_listener
http.invoke_api = gated_call
sys.exit(http.main(["--auth-mode", "dev", "--port", "0"]))
"""

    def wait_for(marker):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if marker.exists() and (marker.name != "port" or marker.read_text()):
                return
            assert proc.poll() is None, "server exited before readiness"
            time.sleep(0.02)
        pytest.fail(f"server did not create {marker.name}")

    pythonpath = os.pathsep.join([str(root), str(root / "jiuwen_memory_entry/core")])
    env = dict(os.environ, PYTHONPATH=pythonpath)
    with subprocess.Popen([sys.executable, "-c", program, str(tmp_path)], env=env) as proc:
        try:
            wait_for(tmp_path / "port")
            port = int((tmp_path / "port").read_text())
            with ThreadPoolExecutor(max_workers=1) as callers:
                request = callers.submit(
                    _request,
                    port,
                    "POST",
                    "/v1/list",
                    json.dumps({"scope": {"org": "local", "user": "developer"}}),
                )
                wait_for(tmp_path / "accepted")
                proc.send_signal(signal.SIGTERM)
                # The gate opens only after the accept loop has noticed SIGTERM and closed.
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    try:
                        _request(port, "GET", "/healthz")
                    except OSError:
                        break
                    time.sleep(0.02)
                else:
                    pytest.fail("listener still accepted requests after SIGTERM")
                assert proc.poll() is None
                (tmp_path / "release").touch()
                assert request.result(timeout=5)[0] == 200
            assert proc.wait(timeout=10) == 0
        finally:
            (tmp_path / "release").touch()
            if proc.poll() is None:
                proc.kill()
