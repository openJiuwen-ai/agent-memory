"""Audio original transport: one bounded byte range per authenticated response."""

import io
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import ValidationError
from jiuwen_memory_entry.http_server.audio_http import handle_audio_request, parse_audio_range

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, (0, 9, 200)),
        ("bytes=0-3", (0, 3, 206)),
        ("bytes=4-", (4, 9, 206)),
        ("bytes=-3", (7, 9, 206)),
        ("bytes=8-100", (8, 9, 206)),
        ("bytes=5-2", (0, 9, 416)),
        ("bytes=10-", (0, 9, 416)),
        ("bytes=0-1,3-4", (0, 9, 416)),
        ("bytes=-0", (0, 9, 416)),
        ("chars=0-1", (0, 9, 416)),
        ("bytes=abc", (0, 9, 416)),
    ],
)
def test_single_byte_range_or_416(header, expected):
    assert parse_audio_range(header, 10) == expected


class Handler:
    def __init__(self, path, header=None):
        self.command = "GET"
        self.path = path
        self.headers = {} if header is None else {"Range": header}
        self.wfile = io.BytesIO()
        self.sent = []
        self.status = None

    @contextmanager
    def human_primary_auth(self):
        yield "security"

    def send_response(self, status):
        self.status = status

    def send_header(self, *args):
        pass

    def end_headers(self):
        pass

    def send(self, status, body):
        self.sent.append((status, body))


class Api:
    def __init__(self):
        self.calls = []

        self.media_resources = SimpleNamespace(audio=self)

    def original(self, uid, scope, *, security):
        self.calls.append((uid, scope.org, scope.user, security))
        return b"0123456789", "audio/wav"


@pytest.mark.parametrize(
    "path",
    [
        "/v1/audio/original/",
        "/v1/audio/original/a/b",
        "/v1/audio/original/u1?org=a&org=b",
        "/v1/audio/original/u1?org=a&extra=b",
        "/v1/audio/original/u1?org",
    ],
)
def test_invalid_memory_id_or_scope_never_reaches_the_api(path):
    api, handler = Api(), Handler(path)
    assert handle_audio_request(handler, SimpleNamespace(api=api))
    assert api.calls == [] and handler.sent, "rejected with an error body, not a file"
    assert handler.sent[0][0] >= 400


def test_other_get_paths_are_left_to_the_remaining_handlers():
    assert not handle_audio_request(Handler("/v1/memory"), SimpleNamespace(api=Api()))


def test_scope_is_passed_explicitly_and_only_the_requested_range_is_sent():
    api = Api()
    handler = Handler("/v1/audio/original/u1?org=o&user=u&space=s", "bytes=2-4")
    assert handle_audio_request(handler, SimpleNamespace(api=api))
    assert api.calls == [("u1", "o", "u", "security")]
    assert handler.status == 206 and handler.wfile.getvalue() == b"234"


def test_unsatisfiable_range_reports_the_full_size_without_a_body():
    handler = Handler("/v1/audio/original/u1?org=o", "bytes=99-")
    assert handle_audio_request(handler, SimpleNamespace(api=Api()))
    assert handler.status == 416 and not handler.wfile.getvalue()


def test_api_validation_errors_become_error_responses():
    def refused(*args, **kwargs):
        raise ValidationError("audio asset access is closed")

    api = Api()
    api.original = refused
    handler = Handler("/v1/audio/original/u1?org=o")
    assert handle_audio_request(handler, SimpleNamespace(api=api))
    assert handler.sent[0][0] >= 400


def test_response_failure_never_appends_json_to_audio_bytes():
    class BrokenStream:
        @staticmethod
        def write(body):
            raise ValueError("closed stream")

    handler = Handler("/v1/audio/original/u1?org=o")
    handler.wfile = BrokenStream()
    assert handle_audio_request(handler, SimpleNamespace(api=Api()))
    assert handler.close_connection
    assert handler.sent == []


def test_original_route_rejects_non_get_without_reading_bytes():
    handler = Handler("/v1/audio/original/u1?org=o")
    handler.command = "POST"
    api = Api()
    assert handle_audio_request(handler, SimpleNamespace(api=api))
    assert handler.sent[0][0] == 405
    assert api.calls == []
