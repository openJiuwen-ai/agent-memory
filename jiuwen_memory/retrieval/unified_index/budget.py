# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""请求级统一预算；策略分片按稳定顺序预先分配，不依赖线程完成顺序。"""

from __future__ import annotations

from dataclasses import dataclass
from time import monotonic

from jiuwen_memory.config.unified_memory_index import UnifiedIndexConfig


@dataclass
class ExecutionBudget:
    nodes: int
    edges: int
    fanout: int
    hops: int
    tree_depth: int
    candidates: int
    timeout_ms: int
    started: float = 0.0

    def __post_init__(self) -> None:
        if not self.started:
            self.started = monotonic()

    @classmethod
    def from_config(cls, config: UnifiedIndexConfig) -> ExecutionBudget:
        return cls(
            nodes=config.budget_nodes,
            edges=config.budget_edges,
            fanout=config.budget_fanout,
            hops=config.budget_hops,
            tree_depth=config.budget_tree_depth,
            candidates=config.budget_candidates,
            timeout_ms=config.budget_timeout_ms,
        )

    def expired(self) -> bool:
        return (monotonic() - self.started) * 1000.0 >= self.timeout_ms

    def remaining_ms(self) -> float:
        return max(0.0, self.timeout_ms - (monotonic() - self.started) * 1000.0)

    def split(self, count: int) -> list[ExecutionBudget]:
        """Deterministically divide remaining counters; remainder goes to earlier offsets."""

        if count <= 0:
            return []
        shares: list[ExecutionBudget] = []
        for index in range(count):

            def part(total: int) -> int:
                base, extra = divmod(total, count)
                return base + (1 if index < extra else 0)

            shares.append(
                ExecutionBudget(
                    nodes=max(1, part(self.nodes)),
                    edges=max(1, part(self.edges)),
                    fanout=self.fanout,
                    hops=self.hops,
                    tree_depth=self.tree_depth,
                    candidates=max(1, part(self.candidates)),
                    timeout_ms=max(1, int(self.remaining_ms())),
                    started=self.started,
                )
            )
        return shares

    def take_nodes(self, count: int) -> int:
        used = min(max(0, count), self.nodes)
        self.nodes -= used
        return used

    def take_edges(self, count: int) -> int:
        used = min(max(0, count), self.edges)
        self.edges -= used
        return used

    def take_candidates(self, count: int) -> int:
        used = min(max(0, count), self.candidates)
        self.candidates -= used
        return used


__all__ = ["ExecutionBudget"]
