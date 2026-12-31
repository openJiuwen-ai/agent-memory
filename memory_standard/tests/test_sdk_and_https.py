from __future__ import annotations

import contextlib
import http.client
import json
import ssl
from pathlib import Path

import pytest

from memory_protocol.reference.host import FakeClock, ReferenceHost
from memory_protocol.reference.server import ReferenceHttpsServer
from memory_protocol.reference.tls import create_test_tls_files
from memory_protocol.sdk import (
    HostCallContext,
    HostDispatcher,
    HttpTransport,
    MemoryClient,
    RpcFailure,
    RpcStandardError,
    TransportError,
    UnsupportedVersionError,
)
from memory_protocol.sdk.client import MemoryProtocolError
from memory_protocol.sdk.codec import OutcomeUnknownError


def _host(*, with_b: bool = True) -> ReferenceHost:
    host = ReferenceHost(clock=FakeClock())
    host.register_client("app-a", "com.example.takeout")
    host.set_grant("app-a", "read", "pref.food.*")
    host.set_grant("app-a", "write", "pref.food.*")
    host.register_token("token-a", "app-a")
    if with_b:
        host.register_client("app-b", "com.example.restaurant")
        host.register_token("token-b", "app-b")
    return host


@contextlib.contextmanager
def _https_stack(host: ReferenceHost | None = None, tmp_path: Path | None = None):
    assert tmp_path is not None
    host = host or _host()
    tls = create_test_tls_files(tmp_path / "tls")
    server = ReferenceHttpsServer(
        host, certfile=tls.cert_file, keyfile=tls.key_file
    ).start()
    try:
        yield host, server, tls
    finally:
        server.stop()


def _raw(
    server: ReferenceHttpsServer,
    ca_file: str,
    method: str,
    path: str = "/rpc",
    body: bytes = b"",
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    context = ssl.create_default_context(cafile=ca_file)
    connection = http.client.HTTPSConnection(
        "127.0.0.1", server.port, context=context, timeout=5
    )
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        return (
            response.status,
            {key.lower(): value for key, value in response.getheaders()},
            response.read(),
        )
    finally:
        connection.close()


def test_sdk_https_roundtrip_and_headers(tmp_path: Path) -> None:
    with _https_stack(tmp_path=tmp_path) as (host, server, tls):
        context = ssl.create_default_context(cafile=tls.ca_file)
        transport = HttpTransport(server.base_url, "token-a", ssl_context=context)
        client = MemoryClient(transport)
        initialized = client.initialize()
        assert initialized["protocol_version"] == "2026-12-25"
        assert client.session_id
        written = client.write(
            [
                {
                    "category": "pref.food.diet",
                    "content": "不吃辣",
                    "provenance": {"origin": "stated"},
                }
            ]
        )
        memory_id = written["items"][0]["id"]
        assert client.recall(ids=[memory_id])["memories"][0]["content"] == "不吃辣"
        assert client.forget([memory_id]) == {"forgotten": 1}
        status, headers, body = _raw(
            server,
            tls.ca_file,
            "POST",
            body=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "memory/initialize",
                    "params": {"protocol_version": "2026-12-25"},
                }
            ).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer token-a",
            },
        )
        assert status == 200
        assert headers["cache-control"] == "no-store"
        assert headers["memory-session-id"]
        assert "application/json" in headers["content-type"]
        assert "no-store" in json.dumps(headers)
        assert body


