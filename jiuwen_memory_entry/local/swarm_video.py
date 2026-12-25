# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Swarm Local video bindings and independent shared embedding admission."""

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from pathlib import Path

from jiuwen_memory.api import (
    AgentMemoryError,
    LocalTokenStore,
    ValidationError,
    VideoAssemblyError,
    _document_index_probe,
    get_logger,
    open_instance_overlay,
)
from jiuwen_memory_adapter.jiuwenswarm.pipeline_profiles import (
    configure_video_pipeline,
    video_profile_conflict,
)
from jiuwen_memory_entry.local.discovery import _swarm_managed
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    Installation,
    _load_install,
    select_install,
)
from jiuwen_memory_entry.local.portal_agents import operator_binding
from jiuwen_memory_entry.portal.video_impl.video_models import VideoModels

logger = get_logger(__name__)
_REBUILD = (
    "Local embedding space differs from the existing index. Restore the previous provider, "
    "model and endpoint or rebuild the index from documents in a new Local home."
)


def _identity(values):
    return sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _embedding_defaults(memory):
    spec = memory["embedder"]["default"]
    provider = spec if isinstance(spec, str) else spec["target"]
    settings = dict(memory["globals"])
    if isinstance(spec, dict):
        settings.update(spec.get("params", {}))
    remote = provider == "openai"
    path = settings.get("embedder_bge_m3_model") or "BAAI/bge-m3"
    model = (settings.get("embedder_model") or "text-embedding-3-small") if remote else provider
    key = remote and bool(settings.get("embedder_api_key"))
    return {
        "provider": provider, "model": Path(path).name if provider == "bge_m3" else model,
        "base_url": settings.get("embedder_base_url", "") if remote else "",
        "local_path": path if provider == "bge_m3" else "",
        "dimension": settings["embedder_dim"], "key_configured": key, "no_auth": not key,
    }


def _space(embedding):
    return _identity([
        embedding["provider"], embedding["dimension"], embedding["model"],
        embedding["base_url"].rstrip("/"), embedding["local_path"],
    ])


@dataclass(repr=False)
class SharedEmbedding:
    populated: Callable[[], bool]
    active: str
    rejected: bool = False

    def validate(self, item):
        if _space(item) != self.active and self.populated():
            raise ValidationError(_REBUILD)


def _activate_embedding(pin, previous, saved, store):
    """Retain the accepted shared connection independently of the video credential DB."""
    current = previous.values.get("embedding")
    if not saved:
        return current
    revision = _identity(saved)
    if previous.values.get("source") == revision:
        return current
    accepted = dict(saved)
    ref = saved.get("key_ref")
    if ref:
        key = store.credential_store().get(ref)
        accepted["key_ref"] = pin.credential_store().put(key)
    try:
        pin.commit(previous.version, {
            "space": _space(saved), "embedding": accepted, "source": revision,
        })
    except Exception:
        if ref:
            pin.credential_store().discard(accepted["key_ref"])
        raise
    if current and current.get("key_ref"):
        pin.credential_store().retire([current["key_ref"]])
    return accepted


def _bind_embedding(home, memory, defaults, store):
    """Only admit a new space while the selected document index is empty."""
    probe = _document_index_probe(memory)
    if probe is None:
        return None
    path, populated = probe
    pin = open_instance_overlay(
        home.data_dir / "embedding-space.db", instance_id=_identity(path),
    )
    previous = pin.read()
    guard = SharedEmbedding(populated, previous.values.get("space", _space(defaults)))
    saved = store.read().values.get("embedding") if store is not None else None
    baseline = previous.values.get("embedding") or defaults
    candidate = saved or baseline
    try:
        guard.validate(candidate)
    except ValidationError:
        # The first document may have arrived between saving a draft and restarting.
        # Never discard a usable baseline or activate that draft against old vectors.
        if not saved or _space(baseline) != guard.active:
            raise
        guard.rejected = True
        logger.warning("Pending embedding not applied: %s", _REBUILD)
        candidate, saved = baseline, None
    if candidate["dimension"] != defaults["dimension"]:
        raise ValidationError(_REBUILD)
    active = _activate_embedding(pin, previous, saved, store)
    if active:
        item = dict(active)
        ref = item.pop("key_ref", None)
        item["api_key"] = pin.credential_store().get(ref) if ref else ""
        _configure_embedding(memory, item, defaults["dimension"])
        defaults.update(active, key_configured=bool(ref))
        defaults.pop("key_ref", None)
    elif previous.values.get("space") != _space(defaults):
        pin.commit(previous.version, {"space": _space(defaults)})
    guard.active = _space(candidate)
    return guard


