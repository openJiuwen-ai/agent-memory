# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Use the same project owner for Local profile registration and recall."""

from dataclasses import replace

from jiuwen_memory.api import RequestSecurityContext, Scope, Surface, new_request_context


def project_profile_context(
    security: RequestSecurityContext, project: str, *, surface: Surface = Surface.INTERNAL,
) -> RequestSecurityContext | None:
    """Scope an authenticated owner's context to a project already verified by the caller."""
    actor = security.auth.actor
    if not project or not actor.org or not actor.user:
        return None
    if actor.space not in ("", project):
        return None
    owner = Scope(org=actor.org, space=project, user=actor.user)
    return new_request_context(
        replace(security.auth, actor=owner),
        surface=surface,
        peer=security.peer,
        attributes=security.attributes,
        request_id=security.request_id,
    )
