"""Token Plan's synchronous DashScope ASR with bounded local audio chunks."""

import base64
import math
from collections.abc import Mapping
from contextlib import nullcontext

import httpx

from jiuwen_memory.common._support import outbound_verify
from jiuwen_memory.common.egress import declare
from jiuwen_memory.common.errors import BackendError
from jiuwen_memory.common.ingest_cancellation import check_ingest_cancelled
from jiuwen_memory.common.normalizer.audio_asr import (
    AUDIO_ASR,
    append_segment,
    audio_chunk,
    audio_segments,
    read_json_response,
)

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
        append_segment(result, {"start": start + offset, "end": end + offset, "text": text})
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
            for chunk_index, (path, offset) in enumerate(chunks):
                end_offset = (chunks[chunk_index + 1][1] if chunk_index + 1 < len(chunks)
                              else (AUDIO_ASR.get()['duration_ms'] / 1000 if AUDIO_ASR.get()
                                    else offset + chunk_seconds))
                with audio_chunk(segments, offset, end_offset):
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
                        request_options = dict(
                            headers={"Authorization": f"Bearer {endpoint.api_key}"},
                            json={
                                "model": endpoint.model,
                                "input": {
                                    "messages": [
                                        {
                                            "role": "user",
                                            "content": [
                                                {
                                                    "type": "input_audio",
                                                    "input_audio": {"data": data},
                                                }
                                            ],
                                        }
                                    ]
                                },
                                "parameters": parameters,
                            },
                        )
                        request = (
                            nullcontext(client.post(url, **request_options))
                            if AUDIO_ASR.get() is None
                            else client.stream("POST", url, **request_options)
                        )
                        with request as response:
                            # DashScope reports an audio track without speech as a client error.
                            # Skip only this chunk, keeping timestamps for later speech intact.
                            if response.status_code == 400:
                                error = read_json_response(response)
                                if (
                                    isinstance(error, Mapping)
                                    and error.get("code") == "CLIENT_ERROR"
                                    and error.get("message") == "ASR_RESPONSE_HAVE_NO_WORDS"
                                ):
                                    check_ingest_cancelled()
                                    continue
                            response.raise_for_status()
                            payload = read_json_response(response)
                    except (httpx.HTTPError, ValueError) as exc:
                        # Do not include remote bodies, keys or Base64 audio in diagnostics.
                        raise BackendError(
                            "Token Plan ASR request failed: " + type(exc).__name__
                        ) from None
                    check_ingest_cancelled()
                    if not isinstance(payload, Mapping) or payload.get("code"):
                        raise BackendError("Token Plan ASR returned an error response")
                    segments.extend(parse_segments(payload, offset))
        if AUDIO_ASR.get() is not None:
            return audio_segments(segments, precision_ms=1)
        return [
            {
                "start": _seconds_to_hhmmss(s["start"]),
                "end": _seconds_to_hhmmss(s["end"]),
                "text": s["text"],
            }
            for s in _fix_monotonic_timestamps(sorted(segments, key=lambda s: s["start"]))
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
