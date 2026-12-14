# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""LongMemEval 共享运行时下的跨 scope 隔离回归。"""

from threading import Event
from types import SimpleNamespace

import pytest

from evaluation.longmemeval.harness import EvalHarness
from evaluation.longmemeval.types import MemorySeed, QueryCase, RunOptions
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
        _evolver=SimpleNamespace(message_store=SimpleNamespace(scan=scan)),
        _retriever=SimpleNamespace(storage=storage),
    )
    api = SimpleNamespace(
        add=add,
        search=search,
        inspect=inspect,
        _engine=engine,
        list=lambda *a, **kw: SimpleNamespace(items=[], count=0),
    )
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

    def evaluate_scope(seeds, cases, **kwargs):
        if cases[0].query_id == "a":
            raise TimeoutError()
        return cases

    monkeypatch.setattr(harness, "_evaluate_scope", evaluate_scope)
    try:
        outcomes = harness.evaluate(dataset, concurrency=workers)
    finally:
        harness.close()
    assert [outcome.query_id for outcome in outcomes] == ["b"]
    assert harness.failures == [
        {"query_id": "a", "stage": "retrieval", "error_type": "TimeoutError"}
    ]


def test_interleaved_extraction_is_instance_local_and_restored():
    from contextlib import ExitStack, closing

    from evaluation.longmemeval.observation import EvaluationObserver
    from jiuwen_memory.api import assemble_runtime
    from jiuwen_memory.common.type_def import Segment
    from jiuwen_memory.construction.evolver import EvolveMode

    def source_ref(observer, user):
        unit = MemoryUnit(
            id="input",
            scope=Scope(org="test", user=user),
            source_ref="original",
            segments=[Segment(content="I like apples.")],
        )
        (derived,) = observer.evolver.evolve([unit], EvolveMode.EXTRACT).created_units
        return derived.source_ref

    with closing(assemble_runtime()) as a, closing(assemble_runtime()) as b, ExitStack() as first:
        left, right = EvaluationObserver(a.api), EvaluationObserver(b.api)
        first.enter_context(left.extraction())
        assert source_ref(left, "a") is None
        assert source_ref(right, "a") == "original"
        with pytest.raises(KeyboardInterrupt), right.extraction():
            assert source_ref(right, "b") is None
            first.close()
            assert source_ref(left, "c") == "original"
            assert source_ref(right, "c") is None
            raise KeyboardInterrupt
        assert source_ref(right, "d") == "original"


def test_custom_evolver_keeps_its_own_extraction():
    from evaluation.longmemeval.no_source import no_source_extraction
    from jiuwen_memory.construction.evolver import EvolveMode, EvolveResult
    from jiuwen_memory.construction.evolver_impl.orchestrating_evolver import OrchestratingEvolver

    class CustomEvolver(OrchestratingEvolver):
        def _evolve_extract(self, units):
            return EvolveResult(created_ids=[unit.id for unit in units])

    evolver = object.__new__(CustomEvolver)
    with no_source_extraction(evolver):
        result = evolver.evolve([MemoryUnit(id="custom")], EvolveMode.EXTRACT)
        assert result.created_ids == ["custom"]


def test_source_check_uses_write_binding_and_rejects_unknown_routes():
    from evaluation.longmemeval.no_source import SourceObservationError
    from evaluation.longmemeval.observation import EvaluationObserver

    store = SimpleNamespace(scan=lambda *a, **kw: [("raw", b"source")])
    binding = SimpleNamespace(evolver=SimpleNamespace(message_store=store))
    pipeline = SimpleNamespace(route_key="memory_type", default_write_binding=lambda: binding)
    engine = SimpleNamespace(_pipeline=pipeline, _kv=SimpleNamespace(scan=lambda *a, **kw: []))
    api = SimpleNamespace(_engine=engine)
    with pytest.raises(RuntimeError, match="raw /messages"):
        EvaluationObserver(api).check_source(Scope(), [], set())
    pipeline.route_key = "session"
    with pytest.raises(SourceObservationError):
        EvaluationObserver(api)


@pytest.mark.parametrize("defect", ["messages", "derived", "unexpected_id", "evidence", "retained"])
def test_direct_write_exception_is_limited_to_original_units(defect):
    from evaluation.longmemeval.no_source import assert_no_source

    scope = Scope(org="test", user="a")
    unit = MemoryUnit(id="original", scope=scope, source_ref="input")
    kv = SimpleNamespace(scan=lambda *a, **kw: ["message"] if defect == "messages" else [])
    if defect == "derived":
        unit.provenance = ["parent"]
    elif defect == "unexpected_id":
        unit.id = "other"
    elif defect == "evidence":
        unit.system_metadata["evidence"] = "input"
    elif defect == "retained":
        unit.system_metadata["source_retained"] = "true"
    with pytest.raises(RuntimeError, match="no-source contract failed"):
        assert_no_source(kv, scope, [unit], {"original"})


