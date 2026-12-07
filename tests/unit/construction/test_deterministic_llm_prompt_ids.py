# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Lock deterministic short IDs and wall-clock normalization across LLM prompt builders."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.type_def import (
    HierarchyRef,
    HierarchyRole,
    MemoryTier,
    MemoryUnit,
    Scope,
    Segment,
    Temporal,
    TreeFact,
    TreeMemoryData,
)
from jiuwen_memory.construction.abstractor_impl.llm_abstractor import (
    AbstractionTarget,
    LLMAbstractor,
)
from jiuwen_memory.construction.associator_impl.llm_associator import (
    DiscoveryLayer,
    LLMAssociator,
    RelationCandidate,
    RelationType,
)
from jiuwen_memory.construction.entity_schema import EntitySchemaCatalog
from jiuwen_memory.construction.evolver_impl.conflict_consolidator import (
    Cluster,
    ConflictConsolidator,
)
from jiuwen_memory.construction.evolver_impl.schema_entity_resolver import (
    SchemaEntityResolver,
    _EntityView,
    _Observation,
)
from jiuwen_memory.construction.extractor_impl.entity_schema_extractor import (
    EntitySchemaExtractor,
    _format_source_messages,
    _normalize_property_source_ids,
)
from jiuwen_memory.construction.hierarchy_composer_impl.parent_enrichment import (
    ParentSummaryOptions,
    summarize_parent,
)
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore

pytestmark = pytest.mark.unit


class _RecordingLLM:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.prompts: list[str] = []

    def chat(self, messages, **_kwargs) -> str:
        self.prompts.append("\n---\n".join(msg.content for msg in messages))
        return self._responses.pop(0)

    def generate(self, prompt: str, **_kwargs) -> str:
        self.prompts.append(prompt)
        return self._responses.pop(0)


def _unit(
    unit_id: str,
    content: str,
    *,
    t_event: datetime | None = None,
    t_ingest: datetime | None = None,
    role: HierarchyRole | None = None,
) -> MemoryUnit:
    return MemoryUnit(
        id=unit_id,
        scope=Scope(org="acme", user="u1"),
        tier=MemoryTier.EPISODIC,
        segments=[Segment(content=content)],
        temporal=Temporal(t_event=t_event, t_ingest=t_ingest),
        hierarchy=HierarchyRef(role=role) if role is not None else HierarchyRef(),
    )


def test_llm_abstractor_prompt_hides_uuids_and_is_identical_across_runs() -> None:
    response = json.dumps([{"target": "summary", "content": "User likes tea", "confidence": 0.9}])
    llm_a = _RecordingLLM([response])
    llm_b = _RecordingLLM([response])
    u_a = [_unit("11111111-aaaa-4000-8000-000000000001", "Alice drinks oolong tea")]
    u_b = [_unit("ffffffff-zzzz-4000-8000-999999999999", "Alice drinks oolong tea")]

    # pylint: disable=protected-access
    out_a = LLMAbstractor(llm_a, SimpleNamespace())._llm_abstract_once(
        AbstractionTarget.SUMMARY, u_a
    )
    out_b = LLMAbstractor(llm_b, SimpleNamespace())._llm_abstract_once(
        AbstractionTarget.SUMMARY, u_b
    )

    assert llm_a.prompts == llm_b.prompts
    assert u_a[0].id not in llm_a.prompts[0]
    assert "[ID: u1]" in llm_a.prompts[0]
    assert out_a[0].source_unit_ids == [u_a[0].id]
    assert out_b[0].source_unit_ids == [u_b[0].id]


