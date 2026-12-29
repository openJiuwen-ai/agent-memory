# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read published audio attachments for an already authorized memory snapshot."""

from copy import deepcopy

from jiuwen_memory.common.errors import UnsupportedCapabilityError, ValidationError
from jiuwen_memory.common.type_def import LifecycleState, MemoryUnit, Modality
from jiuwen_memory.common.type_def.audio_evidence import analysis_key, asset_key
from jiuwen_memory.common.type_def.audio_evidence_codec import validate_attachment
from jiuwen_memory.control.engine import MemoryEngine


class AudioQueryService:
    def __init__(self, engine: MemoryEngine) -> None:
        self._engine = engine

    def supports_ingest(self) -> bool:
        try:
            self._engine.audio_write_binding()
        except (UnsupportedCapabilityError, ValidationError):
            return False
        return True

    def _audio_access(self, unit: MemoryUnit):
        if unit.lifecycle != LifecycleState.ACTIVE or unit.source != Modality.AUDIO:
            raise ValidationError("audio evidence requires an active audio memory")
        service = self._engine.audio_ingest
        if service is None:
            raise UnsupportedCapabilityError("audio_evidence", "audio", type(self).__name__)
        aid = unit.system_metadata.get("audio_asset_id")
        analysis_id = unit.system_metadata.get("audio_analysis_id")
        asset = service.evidence.get(unit.scope, asset_key(aid))
        if asset["state"] != "available":
            raise ValidationError("audio asset access is closed")
        record = service.evidence.get(unit.scope, analysis_key(aid, analysis_id))
        published = service.evidence.require_published_analysis(unit.scope, aid, analysis_id)
        if published["analysis"] != record:
            raise ValidationError("audio analysis is not published")
        return service, asset, record

    def evidence(self, unit: MemoryUnit) -> dict:
        service, asset, record = self._audio_access(unit)
        if record["analysis_state"] not in {"completed", "partial"}:
            raise ValidationError("audio analysis is not published")
        transcript = service.evidence.read_attachment(
            unit.scope, record["transcript_ref"], record["transcript_sha256"], 16777216
        )
        semantics = service.evidence.read_attachment(
            unit.scope, record["semantic_ref"], record["semantic_sha256"], 2097152
        )
        if any(
            v.get("asset_id") != record["asset_id"] or v.get("analysis_id") != record["analysis_id"]
            for v in (transcript, semantics)
        ):
            raise ValidationError("audio evidence identity mismatch")
        validate_attachment(semantics, transcript=transcript)
        if (
            semantics["transcript_ref"] != record["transcript_ref"]
            or semantics["transcript_sha256"] != record["transcript_sha256"]
        ):
            raise ValidationError("audio evidence transcript mismatch")
        item = next(
            (
                i
                for i in semantics["items"]
                if i["audio_item_id"] == unit.system_metadata.get("audio_item_id")
            ),
            None,
        )
        if item is None:
            raise ValidationError("audio semantic item missing")
        ids = {uid for s in item["evidence_spans"] for uid in s["utterance_ids"]}
        utterances = deepcopy([u for u in transcript["utterances"] if u["utterance_id"] in ids])
        self._audio_access(unit)
        return dict(
            unit_id=unit.id,
            content=unit.content,
            asset_id=asset["asset_id"],
            analysis_id=record["analysis_id"],
            evidence_spans=deepcopy(item["evidence_spans"]),
            timeline=transcript["timeline"],
            coverage=transcript["coverage"],
            utterances=utterances,
            producer=record["producer"],
            original_available=bool(asset["original_ref"]),
        )

    def original(self, unit: MemoryUnit) -> tuple[bytes, str]:
        service, asset, _ = self._audio_access(unit)
        if not asset["original_ref"]:
            raise UnsupportedCapabilityError("audio_original", "not_retained", type(self).__name__)
        raw = service.with_original(unit.scope, asset, lambda path: path.read_bytes())
        self._audio_access(unit)
        return raw, asset["mime_type"]
