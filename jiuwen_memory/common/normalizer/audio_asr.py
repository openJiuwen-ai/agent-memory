"""Per-call audio evidence policy; legacy video output remains unchanged."""

import json
import wave
from contextlib import contextmanager
from contextvars import ContextVar

import openai

from jiuwen_memory.common.errors import BackendError, ValidationError
from jiuwen_memory.common.ingest_cancellation import check_ingest_cancelled

AUDIO_ASR = ContextVar("audio_asr_evidence_policy", default=None)


class AudioAsrSegments(list):
    coverage = None
    digital_silence = False


def is_digital_silence(path):
    """Recognize exact PCM silence only; never treat quiet speech as no speech."""
    if path is None:
        return False
    try:
        with wave.open(str(path), "rb") as source:
            if source.getnframes() == 0 or source.getcomptype() != "NONE":
                return False
            silence = 128 if source.getsampwidth() == 1 else 0
            while True:
                chunk = source.readframes(65536)
                if not chunk:
                    break
                check_ingest_cancelled()
                if any(value != silence for value in chunk):
                    return False
            return True
    except (wave.Error, EOFError):
        return False


@contextmanager
def audio_chunk(target, start, end):
    """Only opt-in standalone audio retains successful chunks after a service failure."""
    policy = AUDIO_ASR.get()
    previous = len(target)
    try:
        yield
    except Exception as exc:
        if (
            policy is None
            or not policy["allow_partial"]
            or not isinstance(exc, (BackendError, openai.APIError))
        ):
            raise
        del target[previous:]
        policy["failed_ranges"].append([round(start * 1000), round(end * 1000)])
    else:
        if policy is not None:
            policy["processed_ranges"].append([round(start * 1000), round(end * 1000)])


def read_json_response(response):
    policy = AUDIO_ASR.get()
    if policy is None:
        return response.json()
    chunks = (
        response.iter_bytes(65536)
        if hasattr(response, "iter_bytes")
        else response.iter_content(65536)
    )
    body = bytearray()
    for chunk in chunks:
        check_ingest_cancelled()
        if len(body) + len(chunk) > policy["max_bytes"]:
            raise ValidationError("ASR response exceeds byte budget")
        body.extend(chunk)
    return json.loads(body)


def append_segment(target, segment):
    policy = AUDIO_ASR.get()
    if policy is not None:
        check_ingest_cancelled()
        policy["count"] += 1
        policy["bytes"] += len(json.dumps(segment, ensure_ascii=False).encode())
        if policy["count"] > policy["max_utterances"] or policy["bytes"] > policy["max_bytes"]:
            raise ValidationError("ASR accumulated transcript exceeds audio budget")
    target.append(segment)


def audio_segments(segments, *, precision_ms=1000):
    """Preserve overlaps; deduplicate only identical text at identical coordinates."""
    result, seen = AudioAsrSegments(), set()
    for segment in segments:
        identity = (segment["start"], segment["end"], segment["text"])
        if identity in seen:
            continue
        seen.add(identity)
        result.append({**segment, "time_precision_ms": precision_ms})
    policy = AUDIO_ASR.get()
    if policy is not None and policy["failed_ranges"]:
        result.coverage = dict(
            state="partial",
            processed_ranges=policy["processed_ranges"],
            failed_ranges=policy["failed_ranges"],
        )
    return result


def transcribe_audio(
    service,
    path,
    *,
    language,
    chunk_seconds,
    max_bytes,
    max_utterances,
    duration_ms,
    allow_partial=False,
):
    policy = dict(
        max_bytes=max_bytes,
        max_utterances=max_utterances,
        count=0,
        bytes=0,
        allow_partial=allow_partial,
        duration_ms=duration_ms,
        processed_ranges=[],
        failed_ranges=[],
    )
    token = AUDIO_ASR.set(policy)
    try:
        if is_digital_silence(path):
            result = AudioAsrSegments()
            result.digital_silence = True
            return result
        try:
            return service.transcribe(path, language=language, chunk_seconds=chunk_seconds)
        except openai.APITimeoutError:
            raise TimeoutError("audio ASR request timed out") from None
        except openai.APIError as exc:
            raise BackendError("audio ASR request failed: " + type(exc).__name__) from None
    finally:
        AUDIO_ASR.reset(token)
