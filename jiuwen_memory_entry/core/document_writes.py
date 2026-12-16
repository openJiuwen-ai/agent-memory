# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bind a verified document source to one add call, outside the request body."""

from jiuwen_memory.api import PermissionDeniedError, RequestSecurityContext, new_request_context


def bind_document_write(security: RequestSecurityContext, kind: str) -> RequestSecurityContext:
    """Keep the authenticated subject and request ID. Never re-sign a modified context."""
    if not security.has_valid_origin():
        raise PermissionDeniedError(message="invalid document write context")
    return new_request_context(
        security.auth, surface=security.surface, peer=security.peer, request_id=security.request_id,
        attributes={**security.attributes, "document.direct_kind": kind},
    )
