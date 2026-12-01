# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Legacy verb dispatch for historical in-process callers.

``dispatch(srv, request) -> (status, body)`` routes a structured request to the
assembled :class:`~server.Server`'s ``MemoryAPI`` and shapes the compatibility
envelope consumed by legacy surfaces. HTTP, CLI and MCP bypass this module and
derive their JSON contract directly from ``MemoryAPI``
(``jiuwen_memory_entry/core/api_contract``). Routing remains a table (A20 "route
by table"), not an if/else ladder; domain exceptions map to status-like codes.

Scope mapping happens before this module through ``legacy_request_adapter``.
Routes consume the resulting ``DispatchRequest`` and never infer actor or Scope
from business payload fields.
"""

from __future__ import annotations

import dataclasses
import os
import sys
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from jiuwen_memory_entry.core.api_contract import pop_trace_target
from jiuwen_memory_entry.core.dispatch_request import DispatchRequest

_SRC = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
)
if _SRC not in sys.path:
    # 仓库根兜底，供 ``jiuwen_memory.*`` 解析（scripts 已设 PYTHONPATH 时为幂等）。
    sys.path.append(_SRC)

# ruff: noqa: E402
from jiuwen_memory.api import (
    EXT_MAX_TOKENS,
    Action,
    AgentMemoryError,
    AuditEvent,
    AuthenticationError,
    BackendError,
    BatchWriteItem,
    Channel,
    ConflictError,
    Context,
    DeleteMode,
    DeleteSelector,
    DisclosureLevel,
    EvolveMode,
    Grant,
    LLMServiceError,
    LLMTimeoutError,
    MemoryPatch,
    MemoryTier,
    MemoryUnit,
    Modality,
    NotFoundError,
    PartialFailureError,
    PermissionDeniedError,
    PolicyError,
    PrincipalPath,
    RelocationInProgressError,
    RequestSecurityContext,
    Scope,
    SpaceContentRole,
    SpaceGovernanceRole,
    SpaceMember,
    SpacePatch,
    SpacePolicy,
    SpaceSpec,
    SpaceStatus,
    TraceLevel,
    UnsupportedCapabilityError,
    UpdateMode,
    ValidationError,
    WriteIncompleteError,
    begin_api_trace,
    end_trace,
    trace_event,
)
from jiuwen_memory.api import normalize as normalize_filters
from jiuwen_memory_entry.core.api_contract import parse_request  # noqa: E402

Body = Mapping[str, Any]

_STATUS = {
    NotFoundError: 404,
    AuthenticationError: 401,
    PermissionDeniedError: 403,
    LLMServiceError: 502,
    LLMTimeoutError: 504,
    BackendError: 503,
    ConflictError: 409,
    RelocationInProgressError: 409,
    PartialFailureError: 409,
    WriteIncompleteError: 409,
    UnsupportedCapabilityError: 400,
    ValidationError: 400,
    PolicyError: 400,
}


def _parse_positive_int(value: Any, *, name: str, default: int) -> int:
    if value is None:
        return default
    # 显式拒绝 bool / float：``int(True) == 1``、``int(1.9) == 1`` 会把畸形输入
    # 静默截断成合法整数（``limit: true`` 变成 1、``limit: 1.9`` 变成 1），
    # 调用方拿到成功响应却执行了另一个语义。
    if isinstance(value, (bool, float)):
        raise ValidationError(f"{name} must be a positive integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValidationError(f"{name} must be a positive integer") from None
    if parsed <= 0:
        raise ValidationError(f"{name} must be a positive integer")
    return parsed


def _parse_non_negative_int(value: Any, *, name: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, (bool, float)):
        raise ValidationError(f"{name} must be a non-negative integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValidationError(f"{name} must be a non-negative integer") from None
    if parsed < 0:
        raise ValidationError(f"{name} must be a non-negative integer")
    return parsed


def _parse_string_list(value: Any, *, name: str = "memory_types") -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",")]
    elif isinstance(value, list):
        items = [str(part).strip() for part in value]
    else:
        raise ValidationError(f"{name} must be a list or comma-separated string")
    return [item for item in items if item]


def _parse_extensions(value: Any) -> dict[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValidationError("extensions must be a dict")
    if any(not isinstance(key, str) for key in value):
        raise ValidationError("extensions keys must be strings")
    return {key: str(item) for key, item in value.items()}


def _require_target(request: DispatchRequest) -> Scope:
    target = request.target
    if target is None:
        raise ValidationError("missing required field: 'target'")
    return target


def _request_security(request: DispatchRequest) -> RequestSecurityContext:
    """Return the trusted request context, validating actor consistency."""
    security = request.security
    if security.actor != request.actor:
        raise ValidationError("request security actor does not match request actor")
    return security


def _require_space(request: DispatchRequest) -> str:
    value = _require_target(request).space
    if not value:
        raise ValidationError("missing required field: 'space'")
    return value


def _require(payload: Body, key: str) -> Any:
    value = payload.get(key)
    if value in (None, ""):
        raise ValidationError(f"missing required field: {key!r}")
    return value


def _unit_view(unit: MemoryUnit) -> Body:
    return {
        "item_id": unit.id,
        "content": unit.content,
        "tags": list(unit.tags),
        "tier": unit.tier.value,
        "lifecycle": unit.lifecycle.value,
        "assets": list(unit.assets),
        "system_metadata": dict(unit.system_metadata),
        "user_metadata": dict(unit.user_metadata),
    }


def _batch_item_view(item: BatchWriteItem) -> Body:
    return {
        "content": item.content,
        "scope": {
            "tenant_id": item.scope.org if item.scope else "",
            "space": item.scope.space if item.scope else "",
            "scope": item.scope.user if item.scope else "",
            "agent": item.scope.agent if item.scope else "",
            "session": item.scope.session if item.scope else "",
        },
        "source": item.source.value if isinstance(item.source, Modality) else item.source,
        "assets": item.assets,
        "tags": item.tags,
        "system_metadata": item.system_metadata,
        "user_metadata": item.user_metadata,
        "occurred_at": item.occurred_at.isoformat() if item.occurred_at else None,
        "event_time": item.event_time.isoformat() if item.event_time else None,
        "stream_id": item.stream_id,
        "sequence": item.sequence,
        "idempotency_key": item.idempotency_key,
    }


def _parse_occurred_at(value: Any, *, name: str) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        raise ValidationError(f"{name} must be an ISO 8601 datetime")
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise ValidationError(f"{name} must be an ISO 8601 datetime") from None


def _scope_view(scope: Scope) -> Body:
    return {
        "org": scope.org,
        "space": scope.space,
        "user": scope.user,
        "agent": scope.agent,
        "session": scope.session,
    }


def _event_view(ev: AuditEvent) -> Body:
    return {
        "action": ev.action,
        "target_id": ev.target_id,
        "layer": ev.layer,
        "actor": _scope_view(ev.actor),
        "target": _scope_view(ev.target),
        "decision": ev.decision,
        "detail": dict(ev.detail),
    }


def _string_map(value: Any) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValidationError("expected object")
    return {str(k): str(v) for k, v in value.items()}


def _bool_value(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    # 未识别的取值必须报错：旧实现把 ``"maybe"`` / 任意字符串一律当 False 返回，
    # 请求 200 成功却执行了与调用方本意相反的分支，且返回体看不出差异。
    raise ValidationError("expected a boolean")


def _enum_value(enum_cls: Any, value: Any, *, name: str) -> Any:
    if isinstance(value, enum_cls):
        return value
    try:
        # 不做 ``str()`` 归一：``str(None)`` → ``"None"``、``str(3)`` → ``"3"``
        # 会把类型错误伪装成「取值不在枚举里」，也会让报错文案指向一个没人传过的值。
        return enum_cls(value)
    except (TypeError, ValueError):
        allowed = ", ".join(item.value for item in enum_cls)
        raise ValidationError(f"{name} must be one of: {allowed}") from None


def _scope_value(value: Any, *, name: str) -> Scope | None:
    """解析形如 ``{"org": ..., "user": ...}`` 的嵌套主体；``None`` 原样透传。"""
    if value is None or isinstance(value, Scope):
        return value
    if not isinstance(value, Mapping):
        raise ValidationError(f"{name} must be an object")
    allowed = {"org", "space", "user", "agent", "session"}
    unknown = set(value) - allowed
    if unknown:
        raise ValidationError(f"{name} has unknown field: {sorted(unknown)[0]}")
    return Scope(**{key: str(raw) for key, raw in value.items() if raw is not None})


def _space_policy(payload: Body) -> SpacePolicy:
    raw = payload.get("policy")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValidationError("policy must be an object")
    principal_path = str(payload.get("principal_path", raw.get("principal_path", "user_agent")))
    return SpacePolicy(
        require_space=_bool_value(raw.get("require_space"), default=False),
        principal_path=_enum_value(PrincipalPath, principal_path, name="principal_path"),
        storage_isolation_strategy=str(raw.get("storage_isolation_strategy", "metadata_filter")),
        retention=_string_map(raw.get("retention")),
        quotas=_string_map(raw.get("quotas")),
        index_profiles=_string_map(raw.get("index_profiles", raw.get("indexes"))),
        pipeline_profiles=_string_map(raw.get("pipeline_profiles", raw.get("pipelines"))),
    )


def _space_info_view(info) -> Body:
    return {
        "org": info.org,
        "space": info.space,
        "display_name": info.display_name,
        "status": info.status.value,
        "principal_path": info.principal_path.value,
        "policy": _space_policy_view(info.policy),
        "metadata": dict(info.metadata),
        "created_at": info.created_at.isoformat() if info.created_at else None,
        "archived_at": info.archived_at.isoformat() if info.archived_at else None,
        "owners": [_scope_view(owner) for owner in info.owners],
    }


def _space_policy_view(policy) -> Body:
    return {
        "require_space": policy.require_space,
        "principal_path": policy.principal_path.value,
        "storage_isolation_strategy": policy.storage_isolation_strategy,
        "retention": dict(policy.retention),
        "quotas": dict(policy.quotas),
        "index_profiles": dict(policy.index_profiles),
        "pipeline_profiles": dict(policy.pipeline_profiles),
    }


def _space_member(request: DispatchRequest) -> SpaceMember:
    member = request.member
    if member is None:
        raise ValidationError("missing required field: 'member'")
    payload = request.payload
    # 群体记忆 F07 两轴角色才是判定的实际依据（``SpaceMember.role`` 仅为存量兼容），
    # 漏传会把成员永远建成最低档，成员时间同样决定记录是否参与判定。
    return SpaceMember(
        scope=member,
        role=str(payload.get("role", "member")) or "member",
        content_role=_enum_value(
            SpaceContentRole,
            payload.get("content_role", SpaceContentRole.CONTRIBUTOR.value),
            name="content_role",
        ),
        governance_role=_enum_value(
            SpaceGovernanceRole,
            payload.get("governance_role", SpaceGovernanceRole.NONE.value),
            name="governance_role",
        ),
        created_at=_parse_occurred_at(payload.get("created_at"), name="member created_at"),
        expires_at=_parse_occurred_at(payload.get("expires_at"), name="member expires_at"),
    )


def _member_scope(request: DispatchRequest) -> Scope:
    return _space_member(request).scope


def _member_view(member) -> Body:
    return {
        "scope": _scope_view(member.scope),
        "role": member.role,
        "content_role": member.content_role.value,
        "governance_role": member.governance_role.value,
        "created_at": member.created_at.isoformat() if member.created_at else None,
        "expires_at": member.expires_at.isoformat() if member.expires_at else None,
    }


def _usage_view(usage) -> Body:
    return {
        "org": usage.org,
        "space": usage.space,
        "memory_count": usage.memory_count,
        "message_count": usage.message_count,
        "index_count": usage.index_count,
        "storage_bytes": usage.storage_bytes,
        "audit_count": usage.audit_count,
    }


def _video_unit_view(unit: MemoryUnit) -> Body:
    """Serialize fields needed by video job responses."""
    return {
        **_unit_view(unit),
        "source": unit.source.value,
        "source_ref": unit.source_ref,
        "provenance": list(unit.provenance),
    }


def _ensure_video_chain(srv) -> None:
    """Fail-closed: reject video ingest when the multimodal chain is not assembled."""
    memory_api = srv.config.settings.get("memory_api")
    if not isinstance(memory_api, dict):
        raise UnsupportedCapabilityError(
            capability="modality",
            value=Modality.VIDEO.value,
            component="PassthroughNormalizer",
        )
    normalizer_cfg = memory_api.get("normalizer")
    default_normalizer = (
        normalizer_cfg.get("default", {}) if isinstance(normalizer_cfg, dict) else {}
    )
    default_params = (
        default_normalizer.get("params", {}) if isinstance(default_normalizer, dict) else {}
    )
    routes = default_params.get("routes") if isinstance(default_params, dict) else None
    has_video_normalizer = isinstance(routes, dict) and "video" in routes
    if not has_video_normalizer:
        target = (
            str(default_normalizer.get("target", "passthrough"))
            if isinstance(default_normalizer, dict)
            else "passthrough"
        )
        component = {
            "passthrough": "PassthroughNormalizer",
            "routing": "RoutingNormalizer",
        }.get(target, target)
        raise UnsupportedCapabilityError(
            capability="modality",
            value=Modality.VIDEO.value,
            component=component or "PassthroughNormalizer",
        )

    evolver_cfg = memory_api.get("evolver")
    has_video_evolver = isinstance(evolver_cfg, dict) and "video" in evolver_cfg
    if not has_video_evolver:
        raise ValidationError("video ingest requires a configured video evolver")


def _submit_video(srv, payload: Body, *, scope: Scope, security: RequestSecurityContext) -> Body:
    """Submit a video write through the Control-managed ingest queue."""
    uri = str(_require(payload, "uri")).strip()
    if not uri:
        raise ValidationError("missing required field: 'uri'")
    _ensure_video_chain(srv)
    payload_id = str(payload.get("payload_id") or uuid.uuid4())
    raw_system_metadata = payload.get("system_metadata")
    raw_user_metadata = payload.get("user_metadata")
    if raw_system_metadata is not None and not isinstance(raw_system_metadata, dict):
        raise ValidationError("system_metadata must be an object")
    if raw_user_metadata is not None and not isinstance(raw_user_metadata, dict):
        raise ValidationError("user_metadata must be an object")
    system_metadata = dict(raw_system_metadata or {})
    user_metadata = dict(raw_user_metadata or {})
    system_metadata.update({"infer": "true", "pipeline": "video", "payload_id": payload_id})
    requested_assets = payload.get("assets")
    # 非 list 的畸形 assets（字符串/对象）必须报错：旧实现静默降级为空列表，
    # 请求 200 成功但附加资产全部丢失。
    if requested_assets is not None and not isinstance(requested_assets, list):
        raise ValidationError("assets must be a list")
    extras = requested_assets or []
    assets = [uri, *(str(item) for item in extras if str(item) != uri)]

    # P1-2: 提交前完成 WRITE 鉴权 + 输入合法性校验，后台 add() 仍保留一次鉴权作防御层。
    # 无权限请求在此被拒（PermissionDeniedError → 403），不进队列，避免占满 worker。
    submission = srv.api.submit_ingest(
        uri,
        scope,
        Modality.VIDEO,
        security=security,
        payload_id=payload_id,
        source_ref=uri,
        assets=assets,
        tags=payload.get("tags"),
        system_metadata=system_metadata,
        user_metadata=user_metadata,
        # 消息发生时间统一走 ``occurred_at``，不塞进 system_metadata（下游 add 不会
        # 把 metadata 里的同名字段当作消息时间，且会污染元数据命名空间）。
        occurred_at=_parse_occurred_at(payload.get("occurred_at"), name="add occurred_at"),
        event_time=_parse_occurred_at(payload.get("event_time"), name="add event_time"),
    )
    job = submission.job
    return {
        "ok": True,
        "op": "add",
        "accepted": True,
        "job_id": job.id,
        "video_id": payload_id,
        "status": job.status,
        "reused": submission.reused,
        "feedback_message": (
            "已返回该视频现有的处理任务。" if submission.reused else "视频处理任务已提交。"
        ),
    }


def _ingest_job_status(srv, job, *, security: RequestSecurityContext) -> Body:
    """Adapt a Control ingest job to the shared job response shape."""
    scope = job.scope
    units = []
    unit_ids = [item for item in job.detail.get("unit_ids", "").split(",") if item]
    for unit_id in unit_ids:
        try:
            units.append(srv.api.get(unit_id, scope, security=security))
        except NotFoundError:
            continue
    items = [_video_unit_view(unit) for unit in units]
    body: Body = {
        "ok": True,
        "op": "job",
        "job_id": job.id,
        "video_id": job.detail.get("payload_id", ""),
        "status": job.status.value,
        "count": len(items),
        "item_ids": [item["item_id"] for item in items],
        "items": items,
    }
    for key in ("cancel_requested", "partial_write", "retry_requires_reconciliation"):
        body[key] = job.detail.get(key, "false")
    if job.status.value == "succeeded":
        body["feedback_message"] = f"视频处理完成，共生成 {len(items)} 条多模态记忆。"
    elif job.status.value == "failed":
        body["error"] = job.detail.get("error", "")
        body["feedback_message"] = "视频处理失败。"
    elif job.status.value == "cancelled":
        body["feedback_message"] = "视频处理已取消，已完成的写入不会回滚。"
    elif job.detail.get("cancel_requested") == "true":
        body["feedback_message"] = "已请求取消，正在等待当前处理步骤结束。"
    else:
        body["feedback_message"] = "视频正在处理中。"
    return body


# --- per-verb handlers ----------------------------------------------------- #


def _add(srv, request: DispatchRequest) -> Body:
    payload = request.payload
    scope = _require_target(request)
    security = _request_security(request)
    if "metadata" in payload:
        raise ValidationError("metadata has been removed; use system_metadata and user_metadata")
    modality = _enum_value(
        Modality, payload.get("source", payload.get("modality", "text")), name="source"
    )
    if modality == Modality.VIDEO:
        return _submit_video(srv, payload, scope=scope, security=security)
    # metadata 透传：infer 等调用级开关经 metadata 下推到引擎（engine.write 从
    # metadata["infer"]=="true" 判定是否同步走 evolve(EXTRACT) 抽取派生记忆）。
    # JSON 标量原样透传（不 str 化）：数值/布尔要保持原生类型才能在索引里建
    # double/boolean mapping 并原生下推；合法性由 API 写入边界统一校验。
    # 显式校验 dict：metadata 为 truthy 非 dict（字符串/列表等畸形 JSON）时兜底为空，
    # 避免下游 .items() 抛 AttributeError → HTTP 500。
    raw_system_metadata = payload.get("system_metadata")
    raw_user_metadata = payload.get("user_metadata")
    if raw_system_metadata is not None and not isinstance(raw_system_metadata, dict):
        raise ValidationError("system_metadata must be an object")
    if raw_user_metadata is not None and not isinstance(raw_user_metadata, dict):
        raise ValidationError("user_metadata must be an object")
    occurred_at = _parse_occurred_at(payload.get("occurred_at"), name="add occurred_at")
    units = srv.api.add(
        _require(payload, "content"),
        scope,
        modality,
        security=security,
        tags=payload.get("tags"),
        assets=payload.get("assets"),
        system_metadata=dict(raw_system_metadata or {}) or None,
        user_metadata=dict(raw_user_metadata or {}) or None,
        occurred_at=occurred_at,
        **({"event_time": _parse_occurred_at(payload["event_time"], name="add event_time")}
           if payload.get("event_time") is not None else {}),
    )
    # infer=True 时引擎可能合法返回空：派生记忆全部被 dedup 判为 update/noop
    # （result.created_ids 为空，见 engine.write 的 infer 分支）。
    # 此时不伪造 item_id，
    # 如实返回 deduped 语义；非空则照常取首条返回。
    if not units:
        return {
            "ok": True,
            "op": "add",
            "item_id": None,
            "item": None,
            "skipped": "all derived memories deduped (update/noop)",
        }
    unit = units[0]
    return {"ok": True, "op": "add", "item_id": unit.id, "item": _unit_view(unit)}


def _batch_add(srv, request: DispatchRequest) -> Body:
    payload = request.payload
    raw_defaults = payload.get("defaults", {})
    if not isinstance(raw_defaults, dict):
        raise ValidationError("batch_add defaults must be an object")
    if not request.batch_items:
        raise ValidationError("batch_add items must be a non-empty list")
    if not isinstance(payload.get("continue_on_error", True), bool):
        raise ValidationError("batch_add continue_on_error must be boolean")

    defaults = {key: value for key, value in payload.items() if key not in {"defaults", "items"}}
    defaults.update(raw_defaults)
    if "metadata" in defaults:
        raise ValidationError(
            "batch_add metadata has been removed; use system_metadata and user_metadata"
        )
    default_scope = _require_target(request)
    raw_system_metadata = defaults.get("system_metadata")
    raw_user_metadata = defaults.get("user_metadata")
    if raw_system_metadata is not None and not isinstance(raw_system_metadata, dict):
        raise ValidationError("batch_add defaults.system_metadata must be an object")
    if raw_user_metadata is not None and not isinstance(raw_user_metadata, dict):
        raise ValidationError("batch_add defaults.user_metadata must be an object")
    default_tags = defaults.get("tags")
    if default_tags is not None and not isinstance(default_tags, list):
        raise ValidationError("batch_add defaults.tags must be an array")
    default_source = _enum_value(
        Modality,
        defaults.get("source", defaults.get("modality", "text")),
        name="batch_add defaults.source",
    )
    default_occurred_at = _parse_occurred_at(
        defaults.get("occurred_at"), name="batch_add defaults.occurred_at"
    )
    default_event_time = _parse_occurred_at(
        defaults.get("event_time"), name="batch_add defaults.event_time"
    )

    items: list[BatchWriteItem | object] = []
    for dispatch_item in request.batch_items:
        raw_item = dispatch_item.payload
        if dispatch_item.legacy_raw_item is not None:
            items.append(dispatch_item.legacy_raw_item)
            continue
        if "metadata" in raw_item:
            raise ValidationError(
                "batch item metadata has been removed; use system_metadata and user_metadata"
            )
        item_scope = dispatch_item.target or default_scope
        if "source" in raw_item or "modality" in raw_item:
            # 与 _add 对齐：显式传 source/modality 时非法值（含 null）→ 400，
            # 不再静默跳过该项。
            item_source = _enum_value(
                Modality,
                raw_item.get("source", raw_item.get("modality")),
                name="batch item source",
            )
        else:
            item_source = None  # 未声明 → api 层回落 default_source
        try:
            item_occurred_at = _parse_occurred_at(
                raw_item.get("occurred_at"), name="batch_add item occurred_at"
            )
            item_event_time = _parse_occurred_at(
                raw_item.get("event_time"), name="batch_add item event_time"
            )
        except ValidationError:
            items.append(raw_item)
            continue
        items.append(
            BatchWriteItem(
                content=raw_item.get("content"),
                scope=item_scope,
                source=item_source,
                assets=raw_item.get("assets"),
                tags=raw_item.get("tags"),
                system_metadata=raw_item.get("system_metadata"),
                user_metadata=raw_item.get("user_metadata"),
                occurred_at=item_occurred_at,
                event_time=item_event_time,
                stream_id=raw_item.get("stream_id", ""),
                sequence=raw_item.get("sequence"),
                idempotency_key=raw_item.get("idempotency_key", ""),
            )
        )

    result = srv.api.batch_add(
        items,
        default_scope,
        default_source,
        security=_request_security(request),
        tags=default_tags,
        system_metadata=raw_system_metadata,
        user_metadata=raw_user_metadata,
        occurred_at=default_occurred_at,
        event_time=default_event_time,
        stream_id=defaults.get("stream_id", ""),
        continue_on_error=payload.get("continue_on_error", True),
    )
    outcomes = []
    for dispatch_item, outcome in zip(request.batch_items, result.outcomes):
        input_item = (
            dispatch_item.legacy_raw_item
            if dispatch_item.legacy_raw_item is not None
            else dict(dispatch_item.payload)
        )
        outcomes.append(
            {
                "index": outcome.index,
                "input": input_item,
                "item": _batch_item_view(outcome.item),
                "items": [_unit_view(unit) for unit in outcome.units],
                "ok": not outcome.error,
                "error": outcome.error,
                "error_type": outcome.error_type,
            }
        )
    return {
        "ok": all(outcome["ok"] for outcome in outcomes),
        "op": "batch_add",
        "outcomes": outcomes,
    }


def _tree_parameters(verb: str, required: dict, supplied: dict) -> dict:
    """仅解码显式树参数；沿用统一类型契约，省略字段继续使用 API 默认值。"""
    if not supplied:
        return {}
    decoded = parse_request(verb, {**required, **supplied})
    return {name: decoded[name] for name in supplied}


def _search(srv, request: DispatchRequest) -> Body:
    payload = request.payload
    scope = _require_target(request)
    # extensions：把调用方在请求里给的自定义配置透传给（可能自定义的）
    # 检索模块。显式校验 dict：extensions 为 truthy 非 dict（字符串/列表等
    # 畸形 JSON）时兜底为空，
    # 避免 .items() 抛 AttributeError → HTTP 500（同 _add 的 metadata 处理）。
    raw_ext = payload.get("extensions")
    if not isinstance(raw_ext, dict):
        raw_ext = {}
    extensions = dict(raw_ext)
    # 自适应披露预算经约定 key 并入 extensions（由 API 边界解析为 typed
    # 预算）。
    max_tokens = payload.get("max_tokens")
    if max_tokens is not None:
        extensions[EXT_MAX_TOKENS] = str(max_tokens)
    trace = _bool_value(payload.get("trace"))
    disclosure = _enum_value(DisclosureLevel, payload.get("disclosure", "l0"), name="disclosure")
    # as_of 与 _get 同源：缺省时点查询必须落到历史版本，否则调用方拿到的是
    # “当前状态”而字段本身并未被报错（静默忽略）。
    as_of = _parse_occurred_at(payload.get("as_of"), name="search as_of")
    tree_values = {
        "hierarchy_kind": payload.get("hierarchy_kind"),
        "hierarchy_role": payload.get("hierarchy_role"),
        "span_start": payload.get("span_start"), "span_end": payload.get("span_end"),
        "expand_depth": payload.get("expand_depth"), "rollup": payload.get("rollup"),
    }
    tree_options = _tree_parameters(
        "search", {"query": _require(payload, "query"), "context": {"scope": _scope_view(scope)}},
        {key: value for key, value in tree_values.items() if key in payload},
    )
    res = srv.api.search(
        _require(payload, "query"),
        Context(scope, extensions=extensions),
        security=_request_security(request),
        filters=payload.get("filters"),  # dict DSL / 旧 list：由 API 边界 normalize，非法则 400
        as_of=as_of,
        top_k=_parse_positive_int(payload.get("k"), name="k", default=10),
        disclosure=disclosure,
        with_trajectory=trace,
        **tree_options,
    )
    hits = [
        {
            "score": item.score,
            "item_id": item.unit_id,
            "content": item.content,
            "system_metadata": dict(item.system_metadata),
            "user_metadata": dict(item.user_metadata),
        }
        for item in res.items
    ]
    body = {"ok": True, "op": "search", "hits": hits, "count": len(hits)}
    if trace:
        trajectory = []
        for step in res.trajectory:
            trajectory.append(
                {
                    "stage": step.stage,
                    "channel": step.channel.value if step.channel is not None else None,
                    "candidate_count": step.candidate_count,
                    "cost_ms": round(step.cost_ms, 3),
                    "detail": step.detail,
                }
            )
        body["trajectory"] = trajectory
    return body


def _list(srv, request: DispatchRequest) -> Body:
    payload = request.payload
    scope = _require_target(request)
    offset = _parse_non_negative_int(payload.get("offset"), name="offset", default=0)
    limit = _parse_positive_int(payload.get("limit"), name="limit", default=100)
    memory_types = _parse_string_list(
        payload.get("memory_types", payload.get("mem_types", payload.get("memory_type")))
    )
    if "filters" in payload and "filter" in payload:
        raise ValidationError("filters and filter cannot both be provided")
    filters = payload.get("filters", payload.get("filter"))
    result = srv.api.list(
        scope,
        security=_request_security(request),
        offset=offset,
        limit=limit,
        memory_types=memory_types,
        extensions=_parse_extensions(payload.get("extensions")),
        filters=filters,
    )
    return {
        "ok": True,
        "op": "list",
        "items": [_unit_view(unit) for unit in result.items],
        "count": result.count,
        "offset": offset,
        "limit": limit,
    }


def _get(srv, request: DispatchRequest) -> Body:
    payload = request.payload
    scope = _require_target(request)
    as_of = _parse_occurred_at(payload.get("as_of"), name="get as_of")
    unit = srv.api.get(
        _require(payload, "item_id"), scope, security=_request_security(request), as_of=as_of
    )
    return {"ok": True, "op": "get", "item": _unit_view(unit)}


def _update(srv, request: DispatchRequest) -> Body:
    payload = request.payload
    scope = _require_target(request)
    if "metadata" in payload:
        raise ValidationError("metadata has been removed; use system_metadata and user_metadata")
    patch = MemoryPatch(
        content=payload.get("content"),
        tags=payload.get("tags"),
        system_metadata=payload.get("system_metadata"),
        user_metadata=payload.get("user_metadata"),
        t_valid=_parse_occurred_at(payload.get("t_valid"), name="update t_valid"),
        t_invalid=_parse_occurred_at(payload.get("t_invalid"), name="update t_invalid"),
        # tier 是 MemoryPatch 的一等字段，漏传会让“改分类”的请求 200 成功却
        # 没有任何效果（重分类直接影响后续召回过滤）。
        tier=_enum_value(MemoryTier, payload["tier"], name="tier")
        if payload.get("tier") is not None
        else None,
        mode=_enum_value(UpdateMode, payload["mode"], name="mode")
        if payload.get("mode") is not None
        else UpdateMode.SUPERSEDE,
    )
    unit = srv.api.update(
        _require(payload, "item_id"), scope, patch, security=_request_security(request)
    )
    return {"ok": True, "op": "update", "item": _unit_view(unit)}


def _delete(srv, request: DispatchRequest) -> Body:
    payload = request.payload
    scope = _require_target(request)
    # mode 是 DeleteSelector 的一等参数（forget/archive/downweight/purge），
    # 只认硬删布尔会把可恢复的 archive/downweight 静默降级成不可恢复的 forget。
    if payload.get("mode") is not None:
        mode = _enum_value(DeleteMode, payload["mode"], name="mode")
    else:
        mode = DeleteMode.PURGE if _bool_value(payload.get("hard")) else DeleteMode.FORGET
    # 选择器是一等结构：只支持按 id 单条删除会把 tags/before/filters 三种条件
    # 静默吃掉（调用方以为按标签批量删了，实际什么都没删或删错）。
    unit_id = payload.get("item_id")
    tags = _parse_string_list(payload.get("tags"), name="delete tags")
    before = _parse_occurred_at(payload.get("before"), name="delete before")
    filters = normalize_filters(payload.get("filters"))
    # 四类条件各自独立判定后聚合：写成单个复合条件既难读，也会触发
    # 「条件语句包含过多条件」的编码规范告警。
    provided_criteria = (
        unit_id is not None,
        bool(tags),
        before is not None,
        filters is not None,
    )
    if not any(provided_criteria):
        raise ValidationError(
            "delete requires at least one of: item_id, tags, before, filters"
        )
    selector = DeleteSelector(
        unit_ids=[] if unit_id is None else [str(unit_id)],
        scope=scope,
        tags=tags or [],
        before=before,
        filters=filters,
        mode=mode,
    )
    deleted = srv.api.delete(selector, security=_request_security(request))
    return {"ok": True, "op": "delete", "item_id": unit_id, "deleted": deleted}


# --- 管理面 / 治理 / 演进 verbs ------------------------------------------- #


def _parse_dreaming(value: Any) -> bool | None:
    """dreaming 三态开关（dreaming F13 D2）：JSON true/false，缺省 None（立即执行）。"""
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ValidationError("dreaming must be a boolean")
    return value


def _parse_candidate(value: Any) -> dict | None:
    """候选源 dict DSL；kind 合法性由控制层 candidate_from_dict 统一校验。"""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValidationError("candidate must be an object")
    return value


def _evolve(srv, request: DispatchRequest) -> Body:
    """触发内容演进（含 experience_consolidate 经验整理）→ Evolver + Scheduler。

    dreaming 三态（与 MemoryAPI.evolve 契约一致，HTTP/CLI 经 api_contract 已同构）：
    缺省 = 立即跑一次；true = 注册定时（interval 秒，每 tick 复验授权）；
    false = 幂等注销。interval>0 的注册态语义校验由 API 层鉴权前 fail fast。
    """
    payload = request.payload
    scope = _require_target(request)
    mode = _enum_value(EvolveMode, payload.get("mode", "extract"), name="mode")
    dreaming = _parse_dreaming(payload.get("dreaming"))
    interval = _parse_non_negative_int(payload.get("interval"), name="interval", default=0)
    candidate = _parse_candidate(payload.get("candidate"))
    tree_values = {
        "hierarchy_options": payload.get("hierarchy_options"),
        "reuse_existing": payload.get("reuse_existing"),
    }
    tree_options = _tree_parameters(
        "evolve", {"scope": _scope_view(scope), "mode": mode.value},
        {key: value for key, value in tree_values.items() if key in payload},
    )
    job_id = srv.api.evolve(
        scope,
        mode,
        # channel 是 API 契约的一部分，漏传会让调用方指定的演进通道静默
        # 退化成 BACKGROUND。
        channel=_enum_value(Channel, payload["channel"], name="channel")
        if payload.get("channel") is not None
        else Channel.BACKGROUND,
        candidate=candidate,
        dreaming=dreaming,
        interval=interval,
        security=_request_security(request),
        **tree_options,
    )
    return {"ok": True, "op": "evolve", "mode": mode.value, "job_id": job_id}


def _job(srv, request: DispatchRequest) -> Body:
    """查询视频 Ingest 任务或原生 Scheduler 任务状态。"""
    payload = request.payload
    job_id = str(_require(payload, "job_id"))
    security = _request_security(request)
    info = srv.api.job_status(
        job_id,
        security=security,
        scope=_require_target(request),
    )
    if info.mode == "ingest":
        return _ingest_job_status(srv, info, security=security)
    return {
        "ok": True,
        "op": "job",
        "job_id": info.id,
        "status": info.status.value,
        "mode": info.mode,
    }


def _inspect(srv, request: DispatchRequest) -> Body:
    """治理检视：按 id 读完整单元（含失效版本）→ Governor。"""
    payload = request.payload
    scope = _require_target(request)
    ids = payload.get("item_ids") or [_require(payload, "item_id")]
    units = srv.api.inspect(ids, scope, security=_request_security(request))
    return {"ok": True, "op": "inspect", "items": [_unit_view(u) for u in units]}


def _trace(srv, request: DispatchRequest) -> Body:
    """血缘回溯：沿 supersedes 版本链 → Governor。"""
    payload = request.payload
    scope = _require_target(request)
    chain = srv.api.trace(_require(payload, "item_id"), scope, security=_request_security(request))
    return {"ok": True, "op": "trace", "items": [_unit_view(u) for u in chain]}


def _audit(srv, request: DispatchRequest) -> Body:
    """审计查询（Governor + AuditLogger）。"""
    payload = request.payload
    raw_filters = payload.get("filters")
    if raw_filters is not None:
        if not isinstance(raw_filters, dict):
            raise ValidationError("filters must be an object")
        filters = dict(raw_filters)
    else:
        filters = {}
        for key in (
            "action",
            "layer",
            "decision",
            "target_id",
            "actor_org",
            "actor_space",
            "actor_user",
            "actor_agent",
            "actor_session",
            "target_org",
            "target_space",
            "target_user",
            "target_agent",
            "target_session",
            "occurred_after",
            "occurred_before",
        ):
            if payload.get(key):
                filters[key] = payload[key]
    events = srv.api.audit(
        filters,
        security=_request_security(request),
        limit=_parse_positive_int(payload.get("limit"), name="limit", default=100),
    )
    return {
        "ok": True,
        "op": "audit",
        "events": [_event_view(e) for e in events],
        "count": len(events),
    }


def _admin(srv, request: DispatchRequest) -> Body:
    """运行时策略读写：给 value 即 set、给 key 即 get、否则列全部。"""
    payload = request.payload
    security = _request_security(request)
    key, value = payload.get("key"), payload.get("value")
    if key and value is not None:
        srv.api.admin_set(key, str(value), security=security)
        return {
            "ok": True,
            "op": "admin",
            "key": key,
            "value": srv.api.admin_get(key, security=security),
        }
    if key:
        return {
            "ok": True,
            "op": "admin",
            "key": key,
            "value": srv.api.admin_get(key, security=security),
        }
    return {"ok": True, "op": "admin", "policies": srv.api.admin_all(security=security)}


def _parse_actions(value: Any) -> frozenset[Action]:
    """解析 ``actions``：**缺省**沿用历史兼容的只读授权。

    缺省（键缺失/``None``）与显式空值必须分开：``[]`` / ``""`` / ``[" "]`` 若回落
    成 READ，一次「动作没写清」的调用会静默变成只读授权。显式空值直接报错，
    不替调用方猜意图；撤销仍只按 grant_id 定位，不按此动作集合匹配记录。
    """
    if value is None:
        return frozenset({Action.READ})
    raw = _parse_string_list(value, name="actions")
    if not raw:
        raise ValidationError("actions must not be empty")
    return frozenset(_enum_value(Action, item, name="actions") for item in raw)


def _grant(srv, request: DispatchRequest) -> Body:
    """跨 scope 授权并返回服务端生成的 grant_id。"""
    payload = request.payload
    scope = _require_target(request)
    grantee = request.grantee
    if grantee is None:
        raise ValidationError("missing required field: 'grantee'")
    # actions / expires_at 是公共 ``Grant``（S02 §Grant）的一等字段：写死
    # ``[Action.READ]`` 会把「授写权限」「授有限期」静默落成「授永久只读」。
    grant = Grant(
        grantor=scope,
        grantee=grantee,
        actions=_parse_actions(payload.get("actions")),
        expires_at=_parse_occurred_at(payload.get("expires_at"), name="grant expires_at"),
    )
    created = srv.api.grant(grant, security=_request_security(request))
    return {
        "ok": True,
        "op": "grant",
        "grantor": {"space": scope.space, "user": scope.user},
        "grantee": {"space": grantee.space, "user": grantee.user},
        "grant_id": created.grant_id,
    }


def _revoke(srv, request: DispatchRequest) -> Body:
    """Cross-scope revoke by the server-issued grant_id."""
    payload = request.payload
    scope = _require_target(request)
    grantee = request.grantee
    if grantee is None:
        raise ValidationError("missing required field: 'grantee'")
    # 按服务端 grant_id 撤销，目标以存储中的真实 grantor 为准。
    grant_id = str(_require(payload, "grant_id"))
    grant = Grant(
        grant_id=grant_id,
        grantor=scope,
        grantee=grantee,
        actions=_parse_actions(payload.get("actions")),
        expires_at=_parse_occurred_at(payload.get("expires_at"), name="grant expires_at"),
    )
    srv.api.revoke(grant, security=_request_security(request))
    return {
        "ok": True,
        "op": "revoke",
        "grantor": {"space": scope.space, "user": scope.user},
        "grantee": {"space": grantee.space, "user": grantee.user},
        "grant_id": grant_id,
    }


def _create_space(srv, request: DispatchRequest) -> Body:
    payload = request.payload
    org = _require_target(request).org
    space = _require_space(request)
    policy = _space_policy(payload)
    info = srv.api.create_space(
        SpaceSpec(
            org=org,
            space=space,
            display_name=str(payload.get("display_name", "")),
            principal_path=policy.principal_path,
            policy=policy,
            metadata=_string_map(payload.get("metadata")),
            # owner 是调用方填写的一等字段（``None`` = 由 API 层按调用方身份推导）；
            # 漏传会让「替某主体登记主空间」静默失效。
            owner=_scope_value(payload.get("owner"), name="owner") if "owner" in payload else None,
        ),
        security=_request_security(request),
    )
    return {"ok": True, "op": "create_space", "space": _space_info_view(info)}


def _get_space(srv, request: DispatchRequest) -> Body:
    org = _require_target(request).org
    info = srv.api.get_space(org, _require_space(request), security=_request_security(request))
    return {"ok": True, "op": "get_space", "space": _space_info_view(info)}


def _list_spaces(srv, request: DispatchRequest) -> Body:
    payload = request.payload
    org = _require_target(request).org
    raw_status = payload.get("status")
    # ``is not None`` 而非真值判断：空串是非法枚举，必须报错而不是被静默忽略。
    status = _enum_value(SpaceStatus, raw_status, name="status") if raw_status is not None else None
    spaces = srv.api.list_spaces(
        org,
        security=_request_security(request),
        status=status,
        limit=_parse_positive_int(payload.get("limit"), name="limit", default=100),
        cursor=payload.get("cursor"),
    )
    return {
        "ok": True,
        "op": "list_spaces",
        "spaces": [_space_info_view(info) for info in spaces],
        "count": len(spaces),
    }


def _update_space(srv, request: DispatchRequest) -> Body:
    payload = request.payload
    org = _require_target(request).org
    patch = SpacePatch(
        display_name=payload.get("display_name"),
        # 真值判断会把 ``status=""`` / ``policy={}`` / ``metadata={}`` 当成「未提供」：
        # 「清空策略」「清空元数据」这类合法请求 200 成功却毫无效果。仅 ``None`` 表示未提供。
        status=_enum_value(SpaceStatus, payload["status"], name="status")
        if payload.get("status") is not None
        else None,
        principal_path=_enum_value(PrincipalPath, payload["principal_path"], name="principal_path")
        if payload.get("principal_path") is not None
        else None,
        policy=_space_policy(payload) if payload.get("policy") is not None else None,
        metadata=_string_map(payload.get("metadata"))
        if payload.get("metadata") is not None
        else None,
    )
    info = srv.api.update_space(
        org, _require_space(request), patch, security=_request_security(request)
    )
    return {"ok": True, "op": "update_space", "space": _space_info_view(info)}


def _archive_space(srv, request: DispatchRequest) -> Body:
    org = _require_target(request).org
    info = srv.api.archive_space(org, _require_space(request), security=_request_security(request))
    return {"ok": True, "op": "archive_space", "space": _space_info_view(info)}


def _delete_space(srv, request: DispatchRequest) -> Body:
    payload = request.payload
    org = _require_target(request).org
    mode = _enum_value(DeleteMode, payload.get("mode", "purge"), name="mode")
    result = srv.api.delete_space(
        org, _require_space(request), security=_request_security(request), mode=mode
    )
    return {
        "ok": True,
        "op": "delete_space",
        "org": result.org,
        "space": result.space,
        "status": result.status.value,
        "deleted_counts": dict(result.deleted_counts),
    }


def _export_space(srv, request: DispatchRequest) -> Body:
    payload = request.payload
    org = _require_target(request).org
    export_id = srv.api.export_space(
        org,
        _require_space(request),
        security=_request_security(request),
        include_audit=_bool_value(payload.get("include_audit"), default=True),
    )
    return {"ok": True, "op": "export_space", "export_id": export_id}


def _space_usage(srv, request: DispatchRequest) -> Body:
    org = _require_target(request).org
    usage = srv.api.space_usage(org, _require_space(request), security=_request_security(request))
    return {"ok": True, "op": "space_usage", "usage": _usage_view(usage)}


def _get_space_policy(srv, request: DispatchRequest) -> Body:
    org = _require_target(request).org
    policy = srv.api.get_space_policy(
        org, _require_space(request), security=_request_security(request)
    )
    return {"ok": True, "op": "get_space_policy", "policy": _space_policy_view(policy)}


def _set_space_policy(srv, request: DispatchRequest) -> Body:
    payload = request.payload
    org = _require_target(request).org
    policy = srv.api.set_space_policy(
        org,
        _require_space(request),
        _space_policy(payload),
        security=_request_security(request),
    )
    return {"ok": True, "op": "set_space_policy", "policy": _space_policy_view(policy)}


def _list_space_members(srv, request: DispatchRequest) -> Body:
    org = _require_target(request).org
    members = srv.api.list_space_members(
        org, _require_space(request), security=_request_security(request)
    )
    return {
        "ok": True,
        "op": "list_space_members",
        "members": [_member_view(member) for member in members],
        "count": len(members),
    }


def _add_space_member(srv, request: DispatchRequest) -> Body:
    org = _require_target(request).org
    srv.api.add_space_member(
        org,
        _require_space(request),
        _space_member(request),
        security=_request_security(request),
    )
    return {"ok": True, "op": "add_space_member"}


def _remove_space_member(srv, request: DispatchRequest) -> Body:
    org = _require_target(request).org
    srv.api.remove_space_member(
        org,
        _require_space(request),
        _member_scope(request),
        security=_request_security(request),
    )
    return {"ok": True, "op": "remove_space_member"}


_ROUTES: dict[str, Callable[[Any, DispatchRequest], Body]] = {
    "add": _add,
    "batch_add": _batch_add,
    "search": _search,
    "list": _list,
    "get": _get,
    "update": _update,
    "delete": _delete,
    "evolve": _evolve,
    "job": _job,
    "inspect": _inspect,
    "trace": _trace,
    "audit": _audit,
    "admin": _admin,
    "grant": _grant,
    "revoke": _revoke,
    "create_space": _create_space,
    "get_space": _get_space,
    "list_spaces": _list_spaces,
    "update_space": _update_space,
    "archive_space": _archive_space,
    "delete_space": _delete_space,
    "export_space": _export_space,
    "space_usage": _space_usage,
    "get_space_policy": _get_space_policy,
    "set_space_policy": _set_space_policy,
    "list_space_members": _list_space_members,
    "add_space_member": _add_space_member,
    "remove_space_member": _remove_space_member,
}


def dispatch(srv, request: DispatchRequest) -> tuple[int, Body]:
    """Route one already-adapted request through the kernel."""
    handler = _ROUTES.get(request.verb)
    if handler is None:
        return 404, {"error": "UnknownVerb", "message": f"no such verb: {request.verb!r}"}
    try:
        payload, target, level = pop_trace_target(request.payload)
        token = begin_api_trace(getattr(srv, "api", None), target, level=level)
    except ValidationError as exc:
        return 400, {"error": type(exc).__name__, "message": str(exc)}
    if payload is not request.payload:
        request = dataclasses.replace(request, payload=payload)
    try:
        try:
            trace_event("Access", "request", {"method": request.verb}, level=TraceLevel.DEBUG)
            status, body = 200, handler(srv, request)
            trace_event("Access", "response", {"status": status}, level=TraceLevel.DEBUG)
        except AgentMemoryError as exc:
            status = next((code for cls, code in _STATUS.items() if isinstance(exc, cls)), 400)
            body = {"error": type(exc).__name__, "message": str(exc)}
            if isinstance(exc, PartialFailureError):
                body["completed"] = list(exc.completed)
                body["failed"] = exc.failed
                body["retry_action"] = exc.retry_action
        except Exception as exc:  # surface unexpected failures as 500
            status, body = 500, {"error": "InternalError", "message": str(exc)}
    finally:
        snapshot = end_trace(token)
    # 非 trace verb 且收集非空时把请求级 trace 填充进响应（trace 动词本身是
    # 血缘回溯接口，语义不同，不叠加）。body 原样替换键，不改各 handler 返回结构。
    if snapshot and request.verb != "trace":
        body = {**body, "trace": snapshot}
    return status, body
