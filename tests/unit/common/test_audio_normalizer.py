"""Standalone audio budgets, time fidelity and partial ASR evidence."""

import pytest

from jiuwen_memory.common.errors import BackendError, ValidationError
from jiuwen_memory.common.normalizer.audio_asr import (
    append_segment,
    audio_chunk,
    audio_segments,
    transcribe_audio,
)
from jiuwen_memory.common.normalizer.normalizer_impl.audio_normalizer import milliseconds

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("sample,expected", [(b"\x00\x00", True), (b"\x01\x00", False)])
def test_only_exact_pcm_silence_bypasses_asr(tmp_path, sample, expected):
    import wave

    from jiuwen_memory.common.normalizer.audio_asr import is_digital_silence

    path = tmp_path / "sample.wav"
    with wave.open(str(path), "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(16000)
        target.writeframes(sample * 1600)
    assert is_digital_silence(path) is expected


def test_seconds_precision_is_not_fabricated():
    assert milliseconds("00:00:12") == (12000, 1000)
    assert milliseconds("00:00:12.500") == (12500, 1)
    with pytest.raises(ValidationError):
        milliseconds(float("nan"))


def test_partial_asr_preserves_ranges_and_overlap():
    class ASR:
        @staticmethod
        def transcribe(path, **kwargs):
            result = []
            with audio_chunk(result, 0, 3):
                append_segment(result, dict(start=0, end=2, text="a"))
                append_segment(result, dict(start=1, end=3, text="b"))
            with audio_chunk(result, 3, 5):
                raise BackendError("service failed")
            return audio_segments(result)

    rows = transcribe_audio(
        ASR(),
        None,
        language=None,
        chunk_seconds=3,
        max_bytes=1000,
        max_utterances=10,
        duration_ms=5000,
        allow_partial=True,
    )
    assert rows[1]["start"] == 1
    assert rows.coverage == dict(
        state="partial", processed_ranges=[[0, 3000]], failed_ranges=[[3000, 5000]]
    )
    with pytest.raises(BackendError):
        transcribe_audio(
            ASR(),
            None,
            language=None,
            chunk_seconds=3,
            max_bytes=1000,
            max_utterances=10,
            duration_ms=5000,
        )
    with pytest.raises(ValidationError):
        transcribe_audio(
            ASR(),
            None,
            language=None,
            chunk_seconds=3,
            max_bytes=10,
            max_utterances=10,
            duration_ms=5000,
            allow_partial=True,
        )


@pytest.mark.parametrize("timeout", [False, True])
def test_asr_sdk_errors_preserve_domain_failure_without_remote_content(timeout):
    import httpx
    import openai

    class ASR:
        @staticmethod
        def transcribe(*args, **kwargs):
            request = httpx.Request("POST", "https://asr.invalid")
            if timeout:
                raise openai.APITimeoutError(request=request)
            raise openai.APIConnectionError(request=request)

    with pytest.raises(TimeoutError if timeout else BackendError) as caught:
        transcribe_audio(
            ASR(), None, language=None, chunk_seconds=3,
            max_bytes=1000, max_utterances=10, duration_ms=5000,
        )
    assert "https://" not in str(caught.value)
