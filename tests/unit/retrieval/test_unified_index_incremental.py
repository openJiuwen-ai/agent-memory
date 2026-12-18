"""T19-T24 incremental coverage: lightweight rules, session tree, fallback, evidence pack."""

from __future__ import annotations

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.type_def import (
    Candidate,
    ChangeOperation,
    EdgeKind,
    ExpansionResult,
    IndexDelta,
    LifecycleState,
    MemoryUnit,
    NodeKind,
    NodeRecord,
    NodeRef,
    ParsedQuery,
    QueryContext,
    RecallBatch,
    RecallChannel,
    RecallResult,
    ScoredMemoryUnit,
    ScoredUnit,
    Seed,
    Segment,
    SourceChange,
    Temporal,
)
from jiuwen_memory.config.unified_memory_index import FULL_TEMPLATE, parse_unified_index_config
from jiuwen_memory.construction.unified_index.coordinator import UnifiedIndexCoordinator
from jiuwen_memory.construction.unified_index.planner import UnifiedIndexPlanner
from jiuwen_memory.construction.unified_index.session_index import SessionIndexMaintainer
from jiuwen_memory.retrieval.unified_index.evidence import EvidencePacker
from jiuwen_memory.retrieval.unified_index.flow import UnifiedRetrievalFlow
from jiuwen_memory.retrieval.unified_index.resolver import UnifiedCandidateResolver
from jiuwen_memory.retrieval.unified_index.seeds import UnifiedSeedProvider
from jiuwen_memory.retrieval.unified_index.strategies import (
    RelatedChildrenStrategy,
    RulesStrategy,
    SessionDenseStrategy,
    SessionGraphStrategy,
    SessionHierarchyStrategy,
)
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore
from jiuwen_memory.storage.relation_index_impl.kv_relation_index import KVRelationIndex
from jiuwen_memory.storage.relation_index_impl.memory_relation_index import MemoryRelationIndex
from jiuwen_memory.storage.relation_index_impl.sqlite_relation_index import SQLiteRelationIndex
from tests.unit.retrieval.unified_index_fixtures import delta, edge, node, scope

pytestmark = pytest.mark.unit


def _config(**overrides):
    params = deepcopy(FULL_TEMPLATE)
    for group, values in overrides.items():
        if group in params and isinstance(params[group], dict):
            params[group].update(values)
        else:
            params[group] = values
    return parse_unified_index_config(params)


class _Embedder:
    model = "test"

    def embed(self, texts):
        return [[1.0, 0.0] for _ in texts]


def _unit(unit_id, scope_obj, text, *, turn_id=None, canonical=None, provenance=(),
          metadata=None, invalid=None):
    meta = {"infer": False, "turn_id": turn_id or unit_id}
    if canonical:
        meta["entity_canonical_ids"] = json.dumps(canonical)
    if metadata:
        meta.update(metadata)
    return MemoryUnit(
        id=unit_id,
        scope=scope_obj,
        segments=[Segment(content=text)],
        provenance=list(provenance),
        entities=list((canonical or {}).keys()),
        system_metadata=meta,
        temporal=Temporal(t_invalid=invalid),
    )


def _build(units, config, *, embedder=None):
    planner = UnifiedIndexPlanner(config, embedder=embedder)
    index = MemoryRelationIndex()
    coordinator = UnifiedIndexCoordinator(index, planner, config)
    coordinator.apply_units(units)
    return index, coordinator


