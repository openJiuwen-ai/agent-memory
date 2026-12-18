"""Unified expansion, algorithm scores, budgets, authorization and toggles."""

from __future__ import annotations

import json
from copy import deepcopy

import pytest

from jiuwen_memory.common.type_def import (
    ChangeOperation,
    EdgeDirection,
    EdgeKind,
    EdgeOrigin,
    EdgeRecord,
    EdgeRef,
    MemoryUnit,
    NodeKind,
    NodeRef,
    ParsedQuery,
    QueryContext,
    RecallChannel,
    ScoredMemoryUnit,
    Seed,
    Segment,
    Temporal,
    WeightedGraph,
)
from jiuwen_memory.config.unified_memory_index import FULL_TEMPLATE, parse_unified_index_config
from jiuwen_memory.construction.unified_index.coordinator import UnifiedIndexCoordinator
from jiuwen_memory.construction.unified_index.planner import UnifiedIndexPlanner
from jiuwen_memory.retrieval.unified_index.flow import UnifiedRetrievalFlow
from jiuwen_memory.retrieval.unified_index.ppr import run_ppr
from jiuwen_memory.retrieval.unified_index.role import RolePolicy
from jiuwen_memory.retrieval.unified_index.strategies import (
    BfsStrategy,
    PprStrategy,
    RulesStrategy,
    TreeStrategy,
)
from jiuwen_memory.storage.relation_index_impl.memory_relation_index import MemoryRelationIndex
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


def _unit(unit_id, scope_obj, text, *, session=None, entities=(), canonical=None,
          invalid=None):
    metadata = {"infer": False}
    if canonical:
        metadata["entity_canonical_ids"] = json.dumps(canonical)
    return MemoryUnit(
        id=unit_id,
        scope=scope_obj,
        segments=[Segment(content=text)],
        entities=list(entities),
        system_metadata=metadata,
        temporal=Temporal(t_invalid=invalid),
    )


class _Domain:
    def __init__(self, units):
        self._units = {unit.id: unit for unit in units}

    def get_for_recall(self, scope_obj, ids):
        return [self._units[unit_id] for unit_id in ids if unit_id in self._units]


def _zhang_case(config=None):
    config = config or _config()
    planner = UnifiedIndexPlanner(config)
    index = MemoryRelationIndex()
    coordinator = UnifiedIndexCoordinator(index, planner, config)
    scope_a, scope_b = scope("a"), scope("b")
    m1 = _unit(
        "M1", scope_a, "小张负责星河项目。", entities=["小张", "星河项目"],
        canonical={"小张": "E2", "星河项目": "E1"},
    )
    m2 = _unit(
        "M2", scope_b, "星河项目在深圳交付。", entities=["星河项目"],
        canonical={"星河项目": "E1"},
    )
    m4 = _unit(
        "M4", scope_b, "星河项目原计划在北京交付，计划已取消。", entities=["星河项目"],
        canonical={"星河项目": "E1"}, invalid=__import__("datetime").datetime(
            2025, 1, 1, tzinfo=__import__("datetime").UTC
        ),
    )
    coordinator.apply_units([m1, m2, m4])
    return config, index, coordinator, scope_a, scope_b, m1, m2, m4


def test_rules_shared_entity_scene_time_bonus_and_parent_child():
    cfg = _config()
    scope_a = scope("a")
    m1 = node(scope_a, "M1", text="小张负责星河项目", properties={
        "entity_ids": ["E1"], "scenes": ["delivery"],
        "event_time": "2026-01-01T00:00:00+00:00",
    })
    m2 = node(scope_a, "M2", text="星河项目在深圳交付", properties={
        "entity_ids": ["E1"], "scenes": ["delivery"],
        "event_time": "2026-01-03T00:00:00+00:00",
    })
    m3 = node(scope_a, "M3", text="小张喜欢篮球", properties={
        "entity_ids": ["E2"], "scenes": ["delivery"],
        "event_time": "2026-01-03T00:00:00+00:00",
    })
    index = MemoryRelationIndex()
    index.apply(scope_a, delta([m1, m2, m3]))
    ctx = QueryContext(scope=scope_a, config=cfg)
    view = index.snapshot(ctx)
    seed = Seed(NodeRef(scope_a, NodeKind.MEMORY, "M1"), "memory", 1, 1.0, 1.0)
    results = {
        c.memory.id: c.score for c in RulesStrategy(cfg).expand(ctx, view, [seed]).candidates
    }
    assert results["M2"] == pytest.approx(0.55 + 0.1 / 3.0)
    assert results["M3"] == pytest.approx(0.30 + 0.1 / 3.0)
    time_off = _config(expand={"time_bonus": False})
    no_time = {
        c.memory.id: c.score
        for c in RulesStrategy(time_off).expand(ctx, view, [seed]).candidates
    }
    assert no_time["M2"] == pytest.approx(0.55)
    assert no_time["M3"] == pytest.approx(0.30)


