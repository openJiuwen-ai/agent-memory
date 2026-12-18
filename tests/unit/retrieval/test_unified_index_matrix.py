"""Configuration matrix: every profile runs without silent fallback or hidden calls."""

from __future__ import annotations

import pytest

from jiuwen_memory.common.type_def import (
    EdgeDirection,
    EdgeKind,
    EdgeRecord,
    EdgeRef,
    IndexDelta,
    MemoryUnit,
    NodeKind,
    NodeRef,
    ParsedQuery,
    RecallChannel,
    ScoredMemoryUnit,
    Segment,
    VectorEntry,
)
from jiuwen_memory.config.unified_memory_index import parse_unified_index_config
from jiuwen_memory.retrieval.unified_index.flow import UnifiedRetrievalFlow
from jiuwen_memory.retrieval.unified_index.role import RolePolicy
from jiuwen_memory.storage.relation_index_impl.memory_relation_index import MemoryRelationIndex
from tests.support.graphmem.profiles import profiles
from tests.unit.retrieval.unified_index_fixtures import edge, node, ref, scope

pytestmark = pytest.mark.unit

PROFILES = list(profiles())


def _scope():
    return scope("a")


class _Domain:
    def __init__(self, units):
        self._units = {unit.id: unit for unit in units}

    def get_for_recall(self, query_scope, ids):
        return [self._units[unit_id] for unit_id in ids if unit_id in self._units]


def _fixture():
    scope_a = _scope()
    m1_ref = ref(scope_a, "M1")
    m2_ref = ref(scope_a, "M2")
    entity = ref(scope_a, "E1", NodeKind.ENTITY)
    summary = ref(scope_a, "S", NodeKind.SUMMARY)
    source = ref(scope_a, "RAW1", NodeKind.SOURCE)
    event = ref(scope_a, "EV1", NodeKind.EVENT)
    nodes = [
        node(scope_a, "M1", text="小张负责星河项目", properties={
            "entity_ids": ["E1"], "scenes": ["delivery"],
            "event_time": "2026-01-01T00:00:00+00:00",
        }),
        node(scope_a, "M2", text="星河项目在深圳交付", properties={
            "entity_ids": ["E1"], "scenes": ["delivery"], "parent_id": "S",
            "event_time": "2026-01-03T00:00:00+00:00",
        }),
        node(scope_a, "E1", kind=NodeKind.ENTITY, text="星河项目",
             properties={"canonical_id": "E1"}),
        node(scope_a, "S", kind=NodeKind.SUMMARY, text="星河项目进展",
             properties={"children": ["M1", "M2"]}),
        node(scope_a, "RAW1", kind=NodeKind.SOURCE, text="小张负责星河项目"),
        node(scope_a, "EV1", kind=NodeKind.EVENT, text="交付事件"),
    ]
    edges = [
        edge(scope_a, "MENT1", m1_ref, entity, kind=EdgeKind.MENTIONS, evidence=(m1_ref,)),
        edge(scope_a, "MENT2", m2_ref, entity, kind=EdgeKind.MENTIONS, evidence=(m2_ref,)),
        edge(scope_a, "H1", m2_ref, summary, kind=EdgeKind.HIERARCHY, evidence=(m2_ref,)),
        edge(scope_a, "EV", m1_ref, event, kind=EdgeKind.EVENT, evidence=(m1_ref,)),
        edge(scope_a, "TEMP", m1_ref, event, kind=EdgeKind.TEMPORAL, evidence=(m1_ref,)),
        edge(scope_a, "ASSOC", m1_ref, m2_ref, kind=EdgeKind.ASSOCIATE, evidence=(m1_ref,)),
        edge(scope_a, "EVID", m1_ref, source, kind=EdgeKind.EVIDENCE, evidence=(m1_ref,)),
        EdgeRecord(
            ref=EdgeRef(scope_a, "role", "ROLE1"), src=m1_ref, dst=m2_ref,
            kind=EdgeKind.ROLE, direction=EdgeDirection.FORWARD,
            evidence=(m1_ref,), properties={"role": "delivery", "max_steps": 2},
        ),
    ]
    vectors = [
        VectorEntry(source, "小张负责星河项目", (1.0, 0.0)),
        VectorEntry(entity, "星河项目", (1.0, 0.0)),
        VectorEntry(event, "交付事件", (1.0, 0.0)),
        VectorEntry(summary, "星河项目进展", (1.0, 0.0)),
        VectorEntry(edges[5].ref, "supports", (1.0, 0.0)),
    ]
    index = MemoryRelationIndex()
    index.apply(scope_a, IndexDelta(
        nodes=tuple(nodes), edges=tuple(edges), vectors=tuple(vectors),
        source_map=((m1_ref, source),),
    ))
    unit_m1 = MemoryUnit(
        id="M1", scope=scope_a, segments=[Segment(content="小张负责星河项目")],
        system_metadata={"infer": False},
    )
    unit_m2 = MemoryUnit(
        id="M2", scope=scope_a, segments=[Segment(content="星河项目在深圳交付")],
        system_metadata={"infer": False},
    )
    base = [
        ScoredMemoryUnit(unit=unit_m1, score=1.0, channel=RecallChannel.VECTOR),
        ScoredMemoryUnit(unit=unit_m1, score=1.0, channel=RecallChannel.KEYWORD),
    ]
    parsed = ParsedQuery(
        raw="小张负责的项目现在哪里交付？",
        vector=[1.0, 0.0],
        extensions={
            "unified_seeds": [{
                "target": NodeRef(scope_a, NodeKind.MEMORY, "M1").to_dict(),
                "channel": "memory", "rank": 1, "score": 1.0,
            }],
            "role_policy": RolePolicy(authorized=True, duties=("*",), max_steps=2),
        },
    )
    return index, scope_a, unit_m1, unit_m2, base, parsed


