# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""multi-channel 固定三路召回、请求局部物化与双段选择。

Fixed three-route recall, request-local materialization, and dual-stage
selection for multi-channel retrieval.
"""

from __future__ import annotations

import math
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from time import perf_counter
from typing import Any

from jiuwen_memory.common.errors import (
    StorageRetrievalError,
    UnsupportedCapabilityError,
    ValidationError,
    safe_error_message,
)
from jiuwen_memory.common.log import get_logger, redact_for_log
from jiuwen_memory.common.multi_channel_selection import (
    MULTI_CHANNEL_BM25_SOURCE,
    MULTI_CHANNEL_DENSE_SOURCE,
    MULTI_CHANNEL_QMD_SOURCE,
    MULTI_CHANNEL_ROUTE_LIMIT_EXTENSION,
    MULTI_CHANNEL_SCHEME,
    MultiChannelBudget,
    MultiChannelInitialRanking,
    MultiChannelPolicy,
    MultiChannelPreparedScores,
    MultiChannelSelectionContext,
    dual_stage_select,
    prepare_selection,
    rank_initial,
    use_multi_channel_selection,
)
from jiuwen_memory.common.plaintext import PlaintextDataError
from jiuwen_memory.common.type_def import (
    ChannelError,
    MemoryUnit,
    ParsedQuery,
    RecallBatch,
    RecallChannel,
    ScoredMemoryUnit,
    and_merge,
    in_event_window,
    is_retrieval_candidate,
    matches_retrieval_filters,
    passes_lifecycle,
)
from jiuwen_memory.retrieval.retriever import RetrieverProducer
from jiuwen_memory.retrieval.staged_retriever import RetrieveState
from jiuwen_memory.storage.multi_channel_request_text import (
    BM25RequestIndex,
    ProjectionDocuments,
    RequestTextAnalysis,
    RequestUnitIndex,
    VisibleFinalLeaves,
    materialize_parents,
    parent_features,
)
from jiuwen_memory.storage.types import ScoredID

from .pipeline_retriever import PipelineRetriever, build_pipeline_retriever
from .predicate_builder import build_system_filters

logger = get_logger(__name__)


@dataclass
class MultiChannelRequestState:
    """单次请求的全部算法中间态；绝不写入共享 retriever。

    All algorithm intermediates for one request, never on the shared retriever.
    """

    policy: MultiChannelPolicy
    budget: MultiChannelBudget
    discovery_limit: int
    initial: MultiChannelInitialRanking | None = None
    visible_units: dict[str, MemoryUnit] = field(default_factory=dict)
    analysis_cache: dict[str, Any] = field(default_factory=dict)
    prepared: MultiChannelPreparedScores | None = None
    diagnostics: dict[str, int] = field(default_factory=dict)


@dataclass
class _RouteOutcome:
    """一条外部 source 的原始召回结果或失败。 / Raw result or failure for one external source."""

    channel: RecallChannel
    recalled: Any = None
    error: Exception | None = None


def _merge_same_channel(
    batches: list[RecallBatch[ScoredMemoryUnit]], channel: RecallChannel,
) -> list[ScoredMemoryUnit]:
    """同通道 l0/l1/l2 取 MaxP，并合并同叶的全部 route roots。
    Apply MaxP across same-channel layers and merge route roots for each leaf."""
    best: dict[str, ScoredMemoryUnit] = {}
    roots: dict[str, list[str]] = defaultdict(list)
    for batch in batches:
        if batch.channel is not channel:
            continue
        for candidate in batch.candidates:
            current = best.get(candidate.unit_id)
            if current is None or candidate.score > current.score:
                best[candidate.unit_id] = candidate
            merged = roots[candidate.unit_id]
            for root_id in candidate.route_roots:
                if root_id not in merged:
                    merged.append(root_id)
    return [
        replace(candidate, route_roots=tuple(roots[candidate.unit_id]))
        for candidate in sorted(best.values(), key=lambda item: (-item.score, item.unit_id))
    ]


def _passes_keyword_root_recheck(
    unit: MemoryUnit, parsed: ParsedQuery, *, allow_parents: bool,
) -> bool:
    """KEYWORD root 只在指定局部放宽普通 TIME parent 隔离。
    Relax ordinary TIME-parent exclusion only for designated KEYWORD roots."""
    if not allow_parents:
        return is_retrieval_candidate(unit, parsed, filters=parsed.recheck_filters)
    return (
        passes_lifecycle(unit, parsed.as_of, parsed.include_archived)
        and in_event_window(unit, parsed.time_from, parsed.time_to)
        and matches_retrieval_filters(unit, parsed.recheck_filters)
    )


class MultiChannelSchemeRetriever(PipelineRetriever):
    """原生三路召回之上的请求局部 multi-channel 算法。

    Request-local multi-channel algorithm over three native recall routes.
    """

    def __init__(
        self, *args: Any, multi_channel_policy: MultiChannelPolicy,
        discovery_limit: int | None = None, **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        if (isinstance(multi_channel_policy.result_limit, bool)
                or not isinstance(multi_channel_policy.result_limit, int)
                or multi_channel_policy.result_limit <= 0):
            raise ValidationError("multi-channel result_limit must be a positive integer")
        if discovery_limit is None:
            discovery_limit = multi_channel_policy.result_limit
        if (isinstance(discovery_limit, bool) or not isinstance(discovery_limit, int)
                or discovery_limit < multi_channel_policy.result_limit):
            raise ValidationError(
                "multi-channel discovery_limit must be an integer >= base result_limit"
            )
        self._multi_channel_policy = multi_channel_policy
        self._discovery_limit = discovery_limit

    def _policy_for_request(self, top_k: int) -> MultiChannelPolicy:
        return self._multi_channel_policy.for_request_top_k(top_k)

    def _request_state(self, state: RetrieveState) -> MultiChannelRequestState:
        if not isinstance(state.multi_channel_state, MultiChannelRequestState):
            raise RuntimeError("multi-channel request state must be initialized first")
        return state.multi_channel_state

    def validate(self, state: RetrieveState) -> None:
        super().validate(state)
        query = state.query
        if query.expand_depth or query.rollup:
            raise UnsupportedCapabilityError(
                "hierarchy_composition",
                f"expand_depth={query.expand_depth}, rollup={query.rollup}",
                type(self).__name__,
                "multi-channel materializes only recalled parents and rejects rollup/expand",
            )
        shards = self._domain.requested_shards(query.extensions)
        if shards is not None:
            raise UnsupportedCapabilityError(
                "sharded_multi_channel_reads",
                ",".join(sorted(shards)),
                type(self).__name__,
                "multi-channel parent/descendant point reads require unsharded DomainStore.get",
            )

    def select_channels(self, state: RetrieveState) -> None:
        if state.query.channels == []:
            raise ValidationError("channels must be omitted or contain at least one channel")
        state.channels = [RecallChannel.KEYWORD, RecallChannel.VECTOR, RecallChannel.QMD]

    def plan_budget(self, state: RetrieveState) -> None:
        policy = self._policy_for_request(state.query.top_k)
        budget = policy.budget_for(state.query.top_k)
        state.recall_k = max(self._discovery_limit, policy.route_limit)
        state.budget_n = policy.precut_limit
        state.multi_channel_state = MultiChannelRequestState(
            policy=policy, budget=budget, discovery_limit=state.recall_k,
        )

    def _keyword_query(self, state: RetrieveState) -> ParsedQuery:
        parsed = state.parsed
        if parsed is None or state.hierarchy is None:
            raise RuntimeError("parse and validate must complete first")
        allow_parents = (
            parsed.hierarchy_policy_enabled is not False and not state.hierarchy.enabled
        )
        if not allow_parents:
            return parsed
        system_filters = build_system_filters(
            parsed.as_of, parsed.time_from, parsed.time_to, parsed.include_archived,
        )
        return replace(
            parsed, scalar_filters=and_merge(state.user_filters, system_filters),
        )

    def _recall_route(
        self, scope: Any, query: ParsedQuery, channel: RecallChannel, recall_limit: int,
    ) -> Any:
        return self._domain.recall(
            scope, query, channels=[channel], recall_limit=recall_limit,
        )

    @staticmethod
    def _exception_errors(channel: RecallChannel, exc: Exception) -> list[ChannelError]:
        if isinstance(exc, StorageRetrievalError):
            nested = [error for error in exc.errors if isinstance(error, ChannelError)]
            if nested:
                return nested
        return [ChannelError(
            channel, channel.value, type(exc).__name__, safe_error_message(exc),
        )]

    def recall_and_fuse(self, state: RetrieveState) -> None:
        parsed = state.parsed
        if parsed is None:
            raise RuntimeError("parse must complete first")
        request_state = self._request_state(state)
        policy = request_state.policy
        discovery_limit = request_state.discovery_limit
        parallel_recall = self._start_property_recall(state)
        state.property_recall = parallel_recall
        started = perf_counter()

        qmd_query = replace(parsed, extensions={
            **parsed.extensions, MULTI_CHANNEL_ROUTE_LIMIT_EXTENSION: policy.route_limit,
        })
        routes = (
            (RecallChannel.KEYWORD, self._keyword_query(state)),
            (RecallChannel.VECTOR, parsed),
            (RecallChannel.QMD, qmd_query),
        )
        outcomes: dict[RecallChannel, _RouteOutcome] = {}
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="multi-channel-recall") as pool:
            futures = {
                pool.submit(
                    copy_context().run, self._recall_route,
                    state.scope, query, channel, discovery_limit,
                ): channel
                for channel, query in routes
            }
            for future in as_completed(futures):
                channel = futures[future]
                try:
                    recalled = future.result()
                except PlaintextDataError:
                    raise
                except Exception as exc:
                    outcomes[channel] = _RouteOutcome(channel, error=exc)
                else:
                    outcomes[channel] = _RouteOutcome(channel, recalled=recalled)

        errors: list[ChannelError] = []
        for outcome in outcomes.values():
            if outcome.error is not None:
                errors.extend(self._exception_errors(outcome.channel, outcome.error))
            elif outcome.recalled is not None:
                errors.extend(outcome.recalled.errors)
        failed_channels = {
            channel for channel, outcome in outcomes.items() if outcome.error is not None
        }
        if len(failed_channels) == len(routes):
            raise StorageRetrievalError(errors)

        qmd_outcome = outcomes[RecallChannel.QMD]
        qmd_batch_seen = qmd_outcome.recalled is not None and any(
            batch.channel is RecallChannel.QMD for batch in qmd_outcome.recalled.batches
        )
        if (not qmd_batch_seen and qmd_outcome.error is None
                and parsed.hierarchy_policy_enabled is not False):
            raise ValidationError(
                "multi-channel requires a registered QMD batch; configure "
                "multi_channel_qmd and multi_channel_qmd_enabled=true"
            )

        raw_batches = {
            channel: [
                batch for batch in outcome.recalled.batches
                if batch.channel is channel
            ] if outcome.recalled is not None else []
            for channel, outcome in outcomes.items()
        }
        raw_unit_ids: list[str] = []
        for batches in raw_batches.values():
            for batch in batches:
                for candidate in batch.candidates:
                    raw_unit_ids.append(candidate.unit_id)
        unit_ids = list(dict.fromkeys(raw_unit_ids))
        units = {
            unit.id: unit for unit in self._domain.get(state.scope, unit_ids)
        } if unit_ids else {}

        materialized: dict[RecallChannel, list[RecallBatch[ScoredMemoryUnit]]] = {}
        allow_keyword_parents = (
            parsed.hierarchy_policy_enabled is not False
            and state.hierarchy is not None and not state.hierarchy.enabled
        )
        for channel, batches in raw_batches.items():
            route_batches: list[RecallBatch[ScoredMemoryUnit]] = []
            for batch in batches:
                candidates: list[ScoredMemoryUnit] = []
                for candidate in batch.candidates:
                    unit = units.get(candidate.unit_id)
                    if unit is None:
                        errors.append(ChannelError(
                            channel, batch.source, "MissingMemoryUnit",
                            f"MemoryUnit not found: {candidate.unit_id}",
                        ))
                        continue
                    scored = ScoredMemoryUnit(
                        unit, candidate.score, candidate.channel, candidate.evidence,
                        candidate.route_roots,
                    )
                    if channel is RecallChannel.KEYWORD:
                        accepted = _passes_keyword_root_recheck(
                            unit, parsed, allow_parents=allow_keyword_parents,
                        )
                    else:
                        accepted = is_retrieval_candidate(
                            unit, parsed, filters=parsed.recheck_filters,
                        )
                    if accepted:
                        candidates.append(scored)
                route_batches.append(RecallBatch(channel, batch.source, candidates))
            materialized[channel] = route_batches

        keyword = _merge_same_channel(
            materialized[RecallChannel.KEYWORD], RecallChannel.KEYWORD,
        )
        dense_native = _merge_same_channel(
            materialized[RecallChannel.VECTOR], RecallChannel.VECTOR,
        )
        qmd_native = _merge_same_channel(
            materialized[RecallChannel.QMD], RecallChannel.QMD,
        )
        if parsed.hierarchy_policy_enabled is False:
            keyword = [item for item in keyword if not item.unit.hierarchy.child_ids]

        index = RequestUnitIndex(lambda ids: self._domain.get(state.scope, ids))
        index.adopt(
            candidate.unit for candidate in (*keyword, *dense_native, *qmd_native)
        )
        documents = ProjectionDocuments(index)
        visible = VisibleFinalLeaves(index, parsed)
        query_text = parsed.rewritten or parsed.raw
        analysis_cache: dict[str, Any] = {}
        parent_hits = [ScoredID(item.unit_id, item.score) for item in keyword]
        descendants_cache: dict[str, list[tuple[str, int]]] = {}

        warmup = materialize_parents(
            documents, visible, {}, parent_hits, limit=policy.route_limit,
            descendants_cache=descendants_cache,
        ) if parent_hits else None
        leaf_texts = {
            unit_id: documents[unit_id].enriched_text
            for unit_id in tuple(index.units)
            if unit_id in visible
        }
        leaf_index = BM25RequestIndex(leaf_texts, analysis_cache=analysis_cache)
        leaf_scores = leaf_index.scores_for(query_text, list(leaf_texts)) if leaf_texts else {}
        route = materialize_parents(
            documents, visible, leaf_scores, parent_hits, limit=policy.route_limit,
            descendants_cache=descendants_cache,
        ) if parent_hits else None
        keyword_leaves = [
            ScoredMemoryUnit(
                unit=visible[hit.unit_id], score=hit.score, channel=RecallChannel.KEYWORD,
                route_roots=hit.roots,
            ) for hit in (route.hits if route is not None else [])
        ]

        dense_leaves: list[ScoredMemoryUnit] = []
        for item in dense_native[:policy.route_limit]:
            if item.unit.hierarchy.child_ids or item.unit_id not in visible:
                continue
            dense_leaves.append(replace(item, unit=visible[item.unit_id], route_roots=()))
        qmd_leaves: list[ScoredMemoryUnit] = []
        for item in qmd_native[:policy.route_limit]:
            if item.unit.hierarchy.child_ids or item.unit_id not in visible:
                continue
            qmd_leaves.append(replace(
                item, unit=visible[item.unit_id],
                route_roots=item.route_roots or (item.unit_id,),
            ))

        batches = [
            RecallBatch(RecallChannel.KEYWORD, MULTI_CHANNEL_BM25_SOURCE, keyword_leaves),
            RecallBatch(RecallChannel.QMD, MULTI_CHANNEL_QMD_SOURCE, qmd_leaves),
            RecallBatch(RecallChannel.VECTOR, MULTI_CHANNEL_DENSE_SOURCE, dense_leaves),
        ]
        unit_ids = list(dict.fromkeys(
            hit.unit_id for batch in batches for hit in batch.candidates
        ))
        union_units = {uid: visible[uid] for uid in unit_ids}
        union_analysis = RequestTextAnalysis(union_units, analysis_cache=analysis_cache)
        traditional = union_analysis.traditional(query_text, unit_ids)
        roots_by_leaf: dict[str, tuple[str, ...]] = {uid: () for uid in unit_ids}
        mutable_roots: dict[str, list[str]] = {uid: [] for uid in unit_ids}
        for batch in batches:
            for hit in batch.candidates:
                merged = mutable_roots[hit.unit_id]
                for root_id in hit.route_roots:
                    if root_id not in merged:
                        merged.append(root_id)
        roots_by_leaf = {uid: tuple(values) for uid, values in mutable_roots.items()}
        parent_rows = parent_features(
            query_text, roots_by_leaf, index, analysis_cache=analysis_cache,
        )
        initial = rank_initial(
            batches, traditional, parent_rows, policy, dense_scores={},
        )
        request_state.initial = initial
        request_state.visible_units = {
            uid: unit for uid in tuple(index.units) if uid in visible
        }
        request_state.analysis_cache = analysis_cache
        keyword_missing_roots = 0
        keyword_missing_children = 0
        for materialized_route in (warmup, route):
            if materialized_route is None:
                continue
            keyword_missing_roots += materialized_route.diagnostics.get(
                "missing_root_count", 0,
            )
            keyword_missing_children += materialized_route.diagnostics.get(
                "missing_child_count", 0,
            )
        request_state.diagnostics = {
            **initial.diagnostics,
            "native_keyword_roots": len(keyword),
            "native_vector_roots": len(dense_native),
            "native_qmd_leaves": len(qmd_native),
            "discovery_limit": discovery_limit,
            "request_read_units": len(index.units),
            "qmd_batch_seen": int(qmd_batch_seen),
            "keyword_warmup_leaves": len(warmup.hits) if warmup is not None else 0,
            "keyword_missing_root_count": keyword_missing_roots,
            "keyword_missing_child_count": keyword_missing_children,
        }
        state.candidates = list(initial.candidates)
        state.errors = errors
        state.run.fused_count = len(initial.candidates)

        cost_ms = (perf_counter() - started) * 1000.0
        for batch in batches:
            state.run.record(
                "recall", cost_ms, len(batch.candidates), batch.channel,
                {"source": batch.source, "pipeline": MULTI_CHANNEL_SCHEME},
            )
        for error in errors:
            logger.warning(
                "multi-channel recall degraded: trace_id=%s channel=%s source=%s "
                "error_type=%s error=%s",
                state.run.trace_id, error.channel.value, error.source,
                error.error_type, redact_for_log(error.message),
            )
        state.run.record("fuse", 0.0, len(initial.candidates), detail={
            "algorithm": "independent_source_rrf", "grouped": "false",
        })

    def rerank(self, state: RetrieveState) -> None:
        parsed = state.parsed
        request_state = self._request_state(state)
        initial = request_state.initial
        if parsed is None or initial is None:
            raise RuntimeError("multi-channel recall must complete before rearrangement")
        started = perf_counter()
        candidate_ids = [candidate.unit_id for candidate in state.candidates]
        if candidate_ids:
            analysis = RequestTextAnalysis(
                request_state.visible_units, analysis_cache=request_state.analysis_cache,
            )
            features = analysis.compute_precut_features(
                parsed.rewritten or parsed.raw, candidate_ids,
            )
            prepared = prepare_selection(
                initial, state.candidates, features, request_state.policy,
                allow_missing_dense=True,
            )
            request_state.diagnostics.update(features.diagnostics)
        else:
            from jiuwen_memory.common.multi_channel_selection import MultiChannelPrecutFeatures

            features = MultiChannelPrecutFeatures({}, {}, {}, {}, {}, {})
            prepared = prepare_selection(
                initial, state.candidates, features, request_state.policy,
                allow_missing_dense=True,
            )
        request_state.prepared = prepared
        context = MultiChannelSelectionContext(
            prepared=prepared, initial=initial, budget=request_state.budget,
        )
        if self._reranker is not None and state.candidates:
            with use_multi_channel_selection(context):
                scores = self._reranker.rerank(
                    parsed.rewritten or parsed.raw,
                    [candidate.unit for candidate in state.candidates],
                )
            if len(scores) != len(state.candidates):
                raise ValidationError("multi-channel rearrangement score count mismatch")
            for candidate, score in zip(state.candidates, scores, strict=True):
                if not math.isfinite(score):
                    raise ValidationError(
                        f"multi-channel rearrangement score for {candidate.unit_id} is not finite"
                    )
        state.calibrated = False
        state.run.record(
            "rerank", (perf_counter() - started) * 1000.0, len(state.candidates),
            detail={"algorithm": "multi_channel_rearrangement", "reordered": "false"},
        )

    def threshold(self, state: RetrieveState) -> None:
        state.run.record("threshold", 0.0, len(state.candidates), detail={
            "skipped": "multi_channel_dual_stage",
        })

    def secondary_rank(self, state: RetrieveState) -> None:
        state.run.record("secondary_rank", 0.0, len(state.candidates), detail={
            "skipped": "multi_channel_dual_stage",
        })

    def select(self, state: RetrieveState) -> None:
        request_state = self._request_state(state)
        initial = request_state.initial
        prepared = request_state.prepared
        if initial is None or prepared is None:
            raise RuntimeError("multi-channel rearrangement must complete before selection")
        context = MultiChannelSelectionContext(
            prepared=prepared, initial=initial, budget=request_state.budget,
        )
        started = perf_counter()
        with use_multi_channel_selection(context):
            if self._selector is None:
                selected = dual_stage_select(prepared, initial, request_state.budget)
            else:
                selected = self._selector.select(state.candidates, state.query)
        if len(selected) > request_state.budget.target:
            raise ValidationError("multi-channel selector exceeded its result target")
        if len({candidate.unit_id for candidate in selected}) != len(selected):
            raise ValidationError("multi-channel selector returned duplicate IDs")
        state.candidates = selected
        state.run.step("select", started, n=len(selected), detail={
            "head": str(request_state.budget.head_size),
            "tail": str(request_state.budget.tail_size),
            "target": str(request_state.budget.target),
        })


@RetrieverProducer.register(MULTI_CHANNEL_SCHEME)
def _build(config: Any) -> MultiChannelSchemeRetriever:
    """构造固定名称的 multi-channel profile。 / Build the fixed-named multi-channel profile."""
    result_limit = config.get("result_limit", 24)
    if isinstance(result_limit, bool) or not isinstance(result_limit, int) or result_limit <= 0:
        raise ValidationError("multi-channel result_limit must be a positive integer")
    discovery_limit = config.get("discovery_limit")
    if discovery_limit is not None:
        if (isinstance(discovery_limit, bool) or not isinstance(discovery_limit, int)
                or discovery_limit < result_limit):
            raise ValidationError(
                "multi-channel discovery_limit must be an integer >= result_limit or null"
            )
    scale = config.get("scale_to_request_top_k", False)
    if not isinstance(scale, bool):
        raise ValidationError("multi-channel scale_to_request_top_k must be a boolean")
    policy = MultiChannelPolicy(result_limit=result_limit, scale_to_request_top_k=scale)
    from jiuwen_memory.common.reranker.base import RerankerProducer
    from jiuwen_memory.retrieval.selector import SelectorProducer

    reranker = RerankerProducer.build(
        "multi_channel_rearrangement", {}, config.ctx,
    )
    selector = SelectorProducer.build(
        "multi_channel_dual_stage", {}, config.ctx,
    )
    return build_pipeline_retriever(
        config,
        retriever_type=MultiChannelSchemeRetriever,
        reranker_override=reranker,
        selector_override=selector,
        extra_init={
            "multi_channel_policy": policy,
            "discovery_limit": discovery_limit,
        },
    )
