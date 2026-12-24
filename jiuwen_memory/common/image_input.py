"""Read-only snapshot binding for images admitted by the Ingest add flow."""

from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import replace

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def import MemoryUnit
from jiuwen_memory.common.type_def.image_evidence import LEGACY_IMAGE_KEYS

image_snapshot_authorizer: ContextVar[Callable[[MemoryUnit, bool], None] | None] = ContextVar(
    "image_snapshot_authorizer", default=None
)

# Bound by the authenticated SDK upload entry; never populated from metadata.
image_upload: ContextVar[tuple[str, object, bytes] | None] = ContextVar(
    "image_upload", default=None
)


def prepare_image_snapshot(payload, media):
    trusted = payload.image_input
    if trusted is None:
        raise ValidationError("automatic images require an Ingest-authorized add input")
    if LEGACY_IMAGE_KEYS.intersection(payload.system_metadata):
        raise ValidationError("legacy image metadata requires explicit migration")
    expected, previous = media.snapshot(payload.scope, trusted.source_ref)
    requested = payload.system_metadata.get("expected_revision")
    actual = previous.system_metadata.get("media_revision") if previous else None
    if requested is not None and requested != actual:
        from jiuwen_memory.common.errors import ConflictError

        raise ConflictError("image source", trusted.source_ref, "expected_revision mismatch")
    cached = None
    reuse_active = bool(previous and previous.system_metadata.get("media_sha256") == trusted.sha256)
    if previous is not None:
        authorize = image_snapshot_authorizer.get()
        if authorize is None:
            from jiuwen_memory.common.errors import PermissionDeniedError

            raise PermissionDeniedError("image source reuse")
        authorize(previous, reuse_active)
    if reuse_active:
        cached = previous.content
    else:
        cached = media.cached_analysis(payload.scope, trusted)
    return replace(
        payload,
        image_input=replace(
            trusted, expected=expected, cached_content=cached, reuse_active=reuse_active
        ),
    )
