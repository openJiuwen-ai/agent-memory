"""Runner 先恢复检索与 QA，再采集缺失题目，按数据集顺序聚合本轮结果。"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

from jiuwen_memory.config.config import Config
from jiuwen_memory.config.defaults import default_context

from .harness import EvalHarness
from .metrics.perf_metrics import measure_performance
from .metrics.qa_metrics import QAMetric
from .types import (
    CaseOutcome,
    Dataset,
    Metric,
    RunOptions,
    RunResult,
    RunScope,
    RunState,
    fresh_serial,
)

# 报告摘要字段 → 新两级配置的取值口径：
#   *_backend：对应 producer 顶层命名空间下 default 实例的 target；
#   *_enabled：globals 跨切面开关。
_BACKEND_KEYS = {"fuser_backend": "fuser", "discloser_backend": "discloser"}
_GLOBAL_KEYS = (
    "rerank_enabled",
    "vector_enabled",
    "graph_enabled",
    "layers_index_enabled",
    "embedder_dim",
    "chunk_size",
)


class Runner:
    """编排一次评测：装配 → 采集 → 逐指标聚合。"""

    def __init__(self, metrics: Sequence[Metric]) -> None:
        self._metrics = list(metrics)

    def run(
        self,
        dataset: Dataset,
        config: Config | None = None,
        concurrency: int = 1,
        artifact_dir: str | Path | None = None,
        *,
        options: RunOptions | None = None,
    ) -> RunResult:
        if concurrency < 1:
            raise ValueError("concurrency must be positive")
        opts = options or RunOptions()
        checkpoint = opts.checkpoint
        state = RunState(timing=fresh_serial(concurrency, checkpoint))
        queries = list(dataset.queries())
        EvalHarness.validate_queries(
            queries, concurrency=concurrency, artifact_dir=artifact_dir, checkpoint=checkpoint
        )
        with ExitStack() as output, ExitStack() as runtime:
            restored: dict[str, CaseOutcome] = {}
            namespace = opts.namespace
            if checkpoint:
                namespace = namespace or RunScope()
                checkpoint.reserve(output, artifact_dir, namespace.org(queries[0].scope.org))
                checkpoint.state = state
                restored = checkpoint.restore(queries)
            elif opts.cleanup_after_run:
                namespace = namespace or RunScope()
            harness = None
            if len(restored) < len(queries):
                harness = EvalHarness(
                    config=config,
                    artifact_dir=artifact_dir,
                    concurrency=concurrency,
                    options=replace(opts, namespace=namespace, state=state),
                )
                runtime.callback(harness.close)

            if checkpoint:
                checkpoint.begin(restored.values())
            metrics = []
            for metric in self._metrics:
                if isinstance(metric, QAMetric):
                    metric = metric.prepare(restored.values(), checkpoint, state)
                elif metric is measure_performance and not state.timing:
                    continue
                metrics.append(metric)

            try:
                if harness is None:
                    outcomes = list(restored.values())
                else:
                    outcomes = harness.evaluate(dataset, restored=restored, queries=queries)
                    if not opts.cleanup_after_run:
                        runtime.close()

                results = []
                if outcomes:
                    for metric in metrics:
                        results.extend(metric(outcomes))
            finally:
                cleanup = _cleanup(harness, opts.cleanup_after_run)
        return RunResult(
            dataset=dataset.name,
            n_queries=len(outcomes),
            metrics=results,
            per_case=outcomes,
            cleanup=cleanup,
            artifacts_enabled=harness is not None and harness.artifacts_enabled,
            config_summary=_summarize(config),
            state=state,
            requested=len(queries),
        )


def _cleanup(harness: EvalHarness | None, requested: bool) -> dict[str, str | int | bool]:
    if not requested:
        return {"requested": False, "status": "retained"}
    if harness is None:
        return {"requested": True, "status": "skipped", "scopes": 0, "memory_units": 0}
    try:
        return {"requested": True, "status": "purged", **harness.purge_run_data()}
    except Exception as exc:
        logging.getLogger(__name__).error("评测数据清理失败: %s", type(exc).__name__)
        return {"requested": True, "status": "failed", "error_type": type(exc).__name__}


def _summarize(config: Config | None) -> dict[str, str]:
    """报告用的配置摘要：与 build_kernel 同口径，把用户配置合并覆盖到内置默认之上读「生效值」。

    故无 ``--fuser`` 时也会如实显示生效的默认（fuser_backend=rrf / discloser_backend=truncating），
    给了覆盖则显示覆盖后的实现名——供后续对比实验与 CI 留档准确比对。
    """
    cfg = config or Config()
    ctx = default_context()
    if not cfg.is_empty():
        ctx = ctx.merged(cfg.context())  # 不传 known_top_names：仅摘要、不做顶层名校验
    summary: dict[str, str] = {}
    for report_key, top in _BACKEND_KEYS.items():
        inst = ctx.namespaces.get(top, {}).get("default")
        summary[report_key] = inst.target if inst is not None else ""
    for key in _GLOBAL_KEYS:
        summary[key] = str(ctx.globals.get(key, ""))
    return summary