def test_time_bonus_needs_time_and_rules_off_marks_not_applicable():
    cfg = _config()
    scope_a = scope("a")
    m1 = node(scope_a, "M1", properties={"entity_ids": ["E1"]})
    m2 = node(scope_a, "M2", properties={"entity_ids": ["E1"]})
    index = MemoryRelationIndex()
    index.apply(scope_a, delta([m1, m2]))
    ctx = QueryContext(scope=scope_a, config=cfg)
    seed = Seed(NodeRef(scope_a, NodeKind.MEMORY, "M1"), "memory", 1, 1.0, 1.0)
    scores = [c.score for c in RulesStrategy(cfg).expand(
        ctx, index.snapshot(ctx), [seed]
    ).candidates]
    assert scores == [pytest.approx(0.55)]
    off = _config(expand={"rules": False})
    result = RulesStrategy(off).expand(
        QueryContext(scope=scope_a, config=off), index.snapshot(ctx), [seed]
    )
    assert result.status == "not_applicable"


def test_bfs_depth_and_directed_traversal():
    cfg = _config(expand={"rules": False, "source": False, "ppr": False, "rollup": False,
                          "down": False, "role_view": False, "related_children": False,
                          "session_dense": False, "session_hierarchy": False,
                          "session_graph": False})
    scope_a = scope("a")
    m1, m2, m3 = (NodeRef(scope_a, NodeKind.MEMORY, name) for name in ("M1", "M2", "M3"))
    nodes = [node(scope_a, f"M{i}") for i in (1, 2, 3)]
    edges = [
        edge(scope_a, "R1", m1, m2, kind=EdgeKind.ASSOCIATE),
        edge(scope_a, "R2", m2, m3, kind=EdgeKind.ASSOCIATE),
    ]
    index = MemoryRelationIndex()
    index.apply(scope_a, delta(nodes, edges))
    ctx = QueryContext(scope=scope_a, config=cfg)
    seed = Seed(m1, "memory", 1, 1.0, 1.0)
    results = {c.memory.id: c.score for c in BfsStrategy(cfg).expand(
        ctx, index.snapshot(ctx), [seed]
    ).candidates}
    assert results["M2"] == pytest.approx(0.5)
    assert results["M3"] == pytest.approx(1.0 / 3.0)
    reverse = BfsStrategy(cfg).expand(ctx, index.snapshot(ctx), [Seed(m3, "memory", 1, 1, 1)])
    assert not reverse.candidates


def test_ppr_two_node_stationary_distribution_and_relation_seed():
    scope_a = scope("a")
    a, b = NodeRef(scope_a, NodeKind.MEMORY, "A"), NodeRef(scope_a, NodeKind.MEMORY, "B")
    graph = WeightedGraph(
        nodes={a: 0.0, b: 0.0},
        adjacency={a: ((b, 1.0),), b: ((a, 1.0),)},
    )
    outcome = run_ppr(
        graph, [Seed(a, "memory", 1, 1.0, 1.0)], alpha=0.85, iterations=1000,
        tolerance=1e-10,
    )
    assert outcome.converged
    assert outcome.scores[a] == pytest.approx(0.54054, abs=1e-4)
    assert outcome.scores[b] == pytest.approx(0.45946, abs=1e-4)
    assert outcome.total == pytest.approx(1.0)


