"""Strict unified index configuration parsing and binding."""

from __future__ import annotations

import json
from copy import deepcopy

import pytest

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.config import Config, UnifiedMemoryIndexProducer
from jiuwen_memory.config.unified_memory_index import (
    FULL_TEMPLATE,
    parse_unified_index_config,
    resolve_unified_index_config,
)
from tests.support.graphmem import ROOT

pytestmark = pytest.mark.unit


def test_full_template_round_trips_and_is_immutable():
    config = parse_unified_index_config(FULL_TEMPLATE)
    assert config.enabled
    assert config.to_dict() == FULL_TEMPLATE
    assert len(config.fingerprint) == 64
    with pytest.raises(TypeError):
        config.build["source"] = False  # type: ignore[index]


def test_partial_override_copies_complete_template():
    config = parse_unified_index_config({
        "version": 1,
        "enabled": True,
        "budget": {"hops": 5},
        "ppr": {"alpha": 0.5},
        "seeds": {"keyword": False},
    })
    assert config.budget_hops == 5
    assert config.budget_nodes == FULL_TEMPLATE["budget"]["nodes"]
    assert config.ppr_alpha == 0.5
    assert config.seeds["keyword"] is False
    assert config.seeds["memory"] is True


@pytest.mark.parametrize("params", [
    {"version": 2},
    {"version": 1, "unknown": True},
    {"version": 1, "budget": {"nodes": 0}},
    {"version": 1, "budget": {"nodes": -1}},
    {"version": 1, "budget": {"nodes": 1.5}},
    {"version": 1, "seed_policy": "sometimes"},
    {"version": 1, "tree_order": "random"},
    {"version": 1, "ppr": {"alpha": 1.0}},
    {"version": 1, "ppr": {"iterations": 0}},
    {"version": 1, "ppr": {"tolerance": float("nan")}},
    {"version": 1, "seed_weight": {"keyword": float("inf")}},
    {"version": 1, "seed_weight": {"keyword": 0}},
    {"version": 1, "seeds": {channel: False for channel in (
        "keyword", "memory", "source", "entity", "event", "relation", "summary")}},
    {"version": 1, "enabled": "yes"},
    {"version": 1, "rules": {"score_mode": "sum"}},
    {"version": 1, "rules": {"other": True}},
    {"version": 1, "evidence": {"other": True}},
    {"version": 1, "build": {"session_tree": "yes"}},
])
def test_rejects_invalid_or_unknown_fields(params):
    with pytest.raises(ValidationError):
        parse_unified_index_config(params)


def test_disabled_profile_bypasses_runtime():
    config = parse_unified_index_config({"version": 1, "enabled": False})
    assert config.enabled is False
    source = {
        "unified_memory_index": {"full": {"target": "config", "params": FULL_TEMPLATE}},
        "globals": {"unified_memory_index": "full"},
    }
    assert resolve_unified_index_config(source) is not None
    source["globals"]["unified_memory_index"] = {"default": "full"}
    assert resolve_unified_index_config(source, domain="document") is None
    source["unified_memory_index"]["full"]["params"] = {"version": 1, "enabled": False}
    assert resolve_unified_index_config(source) is None


def test_top_level_namespace_accepts_targetless_params():
    assert isinstance(UnifiedMemoryIndexProducer, type)
    config = Config.from_dict({
        "unified_memory_index": {"full": {"params": deepcopy(FULL_TEMPLATE)}},
        "globals": {"unified_memory_index": "full"},
    })
    context = config.context(known_top_names={"unified_memory_index"})
    assert context.lookup("unified_memory_index", "full").params["enabled"] is True
    resolved = resolve_unified_index_config(context)
    assert resolved is not None and resolved.name == "full"


def test_new_session_and_evidence_switches_parse():
    config = parse_unified_index_config({
        "version": 1, "enabled": True,
        "build": {"session_tree": False, "session_pairs": False},
        "edges": {"session_pair": False},
        "expand": {"related_children": False, "session_dense": False},
        "evidence": {"ordered_pack": False},
        "rules": {"score_mode": "additive"},
    })
    assert config.build_enabled("session_tree") is False
    assert config.build_enabled("session_pairs") is False
    assert config.edge_enabled("session_pair") is False
    assert config.expand_enabled("related_children") is False
    assert config.expand_enabled("session_dense") is False
    assert config.evidence_ordered_pack is False
    assert config.rules_score_mode == "additive"


def test_resolved_fingerprint_matches_full_json():
    full = json.loads((ROOT / "full.json").read_text(encoding="utf-8"))
    config = parse_unified_index_config(full)
    assert config.to_dict() == full
    assert config.strict is True
