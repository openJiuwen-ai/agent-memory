# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Optional multimodal configuration for a trusted Swarm document SDK runtime."""

from copy import deepcopy
from dataclasses import asdict
from pathlib import Path

from jiuwen_memory.api import _document_index_probe, open_instance_overlay
from jiuwen_memory_adapter.jiuwenswarm.pipeline_profiles import (
    configure_deferred_video_pipeline,
)
from jiuwen_memory_entry.local.locks import private_directory
from jiuwen_memory_entry.portal.video_impl.document_embedding import (
    _embedding_defaults,
    bind_embedding,
    sdk_media_location,
)
from jiuwen_memory_entry.portal.video_impl.video_models import VideoModels


def prepare_sdk_video(config, instance_id, owner):
    """Keep explicit deployments intact and never grant imports from the document root."""
    if not owner.org or not owner.user or config["globals"].get("video_archive") is False:
        return None
    probe = _document_index_probe(config)
    if probe is None:
        return None
    candidate = deepcopy(config)
    roots = candidate["globals"].get("local_media_roots")
    media_roots = roots or []
    if not configure_deferred_video_pipeline(candidate, media_roots):
        return None
    directory, identity = sdk_media_location(Path(probe[0]), instance_id, owner)
    private_directory(directory)
    store = open_instance_overlay(directory / "video-models.db", instance_id=identity)
    defaults = _embedding_defaults(candidate)
    guard = bind_embedding(directory, candidate, defaults, store)
    if not roots and "video_archive" not in candidate["globals"]:
        root = directory / "videos"
        scope = asdict(owner)
        bindings = [
            {"scope": scope, "root": str(root / "files")},
            {"scope": scope, "root": str(root / "scopes"), "per_scope": True},
        ]
        media_roots.append({
            "scope": scope, "root": str(private_directory(directory / "imports")),
            "per_scope": True,
        })
        candidate["globals"]["local_media_roots"] = media_roots
        candidate["globals"]["video_archive"] = {"root": str(root), "bindings": bindings}

    def attach(library, authorize):
        if library is None:
            return
        updates = library.model_updates
        if updates is None or not updates.available:
            return
        models = VideoModels(
            store, authorize, embedding_defaults=defaults, model_updates=updates,
            embedding_guard=guard, require_pair=True,
        )
        library.models = models
        # Restore clients only after the ordinary memory service has assembled.
        try:
            saved = models.startup()
            if all(saved[name].get("model") for name in ("vision", "asr")):
                updates.prepare(saved).publish()
        except Exception:
            updates.configure_enabled({"vision": {"enabled": False}, "asr": {"enabled": False}})
            models.model_updates = None
            models.recovery = True
            raise

    return candidate, attach
