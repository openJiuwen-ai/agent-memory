"""评估框架的数据契约：语料、查询样例、单例观测、指标与运行结果。

设计要点：
- **逻辑 key vs 物理 id**：数据集用稳定的 ``key`` 标识每条语料；真实 ``unit_id``
  在写入时由 ``MemoryAPI.add`` 返回后捕获。标准相关集以 ``key`` 表达，跑分前
  经 harness 的 ``key→unit_id`` 映射落到物理 id，再与召回结果比对。
- **IR 与 QA 共用一套 case**：``relevant_keys`` 服务 IR 排序指标；``expected_answer``
  服务端到端 QA 指标。二者可并存，按注入的 metric 各取所需。
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import Lock
from typing import TYPE_CHECKING
from uuid import uuid4

from jiuwen_memory.common.errors import StorageRetrievalError
from jiuwen_memory.common.type_def import FilterClause, Scope
from jiuwen_memory.common.type_def.retrieval import ChannelError
from jiuwen_memory.retrieval.types import DisclosureLevel, TrajectoryStep

if TYPE_CHECKING:
    from .checkpoint import CheckpointStore


def fresh_serial(concurrency: int, checkpoint: CheckpointStore | None) -> bool:
    return concurrency == 1 and (checkpoint is None or checkpoint.source is None)


class RunScope:
    """每轮生成独立后缀，手工指定的运行标签不参与空间归属判断。"""

    def __init__(self) -> None:
        self._claim = Lock()
        self.suffix = f"{datetime.now(UTC).astimezone():%Y%m%d-%H%M%S}-{uuid4().hex[:12]}"

    def claim(self) -> None:
        """同一标识只能绑定一次运行，避免清理时覆盖已保留的数据。"""
        if not self._claim.acquire(blocking=False):
            raise ValueError("评测必须使用新的运行空间")

    def org(self, prefix: str) -> str:
        prefix = prefix.strip()
        value = f"{prefix}-{self.suffix}"
        if not prefix or len(value) > 256:
            raise ValueError("scope_org 不能为空，拼接运行标识后不能超过 256 字符")
        return value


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


Metric = Callable[[list[CaseOutcome]], list[MetricResult]]


class DegradedRetrievalError(RuntimeError):
    """只记录失败通道，避免把后端错误正文写入评测报告。"""

    def __init__(self, channels: set[str]) -> None:
        self.channels = ",".join(sorted(channels))
        super().__init__(self.channels)


class RunState:
    """本轮独享的进度和失败记录。命中统计在启动工作线程前完成。"""

    def __init__(self, *, timing: bool = True) -> None:
        self.timing = timing
        self.retrieval_hits: set[str] = set()
        self.qa_hits: set[str] = set()
        self.qa_completed: int | None = None
        self._lock = Lock()
        self.failures: list[dict[str, str]] = []

    def fail(self, stage: str, query_id: str, error: Exception) -> None:
        kind = type(error).__name__
        logging.getLogger(__name__).error("query_id=%s stage=%s error=%s", query_id, stage, kind)
        record = {"query_id": query_id, "stage": stage, "error_type": kind}
        if isinstance(error, DegradedRetrievalError):
            record["channels"] = error.channels
        elif isinstance(error, StorageRetrievalError):
            channels = {e.channel.value for e in error.errors if isinstance(e, ChannelError)}
            if channels:
                record["channels"] = ",".join(sorted(channels))
        with self._lock:
            self.failures.append(record)

    @contextmanager
    def saving(self, stage: str, qid: str) -> Iterator[None]:
        # 序列化、指纹计算和文件写入的失败都不应丢弃已算出的结果。
        try:
            yield
        except Exception as exc:
            self.fail("save_" + stage, qid, exc)


@dataclass(frozen=True)
class RunOptions:
    """一次评测运行的附加编排选项（断点存储、自动审计、清理开关、命名空间与状态）。"""

    checkpoint: CheckpointStore | None = None
    auto_artifacts: bool = False
    cleanup_after_run: bool = False
    namespace: RunScope | None = None
    state: RunState | None = None


@dataclass
class RunResult:
    """一次评测运行的完整产物：指标汇总 + 逐 case 观测 + 装配摘要。"""

    dataset: str
    n_queries: int
    metrics: list[MetricResult] = field(default_factory=list)
    per_case: list[CaseOutcome] = field(default_factory=list)
    config_summary: dict[str, str] = field(default_factory=dict)
    state: RunState = field(default_factory=RunState)
    requested: int | None = None
    cleanup: dict[str, str | int | bool] = field(default_factory=dict)
    artifacts_enabled: bool = False

    @property
    def failures(self) -> list[dict[str, str]]:
        return sorted(self.state.failures, key=lambda f: (f["query_id"], f["stage"]))

    def summary(self) -> dict:
        failures = self.state.failures
        requested = self.n_queries if self.requested is None else self.requested
        failed = {f["query_id"] for f in failures if f["stage"] in ("retrieval", "qa")}
        completed = len({outcome.query_id for outcome in self.per_case} - failed)
        status = "success"
        if failures or self.cleanup.get("status") == "failed" or completed != requested:
            status = "partial" if completed else "failed"
        return {
            "status": status,
            "requested": requested,
            "completed": completed,
            "failed": requested - completed,
            "retrieval_completed": self.n_queries,
            "retrieval_hits": len(self.state.retrieval_hits),
            "qa_completed": self.state.qa_completed,
            "performance_metrics_enabled": self.state.timing,
            "qa_hits": len(self.state.qa_hits),
            "save_failures": sum(f["stage"].startswith("save_") for f in failures),
        }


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
