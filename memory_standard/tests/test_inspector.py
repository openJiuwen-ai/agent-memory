from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest

from memory_protocol.inspector.service import ConfirmationRequired, InspectorService
from memory_protocol.inspector.web import InspectorHttpServer
from memory_protocol.reference.testbed import ReferenceTestbed


def _request(url: str, *, method: str = "GET", body: bytes | None = None,
             token: str | None = None):
    headers = {}
    if token:
        headers["X-Inspector-Token"] = token
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers, error.read()


def test_inspector_scenario_timeline_has_redacted_state_changes() -> None:
    with _service() as service:
        result = service.run_scenario()
        assert result["status"] == "pass"
        assert result["case_id"] == "core-shared-2026-12-25"
        assert len(result["steps"]) == 16
        assert all("state" in step for step in result["steps"])
        # Authorization, revocation, tombstone and record changes are visible.
        changes = [step["state"]["changes"] for step in result["steps"]]
        assert any(item["grants_changed"] for item in changes)
        assert any(item["added_records"] for item in changes)
        assert any(item["removed_records"] for item in changes)
        assert any(item["tombstones_added"] for item in changes)
        serialized = json.dumps(service.snapshot(), ensure_ascii=False)
        assert "不吃辣" not in serialized
        assert "喜欢甜" not in serialized
        assert "test-token" not in serialized
        assert "authorization" not in serialized.lower()
        assert service.simulation.host.tombstones


class _ServiceContext:
    def __enter__(self):
        self.service = InspectorService()
        return self.service

    def __exit__(self, *args):
        self.service.close()


def _service() -> _ServiceContext:
    return _ServiceContext()


def test_inspector_real_connection_has_confirm_and_hides_secrets() -> None:
    with _service() as service, ReferenceTestbed() as real:
        info = service.connect_real(
            base_url=real.base_url,
            token=real.tokens["A"],
            ca_file=real.tls.ca_file,
        )
        assert info["connected"] is True
        assert info["tls_verification"] is True
        with pytest.raises(ConfirmationRequired):
            service.real_request(
                "memory/write",
                {
                    "idempotency_key": "real-1",
                    "items": [
                        {
                            "category": "pref.food.diet",
                            "content": "真实正文",
                            "provenance": {"origin": "stated"},
                        }
                    ],
                },
            )
        written = service.real_request(
            "memory/write",
            {
                "idempotency_key": "real-1",
                "items": [
                    {
                        "category": "pref.food.diet",
                        "content": "真实正文",
                        "provenance": {"origin": "stated"},
                    }
                ],
            },
            confirm=True,
        )
        memory_id = written["result"]["items"][0]["id"]
        recalled = service.real_request("memory/recall", {"ids": [memory_id]})
        assert recalled["result"]["memories"][0]["content"] == "[REDACTED_CONTENT]"
        with pytest.raises(ConfirmationRequired):
            service.real_request("memory/forget", {"ids": [memory_id]})
        assert service.real_request(
            "memory/forget", {"ids": [memory_id]}, confirm=True
        )["result"] == {"forgotten": 1}
        assert memory_id in real.host.tombstones
        dumped = json.dumps(service.snapshot(), ensure_ascii=False)
        assert "真实正文" not in dumped
        assert real.tokens["A"] not in dumped
        assert "authorization" not in dumped.lower()


def test_inspector_http_api_is_interactive_and_guarded() -> None:
    service = InspectorService()
    server = InspectorHttpServer(service, port=0).start()
    try:
        base = f"http://127.0.0.1:{server.port}"
        status, _, body = _request(base + "/")
        assert status == 403
        status, _, body = _request(base + "/?token=" + server.token)
        assert status == 200
        html = body.decode("utf-8")
        assert "真实连接" in html and "隔离模拟" in html and "场景执行与失败定位" in html
        assert "<button" in html and "<textarea" in html
        status, _, state = _request(
            base + "/api/state", token=server.token
        )
        assert status == 200
        vector = json.loads(
            _request(base + "/api/vector/core", token=server.token)[2]
        )
        status, _, body = _request(
            base + "/api/scenario/run",
            method="POST",
            body=json.dumps({"vector": vector}).encode(),
            token=server.token,
        )
        assert status == 200
        run = json.loads(body)
        assert run["status"] == "pass"
        assert len(run["steps"]) == 16
        status, _, body = _request(
            base + "/api/simulation/request",
            method="POST",
            body=json.dumps(
                {
                    "client": "A",
                    "method": "memory/write",
                    "params": {"idempotency_key": "x", "items": []},
                }
            ).encode(),
            token=server.token,
        )
        assert status == 409
        assert json.loads(body)["confirmation_required"] is True
        status, _, body = _request(
            base + "/api/simulation/action",
            method="POST",
            body=json.dumps(
                {
                    "action": "grant",
                    "params": {
                        "client": "A",
                        "action": "read",
                        "category": "pref.food.*",
                    },
                }
            ).encode(),
            token=server.token,
        )
        assert status == 200
        assert json.loads(body)["client"] == "app-a"
        status, headers, bundle = _request(
            base + "/api/export/bundle", token=server.token
        )
        assert status == 200
        assert "attachment" in headers["Content-Disposition"]
        assert "test-token" not in bundle.decode("utf-8")
    finally:
        server.stop()
        service.close()
