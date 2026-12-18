# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""统一记忆索引检索流程：固定快照、种子、独立扩展策略、合并与授权回读。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from time import perf_counter
from typing import Any

from jiuwen_memory.common.errors import AuthenticationError, PermissionDeniedError
from jiuwen_memory.common.type_def import (
    Candidate,
    ChannelEvidence,
    ExpansionResult,
    NodeKind,
    NodeRef,
    QueryContext,
    RecallChannel,
    ScoredMemoryUnit,
    normalize_scores,
)
from jiuwen_memory.config.unified_memory_index import UnifiedIndexConfig
from jiuwen_memory.storage.relation_index import RelationIndex

from .budget import ExecutionBudget
from .resolver import UnifiedCandidateResolver
from .role import role_policy_from_extension
from .seeds import UnifiedSeedProvider
from .strategies import (
    BfsStrategy,
    PprStrategy,
    RelatedChildrenStrategy,
    RoleViewStrategy,
    RulesStrategy,
    SessionDenseStrategy,
    SessionGraphStrategy,
    SessionHierarchyStrategy,
    SourceBacktrackStrategy,
    TreeStrategy,
)


@dataclass
class UnifiedFlowOutcome:
    candidates: list[ScoredMemoryUnit]
    diagnostics: dict[str, Any]


