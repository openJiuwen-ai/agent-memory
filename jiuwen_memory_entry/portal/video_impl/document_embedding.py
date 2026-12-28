# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Preserve the embedding space of a managed document index across model changes."""

import json
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path

from jiuwen_memory.api import (
    ValidationError,
    _document_index_probe,
    get_logger,
    open_instance_overlay,
)

logger = get_logger(__name__)
_REBUILD = (
    "Document embedding space differs from the existing index. Restore the previous provider, "
    "model and endpoint or rebuild the index from documents in a new Local home."
)


def _identity(values):
    return sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def sdk_media_location(index, instance_id, owner):
    identity = _identity([str(index), instance_id, asdict(owner)])
    return index.parent / (".portal-media-" + identity[:24]), identity


def restore_sdk_embedding(config, instance_id, owner):
    """Restore the admitted index space even if optional video assembly failed."""
    probe = _document_index_probe(config)
    if probe is None:
        return config
    directory, _ = sdk_media_location(Path(probe[0]), instance_id, owner)
    try:
        directory.lstat()
    except FileNotFoundError:
        return config
    from jiuwen_memory_entry.local.locks import private_directory

    private_directory(directory)
    try:
        (directory / "embedding-space.db").stat()
    except FileNotFoundError:
        return config
    fallback = deepcopy(config)
    bind_embedding(directory, fallback, _embedding_defaults(fallback), None)
    return fallback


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


def bind_embedding(data_dir, memory, defaults, store):
    """Only admit a new space while the selected document index is empty."""
    probe = _document_index_probe(memory)
    if probe is None:
        return None
    path, populated = probe
    pin = open_instance_overlay(
        data_dir / "embedding-space.db", instance_id=_identity(path),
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
        # Only an explicitly saved, admitted model can opt a lexical index into vectors.
        shadow = memory.get("shadow_index", {}).get("default")
        if isinstance(shadow, dict):
            shadow.setdefault("params", {}).setdefault("embedder", "default")
            # Swarm's lexical template also disables query vectors. Opt in only
            # the matching parser, without changing global policy or other routes.
            parser = memory.get("query_parser", {}).get("default")
            if (memory["globals"].get("vector_enabled") is False
                    and isinstance(parser, dict) and parser.get("target") == "simple"):
                params = parser.setdefault("params", {})
                if params.get("embedder") == "default":
                    params.setdefault("vector_enabled", True)
        defaults.update(active, key_configured=bool(ref))
        defaults.pop("key_ref", None)
    elif previous.values.get("space") != _space(defaults):
        pin.commit(previous.version, {"space": _space(defaults)})
    guard.active = _space(candidate)
    return guard


def _configure_embedding(memory, embedding, dimension):
    if embedding["dimension"] != dimension:
        raise ValueError("Embedding dimension does not match the document index")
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
    elif embedding["provider"] == "openai":
        for field in ("model", "base_url", "api_key"):
            params[f"embedder_{field}"] = embedding[field]
    memory["embedder"]["default"] = {"target": embedding["provider"], "params": params}