def test_https_binding_status_order_and_headers(tmp_path: Path) -> None:
    with _https_stack(tmp_path=tmp_path) as (host, server, tls):
        request_body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "memory/initialize",
                "params": {"protocol_version": "2026-12-25"},
            }
        ).encode()
        # Method is checked before token.
        status, headers, _ = _raw(
            server, tls.ca_file, "GET", headers={"Authorization": "Bearer bad"}
        )
        assert status == 405
        assert headers["allow"] == "POST"
        assert headers["cache-control"] == "no-store"
        # Media type is checked before token.
        status, headers, _ = _raw(
            server,
            tls.ca_file,
            "POST",
            body=request_body,
            headers={
                "Content-Type": "text/plain",
                "Authorization": "Bearer bad",
            },
        )
        assert status == 415
        assert headers["cache-control"] == "no-store"
        # Missing token.
        status, headers, _ = _raw(
            server,
            tls.ca_file,
            "POST",
            body=request_body,
            headers={"Content-Type": "application/json"},
        )
        assert status == 401
        assert headers["www-authenticate"] == "Bearer"
        assert headers["cache-control"] == "no-store"
        assert host.sessions == {}
        # Valid token and media type, but no session for a non-initialize call.
        recall = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "memory/recall",
                "params": {},
            }
        ).encode()
        status, _, _ = _raw(
            server,
            tls.ca_file,
            "POST",
            body=recall,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer token-a",
            },
        )
        assert status == 403

        status, headers, _ = _raw(
            server,
            tls.ca_file,
            "POST",
            body=request_body,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer token-a",
            },
        )
        assert status == 200
        session = headers["memory-session-id"]
        # A valid token for a different subject with this session must get 403.
        status, _, _ = _raw(
            server,
            tls.ca_file,
            "POST",
            body=recall,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer token-b",
                "Memory-Session-Id": session,
            },
        )
        assert status == 403
        assert host.records == {}

        # No category permission is HTTP 200 + empty matches, not 403.
        status, _, body = _raw(
            server,
            tls.ca_file,
            "POST",
            body=recall,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer token-a",
                "Memory-Session-Id": session,
            },
        )
        assert status == 200
        assert json.loads(body)["result"] == {"memories": [], "next_cursor": None}


