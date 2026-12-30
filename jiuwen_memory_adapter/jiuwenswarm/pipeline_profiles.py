# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Named document write profiles, shared by SDK and HTTP service composition."""
from __future__ import annotations

from copy import deepcopy
from typing import Any

DOCUMENT_FACT = "document_fact"


def _component(config: dict, section: str, reference: str | dict, target: str) -> dict:
    raw = reference if isinstance(reference, dict) else config.get(section, {}).get(reference, {})
    result = deepcopy(raw) if isinstance(raw, dict) else {"target": raw}
    result["target"] = target
    result.setdefault("params", {})
    return result


def configure_document_pipelines(config: dict[str, Any]) -> dict[str, Any]:
    """Return a fresh config; preserve explicit named overrides and existing routes.

    Ordinary SDK providers call this after loading their baseline. HTTP deployments
    can use the same function before assembling the service runtime.
    """
    result = deepcopy(config)
    pipeline = result.setdefault("pipeline", {}).setdefault("default", {
        "target": "metadata", "params": {},
    })
    if not isinstance(pipeline, dict) or pipeline.get("target") != "metadata":
        raise ValueError("Document profiles require the metadata pipeline")
    params = pipeline.setdefault("params", {})
    if params.setdefault("route_key", "pipeline") != "pipeline":
        raise ValueError("Document profiles require route_key=pipeline")
    params.setdefault("strict_routes", True)
    fallback = params.setdefault("fallback", "default")
    profiles = params.setdefault("profiles", {})
    baseline = profiles.setdefault(fallback, {
        "index_builder": "default", "retriever": "default", "evolver": "default",
        "classifier": "default",
    })
    _configure_components(result, baseline)
    profiles.setdefault(DOCUMENT_FACT, {**baseline, "evolver": DOCUMENT_FACT})
    return result


def _configure_components(config: dict, baseline: dict) -> None:
    evolver_name = baseline["evolver"]
    raw = config.get("evolver", {}).get(evolver_name, {})
    evolver = deepcopy(raw) if isinstance(raw, dict) else {"target": raw}
    evolver.setdefault("target", "orchestrating")
    params = evolver.setdefault("params", {})
    params.setdefault("index_builder", baseline["index_builder"])
    extractor_name = params.get("extractor", "default")
    dedup_name = params.get("dedup", "default")
    dedup = _component(config, "dedup", dedup_name, "project_team")
    config.setdefault("dedup", {}).setdefault("project_team", dedup)
    collective = _component(config, "extractor", extractor_name, "team_llm")
    collective["params"].setdefault("llm", "default")
    config.setdefault("extractor", {}).setdefault("collective_turn", collective)
    extractor = _component(config, "extractor", extractor_name, DOCUMENT_FACT)
    config.setdefault("extractor", {}).setdefault(DOCUMENT_FACT, extractor)
    params.update(extractor=DOCUMENT_FACT, dedup="project_team")
    config.setdefault("evolver", {}).setdefault(DOCUMENT_FACT, evolver)


def _normalizer_reference(config):
    ingestor = config.get("ingestor", {}).get("default", {})
    if isinstance(ingestor, dict):
        return ingestor.get("params", {}).get("normalizer", "default")
    return "default"


def video_profile_conflict(config: dict) -> str:
    """Only extend an unclaimed video profile and a plain passthrough normalizer."""
    slots = {
        "asr": "video", "llm": "video_vision", "extractor": "video",
        "kv_store": "video_messages", "evolver": "video",
    }
    for group, name in slots.items():
        if name in config.get(group, {}):
            return f"{group}.{name}"
    pipeline = config.get("pipeline", {}).get("default", {})
    if not isinstance(pipeline, dict) or pipeline.get("target", "metadata") != "metadata":
        return "pipeline.default"
    params = pipeline.get("params", {})
    for field in ("routes", "profiles"):
        if "video" in params.get(field, {}):
            return f"pipeline.default.params.{field}.video"
    normalizers = config.get("normalizer", {})
    reference = _normalizer_reference(config)
    if not isinstance(reference, str):
        return "ingestor.default.params.normalizer"
    if reference != "default" and "swarm_video" in normalizers:
        return "normalizer.swarm_video"
    spec = normalizers.get(reference, "passthrough" if reference == "default" else None)
    if spec == "passthrough" or spec in (
        {"target": "passthrough"}, {"target": "passthrough", "params": {}},
    ):
        return ""
    return "normalizer.default"


def configure_deferred_video_pipeline(config: dict[str, Any], bindings: list[dict]) -> bool:
    """Install an idle route for hosts that can activate both models from the Portal."""
    if video_profile_conflict(config):
        return False
    configure_video_pipeline(config, bindings, None)
    return True


def configure_video_pipeline(
    config: dict[str, Any], bindings: list[dict], values: dict | None, *,
    asr_provider: str = "openai_transcription",
) -> None:
    """Attach the Swarm video profile using only host-resolved inputs."""
    conflict = video_profile_conflict(config)
    if conflict:
        return
    ports = {"defer_models": True}
    if values is not None:
        ports = {"asr_port": "video", "vlm_port": "video_vision"}
        config.setdefault("asr", {})["video"] = {"target": asr_provider, "params": {
            "asr_base_url": values.get("asr_base_url", ""),
            "asr_model": values.get("asr_model", ""),
            "asr_api_key": values.get("asr_api_key", ""),
        }}
        config["llm"]["video_vision"] = {"target": "openai", "params": {
            "llm_base_url": values.get("video_base_url", ""),
            "llm_model": values.get("video_model", ""),
            "llm_api_key": values.get("video_api_key", ""), "llm_temperature": 0.0,
        }}
    name = "default"
    if _normalizer_reference(config) != "default":
        name = "swarm_video"
        config["ingestor"]["default"]["params"]["normalizer"] = name
    config.setdefault("normalizer", {})[name] = {"target": "routing", "params": {
        "routes": {"video": {"target": "video", "params": {
            **ports, "llm_port": "default",
            "local_media_roots": bindings,
        }}},
    }}
    config["kv_store"]["video_messages"] = "memory"
    config["extractor"]["video"] = "video_memory"
    config["evolver"]["video"] = {"target": "orchestrating", "params": {
        **config["evolver"]["default"]["params"],
        "extractor": "video", "message_store": "video_messages",
        "related_memories_top_k": 0,
        "layer_annotator": None, "dedup_extract": False,
    }}
    pipeline = config.setdefault("pipeline", {}).setdefault("default", {"target": "metadata"})
    params = pipeline.setdefault("params", {})
    params.setdefault("route_key", "pipeline")
    params.setdefault("fallback", "default")
    params.setdefault("routes", {})["video"] = "video"
    profiles = params.setdefault("profiles", {})
    profiles.setdefault(params["fallback"], {
        "index_builder": "default", "retriever": "default", "evolver": "default",
        "classifier": "default",
    })
    profiles["video"] = {
        "index_builder": "default", "retriever": "default", "evolver": "video",
    }
