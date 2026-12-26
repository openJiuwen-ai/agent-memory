from __future__ import annotations

import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .service import ConfirmationRequired, InspectorError, InspectorService

MAX_BODY_BYTES = 2_000_000


class _InspectorServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        service: InspectorService,
        token: str,
    ) -> None:
        super().__init__(address, _InspectorHandler)
        self.service = service
        self.token = token


class _InspectorHandler(BaseHTTPRequestHandler):
    server: _InspectorServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send(
        self,
        status: int,
        body: bytes,
        *,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(
        self,
        status: int,
        payload: Any,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self._send(
            status,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            content_type="application/json; charset=utf-8",
            extra_headers=extra_headers,
        )

    def _token_valid(self) -> bool:
        return secrets.compare_digest(
            self.headers.get("X-Inspector-Token", ""), self.server.token
        )

    def _require_token(self) -> bool:
        if self._token_valid():
            return True
        self._json(403, {"error": "forbidden", "message": "missing Inspector token"})
        return False

    def _read_json(self) -> Any:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as error:
            raise InspectorError("非法 Content-Length") from error
        if length < 0 or length > MAX_BODY_BYTES:
            raise InspectorError("请求体过大或长度非法")
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise InspectorError("请求体不是合法 UTF-8 JSON") from error

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        if parsed.path in {"/", "/index.html"}:
            query = parse_qs(parsed.query)
            supplied = (query.get("token") or [""])[0]
            if not secrets.compare_digest(supplied, self.server.token):
                self._json(403, {"error": "forbidden", "message": "missing Inspector token"})
                return
            html_path = Path(__file__).with_name("static") / "index.html"
            self._send(
                200,
                html_path.read_bytes(),
                content_type="text/html; charset=utf-8",
                extra_headers={
                    "Content-Security-Policy": (
                        "default-src 'self'; script-src 'unsafe-inline'; "
                        "style-src 'unsafe-inline'; connect-src 'self'; "
                        "img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'"
                    )
                },
            )
            return
        if not self._require_token():
            return
        if parsed.path == "/api/state":
            self._json(200, self.server.service.snapshot())
            return
        if parsed.path == "/api/vector/core":
            self._json(200, self.server.service.export_core_vector())
            return
        if parsed.path == "/api/export/vector":
            value = json.dumps(
                self.server.service.export_core_vector(),
                ensure_ascii=False,
                indent=2,
            ).encode("utf-8")
            self._send(
                200,
                value,
                content_type="application/json; charset=utf-8",
                extra_headers={
                    "Content-Disposition": 'attachment; filename="core-shared-vector.json"'
                },
            )
            return
        if parsed.path == "/api/export/bundle":
            value = json.dumps(
                self.server.service.redacted_bundle(),
                ensure_ascii=False,
                indent=2,
            ).encode("utf-8")
            self._send(
                200,
                value,
                content_type="application/json; charset=utf-8",
                extra_headers={
                    "Content-Disposition": 'attachment; filename="inspector-bundle.json"'
                },
            )
            return
        self._json(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._require_token():
            return
        path = urlsplit(self.path).path
        try:
            body = self._read_json()
            if not isinstance(body, dict):
                raise InspectorError("请求体必须是 JSON 对象")
            service = self.server.service
            if path == "/api/simulation/reset":
                self._json(200, service.reset_simulation())
                return
            if path == "/api/simulation/initialize":
                self._json(200, service.initialize_sim(str(body.get("client", "A"))))
                return
            if path == "/api/simulation/action":
                action = body.get("action")
                params = body.get("params", {})
                if not isinstance(action, str) or not isinstance(params, dict):
                    raise InspectorError("action 必须为字符串，params 必须为对象")
                self._json(200, service.simulation_action(action, params))
                return
            if path == "/api/simulation/request":
                client = body.get("client")
                method = body.get("method")
                params = body.get("params", {})
                if (
                    client not in {"A", "B"}
                    or not isinstance(method, str)
                    or not isinstance(params, dict)
                ):
                    raise InspectorError("client/method/params 非法")
                self._json(
                    200,
                    service.simulation_request(
                        client,
                        method,
                        params,
                        confirm=bool(body.get("confirm", False)),
                    ),
                )
                return
            if path == "/api/scenario/run":
                vector = body.get("vector") if "vector" in body else body
                if not isinstance(vector, dict) or not isinstance(vector.get("steps"), list):
                    raise InspectorError("vector 必须是含 steps 的 JSON 对象")
                if len(json.dumps(vector)) > MAX_BODY_BYTES:
                    raise InspectorError("vector 过大")
                self._json(200, service.run_scenario(vector))
                return
            if path == "/api/real/connect":
                base_url = body.get("base_url")
                token = body.get("token")
                ca_file = body.get("ca_file")
                if not isinstance(base_url, str) or not isinstance(token, str):
                    raise InspectorError("base_url 和 token 必须为字符串")
                self._json(
                    200,
                    service.connect_real(
                        base_url=base_url,
                        token=token,
                        ca_file=ca_file if isinstance(ca_file, str) and ca_file else None,
                    ),
                )
                return
            if path == "/api/real/disconnect":
                service.disconnect_real()
                self._json(200, {"ok": True})
                return
            if path == "/api/real/request":
                method = body.get("method")
                params = body.get("params", {})
                if not isinstance(method, str) or not isinstance(params, dict):
                    raise InspectorError("method 必须为字符串，params 必须为对象")
                self._json(
                    200,
                    service.real_request(
                        method, params, confirm=bool(body.get("confirm", False))
                    ),
                )
                return
            self._json(404, {"error": "not_found"})
        except ConfirmationRequired as error:
            self._json(
                409,
                {
                    "error": "confirmation_required",
                    "message": str(error),
                    "confirmation_required": True,
                },
            )
        except InspectorError as error:
            self._json(400, {"error": "invalid_request", "message": str(error)})
        except Exception:
            self._json(500, {"error": "internal_error"})


class InspectorHttpServer:
    def __init__(
        self,
        service: InspectorService,
        *,
        hostname: str = "127.0.0.1",
        port: int = 8765,
        token: str | None = None,
    ) -> None:
        self.service = service
        self.hostname = hostname
        self.requested_port = port
        self.token = token or secrets.token_urlsafe(24)
        self.httpd: _InspectorServer | None = None
        self.thread: threading.Thread | None = None
        self.port: int | None = None

    @property
    def url(self) -> str:
        if self.port is None:
            raise RuntimeError("Inspector server not started")
        return f"http://{self.hostname}:{self.port}/?token={self.token}"

    def start(self) -> InspectorHttpServer:
        if self.httpd is not None:
            return self
        httpd = _InspectorServer((self.hostname, self.requested_port), self.service, self.token)
        self.port = int(httpd.server_address[1])
        self.thread = threading.Thread(
            target=httpd.serve_forever,
            name=f"memory-inspector-{self.port}",
            daemon=True,
        )
        self.thread.start()
        self.httpd = httpd
        return self

    def stop(self) -> None:
        if self.httpd is None:
            return
        self.httpd.shutdown()
        self.httpd.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)
        self.httpd = None
        self.thread = None
        self.port = None

    def __enter__(self) -> InspectorHttpServer:
        return self.start()

    def __exit__(self, *args: Any) -> None:
        self.stop()
