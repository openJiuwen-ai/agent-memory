"""HTTP 服务硬化验收（features F11）：HTTP/1.1、两层并发额度、SIGTERM 排空、readyz、访问日志。

C2a/C5a 的行为规格：
- Handler 说 HTTP/1.1（keep-alive），HEAD 响应不带 body，裸 503 带(Connection: close)；
- 连接层额度防线程无界，请求层额度限制**在飞请求**（响应完成后即释放，空闲 keep-alive
  连接不再钉住额度）；
- SIGTERM 走受限期四阶段排空（关监听 → join 在飞 ≤ deadline → close(wait=False)），
  SIGINT 保持既有全量排空语义；
- GET /readyz 无认证、零明细，聚合后端 health()，带每项超时与短 TTL 缓存；
- 每个响应写一条结构化访问日志（verb/path/status/request_id/actor/auth_ms/total_ms/peer）。
"""

from __future__ import annotations

# These tests intentionally exercise the HTTP adapter's private primitives.
# pylint: disable=protected-access
import importlib
import json
import os
import socket
import subprocess
import sys
import threading
import time

import pytest

pytestmark = pytest.mark.unit

_BOOT_DIR = "jiuwen_memory_entry/http_server"
_CORE_DIR = os.path.join("jiuwen_memory_entry", "core")
for _p in (_BOOT_DIR, _CORE_DIR, "."):
    if _p not in sys.path:
        sys.path.append(_p)

_mod = importlib.import_module("jiuwen_memory_entry.http_server.__main__")  # noqa: E402
BoundedServer = _mod._BoundedThreadingHTTPServer
ReadinessProbe = _mod._ReadinessProbe


# -- 测试基建 --------------------------------------------------------------- #


def _build_server():
    profiles = importlib.import_module("profiles")
    config = _mod.with_local_dev_security(profiles.load_config([profiles.OFFLINE]))
    return _mod.HttpServer.build(config)


def _start_server(srv=None, slots: int | None = None):
    srv = srv or _build_server()
    httpd = BoundedServer(("127.0.0.1", 0), srv._handler_cls())
    if slots is not None:
        httpd._slots = threading.BoundedSemaphore(slots)
    httpd.daemon_threads = True
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return srv, httpd, port