def test_ppr_strategy_uses_weighted_graph_and_reports_unconverged():
    cfg = _config(ppr={"alpha": 0.85, "iterations": 500, "tolerance": 1e-10,
                       "bidirectional": True})
    scope_a = scope("a")
    a, b = NodeRef(scope_a, NodeKind.MEMORY, "A"), NodeRef(scope_a, NodeKind.MEMORY, "B")
    index = MemoryRelationIndex()
    index.apply(scope_a, delta(
        [node(scope_a, "A"), node(scope_a, "B")],
        [
            edge(scope_a, "R1", a, b, kind=EdgeKind.ASSOCIATE),
            edge(scope_a, "R2", b, a, kind=EdgeKind.ASSOCIATE),
        ],
    ))
    ctx = QueryContext(scope=scope_a, config=cfg)
    results = PprStrategy(cfg).expand(
        ctx, index.snapshot(ctx), [Seed(a, "memory", 1, 1.0, 1.0)]
    )
    scores = {c.memory.id: c.score for c in results.candidates}
    assert scores["A"] == pytest.approx(0.54054, abs=1e-4)
    assert scores["B"] == pytest.approx(0.45946, abs=1e-4)
    tight = _config(ppr={"alpha": 0.85, "iterations": 1, "tolerance": 1e-12,
                         "bidirectional": True})
    failed = PprStrategy(tight).expand(
        QueryContext(scope=scope_a, config=tight), index.snapshot(ctx),
        [Seed(a, "memory", 1, 1.0, 1.0)],
    )
    assert failed.status == "failed" and failed.truncated_reason == "not_converged"


def test_tree_rollup_then_one_layer_summary_down_multiplies_by_095():
    cfg = _config()
    scope_a = scope("a")
    s, m1, m2 = (NodeRef(scope_a, NodeKind.SUMMARY, "S"),
                 NodeRef(scope_a, NodeKind.MEMORY, "M1"),
                 NodeRef(scope_a, NodeKind.MEMORY, "M2"))
    nodes = [
        node(scope_a, "M1", kind=NodeKind.MEMORY, properties={"parent_id": "S"}),
        node(scope_a, "M2", kind=NodeKind.MEMORY, properties={"parent_id": "S"}),
        node(scope_a, "S", kind=NodeKind.SUMMARY, properties={"children": ["M1", "M2"]}),
    ]
    edges = [
        edge(scope_a, "H1", m1, s, kind=EdgeKind.HIERARCHY),
        edge(scope_a, "H2", m2, s, kind=EdgeKind.HIERARCHY),
    ]
    index = MemoryRelationIndex()
    index.apply(scope_a, delta(nodes, edges))
    ctx = QueryContext(scope=scope_a, config=cfg)
    seed = Seed(m1, "memory", 1, 1.0, 1.0)
    results = {c.memory.id: c.score for c in TreeStrategy(cfg).expand(
        ctx, index.snapshot(ctx), [seed]
    ).candidates}
    assert results["S"] == pytest.approx(1.0)
    assert results["M2"] == pytest.approx(0.95)


def test_flow_returns_shared_entity_and_removes_deleted_evidence():
    config = _config()
    config, index, coordinator, scope_a, scope_b, m1, m2, m4 = _zhang_case(config)
    domain = _Domain([m1, m2, m4])
    flow = UnifiedRetrievalFlow(index, config, domain_store=domain)
    parsed = ParsedQuery(raw="小张负责的项目现在哪里交付？", vector=[])
    base = [ScoredMemoryUnit(unit=m1, score=1.0, channel=RecallChannel.VECTOR)]
    outcome = flow.expand(scope_a, parsed, base)
    ids = [candidate.unit_id for candidate in outcome.candidates]
    assert "M2" in ids and "M1" in ids
    assert len(ids) == len(set(ids))
    assert outcome.diagnostics["status"] == "ran"
    coordinator.apply_units([m2], ChangeOperation.DELETE)
    deleted = flow.expand(scope_a, parsed, base)
    assert "M2" not in [candidate.unit_id for candidate in deleted.candidates]


