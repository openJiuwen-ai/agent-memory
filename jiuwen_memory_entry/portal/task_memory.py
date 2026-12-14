"""Browser-only task memory queries over authorized MemoryAPI projections."""

import re
from collections import Counter
from dataclasses import asdict
from hashlib import sha256
from json import dumps
from time import monotonic

from jiuwen_memory.api import (
    PERSONAL_OPERATOR_VIEW,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    Role,
    Scope,
    TaskMemoryBudgetError,
    UnsupportedCapabilityError,
    ValidationError,
)

TASK_MEMORY_VERBS = frozenset({
    "task_memory_catalog", "task_memory_records", "task_memory_record",
})
_ID = re.compile(r"[0-9a-f]{64}")
_RECORD_KEY = re.compile(r"continuity:memory:[0-9a-f]{64}")
_CURSOR = re.compile(r"([0-9a-f]{64}):([0-9]{1,6})")
_FIELDS = {
    "task_memory_catalog": {
        "state", "query", "search_records", "task_cursor", "record_cursor", "limit",
    },
    "task_memory_records": {
        "task_id", "space", "source_key", "query", "order", "cursor", "limit",
        "focus_record_key",
    },
    "task_memory_record": {"task_id", "space", "record_key"},
}
_MAX_SEARCH_RECORDS = 3000
_MAX_SEARCH_BYTES = 8 * 1024 * 1024
_SEARCH_SECONDS = 12
_SPACE_SCAN_LIMIT = 1000
_INSTALL_ID = re.compile(r"([a-z][a-z-]*)-[0-9a-f]{16}")
_PLATFORMS = {
    "codex": "Codex", "workswarm": "WorkSwarm", "dsh": "DSH",
    "deepseekharness": "DSH", "hermes": "Hermes", "workbuddy": "WorkBuddy",
    "jiuwenswarm": "JiuwenSwarm", "claudecode": "Claude Code",
}


def read_task_memory(api, verb, payload, security, binding):
    if not isinstance(payload, dict) or payload.keys() - _FIELDS[verb]:
        raise ValidationError("invalid task memory request fields")
    try:
        scopes = (
            _task_scopes(api, security, binding)
            if verb == "task_memory_catalog"
            else _task_request_scopes(api, security, binding, payload)
        )
    except TaskMemoryBudgetError:
        if verb == "task_memory_catalog":
            return {"available": False, "reason": "space_budget_exceeded"}
        raise
    if not scopes:
        if verb == "task_memory_catalog":
            return {"available": False, "reason": "space_unbound"}
        raise NotFoundError("task memory")
    try:
        if verb == "task_memory_catalog":
            return _catalog(api, scopes, payload, security)
        return _task(api, scopes, verb, payload, security)
    except UnsupportedCapabilityError:
        if verb == "task_memory_catalog":
            return {"available": False, "reason": "task_memory_unsupported"}
        raise NotFoundError("task memory") from None


def _task_scopes(api, security, binding):
    actor = security.auth.actor
    if binding is not None:
        if not binding.space:
            return []
        if binding.org != actor.org or actor.space not in ("", binding.space):
            raise PermissionDeniedError("task memory is outside the current space")
        return [Scope(org=binding.org, space=binding.space)]
    if (
        security.attributes.get(PERSONAL_OPERATOR_VIEW) != "true"
        or security.auth.role is not Role.ROOT
    ):
        return []
    spaces = api.list_spaces(
        actor.org, security=security, limit=_SPACE_SCAN_LIMIT + 1,
    )
    if len(spaces) > _SPACE_SCAN_LIMIT:
        raise TaskMemoryBudgetError("Task memory space scan exceeds the read budget")
    return [Scope(org=actor.org, space=info.space) for info in spaces]


def _task_request_scopes(api, security, binding, payload):
    actor = security.auth.actor
    operator_view = (
        security.attributes.get(PERSONAL_OPERATOR_VIEW) == "true"
        and security.auth.role is Role.ROOT
    )
    if "space" in payload:
        space = _text(payload, "space")
        if not space:
            raise ValidationError("task space is required")
        if binding is not None:
            if (
                binding.org != actor.org
                or actor.space not in ("", binding.space)
                or space != binding.space
            ):
                raise PermissionDeniedError("task memory is outside the current space")
            return [Scope(org=binding.org, space=binding.space)]
        if operator_view:
            return [Scope(org=actor.org, space=space)]
        return []
    if binding is not None:
        return _task_scopes(api, security, binding)
    if operator_view:
        raise ValidationError("task space is required for the Operator task view")
    return []


