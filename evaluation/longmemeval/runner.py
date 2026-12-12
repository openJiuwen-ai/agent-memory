"""Runner——把数据集、采集与指标串起来，产出一次评测运行结果。

``Metric`` 是「一批观测 → 一组指标」的可调用：IR 套件、性能套件、QA judge 都按此
签名注入，Runner 不感知具体指标。对比不同 Config（如 ``rrf`` vs ``weighted_rrf``、
``truncating`` vs ``structured``）只需用不同 config 各跑一次。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from pathlib import Path

from jiuwen_memory.config.config import Config
from jiuwen_memory.config.defaults import default_context

from .checkpoint import CheckpointStore
from .harness import EvalHarness
from .types import CaseOutcome, Dataset, MetricResult, RunResult

# 指标 = 「全体观测 → 一组聚合指标」。无状态、可组合。
Metric = Callable[[list[CaseOutcome]], list[MetricResult]]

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
        checkpoint: CheckpointStore | None = None,
        *,
        auto_artifacts: bool = False,
        cleanup_after_run: bool = False,
    ) -> RunResult:
        failures = checkpoint.errors.failures if checkpoint else []
        queries = dataset.queries()
        restored: dict[str, CaseOutcome] = {}
        if checkpoint and checkpoint.source:
            if artifact_dir:
                raise ValueError("--artifact-dir cannot be combined with --resume-from")
            for case in queries:
                cached = checkpoint.load_retrieval(case)
                if cached is not None:
                    restored[case.query_id] = cached
        with ExitStack() as runtime:
            harness = None
            if not restored or len(restored) < len(queries):
                harness = EvalHarness(
                    config=config,
                    artifact_dir=artifact_dir,
                    auto_artifacts=auto_artifacts,
                    concurrency=concurrency,
                    checkpoint=checkpoint,
                )
                runtime.callback(harness.close)

            if checkpoint:
                checkpoint.begin(restored.values())

            if harness is None:
                outcomes = list(restored.values())
            else:
                outcomes = harness.evaluate(dataset, restored=restored)
                failures = harness.failures
                if not cleanup_after_run:
                    runtime.close()

            results: list[MetricResult] = []
            if outcomes:
                for metric in self._metrics:
                    results.extend(metric(outcomes))
            cleanup = _cleanup(harness, cleanup_after_run)
        return RunResult(
            dataset=dataset.name,
            n_queries=len(outcomes),
            metrics=results,
            per_case=outcomes,
            cleanup=cleanup,
            artifacts_enabled=harness is not None and harness.artifacts_enabled,
            config_summary=_summarize(config),
            failures=sorted(failures, key=lambda f: (f["query_id"], f["stage"])),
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