def test_flow_no_seed_is_empty_and_switches_are_observable():
    config, index, coordinator, scope_a, scope_b, m1, m2, m4 = _zhang_case()
    flow = UnifiedRetrievalFlow(index, config, domain_store=_Domain([m1, m2, m4]))
    empty = flow.expand(scope_a, ParsedQuery(raw="无命中示例", vector=[]), [])
    assert empty.candidates == []
    assert empty.diagnostics["status"] == "empty"

    rules_only = _config(expand={
        "source": False, "rules": True, "time_bonus": False, "bfs": False,
        "ppr": False, "rollup": False, "down": False, "role_view": False,
        "related_children": False, "session_dense": False,
        "session_hierarchy": False, "session_graph": False,
    })
    config2, index2, _, scope_a2, _, m1a, m2a, m4a = _zhang_case(rules_only)
    flow2 = UnifiedRetrievalFlow(index2, config2, domain_store=_Domain([m1a, m2a, m4a]))
    outcome = flow2.expand(
        scope_a2, ParsedQuery(raw="小张负责", vector=[]),
        [ScoredMemoryUnit(unit=m1a, score=1.0, channel=RecallChannel.VECTOR)],
    )
    assert [c.unit_id for c in outcome.candidates] == ["M2"]
    assert outcome.diagnostics["strategies"]["rules"]["status"] == "ran"
    assert outcome.diagnostics["strategies"]["time_bonus"]["status"] == "not_applicable"
    off = _config(expand={
        "source": False, "rules": False, "time_bonus": True, "bfs": False,
        "ppr": False, "rollup": False, "down": False, "role_view": False,
        "related_children": False, "session_dense": False,
        "session_hierarchy": False, "session_graph": False,
    })
    config3, index3, _, scope_a3, _, m1b, m2b, m4b = _zhang_case(off)
    flow3 = UnifiedRetrievalFlow(index3, config3, domain_store=_Domain([m1b, m2b, m4b]))
    no_rules = flow3.expand(
        scope_a3, ParsedQuery(raw="小张负责", vector=[]),
        [ScoredMemoryUnit(unit=m1b, score=1.0, channel=RecallChannel.VECTOR)],
    )
    assert no_rules.candidates == []
    assert no_rules.diagnostics["strategies"]["rules"]["status"] == "not_applicable"


def test_fixed_seed_policy_uses_explicit_seed_and_role_policy_gates_edges():
    cfg = _config(seed_policy="fixed", expand={
        "source": False, "rules": False, "time_bonus": False, "bfs": True,
        "ppr": False, "rollup": False, "down": False, "role_view": True,
        "related_children": False, "session_dense": False,
        "session_hierarchy": False, "session_graph": False,
    })
    scope_a = scope("a")
    target_ref = NodeRef(scope_a, NodeKind.MEMORY, "M2")
    m1 = node(scope_a, "M1")
    m2 = node(scope_a, "M2")
    role_edge = EdgeRecord(
        ref=EdgeRef(scope_a, "role", "role-1"), src=NodeRef(scope_a, NodeKind.MEMORY, "M1"),
        dst=target_ref, kind=EdgeKind.ROLE, direction=EdgeDirection.FORWARD,
        origin=EdgeOrigin.REGISTRY, evidence=(NodeRef(scope_a, NodeKind.MEMORY, "M1"),),
        properties={"role": "delivery", "max_steps": 1},
    )
    index = MemoryRelationIndex()
    index.apply(scope_a, delta([m1, m2], [role_edge]))
    parsed = ParsedQuery(raw="小张负责", vector=[], extensions={
        "unified_seeds": [{
            "target": NodeRef(scope_a, NodeKind.MEMORY, "M1").to_dict(),
            "channel": "memory", "rank": 1, "score": 1.0,
        }],
    })
    flow = UnifiedRetrievalFlow(index, cfg, domain_store=_Domain([
        _unit("M1", scope_a, "A"), _unit("M2", scope_a, "B")
    ]))
    normal = flow.expand(scope_a, parsed, [])
    # Ordinary queries never traverse role edges, even with a fixed seed.
    assert "M2" not in [c.unit_id for c in normal.candidates]
    assert normal.diagnostics["strategies"]["role_view"]["status"] == "not_applicable"
    authorized = flow.expand(scope_a, ParsedQuery(
        raw="小张负责", vector=[], extensions={
            "unified_seeds": parsed.extensions["unified_seeds"],
            "role_policy": RolePolicy(
                authorized=True, duties=("execution",), max_steps=1,
            ),
        },
    ), [])
    assert "M2" in [c.unit_id for c in authorized.candidates]


def test_budget_and_visibility_exclude_unauthorized_nodes():
    cfg = _config()
    other = scope("a", user="other")
    scope_a = scope("a")
    m1 = node(scope_a, "M1", properties={"entity_ids": ["E1"]})
    hidden = node(other, "H1", properties={"entity_ids": ["E1"]})
    index = MemoryRelationIndex()
    index.apply(scope_a, delta([m1, hidden]))
    ctx = QueryContext(scope=scope_a, config=cfg)
    view = index.snapshot(ctx)
    assert NodeRef(other, NodeKind.MEMORY, "H1") not in view.nodes()
    seed = Seed(NodeRef(scope_a, NodeKind.MEMORY, "M1"), "memory", 1, 1.0, 1.0)
    result = RulesStrategy(cfg).expand(ctx, view, [seed])
    assert all(candidate.memory.id != "H1" for candidate in result.candidates)