# -- T19 lightweight rules -------------------------------------------------- #
def test_rules_max_and_additive_scores_with_whitespace_and_time_bonus():
    scope_a = scope("a")
    m1 = node(scope_a, "M1", properties={
        "entity_ids": ["E1"], "scenes": ["delivery"],
        "event_time": "2026-01-01T00:00:00+00:00",
    })
    both = node(scope_a, "M2", properties={
        "entity_ids": ["E1"], "scenes": ["delivery"],
        "event_time": "2026-01-03T00:00:00+00:00",
    })
    entity_only = node(scope_a, "M3", properties={"entity_ids": ["E1"]})
    scene_only = node(scope_a, "M4", properties={"scenes": ["delivery"]})
    noisy = node(scope_a, "M5", properties={"scenes": ["  ", "extracted", " delivery "]})
    index = MemoryRelationIndex()
    index.apply(scope_a, delta([m1, both, entity_only, scene_only, noisy]))
    seed = Seed(NodeRef(scope_a, NodeKind.MEMORY, "M1"), "memory", 1, 1.0, 1.0)

    max_cfg = _config(rules={"score_mode": "max"})
    additive_cfg = _config(rules={"score_mode": "additive"})
    ctx = QueryContext(scope=scope_a, config=max_cfg)
    view = index.snapshot(ctx)
    max_scores = {
        c.memory.id: c.score for c in RulesStrategy(max_cfg).expand(ctx, view, [seed]).candidates
    }
    add_scores = {
        c.memory.id: c.score
        for c in RulesStrategy(additive_cfg).expand(
            QueryContext(scope=scope_a, config=additive_cfg), view, [seed]
        ).candidates
    }
    assert max_scores["M2"] == pytest.approx(0.55 + 0.1 / 3.0)
    assert add_scores["M2"] == pytest.approx(0.85 + 0.1 / 3.0)
    assert max_scores["M3"] == pytest.approx(0.55)
    assert add_scores["M3"] == pytest.approx(0.55)
    assert max_scores["M4"] == pytest.approx(0.30)
    assert add_scores["M4"] == pytest.approx(0.30)
    # Trimmed delivery counts; blank/extracted scenes do not add a hit or a bonus.
    assert max_scores["M5"] == pytest.approx(0.30)


def test_rules_caps_seed_count_and_children_per_parent():
    cfg = _config(expand={"source": False, "bfs": False, "ppr": False,
                          "rollup": False, "down": False, "role_view": False,
                          "related_children": False, "session_dense": False,
                          "session_hierarchy": False, "session_graph": False})
    scope_a = scope("a")
    nodes = [node(scope_a, f"S{i}", properties={"entity_ids": [f"E{i}"]}) for i in range(7)]
    nodes += [node(scope_a, f"T{i}", properties={"entity_ids": [f"E{i}"]}) for i in range(7)]
    parent = node(scope_a, "P", kind=NodeKind.SUMMARY, properties={"children": []})
    children = [
        node(scope_a, f"C{i}", properties={"parent_id": "P"}) for i in range(10)
    ]
    edges = [
        edge(scope_a, f"H{i}", NodeRef(scope_a, NodeKind.MEMORY, f"C{i}"),
             NodeRef(scope_a, NodeKind.SUMMARY, "P"), kind=EdgeKind.HIERARCHY)
        for i in range(10)
    ]
    index = MemoryRelationIndex()
    index.apply(scope_a, delta([*nodes, parent, *children], edges))
    ctx = QueryContext(scope=scope_a, config=cfg)
    view = index.snapshot(ctx)
    seeds = [
        Seed(NodeRef(scope_a, NodeKind.MEMORY, f"S{i}"), "memory", i + 1, 1.0, 1.0)
        for i in range(7)
    ]
    result = RulesStrategy(cfg).expand(ctx, view, seeds)
    # At most 6 seeds are considered, each with one unique entity target.
    assert len(result.candidates) == 6
    child_result = RulesStrategy(cfg).expand(
        ctx, view, [Seed(NodeRef(scope_a, NodeKind.SUMMARY, "P"), "memory", 1, 1.0, 1.0)]
    )
    direct = [c for c in child_result.candidates if c.memory.id.startswith("C")]
    assert len(direct) == 8
    assert all(c.score == pytest.approx(0.95) for c in direct)


# -- T20/T21 session tree, pairs and incremental updates -------------------- #
def _session_units():
    return [
        _unit("M1", scope("s1"), "小张负责星河项目", turn_id="t1",
              canonical={"星河项目": "E1"}, metadata={"operation_id": "op-1"}),
        _unit("M2", scope("s1"), "星河项目在深圳交付", turn_id="t2",
              canonical={"星河项目": "E1"}, metadata={"operation_id": "op-2"}),
        _unit("M3", scope("s2"), "星河项目放在上海", turn_id="t1",
              canonical={"星河项目": "E1"}, metadata={"operation_id": "op-3"}),
    ]


