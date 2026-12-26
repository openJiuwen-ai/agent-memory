# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Trusted-host contract for scope-authorized video resources.

Resource methods receive the same MemoryAPI and authenticated context as the host.
The service owns its workers and media handles; callers close returned handles.
"""

from __future__ import annotations

from typing import Any, Protocol

from jiuwen_memory.common.factory import Factory
from jiuwen_memory.common.security.types import RequestSecurityContext
from jiuwen_memory.common.type_def import Scope

VIDEO_RESOURCE_PREFIX = "/v1/portal-videos"


class VideoResourceError(Exception):
    """A resource operation failed with a transport-compatible status and safe message."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class VideoModelPublication(Protocol):
    """Prepared model replacement held until configuration CAS commits or aborts."""

    def publish(self) -> None:
        """Publish the prepared replacement and release the publication barrier."""
        ...

    def close(self) -> None:
        """Abort unpublished clients and release the publication barrier."""
        ...


class VideoModelUpdates(Protocol):
    """Host model-update port; implementations must retain in-flight snapshots."""

    @property
    def available(self) -> bool:
        """Whether a single shared runtime can accept model updates."""
        ...

    @property
    def enabled(self) -> dict[str, bool]:
        """Current video and ASR admission flags."""
        ...

    def configure_enabled(self, values: dict) -> None:
        """Restore stored flags while binding the host."""
        ...

    def check_enabled(self) -> None:
        """Reject disabled admission without changing active model leases."""
        ...

    def prepare(self, values: dict, *, allow_deferred=False) -> VideoModelPublication | None:
        """Prepare a replacement, optionally deferring first setup until restart."""
        ...

    def prepare_enabled(self, values: dict) -> VideoModelPublication:
        """Prepare an admission change without constructing replacement clients."""
        ...

    def close(self) -> None:
        """Stop publications and release owned clients after their leases end."""
        ...


class VideoModelSettings(Protocol):
    """Authorized, credential-redacted host configuration port."""

    def read(self, security: RequestSecurityContext) -> dict:
        """Read settings without revealing model credentials."""
        ...

    def save(self, body: dict, security: RequestSecurityContext) -> dict:
        """Validate and commit a versioned configuration change."""
        ...


class VideoResourceAssembly(Protocol):
    """Two-phase resource composition, independent of a particular storage backend."""

    def prepare(self) -> bool:
        """Prepare trusted ingress settings before normalizers bind; report enablement."""
        ...

    def build(
        self, *, settings: dict | None = None, updates: VideoModelUpdates | None = None,
    ) -> VideoResourceService:
        """Build an owned service from prepared settings or an explicit host override."""
        ...


class VideoResourceProducer(Factory):
    """Select a VideoResourceAssembly through the video_resources namespace."""

    TOP_NAME = "video_resources"


class VideoResourceService(Protocol):
    """Optional resource port; it never replaces MemoryUnit as memory truth."""

    models: VideoModelSettings | None
    model_updates: VideoModelUpdates | None

    def bind_native(self, imports: Any, updates: VideoModelUpdates) -> None:
        """Bind host-admitted source staging and the shared model-update port."""
        ...

    def close(self) -> None:
        """Stop owned workers without closing the borrowed MemoryAPI."""
        ...

    def capabilities(self, api: Any) -> dict:
        """Report configured upload and parsing capabilities, without model inference."""
        ...

    def create(self, body: dict, scope: Scope, api: Any, security: Any) -> dict:
        """Authorize and reserve a server-generated resource ID."""
        ...

    def upload(self, resource_id, scope, api, security, stream, length, set_timeout) -> dict:
        """Receive a bounded upload into the resource's managed storage."""
        ...

    def list(self, scope, api, security, offset=0, limit=20, **filters) -> dict:
        """Filter authorized resources before counting and pagination."""
        ...

    def detail(self, resource_id, scope, api, security) -> dict:
        """Read an authorized resource and its currently valid linked memories."""
        ...

    def save_category(self, resource_id, body, scope, api, security) -> dict:
        """Persist an authorized manual resource category, without editing memories."""
        ...

    def submit(self, resource_id, scope, api, security) -> dict:
        """Submit the reserved video to native ingestion with reconciliation guards."""
        ...

    def retry_poster(self, resource_id, scope, api, security) -> dict:
        """Request authorized cover maintenance without repeating ingestion."""
        ...

    def retry_sprite(self, resource_id, scope, api, security) -> dict:
        """Request authorized sprite maintenance without repeating ingestion."""
        ...

    def retry_storyboard(self, resource_id, scope, api, security) -> dict:
        """Request authorized picture archive maintenance."""
        ...

    def media(self, resource_id, kind, scope, api, security, *, version=None) -> tuple:
        """Return an owned readable media handle and MIME type after authorization."""
        ...

    def forget(self, resource_id, scope, api, security) -> dict:
        """Forget linked memories and revoke resource visibility."""
        ...

    def schedule_expiry(self, scope, api, security) -> None:
        """Register a verified host context for managed-source retention."""
        ...

    def kick_native(self, scope, api, security) -> None:
        """Resume authorized pending archives without invoking parsing models."""
        ...

    def prepare_native(self, uri, scope, api, security, metadata):
        """Prepare an authorized managed source before native ingestion."""
        ...

    def record_completion(
        self, resource_id, scope, units, failed=False, *, error_code=None
    ) -> None:
        """Persist the known ingestion receipt before scheduling optional archives."""
        ...

    def complete_native(
        self, resource_id, scope, api, security, units=None, failed=False, *, error_code=None
    ):
        """Reconcile native ingestion and schedule its picture archive."""
        ...
