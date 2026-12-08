# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""检索层接口涉及的数据类型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING, Any, TypedDict

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def import (
    ChannelError,
    ChannelEvidence,
    FilterExpr,
    HierarchyKind,
    HierarchyRole,
    MetadataValueType,
    ParsedQuery,
    RecallChannel,
    ScoredMemoryUnit,
    ScoredUnit,
    normalize,
)
from jiuwen_memory.common.type_def.hierarchy_query import (
    HierarchyQuery,
    validate_expand_depth,
    validate_rollup,
)
from jiuwen_memory.retrieval.schema_temporal.model import (
    SchemaTemporalQuery,
    SchemaTemporalResult,
)

if TYPE_CHECKING:
    from jiuwen_memory.retrieval.expander import NodeKey


class ViewAnnotation(TypedDict, total=False):
    """职责视图条目标注（S11）。两档都给出全部键，没有的值为空而不省略。

    ``kind`` 是条目语义类型，``status`` 是证据状态，``discovery`` 说明它是怎么被
    纳入视图的（background / anchor / relation / semantic_candidate），``required``
    标记必需依据；``path_ids`` 指向 ``RetrievalResult.paths``，``valid_duties`` 与
    ``common`` 表达多职责下各自成立的范围。
    """

    kind: str
    status: str
    discovery: str
    required: bool
    classification_confidence: str
    evidence_refs: list[dict]
    conditions: list
    duty_ids: list[str]
    valid_duties: list[str]
    common: bool
    path_ids: list[str]


class ViewPath(TypedDict, total=False):
    """职责视图的一条路径（起点、步骤与适用职责）。"""

    path_id: str
    steps: list[dict]
    valid_duties: list[str]


class ViewGap(TypedDict, total=False):
    """职责视图的缺口：机器可读码、说明、是否阻塞与受影响条目。"""

    code: str
    message: str
    blocking: bool
    affected_item_ids: list[str]


__all__ = [
    "ChannelError",
    "ChannelEvidence",
    "DisclosureLevel",
    "ParsedQuery",
    "RecallChannel",
    "RetrievalQuery",
    "RetrievalResult",
    "SchemaTemporalRetrievalResult",
    "RetrievedItem",
    "ScoredMemoryUnit",
    "ScoredUnit",
    "TrajectoryStep",
]


class DisclosureLevel(str, Enum):
    """渐进式披露层级：按需加载、控制 token（架构 §7 ④）。"""

    L0 = "l0"  # 摘要
    L1 = "l1"  # 片段
    L2 = "l2"  # 全文
    ADAPTIVE = "adaptive"  # 自适应：按预算自动选择实际 L0/L1/L2


@dataclass
class RetrievalQuery:
    """检索请求：原始 query + 过滤条件 + 检索选项。

    不含 scope：检索范围作为显式参数贯穿 ``Retriever.retrieve`` →
    ``Recaller.recall``（query 是「找什么」，scope 是「在谁的范围内找」，
    两条轴分开传），不再随查询对象携带。
    """

    text: str = ""  # 自然语言查询
    # 标签/元数据前置过滤：树形谓词；旧 list/dict 仅在本查询对象边界兼容。
    filters: FilterExpr | None = None
    as_of: datetime | None = None  # 时间点回溯（双时间模型 valid-time）；None 表示当前
    top_k: int = 10  # 选根与最终父子返回总数上限
    disclosure: DisclosureLevel = DisclosureLevel.L0  # 结果披露层级
    max_tokens: int | None = None  # 自适应披露预算；None 表示使用 discloser 默认策略
    with_trajectory: bool = False  # 是否返回检索轨迹
    # -- 调用级 options（就近覆盖 profile/scope 配置，§13.2）；None = 用装配默认 -- #
    channels: list[RecallChannel] | None = None  # 覆盖启用的召回通道；None 用 parser 建议
    rerank: bool | None = None  # 覆盖重排开关；None 用装配默认（是否注入了 reranker）
    content_pack: bool | None = None  # 覆盖 Top-K 后置内容打包开关；None 用装配默认
    # 请求级：禁止删条（仅压缩正文，保持返回条数 = Top-K）。不进 globals；由 search
    # ``Context.extensions["content_pack_keep_count"]`` 在 API 边界写入本字段。
    content_pack_keep_count: bool = False
    include_archived: bool = False  # 当前态查询是否纳入 archived 记忆
    # Schema 属性时间线查询；None 时仅在配置开启 conditional-auto 且命中时间意图时启用。
    schema_temporal: SchemaTemporalQuery | None = None
    # 调用方自定义透传配置（源自 Context.extensions）；除内置保留键
    # ``schema_temporal`` 外，内核不解释，顺 parser 进 ParsedQuery 供扩展模块读取。
    extensions: dict[str, Any] = field(default_factory=dict)
    hierarchy_kind: HierarchyKind | None = None
    hierarchy_role: HierarchyRole | None = None
    span_start: datetime | None = None
    span_end: datetime | None = None
    expand_depth: int = 0
    defer_expansion: bool = False  # 跨空间先全局选根，再统一展开；不向公开选项暴露
    rollup: bool = False
    # 可选最近上下文，仅供支持上下文感知改写的 QueryParser 消费。
    query_context: tuple[str, ...] | None = None

    pipeline: str | None = None  # engine 白名单公开名；None 保留 profile/default 路由
    # 层级总开关的请求内快照；None 表示由检索实现按默认策略解释。
    # Request-local hierarchy switch snapshot; None leaves the default policy
    # to the retriever.
    hierarchy_policy_enabled: bool | None = None

    def __post_init__(self) -> None:
        # 查询对象边界规范化：外部兼容旧输入，内部只保留 FilterExpr | None。
        self.filters = normalize(self.filters)
        hierarchy = HierarchyQuery.from_query(self)
        validate_expand_depth(self.expand_depth, hierarchy.hierarchy_kind)
        validate_rollup(self.rollup, hierarchy.hierarchy_kind)
        self.span_start = hierarchy.span_start
        self.span_end = hierarchy.span_end
        if self.query_context is not None:
            if not isinstance(self.query_context, tuple):
                raise ValidationError("query_context must be None or a tuple of strings")
            if any(not isinstance(item, str) for item in self.query_context):
                raise ValidationError("query_context items must be strings")


