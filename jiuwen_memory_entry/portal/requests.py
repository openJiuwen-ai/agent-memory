# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Limit browser credentials to the Portal's subset of the existing HTTP API."""

import hashlib
from base64 import b64encode
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from jiuwen_memory.api import (
    MD_TITLE_KEY,
    PERSONAL_OPERATOR_VIEW,
    PERSONAL_PROJECT_SPACE,
    ConflictError,
    Context,
    DisclosureLevel,
    EvolveMode,
    LifecycleState,
    NotFoundError,
    PermissionDeniedError,
    RequestSecurityContext,
    Scope,
    Surface,
    UnsupportedCapabilityError,
    UpdateMode,
    ValidationError,
    iter_skill_drafts,
    new_request_context,
    read_personal_record,
    read_shared_project_record,
    skill_draft_directory,
)
from jiuwen_memory_entry.core.api_contract import (
    CONFIG_VERBS,
    invoke_api,
    invoke_configuration,
    parse_request,
    to_jsonable,
)
from jiuwen_memory_entry.core.document_writes import bind_document_write
from jiuwen_memory_entry.core.profiles import AGENT_EXPERIENCE_TOP_K
from jiuwen_memory_entry.portal.task_memory import TASK_MEMORY_VERBS, read_task_memory

_PROFILE_SUMMARY_ALIASES = {
    "profile-summary": "profile_summary",
    "profile-summary-edit": "profile_summary_edit",
    "dreaming-activity": "dreaming_activity",
}
PROFILE_SUMMARY_VERBS = frozenset({
    *_PROFILE_SUMMARY_ALIASES, *_PROFILE_SUMMARY_ALIASES.values(), "evolve", "job_status",
})
EXPERIENCE_VERBS = {
    "experience_list", "experience_get", "experience_rate",
    "experience_consolidate", "experience_activity", "experience_skills", "experience_skill",
    "experience_skill_install",
}
AGENT_IMPORT_VERB = "agent_import"
AGENT_PROFILE_VERBS = {"agent_profile_score_overrides", "agent_profile_score_override"}
BROWSER_VERBS = CONFIG_VERBS | EXPERIENCE_VERBS | PROFILE_SUMMARY_VERBS | TASK_MEMORY_VERBS | {
    "list", "search", "add", "get", "update", "batch_update", "delete", "agent_connections",
    AGENT_IMPORT_VERB, *AGENT_PROFILE_VERBS,
}
_MAX_EXPERIENCES = 10000


def portal_experience_space(value):
    """Validate the optional scope supplied by the host at launch."""
    space = _label(value, "experience space")
    if not space:
        raise ValidationError("invalid Portal experience space")
    return space


def portal_task_space(value):
    """Validate the optional trusted task-space binding."""
    if value is None:
        return None
    space = _label(value, "task space")
    if not space:
        raise ValidationError("invalid Portal task space")
    return space


def _experience_item(unit):
    metadata = unit.system_metadata
    title = metadata.get(MD_TITLE_KEY)
    if not isinstance(title, str) or not title.strip():
        title = metadata.get("title")
    details = {"title": title.strip() if isinstance(title, str) else ""}
    for key in ("category", "condition", "capability", "action"):
        value = metadata.get(key)
        details[key] = value if isinstance(value, str) else ""
    return {
        "id": unit.id,
        "title": metadata.get(MD_TITLE_KEY) if isinstance(metadata.get(MD_TITLE_KEY), str) else "",
        "content": unit.content,
        "tier": unit.tier.value,
        "lifecycle": unit.lifecycle.value,
        "source": metadata.get("source_app", ""),
        "agent": unit.scope.agent or metadata.get("author_agent", ""),
        "project": metadata.get("project", ""),
        **details,
        "updated_at": to_jsonable(unit.temporal.t_valid or unit.temporal.t_ingest),
    }


def _is_experience(unit, scope, lifecycle):
    if unit.scope != scope or (lifecycle is not None and unit.lifecycle.value != lifecycle):
        return False
    return unit.system_metadata.get("memory_type") == "experience" and "run-summary" not in (
        unit.tags or ()
    )


