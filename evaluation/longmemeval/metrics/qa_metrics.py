"""LongMemEval 端到端 QA 答案级指标——需注入 judge。

链路：检索结果（``CaseOutcome.contents``）作为证据 → 由 ``judge`` 给出 [0,1] 正确分
（典型实现：用 LLM 从证据合成答案，再 LLM-as-judge 与 ``expected_answer`` 比对）。

**骨架**：judge 是可插拔回调，未注入时本指标跳过（``skipped=1``），不阻塞 IR 层评测。
公开基准接入时，把对应数据集的 judge prompt 实现成一个 :data:`JudgeFn` 注入即可。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor

from evaluation.longmemeval.checkpoint import CheckpointStore
from evaluation.longmemeval.metrics.llm_judge import LLMJudge
from evaluation.longmemeval.types import CaseOutcome, MetricResult

# (query_text, expected_answer, retrieved_contents, meta) -> 正确分 [0,1]
# meta 透传 QueryCase.metadata（如 question_date 供时序题、question_type、abstention）。
JudgeFn = Callable[[str, str, Sequence[str], Mapping[str, object]], float]


def qa_accuracy(
    judge: JudgeFn | None = None,
    concurrency: int = 1,
    checkpoint: CheckpointStore | None = None,
):
    """构造端到端 QA 准确率指标（一个 :data:`evaluation.longmemeval.runner.Metric`）。

    仅对带 ``expected_answer`` 的 case 计分；judge 缺省（None）则标记 skipped。
    """

    def _metric(outcomes: list[CaseOutcome]) -> list[MetricResult]:
        graded = [outcome for outcome in outcomes if outcome.expected_answer]
        if judge is None:
            return [
                MetricResult(
                    "qa_accuracy",
                    0.0,
                    {"skipped": 1.0, "reason": 0.0, "qa_cases": float(len(graded))},
                )
            ]
        if not graded:
            return [MetricResult("qa_accuracy", 0.0, {"qa_cases": 0.0})]

        def _score(outcome):
            try:
                return _evaluate(outcome, judge, checkpoint)
            except Exception as exc:
                if checkpoint is None:
                    raise
                checkpoint.errors.fail("qa", outcome.query_id, exc)
                return None

        if concurrency <= 0:
            raise ValueError(f"QA concurrency must be positive, got {concurrency}")
        if concurrency == 1:
            attempts = [_score(outcome) for outcome in graded]
        else:
            with ThreadPoolExecutor(
                max_workers=concurrency,
                thread_name_prefix="qa-eval",
            ) as executor:
                attempts = list(executor.map(_score, graded))
        successful = [item for item in attempts if item is not None]
        if isinstance(judge, LLMJudge):
            judge.set_records([record for _, _, record in successful])
        if not successful:
            return []
        scored = [(outcome, scores) for outcome, scores, _ in successful]

        primary_scored = [
            (
                outcome,
                scores[int(outcome.metadata.get("answer_cutoff", len(outcome.contents)))],
            )
            for outcome, scores in scored
        ]
        results = [_accuracy("qa_accuracy", primary_scored)]
        for cutoff in sorted({key for _, scores in scored for key in scores}):
            selected = [(case, scores[cutoff]) for case, scores in scored if cutoff in scores]
            results.append(_accuracy(f"qa_accuracy@{cutoff}", selected))
        return results

    return _metric


def _evaluate(outcome: CaseOutcome, judge: JudgeFn, checkpoint: CheckpointStore | None):
    metadata = {
        **outcome.metadata,
        "context_dates": outcome.context_dates,
        "context_message_dates": outcome.context_message_dates,
        "context_event_dates": outcome.context_event_dates,
    }
    inputs = (outcome.query_text, outcome.expected_answer, outcome.contents, metadata)
    if isinstance(judge, LLMJudge):
        record = checkpoint.load_qa(outcome) if checkpoint else None
        if record is None:
            record = judge.evaluate(*inputs)
        if checkpoint:
            checkpoint.save_qa(outcome, record)
        scores = {int(k): v["score"] for k, v in record["cutoffs"].items()}
        return outcome, scores, record

    # 自定义判分回调只返回分数，不生成 LLMJudge 的断点记录。
    score_cutoffs = getattr(judge, "score_cutoffs", None)
    if callable(score_cutoffs):
        return outcome, score_cutoffs(*inputs), None
    primary = int(outcome.metadata.get("answer_cutoff", len(outcome.contents)))
    return outcome, {primary: judge(*inputs)}, None


def _accuracy(name: str, scored: list[tuple[CaseOutcome, float]]) -> MetricResult:
    detail = {"qa_cases": float(len(scored)), **_by_bucket(scored)}
    return MetricResult(name, sum(score for _, score in scored) / len(scored), detail)


def _by_bucket(scored) -> dict:
    """按 ``metadata['bucket']`` 分桶计算各 question_type 的准确率。"""
    totals: dict[str, list] = {}
    for outcome, score in scored:
        label = outcome.metadata.get("bucket", "")
        if not label:
            continue
        acc = totals.setdefault(label, [0.0, 0])
        acc[0] += score
        acc[1] += 1
    return {f"acc:{label}": s / n for label, (s, n) in totals.items() if n}