def _text(payload, name, *, default="", maximum=256):
    value = payload.get(name, default)
    if not isinstance(value, str) or len(value) > maximum:
        raise ValidationError(f"invalid {name}")
    return value.strip()


def _limit(payload):
    value = payload.get("limit", 20)
    if type(value) is not int or not 1 <= value <= 50:
        raise ValidationError("limit must be between 1 and 50")
    return value


def _page(items, cursor, limit, context, *, focus=None):
    revision = sha256(dumps([context, items], sort_keys=True).encode()).hexdigest()
    first = 0
    if cursor:
        match = _CURSOR.fullmatch(cursor)
        if match is None:
            raise ValidationError("invalid task memory cursor")
        if match[1] != revision:
            raise ConflictError("task memory", message="Results changed; start from the first page")
        first = int(match[2])
        if not 0 < first < len(items) or first % limit:
            raise ValidationError("invalid task memory cursor")
    if focus:
        index = next((i for i, item in enumerate(items) if item.get("record_key") == focus), None)
        if index is not None:
            first = index // limit * limit
    last = first + limit
    return {
        "items": items[first:last],
        "count": len(items),
        "start": first,
        "next_cursor": f"{revision}:{last}" if last < len(items) else None,
        "previous_cursor": f"{revision}:{first - limit}" if first > limit else None,
    }


def _cursor(payload, name):
    return "" if payload.get(name) is None else _text(payload, name)


def _matches(content, query):
    return not query or re.search(re.escape(query), content, re.IGNORECASE) is not None


def _excerpt(text, query=""):
    match = re.search(re.escape(query), text, re.IGNORECASE) if query else None
    start = max(0, match.start() - 40) if match else 0
    end = start + 320
    return ("..." if start else "") + text[start:end].strip() + ("..." if end < len(text) else "")


def _source(connector):
    installation = _INSTALL_ID.fullmatch(connector)
    platform = installation[1] if installation else connector
    known = _PLATFORMS.get(re.sub(r"[\s_-]+", "", platform.casefold()))
    label = known or ("" if installation or _ID.fullmatch(platform) else platform[:128])
    return {"key": label, "label": label}


def _record_item(record, query=""):
    return {
        "record_key": record.key,
        "source": _source(record.connector),
        "ingested_at": record.ingested_at.isoformat() if record.ingested_at else None,
        "opening": record.content[:75],
        "excerpt": _excerpt(record.content, query),
    }


def _facets(records):
    counts = Counter(_source(record.connector)["key"] for record in records)
    return [
        {"key": key, "label": key, "count": count}
        for key, count in sorted(counts.items(), key=lambda item: (not item[0], item[0].casefold()))
    ]


def _catalog(api, scopes, payload, security):
    state = _text(payload, "state", default="all")
    if state not in {"all", "open", "closed"}:
        raise ValidationError("invalid task state")
    query = _text(payload, "query")
    search_records = payload.get("search_records", False)
    if not isinstance(search_records, bool):
        raise ValidationError("search_records must be a boolean")
    limit = _limit(payload)
    task_cursor = _cursor(payload, "task_cursor")
    record_cursor = _cursor(payload, "record_cursor")
    exact = _ID.fullmatch(query.lower()) is not None
    status_counts = None
    reason = None
    directory = []
    for scope in scopes:
        if exact:
            try:
                task = api.continuity_read_task(scope, query.lower(), security=security)
            except (NotFoundError, PermissionDeniedError):
                continue
            directory.append((scope, task))
            continue
        try:
            directory.extend(
                (scope, task)
                for task in api.continuity_list_tasks(scope, security=security)
            )
        except TaskMemoryBudgetError:
            directory.clear()
            reason = "catalog_budget_exceeded"
            break
        except (NotFoundError, PermissionDeniedError):
            continue
    if reason is None and not exact:
        counts = Counter(task.state for _, task in directory)
        status_counts = {
            "all": len(directory), "open": counts["open"], "closed": counts["closed"],
        }
    candidates = [
        (scope, task) for scope, task in directory if state in ("all", task.state)
    ]
    tasks = []
    for scope, task in candidates:
        if exact or _matches(task.title, query) or _matches(task.description, query):
            tasks.append({
                **asdict(task), "space": scope.space,
                "description": _excerpt(task.description, query),
            })
    tasks.sort(key=lambda item: (item["title"].casefold(), item["task_id"], item["space"]))
    hits = []
    has_text_query = bool(query) and not exact
    if has_text_query and search_records and reason is None:
        try:
            hits = _search_records(api, security, candidates, query)
        except TaskMemoryBudgetError:
            reason = "record_search_budget_exceeded"
    if reason == "catalog_budget_exceeded":
        task_cursor = ""
    if reason is not None:
        record_cursor = ""
    context = [
        [asdict(scope) for scope in scopes], asdict(security.auth.actor), state, query, limit,
    ]
    return {
        "available": True, "reason": reason, "status_counts": status_counts,
        "tasks": _page(tasks, task_cursor, limit, [context, "tasks"]),
        "record_hits": _page(hits, record_cursor, limit, [context, "hits", search_records]),
    }


