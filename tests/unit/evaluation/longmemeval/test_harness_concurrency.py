# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""LongMemEval 共享运行时下的跨 scope 隔离回归。"""

from threading import Event
from types import SimpleNamespace

import pytest

from evaluation.longmemeval.harness import EvalHarness
from evaluation.longmemeval.types import MemorySeed, QueryCase
from jiuwen_memory.api import Scope
from jiuwen_memory.common.type_def import MemoryUnit

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("pause_at", ["search", "scan", None])
def test_scope_isolation_and_recall_timer(monkeypatch, pause_at: str | None) -> None:
    """A 暂停在检索中或检索前，直到 B 完成检索。串行对照组不暂停。"""
    scopes = [Scope(org="test", user=user) for user in ("a", "b")]
    cases = [QueryCase(s.user, s.user, s, relevant_keys={"same"}) for s in scopes]
    seeds = [MemorySeed("same", s.user, s) for s in scopes]
    dataset = SimpleNamespace(seeds=lambda: seeds, queries=lambda: cases)
    first_ready = Event()
    second_recalled = Event()
    patched = {}

    def pause_first(user, stage):
        if user == "a" and pause_at == stage:
            first_ready.set()
            assert second_recalled.wait(5), "second scope did not finish recall"

    def add(content, scope, **kwargs):
        if scope.user == "b" and pause_at:
            assert first_ready.wait(5), "first scope did not enter the expected stage"
        return [SimpleNamespace(id=content)]

    def scan(scope, **kwargs):
        pause_first(scope.user, "scan")
        return []

    def recall(text):
        return SimpleNamespace(
            items=[SimpleNamespace(unit_id=text, content=text)], trajectory=[], errors=[]
        )

    storage = SimpleNamespace(recall=recall)

    def search(text, context, **kwargs):
        patched[text] = storage.recall is not recall
        pause_first(text, "search")
        return storage.recall(text)

    def inspect(ids, scope, **kwargs):
        # inspect() 位于 storage.recall 计时补丁恢复之后。
        if scope.user == "b":
            second_recalled.set()
        return [MemoryUnit(id=unit_id, scope=scope) for unit_id in ids]

    engine = SimpleNamespace(
        _kv=SimpleNamespace(scan=scan), _retriever=SimpleNamespace(storage=storage)
    )
    api = SimpleNamespace(add=add, search=search, inspect=inspect, _engine=engine)
    runtime = SimpleNamespace(api=api, close=lambda: None)
    monkeypatch.setattr("evaluation.longmemeval.harness.assemble_runtime", lambda **kw: runtime)
    harness = EvalHarness()
    try:
        outcomes = harness.evaluate(dataset, concurrency=2 if pause_at else 1)
    finally:
        harness.close()

    assert storage.recall is recall
    assert all(outcome.context_dates == [""] for outcome in outcomes)
    assert [outcome.query_id for outcome in outcomes] == ["a", "b"]
    assert [outcome.relevant_unit_ids for outcome in outcomes] == [{"a"}, {"b"}]
    assert [outcome.relevant_key_unit_ids for outcome in outcomes] == [
        {"same": ["a"]},
        {"same": ["b"]},
    ]
    assert patched == {"a": pause_at is None, "b": pause_at is None}
    if pause_at is None:
        assert all(outcome.storage_recall_wall_ms > 0 for outcome in outcomes)


def test_parallel_artifacts_rejected_before_assembly(monkeypatch, tmp_path):
    def unexpected(**kwargs):
        pytest.fail("invalid configuration should not assemble runtime")

    monkeypatch.setattr("evaluation.longmemeval.harness.assemble_runtime", unexpected)
    with pytest.raises(ValueError, match="artifact-dir"):
        EvalHarness(artifact_dir=tmp_path, concurrency=2)


@pytest.mark.parametrize("workers", [1, 2])
def test_failed_scope_does_not_drop_other_results(monkeypatch, workers):
    cases = [QueryCase(u, u, Scope(org="test", user=u)) for u in ("a", "b")]
    dataset = SimpleNamespace(seeds=lambda: [], queries=lambda: cases)
    harness = EvalHarness()

    def evaluate_scope(seeds, indexed_cases, **kwargs):
        index, case = indexed_cases[0]
        if index == 0:
            raise TimeoutError()
        return [(index, case)]

    monkeypatch.setattr(harness, "_evaluate_scope", evaluate_scope)
    try:
        outcomes = harness.evaluate(dataset, concurrency=workers)
    finally:
        harness.close()
    assert [outcome.query_id for outcome in outcomes] == ["b"]
    assert harness.failures == [
        {"query_id": "a", "stage": "retrieval", "error_type": "TimeoutError"}
    ]
