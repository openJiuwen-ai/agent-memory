"""Tool schemas derived from public DTOs, shared by JiuwenSwarm and remote MCP."""

from dataclasses import MISSING, fields, is_dataclass
from enum import Enum
from types import UnionType
from typing import get_args, get_origin, get_type_hints

from jiuwen_memory.api import (
    ContinuityRecovery,
    RelationRecord,
    TaskRequest,
)


def _schema(annotation):
    if is_dataclass(annotation):
        hints = get_type_hints(annotation)
        return {
            "type": "object",
            "properties": {f.name: _schema(hints[f.name]) for f in fields(annotation)},
            "required": [
                f.name
                for f in fields(annotation)
                if f.default is MISSING and f.default_factory is MISSING
            ],
            "additionalProperties": False,
        }
    origin = get_origin(annotation)
    if origin is list:
        return {"type": "array", "items": _schema(get_args(annotation)[0])}
    if origin is UnionType:
        return {"anyOf": [_schema(a) for a in get_args(annotation)]}
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return {"type": "string", "enum": [v.value for v in annotation]}
    return {
        "type": {str: "string", int: "integer", bool: "boolean", type(None): "null"}[annotation]
    }


def tool_schemas(
    *,
    mode: str = "role",
    include_governance: bool = False,
    include_io: bool = False,
    hooks: bool = False,
    local_default_scope: dict | None = None,
) -> list[dict]:
    """Agent-facing tool schemas for the continuity surface.

    ``continuity_relation`` only exists in role mode (D2); the source-governance tools are
    admin-only and stay out of the agent list unless ``include_governance`` is passed (D4).
    """
    local_scope_notice = ""
    if local_default_scope is not None:
        local_scope_notice = (
            f" This local installation is fixed to org={local_default_scope['org']}, "
            f"space={local_default_scope['space']}. Scope is managed automatically and is "
            "not a tool input."
        )
    specs = [
        (
            "continuity_task",
            "request",
            TaskRequest,
            (
                "Create/get/find/bind/unbind/close task mappings. "
                if local_default_scope is not None
                else "Create/get/find/bind/unbind/attach/close task mappings. "
            )
            + "Mutations require stable "
            "request_id and expected_revision. Find checks connector_id/context_id first; "
            "if no exact match, optional query searches task title/description. Omit both "
            "context fields to search for another task. Confirm semantic candidates before bind. "
            "Bindings never grant source read permissions. "
            "When the user confirms the whole task is completed or the context establishes "
            "all deliverables are finished, save a concise final result with add using the "
            "task's continuity IDs and confirm that write first. Then get the latest "
            "revision and call close with your own active binding_id, expected_revision, "
            "a stable request_id and a reason. Do not rely on a later automatic capture: "
            "closed tasks reject new events. A substep or unbinding does not complete "
            "the whole task. Local MCP cannot close tasks without an owned active binding "
            "or attach background/manage other connections. "
            + (
                "The host hook already injects background for each turn; query only when "
                "you need more detail."
                if hooks
                else "Start a task by checking its background first; after reaching a "
                "conclusion, save it with add."
            )
            + local_scope_notice,
        ),
    ]
    if mode == "role":
        specs.append((
            "continuity_relation",
            "relation",
            RelationRecord,
            "Register or review a relation between committed MemoryRefs. Unknown model output "
            "stays candidate. Confirm with evidence; revoke with a new revision. To review "
            "a contradiction supply conflict_kind, resolution and resolution_reason."
            + local_scope_notice,
        ))
    if include_io:
        specs.append(
            (
                "add",
                "content",
                str,
                "Content alone saves ordinary memory, even after creating or binding a task. "
                "For task progress, decisions or results, pass continuity with task_id, "
                "your active binding_id and a stable event_id. Use agent_memory_continuity_task "
                "to check the binding first. Never fall back to a content-only write when "
                "saving a task event. A 409 receipt keeps operation_id/refs/status so an "
                "unknown result can be recovered instead of rewritten."
                + local_scope_notice,
            )
        )
        specs.append(
            (
                "search",
                "query",
                str,
                (
                    "Search memories in this local installation; optionally pass "
                    "task_id/duty/top_k for a continuity-scoped view."
                    + local_scope_notice
                    if local_default_scope is not None
                    else "Search memories. Pass context.scope and optionally task_id/duty/top_k "
                    "for a continuity-scoped view."
                ),
            )
        )
    out = []
    for verb, arg, dto, description in specs:
        if verb in {"add", "search"}:
            out.append(_io_schema(verb, description, local=local_default_scope is not None))
            continue
        properties = {}
        required = []
        if local_default_scope is None:
            properties["scope"] = {
                "type": "object",
                "properties": {"org": {"type": "string"}, "space": {"type": "string"}},
                "required": ["org", "space"],
                "additionalProperties": False,
            }
            required.append("scope")
        properties[arg] = _schema(dto)
        if verb == "continuity_task" and local_default_scope is not None:
            properties[arg]["properties"]["operation"]["enum"] = [
                "create", "get", "find", "bind", "unbind", "close",
            ]
        required.append(arg)
        if verb == "continuity_relation":
            properties["expected_revision"] = {"type": "integer", "minimum": 0}
            required.append("expected_revision")
        out.append(
            {
                "name": f"agent_memory_{verb}",
                "description": description,
                "parameters": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                    "additionalProperties": False,
                },
            }
        )
    # continuity_recover has no required business payload: optional recovery reconciles an
    # unknown write acknowledgment; omitting it rebuilds graph projections.
    recover_properties = {}
    recover_required = []
    if local_default_scope is None:
        recover_properties["scope"] = {
            "type": "object",
            "properties": {"org": {"type": "string"}, "space": {"type": "string"}},
            "required": ["org", "space"],
            "additionalProperties": False,
        }
        recover_required.append("scope")
    recover_properties["recovery"] = {
        "anyOf": [{"type": "null"}, _schema(ContinuityRecovery)]
    }
    out.append(
        {
            "name": "agent_memory_continuity_recover",
            "description": (
                "Rebuild graph projections from authoritative relation heads, or reconcile "
                "an unknown/partial write acknowledgment via a ContinuityRecovery payload. "
                "Do not invent new IDs when a write is unknown; recover against the saved "
                "references first."
                + local_scope_notice
            ),
            "parameters": {
                "type": "object",
                "properties": recover_properties,
                "required": recover_required,
                "additionalProperties": False,
            },
        }
    )
    _scope_schema = {
        "type": "object",
        "properties": {"org": {"type": "string"}, "space": {"type": "string"}},
        "required": ["org", "space"],
        "additionalProperties": False,
    }

    def _governance(name, description, required, extra_properties=None):
        properties = {"scope": _scope_schema, **(extra_properties or {})}
        return {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": ["scope", *required],
                "additionalProperties": False,
            },
        }

    if not include_governance:
        return out
    out.append(
        _governance(
            "agent_memory_quarantine_source",
            "Isolate an anomalous source range with a reason; ordinary reads and role views "
            "stop using it immediately.",
            ["source_key", "reason"],
            {"source_key": {"type": "string"}, "reason": {"type": "string"}},
        )
    )
    out.append(
        _governance(
            "agent_memory_release_source",
            "Release a previously quarantined source range.",
            ["source_key"],
            {"source_key": {"type": "string"}},
        )
    )
    return out


