"""Standalone audio transcription with original-relative time evidence."""

import hashlib
import math

from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.ingest_cancellation import check_ingest_cancelled
from jiuwen_memory.common.normalizer.audio_asr import transcribe_audio
from jiuwen_memory.common.normalizer.base import NormalizationResult, Normalizer, NormalizerProducer
from jiuwen_memory.common.normalizer.normalizer_impl.video_asr import VideoAsrProducer
from jiuwen_memory.common.type_def import Modality
from jiuwen_memory.common.type_def.audio_evidence import AUDIO_SCHEMA
from jiuwen_memory.common.type_def.audio_evidence_codec import encode, validate_attachment


def milliseconds(value):
    if isinstance(value, bool):
        raise ValidationError("invalid ASR timestamp")
    try:
        if isinstance(value, str) and ":" in value:
            parts = value.split(":")
            if len(parts) != 3:
                raise ValueError("timestamp requires hh:mm:ss")
            seconds = float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
            precision = 1 if "." in parts[2] else 1000
        else:
            seconds, precision = float(value), 1000
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("invalid seconds")
        return round(seconds * 1000), precision
    except (TypeError, ValueError) as exc:
        raise ValidationError("invalid ASR timestamp") from exc


class AudioNormalizer(Normalizer):
    def __init__(
        self,
        asr,
        *,
        language=None,
        asr_chunk_seconds=600,
        max_transcript_bytes=16777216,
        max_utterances=100000,
        max_envelope_bytes=65536,
        allow_partial=False,
    ):
        limits = (
            (asr_chunk_seconds, 600),
            (max_transcript_bytes, 16777216),
            (max_utterances, 100000),
            (max_envelope_bytes, 65536),
        )
        if any(type(v) is not int or not 0 < v <= cap for v, cap in limits):
            raise ValidationError("invalid audio normalizer limits")
        self.asr, self.language, self.chunk_seconds = asr, language, asr_chunk_seconds
        self.max_transcript_bytes, self.max_utterances = max_transcript_bytes, max_utterances
        self.max_envelope_bytes = max_envelope_bytes
        if not isinstance(allow_partial, bool):
            raise ValidationError("allow_partial must be boolean")
        self.allow_partial = allow_partial

    @staticmethod
    def plugin_type():
        return PluginType.NORMALIZER

    def health(self):
        self.asr.health()

    def modalities(self):
        return [Modality.AUDIO]

    def structured_modalities(self):
        return frozenset({Modality.AUDIO})

    def result_schemas(self, modality):
        return frozenset({AUDIO_SCHEMA}) if modality == Modality.AUDIO else frozenset()

    def normalize(self, payload):
        return self.normalize_result(payload).content

    def normalize_result(self, payload):
        if payload.modality != Modality.AUDIO:
            raise ValidationError("audio normalizer requires AUDIO")
        if not payload.uri:
            return NormalizationResult(payload.data.decode("utf-8"))
        trusted = payload.audio_input
        if trusted is None:
            raise ValidationError("audio normalization requires verified input")
        identity = {"provider": type(self.asr).__name__, "model": None, "endpoint_sha256": None}
        endpoint_fn = getattr(self.asr, "_endpoint", None)
        if callable(endpoint_fn):
            endpoint = endpoint_fn()
            identity.update(
                model=endpoint.model,
                endpoint_sha256=hashlib.sha256((endpoint.base_url or "").encode()).hexdigest(),
            )
        fingerprint = hashlib.sha256(
            encode(
                dict(
                    asr=identity,
                    language=self.language,
                    chunk_seconds=self.chunk_seconds,
                    max_transcript_bytes=self.max_transcript_bytes,
                    max_utterances=self.max_utterances,
                )
            )
        ).hexdigest()
        check_ingest_cancelled()
        if trusted.cached_transcript is not None:
            cached = trusted.cached_transcript
            transcript = validate_attachment(cached["attachment"])
            if transcript.get("config_sha256") != fingerprint:
                raise ValidationError("cached ASR configuration differs; new analysis required")
            if transcript.get("original_sha256") != trusted.original_sha256:
                raise ValidationError("cached transcript original digest differs")
            if len(encode(transcript)) > self.max_transcript_bytes:
                raise ValidationError("cached transcript exceeds budget")
            if (transcript["asset_id"], transcript["analysis_id"]) != (
                trusted.asset_id,
                trusted.analysis_id,
            ):
                raise ValidationError("cached transcript identity differs")
            receipt = cached
        else:
            rows = trusted.with_original(
                lambda path: transcribe_audio(
                    self.asr,
                    path,
                    language=self.language,
                    chunk_seconds=self.chunk_seconds,
                    max_bytes=self.max_transcript_bytes,
                    max_utterances=self.max_utterances,
                    duration_ms=trusted.duration_ms,
                    allow_partial=self.allow_partial,
                )
            )
            utterances, raw_asr, total, precision = [], [], 0, 1
            for row in rows:
                check_ingest_cancelled()
                # Keep only documented evidence fields; never persist paths or credentials.
                evidence_fields = (
                    "start", "end", "text", "speaker_id", "confidence", "channel", "overlap",
                )
                raw = {k: row[k] for k in evidence_fields if k in row}
                total += len(encode(raw))
                if total > self.max_transcript_bytes or len(raw_asr) >= self.max_utterances:
                    raise ValidationError("audio transcript exceeds budget")
                raw_asr.append(raw)
                if not isinstance(row.get("text"), str):
                    raise ValidationError("ASR text must be a string")
                if not row["text"].strip():
                    continue
                start, p1 = milliseconds(row.get("start"))
                end, p2 = milliseconds(row.get("end"))
                precision = max(precision, row.get("time_precision_ms", max(p1, p2)))
                utterances.append(
                    dict(
                        utterance_id=f"utt_{len(utterances):06d}",
                        start_ms=start,
                        end_ms=end,
                        text=row["text"],
                        speaker_id=row.get("speaker_id"),
                        confidence=row.get("confidence"),
                        channel=row.get("channel"),
                        overlap=row.get("overlap"),
                    )
                )
            transcript = dict(
                record_type="audio_transcript",
                schema_version=1,
                asset_id=trusted.asset_id,
                analysis_id=trusted.analysis_id,
                config_sha256=fingerprint,
                original_sha256=trusted.original_sha256,
                producer={
                    **identity,
                    "mode": "digital_silence"
                    if getattr(rows, "digital_silence", False)
                    else "asr",
                },
                timeline=dict(
                    unit="ms",
                    origin="original_audio_start",
                    duration_ms=trusted.duration_ms,
                    recording_started_at=None,
                    time_precision_ms=precision,
                ),
                coverage=getattr(rows, "coverage", None)
                or dict(
                    state="completed", processed_ranges=[[0, trusted.duration_ms]], failed_ranges=[]
                ),
                utterances=utterances,
                sound_events=[],
                raw_asr=raw_asr,
                conversion=dict(
                    version=1, native_time_unit="seconds_or_hhmmss", offset_owner="asr_service"
                ),
            )
            validate_attachment(transcript)
            if len(encode(transcript)) > self.max_transcript_bytes:
                raise ValidationError("audio transcript exceeds encoded budget")
            receipt = trusted.publish_transcript(transcript)
        envelope = dict(
            schema=AUDIO_SCHEMA,
            payload_id=payload.id,
            asset_id=trusted.asset_id,
            analysis_id=trusted.analysis_id,
            transcript_ref=receipt["transcript_ref"],
            transcript_sha256=receipt["transcript_sha256"],
        )
        raw = encode(envelope)
        if len(raw) > self.max_envelope_bytes:
            raise ValidationError("audio envelope exceeds budget")
        check_ingest_cancelled()
        return NormalizationResult(raw.decode("utf-8"), "structured", AUDIO_SCHEMA)


@NormalizerProducer.register("audio")
def _build(config):
    params = dict(config.params)
    params.pop("asr_port", None)
    return AudioNormalizer(VideoAsrProducer.dep(config, "asr_port"), **params)