@dataclass(repr=False)
class SwarmVideo:
    memory: dict
    store: object
    embedding_defaults: dict | None
    install: Installation
    guard: SharedEmbedding | None
    degraded: bool = False

    def _matches_install(self, target):
        return bool(
            target and target.state == STATE_CONNECTED and target.host == "jiuwenswarm"
            and target.install_id == self.install.install_id
            and target.connector_id == self.install.connector_id
            and target.actor == self.install.actor and target.project == self.install.project
        )

    def authorize(self, service, security, operation):
        auth = security.auth
        if operation not in {"read", "write"} or auth.auth_method != "local_token":
            return False
        if auth.delegation_id:
            return False
        try:
            with closing(LocalTokenStore(service.token_db())) as tokens:
                owner = tokens.install_for_digest(auth.credential_id)
                principal = tokens.principal_for_install(owner) if owner else None
            if not principal or principal.revoked or principal.actor != auth.actor:
                return False
            binding = operator_binding(service.home, security, service.token_db())
            if binding is not None:
                return binding.install is None or self._matches_install(binding.install)
            if owner != self.install.install_id or auth.actor != self.install.actor:
                return False
            return self._matches_install(_load_install(service.home, owner))
        except (AgentMemoryError, OSError, ValueError):
            return False

    def validate_candidate(self, base):
        default = self.memory.get("normalizer", {}).get("default", "passthrough")
        if default == base.get("normalizer", {}).get("default", "passthrough"):
            return
        if not isinstance(default, dict) or default.get("target") != "routing":
            raise VideoAssemblyError("invalid video normalizer")

    def configure(self, home, scope, identity):
        root = home.data_dir / "videos"
        self.memory["globals"]["video_archive"] = {
            "root": str(root),
            "bindings": [{"scope": scope, "root": str(root / identity)}],
        }
        saved = VideoModels(self.store, lambda *_: False).startup()
        vision, asr = saved["vision"], saved["asr"]
        if not vision.get("model") or not asr.get("model"):
            return
        imports = home.data_dir / "video-imports" / identity
        imports.mkdir(mode=0o700, parents=True, exist_ok=True)
        values = {
            f"{prefix}_{field}": model[field]
            for prefix, model in (("video", vision), ("asr", asr))
            for field in ("base_url", "model", "api_key")
        }
        configure_video_pipeline(
            self.memory, [{"scope": scope, "root": str(imports)}], values,
            asr_provider=asr["provider"],
        )


def _select(home):
    try:
        return select_install(home, "jiuwenswarm")
    except ValidationError:
        logger.warning(
            "Local video skipped: multiple Swarm installations require explicit video bindings"
        )
        return None


def prepare_video(home, memory: dict) -> SwarmVideo | None:
    """Resolve shared dependencies first. Only video plugins live in the candidate."""
    if not _swarm_managed(home):
        return None
    conflict = video_profile_conflict(memory)
    if conflict or "video_archive" in memory.get("globals", {}):
        if (home.data_dir / "embedding-space.db").exists():
            _bind_embedding(home, memory, _embedding_defaults(memory), None)
        logger.warning("Local video skipped: explicit %s", conflict or "video_archive")
        return None
    install = _select(home)
    if install is None or not install.actor.user:
        if (home.data_dir / "embedding-space.db").exists():
            _bind_embedding(home, memory, _embedding_defaults(memory), None)
        return None
    scope = asdict(replace(
        install.actor, space=install.actor.space or install.project,
        agent=install.actor.agent or "main_agent",
    ))
    identity = _identity([install.install_id, install.connector_id, install.project, scope])
    defaults = _embedding_defaults(memory)
    database = home.data_dir / "video-models.db"
    legacy = None
    try:
        if database.exists() and not (home.data_dir / "embedding-space.db").exists():
            prior = open_instance_overlay(database, instance_id=_identity(scope)[:24])
            legacy = prior.read().values.get("embedding")
        store = open_instance_overlay(database, instance_id=identity)
        store.read()
    except (AgentMemoryError, OSError, sqlite3.Error, ValueError) as exc:
        _bind_embedding(home, memory, defaults, None)
        raise VideoAssemblyError(
            "video-models.db unavailable; restore the database and its key from backup"
        ) from exc
    # Old preview builds keyed credentials by scope alone. Never transfer those keys
    # to an unverified installation or assume its index used the service defaults.
    if legacy and _space(legacy) != _space(defaults):
        probe = _document_index_probe(memory)
        if probe and probe[1]():
            raise ValidationError(_REBUILD)
    guard = _bind_embedding(home, memory, defaults, store)
    video = SwarmVideo(deepcopy(memory), store, defaults if guard else None, install, guard)
    try:
        # Existing media bindings are scoped separately from private model credentials.
        video.configure(home, scope, _identity(scope)[:24])
    except Exception as exc:
        logger.warning("Local video unavailable at configuration (%s)", type(exc).__name__)
        video.degraded = True
    return video


def _configure_embedding(memory, embedding, dimension):
    if embedding["dimension"] != dimension:
        raise ValueError("Embedding dimension does not match the Local index")
    spec = memory["embedder"].get("default", {})
    previous = spec.get("params", {}) if isinstance(spec, dict) else {}
    # Keep dependency and batching options while replacing model connection fields.
    connection_fields = {
        "embedder_model", "embedder_base_url", "embedder_api_key", "embedder_bge_m3_model",
    }
    params = {key: value for key, value in previous.items() if key not in connection_fields}
    params["embedder_dim"] = dimension
    if embedding["provider"] == "bge_m3":
        params["embedder_bge_m3_model"] = embedding["local_path"]
    else:
        for field in ("model", "base_url", "api_key"):
            params[f"embedder_{field}"] = embedding[field]
    memory["embedder"]["default"] = {"target": embedding["provider"], "params": params}