def _related_skills(api, scope, entry_ids, security, *, detail=False):
    related = {entry_id: [] for entry_id in entry_ids}
    if not related:
        return related
    pending = set(related)
    offset = 0
    while True:
        page = api.list(
            scope, security=security, memory_types=["skill"], filters={"lifecycle": "active"},
            offset=offset, limit=100,
        )
        for skill in page.items:
            if skill.scope != scope or skill.system_metadata.get("memory_type") != "skill":
                continue
            for entry_id in pending.intersection(skill.provenance):
                record = {"name": skill.system_metadata.get("skill_name") or skill.id}
                if detail:
                    record["content"] = skill.content
                    record["status"] = next(
                        (s for s in ("approved", "trial", "draft") if s in skill.tags), "",
                    )
                related[entry_id].append(record)
                if not detail:
                    pending.remove(entry_id)
            if not pending:
                return related
        offset += len(page.items)
        if not page.items or offset >= page.count:
            return related


def _experience_units(api, scope, security, lifecycle):
    seen = set()
    start = 0
    total = None
    while total is None or start < total:
        page = api.list(
            scope, security=security, offset=start, limit=_MAX_EXPERIENCES - start,
            memory_types=["experience"],
            filters={"lifecycle": lifecycle} if lifecycle is not None else None,
        )
        if page.count > _MAX_EXPERIENCES:
            raise UnsupportedCapabilityError(
                "list_size", str(_MAX_EXPERIENCES), "portal experience",
            )
        if total is not None and page.count != total:
            raise ConflictError(message="experience list changed during pagination")
        total = page.count
        seen.update(unit.id for unit in page.items)
        start += len(page.items)
        if len(seen) != start or start > total:
            raise ConflictError(message="experience list changed during pagination")
        if not page.items and start < total:
            raise ConflictError(message="could not obtain a complete experience list")
        for unit in page.items:
            if _is_experience(unit, scope, lifecycle):
                yield unit


def _experience_page(payload, *filters):
    if payload.keys() - {"query", "offset", "limit", *filters}:
        raise ValidationError("unsupported experience list fields")
    offset, limit = payload.get("offset", 0), payload.get("limit", 20)
    query = payload.get("query", "")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise ValidationError("invalid experience list options")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
        raise ValidationError("invalid experience list options")
    if not isinstance(query, str) or len(query) > 500:
        raise ValidationError("invalid experience list options")
    return offset, limit, query.strip().casefold()


def _list_experiences(api, payload, scope: Scope, security):
    offset, limit, needle = _experience_page(
        payload, "category", "source", "agent", "project", "lifecycle",
    )
    category = payload.get("category", "")
    if not isinstance(category, str) or len(category) > 128:
        raise ValidationError("invalid experience list options")
    facets = {name: payload.get(name) for name in ("source", "agent", "project")}
    if any(value is not None and not isinstance(value, str) for value in facets.values()):
        raise ValidationError("invalid experience filters")
    lifecycle = payload.get("lifecycle", "active")
    if lifecycle is not None and lifecycle not in tuple(LifecycleState):
        raise ValidationError("invalid experience lifecycle")
    items = [
        _experience_item(unit) for unit in _experience_units(api, scope, security, lifecycle)
    ]
    agents = sorted({item["agent"] for item in items if item["agent"]})
    categories = sorted({item["category"] for item in items if item["category"]})
    matches = []
    for item in items:
        if category and item["category"] != category:
            continue
        if needle not in item["title"].casefold() and needle not in item["content"].casefold():
            continue
        if any(value is not None and item[name] != value for name, value in facets.items()):
            continue
        matches.append(item)
    matches.sort(key=lambda item: (item["updated_at"] or "", item["id"]), reverse=True)
    end_offset = offset + limit
    visible = matches[offset:end_offset]
    active = [item for item in visible if item["lifecycle"] == "active"]
    skills = _related_skills(api, scope, [item["id"] for item in active], security)
    for item in active:
        item["has_skills"] = bool(skills[item["id"]])
        try:
            _, counts = api.experience_counts(item["id"], scope, security=security)
        except (PermissionDeniedError, NotFoundError):
            continue
        item["counts"] = counts
    return {
        "available": True,
        "items": visible,
        "count": len(matches),
        "categories": categories,
        "sources": sorted({item["source"] for item in items if item["source"]}),
        "agents": [[agent, agent] for agent in agents],
        "projects": sorted({item["project"] for item in items if item["project"]}),
    }


