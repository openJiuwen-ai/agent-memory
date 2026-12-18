# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""统一记忆索引关系端口。

`RelationIndex` 负责按修订应用 `IndexDelta` 并提供只读图快照；`GraphView` 为
一次查询固定节点/边/向量，不允许在遍历中逐边远程读取。具体适配位于
`relation_index_impl/`：内存、SQLite 与 KV。
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from jiuwen_memory.common.type_def import GraphView, QueryContext, Scope
from jiuwen_memory.common.type_def.unified_index import ApplyResult, IndexDelta


class RelationIndex(ABC):
    @abstractmethod
    def apply(self, scope: Scope, delta: IndexDelta) -> ApplyResult:
        """按修订应用增量；不修改主记录。"""

    @abstractmethod
    def snapshot(self, ctx: QueryContext) -> GraphView:
        """返回查询级只读快照；上下文退出后释放资源。"""

    @property
    def generation(self) -> str:
        return ""

    def begin_generation(self) -> str:
        """Create an empty generation for a clean rebuild (optional capability)."""
        raise NotImplementedError

    def activate_generation(self, generation: str) -> None:
        raise NotImplementedError

    def apply_to(self, scope: Scope, delta: IndexDelta, *, generation: str) -> ApplyResult:
        raise NotImplementedError

    def high_watermark(self, scope: Scope) -> str:
        return ""

    def set_high_watermark(self, scope: Scope, watermark: str) -> None:
        raise NotImplementedError

    def health(self) -> None:
        return None

    def close(self) -> None:
        return None

    def __enter__(self) -> RelationIndex:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


__all__ = ["RelationIndex"]
