# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resolve the runtime relation index adapter from the actual storage mode."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from jiuwen_memory.common.log import get_logger
from jiuwen_memory.config.document_flag import WRITE_DOCUMENT_KEY, should_write_document

from .relation_index_impl.kv_relation_index import KVRelationIndex
from .relation_index_impl.memory_relation_index import MemoryRelationIndex
from .relation_index_impl.sqlite_relation_index import SQLiteRelationIndex

logger = get_logger(__name__)


def shadow_db_path(config: Any) -> str:
    namespace = config.ctx.namespaces.get("shadow_index", {})
    spec = namespace.get("default")
    params = getattr(spec, "params", {}) if spec is not None else {}
    db_path = params.get("db_path") if isinstance(params, dict) else None
    if db_path:
        return str(db_path)
    markdown = config.ctx.namespaces.get("markdown_store", {}).get("default")
    md_params = getattr(markdown, "params", {}) if markdown is not None else {}
    root = md_params.get("root") if isinstance(md_params, dict) else None
    if root:
        return str(Path(str(root)) / "memory" / ".shadow" / "shadow.db")
    return "memory/.shadow/shadow.db"


def build_relation_index(config: Any):
    from .store_manager import StoreManagerProducer, resolve_name

    if should_write_document(config.get(WRITE_DOCUMENT_KEY, False)):
        return SQLiteRelationIndex(shadow_db_path(config))
    manager = StoreManagerProducer.resolve(config)
    kv_name = resolve_name(config, "kv_store")
    if not manager.has_kv(kv_name):
        logger.warning(
            "unified index configured but no KV port %r; using in-memory relation index",
            kv_name,
        )
        return MemoryRelationIndex()
    return KVRelationIndex(manager.kv(kv_name))


__all__ = ["build_relation_index", "shadow_db_path"]
