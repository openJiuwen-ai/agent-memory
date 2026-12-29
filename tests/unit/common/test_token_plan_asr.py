"""Token Plan protocol, chunk offset and fail-closed timestamp checks."""

import json

import httpx
import pytest

from jiuwen_memory.common.errors import BackendError
from jiuwen_memory.common.normalizer.normalizer_impl import token_plan_asr as module

pytestmark = pytest.mark.unit


def test_token_plan_chunks_request_and_restore_global_timestamps(tmp_path, monkeypatch):
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"synthetic")
    observed = []

    def split(*args, **kwargs):
        assert kwargs["chunk_seconds"] == 290, "provider must cap old 600-second configuration"
        return [(audio, 0), (audio, 290)]

    monkeypatch.setattr(module, "_split_audio_to_chunks", split)

    def respond(request):
        payload = json.loads(request.content)
        observed.append(payload)
        assert request.headers["Authorization"] == "Bearer test-secret"
        assert payload["parameters"]["format"] == "wav"
        assert payload["input"]["messages"][0]["content"][0]["type"] == "input_audio"
        return httpx.Response(
            200,
            json={"output": {"sentence": {"text": "hello", "begin_time": 1000, "end_time": 2000}}},
        )

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(module.httpx, "Client", lambda **kwargs: client)
    asr = module.TokenPlanVideoAsr(
        model_name="qwen-audio-3.0-asr-flash",
        base_url="https://example.test/api/v1",
        api_key="test-secret",
    )
    result = asr.transcribe(audio, language="en", chunk_seconds=600)
    assert result == [
        {"start": "00:00:01", "end": "00:00:02", "text": "hello"},
        {"start": "00:04:51", "end": "00:04:52", "text": "hello"},
    ], "chunk offsets must restore video-relative timestamps"
    assert len(observed) == 2


@pytest.mark.parametrize(
    "sentence",
    [
        {"text": "hello"},
        {"text": "hello", "begin_time": -1, "end_time": 2},
        {"text": "hello", "begin_time": 0, "end_time": float("nan")},
    ],
)
def test_token_plan_requires_real_timestamps(sentence):
    with pytest.raises(BackendError):
        module.parse_segments({"output": {"sentence": sentence}}, 0)
    with pytest.raises(BackendError):
        module.parse_segments({"output": {"text": "text only"}}, 0)


def test_token_plan_rejects_wrong_endpoint_and_accepts_full_url():
    with pytest.raises(BackendError):
        module.endpoint_url("https://example.test/apps/anthropic")
    full = "https://example.test/api/v1" + module.SUFFIX
    assert module.endpoint_url(full) == full


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"output": {}},
        {"output": {"sentence": "bad"}},
        {"output": {"sentences": "bad"}},
        {"output": {"sentences": [None]}},
    ],
)
def test_token_plan_does_not_silently_accept_malformed_results(payload):
    with pytest.raises(BackendError):
        module.parse_segments(payload, 0)


@pytest.mark.parametrize("status, reason", [
    (401, "auth"), (403, "auth"), (404, "endpoint"), (408, "timeout"),
    (429, "limit"), (500, "failed"),
])
def test_asr_http_error_is_a_public_code(tmp_path, monkeypatch, status, reason):
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"synthetic")
    monkeypatch.setattr(module, "_split_audio_to_chunks", lambda *a, **kw: [(audio, 0)])
    transport = httpx.MockTransport(lambda request: httpx.Response(status, text="private"))
    client = httpx.Client(transport=transport)
    monkeypatch.setattr(module.httpx, "Client", lambda **kwargs: client)
    asr = module.TokenPlanVideoAsr(
        model_name="test-asr", base_url="https://example.test/api/v1", api_key="test-secret",
    )
    with pytest.raises(BackendError) as error:
        asr.transcribe(audio, language=None, chunk_seconds=15)
    assert str(error.value) == f"video_asr_{reason}"


def test_dashscope_wrapped_transport_timeout():
    from requests.exceptions import ReadTimeout
    from urllib3.exceptions import ReadTimeoutError

    from jiuwen_memory.common.media.video_errors import model_failure

    for cause in (ReadTimeout("private URL"), ReadTimeoutError(None, "private URL", "timeout")):
        error = BackendError("upstream request failed")
        error.__cause__ = cause
        assert str(model_failure("asr", error)) == "video_asr_timeout"


@pytest.mark.parametrize("silence", [True, False])
def test_token_plan_skips_only_explicit_no_words_chunks(tmp_path, monkeypatch, silence):
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"synthetic")
    monkeypatch.setattr(
        module, "_split_audio_to_chunks", lambda *a, **kw: [(audio, 0), (audio, 15)]
    )
    responses = iter([
        httpx.Response(400, json={
            "code": "CLIENT_ERROR",
            "message": "ASR_RESPONSE_HAVE_NO_WORDS" if silence else "INVALID_AUDIO",
        }),
        httpx.Response(200, json={"output": {"sentence": {
            "text": "speech", "begin_time": 0, "end_time": 1000,
        }}}),
    ])
    client = httpx.Client(transport=httpx.MockTransport(lambda request: next(responses)))
    monkeypatch.setattr(module.httpx, "Client", lambda **kwargs: client)
    asr = module.TokenPlanVideoAsr(
        model_name="test-asr", base_url="https://example.test/api/v1", api_key="test-secret",
    )
    if not silence:
        with pytest.raises(BackendError):
            asr.transcribe(audio, language=None, chunk_seconds=15)
        return
    assert asr.transcribe(audio, language=None, chunk_seconds=15) == [
        {"start": "00:00:15", "end": "00:00:16", "text": "speech"},
    ]
