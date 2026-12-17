# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""multi-channel 树展开的局部缺失降级与结构异常回归测试。

Regression tests for local missing-node degradation and structural failures in
multi-channel tree traversal.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

import jiuwen_memory.storage.multi_channel_request_text as request_text
from jiuwen_memory.common.errors import BackendError, ValidationError
from jiuwen_memory.common.type_def import (
    HierarchyKind,
    HierarchyRef,
    HierarchyRole,
    MemoryUnit,
    ParsedQuery,
    Scope,
    Segment,
)
from jiuwen_memory.storage.multi_channel_request_text import (
    MaterializedRoute,
    ProjectionDocuments,
    RequestUnitIndex,
    VisibleFinalLeaves,
    descendants,
    materialize_parents,
)
from jiuwen_memory.storage.types import ScoredID

pytestmark = pytest.mark.unit

SCOPE = Scope(org="multi-channel-test", space="space")
SPAN_START = datetime(2026, 1, 1, 9, tzinfo=UTC)
SPAN_END = datetime(2026, 1, 1, 10, tzinfo=UTC)


def _unit(unit_id: str, role: HierarchyRole = HierarchyRole.SNAPSHOT) -> MemoryUnit:
    """构造带合法 TIME 结构的测试节点。 / Build a valid TIME-tree test node."""
    return MemoryUnit(
        id=unit_id,
        scope=SCOPE,
        segments=[Segment(content=f"{unit_id} content")],
        hierarchy=HierarchyRef(
            kind=HierarchyKind.TIME,
            role=role,
            span_start=SPAN_START,
            span_end=SPAN_END,
        ),
    )


def _link(parent: MemoryUnit, children: list[MemoryUnit]) -> None:
    """建立测试树的双向引用。 / Link parent and children in both directions."""
    parent.hierarchy.child_ids = [child.id for child in children]
    parent.hierarchy.child_scopes = [child.scope for child in children]
    for child in children:
        child.hierarchy.parent_id = parent.id
        child.hierarchy.parent_scope = parent.scope


def _harness(
    units: list[MemoryUnit], loader=None,
) -> tuple[ProjectionDocuments, VisibleFinalLeaves, RequestUnitIndex]:
    """建立请求局部投影和可配置 loader。 / Build request-local projections and loader."""
    stored = {unit.id: unit for unit in units}

    def default_loader(unit_ids: list[str]) -> list[MemoryUnit]:
        return [stored[unit_id] for unit_id in unit_ids if unit_id in stored]

    index = RequestUnitIndex(loader or default_loader)
    index.adopt(units)
    documents = ProjectionDocuments(index)
    visible = VisibleFinalLeaves(index, ParsedQuery(raw="query"))
    return documents, visible, index


def _materialize(
    documents: ProjectionDocuments,
    visible: VisibleFinalLeaves,
    root_id: str,
    cache: dict[str, list[tuple[str, int]]] | None = None,
) -> MaterializedRoute:
    """以单个 parent hit 执行物化。 / Materialize one parent hit."""
    return materialize_parents(
        documents,
        visible,
        {},
        [ScoredID(root_id, 1.0)],
        limit=None,
        descendants_cache=cache,
    )


def test_missing_root_is_skipped_counted_and_cached() -> None:
    """缺失 root 返回空路线；共享缓存避免重复计数。 / Missing roots become empty cached routes."""
    documents, visible, _ = _harness([])
    cache: dict[str, list[tuple[str, int]]] = {}

    first = _materialize(documents, visible, "ghost", cache)
    second = _materialize(documents, visible, "ghost", cache)

    assert first.hits == [], "缺失 root 不应产生叶命中"
    assert first.diagnostics["missing_root_count"] == 1
    assert second.diagnostics["missing_root_count"] == 0, "缓存命中不应重复计数"
    assert cache["ghost"] == []