class UnifiedRetrievalFlow:
    def __init__(
        self,
        index: RelationIndex,
        config: UnifiedIndexConfig,
        *,
        domain_store: Any,
        embedder: Any | None = None,
    ) -> None:
        self._index = index
        self._config = config
        self._domain = domain_store
        self._embedder = embedder

    @property
    def config(self) -> UnifiedIndexConfig:
        return self._config

    @property
    def index(self) -> RelationIndex:
        return self._index

    def expand(
        self,
        scope,
        parsed,
        base_candidates: list[ScoredMemoryUnit],
    ) -> UnifiedFlowOutcome:
        started = perf_counter()
        budget = ExecutionBudget.from_config(self._config)
        ctx = QueryContext(
            scope=scope,
            query=getattr(parsed, "raw", ""),
            parsed=parsed,
            filters=getattr(parsed, "recheck_filters", None),
            role_policy=role_policy_from_extension(parsed),
            as_of=getattr(parsed, "as_of", None),
            readback=lambda query_scope, ids: self._domain.get_for_recall(query_scope, ids),
            budget=budget,
            config=self._config,
            snapshot_version=str(
                (getattr(parsed, "extensions", {}) or {}).get("unified_snapshot_version", "")
            ),
        )
        diagnostics: dict[str, Any] = {
            "config_version": self._config.fingerprint,
            "strict": self._config.strict,
            "seed_policy": self._config.seed_policy,
            "tree_order": self._config.tree_order,
            "actual_mode": "unified",
            "evidence_ordered_pack": self._config.evidence_ordered_pack,
            "rules_score_mode": self._config.rules_score_mode,
        }
        extensions = getattr(parsed, "extensions", {}) or {}
        explicit_shards = extensions.get("shards")
        if explicit_shards not in (None, "", [], ()):
            diagnostics.update(
                {
                    "actual_mode": "not_applicable",
                    "fallback_reason": "explicit_shards_unsupported",
                    "status": "empty",
                    "candidate_counts": {"base": len(base_candidates), "graph": 0, "returned": 0},
                    "elapsed_ms": round((perf_counter() - started) * 1000.0, 3),
                }
            )
            return UnifiedFlowOutcome([], diagnostics)

        fallback_reason = ""
        view = None
        try:
            view = self._index.snapshot(ctx)
        except Exception as exc:  # noqa: BLE001 - lightweight mode may still use authorized inverted index
            fallback_reason = f"snapshot_failed:{type(exc).__name__}"
        if view is not None and getattr(view, "expired", False):
            fallback_reason = "snapshot_expired"
            view = None
        graph_available = view is not None
        if graph_available:
            diagnostics["generation"] = getattr(view, "snapshot_version", "")
        elif fallback_reason:
            diagnostics["fallback_reason"] = fallback_reason

        seeds = UnifiedSeedProvider(
            base_candidates,
            parsed,
            self._config,
            view,
            embedder=self._embedder,
        ).recall(ctx)
        diagnostics["seed_channels"] = _count_channels(seeds)
        diagnostics["seed_total"] = len(seeds)
        session_dense = self._config.expand_enabled("session_dense")
        graph_empty = bool(
            graph_available
            and not any(
                ref.kind in {NodeKind.MEMORY, NodeKind.SUMMARY} for ref in view.nodes()
            )
        )
        fallback_possible = self._config.expand_enabled("rules") and (
            not graph_available or graph_empty
        )
        if not seeds and not session_dense and not fallback_possible:
            diagnostics.update(
                {
                    "strategies": _empty_strategy_status(self._config),
                    "status": "empty",
                    "candidate_counts": {"base": len(base_candidates), "graph": 0, "returned": 0},
                    "elapsed_ms": round((perf_counter() - started) * 1000.0, 3),
                }
            )
            return UnifiedFlowOutcome([], diagnostics)

        results: list[ExpansionResult] = []
        if graph_available:
            results = self._run_strategies(ctx, view, seeds)
            memory_nodes = [
                ref for ref in view.nodes() if ref.kind in {NodeKind.MEMORY, NodeKind.SUMMARY}
            ]
            if not memory_nodes and self._config.expand_enabled("rules"):
                fallback = self._keyword_fallback(
                    ctx, parsed, base_candidates, budget,
                )
                if fallback is not None:
                    results.append(fallback)
                    diagnostics["lightweight_fallback"] = fallback.status
        else:
            # No usable graph snapshot: lightweight mode uses authorized inverted-index
            # neighbors instead of scanning all texts.
            if self._config.expand_enabled("rules"):
                fallback = self._keyword_fallback(ctx, parsed, base_candidates, budget)
                if fallback is not None:
                    results.append(fallback)
                    diagnostics["lightweight_fallback"] = fallback.status
                diagnostics["actual_mode"] = "lightweight_fallback"
            else:
                diagnostics["actual_mode"] = "fallback"
                diagnostics["lightweight_fallback"] = "not_applicable"
        diagnostics["strategies"] = _strategy_status(self._config, results)
        diagnostics["timeout"] = budget.expired()
        merged = self._merge(results)

        base_ids = {candidate.unit_id for candidate in base_candidates}
        remaining = max(0, self._config.budget_candidates - len(base_ids))
        merged.sort(key=lambda candidate: (-candidate.score, candidate.memory.key()))
        truncated = len(merged) > remaining
        merged = merged[:remaining]
        for candidate in merged:
            candidate.truncated = truncated
        diagnostics["truncated"] = truncated
        diagnostics["budget_remaining"] = {
            "nodes": budget.nodes,
            "edges": budget.edges,
            "candidates": budget.candidates,
        }

        resolved = UnifiedCandidateResolver().resolve(
            ctx, [ExpansionResult(strategy="merged", candidates=tuple(merged))]
        )
        diagnostics["resolver"] = {
            "status": resolved.status,
            "missing": resolved.dropped_missing,
            "filtered": resolved.dropped_filtered,
            "diagnostics": resolved.diagnostics,
        }
        ordered = sorted(
            resolved.candidates,
            key=lambda item: (
                -item.score,
                item.memory.scope.org,
                item.memory.scope.space,
                item.memory.scope.user,
                item.memory.scope.agent,
                item.memory.scope.session,
                item.memory.id,
            ),
        )
        candidates: list[ScoredMemoryUnit] = []
        for rank, item in enumerate(ordered, 1):
            candidates.append(
                ScoredMemoryUnit(
                    unit=item.memory,
                    score=item.score,
                    channel=RecallChannel.GRAPH,
                    evidence=[
                        ChannelEvidence(
                            channel=RecallChannel.GRAPH,
                            rank=rank,
                            score=item.score,
                            weight=1.0,
                            contribution=item.score,
                        )
                    ],
                )
            )
        diagnostics["candidate_counts"] = {
            "base": len(base_candidates),
            "merged": len(merged),
            "returned": len(candidates),
        }
        diagnostics["status"] = "ran" if candidates else "empty"
        diagnostics["elapsed_ms"] = round((perf_counter() - started) * 1000.0, 3)
        return UnifiedFlowOutcome(candidates, diagnostics)

    def _keyword_fallback(
        self,
        ctx: QueryContext,
        parsed,
        base_candidates: list[ScoredMemoryUnit],
        budget: ExecutionBudget,
    ) -> ExpansionResult | None:
        """Authorized inverted-index neighbors when no graph snapshot exists."""

        recall = getattr(self._domain, "recall", None)
        get_for_recall = getattr(self._domain, "get_for_recall", None)
        if not callable(recall) or not callable(get_for_recall):
            return None
        base_query = replace(
            parsed, vector=[], channels=[RecallChannel.KEYWORD, RecallChannel.DOCUMENT]
        )
        keywords = [str(word).strip() for word in (parsed.keywords or []) if str(word).strip()]
        fallback_words = keywords[:4] or [
            (parsed.rewritten or parsed.raw or "").strip() or base_query.raw
        ]
        unit_ids: list[str] = []
        try:
            for word in fallback_words:
                if budget.expired():
                    break
                word_query = replace(
                    base_query, raw=word, rewritten=word, keywords=[word],
                )
                recalled = recall(
                    ctx.scope,
                    word_query,
                    channels=[RecallChannel.KEYWORD, RecallChannel.DOCUMENT],
                    recall_limit=8,
                )
                per_word: list[str] = []
                for batch in getattr(recalled, "batches", ()):
                    for candidate in batch.candidates:
                        if candidate.unit_id not in per_word:
                            per_word.append(candidate.unit_id)
                for unit_id in per_word[:8]:
                    if unit_id not in unit_ids:
                        unit_ids.append(unit_id)
            if not unit_ids:
                return ExpansionResult(
                    "lightweight_fallback", status="empty", truncated_reason="no_keyword_hit"
                )
            units = list(get_for_recall(ctx.scope, unit_ids))
        except (AuthenticationError, PermissionDeniedError):
            raise
        except Exception as exc:  # noqa: BLE001 - optional lightweight path degrades
            return ExpansionResult(
                "lightweight_fallback", status="failed",
                truncated_reason=f"keyword_fallback_failed:{type(exc).__name__}",
            )
        if budget.expired():
            return ExpansionResult(
                "lightweight_fallback", status="truncated", truncated_reason="timeout"
            )
        base_ids = {candidate.unit_id for candidate in base_candidates}
        candidates: list[Candidate] = []
        for rank, unit in enumerate(units):
            if unit.id in base_ids:
                continue
            memory = NodeRef(unit.scope, NodeKind.MEMORY, unit.id)
            candidates.append(Candidate(
                memory=memory, score=1.0 / (rank + 1), strategy="lightweight_fallback",
                evidence=(memory,), path=(memory,),
            ))
        return ExpansionResult(
            "lightweight_fallback", candidates=tuple(candidates),
            status="ran" if candidates else "empty",
            counts={"candidates": len(candidates), "readback": len(units)},
        )

    # -- strategy execution --------------------------------------------------
    def _run_strategies(self, ctx: QueryContext, view: Any, seeds: list) -> list[ExpansionResult]:
        config = self._config
        graph_strategies: list[Any] = []
        if config.expand_enabled("source"):
            graph_strategies.append(SourceBacktrackStrategy(config))
        if config.expand_enabled("rules"):
            graph_strategies.append(RulesStrategy(config))
        if config.expand_enabled("bfs"):
            graph_strategies.append(BfsStrategy(config))
        if config.expand_enabled("ppr"):
            graph_strategies.append(PprStrategy(config))
        if config.expand_enabled("role_view"):
            graph_strategies.append(RoleViewStrategy(config))
        if config.expand_enabled("session_dense"):
            graph_strategies.append(SessionDenseStrategy(config))
        if config.expand_enabled("session_hierarchy"):
            graph_strategies.append(SessionHierarchyStrategy(config))
        if config.expand_enabled("session_graph"):
            graph_strategies.append(SessionGraphStrategy(config))
        tree_strategies: list[Any] = []
        if config.expand_enabled("rollup") or config.expand_enabled("down"):
            tree_strategies.append(TreeStrategy(config))
        if config.expand_enabled("related_children"):
            tree_strategies.append(RelatedChildrenStrategy(config))
        order = config.tree_order
        if order == "parallel":
            return self._run_parallel(ctx, view, seeds, [*graph_strategies, *tree_strategies])
        if order == "tree_first":
            ordered = [*tree_strategies, *graph_strategies]
        else:
            ordered = [*graph_strategies, *tree_strategies]
        results: list[ExpansionResult] = []
        for strategy in ordered:
            results.append(self._run_one(ctx, view, seeds, strategy))
        return results

    @staticmethod
    def _run_one(ctx: QueryContext, view: Any, seeds: list, strategy: Any) -> ExpansionResult:
        if ctx.budget is not None and ctx.budget.expired():
            return ExpansionResult(
                getattr(strategy, "name", type(strategy).__name__),
                status="not_run",
                truncated_reason="timeout",
            )
        try:
            return strategy.expand(ctx, view, seeds)
        except Exception as exc:  # noqa: BLE001 - one strategy failure must not hide others
            return ExpansionResult(
                getattr(strategy, "name", type(strategy).__name__),
                status="failed",
                truncated_reason=f"error:{type(exc).__name__}",
            )

    def _run_parallel(
        self, ctx: QueryContext, view: Any, seeds: list, strategies: list[Any]
    ) -> list[ExpansionResult]:
        if not strategies:
            return []
        shares = (
            ctx.budget.split(len(strategies)) if isinstance(ctx.budget, ExecutionBudget) else []
        )
        if len(strategies) == 1:
            child_ctx = replace(ctx, budget=shares[0]) if shares else ctx
            return [self._run_one(child_ctx, view, seeds, strategies[0])]
        with ThreadPoolExecutor(
            max_workers=len(strategies), thread_name_prefix="unified-index"
        ) as pool:
            futures = []
            for index, strategy in enumerate(strategies):
                child_ctx = replace(ctx, budget=shares[index]) if shares else ctx
                futures.append(pool.submit(self._run_one, child_ctx, view, seeds, strategy))
            return [future.result() for future in futures]

    # -- merge ---------------------------------------------------------------
    def _merge(self, results: list[ExpansionResult]) -> list[Candidate]:
        by_strategy: dict[str, dict[NodeRef, Candidate]] = {}
        for result in results:
            for candidate in result.candidates:
                strategy = candidate.strategy or result.strategy
                if strategy in {"rollup", "down"} and not self._config.expand_enabled(strategy):
                    continue
                if strategy == "time_bonus" and not self._config.expand_enabled("time_bonus"):
                    continue
                bucket = by_strategy.setdefault(strategy, {})
                current = bucket.get(candidate.memory)
                if current is None or candidate.score > current.score:
                    bucket[candidate.memory] = candidate
        normalized_by_strategy: list[
            tuple[str, dict[NodeRef, Candidate], dict[NodeRef, float]]
        ] = []
        for strategy in sorted(by_strategy):
            bucket = by_strategy[strategy]
            normalized = normalize_scores(
                {ref: candidate.score for ref, candidate in bucket.items()}
            )
            normalized_by_strategy.append((strategy, bucket, normalized))
        merged: dict[NodeRef, Candidate] = {}
        for strategy, bucket, normalized in normalized_by_strategy:
            for ref, candidate in bucket.items():
                contributions = dict(candidate.contributions)
                contributions[strategy] = candidate.score
                current = merged.get(ref)
                if current is None:
                    merged[ref] = Candidate(
                        memory=ref,
                        evidence=candidate.evidence,
                        contributions=contributions,
                        path=candidate.path,
                        snapshot_version=candidate.snapshot_version,
                        score=normalized[ref],
                        strategy=strategy,
                        sources=candidate.sources,
                        truncated=candidate.truncated,
                    )
                    continue
                contributions = {**current.contributions, **contributions}
                best = current if current.score >= normalized[ref] else candidate
                merged[ref] = Candidate(
                    memory=ref,
                    evidence=tuple(dict.fromkeys((*current.evidence, *candidate.evidence))),
                    contributions=contributions,
                    path=best.path,
                    snapshot_version=current.snapshot_version,
                    score=max(current.score, normalized[ref]),
                    strategy=current.strategy,
                    sources=tuple(dict.fromkeys((*current.sources, *candidate.sources))),
                    truncated=current.truncated or candidate.truncated,
                )
        return list(merged.values())


