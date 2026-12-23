# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""LocalMemoryAPI facade: PEP + typed Control application ports.

Implementation helpers live in ``local_support.py`` and ``*_ops.py`` mixins.
Optional user access-control entries remain separate from ordinary machine queries.
"""

from __future__ import annotations

import asyncio
import secrets
import threading
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from jiuwen_memory.api.memory_api import MemoryAPI
from jiuwen_memory.common.audit import AuditLogger
from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.lock import LockProvider
from jiuwen_memory.common.security.audit_integrity.base import (
    AuditIntegrityProvider,
    AuditVerificationLimits,
)
from jiuwen_memory.common.security.authentication.credential_registry import (
    CredentialStatusRegistry,
)
from jiuwen_memory.common.security.authorization.base import Authorizer
from jiuwen_memory.common.security.capabilities import (
    credential_sources,
    needs_space_facts,
    validate_authorization_capabilities,
)
from jiuwen_memory.common.security.protection.workload_guard import WorkloadGuard
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.construction.dreaming import LongTermSummaryOperator, MemoryConsolidationOperator
from jiuwen_memory.construction.evolver_impl.user_profile_summary import UserProfileSummary
from jiuwen_memory.construction.router import EMPTY_ROUTE_TABLE, Router, RouteTable
from jiuwen_memory.control import collective
from jiuwen_memory.control.application import (
    GovernanceService,
    MemoryCommandService,
    MemoryQueryService,
    SpaceLifecycleService,
)
from jiuwen_memory.control.continuity import Continuity
from jiuwen_memory.control.engine import MemoryEngine
from jiuwen_memory.control.engine_impl.dreaming_registry import DreamingRegistry
from jiuwen_memory.control.governance import Governor
from jiuwen_memory.control.ingest_job import IngestJobController
from jiuwen_memory.control.membership import MembershipResolver
from jiuwen_memory.control.permission import PermissionManager
from jiuwen_memory.control.policy import PolicyManager
from jiuwen_memory.control.scheduler import Scheduler
from jiuwen_memory.control.space import SpaceManager
from jiuwen_memory.control.types import AddReceipt

from .admin_ops import AdminOpsMixin
from .agent_view_ops import AgentViewOpsMixin, AgentViewPorts
from .capability_ops import CapabilityOpsMixin
from .collective_ops import CollectiveOpsMixin
from .continuity_ops import ContinuityOpsMixin
from .dreaming import DreamingCoordinator
from .human_view_ops import HumanViewOpsMixin
from .local_support import (
    _first_family_predicate,
    _policy_int,
    _resolve_space_owner,
)
from .md_ops import MdOpsMixin
from .pep_ops import PepOpsMixin
from .profile_ops import ProfileOpsMixin
from .query_ops import QueryOpsMixin
from .space_ops import SpaceOpsMixin
from .write_ops import WriteOpsMixin

if TYPE_CHECKING:
    from .space_maintenance import SpaceMaintenancePort

__all__ = ["LocalMemoryAPI", "_first_family_predicate", "_resolve_space_owner"]


class LocalMemoryAPI(
    CapabilityOpsMixin,
    CollectiveOpsMixin,
    ContinuityOpsMixin,
    AgentViewOpsMixin,
    HumanViewOpsMixin,
    WriteOpsMixin,
    QueryOpsMixin,
    ProfileOpsMixin,
    MdOpsMixin,
    AdminOpsMixin,
    SpaceOpsMixin,
    PepOpsMixin,
    MemoryAPI,
):
    """单进程装配下的统一记忆接口实现（鉴权 + 审计 + 委派）。"""

    def __init__(
        self,
        engine: MemoryEngine,
        permission: PermissionManager,
        scheduler: Scheduler,
        policy: PolicyManager,
        governor: Governor,
        audit_logger: AuditLogger,
        space: SpaceManager,
        ingest_jobs: IngestJobController,
        audit_integrity_provider: AuditIntegrityProvider | None = None,
        audit_verify_guard: WorkloadGuard | None = None,
        audit_verify_limits: AuditVerificationLimits | None = None,
        membership: MembershipResolver | None = None,
        router: Router | None = None,
        commands: MemoryCommandService | None = None,
        queries: MemoryQueryService | None = None,
        space_lifecycle: SpaceLifecycleService | None = None,
        governance: GovernanceService | None = None,
        dreaming_lock: LockProvider | None = None,
        dreaming_standby: bool = False,
        experience_default_space: str = "own",
        authorizer: Authorizer | None = None,
        credential_registry: CredentialStatusRegistry | None = None,
        document_mode: bool = False,
        project_shared_memory: bool = False,
        consolidation_ready: Callable[[Scope], Awaitable[bool]] | None = None,
        profile_summary: UserProfileSummary | None = None,
        long_term_summary: LongTermSummaryOperator | None = None,
        memory_consolidation: MemoryConsolidationOperator | None = None,
        profile_unavailable_reason: str = "Profile summary requires document memory",
        continuity: Continuity | None = None,
        continuity_connectors: dict | None = None,
        privacy=None,
        orchestrator=None,
        executor=None,
        merge_extract_default: bool = True,
        collective_members=None,
        collective_dedup=None,
        collective_extractor=None,
        dreaming_registry_kv=None,
        agent_view_ports: AgentViewPorts = AgentViewPorts(),
        agent_skills=None,
    ) -> None:
        if audit_integrity_provider is not None and audit_verify_guard is None:
            raise ValidationError(
                "audit_integrity_provider requires a dedicated audit_verify_guard"
            )
        if audit_verify_limits is not None and not isinstance(
            audit_verify_limits, AuditVerificationLimits
        ):
            raise ValidationError("audit_verify_limits must be AuditVerificationLimits")
        self._continuity = continuity
        self._continuity_connectors = (
            continuity_connectors if continuity_connectors is not None else {}
        )
        self._video_resources = None
        self._engine = engine
        self._privacy = privacy
        self._agent_view_ports = agent_view_ports
        self._agent_skills = agent_skills
        self._init_human_view()
        self._runtime_close: Callable[[], None] | None = None
        self._add_receipts: dict[tuple[str, str, str, str, str], AddReceipt] = {}
        self._receipt_epoch = secrets.token_hex(8)
        self._evicted_receipts: set[tuple[str, str, str, str, str]] = set()
        self._receipt_guard = threading.Lock()
        self._add_inflight: set[tuple[str, str, str, str, str]] = set()
        self._require_grant_management = False
        self._perm = permission
        if authorizer is None:
            raise ValidationError("LocalMemoryAPI requires an Authorizer")
        validate_authorization_capabilities(authorizer)
        self._authorizer = authorizer
        self._credentials = credential_registry or CredentialStatusRegistry()
        self._scheduler = scheduler
        self._policy = policy
        self._governor = governor
        self._audit = audit_logger
        self._space = space
        self._ingest_jobs = ingest_jobs
        # 审计完整性 provider：未装配（None）时 verify_audit 返回 unsupported。装配后
        # 由本层 verify_audit 经 provider.verify 流式校验证明链。provider 持有的
        # ChainedAuditStore 与 self._audit 须是同一具名实例（装配侧保证）。
        self._audit_integrity = audit_integrity_provider
        # verify_audit 的全量验证是重操作，占专用 WorkloadGuard 的一个并发槽。
        # 未装配 provider 时 guard 可为空（verify 直接返回 unsupported）；provider 与
        # guard 必须成对注入，避免完整性验证无预算运行或与认证路径争抢同一预算。
        self._audit_verify_guard = audit_verify_guard
        # 可信服务端装配值；不从 verify_audit payload 或 provider 返回读取。
        self._audit_verify_limits = audit_verify_limits or AuditVerificationLimits()
        # 空间授权事实的读取算子。取可选参数是为了不改变既有装配的构造签名：不做
        # 空间级判定的部署无须提供它，此时判定实现的 requires_space_facts 也为假。
        self._membership = membership
        # 归属判定算子。未装配时判定表为空，写入侧 scope 必填、判定路径不可达，
        # 文档模式检索可独立使用 project 坐标。
        self._router = router
        self._document_mode = document_mode
        self._project_shared_memory = project_shared_memory
        self._collective_members = collective_members
        self._collective_dedup = collective_dedup
        self._collective_extractor = collective_extractor
        self._profile_summary = profile_summary
        self._long_term_summary = long_term_summary
        self._memory_consolidation = memory_consolidation
        self._profile_unavailable_reason = profile_unavailable_reason
        self._orchestrator = orchestrator
        self._executor = executor
        self._merge_extract_default = bool(merge_extract_default)
        self._commands = (
            commands
            if commands is not None
            else MemoryCommandService(engine, orchestrator)
        )
        self._queries = queries if queries is not None else MemoryQueryService(engine)
        self._space_lifecycle = (
            space_lifecycle if space_lifecycle is not None else SpaceLifecycleService(engine, space)
        )
        self._governance = governance if governance is not None else GovernanceService(governor)
        # dreaming 调度服务（dreaming F13，PEP 边界）：注册 / 注销 / 恢复 / 持续授权与
        # fan-out 逐桶裁决都在 API 层——Engine / EvolveJob 是纯执行件。须在全部
        # 组件装配完成后创建（它反向引用本 API 的鉴权组件、Engine 与 Scheduler）。
        self._dreaming = DreamingCoordinator(
            registry=DreamingRegistry(dreaming_registry_kv or engine.kv, lock=dreaming_lock),
            consolidation_ready=consolidation_ready,
            consolidate_memory=(
                self._execute_memory_consolidation if memory_consolidation is not None else None
            ),
            scheduler=scheduler,
            commands=self._commands,
            authorize=self._authorize,
            ensure_space_writable=self._ensure_space_writable,
            scope_supplier=engine.candidate_scopes,
            mode_scope_supplier=engine.candidate_scopes_for_mode,
            mode_validator=self._validate_consolidation_mode,
            standby=dreaming_standby,
        )
        # 部署配置的经验缺省落点（globals.experience 的 default_space，v3 §2）。
        # 不带 coords 且 default_space 填了空间名的 experience 写入按它鉴权
        # （见 WriteOpsMixin._authorize_experience_space）；own 时落点就是写入
        # 落点，已由现有逻辑校验，鉴权逻辑空过。
        self._experience_default_space = str(experience_default_space or "own").strip()

    def supports_project_shared_memory(self) -> bool:
        return self._project_shared_memory

    def space_maintenance_capability(self) -> SpaceMaintenancePort:
        """Build the maintenance port without exposing internal space components."""
        from .space_maintenance import LocalSpaceMaintenance

        return LocalSpaceMaintenance(
            self._space, self._invalidate_space_facts,
            self._continuity_connectors if self._continuity is not None else None,
        )

    @property
    def receipt_epoch(self) -> str:
        """Identity of this process-local receipt store (changes on reload)."""
        return self._receipt_epoch

    def _flush_audit_logs(self, logs) -> None:
        """按入队顺序写审计；与主流程同线程执行，避免慢后端卡住事件循环。"""
        for identity, action, target_scope, decision, detail in logs:
            self._log(
                identity, action, target_scope=target_scope, decision=decision, detail=detail
            )

    async def _run_blocking(self, lane, fn, *args, **kwargs):
        """把同步阻塞步骤（路由/鉴权/审计预检）搬离宿主事件循环。"""
        if self._executor is None:
            return await asyncio.to_thread(fn, *args, **kwargs)
        return await self._executor.run(lane, fn, *args, **kwargs)

    def _bind_credential_sources(self, authenticator: object) -> None:
        """用已装配 Authenticator 的签发真源填充本 PEP 的 CredentialStatusRegistry。

        composition root 在 SecurityRuntime 装配完成后调用（P1-1：Registry 与认证
        签发必须同源）。注册的 Store/issuer 取自认证器自身——认证签发与撤销复核读
        同一份事实，撤销后本 PEP 立即看到。插件真源由公开 CredentialSourcesCapability
        声明；本方法仅负责同包装配。无签发真源的认证器（dev/trusted）绑定空表。
        """
        registry = CredentialStatusRegistry()
        for credential_type, issuer, store in credential_sources(authenticator):
            registry.register(credential_type, issuer, store)
        registry.health()
        # 显式替换 Runtime 时不得残留被替换认证器的 issuer 真源。
        self._credentials = registry

    def _bind_authorizer(self, authorizer: Authorizer, *, required: bool | None = None) -> None:
        """让显式 SecurityRuntime 与 PEP 使用同一个 PDP 实例。"""
        management_required = self._require_grant_management if required is None else required
        if not isinstance(management_required, bool):
            raise ValidationError("require_grant_management must be bool")
        validate_authorization_capabilities(authorizer, required=management_required)
        authorizer.health()
        if self._routing_enabled() and not needs_space_facts(authorizer):
            raise ValidationError("显式 authorizer 不得关闭已配置 router 的空间治理")
        self._authorizer = authorizer
        self._require_grant_management = management_required

    @property
    def video_resources(self):
        return self._video_resources

    def close(self) -> None:
        """增量 CloseableSecurityCapability：纯 API 句柄也委托其装配根释放资源。"""
        if self._runtime_close is None:
            raise ValidationError("API has no owning Runtime; use an assembly entry point")
        self._runtime_close()

    def _install_audit_integrity(
        self,
        protected_logger: AuditLogger,
        provider: AuditIntegrityProvider,
        verify_guard: object,
    ) -> None:
        """composition root 在 SecurityRuntime 装配完成后切换到链式完整性审计。

        provider 依赖 Runtime 装配（先于 API 则取不到具名 authorizer/store），故
        构造期先按普通审计装配，Runtime 就绪后再整体替换：业务/入口审计写入经
        ``ProtectedAuditLogger`` 走链式追加，``verify_audit`` 经专用 guard 预算执行。
        guard 与 provider 必须成对注入（与构造期校验同一条不变量）。
        """
        if not isinstance(verify_guard, WorkloadGuard):
            raise ValidationError("audit_verify_guard 必须是 WorkloadGuard 实现")
        self._audit = protected_logger
        self._audit_integrity = provider
        self._audit_verify_guard = verify_guard

    @property
    def space_governance_enabled(self) -> bool:
        """本次装配是否启用空间治理，即判定实现是否读空间事实。

        供接入方与示例判断部署形态：启用后写入未注册空间由放行改为拒绝，调用方须先
        开通空间；未启用时 ``scope`` 的空间维可留空，行为与改造前一致。
        """
        return self._needs_space_facts()

    @property
    def route_table(self) -> RouteTable:
        """判定表的对外只读视图，供仓库内运维脚本（存量回填）取判定标签键集合。

        与内部使用的 :attr:`_route_table` 同源：运维脚本另读一次配置解析出的产物可能
        与运行时不一致，届时回填写入的标签键与判定实际使用的键集合会分叉。
        """
        return self._route_table

    @property
    def _route_table(self) -> RouteTable:
        """本次装配的判定表；未装配判定算子时为空表。

        取自判定算子实例而不另读一次配置：两条解析路径对同一份配置得出不同产物时，
        写入边界拒绝的键集合与判定实际写入的键集合会不一致，表现为判定自己写的标签
        在下一次写入时被自己的边界校验拒绝。
        """
        return self._router.table if self._router is not None else EMPTY_ROUTE_TABLE

    def _routing_enabled(self) -> bool:
        return not self._route_table.is_empty()

    def _space_fanout_limit(self) -> int:
        """一次调用参与的空间数上限，写入侧与检索侧同值（策略 ``space.fanout_limit``）。

        这是功能天花板而非性能参数：主体同时参与的空间超过该值时，超出部分写入不进候选、
        检索也取不到。够用与否取决于接入方的协作规模假设，因此可配置而不写死在内核里。

        两侧同值是有意的：写入侧按前 N 个候选落点，检索侧按前 N 个候选取数，取值分叉即
        出现「写得进去但检索不到」。
        """
        return _policy_int(
            self._policy, "space.fanout_limit", default=collective.SPACE_FANOUT_LIMIT
        )