def _io_schema(verb: str, description: str, *, local: bool = False) -> dict:
    scope = {
        "type": "object",
        "properties": {"org": {"type": "string"}, "space": {"type": "string"}},
        "required": ["org", "space"],
        "additionalProperties": False,
    }
    if verb == "add":
        properties = {
            "content": {"type": "string"},
            "continuity": {
                "type": "object",
                "description": (
                    "Required for task memory. Omit only for ordinary memory. "
                    "Use a different event_id for each event and reuse it for retries."
                ),
                "properties": {
                    "task_id": {"type": "string"},
                    "binding_id": {"type": "string"},
                    "event_id": {"type": "string"},
                },
                "required": ["task_id", "binding_id", "event_id"],
                "additionalProperties": False,
            },
        }
        required = ["content"]
        if local:
            for identifier in properties["continuity"]["properties"].values():
                identifier["pattern"] = r"\S"
        else:
            properties["scope"] = scope
            required.append("scope")
    else:
        properties = {
            "query": {"type": "string"},
            "task_id": {"type": "string"},
            "duty": {"anyOf": [{"type": "string"}, {"type": "array",
                                                     "items": {"type": "string"}}]},
            "top_k": {"type": "integer", "minimum": 1},
        }
        required = ["query"]
        if not local:
            properties["context"] = {
                "type": "object",
                "properties": {"scope": scope},
                "required": ["scope"],
                "additionalProperties": False,
            }
            required.append("context")
    return {
        "name": f"agent_memory_{verb}",
        "description": description,
        "parameters": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
    }