@dataclass
class RetrievedItem:
    """最终结果项：三层级内容 + 融合后得分。

    ``abstract`` / ``overview`` / ``content`` 分别对应 L0 摘要 / L1 片段 / L2 全文，
    一次性加载（来自 ``unit.layers.l0`` / ``unit.layers.l1`` / ``unit.content``）。
    调用方按需取用：紧预算用 abstract，中等用 overview，全文用 content。
    ``level`` 标记本次披露的主层级（ADAPTIVE 按 max_tokens 选定）。普通检索的
    ``unit_id`` 是 MemoryUnit id；Schema Temporal 正式结果中则是稳定 Entity id。
    """

    unit_id: str = ""  # 记忆单元 id
    score: float = 0.0  # 根取融合/精排或 MaxP 分数，展开子继承根分
    abstract: str = ""  # L0 摘要（unit.layers.l0，50-100 字）
    overview: str = ""  # L1 片段（unit.layers.l1，200-500 字）
    content: str = ""  # L2 全文（unit.content）
    user_metadata: dict[str, MetadataValueType] = field(default_factory=dict)
    level: DisclosureLevel = DisclosureLevel.L0  # 本次披露主层级
    system_metadata: dict[str, MetadataValueType] = field(default_factory=dict)
    parent_id: str = ""  # 真源父节点 id；未挂父或普通查询时为空
    view: ViewAnnotation | None = None  # 职责视图条目标注；普通检索为 None


@dataclass
class TrajectoryStep:
    """检索轨迹中的一步：可观测、可调试，非黑盒（§7 ⑤）。"""

    stage: str = ""  # 阶段：parse / recall / fuse / rerank / resolve / disclose
    channel: RecallChannel | None = None  # 涉及的召回通道（非召回步为 None）
    candidate_count: int = 0  # 本步产出的候选数
    cost_ms: float = 0.0  # 本步耗时（毫秒）
    detail: dict[str, str] = field(default_factory=dict)  # 附加信息（参数/截断原因等）


@dataclass
class RetrievalResult:
    """一次检索的返回：结果项 + 可选的完整检索轨迹。"""

    items: list[RetrievedItem] = field(default_factory=list)  # 排序后的结果项
    trajectory: list[TrajectoryStep] = field(
        default_factory=list
    )  # 检索轨迹（with_trajectory 时返回）
    errors: list[ChannelError] = field(default_factory=list)  # 部分通道失败，不依赖轨迹开关
    paths: list[ViewPath] = field(default_factory=list)  # 职责视图路径；普通检索为空
    gaps: list[ViewGap] = field(default_factory=list)  # 职责视图缺口；普通检索为空
    view_meta: dict | None = None  # 职责视图元信息；普通检索为 None


@dataclass
class SchemaTemporalRetrievalResult(RetrievalResult):
    """仅在 Schema Temporal 产生结构化视图时扩展公开检索结果。"""

    schema_temporal: SchemaTemporalResult = field(kw_only=True)


@dataclass
class RollupResult:
    """稳定诊断不暴露被排除节点的身份、正文或后端异常信息。"""

    candidates: list[ScoredMemoryUnit] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    visited_count: int = 0
    admitted_count: int = 0
    boosted_count: int = 0
    # 已校验的目标父及实际边距离，供补位与逐根轨迹复用。
    recalled_parents: dict[NodeKey, tuple[NodeKey, int]] = field(default_factory=dict)

    def exclude(self, code: str) -> None:
        """单请求按首次出现顺序去重诊断码。"""
        if code not in self.issues:
            self.issues.append(code)
