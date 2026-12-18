"""Real MD and KV execution through MemoryAPI with the full unified profile."""

from __future__ import annotations

import json
from copy import deepcopy

import pytest

from jiuwen_memory.api import (
    Context,
    DeleteSelector,
    Scope,
    assemble,
    internal_context,
)
from jiuwen_memory.common.security.types import Role
from jiuwen_memory.config.unified_memory_index import parse_unified_index_config
from tests.support.graphmem import ROOT
from tests.support.scoped_authenticator import ScopedAuthenticator

pytestmark = pytest.mark.integration

FULL = json.loads((ROOT / "full.json").read_text(encoding="utf-8"))


def _config(tmp_path, mode: str, *, unified: bool = True) -> dict:
    config: dict = {}
    if mode == "document":
        config = {
            "globals": {
                "write_document": True,
                "watch_document": False,
                "vector_enabled": False,
            },
            "markdown_store": {"default": {"target": "local", "params": {"root": str(tmp_path)}}},
            "shadow_index": {"default": {"target": "sqlite", "params": {}}},
            "constructor": {"default": {"target": "document"}},
            "engine": {"default": {"target": "cloud", "params": {
                "ingestor": "default",
                "index_builder": "default",
                "retriever": "default",
                "scheduler": "default",
                "evolver": "default",
                "lifecycle": "default",
                "job_factory": "default",
            }}},
            "store_manager": {"default": {"target": "composite", "params": {
                "domain_stores": {"default": {
                    "kv_store": "default",
                    "shadow_recaller": "shadow",
                    "preferred_retrieval_pipeline": "recall_and_get_rank",
                }},
            }}},
            "recaller": {"shadow": {"target": "shadow"}},
        }
    if unified:
        config.setdefault("globals", {})["unified_memory_index"] = "full"
        config["unified_memory_index"] = {"full": {"params": deepcopy(FULL)}}
    return config


def _security():
    return internal_context(ScopedAuthenticator(Scope(org="o", user="u"), role=Role.ROOT))


def _add_memories(api, security):
    scope_a = Scope(org="o", user="u", agent="a", session="a")
    scope_b = Scope(org="o", user="u", agent="a", session="b")
    m1 = api.add(
        "小张负责星河项目。", scope_a, security=security,
        system_metadata={
            "infer": False,
            "entity_canonical_ids": json.dumps({"小张": "E2", "星河项目": "E1"}),
        },
    )[0]
    m2 = api.add(
        "星河项目在深圳交付。", scope_b, security=security,
        system_metadata={
            "infer": False,
            "entity_canonical_ids": json.dumps({"星河项目": "E1"}),
        },
    )[0]
    return scope_a, scope_b, m1, m2


@pytest.mark.parametrize("mode", ["kv", "document"])
def test_full_profile_returns_related_memory_from_real_storage(tmp_path, mode):
    api = assemble(config=_config(tmp_path, mode))
    security = _security()
    try:
        scope_a, scope_b, m1, m2 = _add_memories(api, security)
        result = api.search(
            "小张负责的项目现在哪里交付？", Context(scope_a), security=security,
            with_trajectory=True, top_k=5,
        )
        ids = [item.unit_id for item in result.items]
        assert m1.id in ids
        assert m2.id in ids
        steps = [step for step in result.trajectory if step.stage == "unified_expand"]
        assert steps and steps[0].detail["actual_mode"] == "unified"
        assert steps[0].detail["status"] == "ran"
        assert steps[0].detail["config_version"] == parse_unified_index_config(FULL).fingerprint
        pack = result.evidence_pack
        assert pack is not None
        assert pack.complete
        assert [item.memory_id for item in pack.items] == ids
        assert pack.used_tokens <= pack.token_budget
        assert pack.native_reserve_tokens > 0
    finally:
        api.close()


@pytest.mark.parametrize("mode", ["kv", "document"])
def test_disable_new_index_preserves_old_result(tmp_path, mode):
    baseline = assemble(config=_config(tmp_path / "base", mode, unified=False))
    enabled = assemble(config=_config(tmp_path / "full", mode))
    security = _security()
    try:
        scope_a, _, m1, m2 = _add_memories(baseline, security)
        old = baseline.search(
            "小张负责的项目现在哪里交付？", Context(scope_a), security=security,
            with_trajectory=True, top_k=5,
        )
        scope_a2, _, m1b, m2b = _add_memories(enabled, security)
        new = enabled.search(
            "小张负责的项目现在哪里交付？", Context(scope_a2), security=security,
            with_trajectory=True, top_k=5,
        )
        assert any(step.stage == "unified_expand" for step in new.trajectory)
        assert not any(step.stage == "unified_expand" for step in old.trajectory)
        # With the new path disabled the base flow still finds the direct hit.
        assert m1.id in [item.unit_id for item in old.items]
        # Full profile adds the related memory while keeping the direct hit first-class.
        assert m2b.id in [item.unit_id for item in new.items]
    finally:
        baseline.close()
        enabled.close()


@pytest.mark.parametrize("mode", ["kv", "document"])
def test_deletion_removes_graph_evidence_result(tmp_path, mode):
    api = assemble(config=_config(tmp_path, mode))
    security = _security()
    try:
        scope_a, scope_b, m1, m2 = _add_memories(api, security)
        before = api.search(
            "小张负责的项目现在哪里交付？", Context(scope_a), security=security, top_k=5,
        )
        assert m2.id in [item.unit_id for item in before.items]
        api.delete(DeleteSelector(unit_ids=[m2.id], scope=scope_b), security=security)
        after = api.search(
            "小张负责的项目现在哪里交付？", Context(scope_a), security=security, top_k=5,
        )
        assert m2.id not in [item.unit_id for item in after.items]
    finally:
        api.close()


@pytest.mark.parametrize("mode", ["kv", "document"])
def test_session_strategies_run_with_explicit_turn_metadata(tmp_path, mode):
    api = assemble(config=_config(tmp_path, mode))
    security = _security()
    scope_a = Scope(org="o", user="u", agent="a", session="session-a")
    try:
        m1 = api.add(
            "小张负责星河项目。", scope_a, security=security,
            system_metadata={
                "infer": False, "turn_id": "t1",
                "entity_canonical_ids": json.dumps({"小张": "E2", "星河项目": "E1"}),
            },
        )[0]
        m2 = api.add(
            "星河项目在深圳交付。", scope_a, security=security,
            system_metadata={
                "infer": False, "turn_id": "t2",
                "entity_canonical_ids": json.dumps({"星河项目": "E1"}),
            },
        )[0]
        result = api.search(
            "小张负责的项目现在哪里交付？", Context(scope_a), security=security,
            with_trajectory=True, top_k=5,
        )
        ids = [item.unit_id for item in result.items]
        assert m1.id in ids and m2.id in ids
        step = next(step for step in result.trajectory if step.stage == "unified_expand")
        assert step.detail["actual_mode"] == "unified"
        assert step.detail["status"] == "ran"
        assert result.evidence_pack is not None and result.evidence_pack.complete
    finally:
        api.close()
