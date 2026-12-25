# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Register local video resource composition without exposing its implementation."""

from jiuwen_memory.common.errors import ValidationError, VideoAssemblyError
from jiuwen_memory.common.security.protection.local_media import LocalMediaImports
from jiuwen_memory.config.context import ComponentConfig
from jiuwen_memory.control.video_resources import (
    VideoModelUpdates,
    VideoResourceAssembly,
    VideoResourceProducer,
    VideoResourceService,
)

from .library import VideoLibrary
from .native import prepare_archive_settings


class LocalVideoResourceAssembly:
    """Keep local directory preparation and source admission inside the local plugin."""

    def __init__(self, config: ComponentConfig):
        self.context = config.ctx
        self.settings = None
        self.roots = []

    def prepare(self) -> bool:
        """Prepare local scope bindings before normalizers consume their import roots."""
        try:
            self.settings, self.roots = prepare_archive_settings(
                self.context.globals, self.context.namespaces.get("normalizer", {}),
            )
        except Exception as exc:
            if not self.context.globals.get("video_archive"):
                raise
            raise VideoAssemblyError("video archive configuration failed") from exc
        return self.settings is not None

    def build(
        self, *, settings: dict | None = None, updates: VideoModelUpdates | None = None,
    ) -> VideoResourceService:
        """Build the service and bind the admitted native-source dependencies."""
        selected = self.settings if settings is None else settings
        if selected is None:
            raise ValidationError("local video archive settings are not prepared")
        imports = (LocalMediaImports([*self.roots, *selected["bindings"]])
                   if updates is not None else None)
        try:
            service = VideoLibrary(selected)
            try:
                if updates is not None:
                    service.bind_native(imports, updates)
            except BaseException:
                service.close()
                raise
        except Exception as exc:
            raise VideoAssemblyError("video archive initialization failed") from exc
        return service


@VideoResourceProducer.register("local")
def build_local_video_resources(config: ComponentConfig) -> VideoResourceAssembly:
    """Select the local assembly; resource creation happens after preparation."""
    return LocalVideoResourceAssembly(config)