def _experience_activity(activity, scope):
    """Expose aggregate results and the Local host's directory for newly saved skills."""
    run = activity.get("active") or activity.get("latest")
    if not run:
        return {"status": "idle"}
    job = run["job"]
    counts = job.detail.get("experience_counts") or {}
    result = {
        "status": job.status.value,
        "at": run["at"],
        "automatic": run["automatic"],
        **{key: counts.get(key, 0) for key in ("participating", "merged", "retired")},
    }
    if job.status.value == "succeeded" and counts.get("skills_created", 0) > 0:
        result["skills_created"] = counts["skills_created"]
        if activity.get("skill_directory"):
            result["skill_directory"] = str(skill_draft_directory(
                Path(activity["skill_directory"]), scope,
            ))
    return result


def _generated_skills(api, verb, payload, security, scope, dreaming, agents):
    activity = dreaming(security, scope) if dreaming else {}
    if not activity.get("skill_directory"):
        raise PermissionDeniedError("Generated skills are unavailable")
    api.list(scope, security=security, memory_types=["experience"], limit=1)
    directory = Path(activity["skill_directory"])
    if verb == "experience_skills":
        offset, limit, needle = _experience_page(payload, "days")
        days = payload.get("days", 0)
        if type(days) is not int or days not in (0, 7, 30):
            raise ValidationError("invalid skill creation time filter")
        since = datetime.now(UTC) - timedelta(days=days) if days else None
        items = []
        for item in iter_skill_drafts(directory, scope):
            if needle not in item["name"] and needle not in item["description"].casefold():
                continue
            if since is None or datetime.fromisoformat(item["created_at"]) >= since:
                items.append(item)
        items.sort(key=lambda item: (item["created_at"], item["name"]), reverse=True)
        return {"items": items[offset:offset + limit], "count": len(items)}

    installing = verb == "experience_skill_install"
    keys = {"name", "revision", "targets"} if installing else {"name"}
    if payload.keys() != keys or not isinstance(payload["name"], str):
        raise ValidationError("expected a skill name")
    item = next(iter_skill_drafts(directory, scope, payload["name"]), None)
    if item is None:
        raise NotFoundError("skill", payload["name"])
    revision = hashlib.sha256(item["content"].encode()).hexdigest()
    if installing:
        if agents is None:
            raise PermissionDeniedError("Local operator required")
        if payload["revision"] != revision:
            raise ConflictError(message="Skill changed since preview")
        return agents.install_skill(scope, item, payload["targets"])
    if agents is not None:
        item.update(revision=revision, install_targets=agents.skill_targets(scope, item))
    # The download always matches the inspected version and contains no sibling files.
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        archive.writestr(f"{item['name']}/SKILL.md", item["content"])
    return {**item, "zip": b64encode(buffer.getvalue()).decode("ascii")}