def test_session_tree_pairs_incremental_update_delete_and_generation_read():
    cfg = _config()
    index, coordinator = _build(_session_units(), cfg, embedder=_Embedder())
    view = index.snapshot(QueryContext(scope=scope("s1"), config=cfg))
    summaries = {
        ref.scope.session: record
        for ref, record in view.nodes().items()
        if ref.kind is NodeKind.SESSION_SUMMARY
    }
    assert {session: record.properties["turn_count"] for session, record in summaries.items()} == {
        "s1": 2, "s2": 1,
    }
    turns = [record for ref, record in view.nodes().items()
             if ref.kind is NodeKind.SESSION_TURN and ref.scope.session == "s1"]
    assert {record.properties["turn_id"] for record in turns} == {"t1", "t2"}
    source_key = turns[0].properties["source_key"]
    assert source_key["revision"] == 1 and source_key["operation_id"].startswith("op-")
    assert all(
        record.properties["config_fingerprint"] == cfg.fingerprint
        for record in summaries.values()
    )
    pair_edges = [e for e in view.edges().values() if e.kind is EdgeKind.SESSION_PAIR]
    assert len(pair_edges) == 1

    # Retrying the same write does not rebuild or duplicate the session.
    before = summaries["s1"].revision
    coordinator.apply_units([_session_units()[0]])
    after_retry = index.snapshot(QueryContext(scope=scope("s1"), config=cfg))
    summary_retry = next(
        record for ref, record in after_retry.nodes().items()
        if ref.kind is NodeKind.SESSION_SUMMARY and ref.scope.session == "s1"
    )
    assert summary_retry.revision == before
    assert summary_retry.properties["turn_count"] == 2

    # Updating one session rebuilds only that session; the other summary stays put.
    other_before = summaries["s2"].revision
    updated_m2 = _unit("M2", scope("s1"), "星河项目改在深圳交付", turn_id="t2",
                       canonical={"星河项目": "E1"}, metadata={"operation_id": "op-4"})
    coordinator.apply_units([updated_m2])
    after_update = index.snapshot(QueryContext(scope=scope("s1"), config=cfg))
    s1_summary = next(
        record for ref, record in after_update.nodes().items()
        if ref.kind is NodeKind.SESSION_SUMMARY and ref.scope.session == "s1"
    )
    s2_summary = next(
        record for ref, record in after_update.nodes().items()
        if ref.kind is NodeKind.SESSION_SUMMARY and ref.scope.session == "s2"
    )
    assert s1_summary.revision > before
    assert s2_summary.revision == other_before
    t2 = next(
        record for ref, record in after_update.nodes().items()
        if ref.kind is NodeKind.SESSION_TURN and record.properties["turn_id"] == "t2"
    )
    assert t2.text == "星河项目改在深圳交付"

    # Delete one turn: summary contracts; deleting the last turn removes the session.
    coordinator.apply_units([updated_m2], ChangeOperation.DELETE)
    after_delete_one = index.snapshot(QueryContext(scope=scope("s1"), config=cfg))
    s1_summary = next(
        record for ref, record in after_delete_one.nodes().items()
        if ref.kind is NodeKind.SESSION_SUMMARY and ref.scope.session == "s1"
    )
    assert s1_summary.properties["turn_count"] == 1
    coordinator.apply_units([_session_units()[0]], ChangeOperation.DELETE)
    after_empty = index.snapshot(QueryContext(scope=scope("s1"), config=cfg))
    assert not any(
        ref.kind is NodeKind.SESSION_SUMMARY and ref.scope.session == "s1"
        for ref in after_empty.nodes()
    )
    assert not any(
        e.kind is EdgeKind.SESSION_PAIR for e in after_empty.edges().values()
    )


