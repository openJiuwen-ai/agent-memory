# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""按运行方式选择 LongMemEval 的聚合指标。"""

from ..checkpoint import CheckpointStore
from ..runner import Metric
from .ir_metrics import ir_metrics
from .llm_judge import LLMJudge
from .perf_metrics import perf_metrics
from .qa_metrics import qa_accuracy


def build_metric_suite(
    *, concurrency: int, judge: LLMJudge | None = None, checkpoint: CheckpointStore | None = None
) -> list[Metric]:
    if concurrency <= 0:
        raise ValueError("concurrency must be positive")
    metrics = [ir_metrics(ks=(10, 40, 50))]
    if concurrency == 1 and (checkpoint is None or checkpoint.source is None):
        metrics.append(perf_metrics())
    metrics.append(qa_accuracy(judge, concurrency, checkpoint))
    return metrics
