"""Independent audio identities and trusted per-execution input."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any, TypedDict

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def.scope import Scope

AUDIO_SCHEMA = "audio-envelope/v1"
AUDIO_KEYS = frozenset(
    {
        "audio_asset_id",
        "audio_analysis_id",
        "audio_item_id",
        "audio_evidence_ref",
        "audio_start_ms",
        "audio_end_ms",
    }
)


def checked_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", value):
        raise ValidationError("invalid audio evidence identifier")
    if value in {".", ".."}:
        raise ValidationError("invalid audio evidence identifier")
    return value


def asset_identity(scope: Scope, payload_id: str) -> str:
    checked_id(payload_id)
    return hashlib.sha256(
        json.dumps([1, "audio", asdict(scope), payload_id], sort_keys=True).encode()
    ).hexdigest()


def asset_key(asset_id):
    return f"/media/assets/{checked_id(asset_id)}"


def analysis_key(asset_id, analysis_id):
    return f"/media/audio-analyses/{checked_id(asset_id)}/{checked_id(analysis_id)}"


def ledger_key(payload_id):
    return f"/ingest/audio-items/{checked_id(payload_id)}"


def original_key(asset_id, revision="source"):
    return f"/media/assets/{checked_id(asset_id)}/revisions/{checked_id(revision)}/original"


def attachment_key(asset_id, analysis_id, kind):
    if kind not in {"transcript", "semantics"}:
        raise ValidationError("invalid audio attachment kind")
    return f"/media/assets/{checked_id(asset_id)}/revisions/{checked_id(analysis_id)}/{kind}"


class AudioAsset(TypedDict):
    record_type: str
    schema_version: int
    scope: dict[str, str]
    asset_id: str
    original_ref: str | None
    source_ref: str
    sha256: str
    byte_size: int
    duration_ms: int
    sample_rate_hz: int
    channels: int
    mime_type: str
    container: str
    codec: str
    created_at: str
    state: str


class AudioAnalysis(TypedDict):
    record_type: str
    schema_version: int
    scope: dict[str, str]
    asset_id: str
    analysis_id: str
    pipeline_version: str
    producer: dict[str, Any]
    created_at: str
    analysis_state: str
    transcript_ref: str | None
    transcript_sha256: str | None
    semantic_ref: str | None
    semantic_sha256: str | None


class AudioIngestLedger(TypedDict):
    record_type: str
    schema_version: int
    scope: dict[str, str]
    payload_id: str
    source_ref: str
    asset_id: str
    preparation: dict[str, Any]
    analysis_id: str | None
    analysis_publication: dict[str, Any]
    items: list[dict[str, Any]]
    history: list[dict[str, Any]]


@dataclass(frozen=True)
class AudioInput:
    asset_id: str
    analysis_id: str
    duration_ms: int
    # Invokes the consumer while a verified private staging file exists.
    with_original: Callable
    publish_transcript: Callable[[dict], dict]
    cached_transcript: dict | None = None
    original_sha256: str = ""


def source_key(source_ref):
    from jiuwen_memory.common.type_def.image_evidence import canonical_source_ref

    canonical = canonical_source_ref(source_ref)
    return f'/media/by-source/audio/{hashlib.sha256(canonical.encode()).hexdigest()}'