def test_session_tree_handles_duplicate_turn_id_zero_units_and_retention():
    cfg = _config()
    s1 = scope("s1")
    first = _unit("A1", s1, "拆分原文", turn_id="dup", canonical={"E": "E1"})
    second = _unit("A2", s1, "拆分改写", turn_id="dup", canonical={"E": "E1"},
                   provenance=["original"], metadata={"allow_original_retention": False})
    index, _ = _build([first, second], cfg, embedder=_Embedder())
    view = index.snapshot(QueryContext(scope=s1, config=cfg))
    turns = [r for r in view.nodes().values() if r.ref.kind is NodeKind.SESSION_TURN]
    summaries = [r for r in view.nodes().values() if r.ref.kind is NodeKind.SESSION_SUMMARY]
    assert len(turns) == 1 and len(turns[0].sources) == 2
    assert len(summaries) == 1 and summaries[0].properties["turn_count"] == 1
    # A derived unit without retention permission does not duplicate original text.
    retained_false = _unit("B1", scope("s3"), "派生文本", turn_id="t1",
                           provenance=["source"], metadata={"allow_original_retention": False})
    index2, _ = _build([retained_false], cfg, embedder=_Embedder())
    turn = next(
        r for r in index2.snapshot(QueryContext(scope=scope("s3"), config=cfg)).nodes().values()
        if r.ref.kind is NodeKind.SESSION_TURN
    )
    assert turn.text == ""


def test_session_strategies_are_independent_and_tree_time_coexist():
    cfg = _config()
    index, _ = _build(_session_units(), cfg, embedder=_Embedder())
    ctx = QueryContext(
        scope=scope("s1"), config=cfg,
        parsed=ParsedQuery(raw="交付", vector=[1.0, 0.0]),
    )
    view = index.snapshot(ctx)
    seed = Seed(NodeRef(scope("s1"), NodeKind.MEMORY, "M1"), "memory", 1, 1.0, 1.0)
    hierarchy = {
        c.memory.id for c in SessionHierarchyStrategy(cfg).expand(ctx, view, [seed]).candidates
    }
    graph = {
        c.memory.id for c in SessionGraphStrategy(cfg).expand(ctx, view, [seed]).candidates
    }
    dense = {
        c.memory.id for c in SessionDenseStrategy(cfg).expand(ctx, view, []).candidates
    }
    related = {
        c.memory.id
        for c in RelatedChildrenStrategy(cfg).expand(ctx, view, [seed]).candidates
    }
    assert "M2" in hierarchy
    assert "M3" in graph
    assert "M2" in dense
    assert "M2" in related
    # A time-tree hierarchy edge and a session edge remain independent types.
    assert any(e.kind is EdgeKind.SESSION_TURN for e in view.edges().values())
    assert not any(e.kind is EdgeKind.HIERARCHY for e in view.edges().values())


def test_session_tree_disabled_builds_nothing():
    cfg = _config(build={"session_tree": False})
    index, _ = _build(_session_units(), cfg, embedder=_Embedder())
    view = index.snapshot(QueryContext(scope=scope("s1"), config=cfg))
    assert not any(
        ref.kind in {NodeKind.SESSION_TURN, NodeKind.SESSION_SUMMARY}
        for ref in view.nodes()
    )


# -- T19 lightweight fallback and explicit shards --------------------------- #
class _KeywordDomain:
    def __init__(self, units):
        self.units = units
        self.calls = 0
        self.vectors: list[list[float]] = []

    def recall(self, scope_obj, query, *, channels=None, recall_limit=10):
        self.calls += 1
        self.vectors.append(list(query.vector))
        return RecallResult(batches=[
            RecallBatch(
                RecallChannel.KEYWORD,
                "fake-keyword",
                [ScoredUnit(unit_id="M2", score=0.9, channel=RecallChannel.KEYWORD)],
            )
        ])

    def get_for_recall(self, scope_obj, ids):
        return [unit for unit in self.units if unit.id in ids]


class _FailingIndex:
    def snapshot(self, ctx):
        raise RuntimeError("graph unavailable")


