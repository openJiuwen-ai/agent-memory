"""LongMemEval 端到端 QA 答案级指标——需注入 judge。

链路：检索结果（``CaseOutcome.contents``）作为证据 → 由 ``judge`` 给出 [0,1] 正确分
（典型实现：用 LLM 从证据合成答案，再 LLM-as-judge 与 ``expected_answer`` 比对）。

**骨架**：judge 是可插拔回调，未注入时本指标跳过（``skipped=1``），不阻塞 IR 层评测。
公开基准接入时，把对应数据集的 judge prompt 实现成一个 :data:`JudgeFn` 注入即可。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from typing import Protocol, TypeGuard, runtime_checkable

from evaluation.longmemeval.checkpoint import CheckpointStore
from evaluation.longmemeval.runtime import ordered_map
from evaluation.longmemeval.types import CaseOutcome, MetricResult, RunState

# (query_text, expected_answer, retrieved_contents, meta) -> 正确分 [0,1]
# meta 透传 QueryCase.metadata（如 question_date 供时序题、question_type、abstention）。
JudgeFn = Callable[[str, str, Sequence[str], Mapping[str, object]], float]

# 同一客户端会被多题并发调用，审计失败按当前任务归属，不修改共享客户端。
_audit_context: ContextVar[tuple[RunState, str] | None] = ContextVar("qa_audit", default=None)


def saving_client_audit():
    context = _audit_context.get()
    if context is None:
        return nullcontext()
    errors, query_id = context
    return errors.saving("client_audit", query_id)


@runtime_checkable
class RecordJudge(Protocol):
    """返回完整判分记录。只有显式声明非空字符串 checkpoint_id 的实现可复用断点。"""

    def evaluate(
        self, query: str, expected: str, contexts: Sequence[str], meta: Mapping[str, object]
    ) -> dict:
        """返回包含 query_id 和各个 cutoff 分数的判分记录。"""


def _primary(outcome: CaseOutcome) -> int:
    return int(outcome.metadata.get("answer_cutoff", len(outcome.contents)))


def _validated_scores(raw: Mapping, primary: int) -> dict[int, float]:
    if not isinstance(raw, Mapping) or primary not in raw:
        raise ValueError("判分结果缺少主 cutoff")
    scores = {}
    for cutoff, score in raw.items():
        if not isinstance(cutoff, int) or isinstance(cutoff, bool) or cutoff < 0:
            raise ValueError("判分 cutoff 无效")
        if not isinstance(score, (int, float)) or isinstance(score, bool) or not 0 <= score <= 1:
            raise ValueError("判分分数无效")
        scores[cutoff] = float(score)
    return scores


def _record_scores(record: dict, *, outcome: CaseOutcome, judge: RecordJudge) -> dict[int, float]:
    primary = _primary(outcome)
    expected = {
        key.strip()
        for key in str(outcome.metadata.get("answer_cutoffs", primary)).split(",")
        if key.strip()
    }
    expected.add(str(primary))
    cutoffs = record.get("cutoffs")
    if record.get("query_id") != outcome.query_id or not isinstance(cutoffs, dict):
        raise ValueError("判分记录与题目不匹配")
    if cutoffs.keys() != expected:
        raise ValueError("判分记录的 cutoff 集合不匹配")
    scores = {int(key): item["score"] for key, item in cutoffs.items()}
    validated = _validated_scores(scores, primary)
    check = getattr(judge, "validate_record", None)
    if callable(check):
        check(record, _metadata(outcome))
    return validated


@dataclass(frozen=True)
class QAMetric:
    """保存判分配置，命中记录和错误仅属于一次调用。"""

    judge: JudgeFn | RecordJudge | None
    concurrency: int = 1

    def __call__(self, outcomes: list[CaseOutcome]) -> list[MetricResult]:
        return self.prepare(outcomes, None, RunState())(outcomes)

    def prepare(
        self, restored: Iterable[CaseOutcome], store: CheckpointStore | None, state: RunState
    ):
        self._publish([])
        judge = self.judge
        judge_id = getattr(judge, "checkpoint_id", None)
        if not isinstance(judge_id, str) or not judge_id.strip() or not _uses_records(judge):
            store = None
        cached = {}
        if store and store.source:
            for outcome in restored:
                if not outcome.expected_answer:
                    continue
                read = partial(_record_scores, outcome=outcome, judge=judge)
                hit = store.load_qa(outcome, judge_id, read)
                if hit is not None:
                    record, scores = hit
                    store.save_qa(outcome, record, judge_id)
                    cached[outcome.query_id] = (outcome, scores, record)

        def score(outcome: CaseOutcome):
            if outcome.query_id in cached:
                return cached[outcome.query_id]
            token = _audit_context.set((state, outcome.query_id))
            try:
                scores, record = _evaluate(outcome, judge)
                if store and record is not None:
                    store.save_qa(outcome, record, judge_id)
                return outcome, scores, record
            except Exception as exc:
                state.fail("qa", outcome.query_id, exc)
                return None
            finally:
                _audit_context.reset(token)

        state.qa_completed = 0 if judge is not None else None
        return partial(self.aggregate, score=score, state=state)

    def _publish(self, records: list[dict]) -> None:
        publish = getattr(self.judge, "set_records", None)
        if callable(publish) and _uses_records(self.judge):
            publish(records)

    def aggregate(
        self, outcomes: list[CaseOutcome], *, score, state: RunState
    ) -> list[MetricResult]:
        graded = [case for case in outcomes if case.expected_answer]
        if self.judge is None:
            detail = {"skipped": 1.0, "reason": 0.0, "qa_cases": float(len(graded))}
            return [MetricResult("qa_accuracy", 0.0, detail)]
        attempts = ordered_map(score, graded, self.concurrency, "qa-eval")
        successful = [item for item in attempts if item is not None]
        state.qa_completed = len(successful)
        self._publish([record for _, _, record in successful])
        if not graded:
            return [MetricResult("qa_accuracy", 0.0, {"qa_cases": 0.0})]
        if not successful:
            return []
        scored = [(outcome, scores) for outcome, scores, _ in successful]
        primary_scored = [(case, scores[_primary(case)]) for case, scores in scored]
        results = [_accuracy("qa_accuracy", primary_scored)]
        for cutoff in sorted({key for _, scores in scored for key in scores}):
            selected = [(case, scores[cutoff]) for case, scores in scored if cutoff in scores]
            results.append(_accuracy(f"qa_accuracy@{cutoff}", selected))
        return results


def qa_accuracy(
    judge: JudgeFn | RecordJudge | None = None,
    concurrency: int = 1,
) -> QAMetric:
    """构造可直接调用或交给 Runner 执行的 QA 指标。断点写入统一由 Runner.run 持锁编排。"""
    return QAMetric(judge, concurrency)


def _uses_records(judge: JudgeFn | RecordJudge | None) -> TypeGuard[RecordJudge]:
    return isinstance(judge, RecordJudge) and getattr(judge, "supports_records", True)


def _metadata(outcome: CaseOutcome) -> dict:
    return {
        **outcome.metadata,
        "query_id": outcome.query_id,
        "context_dates": outcome.context_dates,
        "context_message_dates": outcome.context_message_dates,
        "context_event_dates": outcome.context_event_dates,
    }


def _evaluate(outcome: CaseOutcome, judge: JudgeFn | RecordJudge):
    inputs = (outcome.query_text, outcome.expected_answer, outcome.contents, _metadata(outcome))
    if _uses_records(judge):
        record = judge.evaluate(*inputs)
        return _record_scores(record, outcome=outcome, judge=judge), record

    # 兼容仅返回分数的回调，不虚构可复用的判分记录。
    score_cutoffs = getattr(judge, "score_cutoffs", None)
    primary = _primary(outcome)
    if callable(score_cutoffs):
        scores = score_cutoffs(*inputs)
    elif callable(judge):
        scores = {primary: judge(*inputs)}
    else:
        raise TypeError("判分器未提供可用的判分方法")
    return _validated_scores(scores, primary), None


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