def test_llm_associator_prompts_hide_uuids_and_remap_refs_even_when_uuid_order_flips() -> None:
    verify_resp = json.dumps([
        {
            "source_id": "u1",
            "target_id": "u2",
            "relation": "similar_to",
            "valid": True,
            "adjusted_score": 0.9,
            "reason": "same topic",
        }
    ])
    deep_resp = json.dumps([
        {
            "source_id": "u1",
            "target_id": "u2",
            "relation": "follows_from",
            "confidence": 0.85,
            "evidence": "started then completed",
        }
    ])
    # Run A: first unit UUID < second unit UUID; Run B: reversed alphabetical order
    id_a1, id_a2 = "00000000-0000-4000-8000-000000000001", "ffffffff-ffff-4000-8000-ffffffffffff"
    id_b1, id_b2 = "ffffffff-ffff-4000-8000-ffffffffffff", "00000000-0000-4000-8000-000000000001"

    def run_once(id1: str, id2: str):
        llm = _RecordingLLM([verify_resp, deep_resp])
        assoc = LLMAssociator(llm, SimpleNamespace(), SimpleNamespace())
        u1 = _unit(id1, "Started marathon training")
        u2 = _unit(id2, "Completed marathon")
        unit_map = {id1: u1, id2: u2}
        cand = RelationCandidate(
            source_id=id1,
            target_id=id2,
            relation=RelationType.SIMILAR_TO,
            score=0.8,
            discovery_layer=DiscoveryLayer.L2,
        )
        # pylint: disable=protected-access
        verified = assoc._verify_one_batch(unit_map, [cand])
        deep = assoc._deep_discover_one_batch(unit_map, verified)
        return llm.prompts, verified, deep

    prompts_a, verified_a, deep_a = run_once(id_a1, id_a2)
    prompts_b, verified_b, deep_b = run_once(id_b1, id_b2)

    assert prompts_a == prompts_b
    for prompt in prompts_a:
        assert id_a1 not in prompt and id_a2 not in prompt
        assert "u1" in prompt and "u2" in prompt
    assert verified_a[0].verified is True and verified_a[0].source_id == id_a1
    assert verified_b[0].verified is True and verified_b[0].source_id == id_b1
    assert deep_a[0].source_id == id_a1 and deep_a[0].target_id == id_a2
    assert deep_b[0].source_id == id_b1 and deep_b[0].target_id == id_b2

    # 显式 JSON null（None）不应被转成字面量 "None"（即便存在 id="None" 的 unit 也不误匹配）
    null_verify_resp = json.dumps([
        {
            "source_id": None,
            "target_id": "u2",
            "relation": "similar_to",
            "valid": True,
            "adjusted_score": 0.99,
            "reason": "null source",
        }
    ])
    null_deep_resp = json.dumps([
        {
            "source_id": None,
            "target_id": "u2",
            "relation": "follows_from",
            "confidence": 0.9,
            "evidence": "null source",
        }
    ])
    null_assoc = LLMAssociator(
        _RecordingLLM([null_verify_resp, null_deep_resp]),
        SimpleNamespace(),
        SimpleNamespace(),
    )
    u_none = _unit("None", "First")
    u_other = _unit(id_a2, "Second")
    cand_xy = RelationCandidate(
        source_id="None",
        target_id=id_a2,
        relation=RelationType.SIMILAR_TO,
        score=0.8,
        discovery_layer=DiscoveryLayer.L2,
    )
    # pylint: disable=protected-access
    verified_null = null_assoc._verify_one_batch({"None": u_none, id_a2: u_other}, [cand_xy])
    assert verified_null[0].metadata["llm_verified"] == "false"
    assert null_assoc._deep_discover_one_batch({"None": u_none, id_a2: u_other}, [cand_xy]) == []


