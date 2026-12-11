# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Storage 与 Retrieval 共用的检索数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Generic, Protocol, TypeVar

from .feature import Entity
from .filter import FilterExpr
from .hierarchy import HierarchyKind, HierarchyRole
from .memory import MemoryUnit


class RecallChannel(str, Enum):
    """逻辑召回通道；物理分层索引不新增通道。

    ``SPACE`` 不是召回通道，是跨空间检索里「某个空间整体召回失败」的标记位：该失败不属于
    任何一个通道，而 :class:`ChannelError` 是结果对象上唯一的结构化错误载体。它只出现在
    ``RetrievalResult.errors`` 里，不进候选与融合。
    """

    DOCUMENT = "document"
    KEYWORD = "keyword"
    VECTOR = "vector"
    ENTITY = "entity"
    GRAPH = "graph"
    TEMPORAL = "temporal"
    SPACE = "space"
    HIERARCHY = "hierarchy"  # 结构遍历诊断，不参与召回融合
    # QMD 共识召回（multi-channel 独立外部路线）。
    # QMD consensus recall (independent external multi-channel route).
    QMD = "qmd"


@dataclass
class ChannelEvidence:
    """单条结果在某召回通道内的融合证据。"""

    channel: RecallChannel = RecallChannel.VECTOR
    rank: int = 0
    score: float = 0.0
    weight: float = 1.0
    contribution: float = 0.0


@dataclass
class ParsedQuery:
    """QueryParser 产出的跨层结构化查询。"""

    raw: str = ""
    rewritten: str = ""
    intent: str = ""
    tokens: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    entities: list[Entity] = field(default_factory=list)
    vector: list[float] = field(default_factory=list)
    scalar_filters: FilterExpr | None = None
    recheck_filters: FilterExpr | None = None
    as_of: datetime | None = None
    time_from: datetime | None = None
    time_to: datetime | None = None
    channels: list[RecallChannel] = field(default_factory=list)
    include_archived: bool = False
    extensions: dict[str, Any] = field(default_factory=dict)
    hierarchy_kind: HierarchyKind | None = None
    hierarchy_role: HierarchyRole | None = None
    span_start: datetime | None = None
    span_end: datetime | None = None
    rewrite_status: str = "off"  # off / used / fallback / no_intent
    rewrite_fallback_reason: str = ""  # 仅 fallback 状态有值
    # 层级策略开关快照；仅由需要区分平库与树扩展的检索器读取。
    # Hierarchy policy snapshot, read only by retrievers that distinguish
    # flat and tree behavior.
    hierarchy_policy_enabled: bool | None = None


@dataclass
class ScoredUnit:
    """尚未物化的召回候选。"""

    unit_id: str = ""
    score: float = 0.0
    channel: RecallChannel = RecallChannel.VECTOR
    evidence: list[ChannelEvidence] = field(default_factory=list)
    # 产生该候选的 QMD/树路线根 ID，按首次出现顺序去重。
    # QMD/tree route root IDs that produced this candidate, deduplicated in
    # first-seen order.
    route_roots: tuple[str, ...] = ()


@dataclass
class ScoredMemoryUnit:
    """已取得 MemoryUnit、仍保留召回上下文的候选。"""

    unit: MemoryUnit = field(default_factory=MemoryUnit)
    score: float = 0.0
    channel: RecallChannel = RecallChannel.VECTOR
    evidence: list[ChannelEvidence] = field(default_factory=list)
    # 物化时保留路线根，供请求局部 parent 特征使用。
    # Route roots retained through materialization for request-local parent
    # features.
    route_roots: tuple[str, ...] = ()

    @property
    def unit_id(self) -> str:
        return self.unit.id


ScoredCandidate = ScoredUnit | ScoredMemoryUnit


CandidateT = TypeVar("CandidateT", ScoredUnit, ScoredMemoryUnit)


@dataclass
class RecallBatch(Generic[CandidateT]):
    """一个物理召回入口的候选，source 可区分同通道的分层索引。"""

    channel: RecallChannel
    source: str
    candidates: list[CandidateT] = field(default_factory=list)


@dataclass
class ChannelError:
    """单个物理召回入口的结构化错误。"""

    channel: RecallChannel
    source: str
    error_type: str
    message: str


@dataclass
class RecallResult(Generic[CandidateT]):
    """允许部分成功的分入口召回结果。"""

    batches: list[RecallBatch[CandidateT]] = field(default_factory=list)
    errors: list[ChannelError] = field(default_factory=list)


@dataclass
class RankedStorageResult:
    """Storage 内完成 Fuser 后的物化候选。"""

    candidates: list[ScoredMemoryUnit] = field(default_factory=list)
    errors: list[ChannelError] = field(default_factory=list)


class RetrievalPipeline(str, Enum):
    """Storage 全局稳定的首选检索路径。"""

    RECALL_GET_RANK = "recall_get_rank"
    RECALL_AND_GET_RANK = "recall_and_get_rank"
    RETRIEVE = "retrieve"


class CandidateFuser(Protocol):
    """Storage.retrieve 依赖的最小 Fuser 协议。"""

    def fuse(
        self, query: ParsedQuery, candidates: list[list[ScoredMemoryUnit]]
    ) -> list[ScoredMemoryUnit]:
        ...
