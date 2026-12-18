# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Assemble the opt-in unified retrieval flow without touching disabled deployments."""

from __future__ import annotations

from typing import Any

from jiuwen_memory.config.document_flag import WRITE_DOCUMENT_KEY, should_write_document
from jiuwen_memory.config.unified_memory_index import resolve_unified_index_config
from jiuwen_memory.storage.relation_index_factory import build_relation_index

from .flow import UnifiedRetrievalFlow


def maybe_build_unified_flow(config: Any, domain_store: Any) -> UnifiedRetrievalFlow | None:
    domain = (
        "document" if should_write_document(config.get(WRITE_DOCUMENT_KEY, False)) else "default"
    )
    unified = resolve_unified_index_config(config, domain=domain)
    if unified is None:
        return None
    embedder = None
    try:
        from jiuwen_memory.common.embedder.base import EmbedderProducer

        embedder = EmbedderProducer.dep(config, default="hashing")
    except Exception:  # noqa: BLE001 - graph and base seeds still work without a query embedder
        embedder = None
    index = build_relation_index(config)
    return UnifiedRetrievalFlow(index, unified, domain_store=domain_store, embedder=embedder)


__all__ = ["maybe_build_unified_flow"]
