# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Trusted-host contract for scope-authorized video resources.

Resource methods receive the same MemoryAPI and authenticated context as the host.
The service owns its workers and media handles; callers close returned handles.
"""

from typing import Any, Protocol

from jiuwen_memory.common.type_def import Scope

VIDEO_RESOURCE_PREFIX = "/v1/portal-videos"


class VideoResourceError(Exception):
    """A resource operation failed with a transport-compatible status and safe message."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class VideoResourceService(Protocol):
    """Optional resource port; it never replaces MemoryUnit as memory truth."""

    models: Any
    model_updates: Any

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

    def record_completion(self, resource_id, scope, units, failed=False) -> None:
        """Persist the known ingestion receipt before scheduling optional archives."""
        ...

    def complete_native(self, resource_id, scope, api, security, units=None, failed=False):
        """Reconcile native ingestion and schedule its picture archive."""
        ...
