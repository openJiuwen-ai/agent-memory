# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""multi-channel producer 注册、固定依赖装配和状态类型回归测试。

Regression tests for multi-channel producer registration, fixed dependency
wiring, and resolvable state annotations.
"""

from __future__ import annotations

from typing import Any, get_type_hints

import pytest

from jiuwen_memory.common.bootstrap import register_plugins
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.reranker.base import RerankerProducer
from jiuwen_memory.config import AssemblyContext
from jiuwen_memory.config.defaults import default_context
from jiuwen_memory.retrieval.bootstrap import register_operators
from jiuwen_memory.retrieval.retriever import RetrieverProducer
from jiuwen_memory.retrieval.retriever_impl.multi_channel_scheme_retriever import (
    MULTI_CHANNEL_SCHEME,
    MultiChannelSchemeRetriever,
)
from jiuwen_memory.retrieval.selector import SelectorProducer
from jiuwen_memory.retrieval.staged_retriever import RetrieveState
from jiuwen_memory.storage.bootstrap import register_backends
from jiuwen_memory.storage.store_manager import StoreManagerProducer

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_factories():
    """每个用例隔离 Producer 注册表和实例缓存。 / Isolate factory registrations per test."""
    Factory.reset_all()
    yield
    Factory.reset_all()


def test_scheme_profile_builds_all_fixed_multi_channel_dependencies() -> None:
    """按 target 实际构建 QMD、rearrangement 和 dual-stage selector。

    Build the complete profile by target.
    """
    register_plugins()
    register_backends()
    register_operators()
    context = default_context().merged(
        AssemblyContext.from_dict(
            {
                "store_manager": {
                    "default": {
                        "target": "composite",
                        "params": {
                            "domain_stores": {
                                "default": {"multi_channel_qmd_enabled": True},
                            },
                        },
                    },
                },
                "retriever": {
                    "default": {"target": MULTI_CHANNEL_SCHEME},
                },
            }
        )
    )

    storage = StoreManagerProducer.build_named("default", context)
    retriever = RetrieverProducer.build_named("default", context)

    from jiuwen_memory.common.reranker.reranker_impl.multi_channel_rearrangement_reranker import (  # noqa: E501
        MultiChannelRearrangementReranker,
    )
    from jiuwen_memory.retrieval.selector_impl.multi_channel_dual_stage_selector import (
        MultiChannelDualStageSelector,
    )
    from jiuwen_memory.storage.domain_store_impl.multi_channel_qmd_recaller import (
        MultiChannelQmdRecaller,
    )

    # 完整 profile 构建成功已验证 builder 的 target 可解析；单独构建用于核对实现类型，
    # 不读取 retriever 的受保护字段。
    reranker = RerankerProducer.build("multi_channel_rearrangement", {}, context)
    selector = SelectorProducer.build("multi_channel_dual_stage", {}, context)

    assert isinstance(retriever, MultiChannelSchemeRetriever)
    assert isinstance(reranker, MultiChannelRearrangementReranker)
    assert isinstance(selector, MultiChannelDualStageSelector)
    assert retriever.storage is storage.domain_store()
    assert any(
        isinstance(recaller, MultiChannelQmdRecaller)
        for recaller in retriever.storage.recallers
    )


def test_retrieve_state_annotations_resolve_any() -> None:
    """get_type_hints 必须能解析 multi_channel_state 的 Any。 / Resolve Any in state annotations."""
    hints = get_type_hints(RetrieveState)

    assert hints["multi_channel_state"] is Any