def test_missing_child_skips_only_that_edge_and_preserves_siblings() -> None:
    """缺失 child 只跳过对应边，其他分支继续物化。 / A missing child skips one edge only."""
    root = _unit("root", HierarchyRole.TIME_SPAN)
    branch = _unit("branch", HierarchyRole.SCENE)
    deep = _unit("deep")
    direct = _unit("direct")
    _link(branch, [deep])
    _link(root, [branch, direct])
    root.hierarchy.child_ids = ["missing-child", branch.id, direct.id]
    root.hierarchy.child_scopes = [SCOPE, SCOPE, SCOPE]
    documents, visible, _ = _harness([root, branch, deep, direct])
    cache: dict[str, list[tuple[str, int]]] = {}

    route = _materialize(documents, visible, root.id, cache)

    assert [hit.unit_id for hit in route.hits] == ["direct", "deep"]
    assert all(hit.roots == ("root",) for hit in route.hits)
    assert route.diagnostics["missing_child_count"] == 1
    assert route.diagnostics["missing_root_count"] == 0

    cached = _materialize(documents, visible, root.id, cache)
    assert [hit.unit_id for hit in cached.hits] == ["direct", "deep"]
    assert cached.diagnostics["missing_child_count"] == 0


def test_complete_tree_keeps_traversal_scores_and_roots() -> None:
    """完整树保持原有 DFS 深度、分数排序和 root 来源。 / Intact trees keep prior behavior."""
    root = _unit("root", HierarchyRole.TIME_SPAN)
    branch = _unit("branch", HierarchyRole.SCENE)
    deep = _unit("deep")
    right = _unit("right")
    _link(branch, [deep])
    _link(root, [branch, right])
    documents, visible, _ = _harness([root, branch, deep, right])
    cache: dict[str, list[tuple[str, int]]] = {}

    expanded = descendants(documents, root.id, cache)
    route = _materialize(documents, visible, root.id, cache)

    assert expanded == [("deep", 2), ("right", 1)]
    assert [hit.unit_id for hit in route.hits] == ["right", "deep"]
    assert route.hits[0].score == pytest.approx(0.65)
    assert route.hits[1].score == pytest.approx(0.65 ** 2)
    assert all(hit.roots == ("root",) for hit in route.hits)
    assert route.diagnostics["missing_child_count"] == 0


def test_cycle_still_raises_and_is_not_cached() -> None:
    """环仍抛 ValidationError，且失败遍历不写缓存。 / Cycles still raise and are not cached."""
    root = _unit("root", HierarchyRole.TIME_SPAN)
    child = _unit("child", HierarchyRole.SCENE)
    _link(root, [child])
    _link(child, [root])
    documents, _, _ = _harness([root, child])
    cache: dict[str, list[tuple[str, int]]] = {}
    diagnostics: dict[str, int] = {}

    with pytest.raises(ValidationError, match="cycle"):
        descendants(documents, root.id, cache, diagnostics=diagnostics)

    assert root.id not in cache
    assert diagnostics.get("missing_child_count", 0) == 0


def test_depth_limit_still_raises_and_is_not_cached(monkeypatch) -> None:
    """超过深度上限仍失败。 / Exceeding the depth limit still raises."""
    monkeypatch.setattr(request_text, "_MAX_DEPTH", 1)
    root = _unit("root", HierarchyRole.TIME_SPAN)
    child = _unit("child", HierarchyRole.SCENE)
    leaf = _unit("leaf")
    _link(root, [child])
    _link(child, [leaf])
    documents, _, _ = _harness([root, child, leaf])
    cache: dict[str, list[tuple[str, int]]] = {}

    with pytest.raises(ValidationError, match="depth"):
        descendants(documents, root.id, cache)

    assert root.id not in cache


def test_node_limit_still_raises_and_is_not_cached(monkeypatch) -> None:
    """超过节点上限仍失败。 / Exceeding the node limit still raises."""
    monkeypatch.setattr(request_text, "_MAX_NODES", 1)
    root = _unit("root", HierarchyRole.TIME_SPAN)
    leaf = _unit("leaf")
    _link(root, [leaf])
    documents, _, _ = _harness([root, leaf])
    cache: dict[str, list[tuple[str, int]]] = {}

    with pytest.raises(ValidationError, match="nodes"):
        descendants(documents, root.id, cache)

    assert root.id not in cache


def test_backend_error_is_not_swallowed_as_missing_child() -> None:
    """真实点读异常必须穿透缺失节点降级。 / Real read failures propagate instead of being skipped."""
    root = _unit("root", HierarchyRole.TIME_SPAN)
    root.hierarchy.child_ids = ["backend-failure"]
    root.hierarchy.child_scopes = [SCOPE]

    def failing_loader(unit_ids: list[str]) -> list[MemoryUnit]:
        raise BackendError("requested read failed")

    documents, _, _ = _harness([root], loader=failing_loader)

    with pytest.raises(BackendError, match="requested read failed"):
        descendants(documents, root.id)