def _read_experience(api, verb, payload, security, experience_space, dreaming=None, agents=None):
    if not experience_space:
        raise NotFoundError("portal_experience_space")
    if not isinstance(payload, dict):
        raise ValidationError("experience request must be an object")
    scope = Scope(org=security.auth.actor.org, space=experience_space)
    if verb in {"experience_skills", "experience_skill", "experience_skill_install"}:
        return _generated_skills(api, verb, payload, security, scope, dreaming, agents)
    if verb == "experience_list":
        result = _list_experiences(api, payload, scope, security)
        if dreaming is not None:
            try:
                activity = dreaming(security, scope)
                result["dreaming"] = _experience_activity(activity, scope)
                result["can_view_skills"] = bool(activity.get("skill_directory"))
            except (PermissionDeniedError, UnsupportedCapabilityError):
                pass  # Read-only installations still have access to the experience list.
        return result
    if verb in {"experience_consolidate", "experience_activity"}:
        if payload:
            raise ValidationError("Experience consolidation takes no browser arguments")
        if dreaming is None:
            raise PermissionDeniedError("Experience consolidation is unavailable")
        activity = dreaming(security, scope, run=verb == "experience_consolidate")
        return _experience_activity(activity, scope)
    unit_id = payload.get("unit_id")
    rating = verb == "experience_rate"
    fields = {"unit_id", "choice"} if rating else {"unit_id", "lifecycle"}
    if payload.keys() - fields or not isinstance(unit_id, str) or not unit_id:
        raise ValidationError("invalid experience detail or rating fields")
    lifecycle = payload.get("lifecycle", "active")
    if lifecycle != "active":
        if lifecycle not in tuple(LifecycleState):
            raise ValidationError("invalid experience lifecycle")
        unit = api.get(unit_id, scope, security=security)
        if not _is_experience(unit, scope, lifecycle):
            raise NotFoundError("memory_unit", unit_id)
        return _experience_item(unit)
    choice = payload.get("choice", "read")
    if rating and choice not in ("helpful", "neutral", "harmful", "clear"):
        raise ValidationError("invalid personal experience feedback")
    unit, feedback = api.experience_feedback(unit_id, scope, security=security, choice=choice)
    if rating:
        return feedback
    parents = []
    for source_id in dict.fromkeys(unit.provenance):
        try:
            source = api.get(source_id, scope, security=security)
        except (NotFoundError, PermissionDeniedError):
            continue
        if source.scope == scope and source.system_metadata.get("memory_type") == "experience":
            parents.append({"id": source.id, "content": source.content})
    return {
        **_experience_item(unit), "feedback": feedback,
        "sources": api.experience_task_sources(unit_id, scope, security=security),
        "parents": parents,
        "skills": _related_skills(api, scope, [unit_id], security, detail=True)[unit_id],
    }


def _label(value, name):
    if not isinstance(value, str) or len(value) > 128 or any(ord(c) < 32 for c in value):
        raise ValidationError(f"invalid memory {name}")
    return value.strip()


def _content(value):
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("content must be a non-empty string")
    return value.strip()


def _tags(value):
    if not isinstance(value, list) or len(value) > 20:
        raise ValidationError("tags must be an array with at most 20 entries")
    if any(not isinstance(tag, str) or not tag.strip() or len(tag.strip()) > 80
           or any(ord(char) < 32 for char in tag) or "," in tag or "，" in tag
           for tag in value):
        raise ValidationError("invalid tag")
    return list(dict.fromkeys(tag.strip() for tag in value))


def _add_scope(actor, write_scope, agent):
    if not actor.org or not actor.user:
        raise PermissionDeniedError(message="personal writes require a user identity")
    scope = write_scope if write_scope is not None else actor
    if (scope.org, scope.user) != (actor.org, actor.user):
        raise PermissionDeniedError(message="write scope is outside the authenticated user")
    if write_scope is not None and agent is not None and agent != scope.agent:
        raise PermissionDeniedError(message="write agent is fixed by the host")
    return replace(scope, agent=scope.agent if agent is None else agent)


def _require_active_record(api, scope, unit_id, security):
    unit = read_personal_record(api, scope, unit_id, security=security)
    if unit.system_metadata.get("memory_type") == "experience":
        raise PermissionDeniedError(message="Portal experience is read-only")
    if unit.lifecycle is not LifecycleState.ACTIVE:
        raise ConflictError(message="memory is no longer active")


def _bind_personal_portal_context(
    security: RequestSecurityContext, write_scope
) -> RequestSecurityContext:
    """Mark an HTTP request after the Portal entry point validates its browser session."""
    if security.surface is not Surface.HTTP or not security.has_valid_origin():
        raise PermissionDeniedError(message="invalid personal Portal request context")
    attributes = {**security.attributes, "personal.portal": "true"}
    if write_scope is not None and write_scope.space:
        attributes[PERSONAL_PROJECT_SPACE] = write_scope.space
    return new_request_context(
        security.auth, surface=security.surface, peer=security.peer, request_id=security.request_id,
        attributes=attributes,
    )


