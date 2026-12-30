# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Preserve the embedding space of a managed document index across model changes."""

import json
import re
import sqlite3
from collections.abc import Callable
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path

from jiuwen_memory.api import (
    ValidationError,
    _document_index_probe,
    _hashing_tokenizer_identity,
    get_logger,
    open_instance_overlay,
)

logger = get_logger(__name__)
_UNVERIFIED = "unverified legacy embedding space"  # Written by earlier SDK versions.
_AWAITING_CONFIRMATION = "legacy embedding space awaiting confirmation"
_UNREADABLE = "unreadable legacy embedding history"
_CONFIRM_SETTING = "confirm_legacy_embedding_space"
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
    settings = dict(memory.get("globals", {}))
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
        "dimension": settings.get("embedder_dim", 64), "key_configured": key, "no_auth": not key,
    }


def _space(embedding):
    """Stable connection pin, also used to recognize pre-tokenizer Hashing indexes."""
    return _identity([
        embedding["provider"], embedding["dimension"], embedding["model"],
        embedding["base_url"].rstrip("/"), embedding["local_path"],
    ])


def _sdk_index_embedding(config):
    if not isinstance(config, dict) or _document_index_probe(config) is None:
        return None
    shadow = config.get("shadow_index", {}).get("default")
    if not isinstance(shadow, dict) or shadow.get("target") != "sqlite":
        return None
    if (shadow.get("params", {}).get("embedder") != "default"
            or not config.get("embedder", {}).get("default")):
        return None
    return _embedding_defaults(config)


def _set_index_space(config, embedding):
    params = config["shadow_index"]["default"]["params"]
    connection = _space(embedding)
    params.pop("legacy_hashing_space", None)
    if embedding["provider"] == "hashing":
        params["legacy_hashing_space"] = connection
        params["embedding_space"] = _identity([connection, _hashing_tokenizer_identity(config)])
    else:
        params["embedding_space"] = connection


def sdk_embedding_space(config):
    """Attach the effective encoder identity to the selected SDK document index."""
    embedding = _sdk_index_embedding(config)
    if embedding is None:
        return config
    candidate = deepcopy(config)
    _set_index_space(candidate, embedding)
    return candidate


def _legacy_index_space(index):
    spaces = set()
    for pin in index.parent.glob(".portal-media-*/embedding-space.db"):
        try:
            if pin.resolve() != pin:
                continue
            with closing(sqlite3.connect(pin.as_uri() + "?mode=ro", uri=True)) as legacy:
                row = legacy.execute(
                    "SELECT json_extract(payload, '$.space') FROM config_overlay "
                    "WHERE instance_id=?", (_identity(str(index)),),
                ).fetchone()
        except (OSError, sqlite3.Error):
            # Old vectors cannot safely be attributed when a historical pin is unreadable.
            return _UNREADABLE
        if row and row[0]:
            spaces.add(row[0])
    if len(spaces) > 1:
        return "conflicting legacy embedding spaces"
    return next(iter(spaces), None)


def _confirmed_legacy_space(config, schema):
    """Accept a trusted operator's original model declaration only for a matching vec0 dimension."""
    embedding = _sdk_index_embedding(config)
    if embedding is None:
        return None
    dimension = embedding["dimension"]
    if embedding["provider"] == "bge_m3" and dimension == 64:
        dimension = 1024  # BGE-M3's effective default.
    declared = re.search(r"\bembedding\s+float\s*\[\s*(\d+)\s*\]", schema, re.I)
    if not declared or int(declared.group(1)) != dimension:
        logger.warning("Legacy Embedding confirmation rejected: index dimension differs.")
        return None
    return _space(embedding)


def _legacy_vector_schema(db, confirm):
    rows = dict(db.execute(
        "SELECT name, sql FROM sqlite_master WHERE name IN ('memory_vec', 'memory_vec_space')"
    ))
    schema = rows.get("memory_vec")
    if not schema or "memory_vec_space" not in rows:
        return schema
    if confirm:
        row = db.execute("SELECT space FROM memory_vec_space WHERE id=1").fetchone()
        if row and row[0] in (_UNVERIFIED, _AWAITING_CONFIRMATION):
            return schema
    return None


def migrate_sdk_embedding_space(config):
    """Seed an older vector index from its instance pins before creating any new pins."""
    probe = _document_index_probe(config)
    if probe is None or not Path(probe[0]).is_file():
        return
    index = Path(probe[0])
    shadow = config.get("shadow_index", {}).get("default")
    params = shadow.get("params", {}) if isinstance(shadow, dict) else {}
    confirm = params.get(_CONFIRM_SETTING) is True
    with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)) as db:
        if not _legacy_vector_schema(db, confirm):
            return
    with closing(sqlite3.connect(index.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        schema = _legacy_vector_schema(db, confirm)
        if not schema:
            return
        db.execute(
            "CREATE TABLE IF NOT EXISTS memory_vec_space("
            "id INTEGER PRIMARY KEY CHECK(id=1), space TEXT NOT NULL)"
        )
        previous = db.execute("SELECT space FROM memory_vec_space WHERE id=1").fetchone()
        # Pins created after the first migration cannot identify the pre-upgrade encoder.
        pending = previous and previous[0] == _AWAITING_CONFIRMATION
        history = None if pending else _legacy_index_space(index)
        space = previous[0] if previous else (history or _AWAITING_CONFIRMATION)
        if space == _UNREADABLE:
            space = _UNVERIFIED
        if confirm and space in (_AWAITING_CONFIRMATION, _UNVERIFIED):
            confirmed = _confirmed_legacy_space(config, schema)
            if confirmed and history in (None, confirmed):
                space = confirmed
        if space in (_AWAITING_CONFIRMATION, _UNVERIFIED):
            logger.warning(
                "Legacy vector index needs confirmation. Verify the original Embedding config, "
                "then set shadow_index.default.params.confirm_legacy_embedding_space to true."
            )
        db.execute("INSERT OR REPLACE INTO memory_vec_space VALUES (1, ?)", (space,))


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
    """Only admit a new space while the selected index has no stored vectors."""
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
    # Local also opens the physical index, without passing through the SDK adapter.
    if candidate["provider"] == "hashing" and _sdk_index_embedding(memory) is not None:
        _set_index_space(memory, candidate)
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