def _count_channels(seeds: list) -> dict[str, int]:
    counts: dict[str, int] = {}
    for seed in seeds:
        counts[seed.channel] = counts.get(seed.channel, 0) + 1
    return counts


def _empty_strategy_status(config: UnifiedIndexConfig) -> dict[str, str]:
    return {
        "source": "not_run" if config.expand_enabled("source") else "not_applicable",
        "rules": "not_run" if config.expand_enabled("rules") else "not_applicable",
        "time_bonus": (
            "not_run"
            if config.expand_enabled("time_bonus") and config.expand_enabled("rules")
            else "not_applicable"
        ),
        "bfs": "not_run" if config.expand_enabled("bfs") else "not_applicable",
        "ppr": "not_run" if config.expand_enabled("ppr") else "not_applicable",
        "rollup": "not_run" if config.expand_enabled("rollup") else "not_applicable",
        "down": "not_run" if config.expand_enabled("down") else "not_applicable",
        "role_view": "not_run" if config.expand_enabled("role_view") else "not_applicable",
        "related_children": (
            "not_run" if config.expand_enabled("related_children") else "not_applicable"
        ),
        "session_dense": (
            "not_run" if config.expand_enabled("session_dense") else "not_applicable"
        ),
        "session_hierarchy": (
            "not_run" if config.expand_enabled("session_hierarchy") else "not_applicable"
        ),
        "session_graph": (
            "not_run" if config.expand_enabled("session_graph") else "not_applicable"
        ),
    }


