# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""扩展策略：直接回溯、规则、BFS、PPR、树与角色视图。"""

from __future__ import annotations

from datetime import UTC, datetime
from math import sqrt
from typing import Any

from jiuwen_memory.common.type_def import (
    Candidate,
    EdgeDirection,
    EdgeKind,
    EdgeQuery,
    EdgeRecord,
    EdgeRef,
    ExpansionResult,
    NodeKind,
    NodeRecord,
    NodeRef,
    RecordStatus,
    Seed,
)
from jiuwen_memory.config.unified_memory_index import UnifiedIndexConfig

from .budget import ExecutionBudget
from .ppr import run_ppr


def _active(record: NodeRecord | EdgeRecord) -> bool:
    return record.status is RecordStatus.ACTIVE


def _node_records(graph: Any) -> dict[NodeRef, NodeRecord]:
    return graph.nodes()


def _node_memory_ref(graph: Any, ref: NodeRef) -> list[NodeRef]:
    """Map an entity/event/source node back to readable memories."""

    record = graph.nodes().get(ref)
    if record is None:
        return []
    if ref.kind in {NodeKind.MEMORY, NodeKind.SUMMARY}:
        return [ref]
    if ref.kind is NodeKind.SOURCE:
        return graph.memories_for_source(ref)
    if ref.kind is NodeKind.SESSION_SUMMARY:
        results: list[NodeRef] = []
        for turn in record.sources:
            results.extend(_node_memory_ref(graph, turn))
        return list(dict.fromkeys(results))
    evidence = graph.evidence([ref]).groups.get(ref, ())
    memory_refs = [item for item in evidence if item.kind in {NodeKind.MEMORY, NodeKind.SUMMARY}]
    if memory_refs:
        return list(dict.fromkeys(memory_refs))
    return list(
        dict.fromkeys(
            item for item in record.sources if item.kind in {NodeKind.MEMORY, NodeKind.SUMMARY}
        )
    )


def _seed_memories(graph: Any, seed: Seed) -> list[NodeRef]:
    target = seed.target
    if isinstance(target, EdgeRef):
        edge = graph.edges().get(target)
        if edge is None:
            return []
        return [
            item
            for item in (edge.src, edge.dst)
            if item.kind in {NodeKind.MEMORY, NodeKind.SUMMARY}
        ]
    return _node_memory_ref(graph, target)


def _neighbor(edge: EdgeRecord, ref: NodeRef, direction: EdgeDirection) -> NodeRef | None:
    restricted = edge.kind is EdgeKind.ROLE
    both = edge.direction is EdgeDirection.BIDIRECTIONAL or (
        direction is EdgeDirection.BIDIRECTIONAL and not restricted
    )
    if both:
        if edge.src == ref:
            return edge.dst
        if edge.dst == ref:
            return edge.src
        return None
    reverse = edge.direction is EdgeDirection.BACKWARD
    if direction is EdgeDirection.BACKWARD:
        reverse = not reverse
    if reverse:
        return edge.src if edge.dst == ref else None
    return edge.dst if edge.src == ref else None