def test_shared_scope_query_failure_preserves_other_questions(monkeypatch, tmp_path):
    from contextlib import ExitStack

    from evaluation.longmemeval.checkpoint import CheckpointStore

    shared = Scope(org="test", user="shared")
    cases = [
        QueryCase("q1", "first", shared, relevant_keys={"k1"}),
        QueryCase("q2", "second", shared, relevant_keys={"k1"}),
    ]
    seeds = [MemorySeed("k1", "hello", shared)]
    dataset = SimpleNamespace(seeds=lambda: seeds, queries=lambda: cases)

    def search(text, context, **kwargs):
        if text == "second":
            raise TimeoutError("embed timeout")
        return SimpleNamespace(
            items=[SimpleNamespace(unit_id="u1", content="hello")], trajectory=[], errors=[]
        )

    engine = SimpleNamespace(
        _evolver=SimpleNamespace(message_store=SimpleNamespace(scan=lambda *a, **kw: [])),
        _retriever=SimpleNamespace(storage=SimpleNamespace()),
    )
    api = SimpleNamespace(
        add=lambda *a, **kw: [SimpleNamespace(id="u1")],
        search=search,
        inspect=lambda ids, scope, **kw: [MemoryUnit(id=uid, scope=scope) for uid in ids],
        list=lambda *a, **kw: SimpleNamespace(items=[], count=0),
        _engine=engine,
    )
    monkeypatch.setattr(
        "evaluation.longmemeval.harness.assemble_runtime",
        lambda **kw: SimpleNamespace(api=api, close=lambda: None),
    )
    store = CheckpointStore(
        tmp_path / "run",
        None,
        run_id="r1",
        scope_org="test",
        query_ids=["q1", "q2"],
        retrieval="r",
        qa="q",
    )
    with ExitStack() as stack:
        store.reserve(stack, None, "test")
        harness = EvalHarness(options=RunOptions(checkpoint=store))
        try:
            outcomes = harness.evaluate(dataset)
        finally:
            harness.close()
    assert [item.query_id for item in outcomes] == ["q1"]
    assert harness.failures == [
        {"query_id": "q2", "stage": "retrieval", "error_type": "TimeoutError"}
    ]
    assert len(list((tmp_path / "run/checkpoints/retrieval").glob("*.json"))) == 1


def test_harness_rejects_unreserved_checkpoint_store_before_assembly(monkeypatch, tmp_path):
    from evaluation.longmemeval.checkpoint import CheckpointStore

    monkeypatch.setattr(
        "evaluation.longmemeval.harness.assemble_runtime",
        lambda **kw: pytest.fail("未持锁断点不应装配内核"),
    )
    store = CheckpointStore(
        tmp_path / "run",
        None,
        run_id="r1",
        scope_org="test",
        query_ids=["q1"],
        retrieval="r",
        qa="q",
    )
    with pytest.raises(ValueError, match="未持锁"):
        EvalHarness(options=RunOptions(checkpoint=store))


def test_dynamic_pipeline_observer_tracks_binding_retriever():
    from contextlib import ExitStack

    from evaluation.longmemeval.observation import EvaluationObserver
    from evaluation.longmemeval.types import DegradedRetrievalError
    from jiuwen_memory.retrieval.query_parser_impl.simple_query_parser import SimpleQueryParser
    from jiuwen_memory.retrieval.types import RetrievalQuery

    class FailingEmbedder:
        @staticmethod
        def embed_query(text):
            raise TimeoutError("down")

    class StubTokenizer:
        @staticmethod
        def tokenize(text):
            return text.split()

    parser = SimpleQueryParser(StubTokenizer(), embedder=FailingEmbedder())
    fallback_storage = SimpleNamespace(recall=lambda *a, **kw: "fallback")
    binding_retriever = SimpleNamespace(query_parsers=lambda: [parser], storage=fallback_storage)
    stale_retriever = SimpleNamespace(
        query_parsers=lambda: [], storage=SimpleNamespace(recall=lambda *a, **kw: "stale")
    )
    binding = SimpleNamespace(
        evolver=SimpleNamespace(message_store=SimpleNamespace(scan=lambda *a, **kw: [])),
        retriever=binding_retriever,
    )
    pipeline = SimpleNamespace(route_key="memory_type", default_write_binding=lambda: binding)
    api = SimpleNamespace(
        _engine=SimpleNamespace(_pipeline=pipeline, _retriever=stale_retriever)
    )
    observer = EvaluationObserver(api)
    with ExitStack() as stack:
        observer.check_query_embedding(stack)
        with pytest.raises(DegradedRetrievalError, match="vector"):
            parser.parse(RetrievalQuery(text="hello"))
        with observer.capture_recall(True) as calls:
            assert fallback_storage.recall() == "fallback"
        assert len(calls) == 1