def _search_records(api, security, candidates, query):
    hits = []
    record_count = size = 0
    deadline = monotonic() + _SEARCH_SECONDS
    for scope, summary in candidates:
        if monotonic() > deadline:
            raise TaskMemoryBudgetError("Task memory search timed out")
        try:
            snapshot = api.continuity_read_task_records(
                scope, summary.task_id, security=security,
            )
        except (NotFoundError, PermissionDeniedError):
            continue
        records = snapshot.records
        record_count += len(records)
        size += sum(len(record.content.encode()) for record in records)
        if record_count > _MAX_SEARCH_RECORDS or size > _MAX_SEARCH_BYTES:
            raise TaskMemoryBudgetError("Task memory search exceeds the read budget")
        task = snapshot.task
        if task.state != summary.state:
            raise ConflictError("task memory", message="Task state changed; refresh results")
        for record in records:
            if _matches(record.content, query):
                hits.append({
                    **_record_item(record, query),
                    "task_id": task.task_id, "task_title": task.title, "space": scope.space,
                })
    if monotonic() > deadline:
        raise TaskMemoryBudgetError("Task memory search timed out")
    hits.sort(key=lambda item: (item["task_id"], item["record_key"]))
    hits.sort(key=lambda item: item["ingested_at"] or "", reverse=True)
    return hits


def _task(api, scopes, verb, payload, security):
    task_id = _text(payload, "task_id")
    if not _ID.fullmatch(task_id):
        raise ValidationError("invalid task ID")
    if len(scopes) != 1:
        raise ValidationError("task space is required")
    scope = scopes[0]
    if verb == "task_memory_record":
        key = _text(payload, "record_key")
        if not _RECORD_KEY.fullmatch(key):
            raise ValidationError("invalid record key")
        try:
            snapshot = api.continuity_read_task_records(
                scope, task_id, security=security, record_key=key,
            )
        except (NotFoundError, PermissionDeniedError):
            raise NotFoundError("task memory record") from None
        for record in snapshot.records:
            if record.key == key:
                return {**_record_item(record), "content": record.content}
        raise NotFoundError("task memory record")
    try:
        return _records(api, scope, task_id, payload, security)
    except (NotFoundError, PermissionDeniedError):
        raise NotFoundError("task memory") from None


def _records(api, scope, task_id, payload, security):
    query = _text(payload, "query")
    order = _text(payload, "order", default="graph")
    if order not in {"graph", "timeline"}:
        raise ValidationError("invalid task memory order")
    source = _text(payload, "source_key") if "source_key" in payload else None
    cursor = _cursor(payload, "cursor")
    focus = _text(payload, "focus_record_key")
    if focus and (cursor or not _RECORD_KEY.fullmatch(focus)):
        raise ValidationError("invalid task record focus")
    limit = _limit(payload)
    snapshot = api.continuity_read_task_records(scope, task_id, security=security)
    matched = [r for r in snapshot.records if _matches(r.content, query)]
    records = [
        r for r in matched if source is None or _source(r.connector)["key"] == source
    ]
    items = [_record_item(r, query) for r in records]
    items.sort(key=lambda item: (
        item["ingested_at"] is None, item["ingested_at"], item["record_key"],
    ))
    if order == "graph":
        items.sort(key=lambda item: (not item["source"]["key"], item["source"]["key"].casefold()))
    context = [asdict(scope), asdict(security.auth.actor), task_id, order, query, source, limit]
    facets = _facets(records)
    return {
        "task": asdict(snapshot.task), "source_options": _facets(snapshot.records),
        "source_facets": facets, "source_count": len(facets), "memory_count": len(records),
        **_page(items, cursor, limit, context, focus=focus),
    }
