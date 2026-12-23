"""Project sharing and user profile recall for AutoSwarm turns."""

import re

from jiuwen_memory.api import Scope

_PROFILE_ENTRY = re.compile(
    r"^(?:请记住)?我的个人(?:职业信息|交流偏好|阅读偏好|开发环境|学习目标)\s*[:：]\s*\S"
)


def _split_statements(pattern: str, prompt: str) -> list[str]:
    parts = re.split(pattern, prompt.strip())
    return [part.strip() for part in parts if part.strip()]


def explicit_user_profile_fact(prompt: str) -> str | None:
    """Keep complete explicit profile messages; never shortcut a mixed message."""
    from jiuwen_memory_entry.local.profile import explicit_user_profile_fact as short_fact

    entries = _split_statements(r"(?:^|\s)\d+[.、．]\s*(?=请记住|我的个人)", prompt)
    if entries and all(_PROFILE_ENTRY.match(entry) for entry in entries):
        return "\n".join(re.sub(r"^请记住", "", entry) for entry in entries)
    statements = _split_statements(r"[，,；;。\n]+", prompt)
    if statements and all(short_fact(statement) for statement in statements):
        return short_fact(prompt)
    return None


def project_scope(actor: Scope, project: str) -> Scope:
    return Scope(org=actor.org, space=project)


def capture_metadata(project: str) -> dict:
    # AutoSwarm conversation capture should use the normal inference pipeline so
    # agent-memory can classify extracted memories as profile, long-term or daily.
    return {"infer": True, "source_app": "autoswarm", "project": project}


def recall_filters(project: str) -> dict:
    return {"system_metadata.project": {"in": ["", project]}}


def recall_user_profile(api, security, project: str) -> list:
    actor = security.auth.actor
    scope = Scope(org=actor.org, space=project, user=actor.user, agent=actor.agent)
    page = api.list(
        scope,
        security=security,
        limit=20,
        filters={"system_metadata.memory_class": {"eq": "user_profile"}},
    )
    return [
        {"unit_id": unit.id, "content": "\n".join(segment.content for segment in unit.segments)}
        for unit in page.items
    ]