@pytest.mark.parametrize("name,params", PROFILES, ids=[name for name, _ in PROFILES])
def test_profile_matrix_has_no_hidden_fallback(name, params):
    config = parse_unified_index_config(params)
    if not config.enabled:
        assert name == "baseline"
        return
    index, scope_a, unit_m1, unit_m2, base, parsed = _fixture()
    flow = UnifiedRetrievalFlow(index, config, domain_store=_Domain([unit_m1, unit_m2]))
    outcome = flow.expand(scope_a, parsed, base)
    diagnostics = outcome.diagnostics
    assert diagnostics["actual_mode"] in {"unified", "fallback"}
    assert diagnostics["config_version"] == config.fingerprint
    if diagnostics["actual_mode"] == "fallback":
        assert diagnostics["fallback_reason"]
    for key in (
        "source", "rules", "time_bonus", "bfs", "ppr", "rollup", "down", "role_view",
        "related_children", "session_dense", "session_hierarchy", "session_graph",
    ):
        expected = "not_applicable" if (
            not config.expand_enabled(key)
            or (key == "time_bonus" and not (config.expand_enabled("time_bonus")
                                             and config.expand_enabled("rules")))
        ) else None
        if expected:
            assert diagnostics["strategies"][key]["status"] == "not_applicable"
    seed_channels = diagnostics.get("seed_channels", {})
    for channel in config.seeds:
        if not config.seeds[channel]:
            assert channel not in seed_channels
    assert diagnostics["seed_policy"] == config.seed_policy
    assert diagnostics["tree_order"] == config.tree_order
    assert diagnostics["candidate_counts"]["returned"] <= config.budget_candidates


def test_all_profile_names_are_unique_and_complete():
    names = [name for name, _ in PROFILES]
    assert len(names) == len(set(names)) == 56
    expected = {"full", "rules", "baseline", "tree_first", "graph_first", "rules.additive"}
    assert expected <= set(names)
    assert sum(name.startswith("without.") for name in names) == 44

