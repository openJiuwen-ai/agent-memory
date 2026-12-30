# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Use the same project owner for Local profile registration and recall."""

import re
from dataclasses import replace

from jiuwen_memory.api import RequestSecurityContext, Scope, Surface, new_request_context

_WORK_LOCATION = re.compile(
    r"我(?:的)?工作(?:地点|所在地)\s*(?:是|在|：|:)\s*([\u3400-\u9fff]{2,12})[。.]?"
)
_AMBIGUOUS_LOCATION = re.compile(
    r"可能|也许|暂时|目前不|不在|不固定|未定|"
    r"还没|未知|待定|出差|设在|还是|或者|吗|呢|吧"
)
_EXPLICIT_PREFERENCE = re.compile(
    r"我(?:喜欢|爱吃|偏好)(?:吃|喝)?[\u3400-\u9fffA-Za-z0-9、，,和与]{1,24}[。.]?"
)


def explicit_work_location(prompt: str) -> str | None:
    """Return the fact from a standalone first-person work location declaration."""
    match = _WORK_LOCATION.fullmatch(prompt.strip())
    if match is None or _AMBIGUOUS_LOCATION.search(match[1]):
        return None
    return f"我的工作地点在{match[1]}"


def explicit_user_profile_fact(prompt: str) -> str | None:
    """Keep short, explicit first-person facts, including comma-separated statements."""
    facts = []
    for statement in re.split(r"[，,；;。\n]+", prompt.strip()):
        statement = statement.strip()
        if not statement:
            continue
        location = explicit_work_location(statement)
        if location:
            facts.append(location)
            continue
        match = _EXPLICIT_PREFERENCE.fullmatch(statement)
        if match is None:
            continue
        value = match[0].rstrip("。.")
        if re.search(
            r"可能|也许|暂时|不太|不喜欢|不确定|或者|还是",
            value,
        ):
            continue
        facts.append(value)
    unique = list(dict.fromkeys(facts))
    return "；".join(unique) or None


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
