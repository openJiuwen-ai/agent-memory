"""评测指标：组件级 IR（确定性）+ 性能（吃检索轨迹）+ 端到端 QA（需 judge）。"""

from __future__ import annotations

from ..types import Metric
from .ir_metrics import ir_metrics
from .llm_judge import LLMJudge, openai_chat
from .perf_metrics import perf_metrics
from .qa_metrics import JudgeFn, RecordJudge, qa_accuracy

__all__ = [
    "build_metric_suite",
    "ir_metrics",
    "perf_metrics",
    "qa_accuracy",
    "RecordJudge",
    "LLMJudge",
    "openai_chat",
]


def build_metric_suite(
    *,
    concurrency: int,
    judge: JudgeFn | RecordJudge | None = None,
) -> list[Metric]:
    if concurrency <= 0:
        raise ValueError("concurrency must be positive")
    metrics = [ir_metrics(ks=(10, 40, 50))]
    if concurrency == 1:
        metrics.append(perf_metrics())
    metrics.append(qa_accuracy(judge, concurrency))
    return metrics