def _with_personal_space(payload, write_scope):
    """Use only the verified Portal binding to select the shared personal view."""
    if write_scope is None or not write_scope.space or not isinstance(payload, dict):
        return payload
    updated = dict(payload)
    extensions = payload.get("extensions")
    if isinstance(extensions, dict) and isinstance(extensions.get("personal"), dict):
        updated["extensions"] = {
            **extensions,
            "personal": {**extensions["personal"], "space": write_scope.space},
        }
    context = payload.get("context")
    if isinstance(context, dict):
        context_extensions = context.get("extensions")
        if (
            isinstance(context_extensions, dict)
            and isinstance(context_extensions.get("personal"), dict)
        ):
            updated["context"] = {
                **context,
                "extensions": {
                    **context_extensions,
                    "personal": {
                        **context_extensions["personal"],
                        "space": write_scope.space,
                    },
                },
            }
    return updated


def invoke_agent_mcp(
    api, verb, payload, security, *, source_app: str, write_scope=None, experience_space=None,
):
    """Limit installed HTTP clients to the owner's personal memory operations."""
    if not isinstance(payload, dict):
        raise ValidationError("invalid Portal Agent request")
    if verb == "search" and payload.keys() == {"query", "memory_type"}:
        query = payload["query"]
        if not experience_space or payload["memory_type"] != "experience":
            raise ValidationError("invalid Portal Agent request")
        if not isinstance(query, str) or not query.strip():
            raise ValidationError("invalid Portal Agent request")
        scope = Scope(org=security.auth.actor.org, space=experience_space)
        return to_jsonable(api.search(
            query, Context(scope, {"memory_type": "experience"}), security=security,
            filters={"system_metadata.memory_type": "experience",
                     "system_metadata.is_credential": {"ne": "true"}},
            top_k=AGENT_EXPERIENCE_TOP_K, disclosure=DisclosureLevel.L2,
        ))
    if verb == "submit_experience":
        from jiuwen_memory_entry.local.trajectory import experience_write

        scope = _add_scope(security.auth.actor, write_scope, None)
        write = experience_write(source_app, payload)
        units = api.add(scope=scope, security=security, **write)
        return {"created": len(units)}
    if verb == "status" and payload == {}:
        return {"status": "ok"}
    if verb == "add" and payload.keys() == {"content"}:
        return invoke_browser_api(
            api, "add", {**payload, "scope": {}}, security=bind_document_write(security, "agent"),
            source_app=source_app, write_scope=write_scope,
        )
    if verb == "search" and payload.keys() == {"query"}:
        return invoke_browser_api(
            api, "search", {**payload, "context": {"extensions": {"personal": {}}}},
            security=security, write_scope=write_scope,
        )
    raise ValidationError("invalid Portal Agent request")


def _dreaming_job_view(api, job, security, write_scope) -> dict:
    """Expose only committed actions and resolve both references through Portal reads."""
    detail = job.detail
    personal = _bind_personal_portal_context(security, write_scope)
    records: dict[tuple, dict | None] = {}

    def visible(ref: dict) -> dict | None:
        scope = Scope(**ref["scope"])
        unit_id = ref["unit_id"]
        key = (scope.org, scope.space, scope.user, scope.agent, scope.session, unit_id)
        if key not in records:
            try:
                unit = read_personal_record(api, scope, unit_id, security=personal)
            except (PermissionDeniedError, NotFoundError):
                records[key] = None
            else:
                records[key] = {
                    **ref, "title": unit.system_metadata.get(MD_TITLE_KEY),
                    "excerpt": unit.content[:200], "lifecycle": unit.lifecycle.value,
                }
        return records[key]

    changes = []
    for change in detail.get("consolidation_changes", ()):
        kept, retired = visible(change["kept"]), visible(change["retired"])
        if kept or retired:
            changes.append({
                "action": change["action"], "at": change["at"],
                "effective_at": change.get("effective_at"), "kept": kept, "retired": retired,
            })
    return {
        "status": job.status.value, "finished_at": detail.get("finished_at"),
        "error_type": detail.get("error_type"),
        "changes": changes, "deferred_count": len(detail.get("deferred_ids", ())),
        "profile_available": bool(detail.get("profile_path")),
        "summary_paths": detail.get("summary_paths", []),
        "participating_count": detail.get("participating_count"),
        "profile_updated": bool(detail.get("profile_updated")),
    }


