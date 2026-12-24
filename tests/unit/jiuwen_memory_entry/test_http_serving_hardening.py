# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""HTTP route compatibility, request logging, and standalone process shutdown."""

from __future__ import annotations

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

import pytest

from jiuwen_memory_entry.http_server import __main__ as http
from jiuwen_memory_entry.http_server.__main__ import _cli_stop

pytestmark = pytest.mark.unit


class _LoopbackServer(http.HttpServer):
    def listen(self):
        return self._open_listener("127.0.0.1", 0)


@contextmanager
def _endpoint(*, dev=True):
    config = http.load_config([http.OFFLINE])
    if dev:
        config = http.with_local_dev_security(config)
    srv = _LoopbackServer.build(config)
    try:
        with srv.listen() as server:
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


def test_existing_liveness_and_removed_operations():
    with _endpoint(dev=False) as port:
        status, _, body = _request(port, "GET", "/healthz")
        assert (status, json.loads(body)) == (200, {"status": "ok", "profile": "offline"})
        for path in ("/readyz", "/openapi.json", "/v1/admin/keys"):
            assert _request(port, "GET", path)[0] == 404
        for path in ("/v1/admin/keys", "/v1/admin/keys/revoke"):
            assert _request(port, "POST", path, "{}")[0] == 404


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
@pytest.mark.parametrize("drain", [True, False])
@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGINT])
def test_cli_drains_accepted_rpc_and_exits(tmp_path, drain, stop_signal):
    # Exercise the CLI signal handler with an admitted request held at the API boundary.
    # A marker after listener creation provides the ephemeral port and avoids free-port races.
    root = Path(__file__).resolve().parents[3]
    program = """
import signal, sys, time
from pathlib import Path
from jiuwen_memory_entry.http_server import __main__ as http

markers = Path(sys.argv[1])
original = http.invoke_api
open_listener = http.HttpServer._open_listener

def marked_listener(server, host, port):
    listener = open_listener(server, host, port)
    if sys.platform == "win32":
        # Windows Popen.send_signal(SIGTERM) hard-kills the process. Raise the
        # requested signal on the child main thread to exercise the CLI handler.
        handle_request = listener.handle_request

        def handle_or_stop():
            if (markers / "signal").exists():
                signal.raise_signal(int(sys.argv[2]))
                return
            handle_request()

        listener.handle_request = handle_or_stop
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

http.HttpServer._open_listener = marked_listener
http.invoke_api = gated_call
# A refused loopback connection can take just over two seconds on Windows.
http._SHUTDOWN_TIMEOUT = 4 if sys.platform == "win32" else 2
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
    command = [sys.executable, "-c", program, str(tmp_path), str(int(stop_signal))]
    with subprocess.Popen(command, env=env) as proc:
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
                if sys.platform == "win32":
                    (tmp_path / "signal").touch()
                else:
                    proc.send_signal(stop_signal)
                # The gate opens only after the accept loop has noticed the signal and closed.
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    try:
                        _request(port, "GET", "/healthz")
                    except OSError:
                        break
                    time.sleep(0.02)
                else:
                    pytest.fail(f"listener still accepted requests after {stop_signal.name}")
                assert proc.poll() is None
                if drain:
                    (tmp_path / "release").touch()
                    assert request.result(timeout=5)[0] == 200
                    assert proc.wait(timeout=10) == 0
                else:
                    assert proc.wait(timeout=5) == 1
                    with pytest.raises(OSError):
                        request.result(timeout=5)
        finally:
            (tmp_path / "release").touch()
            if proc.poll() is None:
                proc.kill()


def test_shutdown_while_waiting_for_connection_rejects_late_request(monkeypatch):
    waiting = threading.Event()
    stopping = threading.Event()
    srv = _LoopbackServer.build(http.with_local_dev_security(http.load_config([http.OFFLINE])))
    listener = srv.listen()
    original = listener.handle_request

    def wait_then_accept():
        waiting.set()
        assert stopping.wait(3)
        original()

    def serve():
        token = _cli_stop.set(stopping.is_set)
        try:
            srv.serve("127.0.0.1", listener.server_port)
        finally:
            _cli_stop.reset(token)

    monkeypatch.setattr(listener, "handle_request", wait_then_accept)
    monkeypatch.setattr(srv, "_open_listener", lambda *_: listener)
    with ThreadPoolExecutor(max_workers=1) as workers:
        task = workers.submit(serve)
        assert waiting.wait(5)
        stopping.set()
        with pytest.raises(ConnectionError):
            _request(listener.server_port, "GET", "/healthz")
        task.result(timeout=5)
