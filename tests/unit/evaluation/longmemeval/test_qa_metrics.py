# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""判分记录协议与旧回调的兼容性。"""

from contextlib import ExitStack
from dataclasses import replace
from types import SimpleNamespace

import pytest

from evaluation.longmemeval.checkpoint import CheckpointStore
from evaluation.longmemeval.metrics import LLMJudge, qa_accuracy
from evaluation.longmemeval.types import CaseOutcome, QueryCase, RunState
from jiuwen_memory.api import Scope

pytestmark = pytest.mark.unit


@pytest.fixture(name="outcome")
def make_outcome():
    return CaseOutcome(
        "q",
        "question",
        [],
        set(),
        [],
        [],
        [],
        expected_answer="gold",
        metadata={"answer_cutoff": "1", "answer_cutoffs": "1,2"},
        source_scope_org="old",
    )


@pytest.mark.parametrize("identity", ["third-party-v1", None, "", "  ", 123])
def test_record_judge_can_resume_without_inheriting_llm_judge(outcome, tmp_path, identity):
    calls = []

    class ThirdParty:
        def __init__(self, threshold):
            self.threshold = threshold
            if identity is not None:
                self.checkpoint_id = identity
            self.records = []

        def evaluate(self, query, expected, contexts, meta):
            calls.append(query)
            return {
                "query_id": meta["query_id"],
                "cutoffs": {"1": {"score": float(0.8 >= self.threshold)}, "2": {"score": 1}},
            }

        def set_records(self, records):
            self.records = records

    def store(label, source=None):
        return CheckpointStore(
            tmp_path / label,
            source,
            run_id=label,
            scope_org=label,
            query_ids=["q"],
            retrieval="r",
            qa="qa",
        )

    first = store("first")
    judge = ThirdParty(0.6)
    with ExitStack() as stack:
        first.reserve(stack, None, "first")
        first.save_retrieval(outcome)
        expected = qa_accuracy(judge).prepare([outcome], first, first.state)([outcome])
    assert expected[0].value == 1
    resumable = identity == "third-party-v1"
    assert (tmp_path / "first/checkpoints/qa").exists() == resumable
    case = QueryCase(
        "q",
        "question",
        Scope(org="new", user="q"),
        expected_answer="gold",
        metadata=outcome.metadata,
    )
    for label, threshold in [("same", 0.6), ("different", 0.9)]:
        next_run = store(label, tmp_path / "first")
        with ExitStack() as stack:
            next_run.reserve(stack, None, label)
            restored = next_run.load_retrieval(case)
            assert restored is not None
            other = ThirdParty(threshold)
            if resumable and label == "different":
                other.checkpoint_id = "third-party-v2"
            actual = qa_accuracy(other, concurrency=2).prepare(
                [restored], next_run, next_run.state
            )([restored])
        assert actual[0].value == float(label == "same")
        assert (judge.records == other.records) == (label == "same")
        assert next_run.state.qa_hits == ({"q"} if resumable and label == "same" else set())
    assert calls == ["question"] * (2 if resumable else 3)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1, 1.1, True, "0.5", None])
@pytest.mark.parametrize("mode", ["single", "cutoffs"])
def test_invalid_callback_only_fails_its_question(outcome, mode, bad):
    def judge(query, *args):
        if mode == "single":
            return bad if query == "bad" else 0.5
        if query == "bad":
            return {2: 1} if bad is None else {1: 1, 2: bad}
        return {1: 0.5, 2: 1}

    callback = SimpleNamespace(score_cutoffs=judge) if mode == "cutoffs" else judge
    state = RunState()
    cases = [replace(outcome, query_id="bad", query_text="bad"), outcome]
    result = qa_accuracy(callback, concurrency=2).prepare(cases, None, state)(cases)
    assert result[0].value == 0.5 and result[0].detail["qa_cases"] == 1
    assert state.failures == [{"query_id": "bad", "stage": "qa", "error_type": "ValueError"}]
    assert qa_accuracy(callback)(cases) == result


def test_legacy_score_override_and_simple_callable(outcome):
    class CustomJudge(LLMJudge):
        def score_cutoffs(self, *args):
            return {1: 0.25, 2: 0.75}

    custom = CustomJudge(chat=lambda *a: pytest.fail("不能绕过 score_cutoffs"))
    assert qa_accuracy(custom)([outcome])[0].value == 0.25
    assert qa_accuracy(lambda *a: 0.5)([outcome])[0].value == 0.5


def test_injected_chat_has_no_implicit_checkpoint_identity():
    def chat(*args):
        return "yes"

    assert not getattr(LLMJudge(chat), "checkpoint_id", None)
    assert LLMJudge(chat, checkpoint_id="custom-v1").checkpoint_id == "custom-v1"
