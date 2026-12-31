from __future__ import annotations

import json
import re
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .host import InvalidSessionError, ReferenceHost

_BEARER = re.compile(r"^Bearer\s+(.+)$", re.IGNORECASE)


class _ReferenceHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        host: ReferenceHost,
        *,
        rpc_path: str,
        audience: str,
    ) -> None:
        super().__init__(address, _ReferenceRequestHandler)
        self.host = host
        self.rpc_path = rpc_path
        self.audience = audience
        self.last_error = None


class _ReferenceRequestHandler(BaseHTTPRequestHandler):
    server: _ReferenceHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep the console quiet; errors are captured by the harness.
        return

    def _send(
        self,
        status: int,
        body: bytes = b"",
        *,
        content_type: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, status: int, payload: Any, *, headers: dict[str, str] | None = None) -> None:
        body = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        self._send(
            status,
            body,
            content_type="application/json; charset=utf-8",
            headers=headers,
        )

    def _method_not_allowed(self) -> None:
        self._send(405, headers={"Allow": "POST"})

    def do_GET(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_PUT(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_PATCH(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_DELETE(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_HEAD(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_POST(self) -> None:  # noqa: N802
        if self.path != self.server.rpc_path:
            self._send(404)
            return
        # BD-17 ordering: media type before token, token before JSON-RPC.
        media_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            self._send(415)
            return
        authorization = self.headers.get("Authorization") or ""
        match = _BEARER.match(authorization)
        principal = (
            self.server.host.authenticate_token(
                match.group(1), audience=self.server.audience
            )
            if match
            else None
        )
        if principal is None:
            self._send(401, headers={"WWW-Authenticate": "Bearer"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send(400)
            return
        if length < 0:
            self._send(400)
            return
        request_limit = self.server.host.limits["max_request_bytes"]
        if length > request_limit:
            # Do not allocate or read an unbounded body for any method.
            self.close_connection = True
            self._json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": -32000,
                        "message": "invalid_params",
                        "data": {
                            "reason": "invalid_params",
                            "required": {"max_request_bytes": request_limit},
                        },
                    },
                },
            )
            return
        raw = self.rfile.read(length)
        preflight = self.server.host.preflight_json(raw)
        if preflight.error is not None:
            self._json(200, preflight.error)
            return
        assert preflight.message is not None
        session_id = self.headers.get("Memory-Session-Id")
        try:
            reply = self.server.host.handle_message(
                preflight.message,
                client_id=principal.client_id,
                session_id=session_id,
                raw_bytes=preflight.raw_bytes,
            )
        except InvalidSessionError:
            self._send(403)
            return
        except Exception as error:  # unknown internal fault must not leak content
            self.server.last_error = repr(error)
            request_id = preflight.message.get("id")
            self._json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {
                        "code": -32000,
                        "message": "internal_error",
                        "data": {"reason": "internal_error"},
                    },
                },
            )
            return
        headers = {}
        if reply.session_id:
            headers["Memory-Session-Id"] = reply.session_id
        self._json(200, reply.envelope, headers=headers)


class ReferenceHttpsServer:
    """Loopback/reference HTTPS binding using TLS with certificate verification."""

    def __init__(
        self,
        host: ReferenceHost,
        *,
        hostname: str = "127.0.0.1",
        port: int = 0,
        certfile: str,
        keyfile: str,
        base_path: str = "",
        audience: str = "memory-reference-host",
    ) -> None:
        self.host = host
        self.hostname = hostname
        self.requested_port = port
        self.certfile = certfile
        self.keyfile = keyfile
        self.base_path = base_path.rstrip("/")
        self.rpc_path = f"{self.base_path}/rpc" if self.base_path else "/rpc"
        self.audience = audience
        self._server: _ReferenceHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int | None = None

    @property
    def base_url(self) -> str:
        if self.port is None:
            raise RuntimeError("server not started")
        authority = f"{self.hostname}:{self.port}"
        return f"https://{authority}{self.base_path}"

    def start(self) -> ReferenceHttpsServer:
        if self._server is not None:
            return self
        server = _ReferenceHTTPServer(
            (self.hostname, self.requested_port),
            self.host,
            rpc_path=self.rpc_path,
            audience=self.audience,
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(certfile=self.certfile, keyfile=self.keyfile)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        self.port = int(server.server_address[1])
        thread = threading.Thread(
            target=server.serve_forever,
            name=f"memory-reference-https-{self.port}",
            daemon=True,
        )
        thread.start()
        self._server = server
        self._thread = thread
        return self

    def stop(self) -> None:
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._server = None
        self._thread = None
        self.port = None

    def __enter__(self) -> ReferenceHttpsServer:
        return self.start()

    def __exit__(self, *args: Any) -> None:
        self.stop()