def test_entity_schema_extractor_uses_short_unit_refs_and_maps_back() -> None:
    u_a = _unit("aaaa1111-0000-4000-8000-000000000001", "Alice works as a teacher")
    u_b = _unit("bbbb2222-0000-4000-8000-000000000002", "Alice works as a teacher")

    formatted_a = _format_source_messages([u_a])
    formatted_b = _format_source_messages([u_b])
    assert formatted_a == formatted_b
    assert "[unit_id=u1]" in formatted_a
    assert u_a.id not in formatted_a

    catalog = EntitySchemaCatalog.from_data(
        [
            {
                "entity_type": "person",
                "dynamic_property": {"default_property": {"desc": "fallback"}},
            }
        ]
    )
    extractor = EntitySchemaExtractor(llm=_RecordingLLM([]), schema=catalog)
    raw_memory = {
        "entities": [
            {
                "name": "Alice",
                "entity_type": "person",
                "description": "Teacher",
                "aliases": [],
                "properties": [
                    {
                        "property_name": "default_property",
                        "value": "Alice works as a teacher",
                        "time": "",
                        "operation": "set",
                        "source_unit_ids": ["u1"],
                    }
                ],
            }
        ]
    }
    # pylint: disable=protected-access
    candidates, errors = extractor._build_candidates(raw_memory, [u_b])
    assert errors == []
    assert len(candidates) == 1
    assert candidates[0].source_unit_ids == [u_b.id]

    # 全链路回归：首条真实 unit.id 恰好为 "u2"，不得在 normalize_and_validate 后被二次映射
    alice = _unit("u2", "speaker=Alice: Alice likes oolong tea")
    bob = _unit("bob-real-id", "speaker=Bob: Bob likes coffee")
    full_response = json.dumps(
        {
            "entities": [
                {
                    "name": "Alice",
                    "entity_type": "person",
                    "description": "Tea drinker",
                    "aliases": [],
                    "properties": [
                        {
                            "property_name": "default_property",
                            "value": "Alice likes oolong tea",
                            "time": "",
                            "operation": "set",
                            "source_unit_ids": ["u1"],
                        }
                    ],
                }
            ]
        }
    )
    full_llm = _RecordingLLM([full_response])
    full_extractor = EntitySchemaExtractor(llm=full_llm, schema=catalog)
    # pylint: disable=protected-access
    extracted = full_extractor._extract_candidates(
        [alice, bob],
        [
            {
                "entity_type": "person",
                "dynamic_property": {"default_property": {"desc": "fallback"}},
            }
        ],
        dialogue_timestamp="2026-12-07",
        context=None,
    )
    assert len(extracted) == 1
    assert extracted[0].source_unit_ids == ["u2"]
    assert "bob-real-id" not in full_llm.prompts[0]

    # JSON null（None）在 source_unit_ids 中应按空值忽略，不得转成字面量 "None" 误拒
    source_map = {u_b.id: u_b}
    ref_map = {"u1": u_b.id}
    assert _normalize_property_source_ids(["u1", None, ""], source_map, ref_map) == [u_b.id]
    assert (
        _normalize_property_source_ids([None], source_map, ref_map)
        == "has invalid source_unit_ids: at least one id is required"
    )
    raw_memory["entities"][0]["properties"][0]["source_unit_ids"] = ["u1", None]
    # pylint: disable=protected-access
    null_candidates, null_errors = extractor._build_candidates(raw_memory, [u_b])
    assert null_errors == []
    assert null_candidates[0].source_unit_ids == [u_b.id]


def test_schema_entity_resolver_prompt_uses_short_entity_refs() -> None:
    resp = json.dumps({"action": "update", "target_entity_id": "e1"})
    llm_a = _RecordingLLM([resp])
    llm_b = _RecordingLLM([resp])
    obs = _Observation(
        name="Caro",
        normalized_name="caro",
        entity_type="person",
        description="Hiker",
        aliases=[],
        schema_name="default",
        units=[],
    )
    cand_a = _EntityView(
        entity_id="11111111-1111-4000-8000-000000000001",
        name="Caroline",
        normalized_name="caroline",
        entity_type="person",
        description="Hiker",
        aliases=[],
        schema_name="default",
    )
    cand_b = _EntityView(
        entity_id="99999999-9999-4000-8000-ffffffffffff",
        name="Caroline",
        normalized_name="caroline",
        entity_type="person",
        description="Hiker",
        aliases=[],
        schema_name="default",
    )
    resolver_a = SchemaEntityResolver(
        kv=InMemoryKVStore(),
        llm=llm_a,
        embedder=SimpleNamespace(),
        registry=SimpleNamespace(),
        enable_merge_decision=True,
    )
    resolver_b = SchemaEntityResolver(
        kv=InMemoryKVStore(),
        llm=llm_b,
        embedder=SimpleNamespace(),
        registry=SimpleNamespace(),
        enable_merge_decision=True,
    )

    # pylint: disable=protected-access
    target_a = resolver_a._llm_target(obs, [cand_a])
    target_b = resolver_b._llm_target(obs, [cand_b])

    assert llm_a.prompts == llm_b.prompts
    assert cand_a.entity_id not in llm_a.prompts[0]
    assert "id=e1;" in llm_a.prompts[0]
    assert target_a is cand_a and target_b is cand_b

    # 模型若将短编号 "e1" 填在 target_entity，须先精确命中 ref 而非子串误命中 "Phase1"
    phase_cand = _EntityView(
        entity_id="22222222-2222-4000-8000-000000000002",
        name="Phase1",
        normalized_name="phase1",
        entity_type="person",
        description="Stage",
        aliases=[],
        schema_name="default",
    )
    ref_in_name_resolver = SchemaEntityResolver(
        kv=InMemoryKVStore(),
        llm=_RecordingLLM([json.dumps({"action": "update", "target_entity": "e1"})]),
        embedder=SimpleNamespace(),
        registry=SimpleNamespace(),
        enable_merge_decision=True,
    )
    # pylint: disable=protected-access
    assert ref_in_name_resolver._llm_target(obs, [cand_a, phase_cand]) is cand_a


