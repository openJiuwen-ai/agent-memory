"""Per-request waiting limits and useful local HTTP timeout errors."""

import io
import urllib.error
import urllib.request

import pytest

from jiuwen_memory_entry.local.client import ServiceClient
from jiuwen_memory_entry.local.discovery import Discovery, ServiceUnavailable

pytestmark = pytest.mark.unit


@pytest.fixture(name="client")
def _service_client():
    return ServiceClient(Discovery(1, 12345, 1, "test", "/tmp/test-memory", 0.0), "test-token")


@pytest.mark.parametrize("headers", [None, {}])
def test_post_without_headers_keeps_legacy_call_signature(client, monkeypatch, headers):
    def legacy_call(method, path, payload, *, timeout):
        assert (method, path, payload, timeout) == ("POST", "/local/hook/recall", {}, 3.5)
        return 200, {}

    monkeypatch.setattr(client, "_call", legacy_call)
    assert client.post("/local/hook/recall", {}, timeout=3.5, headers=headers) == (200, {})


def test_post_custom_headers_are_request_scoped(client, monkeypatch):
    requests = []

    def urlopen(request, *, timeout):
        requests.append((request.get_header("X-project"), timeout))
        response = io.BytesIO(b'{}')
        response.status = 200
        return response

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    client.post("/local/hook/recall", {}, headers={"X-Project": "one"}, timeout=3.5)
    client.post("/local/hook/recall", {})
    assert requests == [("one", 3.5), (None, 10.0)]


@pytest.mark.parametrize("timeout", [120.0, 3.5])
def test_post_timeout_override_does_not_change_default(client, monkeypatch, timeout):
    calls = []

    def urlopen(_request, *, timeout):
        calls.append(timeout)
        response = io.BytesIO(b'{"ok": true}')
        response.status = 200
        return response

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert client.post("/local/sync", {}, timeout=timeout) == (200, {"ok": True})
    assert client.post("/local/sync/status", {}) == (200, {"ok": True})
    assert calls == [timeout, 10.0]


@pytest.mark.parametrize("wrapped", [False, True])
def test_request_timeout_is_distinct_from_connection_failure(client, monkeypatch, wrapped):
    def urlopen(_request, **_kwargs):
        error = TimeoutError("timed out")
        raise urllib.error.URLError(error) if wrapped else error

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(ServiceUnavailable, match="timed out after 120s") as caught:
        client.post("/local/sync/recover", {}, timeout=120.0)
    assert "may still be running" in str(caught.value)
    assert "sync status" in str(caught.value)
    assert "unreachable" not in str(caught.value)


def test_response_read_timeout_reports_wait_limit(client, monkeypatch):
    class Response(io.BytesIO):
        def read(self, *args, **kwargs):
            raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: Response())
    with pytest.raises(ServiceUnavailable, match="timed out after 120s"):
        client.post("/local/sync", {}, timeout=120.0)


def test_connection_refusal_keeps_connection_error(client, monkeypatch):
    def urlopen(_request, **_kwargs):
        raise urllib.error.URLError(ConnectionRefusedError("connection refused"))

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(ServiceUnavailable, match="unreachable") as caught:
        client.post("/local/sync", {}, timeout=120.0)
    assert "may still be running" not in str(caught.value)


def test_task_submission_timeout_identifies_the_task_without_resubmission(client, monkeypatch):
    calls = []
    task_id = "a" * 32

    def urlopen(request, **kwargs):
        calls.append(request)
        raise TimeoutError("lost response")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(ServiceUnavailable) as caught:
        client.post("/local/sync", {"task_id": task_id, "plan_id": "p"})
    assert task_id in str(caught.value) and "sync task" in str(caught.value)
    assert "may still be running" in str(caught.value)
    assert len(calls) == 1, "a lost acceptance response must never resubmit the write"
