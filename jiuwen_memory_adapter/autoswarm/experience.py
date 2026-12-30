"""AutoSwarm-only experience configuration and authenticated trajectory boundary."""

import copy
import dataclasses
import json
import re
import secrets

from jiuwen_memory.api import Context, Scope, ValidationError
from jiuwen_memory_entry.local.home import _write_private
from jiuwen_memory_entry.local.install import _settings, _settings_lock, _write_settings

NAME = "autoswarm_experience"
SPACE = "autoswarm-experience"
_IDENTITY = re.compile(r"[A-Za-z0-9_-]{1,160}")


def configure(home) -> bool:
    """Add named components to this AutoSwarm home, preserving existing configuration."""
    with _settings_lock(home):
        settings = _settings(home)
        local = settings.setdefault("local", {})
        if local.get(NAME) == 1:
            return False
        memory = settings["memory_api"]
        pipeline = memory.get("pipeline", {}).get("default")
        if pipeline is not None and (
            not isinstance(pipeline, dict) or pipeline.get("target") != "metadata"
        ):
            raise ValidationError("AutoSwarm experience requires a metadata pipeline")
        # A separately configured experience deployment keeps its own policy.
        if memory.get("globals", {}).get("experience"):
            if not isinstance(pipeline, dict) or "experience" not in (
                pipeline.get("params", {}).get("profiles", {})
            ):
                raise ValidationError("Existing experience configuration needs its write profile")
            local[NAME] = 1
            _write_settings(home, settings)
            return False
        memory.setdefault("globals", {})["experience"] = {
            "default_space": SPACE,
            "skill": False,
        }
        key_path = home.data_dir / "autoswarm-experience-author.key"
        key_path.parent.mkdir(parents=True, exist_ok=True)
        if not key_path.exists():
            _write_private(key_path, secrets.token_hex(32))
        author_key = key_path.read_text(encoding="utf-8").strip()
        components = {
            "extractor": {"target": "experience", "params": {"llm": "default"}},
            "appraiser": {
                "target": "experience",
                "params": {
                    "llm": "default",
                    "author_key": author_key,
                },
            },
            "dedup": {
                "target": "shadow",
                "params": {
                    "embedder": "default",
                    "dedup_tier_filter": True,
                },
            },
            "evolver": {
                "target": "dynamic",
                "params": {
                    "index_builder": "default",
                    "extractor": NAME,
                    "appraiser": NAME,
                    "dedup": NAME,
                    "llm": "default",
                    "dedup_decisions": {
                        "experience_fact": ["add", "noop", "supersede"],
                        "experience_tip": ["add", "noop"],
                    },
                },
            },
        }
        for kind, spec in components.items():
            group = memory.setdefault(kind, {})
            if NAME in group:
                raise ValidationError(f"Reserved AutoSwarm experience component exists: {kind}")
            group[NAME] = spec
        retriever = copy.deepcopy(memory["retriever"]["default"])
        if not isinstance(retriever, dict) or retriever.get("target") != "pipeline":
            raise ValidationError("AutoSwarm experience requires a pipeline retriever")
        retriever.setdefault("params", {})["selector_enabled"] = True
        if NAME in memory["retriever"]:
            raise ValidationError("Reserved AutoSwarm experience retriever already exists")
        memory["retriever"][NAME] = retriever
        if pipeline is None:
            pipeline = {
                "target": "metadata",
                "params": {
                    "fallback": "default",
                    "profiles": {
                        "default": {
                            "index_builder": "default",
                            "retriever": "default",
                            "evolver": "default",
                            "classifier": "default",
                        }
                    },
                },
            }
            memory.setdefault("pipeline", {})["default"] = pipeline
        pipeline.setdefault("params", {}).setdefault("profiles", {})["experience"] = {
            "index_builder": "default",
            "retriever": NAME,
            "evolver": NAME,
        }
        engine = memory["engine"]["default"]
        if not isinstance(engine, dict):
            raise ValidationError("AutoSwarm experience requires explicit engine configuration")
        engine.setdefault("params", {})["pipeline"] = "default"
        local[NAME] = 1
        _write_settings(home, settings)
        return True


def validate_trajectory(body) -> tuple[str, int]:
    """Validate a retained request even when its installation is no longer available."""
    allowed = {"trajectory_id", "previous_trajectory_id", "session_id", "trajectory"}
    if body.keys() - allowed or not {"trajectory_id", "session_id", "trajectory"} <= body.keys():
        raise ValidationError("Invalid AutoSwarm trajectory fields")
    for key in ("trajectory_id", "session_id", "previous_trajectory_id"):
        if key in body and not (isinstance(body[key], str) and _IDENTITY.fullmatch(body[key])):
            raise ValidationError(f"Invalid {key}")
    trajectory = body["trajectory"]
    if not isinstance(trajectory, dict) or trajectory.keys() - {"messages", "context", "retrieved"}:
        raise ValidationError("Invalid AutoSwarm trajectory")
    messages = trajectory.get("messages")
    if not isinstance(messages, list) or not messages or len(messages) > 450:
        raise ValidationError("Invalid AutoSwarm trajectory messages")
    calls = 0
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in {
            "user",
            "assistant",
            "tool",
        }:
            raise ValidationError("Invalid AutoSwarm trajectory role")
        calls += len(message.get("tool_calls") or [])
    content = json.dumps(trajectory, ensure_ascii=False)
    if len(content.encode("utf-8")) > 1024 * 1024:
        raise ValidationError("AutoSwarm trajectory exceeds 1 MiB")
    return content, calls


def skipped(reason: str) -> dict:
    """Acknowledge a terminal skip so the outbox will not retry after a policy change."""
    return {"status": "processed", "created": 0, "unit_ids": [], "reason": reason}


def handle_http(api, security, body, *, project, deployment, capture: str):
    """The host supplies the installed identity, project and current capture policy."""
    actor = security.auth.actor
    experience_space = deployment.get("default_space", "own")
    scope = Scope(
        org=actor.org,
        space=(project if experience_space == "own" else experience_space),
    )
    if body.keys() == {"query"}:
        query = body["query"]
        if not isinstance(query, str) or not 0 < len(query) <= 12000:
            raise ValidationError("Invalid experience query")
        result = api.search(
            query,
            Context(scope, {"memory_type": "experience"}),
            security=security,
            top_k=3,
            hierarchy_kind=None,
            hierarchy_role=None,
            filters={"system_metadata.memory_type": {"eq": "experience"}},
        )
        items = []
        for item in result.items:
            items.append(
                {
                    "unit_id": item.unit_id,
                    "content": item.content or item.overview or item.abstract,
                    "usage_ref": item.system_metadata.get("usage_ref", ""),
                }
            )
        return {"items": items}
    content, calls = validate_trajectory(body)
    if capture != "all":
        return skipped("capture_disabled")
    metadata = {
        "memory_type": "experience",
        "infer": True,
        "source_app": "autoswarm",
        "trajectory_id": body["trajectory_id"],
        "tool_call_count": calls,
    }
    if body.get("previous_trajectory_id"):
        metadata["previous_trajectory_id"] = body["previous_trajectory_id"]
    source_scope = dataclasses.replace(
        scope, space=project, user=actor.user, agent=actor.agent, session=body["session_id"],
    )
    units = api.add(content, source_scope, security=security, system_metadata=metadata)
    return {"status": "processed", "created": len(units), "unit_ids": [u.id for u in units]}
