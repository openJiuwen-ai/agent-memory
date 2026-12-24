# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MemoryAPI — 记忆接口层（B 层，架构 §9）：统一 Core API，形态无关。

所有接入形态（SDK/CLI/Skill/MCP/HTTP·gRPC）最终映射到本接口；不论
真源是文档还是结构化、运行在端还是云，调用方语义一致。

本层是控制层（``jiuwen_memory/control``）的薄封装：数据面（add/search/list/get/update/
delete/evolve/admin）委托 :class:`~control.engine.MemoryEngine`，管理面查询
（任务状态、血缘/审计）直达对应控制算子（:class:`~control.scheduler.Scheduler` /
:class:`~control.governance.Governor`）——只做参数装配与鉴权，
编排逻辑全部在 ``jiuwen_memory/control``。授权判定统一经
:class:`~common.security.authorization.Authorizer`（唯一 PDP，含跨 scope 授权的
GrantStore 真源；安全能力 F04 §Authorization）。
调用层（SDK/CLI/MCP 等）只依赖本包即可触达全部对外能力，无需 import 内核其他包。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any

from jiuwen_memory.api.human_view import PrimaryAuthentication
from jiuwen_memory.common.errors import UnsupportedCapabilityError, ValidationError
from jiuwen_memory.common.security.audit_integrity.base import (
    DEFAULT_AUDIT_VERIFY_MAX_SAMPLES,
    DEFAULT_AUDIT_VERIFY_PAGE_SIZE,
    AuditVerificationResult,
)
from jiuwen_memory.common.security.types import Grant, RequestSecurityContext
from jiuwen_memory.common.type_def import (
    AuditEvent,
    CandidateSource,
    Context,
    FilterClause,
    FilterExpr,
    HierarchyKind,
    HierarchyRole,
    MemoryUnit,
    MetadataValueType,
    Modality,
    Scope,
)
from jiuwen_memory.common.type_def.continuity import (
    ContinuityRecovery,
    ContinuityWrite,
    MemoryRef,
    RelationRecord,
    TaskMemorySnapshot,
    TaskRequest,
    TaskSummary,
    ViewBudget,
)
from jiuwen_memory.construction import EvolveMode
from jiuwen_memory.construction.hierarchy_composer import HierarchyComposeOptions
from jiuwen_memory.control import (
    AddReceipt,
    BatchUpdateResult,
    BatchWriteItem,
    BatchWriteResult,
    Channel,
    DeleteMode,
    DeleteSelector,
    IngestSubmission,
    JobInfo,
    MemoryListResult,
    MemoryPatch,
    SpaceDeleteResult,
    SpaceInfo,
    SpaceMember,
    SpacePatch,
    SpacePolicy,
    SpaceSpec,
    SpaceStatus,
    SpaceUsage,
    UpdateSelector,
)
from jiuwen_memory.control.application.personal_memory import PersonalPage, PersonalSearchResult
from jiuwen_memory.control.video_resources import VideoResourceService
from jiuwen_memory.retrieval import DisclosureLevel, RetrievalResult
from jiuwen_memory.storage.collective_members import Dimension, Member, MemberStatus


