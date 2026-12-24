# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Public media ports. Resource reads always require the caller's security context."""

from dataclasses import dataclass
from typing import Protocol

from jiuwen_memory.common.security.types import RequestSecurityContext
from jiuwen_memory.common.type_def import MemoryUnit, Scope
from jiuwen_memory.control.video_resources import VideoResourceService


@dataclass(frozen=True)
class MediaCapabilities:
    """Current write capabilities. These flags do not authorize reads or writes."""

    image: bool = False
    audio: bool = False
    video: bool = False
    video_embedding_configured: bool = False


class ImageResourceService(Protocol):
    def upload(
        self, data: bytes, scope: Scope, *, security: RequestSecurityContext,
        upload_id: str, tags: list[str] | None = None, project: str = "",
    ) -> list[MemoryUnit]:
        ...

    def original(
        self, source_ref: str, scope: Scope, *, media_revision: str,
        security: RequestSecurityContext,
    ) -> bytes:
        ...

    def preview(
        self, source_ref: str, scope: Scope, *, media_revision: str,
        security: RequestSecurityContext,
    ) -> bytes:
        ...


class AudioResourceService(Protocol):
    def upload(
        self, data: bytes, scope: Scope, *, upload_id: str,
        security: RequestSecurityContext, project: str = "",
    ) -> list[MemoryUnit]:
        ...

    def evidence(
        self, unit_id: str, scope: Scope, *, security: RequestSecurityContext
    ) -> dict:
        """Read the audio memory's time evidence and coverage."""
        ...

    def original(
        self, unit_id: str, scope: Scope, *, security: RequestSecurityContext
    ) -> tuple[bytes, str]:
        ...


class VideoMediaService(Protocol):
    """Video admission is independent of optional archive storage."""

    @property
    def archive(self) -> VideoResourceService | None:
        """Borrow the runtime-owned archive, if configured."""
        ...

    def prepare_ingest(
        self, uri: str, scope: Scope, *, security: RequestSecurityContext, project: str,
    ) -> str:
        ...


class MediaResourceService(Protocol):
    @property
    def image(self) -> ImageResourceService:
        ...

    @property
    def audio(self) -> AudioResourceService:
        ...

    @property
    def video(self) -> VideoMediaService:
        ...

    def capabilities(self) -> MediaCapabilities:
        ...
