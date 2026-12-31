# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""记忆接口层（B 层，§9）：统一 Core API（形态无关）。

调用层（``jiuwen_memory_entry/``、``jiuwen_memory_adapter/``）只依赖本包：这里重导出
调用所需的全部类型，调用方无需 import 内核其他包。
"""

# Trusted host compatibility adapters; normal clients use MemoryAPI.video_resources.
from jiuwen_memory.api.human_view import HumanView, HumanViewRuntime
from jiuwen_memory.common.egress import EgressInventory, EgressRow
from jiuwen_memory.common.errors import (
    AgentMemoryError,
    AuthenticationError,
    BackendError,
    ConflictError,
    LLMServiceError,
    LLMTimeoutError,
    NotFoundError,
    PartialFailureError,
    PermissionDeniedError,
    PolicyError,
    RateLimitedError,
    RelocationInProgressError,
    SpaceUnavailableError,
    TaskMemoryBudgetError,
    UnsupportedCapabilityError,
    ValidationError,
    VideoAssemblyError,
    WriteIncompleteError,
    safe_error_message,
)
from jiuwen_memory.common.lock import LockTimeoutError
from jiuwen_memory.common.log import (
    get_logger,
    install_privacy_filter,
    metadata_for_log,
    redact_for_log,
    scope_for_log,
)
from jiuwen_memory.common.security import internal_context
from jiuwen_memory.common.security.authentication.authentication_impl import (
    local_token_authenticator,
)
from jiuwen_memory.common.security.capabilities import (
    CloseableSecurityCapability,
    share_security_lifecycle,
)
from jiuwen_memory.common.security.principal import covers_owner
from jiuwen_memory.common.security.protection.local_media import LocalMediaImports
from jiuwen_memory.common.security.request_context import (
    get_request_id,
    new_request_context,
    reset_request_id,
    set_request_id,
)
from jiuwen_memory.common.security.space_roles import (
    SpaceContentRole,
    SpaceGovernanceRole,
)
from jiuwen_memory.common.security.types import (
    SECRET_PARAM_KEYS,
    Action,
    Credentials,
    Grant,
    RequestSecurityContext,
    Role,
    Surface,
    reset_current,
    set_current,
    validate_actor_form,
)
from jiuwen_memory.common.trace import (
    TRACE_OVERRIDE_KEY,
    TraceLevel,
    begin_api_trace,
    begin_trace,
    end_trace,
    parse_trace_spec,
    trace_event,
)
from jiuwen_memory.common.type_def import (
    EXT_CONTENT_PACK_KEEP_COUNT,
    EXT_MAX_TOKENS,
    EXT_QUERY_CONTEXT,
    MD_TITLE_KEY,
    AuditEvent,
    Context,
    FilterClause,
    FilterExpr,
    FilterOp,
    HierarchyKind,
    HierarchyRole,
    LifecycleState,
    MemoryTier,
    MemoryUnit,
    Modality,
    Scope,
    Segment,
    normalize,
)
from jiuwen_memory.common.type_def.continuity import (
    ContinuityEvent,
    ContinuityRecovery,
    ContinuityWrite,
    Duty,
    EvidenceRelation,
    MemoryRef,
    RelationRecord,
    RelationStatus,
    RoleViewQuery,
    TaskMemoryRecord,
    TaskMemorySnapshot,
    TaskRequest,
    TaskSummary,
    ViewBudget,
)

# Private assembly dependencies of the bundled hosts.
from jiuwen_memory.config.auto_overlay import (
    _config_overlay_candidates as _config_overlay_candidates,
)
from jiuwen_memory.config.auto_overlay import (
    _prepare_shared_document_portal as _prepare_shared_document_portal,
)
from jiuwen_memory.config.auto_overlay import (
    document_llm_instances,
    open_config_overlay,
    open_document_overlay,
    open_file_overlay,
    open_instance_overlay,
)

# Private config normalization for the bundled adapter; not a public API export.
from jiuwen_memory.config.document_flag import (
    should_write_document as _should_write_document,  # noqa: F401
)
from jiuwen_memory.construction import EvolveMode
from jiuwen_memory.construction.experience import (
    is_verification_command as _is_verification_command,  # noqa: F401
)
from jiuwen_memory.construction.experience import (
    scrub_messages as _scrub_trajectory_messages,  # noqa: F401
)
from jiuwen_memory.construction.hierarchy_composer import HierarchyComposeOptions
from jiuwen_memory.construction.index_builder_impl.skill_file_output import (
    iter_skill_drafts,
    skill_draft_directory,
)
from jiuwen_memory.control import (
    AddReceipt,
    BackgroundJobStartResult,
    BatchUpdateOutcome,
    BatchUpdateResult,
    BatchWriteItem,
    BatchWriteOutcome,
    BatchWriteResult,
    Channel,
    DeleteMode,
    DeleteSelector,
    IngestSubmission,
    JobInfo,
    JobStatus,
    MemoryListResult,
    MemoryPatch,
    PrincipalPath,
    SpaceDeleteResult,
    SpaceInfo,
    SpaceMember,
    SpacePatch,
    SpacePolicy,
    SpaceSpec,
    SpaceStatus,
    SpaceUsage,
    UpdateMode,
    UpdateSelector,
)
from jiuwen_memory.control.types import EvolveTaskOptions
from jiuwen_memory.control.video_resources import (
    VIDEO_RESOURCE_PREFIX,
    VideoResourceError,
    VideoResourceService,
)
from jiuwen_memory.retrieval import (
    DisclosureLevel,
    RetrievalResult,
    RetrievedItem,
    SchemaTemporalRetrievalResult,
    TrajectoryStep,
)

from .access_security import (
    build_configured_security_runtime,
    build_dev_authenticator,
    fixed_personal_owner,
    personal_space_runtime,
    register_trusted_principal,
)
from .capability import CAPABILITY_ACTOR, CAPABILITY_HOST
from .collective import (
    COLLECTIVE_CONTEXT_HEADER,
    COLLECTIVE_MANAGEMENT_OPERATIONS,
    COLLECTIVE_MANAGER_ID,
    COLLECTIVE_MAX_SOURCE_CHARS,
    COLLECTIVE_MAX_SOURCE_SEGMENTS,
    Dimension,
    Member,
    bind_collective_context,
    collective_coordinates,
    dimensions_of,
)
from .managed_configuration import ManagedConfiguration
from .memory_api import MemoryAPI
from .memory_api_impl import (
    AUTO_SECURITY_RUNTIME,
    MaintenancePorts,
    ManagedMemoryRuntime,
    ManagedServerRuntime,
    MemoryRuntime,
    ReceiptStatus,
    ServerRuntime,
    SpaceMaintenancePort,
    assemble,
    assemble_maintenance_ports,
    assemble_managed_runtime,
    assemble_managed_server_runtime,
    assemble_runtime,
    assemble_server_runtime,
)
from .memory_api_impl.agent_view_ops import CredentialUse
from .memory_api_impl.assembly import (
    _document_index_probe as _document_index_probe,
)
from .memory_api_impl.assembly import (
    _hashing_tokenizer_identity as _hashing_tokenizer_identity,
)
from .memory_api_impl.assembly import (
    _prepare_document_dreaming as _prepare_document_dreaming,
)
from .memory_api_impl.assembly import create_video_resources, resolve_deployment_context
from .memory_api_impl.personal_memory import (
    PERSONAL_OPERATOR_VIEW,
    PERSONAL_PROJECT_SPACE,
    read_personal_record,
    read_shared_project_record,
)
from .memory_api_impl.shared_project_memory import (
    SHARED_PROJECT_SEARCH_HEADER,
    merge_ranked_results,
    shared_project_filters,
    shared_project_scope,
)
from .runtime_configuration import sdk_continuity_runtime_identity
from .search_options import SearchOptions

# Install-management surface for the local service (F17): re-exported so entry code
# only depends on ``jiuwen_memory.api``.
LocalTokenStore = local_token_authenticator.LocalTokenStore
issue_token = local_token_authenticator.issue_token
token_digest = local_token_authenticator.token_digest

__all__ = [
    "COLLECTIVE_CONTEXT_HEADER",
    "COLLECTIVE_MANAGEMENT_OPERATIONS",
    "COLLECTIVE_MANAGER_ID",
    "COLLECTIVE_MAX_SOURCE_CHARS",
    "COLLECTIVE_MAX_SOURCE_SEGMENTS",
    "Dimension",
    "Member",
    "CAPABILITY_ACTOR",
    "CAPABILITY_HOST",
    "bind_collective_context",
    "collective_coordinates",
    "dimensions_of",
    "sdk_continuity_runtime_identity",
    "LocalTokenStore",
    "issue_token",
    "token_digest",
    "Role",
    "EgressInventory",
    "EgressRow",
    "ReceiptStatus",
    "read_personal_record",
    "read_shared_project_record",
    "iter_skill_drafts",
    "skill_draft_directory",
    "SHARED_PROJECT_SEARCH_HEADER",
    "merge_ranked_results",
    "shared_project_filters",
    "shared_project_scope",
    "PERSONAL_OPERATOR_VIEW",
    "PERSONAL_PROJECT_SPACE",
    "open_config_overlay",
    "open_document_overlay",
    "open_file_overlay",
    "open_instance_overlay",
    "document_llm_instances",
    "fixed_personal_owner",
    "ManagedConfiguration",
    "ManagedMemoryRuntime",
    "ManagedServerRuntime",
    "assemble_managed_runtime",
    "assemble_managed_server_runtime",
    "HumanView",
    "HumanViewRuntime",
    "SearchOptions",
    "EvolveTaskOptions",
    "HierarchyComposeOptions",
    "HierarchyKind",
    "HierarchyRole",
    "MemoryAPI",
    "assemble",
    "MaintenancePorts",
    "assemble_maintenance_ports",
    "assemble_runtime",
    "share_security_lifecycle",
    "CloseableSecurityCapability",
    "MemoryRuntime",
    "ServerRuntime",
    "SpaceMaintenancePort",
    "assemble_server_runtime",
    "resolve_deployment_context",
    "AUTO_SECURITY_RUNTIME",
    "build_dev_authenticator",
    "register_trusted_principal",
    "covers_owner",
    "build_configured_security_runtime",
    "personal_space_runtime",
    # 数据模型（common.type_def）
    "Scope",
    "Context",
    "EXT_CONTENT_PACK_KEEP_COUNT",
    "EXT_MAX_TOKENS",
    "EXT_QUERY_CONTEXT",
    "Modality",
    "MemoryTier",
    "LifecycleState",
    "MemoryUnit",
    "MD_TITLE_KEY",
    "Segment",
    # 写入/修正/删除（control）
    "MemoryPatch",
    "MemoryListResult",
    "BackgroundJobStartResult",
    "BatchWriteItem",
    "BatchWriteOutcome",
    "AddReceipt",
    "BatchWriteResult",
    "BatchUpdateOutcome",
    "BatchUpdateResult",
    "UpdateSelector",
    "UpdateMode",
    "DeleteMode",
    "DeleteSelector",
    "PrincipalPath",
    "SpaceStatus",
    "SpacePolicy",
    "SpaceSpec",
    "SpaceInfo",
    "SpacePatch",
    "SpaceMember",
    "SpaceContentRole",
    "SpaceGovernanceRole",
    "SpaceUsage",
    "SpaceDeleteResult",
    # 检索（retrieval）
    "DisclosureLevel",
    "RetrievalResult",
    "SchemaTemporalRetrievalResult",
    "RetrievedItem",
    "TrajectoryStep",
    # 前置过滤（common.type_def）
    "FilterClause",
    "FilterExpr",
    "FilterOp",
    "normalize",
    # 演进 + 任务调度（construction / control）
    "EvolveMode",
    "Channel",
    "IngestSubmission",
    "JobInfo",
    "JobStatus",
    # 治理 / 授权 / 请求安全上下文
    "AuditEvent",
    "Grant",
    "Action",
    "CredentialUse",
    "Credentials",
    "RequestSecurityContext",
    "SECRET_PARAM_KEYS",
    "Surface",
    "new_request_context",
    "reset_request_id",
    "get_request_id",
    "set_request_id",
    "set_current",
    "reset_current",
    "validate_actor_form",
    # 横切 trace（common.trace；请求作用域与埋点，供入口层 begin/end 与填充）
    "TRACE_OVERRIDE_KEY",
    "TraceLevel",
    "begin_trace",
    "begin_api_trace",
    "end_trace",
    "parse_trace_spec",
    "trace_event",
    # Access 错误映射（公开异常，transport 不识别内核内部模块）
    "AgentMemoryError",
    "AuthenticationError",
    "BackendError",
    "LLMServiceError",
    "LLMTimeoutError",
    "ConflictError",
    "LockTimeoutError",
    "NotFoundError",
    "PartialFailureError",
    "WriteIncompleteError",
    "PermissionDeniedError",
    "PolicyError",
    "RateLimitedError",
    "RelocationInProgressError",
    "SpaceUnavailableError",
    "TaskMemoryBudgetError",
    "UnsupportedCapabilityError",
    "ValidationError",
    "VideoAssemblyError",
    "safe_error_message",
    # Access 本地视频导入预检（最终文件读取仍由内核执行）
    "LocalMediaImports",
    # 安全上下文构造（access 面需要，替代 legacy_request_context）
    "internal_context",
    # Access 日志隐私能力（adapter 不直接依赖内核 common 包）
    "get_logger",
    "install_privacy_filter",
    "metadata_for_log",
    "redact_for_log",
    "scope_for_log",
]


__all__ += [
    "ContinuityRecovery",
    "ContinuityWrite", "ContinuityEvent", "Duty", "EvidenceRelation", "MemoryRef",
    "RelationRecord", "RelationStatus", "RoleViewQuery", "TaskRequest", "ViewBudget",
    "TaskMemoryRecord", "TaskMemorySnapshot", "TaskSummary",
]

__all__ += ["VideoResourceService", "VideoResourceError", "VIDEO_RESOURCE_PREFIX",
            "create_video_resources"]


def merge_swarm_documents(source, shadow, documents, owner, target):
    """Offline document import for a dedicated Swarm upgrade workspace."""
    from jiuwen_memory.storage.swarm_migration import merge_documents

    return merge_documents(source, shadow, documents, owner, target)


__all__ += ["merge_swarm_documents"]