def test_lightweight_fallback_uses_authorized_keyword_without_graph():
    cfg = _config()
    s1 = scope("s1")
    m1 = _unit("M1", s1, "小张负责星河项目", canonical={"星河项目": "E1"})
    m2 = _unit("M2", s1, "星河项目在深圳交付", canonical={"星河项目": "E1"})
    domain = _KeywordDomain([m1, m2])
    flow = UnifiedRetrievalFlow(_FailingIndex(), cfg, domain_store=domain)
    parsed = ParsedQuery(raw="小张负责的项目现在哪里交付？", vector=[0.5, 0.5])
    outcome = flow.expand(
        s1, parsed, [ScoredMemoryUnit(unit=m1, score=1.0, channel=RecallChannel.VECTOR)]
    )
    assert "M2" in [c.unit_id for c in outcome.candidates]
    assert outcome.diagnostics["actual_mode"] == "lightweight_fallback"
    assert outcome.diagnostics["lightweight_fallback"] == "ran"
    assert domain.calls == 1
    assert domain.vectors == [[]]  # original query vector cleared for the fallback query


def test_explicit_shards_block_unified_reads():
    cfg = _config()
    s1 = scope("s1")
    m1 = _unit("M1", s1, "小张负责星河项目")
    domain = _KeywordDomain([m1])
    index, _ = _build([m1], cfg, embedder=_Embedder())
    flow = UnifiedRetrievalFlow(index, cfg, domain_store=domain)
    parsed = ParsedQuery(raw="小张", vector=[1.0], extensions={"shards": ["shard-0"]})
    outcome = flow.expand(s1, parsed, [])
    assert outcome.candidates == []
    assert outcome.diagnostics["actual_mode"] == "not_applicable"
    assert outcome.diagnostics["fallback_reason"] == "explicit_shards_unsupported"
    assert domain.calls == 0


# -- T23 evidence pack ------------------------------------------------------ #
def _evidence_units():
    s1 = scope("s1")
    second = _unit("M2", s1, "first evidence content", metadata={
        "message_role": "user", "revision": 2,
    })
    first = _unit("M1", s1, "second evidence content", metadata={
        "message_role": "assistant", "revision": 1,
    })
    first.source_ref = "raw-m1"
    first.provenance = ["origin-1"]
    return [second, first]


def test_evidence_pack_order_sources_dedup_and_budget():
    cfg = _config()
    packer = EvidencePacker(cfg)
    units = _evidence_units()
    final = [
        ScoredMemoryUnit(unit=units[0], score=0.9, channel=RecallChannel.GRAPH),
        ScoredMemoryUnit(unit=units[0], score=0.9, channel=RecallChannel.GRAPH),
        ScoredMemoryUnit(unit=units[1], score=0.8, channel=RecallChannel.GRAPH),
    ]
    pack = packer.build(scope("s1"), SimpleNamespace(max_tokens=100), final)
    assert [item.memory_id for item in pack.items] == ["M2", "M1"]
    assert pack.items[0].speaker == "user"
    assert pack.items[1].speaker == "assistant"
    assert "raw-m1" in pack.items[1].source_refs
    assert "origin-1" in pack.items[1].source_refs
    assert pack.complete and pack.used_tokens <= pack.token_budget
    assert pack.native_reserve_tokens == 20
    tight = packer.build(scope("s1"), SimpleNamespace(max_tokens=12), final)
    assert len(tight.items) == 1
    assert not tight.complete and tight.reason == "budget"
    empty = packer.build(scope("s1"), SimpleNamespace(max_tokens=100), [])
    assert empty.items == () and empty.complete


def test_evidence_pack_rejects_changed_or_unreadable_sources():
    cfg = _config()
    packer = EvidencePacker(cfg)
    units = _evidence_units()
    final = [
        ScoredMemoryUnit(unit=units[0], score=0.9, channel=RecallChannel.GRAPH),
        ScoredMemoryUnit(unit=units[1], score=0.8, channel=RecallChannel.GRAPH),
    ]
    changed_unit = deepcopy(units[1])
    changed_unit.segments[0].content = "source changed after ranking"

    def changed_readback(scope_obj, ids):
        return [units[0], changed_unit] if len(ids) > 1 else [changed_unit]

    pack = packer.build(scope("s1"), SimpleNamespace(max_tokens=100), final,
                        readback=changed_readback)
    assert [item.memory_id for item in pack.items] == ["M2"]
    assert not pack.complete and pack.reason == "source_changed"

    def denied_readback(scope_obj, ids):
        return [units[0]] if "M2" in ids and len(ids) > 1 else []

    denied = packer.build(scope("s1"), SimpleNamespace(max_tokens=100), final,
                          readback=denied_readback)
    assert not denied.complete and denied.reason == "source_changed"


