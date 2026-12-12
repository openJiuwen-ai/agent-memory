"""评估框架的数据契约：语料、查询样例、单例观测、指标与运行结果。

设计要点：
- **逻辑 key vs 物理 id**：数据集用稳定的 ``key`` 标识每条语料；真实 ``unit_id``
  在写入时由 ``MemoryAPI.add`` 返回后捕获。标准相关集以 ``key`` 表达，跑分前
  经 harness 的 ``key→unit_id`` 映射落到物理 id，再与召回结果比对。
- **IR 与 QA 共用一套 case**：``relevant_keys`` 服务 IR 排序指标；``expected_answer``
  服务端到端 QA 指标。二者可并存，按注入的 metric 各取所需。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from jiuwen_memory.common.type_def import FilterClause, Scope
from jiuwen_memory.retrieval.types import DisclosureLevel, TrajectoryStep


@dataclass
class MemorySeed:
    """一条待写入语料：数据集内稳定 ``key`` + 写入内容与元信息。"""

    key: str  # 数据集内稳定标识（相关性标注用它表达相关性，不是物理 unit_id）
    content: str
    scope: Scope
    tags: list[str] = field(default_factory=list)
    metadata: dict[str, str] = field(default_factory=dict)
    occurred_at: datetime | None = None


@dataclass
class QueryCase:
    """一个查询样例：query + 评测标注（IR 相关 key 集 / QA 参考答案）+ 检索选项。"""

    query_id: str
    text: str
    scope: Scope
    relevant_keys: set[str] = field(default_factory=set)  # IR 相关性标注：相关语料的 key
    # 逻辑证据源 -> 组成该源的 seed keys。LongMemEval 用 answer_session_id 作源边界，
    # 避免把一个 session 内的多个 turn 重复计数。
    relevant_source_keys: dict[str, set[str]] = field(default_factory=dict)
    expected_answer: str = ""  # QA 参考答案（端到端用，可空）
    filters: list[FilterClause] = field(default_factory=list)
    as_of: datetime | None = None
    top_k: int = 10
    disclosure: DisclosureLevel = DisclosureLevel.L0
    # 题目标签，用于分桶统计。
    metadata: dict[str, str] = field(default_factory=dict)


@dataclass
class CaseOutcome:
    """单个 query 跑完后的原始观测，供各 metric 打分（不含打分逻辑）。"""

    query_id: str
    query_text: str
    ranked_unit_ids: list[str]  # search 返回的有序 unit_id
    relevant_unit_ids: set[str]  # relevant_keys 经 key→id 映射后的物理 id 集
    contents: list[str]  # 返回项内容（QA 合成 / token 估算用）
    context_dates: list[str]  # 与 contents 对齐的消息时间（缺失时使用事件时间；ISO 8601）
    trajectory: list[TrajectoryStep]  # list[TrajectoryStep]：阶段耗时/候选数/降级
    context_message_dates: list[str] = field(default_factory=list)  # PR197 t_message
    context_event_dates: list[str] = field(default_factory=list)  # PR197 t_event
    # Primary user-facing retrieval latency: wall time from immediately before
    # the public MemoryAPI search call until that call returns. It
    # excludes only evaluator-side temporal inspect plus Answer/Judge.
    memory_retrieval_e2e_wall_ms: float = 0.0
    # Internal diagnostic: the single PipelineRetriever -> storage.recall call.
    storage_recall_wall_ms: float = 0.0
    expected_answer: str = ""
    metadata: dict[str, str] = field(default_factory=dict)  # 透传自 QueryCase（如 category）
    # Preserve the logical evidence-source boundary. One source may produce many
    # derived MemoryUnits, and source-level recall should count it only once.
    relevant_key_unit_ids: dict[str, list[str]] = field(default_factory=dict)
    source_scope_org: str = ""


@dataclass
class MetricResult:
    """单个指标的聚合值 + 可选明细（如分阶段、graded 样本数）。"""

    name: str
    value: float
    detail: dict[str, float] = field(default_factory=dict)


@dataclass
class RunResult:
    """一次评测运行的完整产物：指标汇总 + 逐 case 观测 + 装配摘要。"""

    dataset: str
    n_queries: int
    metrics: list[MetricResult] = field(default_factory=list)
    per_case: list[CaseOutcome] = field(default_factory=list)
    config_summary: dict[str, str] = field(default_factory=dict)
    failures: list[dict[str, str]] = field(default_factory=list)
    cleanup: dict[str, str | int | bool] = field(default_factory=dict)
    artifacts_enabled: bool = False


class Dataset(ABC):
    """评测数据集契约：产出待写入语料与查询样例。

    Benchmark 适配器实现本接口，把原生格式归一到 ``MemorySeed`` / ``QueryCase``，
    使 harness/runner 与具体数据集解耦。
    """

    name: str = "dataset"

    @abstractmethod
    def seeds(self) -> Sequence[MemorySeed]:
        """返回需写入记忆系统的全部语料。"""

    @abstractmethod
    def queries(self) -> Sequence[QueryCase]:
        """返回全部查询样例（含评测标注）。"""