def test_https_transport_rejects_insecure_configuration(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        HttpTransport("http://example.org", "token")
    context = ssl._create_unverified_context()
    with pytest.raises(ValueError):
        HttpTransport("https://example.org", "token", ssl_context=context)


def test_https_sdk_read_after_revoke_and_item_error_remain_200(tmp_path: Path) -> None:
    with _https_stack(tmp_path=tmp_path) as (host, server, tls):
        context = ssl.create_default_context(cafile=tls.ca_file)
        client = MemoryClient(HttpTransport(server.base_url, "token-a", ssl_context=context))
        client.initialize()
        response = client.write(
            [
                {
                    "category": "pref.food.diet",
                    "content": "不吃辣",
                    "provenance": {"origin": "stated"},
                },
                {
                    "category": "pref.food.diet",
                    "content": "",
                    "provenance": {"origin": "observed"},
                },
            ]
        )
        assert "id" in response["items"][0]
        assert response["items"][1] == {"error": "invalid_params"}
        memory_id = response["items"][0]["id"]
        assert client.recall(ids=[memory_id])["memories"][0]["content"] == "不吃辣"
        host.revoke_grant("app-a", "read", "pref.food.*")
        assert client.recall(ids=[memory_id])["memories"] == []


class _LostResponseTransport:
    def __init__(self, inner: HttpTransport) -> None:
        self.inner = inner
        self.calls: list[tuple[str, int | str, str | None, dict]] = []
        self.lost = False

    def exchange(self, method, params, request_id, session_id=None):
        self.calls.append((method, request_id, session_id, json.loads(json.dumps(params))))
        response = self.inner.exchange(method, params, request_id, session_id)
        if method == "memory/write" and not self.lost:
            self.lost = True
            raise TransportError("simulated response loss after commit")
        return response


def test_sdk_unknown_write_retry_stays_on_same_host_and_key(tmp_path: Path) -> None:
    with _https_stack(tmp_path=tmp_path) as (host, server, tls):
        context = ssl.create_default_context(cafile=tls.ca_file)
        transport = _LostResponseTransport(
            HttpTransport(server.base_url, "token-a", ssl_context=context)
        )
        client = MemoryClient(transport)
        client.initialize()
        items = [
            {
                "category": "pref.food.diet",
                "content": "不吃辣",
                "provenance": {"origin": "stated"},
            }
        ]
        with pytest.raises(OutcomeUnknownError):
            client.write(items, idempotency_key="retry-key")
        assert len(host.records) == 1
        assert client.last_write is not None
        retried = client.retry_last_write()
        assert len(host.records) == 1
        assert set(retried["items"][0]) == {"id"}
        writes = [call for call in transport.calls if call[0] == "memory/write"]
        assert len(writes) == 2
        assert writes[0][1] != writes[1][1]
        assert writes[0][3] == writes[1][3]


def test_sdk_version_negotiation_and_no_common_version(tmp_path: Path) -> None:
    with _https_stack(tmp_path=tmp_path) as (host, server, tls):
        context = ssl.create_default_context(cafile=tls.ca_file)
        transport = HttpTransport(server.base_url, "token-a", ssl_context=context)
        client = MemoryClient(
            transport,
            protocol_version="1999-01-01",
            supported_versions=["1999-01-01", "2026-12-25"],
        )
        assert client.initialize()["protocol_version"] == "2026-12-25"
        assert client.session_id
        host.register_token("token-old", "app-a")
        impossible = MemoryClient(
            HttpTransport(server.base_url, "token-old", ssl_context=context),
            protocol_version="1999-01-01",
            supported_versions=["1999-01-01"],
        )
        with pytest.raises(UnsupportedVersionError):
            impossible.initialize()
        assert impossible.session_id is None


def test_client_requires_initialize_and_recall_all_paginates(tmp_path: Path) -> None:
    with _https_stack(tmp_path=tmp_path) as (host, server, tls):
        context = ssl.create_default_context(cafile=tls.ca_file)
        client = MemoryClient(HttpTransport(server.base_url, "token-a", ssl_context=context))
        with pytest.raises(MemoryProtocolError):
            client.recall()
        client.initialize()
        for index in range(3):
            client.write(
                [
                    {
                        "category": "pref.food.diet",
                        "content": f"条目 {index}",
                        "provenance": {"origin": "stated"},
                    }
                ],
                idempotency_key=f"list-{index}",
            )
        memories = client.recall_all(budget={"max_items": 1, "max_tokens": 16384})
        assert len(memories) == 3
        assert len({item["id"] for item in memories}) == 3


def test_host_dispatcher_keeps_protocol_error_layers() -> None:
    seen = []

    def handler(method, params, context):
        seen.append((method, context.account_id, context.client_id))
        if params.get("deny"):
            raise RpcFailure("denied")
        return {"ok": True}

    dispatcher = HostDispatcher(handler)
    context = HostCallContext(account_id="a", client_id="c", binding="https")
    response = dispatcher.handle_json(
        b'{"jsonrpc":"2.0","id":1,"method":"memory/recall","params":{}}',
        context,
    )
    assert response == {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}
    assert seen == [("memory/recall", "a", "c")]
    error = dispatcher.handle_json("{broken", context)
    assert error["error"]["code"] == -32700
    denied = dispatcher.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "memory/recall",
            "params": {"deny": True},
        },
        context,
    )
    assert denied["error"]["data"]["reason"] == "denied"
    standard = dispatcher.handle_message(
        {"jsonrpc": "2.0", "id": 3, "method": "memory/no", "params": {}},
        context,
    )
    assert standard["error"]["code"] == -32601


def test_sdk_standard_error_does_not_become_business_error() -> None:
    class ErrorTransport:
        def exchange(self, method, params, request_id, session_id=None):
            return type(
                "Response",
                (),
                {
                    "http_status": 200,
                    "session_id": None,
                    "body": {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32602, "message": "Invalid params"},
                    },
                },
            )()

    client = MemoryClient(ErrorTransport())
    client.initialized = True
    client.session_id = "s"
    with pytest.raises(RpcStandardError) as captured:
        client.recall()
    assert captured.value.code == -32602


def test_https_rejects_oversized_body_before_reading_it(tmp_path: Path) -> None:
    with _https_stack(tmp_path=tmp_path) as (_host, server, tls):
        oversized = b"{" + b" " * 70000 + b"}"
        status, _headers, raw = _raw(
            server,
            tls.ca_file,
            "POST",
            body=oversized,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer token-a",
            },
        )
        assert status == 200
        body = json.loads(raw)
        assert body["error"]["data"]["reason"] == "invalid_params"
