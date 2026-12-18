# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""PPR 求解：批量图上的带重启有向传播，悬空节点按重启分布分配。"""

from __future__ import annotations

from dataclasses import dataclass

from jiuwen_memory.common.type_def import NodeRef, Seed, WeightedGraph


@dataclass
class PprOutcome:
    scores: dict[NodeRef, float]
    converged: bool
    iterations: int
    reason: str = ""

    @property
    def total(self) -> float:
        return sum(self.scores.values())


def _restart_distribution(graph: WeightedGraph, seeds: list[Seed]) -> dict[NodeRef, float]:
    restart: dict[NodeRef, float] = {node: 0.0 for node in graph.nodes}
    for seed in seeds:
        weight = float(seed.normalized_score)
        if weight <= 0:
            continue
        if isinstance(seed.target, NodeRef):
            restart[seed.target] = restart.get(seed.target, 0.0) + weight
            continue
        endpoints = graph.relations.get(seed.target)
        if endpoints is None:
            continue
        for node in endpoints:
            if node in restart:
                restart[node] = restart.get(node, 0.0) + weight / 2.0
    total = sum(restart.values())
    if total <= 0:
        return {}
    return {node: value / total for node, value in restart.items()}


def run_ppr(
    graph: WeightedGraph,
    seeds: list[Seed],
    *,
    alpha: float,
    iterations: int,
    tolerance: float,
) -> PprOutcome:
    restart = _restart_distribution(graph, seeds)
    if not restart:
        return PprOutcome({}, False, 0, "no_legal_seed")
    nodes = sorted({*graph.nodes, *restart}, key=lambda item: item.key())
    index = {node: position for position, node in enumerate(nodes)}
    p = [restart.get(node, 0.0) for node in nodes]
    total = sum(p)
    if total <= 0:
        return PprOutcome({}, False, 0, "no_legal_seed")
    p = [value / total for value in p]

    # Row-normalized transition matrix P; dangling rows are filled with p.
    transitions: list[list[tuple[int, float]]] = []
    for node in nodes:
        edges = graph.adjacency.get(node, ())
        weight_sum = sum(float(weight) for _, weight in edges)
        if weight_sum <= 0:
            transitions.append([(i, value) for i, value in enumerate(p) if value > 0])
        else:
            transitions.append(
                [
                    (index[neighbor], float(weight) / weight_sum)
                    for neighbor, weight in edges
                    if neighbor in index
                ]
            )

    r = list(p)
    converged = False
    completed = 0
    for completed in range(1, max(1, iterations) + 1):
        new = [(1.0 - alpha) * value for value in p]
        for source_pos, row in enumerate(transitions):
            mass = alpha * r[source_pos]
            if mass <= 0:
                continue
            for target_pos, probability in row:
                new[target_pos] += mass * probability
        difference = sum(abs(a - b) for a, b in zip(new, r))
        r = new
        if difference < len(nodes) * tolerance:
            converged = True
            break
    else:
        completed = max(1, iterations)
    reason = "" if converged else "not_converged"
    return PprOutcome(
        scores={node: r[index[node]] for node in nodes},
        converged=converged,
        iterations=completed,
        reason=reason,
    )


__all__ = ["PprOutcome", "run_ppr"]