def _strategy_status(config: UnifiedIndexConfig, results: list[ExpansionResult]) -> dict[str, Any]:
    statuses: dict[str, Any] = {}
    by_name = {result.strategy: result for result in results}
    for name in (
        "source",
        "rules",
        "bfs",
        "ppr",
        "role_view",
        "related_children",
        "session_dense",
        "session_hierarchy",
        "session_graph",
    ):
        result = by_name.get(name)
        statuses[name] = {
            "status": result.status
            if result
            else ("not_applicable" if not config.expand_enabled(name) else "not_run"),
            "counts": result.counts if result else {},
            "truncated": result.truncated_reason if result else "",
        }
    tree = next((result for result in results if result.strategy == "tree"), None)
    for name in ("rollup", "down"):
        if not config.expand_enabled(name):
            statuses[name] = {"status": "not_applicable", "counts": {}, "truncated": ""}
        else:
            statuses[name] = {
                "status": tree.status if tree else "not_run",
                "counts": {
                    "candidates": sum(
                        1
                        for candidate in (tree.candidates if tree else ())
                        if candidate.strategy == name
                    )
                },
                "truncated": tree.truncated_reason if tree else "",
            }
    statuses["time_bonus"] = {
        "status": (
            "not_applicable"
            if not (config.expand_enabled("rules") and config.expand_enabled("time_bonus"))
            else ("ran" if "rules" in by_name else "not_run")
        ),
        "counts": {},
        "truncated": "",
    }
    return statuses


__all__ = ["UnifiedFlowOutcome", "UnifiedRetrievalFlow"]
