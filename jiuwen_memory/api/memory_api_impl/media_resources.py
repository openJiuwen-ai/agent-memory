# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Authenticated media facade sharing the owning API's add/get and lifecycle."""

from dataclasses import asdict
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from jiuwen_memory.api.media_resources import MediaCapabilities
from jiuwen_memory.common.errors import UnsupportedCapabilityError, ValidationError
from jiuwen_memory.common.security.types import RequestSecurityContext
from jiuwen_memory.common.type_def import LifecycleState, Modality, Scope
from jiuwen_memory.control.application.audio_query import AudioQueryService
from jiuwen_memory.control.application.query import MemoryQueryService
from jiuwen_memory.control.engine import MemoryEngine
from jiuwen_memory.control.video_resources import VideoResourceService

if TYPE_CHECKING:
    from .local_memory_api import LocalMemoryAPI


class ImageResources:
    def __init__(self, api: "LocalMemoryAPI", queries: MemoryQueryService) -> None:
        self._api = api
        self._queries = queries

    def upload(self, data, scope, *, security, upload_id, tags=None, project=""):
        """Admit uploaded bytes through the same authenticated add orchestration."""
        import uuid

        from jiuwen_memory.common.image_input import image_upload

        if not isinstance(data, bytes) or not 0 < len(data) <= 20000000:
            raise ValidationError("image upload exceeds the byte budget")
        try:
            identifier = uuid.UUID(upload_id).hex
        except (ValueError, TypeError, AttributeError):
            raise ValidationError("invalid image upload identity") from None
        uri = "image-upload://" + identifier
        token = image_upload.set((uri, scope, data))
        try:
            metadata = {"project": project} if project else None
            return self._api.add(
                uri, scope, Modality.IMAGE, security=security, tags=tags,
                system_metadata=metadata,
            )
        finally:
            image_upload.reset(token)

    def original(self, source_ref, scope, *, media_revision, security):
        return self._get_image_bytes(source_ref, scope, media_revision, security, preview=False)

    def supports_ingest(self):
        return self._queries.supports_image_ingest()

    def preview(self, source_ref, scope, *, media_revision, security):
        return self._get_image_bytes(source_ref, scope, media_revision, security, preview=True)

    def _get_image_bytes(self, source_ref, scope, media_revision, security, *, preview):
        if not isinstance(media_revision, str) or not media_revision:
            raise ValidationError("image original requires the body's media_revision")
        unit_id = self._queries.image_source_id(scope, source_ref)
        # Public get performs trusted-context, full Scope and per-unit READ checks
        # before the first media manifest or chunk is fetched.
        unit = self._api.get(unit_id, scope, security=security)
        if unit.source != Modality.IMAGE or unit.lifecycle not in {
            LifecycleState.ACTIVE, LifecycleState.ARCHIVED,
        }:
            raise ValidationError("image original is not available for inactive memory")
        return self._queries.image_original(unit, media_revision, preview=preview)


class AudioResources:
    def __init__(self, api: "LocalMemoryAPI", queries: AudioQueryService, privacy) -> None:
        self._api = api
        self._queries = queries
        self._privacy = privacy

    def supports_ingest(self) -> bool:
        return self._queries.supports_ingest()

    def upload(self, data, scope, *, upload_id, security, project=""):
        import uuid

        from jiuwen_memory.common.audio_input import audio_upload

        try:
            canonical = str(uuid.UUID(upload_id))
        except (ValueError, TypeError, AttributeError):
            raise ValidationError("invalid audio upload ID") from None
        if canonical != upload_id or not isinstance(data, bytes) or not 0 < len(data) <= 33554432:
            raise ValidationError("invalid audio upload bytes or ID")
        uri = "audio-upload://" + upload_id
        token = audio_upload.set((uri, scope, data))
        try:
            metadata = {"payload_id": upload_id}
            if project:
                metadata["project"] = project
            return self._api.add(uri, scope, Modality.AUDIO, security=security,
                            system_metadata=metadata)
        finally:
            audio_upload.reset(token)

    def _recheck(self, unit, scope, security):
        current = self._api.get(unit.id, scope, security=security)
        keys = ("audio_asset_id", "audio_analysis_id", "audio_item_id")
        if (
            current.lifecycle != LifecycleState.ACTIVE or current.source != Modality.AUDIO
            or any(current.system_metadata.get(k) != unit.system_metadata.get(k) for k in keys)
        ):
            raise ValidationError("audio memory changed while reading its evidence")

    def evidence(self, unit_id, scope, *, security):
        unit = self._api.get(unit_id, scope, security=security)
        result = self._queries.evidence(unit)
        if self._privacy:
            for utterance in result["utterances"]:
                utterance["text"] = self._privacy.preview(utterance["text"])
        result["original_endpoint"] = (
            f"/v1/audio/original/{unit.id}?" + urlencode(asdict(unit.scope))
            if result["original_available"] else None
        )
        self._recheck(unit, scope, security)
        return result

    def original(self, unit_id, scope, *, security):
        unit = self._api.get(unit_id, scope, security=security)
        result = self._queries.original(unit)
        self._recheck(unit, scope, security)
        return result


class VideoResources:
    def __init__(self, api: "LocalMemoryAPI", engine: MemoryEngine) -> None:
        self._api = api
        self._engine = engine
        self.archive: VideoResourceService | None = None
        self.embedding_configured = False

    def supports_ingest(self) -> bool:
        updates = self.archive.model_updates if self.archive is not None else None
        if updates is not None and not all(updates.enabled.values()):
            return False
        return (
            self.embedding_configured
            and self._engine.video_ingest_preflight() is not None
        )

    def prepare_ingest(
        self, uri: str, scope: Scope, *, security: RequestSecurityContext, project: str,
    ) -> str:
        metadata = {"infer": True, "pipeline": "video", "project": project}
        self._api.check_write(scope, security, system_metadata=metadata)
        if not self.embedding_configured:
            raise ValidationError("configure an Embedding model before adding video memories")
        updates = self.archive.model_updates if self.archive is not None else None
        if updates is not None:
            updates.check_enabled()
        preflight = self._engine.video_ingest_preflight()
        if preflight is None:
            raise UnsupportedCapabilityError(
                "local_ingest", "video", type(self._engine).__name__
            )
        return preflight(uri, scope)


class LocalMediaResources:
    def __init__(
        self, api: "LocalMemoryAPI", engine: MemoryEngine, queries: MemoryQueryService, privacy
    ) -> None:
        self.image = ImageResources(api, queries)
        self.audio = AudioResources(api, AudioQueryService(engine), privacy)
        self.video = VideoResources(api, engine)

    def capabilities(self) -> MediaCapabilities:
        return MediaCapabilities(
            image=self.image.supports_ingest(),
            audio=self.audio.supports_ingest(),
            video=self.video.supports_ingest(),
            video_embedding_configured=self.video.embedding_configured,
        )
