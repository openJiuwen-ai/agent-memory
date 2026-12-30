# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Document profile composition preserves host configuration and named overrides."""
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from jiuwen_memory_adapter.jiuwenswarm.pipeline_profiles import (
    configure_document_pipelines,
    configure_video_pipeline,
)


def test_profiles_preserve_existing_routes_and_component_parameters():
    baseline = {"index_builder": "documents", "retriever": "search", "evolver": "facts",
                "classifier": "labels"}
    config = {
        "pipeline": {"default": {"target": "metadata", "params": {
            "route_key": "pipeline", "fallback": "base",
            "profiles": {"base": baseline, "video": {**baseline, "evolver": "video"}},
        }}},
        "evolver": {"facts": {"target": "orchestrating", "params": {
            "extractor": "facts", "dedup": "existing", "index_builder": "documents",
        }}},
        "extractor": {"facts": {"target": "agent_llm", "params": {"llm": "host_model"}}},
        "dedup": {"existing": {"target": "shadow", "params": {"embedder": "host_embedder"}}},
    }
    original = deepcopy(config)
    result = configure_document_pipelines(config)
    assert config == original
    assert configure_document_pipelines(result) == result
    profiles = result["pipeline"]["default"]["params"]["profiles"]
    assert profiles["video"] == original["pipeline"]["default"]["params"]["profiles"]["video"]
    assert profiles["document_fact"]["retriever"] == "search"
    assert result["extractor"]["collective_turn"]["params"]["llm"] == "host_model"
    assert result["dedup"]["project_team"]["params"]["embedder"] == "host_embedder"
    assert profiles["document_fact"]["classifier"] == "labels"
    result["extractor"]["collective_turn"] = {"target": "another_extractor"}
    assert configure_document_pipelines(result)["extractor"]["collective_turn"] == {
        "target": "another_extractor",
    }


def test_http_sample_matches_sdk_document_profiles():
    path = Path(__file__).resolve().parents[3] / "deploy/local/document-memory-http.yaml"
    expected = yaml.safe_load(path.read_text(encoding="utf-8"))["memory_api"]
    baseline = deepcopy(expected)
    baseline.pop("pipeline")
    for section, names in {
        "extractor": ("document_fact", "collective_turn"),
        "evolver": ("document_fact",),
        "dedup": ("project_team",),
    }.items():
        for name in names:
            baseline[section].pop(name)
    assert configure_document_pipelines(baseline) == expected


@pytest.fixture
def profiles():
    return {
        "ingestor": {"default": {"target": "simple", "params": {"normalizer": "default"}}},
        "normalizer": {"default": "passthrough"},
        "llm": {}, "kv_store": {}, "extractor": {},
        "evolver": {"default": {"params": {}}},
        "pipeline": {"default": {"target": "metadata", "params": {
            "fallback": "custom", "routes": {"doc": "custom"},
            "profiles": {"custom": {"evolver": "text"}, "default": {"evolver": "doc"}},
        }}},
    }


@pytest.mark.parametrize("slot", [
    "asr.video", "extractor.video", "kv_store.video_messages",
    "llm.video_vision", "evolver.video", "pipeline.default.params.routes.video",
    "pipeline.default.params.profiles.video", "normalizer.default",
])
def test_explicit_component_prevents_any_video_injection(profiles, slot):
    group = profiles
    *path, name = slot.split(".")
    for key in path:
        group = group.setdefault(key, {})
    group[name] = {"target": "custom"}
    original = deepcopy(profiles)
    configure_video_pipeline(profiles, [], {})
    assert profiles == original


@pytest.mark.unit
def test_sdk_portal_leaves_explicit_video_pipeline_untouched(profiles, tmp_path, monkeypatch):
    from jiuwen_memory.api import Scope
    from jiuwen_memory_adapter.jiuwenswarm import sdk_video

    probe = (tmp_path / "shadow.db", lambda: False)
    monkeypatch.setattr(sdk_video, "_document_index_probe", lambda _: probe)
    profiles["globals"] = {}
    configure_video_pipeline(profiles, [], {"video_model": "host-vision", "asr_model": "host-asr"})
    original = deepcopy(profiles)
    owner = Scope(org="local", user="developer")
    assert sdk_video.prepare_sdk_video(profiles, "default", owner) is None
    assert profiles == original
    assert not list(tmp_path.glob(".portal-media-*"))


def test_explicit_routing_preserves_other_modalities(profiles):
    profiles["normalizer"]["default"] = {
        "target": "routing", "params": {"routes": {"image": "gallery"}},
    }
    original = deepcopy(profiles)
    configure_video_pipeline(profiles, [], {})
    assert profiles == original


@pytest.mark.parametrize("spec", [
    "passthrough", {"target": "passthrough"}, {"target": "passthrough", "params": {}},
])
@pytest.mark.parametrize("reference", ["default", "plain"])
def test_equivalent_passthrough_and_named_profiles(profiles, spec, reference):
    profiles["normalizer"][reference] = spec
    profiles["ingestor"]["default"]["params"]["normalizer"] = reference
    configure_video_pipeline(profiles, [], {})
    params = profiles["pipeline"]["default"]["params"]
    assert params["routes"] == {"doc": "custom", "video": "video"}
    assert params["fallback"] == "custom"
    assert params["profiles"]["default"] == {"evolver": "doc"}
    assert params["profiles"]["custom"] == {"evolver": "text"}
    active = profiles["ingestor"]["default"]["params"]["normalizer"]
    assert "video" in profiles["normalizer"][active]["params"]["routes"]
    original = deepcopy(profiles)
    configure_video_pipeline(profiles, [], {"video_model": "different"})
    assert profiles == original
