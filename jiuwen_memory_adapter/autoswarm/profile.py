"""Reviewed Agent capability operations for the trusted AutoSwarm HTTP host."""

import re
from dataclasses import replace

from jiuwen_memory.api import (
    CAPABILITY_ACTOR,
    CAPABILITY_HOST,
    Context,
    PermissionDeniedError,
    Surface,
    ValidationError,
    new_request_context,
)

DIMENSIONS = ("development", "testing", "data", "research", "office", "multimodal")

_REQUIRED_FIELDS = frozenset({
    "provider", "outcome", "dimension", "score", "accepted", "task_id", "review_version",
})
_SAMPLE_FIELDS = _REQUIRED_FIELDS | {"model"}


def is_call_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"call_[a-f0-9]{32}", value) is not None


def handle_http(api, security, install, action, payload):
    if install.host != "autoswarm" or install.actor != security.auth.actor:
        raise PermissionDeniedError("Agent capabilities require the bound AutoSwarm installation")
    main = payload["main_agent"]
    scope = replace(install.actor, space=install.project)
    context = new_request_context(
        replace(security.auth, actor=scope), surface=Surface.INTERNAL,
        attributes={**security.attributes, CAPABILITY_HOST: install.host, CAPABILITY_ACTOR: main},
    )
    if action == "profile-search":
        result = api.search(
            payload["task_summary"], Context(scope),
            security=context, top_k=10,
            filters={"system_metadata.memory_type": {"eq": "agent_capability"},
                     "user_metadata.dimension": {"eq": payload["dimension"]}},
            hierarchy_kind=None, hierarchy_role=None,
        )
        return {"items": [{"content": item.content, "user_metadata": item.user_metadata}
                          for item in result.items], "errors": result.errors}
    options = {"memory_type": "agent_capability", "target_agent_id": payload["agent_id"],
               "source_app": "autoswarm"}
    sources = [{"id": payload["task_id"], "role": "assistant",
                "text": f"Task: {payload['task_summary']}\nReview: {payload['evidence']}"}]
    sample = {key: value for key, value in payload.items() if key in _SAMPLE_FIELDS}
    _validate_sample(main, sources, options, sample)
    units = api.add("", scope, security=context,
                    system_metadata={**options, "sources": sources}, user_metadata=sample)
    return {"status": "committed", "unit_ids": [unit.id for unit in units]}


def _positive_integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _valid_review(outcome, accepted, score) -> bool:
    if outcome not in ("completed", "failed") or not isinstance(accepted, bool):
        return False
    if not _positive_integer(score):
        return False
    if accepted:
        return outcome == "completed" and 3 <= score <= 5
    return score <= 2


def _valid_sample(sample: dict) -> bool:
    if not _REQUIRED_FIELDS.issubset(sample) or sample.keys() - _SAMPLE_FIELDS:
        return False
    provider = sample["provider"]
    if not isinstance(provider, str) or not provider.strip():
        return False
    if sample["dimension"] not in DIMENSIONS or not is_call_id(sample["task_id"]):
        return False
    model = sample.get("model", "")
    if not _positive_integer(sample["review_version"]) or not isinstance(model, str):
        return False
    return _valid_review(sample["outcome"], sample["accepted"], sample["score"])


def _valid_evidence(sources, task_id) -> bool:
    if not isinstance(sources, list) or len(sources) != 1:
        return False
    source = sources[0]
    if not isinstance(source, dict) or source.keys() != {"id", "role", "text"}:
        return False
    if source["role"] != "assistant" or source["id"] != task_id:
        return False
    text = source["text"]
    return isinstance(text, str) and bool(text.strip()) and len(text) <= 4000


def _validate_sample(main, sources, options, user_metadata):
    target = options.get("target_agent_id", "")
    expected = {"memory_type": "agent_capability", "target_agent_id": target,
                "source_app": "autoswarm"}
    if options != expected or not is_call_id(target) or target == main:
        raise ValidationError("invalid agent capability target")
    if not isinstance(user_metadata, dict):
        raise ValidationError("Agent capability sample metadata is required")
    if not _valid_sample(user_metadata):
        raise ValidationError("invalid agent capability sample")
    if not _valid_evidence(sources, user_metadata["task_id"]):
        raise ValidationError("agent capability requires one reviewed evidence segment")
