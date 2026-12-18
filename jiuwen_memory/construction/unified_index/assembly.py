# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""统一索引配置绑定与依赖装配（api 装配路径调用，不进入检索实现）。"""

from __future__ import annotations

from typing import Any

from jiuwen_memory.common.log import get_logger
from jiuwen_memory.config.document_flag import WRITE_DOCUMENT_KEY, should_write_document
from jiuwen_memory.config.unified_memory_index import (
    UnifiedIndexConfig,
    resolve_unified_index_config,
)
from jiuwen_memory.storage.relation_index_factory import build_relation_index

from .builder import UnifiedIndexBuilder
from .coordinator import UnifiedIndexCoordinator
from .planner import UnifiedIndexPlanner

logger = get_logger(__name__)


def unified_domain(config: Any) -> str:
    return "document" if should_write_document(config.get(WRITE_DOCUMENT_KEY, False)) else "default"


def resolve_unified_config(config: Any) -> UnifiedIndexConfig | None:
    return resolve_unified_index_config(config, domain=unified_domain(config))


def build_unified_coordinator(config: Any, unified: UnifiedIndexConfig) -> UnifiedIndexCoordinator:
    from jiuwen_memory.common.embedder.base import EmbedderProducer

    embedder = None
    try:
        embedder = EmbedderProducer.dep(config, default="hashing")
    except Exception:  # noqa: BLE001 - optional embedder; graph still works without vectors
        embedder = None
    model_name = getattr(embedder, "model", "") if embedder is not None else ""
    planner = UnifiedIndexPlanner(
        unified,
        embedder=embedder,
        model_name=str(model_name or "default"),
        slice_version="v1",
    )
    return UnifiedIndexCoordinator(build_relation_index(config), planner, unified)


def maybe_wrap_index_builder(builder, config: Any, unified: UnifiedIndexConfig | None):
    if unified is None:
        return builder
    if isinstance(builder, UnifiedIndexBuilder):
        return builder
    coordinator = build_unified_coordinator(config, unified)
    return UnifiedIndexBuilder(builder, coordinator)


__all__ = [
    "build_relation_index",
    "build_unified_coordinator",
    "maybe_wrap_index_builder",
    "resolve_unified_config",
    "unified_domain",
]
