# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""GraphMem 装配不切换写路径，不改变原生检索返回类型。"""

import pytest

from jiuwen_memory.api import Context, Scope, assemble
from jiuwen_memory.common.security import internal_context
from tests.support.scoped_authenticator import ScopedAuthenticator

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("infer", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
def test_graphmem_preserves_write_path(infer: bool, enabled: bool) -> None:
    api = assemble(config={"globals": {
        "graphmem_enabled": enabled, "graph_enabled": False, "vector_enabled": False,
    }})
    scope = Scope(org="acme", user="owner")
    security = internal_context(ScopedAuthenticator(scope))
    for text in ("flight Alice", "Alice Berlin"):
        written = api.add(text, scope, security=security, tags=["Alice"],
                          system_metadata={"infer": infer})
        assert len(written) == 1
        assert written[0].system_metadata["origin"] == ("inferred" if infer else "original")
    assert len(api.list(scope, security=security).items) == 2
    result = api.search(
        "flight", Context(scope), security=security, hierarchy_kind=None, hierarchy_role=None,
        with_trajectory=True,
    )
    assert not result.errors
    assert result.items[0].content == "flight Alice"
    counts = []
    for step in result.trajectory:
        if step.stage == "recall" and step.detail.get("source") == "GraphMemRecaller":
            counts.append(step.candidate_count)
    assert counts == ([1] if enabled else [])
