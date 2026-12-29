"""Token Plan's synchronous DashScope ASR with bounded local audio chunks."""

import base64
import math
from collections.abc import Mapping

import httpx

from jiuwen_memory.common._support import outbound_verify
from jiuwen_memory.common.egress import declare
from jiuwen_memory.common.errors import BackendError
from jiuwen_memory.common.ingest_cancellation import check_ingest_cancelled
from jiuwen_memory.common.media.video_errors import model_failure

from .video_asr import (
    OpenAITranscriptionVideoAsr,
    VideoAsrProducer,
    _build_remote_asr,
    _fix_monotonic_timestamps,
    _seconds_to_hhmmss,
    _split_audio_to_chunks,
)

SUFFIX = "/services/aigc/multimodal-generation/generation"


def endpoint_url(base):
    base = base.rstrip("/")
    if base.endswith(f"/api/v1{SUFFIX}"):
        return base
    if base.endswith("/api/v1"):
        return f"{base}{SUFFIX}"
    raise BackendError("Token Plan ASR URL must end with /api/v1 or the full generation path")


def _word_spans(sentence: Mapping, text: str, offset: float) -> list[tuple[float, float, int]]:
    """Locate timed tokens in the original sentence, preserving its whitespace and punctuation."""
    words = sentence.get("words")
    if not isinstance(words, list):
        return []
    spans = []
    pos = 0
    previous = float(sentence["begin_time"]) / 1000
    limit = float(sentence["end_time"]) / 1000
    for word in words:
        if not isinstance(word, Mapping) or not isinstance(word.get("text"), str):
            return []
        punctuation = word.get("punctuation") or ""
        if not isinstance(punctuation, str):
            return []
        token = word["text"] + punctuation
        if not token.strip():
            continue
        try:
            start = float(word["begin_time"]) / 1000
            end = float(word["end_time"]) / 1000
        except (KeyError, TypeError, ValueError, OverflowError):
            return []
        if not previous <= start <= end <= limit:
            return []
        previous = end
        for char in token:
            if char.isspace():
                continue
            while pos < len(text) and text[pos].isspace():
                pos += 1
            if pos >= len(text) or char != text[pos]:
                return []
            pos += 1
        spans.append((start + offset, end + offset, pos))
    # Partial alignments could silently drop words. Keep sentence evidence intact instead.
    return spans if pos == len(text) and spans and spans[0][0] < spans[-1][1] else []


def parse_segments(payload, offset):
    output = payload.get("output")
    if not isinstance(output, Mapping):
        raise BackendError("Token Plan ASR returned invalid output")
    sentences = output.get("sentences")
    if sentences is None:
        sentence = output.get("sentence")
        if not isinstance(sentence, Mapping) or "text" not in sentence:
            raise BackendError("Token Plan ASR returned no sentence result")
        sentences = [sentence]
    if not isinstance(sentences, list) or any(not isinstance(s, Mapping) for s in sentences):
        raise BackendError("Token Plan ASR returned invalid sentences")
    result = []
    for sentence in sentences:
        if not isinstance(sentence.get("text"), str):
            raise BackendError("Token Plan ASR returned invalid sentence text")
        text = str(sentence.get("text", "")).strip()
        if not text:
            continue
        try:
            start = float(sentence["begin_time"]) / 1000
            end = float(sentence["end_time"]) / 1000
            if not (math.isfinite(start) and math.isfinite(end) and 0 <= start <= end <= 300):
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise BackendError("Token Plan ASR returned invalid sentence timestamps") from exc
        segment = {"start": start + offset, "end": end + offset, "text": text}
        spans = _word_spans(sentence, text, offset)
        if spans:
            segment["word_spans"] = spans
        result.append(segment)
    if not result and output.get("text", "").strip():
        raise BackendError("Token Plan ASR returned text without sentence timestamps")
    return result


class TokenPlanVideoAsr(OpenAITranscriptionVideoAsr):
    def health(self):
        endpoint_url(self._endpoint().base_url or "")

    def transcribe(self, audio_path, *, language, chunk_seconds):
        endpoint = self._endpoint()
        url = endpoint_url(endpoint.base_url or "")
        chunks = _split_audio_to_chunks(
            audio_path,
            audio_path.parent / "asr_chunks",
            chunk_seconds=min(290, max(1, chunk_seconds)),
        )
        segments = []
        client_options = {"timeout": self._timeout}
        if self._ssl_verify:
            client_options["verify"] = outbound_verify(self._ssl_ca_cert)
        with httpx.Client(**client_options) as client:
            for path, offset in chunks:
                check_ingest_cancelled()
                if path.stat().st_size > 10 * 1024**2:
                    raise BackendError("Token Plan ASR audio chunk exceeds 10 MiB")
                data = "data:audio/wav;base64," + base64.b64encode(path.read_bytes()).decode(
                    "ascii"
                )
                parameters = {"format": "wav"}
                if language:
                    parameters["language_hints"] = [language]
                try:
                    response = client.post(
                        url,
                        headers={"Authorization": f"Bearer {endpoint.api_key}"},
                        json={
                            "model": endpoint.model,
                            "input": {
                                "messages": [
                                    {
                                        "role": "user",
                                        "content": [
                                            {"type": "input_audio", "input_audio": {"data": data}}
                                        ],
                                    }
                                ]
                            },
                            "parameters": parameters,
                        },
                    )
                    # DashScope reports an audio track without speech as a client error.
                    # Skip only this chunk, keeping timestamps for later speech intact.
                    if response.status_code == 400:
                        error = response.json()
                        if (
                            isinstance(error, Mapping)
                            and error.get("code") == "CLIENT_ERROR"
                            and error.get("message") == "ASR_RESPONSE_HAVE_NO_WORDS"
                        ):
                            check_ingest_cancelled()
                            continue
                    response.raise_for_status()
                    payload = response.json()
                except (httpx.HTTPError, ValueError) as exc:
                    # Do not include remote bodies, keys or Base64 audio in diagnostics.
                    raise model_failure("asr", exc) from None
                check_ingest_cancelled()
                if not isinstance(payload, Mapping) or payload.get("code"):
                    raise BackendError("Token Plan ASR returned an error response")
                segments.extend(parse_segments(payload, offset))
        segments.sort(key=lambda s: s["start"])
        return [
            {
                **s,
                "start": _seconds_to_hhmmss(s["start"]),
                "end": _seconds_to_hhmmss(s["end"]),
            }
            for s in _fix_monotonic_timestamps(segments)
        ]


@VideoAsrProducer.register("token_plan")
def build_token_plan(config):
    return _build_remote_asr(config, TokenPlanVideoAsr)


declare(
    "asr",
    "token_plan",
    remote=True,
    sends={"query"},
    endpoint_param="asr_base_url",
    note="audio chunks encoded as Base64",
)