def _time_days(left: NodeRecord, right: NodeRecord) -> float | None:
    raw_left = left.properties.get("event_time") or ""
    raw_right = right.properties.get("event_time") or ""
    if not raw_left or not raw_right:
        return None
    try:
        a = datetime.fromisoformat(str(raw_left).replace("Z", "+00:00")).astimezone(UTC)
        b = datetime.fromisoformat(str(raw_right).replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None
    return abs((a - b).total_seconds()) / 86400.0


def _children(graph: Any, parent: NodeRef) -> list[NodeRef]:
    children: dict[NodeRef, None] = {}
    for edge in graph.edges().values():
        if not _active(edge):
            continue
        if edge.kind is EdgeKind.HIERARCHY and edge.dst == parent:
            child = edge.src
        elif edge.kind is EdgeKind.PARENT_OF and edge.src == parent:
            child = edge.dst
        else:
            continue
        record = graph.nodes().get(child)
        if record is None or not _active(record):
            continue
        # Reciprocal verification: children must point back to this parent.
        if str(record.properties.get("parent_id", "")) == parent.id:
            children[child] = None
    return sorted(children, key=lambda ref: ref.key())


def _parents(graph: Any, child: NodeRef) -> list[NodeRef]:
    parents: dict[NodeRef, None] = {}
    record = graph.nodes().get(child)
    if record is not None:
        parent_id = str(record.properties.get("parent_id", ""))
        if parent_id:
            parent_scope = record.properties.get("parent_scope") or {}
            if isinstance(parent_scope, dict) and parent_scope:
                from jiuwen_memory.common.type_def import Scope

                scope = Scope(**{key: str(value) for key, value in parent_scope.items()})
            else:
                scope = child.scope
            parent_ref = NodeRef(scope, NodeKind.SUMMARY, parent_id)
            parent = graph.nodes().get(parent_ref)
            if parent is not None and _active(parent):
                parents[parent_ref] = None
    for edge in graph.edges().values():
        if not _active(edge):
            continue
        if edge.kind is EdgeKind.HIERARCHY and edge.src == child:
            parent = edge.dst
        elif edge.kind is EdgeKind.PARENT_OF and edge.dst == child:
            parent = edge.src
        else:
            continue
        parent_record = graph.nodes().get(parent)
        if parent_record is None or not _active(parent_record):
            continue
        child_record = graph.nodes().get(child)
        if child_record is None or str(child_record.properties.get("parent_id", "")) != parent.id:
            continue
        parents[parent] = None
    return sorted(parents, key=lambda ref: ref.key())


def _cosine(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    if not left or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    norm_left = sqrt(sum(a * a for a in left))
    norm_right = sqrt(sum(b * b for b in right))
    if norm_left == 0.0 or norm_right == 0.0:
        return 0.0
    return dot / (norm_left * norm_right)


def _session_turn_refs(graph: Any, memory: NodeRef) -> list[NodeRef]:
    turns: list[NodeRef] = []
    for ref, record in graph.nodes().items():
        if ref.kind is NodeKind.SESSION_TURN and memory in record.sources:
            turns.append(ref)
    return sorted(turns, key=lambda ref: ref.key())


def _session_summary_for_turn(graph: Any, turn: NodeRef) -> NodeRef | None:
    for edge in graph.edges().values():
        if edge.kind is EdgeKind.SESSION_TURN and edge.dst == turn:
            return edge.src
    return None


def _session_children(graph: Any, node: NodeRef) -> list[NodeRef]:
    children: list[NodeRef] = []
    for edge in graph.edges().values():
        if not _active(edge) or edge.kind is not EdgeKind.SESSION_TURN:
            continue
        if edge.src == node:
            children.append(edge.dst)
    return sorted(dict.fromkeys(children), key=lambda ref: ref.key())


def _has_session_nodes(graph: Any) -> bool:
    return any(
        ref.kind in {NodeKind.SESSION_SUMMARY, NodeKind.SESSION_TURN}
        for ref in graph.nodes()
    )


def _turn_memories(graph: Any, turn: NodeRef) -> list[NodeRef]:
    return _node_memory_ref(graph, turn)


def _session_pairs(graph: Any, summary: NodeRef) -> list[NodeRef]:
    pairs: list[NodeRef] = []
    for edge in graph.edges().values():
        if not _active(edge) or edge.kind is not EdgeKind.SESSION_PAIR:
            continue
        if edge.src == summary:
            pairs.append(edge.dst)
        elif edge.dst == summary:
            pairs.append(edge.src)
    return sorted(dict.fromkeys(pairs), key=lambda ref: ref.key())


class SourceBacktrackStrategy:
    def __init__(self, config: UnifiedIndexConfig) -> None:
        self._config = config
        self.name = "source"

    def expand(self, ctx, graph, seeds: list[Seed]) -> ExpansionResult:
        if not self._config.expand_enabled("source"):
            return ExpansionResult(self.name, status="not_applicable")
        candidates: dict[NodeRef, Candidate] = {}
        for seed in seeds:
            target = seed.target
            if isinstance(target, NodeRef) and target.kind is NodeKind.SOURCE:
                memories = graph.memories_for_source(target)
                for memory in memories:
                    candidates[memory] = Candidate(
                        memory=memory,
                        score=seed.normalized_score,
                        strategy=self.name,
                        evidence=(target,),
                        path=(memory, target),
                        sources=(target,),
                    )
                continue
            for memory in _seed_memories(graph, seed):
                evidence = graph.evidence([memory]).groups.get(memory, ())
                if not evidence and memory == target:
                    continue
                candidate = Candidate(
                    memory=memory,
                    score=seed.normalized_score,
                    strategy=self.name,
                    evidence=tuple(evidence),
                    path=(memory, *tuple(evidence)),
                    sources=tuple(item for item in evidence if item.kind is NodeKind.SOURCE),
                )
                current = candidates.get(memory)
                if current is None or candidate.score > current.score:
                    candidates[memory] = candidate
        if not seeds:
            return ExpansionResult(self.name, status="no_data")
        return ExpansionResult(
            self.name,
            candidates=tuple(candidates.values()),
            status="ran" if candidates else "empty",
            counts={"candidates": len(candidates)},
        )


class RulesStrategy:
    def __init__(self, config: UnifiedIndexConfig) -> None:
        self._config = config
        self.name = "rules"

    def expand(self, ctx, graph, seeds: list[Seed]) -> ExpansionResult:
        if not self._config.expand_enabled("rules"):
            return ExpansionResult(
                self.name, status="not_applicable", truncated_reason="rules_disabled"
            )
        if not seeds:
            return ExpansionResult(self.name, status="no_data")
        time_enabled = self._config.expand_enabled("time_bonus")
        additive = self._config.rules_score_mode == "additive"
        budget = (
            ctx.budget
            if isinstance(ctx.budget, ExecutionBudget)
            else ExecutionBudget.from_config(self._config)
        )
        candidates: dict[NodeRef, Candidate] = {}
        ordered_seeds = sorted(
            seeds, key=lambda seed: (-seed.normalized_score, seed.target.key())
        )
        for seed in ordered_seeds[:6]:
            for memory in _seed_memories(graph, seed):
                record = graph.nodes().get(memory)
                if record is None or not _active(record):
                    continue
                # Shared entity / scene are dynamic relation discoveries.
                edge_batch = graph.neighbors(
                    [memory],
                    EdgeQuery(
                        kinds=frozenset({"shared_entity", "scene"}),
                        direction=EdgeDirection.BIDIRECTIONAL,
                        limit=max(1, budget.fanout),
                    ),
                )
                hits: dict[NodeRef, set[str]] = {}
                edges_for: dict[NodeRef, list[EdgeRecord]] = {}
                for edges in edge_batch.groups.values():
                    for edge in edges:
                        neighbor = _neighbor(edge, memory, EdgeDirection.BIDIRECTIONAL)
                        if neighbor is None or neighbor == memory:
                            continue
                        other = graph.nodes().get(neighbor)
                        if other is None or not _active(other):
                            continue
                        if neighbor.kind not in {NodeKind.MEMORY, NodeKind.SUMMARY}:
                            continue
                        hits.setdefault(neighbor, set()).add(edge.kind.value)
                        edges_for.setdefault(neighbor, []).append(edge)
                for neighbor, kinds in hits.items():
                    entity_hit = EdgeKind.SHARED_ENTITY.value in kinds
                    scene_hit = EdgeKind.SCENE.value in kinds
                    if additive:
                        base = (0.55 if entity_hit else 0.0) + (
                            0.30 if scene_hit else 0.0
                        )
                    else:
                        base = 0.55 if entity_hit else 0.0
                        if scene_hit:
                            base = max(base, 0.30)
                    score = base
                    if time_enabled and kinds:
                        days = _time_days(record, graph.nodes()[neighbor])
                        if days is not None:
                            score += 0.1 / (1.0 + days)
                    self._put(
                        candidates,
                        Candidate(
                            memory=neighbor,
                            score=score,
                            strategy=self.name,
                            evidence=tuple(edge.ref for edge in edges_for[neighbor]),
                            path=(memory, neighbor),
                        ),
                    )
                # Confirmed parent-child rule: direct child scores 1; after hitting
                # a related summary at most one more layer is taken at 0.95.
                direct_score = 1.0 if memory.kind is NodeKind.MEMORY else 0.95
                for child in _children(graph, memory)[:8]:
                    self._put(
                        candidates,
                        Candidate(
                            memory=child,
                            score=direct_score,
                            strategy=self.name,
                            evidence=(memory, child),
                            path=(memory, child),
                        ),
                    )
                for parent in _parents(graph, memory):
                    for child in _children(graph, parent)[:8]:
                        if child == memory:
                            continue
                        self._put(
                            candidates,
                            Candidate(
                                memory=child,
                                score=0.95,
                                strategy=self.name,
                                evidence=(parent, child),
                                path=(memory, parent, child),
                            ),
                        )
        return ExpansionResult(
            self.name,
            candidates=tuple(candidates.values()),
            status="ran" if candidates else "empty",
            counts={"candidates": len(candidates)},
        )

    @staticmethod
    def _put(candidates: dict[NodeRef, Candidate], candidate: Candidate) -> None:
        current = candidates.get(candidate.memory)
        if current is None or candidate.score > current.score:
            candidates[candidate.memory] = candidate


class BfsStrategy:
    def __init__(self, config: UnifiedIndexConfig) -> None:
        self._config = config
        self.name = "bfs"

    def expand(self, ctx, graph, seeds: list[Seed]) -> ExpansionResult:
        if not self._config.expand_enabled("bfs"):
            return ExpansionResult(self.name, status="not_applicable")
        if not seeds:
            return ExpansionResult(self.name, status="no_data")
        budget = (
            ctx.budget
            if isinstance(ctx.budget, ExecutionBudget)
            else ExecutionBudget.from_config(self._config)
        )
        best: dict[NodeRef, Candidate] = {}
        visited: set[NodeRef] = set()
        frontier: dict[NodeRef, tuple[float, tuple[NodeRef, ...]]] = {}
        for seed in seeds:
            for memory in _seed_memories(graph, seed):
                current = frontier.get(memory)
                score = seed.normalized_score
                if current is None or score > current[0]:
                    frontier[memory] = (score, (memory,))
        if not frontier:
            return ExpansionResult(self.name, status="empty")
        truncated = ""
        frontier_nodes = set(frontier)
        visited.update(frontier_nodes)
        for depth in range(1, max(1, budget.hops) + 1):
            if not frontier or budget.expired():
                if budget.expired():
                    truncated = "timeout"
                break
            next_frontier: dict[NodeRef, tuple[float, tuple[NodeRef, ...]]] = {}
            for node in sorted(frontier, key=lambda ref: ref.key()):
                if budget.nodes <= 0 or budget.edges <= 0:
                    truncated = "budget"
                    break
                seed_score, path = frontier[node]
                batch = graph.neighbors(
                    [node],
                    EdgeQuery(
                        kinds=frozenset(),
                        direction=EdgeDirection.FORWARD,
                        limit=max(1, min(budget.fanout, budget.edges)),
                        remaining_nodes=max(0, budget.nodes),
                        remaining_edges=max(0, budget.edges),
                    ),
                )
                if batch.truncated:
                    truncated = batch.truncated
                for edges in batch.groups.values():
                    budget.take_edges(len(edges))
                    for edge in edges:
                        neighbor = _neighbor(edge, node, EdgeDirection.FORWARD)
                        if neighbor is None or neighbor in visited:
                            continue
                        visited.add(neighbor)
                        budget.take_nodes(1)
                        contribution = seed_score / (1.0 + depth)
                        path_to = (*path, neighbor)
                        record = graph.nodes().get(neighbor)
                        if (
                            record is not None
                            and _active(record)
                            and neighbor.kind in {NodeKind.MEMORY, NodeKind.SUMMARY}
                        ):
                            candidate = Candidate(
                                memory=neighbor,
                                score=contribution,
                                strategy=self.name,
                                evidence=(edge.ref,),
                                path=path_to,
                            )
                            current = best.get(neighbor)
                            if current is None or candidate.score > current.score:
                                best[neighbor] = candidate
                        current = next_frontier.get(neighbor)
                        if current is None or contribution > current[0]:
                            next_frontier[neighbor] = (seed_score, path_to)
            frontier = next_frontier
            if truncated == "budget":
                break
        return ExpansionResult(
            self.name,
            candidates=tuple(best.values()),
            status="truncated" if truncated else ("ran" if best else "empty"),
            counts={"candidates": len(best), "visited": len(visited)},
            truncated_reason=truncated,
        )


class PprStrategy:
    def __init__(self, config: UnifiedIndexConfig) -> None:
        self._config = config
        self.name = "ppr"

    def expand(self, ctx, graph, seeds: list[Seed]) -> ExpansionResult:
        if not self._config.expand_enabled("ppr"):
            return ExpansionResult(self.name, status="not_applicable")
        if not seeds:
            return ExpansionResult(self.name, status="no_data")
        budget = (
            ctx.budget
            if isinstance(ctx.budget, ExecutionBudget)
            else ExecutionBudget.from_config(self._config)
        )
        spec = EdgeQuery(
            kinds=frozenset(),
            direction=EdgeDirection.BIDIRECTIONAL
            if self._config.ppr_bidirectional
            else EdgeDirection.FORWARD,
            limit=max(1, budget.edges),
            remaining_nodes=max(0, budget.nodes),
            remaining_edges=max(0, budget.edges),
        )
        weighted = graph.adjacency(seeds, spec)
        if not weighted.nodes:
            return ExpansionResult(self.name, status="empty")
        outcome = run_ppr(
            weighted,
            seeds,
            alpha=self._config.ppr_alpha,
            iterations=self._config.ppr_iterations,
            tolerance=self._config.ppr_tolerance,
        )
        if not outcome.converged:
            return ExpansionResult(
                self.name,
                status="failed",
                truncated_reason=outcome.reason,
                counts={"iterations": outcome.iterations},
            )
        candidates: list[Candidate] = []
        for node, score in sorted(
            outcome.scores.items(), key=lambda item: (-item[1], item[0].key())
        ):
            if node.kind not in {NodeKind.MEMORY, NodeKind.SUMMARY}:
                continue
            candidates.append(
                Candidate(
                    memory=node,
                    score=score,
                    strategy=self.name,
                    evidence=(node,),
                    path=(node,),
                )
            )
        return ExpansionResult(
            self.name,
            candidates=tuple(candidates),
            status="truncated" if weighted.truncated else ("ran" if candidates else "empty"),
            counts={
                "candidates": len(candidates),
                "iterations": outcome.iterations,
                "score_total": round(outcome.total, 10),
            },
            truncated_reason=weighted.truncated,
        )


class TreeStrategy:
    def __init__(self, config: UnifiedIndexConfig) -> None:
        self._config = config

    def expand(self, ctx, graph, seeds: list[Seed]) -> ExpansionResult:
        rollup = self._config.expand_enabled("rollup")
        down = self._config.expand_enabled("down")
        if not (rollup or down):
            return ExpansionResult("tree", status="not_applicable")
        if not self._config.edge_enabled("hierarchy"):
            return ExpansionResult(
                "tree", status="not_applicable", truncated_reason="hierarchy_disabled"
            )
        if not seeds:
            return ExpansionResult("tree", status="no_data")
        budget = (
            ctx.budget
            if isinstance(ctx.budget, ExecutionBudget)
            else ExecutionBudget.from_config(self._config)
        )
        candidates: dict[NodeRef, Candidate] = {}
        seed_memories: set[NodeRef] = set()
        for seed in seeds:
            for memory in _seed_memories(graph, seed):
                seed_memories.add(memory)
                if rollup:
                    for parent in _parents(graph, memory):
                        self._put(candidates, Candidate(
                            memory=parent, score=seed.normalized_score, strategy="rollup",
                            evidence=(memory,), path=(memory, parent),
                        ))
                        if down:
                            self._down(graph, parent, seed.normalized_score, 1, budget, candidates)
                if down:
                    self._down(graph, memory, seed.normalized_score, 1, budget, candidates)
        # A tree expansion returns related candidates, not the seed itself.
        candidates = {
            ref: candidate for ref, candidate in candidates.items()
            if ref not in seed_memories
        }
        status = "ran" if candidates else "empty"
        return ExpansionResult(
            "tree", candidates=tuple(candidates.values()), status=status,
            counts={"candidates": len(candidates)},
        )

    def _down(
        self, graph: Any, start: NodeRef, base_score: float, start_depth: int,
        budget: ExecutionBudget, candidates: dict[NodeRef, Candidate],
    ) -> None:
        frontier = [(start, start_depth)]
        seen: set[NodeRef] = {start}
        while frontier:
            node, depth = frontier.pop(0)
            if depth > max(1, budget.tree_depth):
                continue
            for child in _children(graph, node):
                if child in seen:
                    continue
                seen.add(child)
                score = base_score * (0.95 ** depth)
                self._put(candidates, Candidate(
                    memory=child, score=score, strategy="down",
                    evidence=(node,), path=(node, child),
                ))
                frontier.append((child, depth + 1))

    @staticmethod
    def _put(candidates: dict[NodeRef, Candidate], candidate: Candidate) -> None:
        current = candidates.get(candidate.memory)
        if current is None or candidate.score > current.score:
            candidates[candidate.memory] = candidate


class RoleViewStrategy:
    def __init__(self, config: UnifiedIndexConfig) -> None:
        self._config = config
        self.name = "role_view"

    def expand(self, ctx, graph, seeds: list[Seed]) -> ExpansionResult:
        if not self._config.expand_enabled("role_view"):
            return ExpansionResult(self.name, status="not_applicable")
        if not self._config.edge_enabled("role"):
            return ExpansionResult(
                self.name, status="not_applicable", truncated_reason="role_edges_disabled"
            )
        policy = ctx.role_policy
        if policy is None:
            return ExpansionResult(
                self.name, status="not_applicable", truncated_reason="no_role_context"
            )
        if not getattr(policy, "authorized", False):
            return ExpansionResult(
                self.name, status="not_applicable", truncated_reason="unauthorized"
            )
        if not seeds:
            return ExpansionResult(self.name, status="no_data")
        allowed_kinds = set(getattr(policy, "allowed_kinds", ()) or ()) | {"role"}
        max_steps = max(1, int(getattr(policy, "max_steps", 1)))
        direction = (
            EdgeDirection.BIDIRECTIONAL
            if getattr(policy, "direction", "forward") == "both"
            else (
                EdgeDirection.BACKWARD
                if getattr(policy, "direction", "forward") == "backward"
                else EdgeDirection.FORWARD
            )
        )
        candidates: dict[NodeRef, Candidate] = {}
        frontier = {node for seed in seeds for node in _seed_memories(graph, seed)}
        visited = set(frontier)
        for step in range(1, max_steps + 1):
            if not frontier:
                break
            next_frontier: set[NodeRef] = set()
            for node in sorted(frontier, key=lambda ref: ref.key()):
                for edge in graph.edges().values():
                    if edge.kind.value not in allowed_kinds or not _active(edge):
                        continue
                    if not policy.allows_edge(edge, step):
                        continue
                    forward = edge.src == node
                    if not (forward or edge.dst == node):
                        continue
                    if not policy.allows_direction(edge, forward):
                        continue
                    neighbor = _neighbor(edge, node, direction)
                    if neighbor is None or neighbor in visited:
                        continue
                    visited.add(neighbor)
                    next_frontier.add(neighbor)
                    record = graph.nodes().get(neighbor)
                    if record is None or not _active(record):
                        continue
                    if neighbor.kind in {NodeKind.MEMORY, NodeKind.SUMMARY}:
                        candidates[neighbor] = Candidate(
                            memory=neighbor,
                            score=1.0 / (1.0 + step),
                            strategy=self.name,
                            evidence=(edge.ref,),
                            path=(node, neighbor),
                        )
            frontier = next_frontier
        return ExpansionResult(
            self.name,
            candidates=tuple(candidates.values()),
            status="ran" if candidates else "empty",
            counts={"candidates": len(candidates)},
        )


class RelatedChildrenStrategy:
    """`expand.related_children`: related time-tree and session-tree child references."""

    def __init__(self, config: UnifiedIndexConfig) -> None:
        self._config = config
        self.name = "related_children"

    def expand(self, ctx, graph, seeds: list[Seed]) -> ExpansionResult:
        if not self._config.expand_enabled("related_children"):
            return ExpansionResult(self.name, status="not_applicable")
        if not _has_session_nodes(graph) and not (
            self._config.edge_enabled("hierarchy")
            and any(edge.kind is EdgeKind.HIERARCHY for edge in graph.edges().values())
        ):
            return ExpansionResult(
                self.name, status="not_applicable", truncated_reason="no_related_edges"
            )
        if not seeds:
            return ExpansionResult(self.name, status="no_data")
        candidates: dict[NodeRef, Candidate] = {}

        def add(memory: NodeRef, score: float, evidence_ref: NodeRef, path: tuple) -> None:
            candidate = Candidate(
                memory=memory, score=score, strategy=self.name,
                evidence=(evidence_ref,), path=path,
            )
            current = candidates.get(memory)
            if current is None or candidate.score > current.score:
                candidates[memory] = candidate

        for seed in seeds:
            score = seed.normalized_score * 0.95
            targets: list[NodeRef] = []
            target = seed.target
            if isinstance(target, NodeRef):
                targets.append(target)
            else:
                edge = graph.edges().get(target)
                if edge is not None:
                    targets.extend([edge.src, edge.dst])
            for target in targets:
                if self._config.edge_enabled("hierarchy") and target.kind in {
                    NodeKind.MEMORY, NodeKind.SUMMARY
                }:
                    for child in _children(graph, target)[:8]:
                        if child.kind in {NodeKind.MEMORY, NodeKind.SUMMARY}:
                            add(child, score, target, (target, child))
                turn_targets: list[NodeRef] = []
                if target.kind is NodeKind.SESSION_SUMMARY:
                    turn_targets = [target]
                elif target.kind is NodeKind.SESSION_TURN:
                    turn_targets = [target]
                elif target.kind in {NodeKind.MEMORY, NodeKind.SUMMARY}:
                    turn_targets = _session_turn_refs(graph, target)
                for turn in turn_targets:
                    summary = (
                        turn if turn.kind is NodeKind.SESSION_SUMMARY
                        else _session_summary_for_turn(graph, turn)
                    )
                    if summary is None:
                        continue
                    for child in _session_children(graph, summary)[:8]:
                        for memory in _turn_memories(graph, child):
                            if memory == seed.target:
                                continue
                            add(memory, score, child, (summary, child, memory))
        return ExpansionResult(
            self.name, candidates=tuple(candidates.values()),
            status="ran" if candidates else "empty",
            counts={"candidates": len(candidates)},
        )


class SessionDenseStrategy:
    """`expand.session_dense`: independent session turn/summary vector entry point."""

    def __init__(self, config: UnifiedIndexConfig) -> None:
        self._config = config
        self.name = "session_dense"

    def expand(self, ctx, graph, seeds: list[Seed]) -> ExpansionResult:
        if not self._config.expand_enabled("session_dense"):
            return ExpansionResult(self.name, status="not_applicable")
        if not _has_session_nodes(graph):
            return ExpansionResult(
                self.name, status="not_applicable",
                truncated_reason="no_session_index",
            )
        parsed = getattr(ctx, "parsed", None)
        vector = tuple(float(item) for item in (getattr(parsed, "vector", ()) or ()))
        if not vector:
            return ExpansionResult(self.name, status="no_data", truncated_reason="no_query_vector")
        scored: list[tuple[float, NodeRef]] = []
        for target, entry in graph.vectors().items():
            if isinstance(target, NodeRef) and target.kind in {
                NodeKind.SESSION_TURN, NodeKind.SESSION_SUMMARY
            }:
                score = _cosine(vector, entry.vector)
                if score > 0:
                    scored.append((score, target))
        if not scored:
            return ExpansionResult(self.name, status="empty")
        scored.sort(key=lambda item: (-item[0], item[1].key()))
        top = scored[: max(1, min(20, self._config.budget_candidates))]
        candidates: dict[NodeRef, Candidate] = {}
        for score, target in top:
            for memory in _node_memory_ref(graph, target):
                candidate = Candidate(
                    memory=memory, score=score, strategy=self.name,
                    evidence=(target,), path=(target, memory),
                )
                current = candidates.get(memory)
                if current is None or candidate.score > current.score:
                    candidates[memory] = candidate
        return ExpansionResult(
            self.name, candidates=tuple(candidates.values()),
            status="ran" if candidates else "empty",
            counts={"candidates": len(candidates), "vector_hits": len(scored)},
        )


class SessionHierarchyStrategy:
    """`expand.session_hierarchy`: session summary -> sibling turns."""

    def __init__(self, config: UnifiedIndexConfig) -> None:
        self._config = config
        self.name = "session_hierarchy"

    def expand(self, ctx, graph, seeds: list[Seed]) -> ExpansionResult:
        if not self._config.expand_enabled("session_hierarchy"):
            return ExpansionResult(self.name, status="not_applicable")
        if not self._config.build_enabled("session_tree"):
            return ExpansionResult(
                self.name, status="not_applicable", truncated_reason="session_tree_disabled"
            )
        if not _has_session_nodes(graph):
            return ExpansionResult(
                self.name, status="not_applicable",
                truncated_reason="no_session_index",
            )
        if not seeds:
            return ExpansionResult(self.name, status="no_data")
        candidates: dict[NodeRef, Candidate] = {}
        for seed in seeds:
            score = seed.normalized_score * 0.95
            summaries = _seed_session_summaries(graph, seed)
            for summary in summaries:
                for turn in _session_children(graph, summary)[:8]:
                    for memory in _turn_memories(graph, turn):
                        if memory == seed.target:
                            continue
                        candidate = Candidate(
                            memory=memory, score=score, strategy=self.name,
                            evidence=(turn,), path=(summary, turn, memory),
                        )
                        current = candidates.get(memory)
                        if current is None or candidate.score > current.score:
                            candidates[memory] = candidate
        return ExpansionResult(
            self.name, candidates=tuple(candidates.values()),
            status="ran" if candidates else "empty",
            counts={"candidates": len(candidates)},
        )


class SessionGraphStrategy:
    """`expand.session_graph`: follow session-pair edges to turns in other sessions."""

    def __init__(self, config: UnifiedIndexConfig) -> None:
        self._config = config
        self.name = "session_graph"

    def expand(self, ctx, graph, seeds: list[Seed]) -> ExpansionResult:
        if not self._config.expand_enabled("session_graph"):
            return ExpansionResult(self.name, status="not_applicable")
        if not self._config.edge_enabled("session_pair"):
            return ExpansionResult(
                self.name, status="not_applicable", truncated_reason="session_pair_disabled"
            )
        if not _has_session_nodes(graph):
            return ExpansionResult(
                self.name, status="not_applicable",
                truncated_reason="no_session_index",
            )
        if not seeds:
            return ExpansionResult(self.name, status="no_data")
        budget = (
            ctx.budget
            if isinstance(ctx.budget, ExecutionBudget)
            else ExecutionBudget.from_config(self._config)
        )
        candidates: dict[NodeRef, Candidate] = {}
        for seed in seeds:
            starts = _seed_session_summaries(graph, seed)
            frontier: list[tuple[NodeRef, int]] = [(summary, 0) for summary in starts]
            visited = {summary for summary, _ in frontier}
            while frontier:
                summary, depth = frontier.pop(0)
                if depth >= max(1, budget.hops):
                    continue
                for other in _session_pairs(graph, summary):
                    if other in visited:
                        continue
                    visited.add(other)
                    frontier.append((other, depth + 1))
                    score = seed.normalized_score * (0.9 ** (depth + 1))
                    for turn in _session_children(graph, other):
                        for memory in _turn_memories(graph, turn):
                            if memory == seed.target:
                                continue
                            candidate = Candidate(
                                memory=memory, score=score, strategy=self.name,
                                evidence=(other, turn), path=(summary, other, turn, memory),
                            )
                            current = candidates.get(memory)
                            if current is None or candidate.score > current.score:
                                candidates[memory] = candidate
        return ExpansionResult(
            self.name, candidates=tuple(candidates.values()),
            status="ran" if candidates else "empty",
            counts={"candidates": len(candidates)},
        )


def _seed_session_summaries(graph: Any, seed: Seed) -> list[NodeRef]:
    target = seed.target
    refs: list[NodeRef] = []
    if isinstance(target, EdgeRef):
        edge = graph.edges().get(target)
        if edge is not None:
            refs.extend([edge.src, edge.dst])
    else:
        refs.append(target)
    summaries: list[NodeRef] = []
    for ref in refs:
        if ref.kind is NodeKind.SESSION_SUMMARY:
            summaries.append(ref)
        elif ref.kind is NodeKind.SESSION_TURN:
            summary = _session_summary_for_turn(graph, ref)
            if summary is not None:
                summaries.append(summary)
        else:
            for memory in _node_memory_ref(graph, ref):
                for turn in _session_turn_refs(graph, memory):
                    summary = _session_summary_for_turn(graph, turn)
                    if summary is not None:
                        summaries.append(summary)
    return sorted(dict.fromkeys(summaries), key=lambda ref: ref.key())


__all__ = [
    "BfsStrategy",
    "PprStrategy",
    "RelatedChildrenStrategy",
    "RoleViewStrategy",
    "RulesStrategy",
    "SessionDenseStrategy",
    "SessionGraphStrategy",
    "SessionHierarchyStrategy",
    "SourceBacktrackStrategy",
    "TreeStrategy",
]