class MemoryAPI(ABC):
    """统一记忆接口（§9 语义，不含 link——关联由构建层 Associator 在演进中维护）。

    **鉴权与审计的执行点（PEP）在本层，且本层是唯一的业务 PEP**：每个涉及租户
    数据/治理的方法都收 ``scope``（操作的目标范围 target）与 ``security``
    （本次请求的安全上下文）。本层从 ``security.auth.actor`` 取身份，先校验
    上下文可信性（来源证明、时效与需在线复核的凭据），再从真源构造
    :class:`~common.security.types.ResourceDescriptor`、派生
    :class:`~common.security.types.AuthorizationEnvironment` 并调用
    :class:`~common.security.authorization.Authorizer`（唯一 PDP）。不通过即抛
    :class:`~common.errors.PermissionDeniedError`（适用于下列所有方法，各方法不再
    重复说明）；通过后才委托 :class:`~control.engine.MemoryEngine`，且仅透传已鉴权
    的 target ``scope`` 与业务参数（调用方身份不下沉，下游信任 target）；同时在本层
    落带 actor 与稳定决策标识的入口审计事件。

    普通业务方法以 ``security`` 为**唯一显式安全输入**：除 ``check_write`` 为兼容旧第二位置
    参数外均为必填 keyword-only。调用方身份只来自 ``security.auth.actor``，业务
    payload 中不存在 ``identity`` /
    ``actor_*`` / ``role`` / ``acting_user`` 之类的身份声明（安全能力 F04
    §RequestSecurityContext）。target 仍由业务参数表达，不与 actor 合并——二者
    同为 Scope 时若合并，「读自己的」和「读别人的」在签名上就分不出来了。

    可选的用户访问控制入口独立承接认证与终端响应，不属于机器工具目录。
    """

    def read_agent_skill(
        self, name: str, scope: Scope, *, revision: str, levels: frozenset[str],
        security: RequestSecurityContext,
    ) -> str:
        """读取已配置技能目录中的当前版本。revision 为脱敏正文的 SHA-256。"""
        raise ValidationError("agent skill disclosure unavailable")

    def get_agent_artifact(
        self, context: Context, kind: str, name: str, *, security: RequestSecurityContext,
    ) -> tuple[MemoryUnit, str] | None:
        """Return the verified masked artifact and its public document revision."""
        raise ValidationError("agent artifact access unavailable")

    def read_agent_summary(
        self, context: Context, filename: str, *, revision: str, levels: frozenset[str],
        security: RequestSecurityContext,
    ) -> str:
        """Read an authorized personal Dreaming artifact at its current revision."""
        raise ValidationError("agent summary disclosure unavailable")

    def credential_slots(
        self, unit_id: str, scope: Scope, *, revision: str, security: RequestSecurityContext,
    ) -> tuple[int, ...]:
        """仅向已装配的受信任执行端返回当前正文中可引用的凭据序号。"""
        raise ValidationError("credential discovery unavailable")

    async def use_credential(self, ticket: str, *, security: RequestSecurityContext) -> None:
        """消费宿主签发的一次性授权，只调用装配时登记的执行器。"""
        raise ValidationError("credential execution unavailable")

    def read_agent_original(
        self, unit_id: str, scope: Scope, *, revision: str, levels: frozenset[str],
        security: RequestSecurityContext,
    ) -> str:
        """仅在宿主授权范围内还原当前正文中的指定等级。不改变普通查询结果。"""
        raise ValidationError("agent access to original content unavailable")

    def begin_human_view(
        self,
        payload: dict,
        browser: str,
        *,
        security: RequestSecurityContext | None = None,
        primary_auth: PrimaryAuthentication | None = None,
    ) -> dict[str, Any]:
        """认证并暂存已授权的脱敏快照，返回人机挑战；登记使用受控邀请。

        ``primary_auth`` 仅由可信宿主提供，API 内部才执行该认证上下文；它不是
        JSON 参数。进程内调用可改为提供既有 ``security``，两者不能同时传入。
        未装配能力的实现默认拒绝，不改变既有实现的抽象方法集合。
        """
        raise ValidationError(f"{type(self).__name__}: user access control unavailable")

    def finish_human_view(
        self, payload: dict, browser: str, *, peer: str = "",
        primary_auth: PrimaryAuthentication | None = None,
    ) -> dict[str, Any]:
        """验证一次性人机证明，复核资源后委托 Engine 还原并返回用户访问控制响应。"""
        raise ValidationError(f"{type(self).__name__}: user access control unavailable")

    @abstractmethod
    def continuity_task(
        self, scope: Scope, request: TaskRequest, *, security: RequestSecurityContext,
    ) -> dict:
        """Register/bind/read task context without execution ownership transfer."""

    def continuity_list_tasks(
        self, scope: Scope, *, security: RequestSecurityContext
    ) -> tuple[TaskSummary, ...]:
        """Optional process-local directory including open and closed tasks."""
        raise UnsupportedCapabilityError("task_directory", "", type(self).__name__)

    def continuity_read_task(
        self, scope: Scope, task_id: str, *, security: RequestSecurityContext
    ) -> TaskSummary:
        """Read one authorized task summary without scanning the directory."""
        raise UnsupportedCapabilityError("task_directory", "", type(self).__name__)

    def continuity_read_task_records(
        self, scope: Scope, task_id: str, *, security: RequestSecurityContext,
        record_key: str | None = None,
    ) -> TaskMemorySnapshot:
        """Read authorized task records, optionally restricted to one record key."""
        raise UnsupportedCapabilityError("task_records", "", type(self).__name__)

    @abstractmethod
    def continuity_relation(self, scope: Scope, relation: RelationRecord, expected_revision: int,
                      *, security: RequestSecurityContext) -> dict:
        """Register or review a versioned evidence relation, then project its graph edge."""

    @abstractmethod
    def continuity_recover(self, scope: Scope, *, security: RequestSecurityContext,
                     recovery: ContinuityRecovery | None = None) -> dict:
        """Repair relation projections from authorized sources without re-extraction."""

    @abstractmethod
    def quarantine_source(self, scope: Scope, source_key: str, reason: str,
                               *, security: RequestSecurityContext) -> dict:
        """Isolate a source range with an auditable reason until it is released."""

    @abstractmethod
    def release_source(self, scope: Scope, source_key: str,
                            *, security: RequestSecurityContext) -> bool:
        """Release a previously quarantined source range; returns whether it was quarantined."""

    @abstractmethod
    def add(
        self,
        content: str,
        scope: Scope,
        source: Modality = Modality.TEXT,
        *,
        security: RequestSecurityContext,
        assets: list[str] | None = None,
        tags: list[str] | None = None,
        system_metadata: dict[str, MetadataValueType] | None = None,
        user_metadata: dict[str, MetadataValueType] | None = None,
        occurred_at: datetime | None = None,
        event_time: datetime | None = None,
        continuity: ContinuityWrite | None = None,
        operation_id: str | None = None,
    ) -> list[MemoryUnit]:
        """同步写入记忆；阻塞至 hot path 完成并返回本次插入的记忆单元。

        条目的可读范围由所在空间的权限决定，写入侧不另设条目级的可见性声明（群体记忆 F07）。

        ``scope`` 必填，它就是落点。落点也可以交给归属判定选择：在参数袋里放
        ``system_metadata["coords"]`` 即请求判定，此时 ``scope.space`` 不参与落点计算，
        真实落点由返回的记忆单元携带。表中「判定表非空」指配置的 ``router`` 命名空间下声明了
        记忆类别，未声明即为空表、本节全部变更不可达：

        | 判定表非空 | ``coords`` 键 | ``scope.space`` | 落点 |
        |---|---|---|---|
        | 否 | 任意 | 任意 | 就是 ``scope`` |
        | 是 | 有 | 任意 | 由判定算子在候选空间集合内选 |
        | 是 | 无 | 非空 | 就是 ``scope`` |
        | 是 | 无 | 空 | 拒绝：既未指定落点，也未请求判定 |

        判据取 ``coords`` 键的有无，不取 ``scope`` 的取值形态，理由见 群体记忆 F07「接口契约」；
        取值为 ``{}`` 是合法的判定请求，表示「请判定，但本次没有业务坐标」。

        两条路径都校验入参 ``scope`` 的主体维——归属不由调用方声明，与身份不符即拒绝，判定
        路径另校验 ``org``。判定标签键按落盘不变量恒写，直写路径上取值一律空串。

        **归属坐标经参数袋传入，不占形参**：写入侧 ``system_metadata["coords"]``，检索侧
        ``Context.extensions["coords"]``，取值为 ``dict[str, str]``，表达这次交互发生在
        什么上下文。``user`` / ``agent`` / ``session`` 三项以身份为准、不接受覆盖，其余键由
        部署的 ``coord_entities`` 声明。该键在本层即被取出，不落盘、不进鉴权入参、不随
        options 透传给自定义检索模块；检索侧它只作收窄谓词，跨空间检索另由 ``extensions["spaces"]``
        触发（见 :meth:`search`），两者互不相干。

        取值不受 ``MetadataValueType`` 约束（该联合类型不含 ``dict``），与 ``route_ctx``
        承载判定上下文对象同例；判型改在运行期做，键名拼写错误无从覆盖——内核区分不了
        「拼错」与「本次不带该坐标」，失效方向是该维不收窄。
        """

    @abstractmethod
    async def add_async(
        self,
        content: str,
        scope: Scope,
        source: Modality = Modality.TEXT,
        *,
        security: RequestSecurityContext,
        assets: list[str] | None = None,
        tags: list[str] | None = None,
        system_metadata: dict[str, MetadataValueType] | None = None,
        user_metadata: dict[str, MetadataValueType] | None = None,
        occurred_at: datetime | None = None,
        event_time: datetime | None = None,
        continuity: ContinuityWrite | None = None,
        operation_id: str | None = None,
    ) -> list[MemoryUnit]:
        """异步写入记忆；语义与 :meth:`add` 一致并直通引擎协程。"""

    @abstractmethod
    def init_collective_dimension(
        self, dimension: Dimension, members: list[Member], *, security: RequestSecurityContext,
        operator_scope: Scope | None = None,
    ) -> tuple[Member, ...]:
        """Register a collaboration dimension and its initial members."""

    @abstractmethod
    def add_collective_members(
        self, dimension: Dimension, members: list[Member], *, security: RequestSecurityContext,
        operator_scope: Scope | None = None,
    ) -> tuple[Member, ...]:
        """Enroll members in an existing collaboration dimension."""

    @abstractmethod
    def remove_collective_members(
        self,
        dimension: Dimension | None,
        targets: list[Scope],
        *,
        security: RequestSecurityContext,
        operator_scope: Scope | None = None,
    ) -> int:
        """Revoke memberships; admin may pass None to retire a removed expert from teams/groups."""

    @abstractmethod
    def list_collective_members(
        self, dimension: Dimension, *, security: RequestSecurityContext,
        status: MemberStatus | None = None, operator_scope: Scope | None = None,
    ) -> tuple[Member, ...]:
        """Return the visible roster for a collaboration dimension."""

    @abstractmethod
    def batch_add(
        self,
        items: list[BatchWriteItem],
        scope: Scope | None = None,
        source: Modality = Modality.TEXT,
        *,
        security: RequestSecurityContext,
        tags: list[str] | None = None,
        system_metadata: dict[str, MetadataValueType] | None = None,
        user_metadata: dict[str, MetadataValueType] | None = None,
        occurred_at: datetime | None = None,
        stream_id: str = "",
        continue_on_error: bool = True,
        event_time: datetime | None = None,
        operation_id: str | None = None,
    ) -> BatchWriteResult:
        """同步批量写入；结果按输入顺序逐项对齐。

        ``scope`` 是批级缺省值，逐项 ``BatchWriteItem.scope`` 为 ``None`` 时沿用它；两级都
        不给即该项没有落点，除非批级参数袋请求了判定（见 :meth:`add`）。判定请求是批级的，
        逐项参数袋携带 ``coords`` 即拒绝——整批共用一次判定上下文。``event_time`` 是批级缺省的
        含时区事件时间，逐项 ``BatchWriteItem.event_time`` 优先；不含时区时该项或整批被拒绝。

        ``operation_id`` 与 :meth:`add` 同义：整批是**一次**逻辑写入、对应一张回执（与单条
        回执同表，可由 ``operation_receipt`` 查询；回执 ``scope`` 为批级 ``scope``，未给则
        为空 ``Scope``，探测时须传同一个值才能精确命中）。同 ID 且各项正文按序一致的重放
        直接返回原结果、不重写；正文不一致或同 ID 并发返回 ``ConflictError``。重放判据
        **只比较各项正文**：同一 ID、同样正文但换了逐项 ``scope`` / metadata 时照样重放
        首次结果、不报冲突（首次结果里各项的落点 scope 会被逐项复核写权限），调用方不要
        指望靠重放改落点。重放返回的是首次的实际结果（含被拒项），不会重试。它与逐项
        结果 ``BatchWriteOutcome.operation_id``（接续项的事件幂等键）不是一回事；批内含
        接续项时拒绝给批级 ``operation_id``。
        """

    @abstractmethod
    async def batch_add_async(
        self,
        items: list[BatchWriteItem],
        scope: Scope | None = None,
        source: Modality = Modality.TEXT,
        *,
        security: RequestSecurityContext,
        tags: list[str] | None = None,
        system_metadata: dict[str, MetadataValueType] | None = None,
        user_metadata: dict[str, MetadataValueType] | None = None,
        occurred_at: datetime | None = None,
        stream_id: str = "",
        continue_on_error: bool = True,
        event_time: datetime | None = None,
        operation_id: str | None = None,
    ) -> BatchWriteResult:
        """异步批量写入；语义与 :meth:`batch_add` 一致。"""

    @abstractmethod
    # 平铺参数保留公开接口兼容性；内部通过 SearchOptions 聚合。
    def search(  # pylint: disable=too-many-arguments,unknown-option-value,huawei-too-many-arguments
        self,
        query: str,
        context: Context,
        *,
        security: RequestSecurityContext,
        filters: FilterExpr | list[FilterClause] | dict | None = None,
        as_of: datetime | None = None,
        top_k: int = 10,
        disclosure: DisclosureLevel = DisclosureLevel.L0,
        with_trajectory: bool = False,
        hierarchy_kind: HierarchyKind | None = HierarchyKind.TIME,
        hierarchy_role: HierarchyRole | None = HierarchyRole.TIME_SPAN,
        span_start: datetime | None = None,
        span_end: datetime | None = None,
        expand_depth: int = 1,
        rollup: bool = True,
        task_id: str = "",
        anchor: MemoryRef | None = None,
        duty: str | list[str] | None = None,
        view_budget: ViewBudget | None = None,
    ) -> RetrievalResult | PersonalSearchResult:
        """执行混合检索；由 ``context`` 指定 scope、透传 options 与披露预算。

        ``context.extensions["personal"]`` 为对象时启用个人检索，只接受可选来源，
        根据认证身份确定范围，返回带真实 Scope 的命中。个人检索与职责视图参数互斥。

        ``context.extensions`` 带 ``spaces`` 键时转为跨空间检索（群体记忆 F07「多空间读写」），
        取值为 ``list[str]``：**判据取键的有无，不取取值形态**——键不在即单空间检索，
        行为与本特性之前一字不差；键在即跨空间，空列表表示「调用方可读的全部空间」（由
        主体反查索引给出），非空即显式候选集。该键在本层即被取出，不随 options 透传给
        自定义检索模块。取值为 ``None`` 按非法拒绝，不当作空列表——网关把未填字段序列化
        成 ``null`` 时若按空列表处置，一次本意为单空间的检索会静默扩到全部可读空间。

        跨空间不是新的检索算法，是在单空间召回之上套的一层编排：候选空间 → 逐空间判权
        → 按上界分配取数 → 逐空间召回 → 跨空间按内容去重、截到 ``top_k``。两族谓词与
        召回复用同一份实现。不另设入口的理由见 群体记忆 F07「多空间读写」。

        跨空间形态下的三处差异：

        - ``context.scope``：只取 ``org`` 维定组织边界，空间维由候选集给出、传了不生效。
        - 无权的候选空间：逐个剔除并记入 ``RetrievalResult.errors``，不使整次调用失败；
          候选集非空而一个都读不到时抛 ``PermissionDeniedError``，与单空间路径同一处置。
        - 时延：随候选空间数线性增长。召回按并发写就，但引擎侧 ``recall`` 当前是同步实现、
          实际顺序执行，候选集上限（``space.fanout_limit``）因而同时是时延上界的约束项。

        树参数默认 TIME/time_span、一级展开与上卷；显式 0/False 原样生效。
        hierarchy.enabled 关闭或缺失时忽略所有树参数，执行普通查询；保留已有过滤和权限。
        取同步形态：多空间召回在实现内部完成，不向调用方暴露异步契约。

        最近上下文经 ``context.extensions["query_context"]`` 传入，取值为
        ``list[str]`` 或 ``tuple[str, ...]``；API 边界校验并转换为
        ``RetrievalQuery.query_context``，供支持上下文感知改写的 parser 消费。该 key
        移除后不进入插件透传、权限路由或硬过滤；非法取值抛 ``ValidationError``。
        """

    def check_configuration_access(
        self, scope: Scope, *, security: RequestSecurityContext, write: bool
    ) -> None:
        """托管宿主的配置访问鉴权及写入前审计完整性预检。"""
        raise UnsupportedCapabilityError("configuration_access", "", type(self).__name__)

    @abstractmethod
    def list(
        self,
        scope: Scope | None = None,
        *,
        security: RequestSecurityContext,
        offset: int = 0,
        limit: int = 100,
        memory_types: list[str] | None = None,
        extensions: dict[str, Any] | None = None,
        filters: FilterExpr | list[FilterClause] | dict | None = None,
    ) -> MemoryListResult | PersonalPage:
        """列出目标 ``scope`` 下已建索引的记忆单元。

        语义参考 mem1.0 ``list_memories``：支持 ``offset``/``limit`` 分页与
        ``memory_types`` 类型过滤，``extensions`` 透传自定义参数，``filters``
        支持结构化过滤。只返回 ``/memory/`` 真源记录，不包含
        ``/messages/`` 下的 infer 原文缓存。``security`` 为本次请求的安全上下文，
        本层据 ``scope`` 鉴权 READ 后委托 Engine。返回当前页 items 和分页前匹配总数 count。

        个人汇总通过 ``extensions["personal"]`` 显式启用并省略 scope，返回 PersonalPage。
        """

    @abstractmethod
    def get(
        self,
        unit_id: str,
        scope: Scope,
        *,
        security: RequestSecurityContext,
        as_of: datetime | None = None,
    ) -> MemoryUnit:
        """按 id 读取记忆单元；``scope`` 为目标范围、``security`` 为本次请求的安全上下文
        （本层据二者鉴权 READ 后才下发，不读数据即可判权）。``as_of`` 为空时
        返回该 id 对应的那一条；非空时沿 ``supersedes`` 版本链回溯，返回 valid
        区间含 ``as_of`` 的那一版。不存在时抛 :class:`~common.errors.NotFoundError`。
        """

    @abstractmethod
    def update(
        self, unit_id: str, scope: Scope, patch: MemoryPatch, *, security: RequestSecurityContext
    ) -> MemoryUnit:
        """修正记忆：``scope`` 为目标范围、``security`` 为本次请求的安全上下文（本层据二者
        鉴权 UPDATE）。版本语义由 ``patch.mode`` 决定——``SUPERSEDE``（默认、
        非破坏式）新建新 id 版本、旧版标记 superseded、新版 ``supersedes`` 指向
        旧 id；``OVERWRITE`` 原地覆写沿用同 id、旧内容仅留审计。返回结果记忆
        单元（SUPERSEDE 为新 id，OVERWRITE 为原 id）。
        """

    @abstractmethod
    def batch_update(
        self, selector: UpdateSelector, patches: list[MemoryPatch], *,
        security: RequestSecurityContext,
        limit: int | None = None,
        continue_on_error: bool = True,
    ) -> BatchUpdateResult:
        """批量更新记忆。patches len==1 统一 patch，len>1 逐条对应（需 unit_ids）。"""

    @abstractmethod
    def delete(self, selector: DeleteSelector, *, security: RequestSecurityContext) -> list[str]:
        """
        删除：按选择器遗忘/归档/降权（非破坏式、可审计、可恢复策略）；
        ``security`` 为本次请求的安全上下文，本层据 ``selector.scope`` 鉴权
        DELETE；返回命中的记忆单元 id。
        """

    @abstractmethod
    # 树选项追加在旧参数之后；不改变原有位置参数与默认值。
    def evolve(  # pylint: disable=too-many-arguments,unknown-option-value,huawei-too-many-arguments
        self,
        scope: Scope,
        mode: EvolveMode,
        channel: Channel = Channel.BACKGROUND,
        *,
        candidate: CandidateSource | dict | None = None,
        dreaming: bool | None = None,
        interval: int = 0,
        security: RequestSecurityContext,
        hierarchy_options: HierarchyComposeOptions | None = None,
        reuse_existing: bool = False,
    ) -> str | None:
        """触发内容演进：``scope`` 为演进
        目标范围、``security`` 为本次请求的安全上下文（本层据二者鉴权）；返回任务
        id，状态用 :meth:`job_status` 查询。索引维护不在此——它随 add/update/delete
        自动跟进。

        EXPERIENCE_CONSOLIDATE 专用于经验整理与技能沉淀，候选限定为 experience，
        使用 engine.params.mode_evolvers 显式绑定的处理实例；不逐条选择写入 profile。

        HIERARCHY 使用 hierarchy_options 和 reuse_existing 显式建树，不接受普通模式的
        candidate/dreaming/interval。树开关关闭时忽略树选项并返回成功跳过任务；基础请求
        校验、WRITE/UPDATE 授权和空间可写检查仍执行。

        dreaming F13 dreaming 三态：``dreaming=None`` 立即跑（一次性任务，``candidate``
        可选四类候选源，缺省谓词全量源）；``dreaming=True`` 注册定时
        （``interval>0``，KV 持久化，重启恢复）；``dreaming=False`` 注销
        （命中 (scope, mode) 注册则取消并删除，返回 None）。
        MEMORY_CONSOLIDATE 的默认后台周期任务可用 reuse_existing=True 复用相同周期的注册。
        """

    @abstractmethod
    def read_md_file(
        self,
        context: Context,
        md_filename: str,
        *,
        security: RequestSecurityContext,
        line_range: tuple[int, int] | None = None,
        whole_document: bool = False,
    ) -> list[MemoryUnit] | dict[str, str]:
        """按 ``md_filename`` + 行范围读 md 文件原文，返回命中的 MemoryUnit 列表（F08）。

        入参形态与 :meth:`search` 一致（用 ``context: Context``）：``context.scope``
        携带归属五维，``context.extensions["coords"]["project"]`` 决定从哪个 project
        子目录读（project 解析在 Engine 层，本层不拆 Context）。``md_filename`` 接受
        basename（``USER.md`` / ``MEMORY.md`` / ``YYYY-MM-DD.md``）。

        ``line_range`` 为 ``(start, end)`` 1-based 闭区间，``None`` 表示整文件，越界
        自动 clamp。返回值与 :meth:`add` / :meth:`search` 同构为 ``list[MemoryUnit]``；
        ``MdFileContent`` 的格式转换放 provider 层。

        本层据 ``context.scope`` 鉴权 ``READ``（单段，与 :meth:`get` / :meth:`list`
        同口径，F08 D5）。文档模式真源是 md + 影子索引，非文档模式无 md 文件——
        ``InMemoryEngine`` 抛 :class:`~common.errors.ValidationError`。

        ``whole_document=True`` 读取 Dreaming 文档，不接受行范围。本人
        ``user_profile.md`` 不接收 Context 扩展。``memory_summary.md`` 可使用
        ``coords.project`` 定位本人的项目摘要，或使用可信群体坐标与
        ``collective_target`` 读取项目或团队摘要。返回 ``{"body": ..., "revision": ...}``，
        没有当前可用的文档时两个字段均为空。
        """

    @abstractmethod
    def edit_md_file(
        self,
        context: Context,
        md_filename: str,
        old_text: str,
        new_text: str,
        *,
        security: RequestSecurityContext,
        revision: str | None = None,
    ) -> list[MemoryUnit] | dict[str, str]:
        """按 ``md_filename`` + ``old_text`` 在文件内做唯一替换，返回受影响的新
        MemoryUnit 列表（F08）。

        语义对齐 agent-core ``edit_memory``：``old_text`` 在文件内必须唯一（``count > 1``
        抛 :class:`~common.errors.ValidationError`），不存在抛
        :class:`~common.errors.NotFoundError`，``replace(old, new, 1)`` 精确替换一处后
        原子写回。``old_text`` 任意文本（块内片段 / 跨多块均可），不强制对齐块边界。

        与 :meth:`update` 的差别：``update`` 按 ``unit_id`` 做 SUPERSEDE/OVERWRITE
        （替换整个 unit.content）；本方法按文件内 ``old_text`` 做局部文本替换，保留文件
        其他部分。edit 走「继承式 SUPERSEDE」——新 unit 继承旧 unit 的元数据 + 新 id +
        ``supersedes`` 指向旧 id + 旧版标记 SUPERSEDED（F08 D4）。返回新 unit（旧版已
        失效，返回它会让调用方误用失效 id）。

        本层据 ``context.scope`` 鉴权 ``WRITE``（单段，与 :meth:`add` 同口径——edit 本质
        是写入新记忆，语义对齐 ``add`` 而非 ``update``，F08 D5 / R6）。

        传入 ``revision`` 则按版本替换本人的 Dreaming ``user_profile.md`` 全文。
        ``old_text`` 传空字符串，``new_text`` 为新正文；返回正文和新版本。
        """

    @abstractmethod
    def delete_md_file(
        self,
        context: Context,
        md_filename: str,
        old_text: str = "",
        *,
        security: RequestSecurityContext,
        item_id: str = "",
    ) -> list[str]:
        """按 ``md_filename`` 删除一个完整的记忆块（标题随块删除），返回被删除的 unit_id。

        定位方式二选一：``old_text`` 须恰好出现在文件的一个记忆块内（未命中抛
        :class:`~common.errors.NotFoundError`，命中多个块抛
        :class:`~common.errors.ValidationError`）；或传 :meth:`read_md_file` 返回的
        ``item_id`` 指定承载该块的 unit。与 :meth:`edit_md_file` 的差别：edit 是继承式
        SUPERSEDE（旧块换成新块），本方法直接删除且不保留继任版本，用于「忘记某条
        记忆」。

        本层据 ``context.scope`` 鉴权 ``DELETE``（单段，与 :meth:`delete` 同口径）。
        USER.md 共享画像与群体文档沿用 ``edit_md_file`` 的多 scope 授权口径。
        仅文档模式可用。
        """

    @abstractmethod
    def check_write(
        self,
        scope: Scope,
        security: RequestSecurityContext,
        *,
        tags: list[str] | None = None,
        system_metadata: dict[str, MetadataValueType] | None = None,
        user_metadata: dict[str, MetadataValueType] | None = None,
    ) -> None:
        """Pre-flight WRITE 鉴权，不落盘。用于长耗时摄入任务入队前拒绝无权限请求，
        避免 DoS（队列被无权限请求占满）。后台实际写入仍保留一次鉴权作防御层。
        """

    @property
    def video_resources(self) -> VideoResourceService | None:
        """Optional scope-authorized native video resource service for trusted hosts."""
        return None

    @property
    def video_embedding_configured(self):
        """Whether this runtime has an embedding configuration for new video ingestion."""
        return getattr(self, "_video_embedding_configured", False)

    def supports_video_ingest(self) -> bool:
        """Whether the explicit local-video ingest route is fully assembled."""
        return False

    def supports_conditional_delete(self) -> bool:
        """Whether ``DeleteSelector.expected_digests`` is compared atomically."""
        return False

    def supports_project_shared_memory(self) -> bool:
        """Whether this assembly supports project-shared document import and recall."""
        return False

    # -- 写入回执：进程内可信探测，不是数据面方法 ------------------------------------
    # 以下四个都是非抽象默认成员，因此不进 HTTP/CLI/MCP 的传输契约；只供可信宿主（本机
    # 同步引擎）在写入结果丢失后核对提交情况。能力经 supports_operation_receipt() 声明，
    # 调用方先查能力再探测，不得按 hasattr 猜。

    def supports_operation_receipt(self) -> bool:
        """Whether ``operation_id`` write receipts can be probed in this process."""
        return False

    @property
    def receipt_epoch(self) -> str:
        """Identity of this process-local receipt store; empty when unsupported.

        Trusted callers mint operation ids with it as prefix, so an id from a previous
        process (whose receipts are gone) is recognisable without a probe.
        """
        return ""

    def operation_receipt(
        self, operation_id: str, scope: Scope, *, security: RequestSecurityContext
    ) -> AddReceipt | None:
        """Return the receipt of one committed write visible to ``scope``, else ``None``.

        Trusted in-process probe. The lookup itself is not authorized (a miss reveals
        nothing); a hit re-checks the trusted context and WRITE on the receipt scope
        before anything is returned.

        ``scope`` must equal the receipt scope exactly. Single-item receipts carry the
        resolved target; batch receipts carry the batch-level ``scope`` argument, or an
        empty ``Scope()`` when the caller gave none — probe those with ``Scope()``.
        """
        raise UnsupportedCapabilityError("operation_receipt", operation_id, type(self).__name__)

    def receipt_evicted(self, operation_id: str, *, security: RequestSecurityContext) -> bool:
        """Whether this subject's receipt was evicted by the capacity cap, not never written."""
        raise UnsupportedCapabilityError("operation_receipt", operation_id, type(self).__name__)

    def prepare_video_ingest(
        self, uri: str, scope: Scope, *, security: RequestSecurityContext, project: str,
    ) -> str:
        """Authorize local video ingest and return its canonical URI before queueing."""
        raise UnsupportedCapabilityError("local_ingest", "video", type(self).__name__)

    @abstractmethod
    def submit_ingest(
        self,
        content: str,
        scope: Scope,
        source: Modality,
        *,
        security: RequestSecurityContext,
        payload_id: str,
        source_ref: str,
        assets: list[str] | None = None,
        tags: list[str] | None = None,
        system_metadata: dict[str, MetadataValueType] | None = None,
        user_metadata: dict[str, MetadataValueType] | None = None,
        occurred_at: datetime | None = None,
        event_time: datetime | None = None,
    ) -> IngestSubmission:
        """受鉴权的长耗时摄入入队。本层先做 WRITE 鉴权，再委托 Control 任务控制器；
        调用方拿不到 ``IngestJobController``。后台 ``add`` 仍再鉴权一次，并原样接收
        ``occurred_at`` 作为消息发生时间——该字段属于消息时间轴，不借 metadata 旁路传递。
        ``event_time`` 是含时区的事件时间，入队前校验，避免错误只在后台任务里才暴露。
        """

    @abstractmethod
    def job_status(
        self,
        job_id: str,
        *,
        security: RequestSecurityContext,
        scope: Scope | None = None,
    ) -> JobInfo:
        """
        查询演进或摄入任务状态；摄入任务必须提供 target scope。security 为本次请求
        安全上下文，本层据其鉴权（仅可查自身/已授权范围的任务）。
        """

    @abstractmethod
    def job_cancel(
        self, job_id: str, *, security: RequestSecurityContext, scope: Scope | None = None
    ) -> None:
        """
        取消演进或摄入任务（终态幂等）。摄入任务必须提供 target scope；运行中协作取消，
        已进入的同步调用允许收尾，不回滚已写入数据。security 为本次请求安全上下文。
        """

    @abstractmethod
    def admin_get(self, key: str, *, security: RequestSecurityContext) -> str:
        """
        admin：读取一项运行时策略的当前值；本层据 ``security`` 做管理面鉴权
        （根 Scope 的 ``ADMINISTER_SYSTEM``，需 ROOT）。
        """

    @abstractmethod
    def admin_set(self, key: str, value: str, *, security: RequestSecurityContext) -> None:
        """
        admin：调整一项运行时策略（启停索引、检索/演进开关等；键未知或
        不可变配置抛 :class:`~common.errors.PolicyError`）；本层据 ``security`` 做管理面鉴权
        （根 Scope 的 ``ADMINISTER_SYSTEM``，需 ROOT）并落审计。
        """

    @abstractmethod
    def admin_all(self, *, security: RequestSecurityContext) -> dict[str, str]:
        """
        admin：列出全部运行时策略及当前值；本层据 ``security`` 做管理面鉴权
        （根 Scope 的 ``ADMINISTER_SYSTEM``，需 ROOT）。
        """

    # -- 治理（委托 Governor，架构 §12 的「看」侧） --------------------------- #

    @abstractmethod
    def inspect(
        self, unit_ids: list[str], scope: Scope, *, security: RequestSecurityContext
    ) -> list[MemoryUnit]:
        """
        检视：读取记忆单元的完整内容与治理字段（含已失效版本）。

        ``scope`` 为目标范围，``security`` 为本次请求的安全上下文，本层据二者鉴权。
        """

    @abstractmethod
    def trace(
        self, unit_id: str, scope: Scope, *, security: RequestSecurityContext
    ) -> list[MemoryUnit]:
        """
        血缘回溯：沿 provenance 向上追溯该记忆的演进来源链；``scope`` 为
        目标范围、``security`` 为本次请求的安全上下文，本层据二者鉴权。
        """

    @abstractmethod
    def audit(
        self, filters: dict[str, str], *, security: RequestSecurityContext, limit: int = 100
    ) -> list[AuditEvent]:
        """审计查询：按条件（actor/action/layer/时间段等）检索审计留痕；
        本层据 ``security`` 鉴权根 Scope 的 ``READ_AUDIT``（需 ROOT，默认不可委托）。
        """

    @abstractmethod
    def verify_audit(
        self,
        *,
        security: RequestSecurityContext,
        after_sequence: int = 0,
        page_size: int = DEFAULT_AUDIT_VERIFY_PAGE_SIZE,
        max_samples: int = DEFAULT_AUDIT_VERIFY_MAX_SAMPLES,
        anchor_policy: str = "if_configured",
    ) -> AuditVerificationResult:
        """审计链完整性验证：流式校验证明链，返回结构化状态。

        本层据 ``security`` 鉴权 ``VERIFY_AUDIT``（需 ROOT，默认不可委托）。输入只允许
        服务端验证参数（范围、页预算、anchor policy），不接受调用方传入 expected
        digest / key / proof。``page_size`` 与 ``max_samples`` 还受服务端可信配置上限
        约束，不能靠放大单次请求绕过 ``WorkloadGuard`` 的并发预算。全量验证在
        ``WorkloadGuard`` 独立预算下执行。未装配审计完整性 provider 的部署返回
        ``unsupported`` 状态，不抛错。
        """

    # -- 跨 scope 授权（安全域 GrantStore） ---------------------------------- #

    @abstractmethod
    def grant(self, grant: Grant, *, security: RequestSecurityContext) -> Grant:
        """
        新增一条跨 scope 授权（共享池等）；本层据 ``security`` 鉴权 SHARE
        （须有权再授权 ``grant.grantor`` 范围）。返回值携带该授权的 ``grant_id``，
        供后续精确撤销。
        """

    @abstractmethod
    def revoke(self, grant: Grant, *, security: RequestSecurityContext) -> None:
        """
        回收一条授权（幂等）；本层据 ``security`` 鉴权 ``REVOKE_SHARE``。
        按 ``grant.grant_id`` 精确定位；未知 ID 幂等无副作用，缺失 ID 拒绝。
        其余字段不参与定位或归属鉴权。保存 grant 返回值后直接传回，或使用
        ``Grant.for_revocation(grant_id)``；旧的无 ID 条件撤销须迁移到服务端 ID。
        """

    # -- Space 管理（委托 SpaceManager） ------------------------------------ #

    @abstractmethod
    def create_space(self, spec: SpaceSpec, *, security: RequestSecurityContext) -> SpaceInfo:
        """创建 space，并写入主体路径、策略、状态与 metadata。"""

    @abstractmethod
    def get_space(self, org: str, space: str, *, security: RequestSecurityContext) -> SpaceInfo:
        """读取单个 space 的基础信息与策略。"""

    @abstractmethod
    def list_spaces(
        self,
        org: str,
        *,
        security: RequestSecurityContext,
        status: SpaceStatus | None = None,
        limit: int = 100,
        cursor: str | None = None,
    ) -> list[SpaceInfo]:
        """列出 org 下调用方可见的 spaces。"""

    @abstractmethod
    def update_space(
        self, org: str, space: str, patch: SpacePatch, *, security: RequestSecurityContext
    ) -> SpaceInfo:
        """修改 space display name、metadata、policy 或状态。"""

    @abstractmethod
    def archive_space(self, org: str, space: str, *, security: RequestSecurityContext) -> SpaceInfo:
        """归档 space，保留读取、导出与审计能力。"""

    @abstractmethod
    def delete_space(
        self,
        org: str,
        space: str,
        *,
        security: RequestSecurityContext,
        mode: DeleteMode = DeleteMode.PURGE,
    ) -> SpaceDeleteResult:
        """删除 space 真源与可重建索引；当前实现只支持 PURGE。"""

    @abstractmethod
    def export_space(
        self,
        org: str,
        space: str,
        *,
        security: RequestSecurityContext,
        include_audit: bool = True,
    ) -> str:
        """提交 space 导出，返回 export id。"""

    @abstractmethod
    def space_usage(self, org: str, space: str, *, security: RequestSecurityContext) -> SpaceUsage:
        """查询 space 级用量。"""

    @abstractmethod
    def get_space_policy(
        self, org: str, space: str, *, security: RequestSecurityContext
    ) -> SpacePolicy:
        """读取 space 级 policy。"""

    @abstractmethod
    def set_space_policy(
        self, org: str, space: str, policy: SpacePolicy, *, security: RequestSecurityContext
    ) -> SpacePolicy:
        """替换 space 级 policy。"""

    @abstractmethod
    def list_space_members(
        self, org: str, space: str, *, security: RequestSecurityContext
    ) -> list[SpaceMember]:
        """列出 space 成员。"""

    @abstractmethod
    def add_space_member(
        self, org: str, space: str, member: SpaceMember, *, security: RequestSecurityContext
    ) -> None:
        """添加或更新 space 成员角色。"""

    @abstractmethod
    def remove_space_member(
        self, org: str, space: str, member: Scope, *, security: RequestSecurityContext
    ) -> None:
        """移除 space 成员。"""