class _Response:
    def __init__(self, raw: bytes):
        self.raw = raw
        head, _, self.payload = raw.partition(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        self.status_line = lines[0].decode()
        self.status = int(self.status_line.split()[1])
        self.headers: dict[str, str] = {}
        for line in lines[1:]:
            name, _, value = line.decode().partition(":")
            self.headers[name.strip().lower()] = value.strip()


def _request(
    port: int,
    method: str,
    path: str,
    body: bytes = b"",
    *,
    keep_socket: socket.socket | None = None,
    extra: str = "",
) -> _Response:
    """在给定 socket 上发一个请求并读完整响应；keep_socket 传入时复用连接（keep-alive）。"""
    sock = keep_socket or socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        head = (
            f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"{extra}"
            "\r\n"
        )
        sock.sendall(head.encode() + body)
        raw = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            raw += chunk
            if b"\r\n\r\n" not in raw:
                continue
            head_part = raw.split(b"\r\n\r\n", 1)[0]
            length = 0
            for line in head_part.split(b"\r\n"):
                name, _, value = line.decode(errors="replace").partition(":")
                if name.strip().lower() == "content-length":
                    length = int(value.strip())
            if method == "HEAD":
                break  # HEAD 只有头：Content-Length 照发但没有 body 可等
            payload_start = raw.index(b"\r\n\r\n") + 4
            if len(raw) - payload_start >= length:
                break
        return _Response(raw)
    finally:
        if keep_socket is None:
            sock.close()


# -- HTTP/1.1 与帧正确性 ---------------------------------------------------- #


def test_handler_speaks_http_1_1() -> None:
    srv, httpd, port = _start_server()
    try:
        response = _request(port, "GET", "/healthz")
        assert response.status_line.startswith("HTTP/1.1 "), response.status_line
    finally:
        httpd.shutdown()


def test_two_requests_share_one_keep_alive_connection() -> None:
    """keep-alive：同一连接上第二个请求必须被正确解析（帧同步），不得因关连而失败。"""
    srv, httpd, port = _start_server()
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            first = _request(port, "GET", "/healthz", keep_socket=sock)
            second = _request(port, "GET", "/healthz", keep_socket=sock)
            assert first.status == 200
            assert second.status == 200
        finally:
            sock.close()
    finally:
        httpd.shutdown()


def test_head_response_carries_no_body() -> None:
    """HEAD 响应必须只有头（Content-Length 可在），写体会在 keep-alive 下帧失步。"""
    srv, httpd, port = _start_server()
    try:
        response = _request(port, "HEAD", "/v1/list")
        assert response.status in (200, 405)
        assert response.payload == b"", f"HEAD 响应带 body：{response.payload!r}"
    finally:
        httpd.shutdown()


def test_overloaded_raw_503_declares_connection_close() -> None:
    """连接层额度打满时的裸 503 必须声明 Connection: close（HTTP/1.1 下无它则帧挂起）。"""
    import threading

    profiles = importlib.import_module("profiles")
    config = _mod.with_local_dev_security(profiles.load_config([profiles.OFFLINE]))
    srv = _mod.HttpServer.build(config)

    class _TinyConn(BoundedServer):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._conn_slots = threading.BoundedSemaphore(0)

    httpd = _TinyConn(("127.0.0.1", 0), srv._handler_cls())
    httpd.daemon_threads = True
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        response = _request(port, "GET", "/healthz")
        assert response.status == 503
        assert response.headers.get("connection", "").lower() == "close"
    finally:
        httpd.shutdown()


# -- 两层并发额度：槽位按“在飞请求”计 --------------------------------------- #


def test_idle_keep_alive_connection_does_not_pin_request_slot() -> None:
    """响应完成后槽位必须释放：连接 A keep-alive 空闲时，连接 B 仍能拿到唯一槽位。"""
    srv, httpd, port = _start_server(slots=1)
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            payload = json.dumps({"scope": {"org": "local", "user": "developer"}}).encode()
            first = _request(port, "POST", "/v1/list", keep_socket=sock, body=payload)
            second = _request(port, "POST", "/v1/list", keep_socket=sock, body=payload)
            assert first.status == 200
            assert second.status == 200
        finally:
            sock.close()
    finally:
        httpd.shutdown()


def test_in_flight_requests_exceeding_slots_get_503() -> None:
    """在飞请求超过请求层额度时，多余请求 503 且连接被关闭（响应可重试）。"""
    import threading

    srv, httpd, port = _start_server(slots=2)
    handler_cls = srv._handler_cls()
    gate = threading.Event()

    class _Blocked(handler_cls):
        def handle_post(self):
            gate.wait(timeout=5)
            self.send(200, {"ok": True}, request_id="blocked")

    # 用阻塞版 handler 重建 server（保持小额度）
    httpd.shutdown()
    httpd = BoundedServer(("127.0.0.1", 0), _Blocked)
    import threading as _t

    httpd._slots = _t.BoundedSemaphore(2)
    httpd.daemon_threads = True
    port = httpd.server_address[1]
    _t.Thread(target=httpd.serve_forever, daemon=True).start()

    results: list[int] = []
    results_lock = threading.Lock()

    def fire():
        try:
            response = _request(port, "POST", "/v1/list", body=b"{}")
            with results_lock:
                results.append(response.status)
        except OSError:
            with results_lock:
                results.append(-1)

    threads = [threading.Thread(target=fire) for _ in range(5)]
    for thread in threads:
        thread.start()
        time.sleep(0.05)
    time.sleep(0.5)
    gate.set()
    for thread in threads:
        thread.join(timeout=5)
    httpd.shutdown()

    with results_lock:
        accepted = results.count(200)
        rejected = sum(1 for r in results if r in (503, -1))
    assert accepted == 2, f"results={results}"
    assert rejected == 3, f"results={results}"


# -- SIGTERM 受限期排空 ----------------------------------------------------- #


def test_sigterm_drain_joins_in_flight_with_deadline(monkeypatch) -> None:
    """排空必须受限：在飞线程超过 deadline 时不再等待，close(wait=False) 快速收尾。"""
    import threading

    srv = _build_server()
    httpd = BoundedServer(("127.0.0.1", 0), srv._handler_cls())
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    httpd.shutdown()  # 模拟 handler 已停 accept

    slow = threading.Thread(target=time.sleep, args=(30,), daemon=True)
    slow.start()
    with httpd._in_flight_lock:
        httpd._in_flight.add(slow)

    closes: list[bool] = []
    monkeypatch.setattr(srv, "close", lambda *, wait: closes.append(wait), raising=True)

    started = time.monotonic()
    srv._drain_after_accept_stop(httpd, join_deadline=0.5)
    elapsed = time.monotonic() - started

    assert elapsed < 5, f"drain 未按 deadline 返回：{elapsed:.2f}s"
    assert closes == [False], f"close 必须以 wait=False 收尾，实际 {closes}"
    httpd.server_close()


def test_sigterm_joins_finished_in_flight_threads() -> None:
    """在飞线程能在 deadline 内结束时，排空必须等它结束（不丢已受理请求）。"""
    import threading

    srv = _build_server()
    httpd = BoundedServer(("127.0.0.1", 0), srv._handler_cls())
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    httpd.shutdown()

    done = threading.Event()

    def _in_flight():
        time.sleep(0.2)
        done.set()

    worker = threading.Thread(target=_in_flight, daemon=True)
    worker.start()
    with httpd._in_flight_lock:
        httpd._in_flight.add(worker)

    srv._drain_after_accept_stop(httpd, join_deadline=5)
    assert done.is_set(), "deadline 内可结束的在飞线程必须被 join"
    httpd.server_close()


def test_readyz_reports_ready_when_all_checks_pass() -> None:
    srv, httpd, port = _start_server()
    try:
        response = _request(port, "GET", "/readyz")
        assert response.status == 200, response.payload
        assert json.loads(response.payload) == {"status": "ready"}
    finally:
        httpd.shutdown()


def test_readyz_is_503_without_details_when_a_check_fails(monkeypatch) -> None:
    """后端故障时 readyz 503，且响应零明细（不暴露 authenticator/后端 target 名）。"""
    srv, httpd, port = _start_server()

    def _broken():
        raise RuntimeError("internal detail must not leak")

    monkeypatch.setattr(srv, "_readyz_checks", lambda: [("secret-backend", _broken)])
    try:
        response = _request(port, "GET", "/readyz")
        assert response.status == 503
        assert json.loads(response.payload) == {"status": "unavailable"}
        assert b"secret-backend" not in response.payload
        assert b"RuntimeError" not in response.payload
    finally:
        httpd.shutdown()


def test_readiness_probe_times_out_slow_check() -> None:
    started = time.monotonic()
    probe = ReadinessProbe(
        lambda: [("slow", lambda: time.sleep(5.0))], check_timeout=0.2, cache_ttl=0.0
    )
    ok = probe.run()
    elapsed = time.monotonic() - started
    assert ok is False
    assert elapsed < 2, f"单检查超时未生效：{elapsed:.2f}s"


def test_readiness_probe_caches_result_within_ttl() -> None:
    calls = []

    def _counter():
        calls.append(1)
        time.sleep(0.05)

    probe = ReadinessProbe(lambda: [("c", _counter)], check_timeout=2.0, cache_ttl=10.0)
    assert probe.run() is True
    assert probe.run() is True
    assert len(calls) == 1, "TTL 内第二次 run 不得重新执行检查"


def test_readiness_probe_reports_failure() -> None:
    def _broken():
        raise RuntimeError("down")

    probe = ReadinessProbe(lambda: [("db", _broken)], check_timeout=1.0, cache_ttl=0.0)
    assert probe.run() is False


# -- 访问日志 ---------------------------------------------------------------- #


def test_access_log_records_request_fields(caplog) -> None:
    import logging

    srv, httpd, port = _start_server()
    try:
        with caplog.at_level(logging.INFO, logger="agent-memory.server.access"):
            response = _request(
                port, "POST", "/v1/list",
                body=json.dumps({"scope": {"org": "local", "user": "developer"}}).encode(),
            )
        assert response.status == 200
        # 日志写在响应帧之后（_log_access 于 wfile.write 后执行）：客户端读到响应
        # 即断言会与满载下的服务端线程竞争，故有界轮询等待记录出现，断言内容不放松。
        records: list[logging.LogRecord] = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            records = [r for r in caplog.records if r.name == "agent-memory.server.access"]
            if records:
                break
            time.sleep(0.05)
        assert records, "访问日志必须有一条记录"
        line = records[-1].getMessage()
        assert "status=200" in line
        assert "path=/v1/list" in line
        assert "total_ms=" in line
        assert "auth_ms=" in line
        assert response.headers.get("x-request-id") in line
    finally:
        httpd.shutdown()


# -- 子进程 SIGTERM（真实信号路径）------------------------------------------- #


def _spawn_server(port: int) -> subprocess.Popen:
    repo_root = os.getcwd()
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{repo_root}:{os.path.join(repo_root, 'jiuwen_memory_entry', 'core')}"
    return subprocess.Popen(
        [sys.executable, "-m", "jiuwen_memory_entry.http_server",
         "--auth-mode", "dev", "--host", "127.0.0.1", "--port", str(port)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _wait_healthz(port: int, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            response = _request(port, "GET", "/healthz")
            if response.status == 200:
                return
        except OSError:
            pass
        time.sleep(0.2)
    raise AssertionError("server 未在时限内就绪")


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@pytest.mark.integration
def test_sigterm_idle_server_exits_quickly_with_zero() -> None:
    port = _free_port()
    proc = _spawn_server(port)
    try:
        _wait_healthz(port)
        started = time.monotonic()
        proc.send_signal(subprocess.signal.SIGTERM)
        code = proc.wait(timeout=15)
        elapsed = time.monotonic() - started
        assert code == 0, f"优雅退出码应为 0，实际 {code}"
        assert elapsed < 12, f"空闲服务器 SIGTERM 应快速退出，实际 {elapsed:.1f}s"
    finally:
        if proc.poll() is None:
            proc.kill()


@pytest.mark.integration
def test_sigterm_waits_for_in_flight_request_then_exits() -> None:
    """慢上传占住一个在飞请求时，SIGTERM 排空须等到 deadline 后再退（不立刻 SIGKILL）。"""
    port = _free_port()
    proc = _spawn_server(port)
    sock = None
    try:
        _wait_healthz(port)
        sock = socket.create_connection(("127.0.0.1", port), timeout=40)
        # 只发一半 body：请求线程停在受信后的 _read_body，构成真实在飞请求
        head = b"POST /v1/add HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
        head += b"Authorization: Bearer dev\r\nContent-Length: 64\r\n\r\n"
        sock.sendall(head + b'{"conten')  # 8 / 64 字节
        time.sleep(0.5)
        started = time.monotonic()
        proc.send_signal(subprocess.signal.SIGTERM)
        code = proc.wait(timeout=40)
        elapsed = time.monotonic() - started
        assert code == 0
        assert elapsed >= 10, f"排空未等待在飞请求就退出：{elapsed:.1f}s"
        assert elapsed <= 32, f"排空超出硬退出兜底：{elapsed:.1f}s"
    finally:
        if sock is not None:
            sock.close()
        if proc.poll() is None:
            proc.kill()