def test_vector_then_keyword_policy_prefers_vector_then_keyword():
    cfg = _config(seed_policy="vector_then_keyword", expand={
        "source": False, "rules": False, "time_bonus": False, "bfs": False,
        "ppr": False, "rollup": False, "down": False, "role_view": False,
        "related_children": False, "session_dense": False,
        "session_hierarchy": False, "session_graph": False,
    })
    s1 = scope("s1")
    m1 = _unit("M1", s1, "A")
    m2 = _unit("M2", s1, "B")
    parsed = ParsedQuery(raw="A", vector=[])
    ctx = QueryContext(
        scope=s1, config=cfg,
        readback=lambda scope_obj, ids: [m1] if "M1" in ids else [],
    )
    provider = UnifiedSeedProvider(
        [
            ScoredMemoryUnit(unit=m1, score=1.0, channel=RecallChannel.VECTOR),
            ScoredMemoryUnit(unit=m2, score=0.9, channel=RecallChannel.KEYWORD),
        ],
        parsed, cfg, None,
    )
    seeds = provider.recall(ctx)
    assert {seed.channel for seed in seeds} == {"memory"}
    provider_keyword = UnifiedSeedProvider(
        [ScoredMemoryUnit(unit=m2, score=0.9, channel=RecallChannel.KEYWORD)],
        parsed, cfg, None,
    )
    keyword_seeds = provider_keyword.recall(ctx)
    assert {seed.channel for seed in keyword_seeds} == {"keyword"}

    # A vector candidate that does not survive truth readback cannot block keyword seeds.
    provider_stale = UnifiedSeedProvider(
        [
            ScoredMemoryUnit(unit=m1, score=1.0, channel=RecallChannel.VECTOR),
            ScoredMemoryUnit(unit=m2, score=0.9, channel=RecallChannel.KEYWORD),
        ],
        parsed, cfg, None,
    )
    stale_ctx = QueryContext(scope=s1, config=cfg, readback=lambda scope_obj, ids: [])
    assert {seed.channel for seed in provider_stale.recall(stale_ctx)} == {"keyword"}


def test_expired_vector_hits_are_filtered_before_seeding():
    from datetime import UTC, datetime

    cfg = _config(expand={
        "source": False, "rules": False, "bfs": False, "ppr": False,
        "rollup": False, "down": False, "role_view": False,
        "related_children": False, "session_dense": False,
        "session_hierarchy": False, "session_graph": False,
    })
    s1 = scope("s1")
    current = node(s1, "M1")
    expired = NodeRecord(
        ref=NodeRef(s1, NodeKind.MEMORY, "M4"), revision=1,
        valid_to=datetime(2025, 1, 1, tzinfo=UTC),
    )
    from jiuwen_memory.common.type_def import VectorEntry

    index = MemoryRelationIndex()
    index.apply(s1, IndexDelta(
        nodes=(current, expired),
        vectors=(VectorEntry(expired.ref, "old", (1.0, 0.0)),),
    ))
    ctx = QueryContext(scope=s1, config=cfg, as_of=datetime(2026, 1, 1, tzinfo=UTC))
    view = index.snapshot(ctx)
    assert expired.ref not in view.nodes()
    assert expired.ref not in view.vectors()


def test_resolver_disambiguates_same_bare_id_across_sessions():
    s1, s2 = scope("s1"), scope("s2")
    first = _unit("M1", s1, "session one")
    second = _unit("M1", s2, "session two")
    ctx = QueryContext(
        scope=s1,
        parsed=ParsedQuery(raw="session one"),
        readback=lambda query_scope, ids: [first, second] if len(ids) > 1 else [first],
    )
    result = UnifiedCandidateResolver().resolve(ctx, [ExpansionResult(
        strategy="x",
        candidates=(Candidate(
            memory=NodeRef(s1, NodeKind.MEMORY, "M1"), score=1.0, strategy="x"
        ),),
    )])
    assert len(result.candidates) == 1
    assert result.candidates[0].memory.content == "session one"