def invoke_browser_api(
    api,
    verb,
    payload,
    *,
    security,
    write_scope=None,
    experience_space=None,
    task_memory_scope=None,
    configuration=None,
    agent_connections=None, source_app="portal", experience_dreaming=None,
    agent_profile_scores=None,
):
    """Apply browser request restrictions before calling the public memory API."""
    if verb not in BROWSER_VERBS:
        raise ValidationError("unsupported browser API")
    if verb in AGENT_PROFILE_VERBS:
        if agent_profile_scores is None:
            raise ValidationError("Agent profile score settings are unavailable")
        return agent_profile_scores(verb, payload, security, write_scope)
    if verb in TASK_MEMORY_VERBS:
        return read_task_memory(
            api, verb, payload, security, task_memory_scope,
        )
    if verb == "agent_connections":
        if agent_connections is not None:
            return agent_connections.request(payload, security)
        from jiuwen_memory_entry.local.portal_agents import portal_action, public_status

        if portal_action(payload)[0] == "status":
            return public_status("unsupported")
        raise PermissionDeniedError(message="Agent management is unavailable in this instance")
    if verb in CONFIG_VERBS:
        return invoke_configuration(configuration, verb, payload, security)
    if verb in EXPERIENCE_VERBS:
        return _read_experience(
            api, verb, payload, security, experience_space, experience_dreaming, agent_connections,
        )

    if verb in PROFILE_SUMMARY_VERBS:
        verb = _PROFILE_SUMMARY_ALIASES.get(verb, verb)
        actor = security.auth.actor
        if not actor.org or not actor.user:
            raise PermissionDeniedError(message="Profile summary requires a user identity")
        scope = replace(actor, agent="", session="")
        fields = {
            "profile_summary_edit": {"body", "revision"},
            "job_status": {"job_id"},
        }.get(verb, set())
        if not isinstance(payload, dict) or payload.keys() != fields:
            raise ValidationError("invalid profile summary fields")
        if verb == "evolve":
            job_id = api.evolve(scope, EvolveMode.MEMORY_CONSOLIDATE, security=security)
            return {"job_id": job_id}
        if verb == "dreaming_activity":
            try:
                activity = api.memory_consolidation_activity(scope, security=security)
            except UnsupportedCapabilityError:
                return {"available": False}
            views = {}
            for key, run in activity.items():
                if run and "job" in run:
                    job = run["job"]
                    detail = (
                        _dreaming_job_view(api, job, security, write_scope)
                        if key == "completed"
                        else {
                            "status": job.status.value,
                            "error_type": job.detail.get("error_type"),
                        }
                    )
                    views[key] = {
                        "at": run["at"], "automatic": run["automatic"],
                        **detail,
                    }
                else:
                    views[key] = run
            return {"available": True, **views}
        if verb == "job_status":
            job_id = _label(payload["job_id"], "job id")
            if not job_id:
                raise ValidationError("job id is required")
            job = api.job_status(job_id, scope=scope, security=security)
            if job.scope != scope or job.mode != EvolveMode.MEMORY_CONSOLIDATE.value:
                raise NotFoundError(message="Profile summary job not found")
            return _dreaming_job_view(api, job, security, write_scope)
        context = Context(scope=scope)
        if verb == "profile_summary_edit":
            if not all(isinstance(payload[field], str) for field in fields):
                raise ValidationError("Profile summary body and revision must be strings")
            result = api.edit_md_file(
                context, "user_profile.md", "", payload["body"],
                revision=payload["revision"], security=security,
            )
        else:
            try:
                result = api.read_md_file(
                    context, "user_profile.md", whole_document=True, security=security,
                )
            except UnsupportedCapabilityError as exc:
                return {"available": False, "reason": str(exc)}
        return {"available": True, **result}

    if verb in {"list", "search", "get", "update", "batch_update", "delete"}:
        security = _bind_personal_portal_context(security, write_scope)
    if verb in {"list", "search"}:
        payload = _with_personal_space(payload, write_scope)

    if verb == "list":
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("extensions"), dict)
            or "personal" not in payload["extensions"]
        ):
            raise ValidationError("browser list requires personal options")
        result = invoke_api(api, verb, payload, security)
        scope = write_scope if write_scope is not None else security.auth.actor
        result["add_context"] = {"agent": scope.agent, "agent_locked": write_scope is not None}
        return result
    if verb == "search":
        arguments = parse_request(verb, payload)
        if "personal" not in arguments["context"].extensions:
            raise ValidationError("browser search requires personal options")
        return to_jsonable(api.search(**arguments, security=security))

    arguments = parse_request(verb, payload)
    if verb == "batch_update":
        selector = arguments["selector"]
        ids = selector.unit_ids
        patches = arguments["patches"]
        if set(payload) - {"selector", "patches", "continue_on_error"} or set(
            payload["selector"]
        ) != {"scope", "unit_ids"}:
            raise ValidationError("browser batch update requires up to 200 explicit targets")
        if selector.scope is None or not ids:
            raise ValidationError("browser batch update requires up to 200 explicit targets")
        if len(ids) > 200 or len(set(ids)) != len(ids):
            raise ValidationError("browser batch update requires up to 200 explicit targets")
        if any(not value for value in ids) or len(patches) not in {1, len(ids)}:
            raise ValidationError("browser batch update requires up to 200 explicit targets")
        for raw, patch in zip(payload["patches"], patches, strict=True):
            if set(raw) - {"tags", "mode"} or "tags" not in raw:
                raise ValidationError("browser batch update only accepts tags")
            if patch.mode != UpdateMode.OVERWRITE:
                raise ValidationError("browser tag updates must use overwrite")
            patch.tags = _tags(patch.tags)
        # Preflight personal ownership/lifecycle for the complete explicit target set.
        for unit_id in ids:
            _require_active_record(api, selector.scope, unit_id, security)
        return to_jsonable(api.batch_update(**arguments, security=security))
    if verb == "add":
        scope = payload["scope"]
        metadata = payload.get("system_metadata", {})
        valid_fields = payload.keys() <= {"content", "scope", "system_metadata"}
        valid_metadata = isinstance(metadata, dict) and metadata.keys() <= {"project"}
        if not valid_fields or scope.keys() - {"agent"} or not valid_metadata:
            raise ValidationError("unsupported memory fields")
        agent = _label(scope["agent"], "agent") if "agent" in scope else None
        project = _label(metadata.get("project", ""), "project")
        if project in {".", ".."} or "/" in project or "\\" in project:
            raise ValidationError("project must be a single directory name")
        target = _add_scope(security.auth.actor, write_scope, agent)
        system_metadata = {"source_app": source_app}
        if project:
            system_metadata["project"] = project
        return to_jsonable(
            api.add(
                _content(arguments["content"]),
                target,
                security=security,
                system_metadata=system_metadata,
            )
        )
    if verb == "delete":
        selector = arguments["selector"]
        single_target = (
            selector.scope is not None
            and len(selector.unit_ids) == 1
            and bool(selector.unit_ids[0])
        )
        if (
            set(payload["selector"]) != {"scope", "unit_ids", "mode"}
            or not single_target
            or selector.mode.value != "forget"
        ):
            raise ValidationError("browser delete requires one explicit forget target")
        _require_active_record(api, selector.scope, selector.unit_ids[0], security)
        return to_jsonable(api.delete(selector, security=security))

    scope, unit_id = arguments["scope"], arguments["unit_id"]
    if verb == "get":
        if "as_of" in payload:
            raise ValidationError("browser get requires an exact record")
        shared_scope = not (scope.user or scope.agent or scope.session)
        shared_binding = (
            security.attributes.get(PERSONAL_PROJECT_SPACE) == scope.space
            or security.attributes.get(PERSONAL_OPERATOR_VIEW) == "true"
        )
        if shared_scope and shared_binding:
            return to_jsonable(
                read_shared_project_record(api, scope, unit_id, security=security)
            )
        return to_jsonable(read_personal_record(api, scope, unit_id, security=security))
    patch = arguments["patch"]
    if set(payload["patch"]) != {"content"}:
        raise ValidationError("browser update accepts content only")
    patch.content = _content(patch.content)
    _require_active_record(api, scope, unit_id, security)
    return to_jsonable(api.update(unit_id, scope, patch, security=security))