def test_conflict_consolidator_prompts_hide_uuids_and_wall_clock_ingest_time() -> None:
    rel_resp = json.dumps({
        "issue_groups": [
            {"issue_type": "conflict", "memory_ids": ["mem1", "mem2"], "confidence": "high"}
        ]
    })
    act_resp = json.dumps({
        "actions": [{"type": "archive", "unit_id": "mem1", "reason": "older"}]
    })
    t1 = datetime(2023, 1, 1, tzinfo=UTC)
    t2 = datetime(2024, 1, 1, tzinfo=UTC)

    def run_once(id1: str, id2: str, ingest_sec: int):
        llm = _RecordingLLM([rel_resp, act_resp])
        consolidator = ConflictConsolidator(kv=InMemoryKVStore(), llm=llm)
        u1 = _unit(
            id1,
            "Jon is a banker",
            t_event=t1,
            t_ingest=datetime(2026, 12, 7, 10, 0, ingest_sec, tzinfo=UTC),
        )
        u2 = _unit(
            id2,
            "Jon runs a bakery",
            t_event=t2,
            t_ingest=datetime(2026, 12, 7, 10, 1, ingest_sec, tzinfo=UTC),
        )
        cluster = Cluster(
            entity_id=f"ent-{id1}",
            property_name="occupation",
            entity_name="Jon",
            entity_type="person",
            memories=[u2, u1],  # intentionally reversed input order
        )
        # pylint: disable=protected-access
        ordered, id_to_ref, ref_to_id = consolidator._cluster_refs(cluster)
        groups = consolidator._detect_relations(cluster, ordered, id_to_ref, ref_to_id)
        assert groups is not None and len(groups) == 1
        actions = consolidator._plan_actions(cluster, groups[0], id_to_ref)
        assert actions is not None
        return llm.prompts, groups[0], actions, ref_to_id

    prompts_a, group_a, actions_a, refs_a = run_once(
        "aaaa-1111", "bbbb-2222", ingest_sec=11
    )
    prompts_b, group_b, actions_b, refs_b = run_once(
        "zzzz-9999", "0000-1111", ingest_sec=49
    )

    assert prompts_a == prompts_b
    for prompt in prompts_a:
        assert "aaaa-1111" not in prompt and "bbbb-2222" not in prompt
        assert "ingest_time=" not in prompt
        assert "memory_id=mem1" in prompt and "memory_id=mem2" in prompt
    assert group_a.memory_ids == ["aaaa-1111", "bbbb-2222"]
    assert group_b.memory_ids == ["zzzz-9999", "0000-1111"]
    assert refs_a[actions_a[0]["unit_id"]] == "aaaa-1111"
    assert refs_b[actions_b[0]["unit_id"]] == "zzzz-9999"


def test_parent_enrichment_hides_child_uuids() -> None:
    resp = json.dumps({"pattern": "Travel", "steps": "Visited Kyoto", "outcome": "Completed"})
    llm_a = _RecordingLLM([resp])
    llm_b = _RecordingLLM([resp])

    def build_child(uid: str) -> MemoryUnit:
        child = _unit(uid, "Day summary", role=HierarchyRole.SCENE)
        child.tree_memory = TreeMemoryData(
            facts=[TreeFact(source_id=uid, source_scope=child.scope, text="Visited Kyoto")]
        )
        return child

    parent_a = _unit("parent-a", "", role=HierarchyRole.EVENT)
    parent_b = _unit("parent-b", "", role=HierarchyRole.EVENT)
    child_a = build_child("11111111-aaaa-4000-8000-000000000001")
    child_b = build_child("99999999-ffff-4000-8000-ffffffffffff")

    summarize_parent(parent_a, [child_a], ParentSummaryOptions(mode="llm"), llm_a)
    summarize_parent(parent_b, [child_b], ParentSummaryOptions(mode="llm"), llm_b)

    assert llm_a.prompts == llm_b.prompts
    assert child_a.id not in llm_a.prompts[0]
    assert '"unit_id": "n1"' in llm_a.prompts[0]