def test_session_failure_retry_and_pair_revision_stability():
    cfg = _config()
    index, coordinator = _build(_session_units(), cfg, embedder=_Embedder())
    before_view = index.snapshot(QueryContext(scope=scope("s1"), config=cfg))
    pair_before = next(
        e for e in before_view.edges().values() if e.kind is EdgeKind.SESSION_PAIR
    )
    updated_m2 = _unit("M2", scope("s1"), "改在深圳", turn_id="t2",
                       canonical={"星河项目": "E1"}, metadata={"operation_id": "op-5"})
    coordinator.apply_units([updated_m2])
    after_view = index.snapshot(QueryContext(scope=scope("s1"), config=cfg))
    pair_after = next(
        e for e in after_view.edges().values() if e.kind is EdgeKind.SESSION_PAIR
    )
    assert pair_after.revision == pair_before.revision

    # A transient index failure is retried within the bounded session refresh.
    maintainer = coordinator._session  # noqa: SLF001
    calls = {"count": 0}
    real_apply = index.apply

    class _FlakyIndex:
        def __init__(self, inner):
            self._inner = inner

        def apply(self, *args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("transient")
            return real_apply(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    maintainer._index = _FlakyIndex(index)  # noqa: SLF001
    try:
        assert maintainer.refresh(scope("s1"), "s1") is True
        assert calls["count"] >= 2
    finally:
        maintainer._index = index  # noqa: SLF001


def test_tree_order_variants_only_change_execution_order_for_same_seeds():
    results = {}
    for order in ("tree_first", "graph_first"):
        cfg = _config(tree_order=order)
        index, _ = _build(_session_units(), cfg, embedder=_Embedder())
        flow = UnifiedRetrievalFlow(
            index, cfg,
            domain_store=_KeywordDomain([
                _unit("M1", scope("s1"), "A"), _unit("M2", scope("s1"), "B"),
                _unit("M3", scope("s2"), "C"),
            ]),
        )
        parsed = ParsedQuery(raw="小舟", vector=[1.0, 0.0])
        base = [ScoredMemoryUnit(
            unit=_unit("M1", scope("s1"), "A"), score=1.0,
            channel=RecallChannel.VECTOR,
        )]
        outcome = flow.expand(scope("s1"), parsed, base)
        results[order] = (
            {c.unit_id for c in outcome.candidates},
            outcome.diagnostics["tree_order"],
        )
    assert results["tree_first"][1] == "tree_first"
    assert results["graph_first"][1] == "graph_first"
    assert results["tree_first"][0] == results["graph_first"][0]


def test_disabling_session_build_still_reconciles_withdrawal():
    cfg_on = _config()
    units = _session_units()
    index, _ = _build(units, cfg_on, embedder=_Embedder())
    cfg_off = _config(build={"session_tree": False})
    planner_off = UnifiedIndexPlanner(cfg_off, embedder=_Embedder())
    maintainer = SessionIndexMaintainer(index, planner_off, cfg_off)
    change = SourceChange(
        source=NodeRef(scope("s1"), NodeKind.MEMORY, "M2"),
        operation=ChangeOperation.DELETE, revision=2, payload=units[1],
    )
    # The memory tombstone is committed while session building is off; session
    # accounting must still retract the stale turn and contract the summary.
    index.apply(scope("s1"), planner_off.plan(change))
    assert maintainer.refresh_from_change(change) is None
    view = index.snapshot(QueryContext(scope=scope("s1"), config=cfg_off))
    summaries = [
        record for ref, record in view.nodes().items()
        if ref.kind is NodeKind.SESSION_SUMMARY and ref.scope.session == "s1"
    ]
    assert summaries and summaries[0].properties["turn_count"] == 1
    assert not any(
        ref.kind is NodeKind.SESSION_TURN
        and ref.scope.session == "s1"
        and record.properties["turn_id"] == "t2"
        for ref, record in view.nodes().items()
    )


def test_missing_turn_metadata_does_not_fabricate_session_index():
    cfg = _config()
    s1 = scope("s1")
    unit = _unit("M1", s1, "没有轮次元数据的文档块", canonical={"E": "E1"})
    unit.system_metadata.pop("turn_id", None)
    index, _ = _build([unit], cfg, embedder=_Embedder())
    ctx = QueryContext(scope=s1, config=cfg)
    view = index.snapshot(ctx)
    assert not any(
        ref.kind in {NodeKind.SESSION_SUMMARY, NodeKind.SESSION_TURN}
        for ref in view.nodes()
    )
    seed = Seed(NodeRef(s1, NodeKind.MEMORY, "M1"), "memory", 1, 1.0, 1.0)
    result = SessionHierarchyStrategy(cfg).expand(ctx, view, [seed])
    assert result.status == "not_applicable"
    assert result.truncated_reason == "no_session_index"


@pytest.mark.parametrize("backend", ["sqlite", "kv"])
def test_session_index_survives_adapter_restart(tmp_path, backend):
    cfg = _config()
    units = _session_units()
    if backend == "sqlite":
        path = tmp_path / "relation.db"
        index = SQLiteRelationIndex(path)
        coordinator = UnifiedIndexCoordinator(
            index, UnifiedIndexPlanner(cfg, embedder=_Embedder()), cfg
        )
        coordinator.apply_units(units)
        index.close()
        reopened = SQLiteRelationIndex(path)
    else:
        path = tmp_path / "kv.db"
        index = KVRelationIndex(SQLiteKVStore(str(path)))
        coordinator = UnifiedIndexCoordinator(
            index, UnifiedIndexPlanner(cfg, embedder=_Embedder()), cfg
        )
        coordinator.apply_units(units)
        reopened = KVRelationIndex(SQLiteKVStore(str(path)))
    try:
        view = reopened.snapshot(QueryContext(scope=scope("s1"), config=cfg))
        summaries = [
            ref for ref in view.nodes() if ref.kind is NodeKind.SESSION_SUMMARY
        ]
        turns = [ref for ref in view.nodes() if ref.kind is NodeKind.SESSION_TURN]
        pairs = [
            edge for edge in view.edges().values() if edge.kind is EdgeKind.SESSION_PAIR
        ]
        assert len(summaries) == 2
        assert len(turns) == 3
        assert len(pairs) == 1
    finally:
        close = getattr(reopened, "close", None)
        if close is not None:
            close()


def test_same_name_different_canonical_entities_do_not_share_relation():
    cfg = _config()
    s1, s2 = scope("s1"), scope("s2")
    m1 = _unit("M1", s1, "同名项目甲", canonical={"星河项目": "E1"})
    m2 = _unit("M2", s2, "同名项目乙", canonical={"星河项目": "E2"})
    index, _ = _build([m1, m2], cfg, embedder=_Embedder())
    view = index.snapshot(QueryContext(scope=s1, config=cfg))
    memory_refs = [
        ref for ref in view.nodes() if ref.kind is NodeKind.MEMORY
    ]
    assert len(memory_refs) == 2
    shared = [
        edge for edge in view.edges().values()
        if edge.kind is EdgeKind.SHARED_ENTITY
        and edge.src.kind is NodeKind.MEMORY and edge.dst.kind is NodeKind.MEMORY
    ]
    assert shared == []


def test_soft_deleted_memory_is_filtered_by_truth_readback():
    s1 = scope("s1")
    unit = _unit("M1", s1, "已删除记忆")
    unit.lifecycle = LifecycleState.FORGOTTEN
    ctx = QueryContext(
        scope=s1, parsed=ParsedQuery(raw="已删除"),
        readback=lambda query_scope, ids: [unit],
    )
    result = UnifiedCandidateResolver().resolve(ctx, [ExpansionResult(
        strategy="x",
        candidates=(Candidate(
            memory=NodeRef(s1, NodeKind.MEMORY, "M1"), score=1.0, strategy="x"
        ),),
    )])
    assert result.candidates == ()
    assert result.dropped_filtered == 1
