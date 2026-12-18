"""Planner: extraction toggles, identity rules, hierarchy, temporal, roles and association."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime

import pytest

from jiuwen_memory.common.type_def import (
    EdgeKind,
    HierarchyKind,
    HierarchyRef,
    HierarchyRole,
    MemoryUnit,
    Segment,
    Temporal,
)
from jiuwen_memory.config.unified_memory_index import FULL_TEMPLATE, parse_unified_index_config
from jiuwen_memory.construction.unified_index.planner import UnifiedIndexPlanner
from tests.unit.retrieval.unified_index_fixtures import scope

pytestmark = pytest.mark.unit


def _config(**overrides):
    params = deepcopy(FULL_TEMPLATE)
    for group, values in overrides.items():
        if group in params and isinstance(params[group], dict):
            params[group].update(values)
        else:
            params[group] = values
    return parse_unified_index_config(params)


def _unit(unit_id="M1", *, session="a", **kwargs):
    defaults = {
        "id": unit_id,
        "scope": scope(session),
        "segments": [Segment(content="小张负责星河项目。")],
        "entities": ["小张", "星河项目"],
        "source_ref": "raw-1",
        "system_metadata": {
            "entity_canonical_ids": json.dumps({"小张": "E2", "星河项目": "E1"}),
        },
        "temporal": Temporal(t_event=datetime(2026, 1, 2, tzinfo=UTC)),
    }
    defaults.update(kwargs)
    return MemoryUnit(**defaults)


def _plan(unit, config, revision=1):
    planner = UnifiedIndexPlanner(config)
    from jiuwen_memory.common.type_def import ChangeOperation, NodeKind, NodeRef, SourceChange

    change = SourceChange(
        source=NodeRef(unit.scope, NodeKind.MEMORY, unit.id),
        operation=ChangeOperation.UPSERT,
        revision=revision,
        idempotency_key="k",
        payload=unit,
    )
    return planner.plan(change)


def test_full_plan_builds_nodes_edges_vectors_and_source_map():
    delta = _plan(_unit(), _config())
    kinds = {node.ref.kind.value for node in delta.nodes}
    assert {"memory", "source", "entity", "event"} <= kinds
    edge_kinds = {edge.kind for edge in delta.edges}
    assert {EdgeKind.MENTIONS, EdgeKind.EVENT, EdgeKind.TEMPORAL, EdgeKind.INFERRED} <= edge_kinds
    assert delta.source_map
    memory = next(node for node in delta.nodes if node.ref.kind.value == "memory")
    assert set(memory.properties["entity_ids"]) == {"E1", "E2"}
    assert memory.properties["event_time"].startswith("2026-01-02")


def test_disable_each_build_feature_stops_its_artifacts():
    unit = _unit()
    no_source = _plan(unit, _config(build={"source": False}))
    assert not any(node.ref.kind.value == "source" for node in no_source.nodes)
    assert not no_source.source_map

    no_entity = _plan(unit, _config(build={"entity": False}))
    assert not any(node.ref.kind.value == "entity" for node in no_entity.nodes)
    assert "entity_ids" in next(
        node for node in no_entity.nodes if node.ref.kind.value == "memory"
    ).properties
    assert next(
        node for node in no_entity.nodes if node.ref.kind.value == "memory"
    ).properties["entity_ids"] == []

    no_event = _plan(unit, _config(build={"event": False}))
    assert not any(node.ref.kind.value == "event" for node in no_event.nodes)
    assert EdgeKind.EVENT not in {edge.kind for edge in no_event.edges}

    no_temporal = _plan(unit, _config(build={"temporal": False}))
    assert EdgeKind.TEMPORAL not in {edge.kind for edge in no_temporal.edges}

    no_stored = _plan(unit, _config(build={"stored": False}))
    assert no_stored.edges == ()


def test_resolve_entity_off_never_merges_across_memories():
    shared = _config(build={"resolve_entity": False})
    first = _plan(_unit("M1"), shared)
    second = _plan(_unit("M2", session="b"), shared)
    ids_first = {
        node.ref.id for node in first.nodes if node.ref.kind.value == "entity"
    }
    ids_second = {
        node.ref.id for node in second.nodes if node.ref.kind.value == "entity"
    }
    assert ids_first.isdisjoint(ids_second)
    resolved = _config()
    a = _plan(_unit("M1"), resolved)
    b = _plan(_unit("M2", session="b"), resolved)
    assert (
        {node.ref.id for node in a.nodes if node.ref.kind.value == "entity"}
        & {node.ref.id for node in b.nodes if node.ref.kind.value == "entity"}
    ) == {"E1", "E2"}


def test_alias_merges_with_basis_and_same_name_hints_split_identity():
    alias = _unit(system_metadata={"entity_aliases": json.dumps({"星河": "星河项目"})},
                  entities=["星河"])
    delta = _plan(alias, _config())
    entity_ids = [node.ref.id for node in delta.nodes if node.ref.kind.value == "entity"]
    assert len(entity_ids) == 1
    base = _unit(system_metadata={"entity_identity_hints": "person-a"}, entities=["小张"])
    other = _unit(
        "M2", session="b", system_metadata={"entity_identity_hints": "person-b"},
        entities=["小张"],
    )
    a_ids = {node.ref.id for node in _plan(base, _config()).nodes
             if node.ref.kind.value == "entity"}
    b_ids = {node.ref.id for node in _plan(other, _config()).nodes
             if node.ref.kind.value == "entity"}
    assert a_ids.isdisjoint(b_ids)


def test_hierarchy_and_temporal_projection_edges():
    unit = _unit(hierarchy=HierarchyRef(
        kind=HierarchyKind.TIME, role=HierarchyRole.SNAPSHOT, parent_id="S1",
    ))
    delta = _plan(unit, _config())
    hierarchy = [edge for edge in delta.edges if edge.kind is EdgeKind.HIERARCHY]
    assert len(hierarchy) == 1
    assert hierarchy[0].dst.id == "S1" and hierarchy[0].dst.kind.value == "summary"
    memory = next(node for node in delta.nodes if node.ref.kind.value == "memory")
    assert memory.properties["parent_id"] == "S1"
    no_hierarchy = _plan(unit, _config(build={"hierarchy": False}))
    assert not any(edge.kind is EdgeKind.HIERARCHY for edge in no_hierarchy.edges)


def test_role_projection_and_revocation_are_recorded():
    role_relations = json.dumps([{
        "id": "role-1", "target_id": "T1", "role": "delivery",
        "relation_type": "owns", "status": "confirmed", "required_duty": "execution",
    }])
    unit = _unit(system_metadata={"role_relations": role_relations})
    delta = _plan(unit, _config())
    role_edges = [edge for edge in delta.edges if edge.kind is EdgeKind.ROLE]
    assert len(role_edges) == 1
    assert role_edges[0].properties["role"] == "delivery"
    revoked = _unit(system_metadata={"role_relations": json.dumps([{
        "id": "role-1", "target_id": "T1", "status": "revoked",
    }])})
    revoked_edges = [edge for edge in _plan(revoked, _config()).edges
                     if edge.kind is EdgeKind.ROLE]
    assert revoked_edges[0].status.value == "tombstone"
    assert not any(edge.kind is EdgeKind.ROLE for edge in _plan(
        unit, _config(build={"role_projection": False})
    ).edges)


def test_existing_associate_relation_unit_is_projected_authoritatively():
    relation = {
        "relation_id": "rel-1",
        "source": {"scope": {"org": "o", "space": "p", "user": "u", "agent": "bot", "session": "a"},
                   "unit_id": "M1"},
        "target": {"scope": {"org": "o", "space": "p", "user": "u", "agent": "bot", "session": "b"},
                   "unit_id": "M2"},
        "relation_type": "supports", "revision": 3, "status": "confirmed",
        "evidence_refs": [{
            "scope": {"org": "o", "space": "p", "user": "u", "agent": "bot",
                      "session": "a"},
            "unit_id": "M1",
        }],
    }
    unit = _unit("REL1", segments=[Segment(content=json.dumps(relation))])
    delta = _plan(unit, _config(), revision=4)
    edge = next(item for item in delta.edges if item.kind is EdgeKind.ASSOCIATE)
    assert edge.ref.id == "rel-1"
    assert edge.revision == 4
    assert edge.origin.value == "registry"
    no_associate = _plan(unit, _config(build={"associate": False}))
    assert not any(item.kind is EdgeKind.ASSOCIATE for item in no_associate.edges)
