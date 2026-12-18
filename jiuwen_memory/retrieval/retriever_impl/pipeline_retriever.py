# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""最小实现：:class:`~retrieval.retriever.Retriever`——检索链路编排者。

单次 :meth:`retrieve` 驱动完整链路：
查询理解 → 前置谓词构造 → 多路召回与真源复核 → 融合 → 截断候选预算 →
（可选）重排 → （可选）去重/冲突消解 → 阈值过滤 → （可选）次级排序 →
截断 top_k → （可选）内容打包 → 渐进式披露 → 返回结果与轨迹。
scope 作显式首参贯穿下推；召回/取数/排序全部委托统一 Storage 的三条首选路径，
本类不含召回/打分逻辑，也不持有召回路（CompositeStorage 的兼容 Recaller 由
storage 层工厂按配置装配）。
"""

from __future__ import annotations

import json
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import nullcontext
from dataclasses import asdict, replace
from time import perf_counter
from typing import Any

from jiuwen_memory.common._support import as_bool
from jiuwen_memory.common.errors import (
    BackendError,
    UnsupportedCapabilityError,
    ValidationError,
    safe_error_message,
)
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.log import get_logger, redact_for_log
from jiuwen_memory.common.reranker.base import Reranker, RerankerProducer
from jiuwen_memory.common.trace import (
    TraceLevel,
    capture_trace,
    trace_event,
    traced,
)
from jiuwen_memory.common.type_def import (
    ChannelError,
    MemoryUnit,
    ParsedQuery,
    RecallBatch,
    RecallResult,
    RetrievalPipeline,
    Scope,
    ScoredCandidate,
    ScoredMemoryUnit,
    ScoredUnit,
    Segment,
    and_merge,
    is_retrieval_candidate,
)
from jiuwen_memory.common.type_def.hierarchy_query import (
    HierarchyQuery,
    validate_expand_depth,
    validate_rollup,
)
from jiuwen_memory.config.document_flag import WRITE_DOCUMENT_KEY, should_write_document
from jiuwen_memory.retrieval.base import RetrievalOperatorType
from jiuwen_memory.retrieval.content_packer import ContentPacker, ContentPackerProducer
from jiuwen_memory.retrieval.discloser import Discloser, DiscloserProducer
from jiuwen_memory.retrieval.expander import Expander, ExpanderProducer
from jiuwen_memory.retrieval.expansion import (
    ExpansionSource,
    complete_expansion,
    prepare_expansion,
    uses_recalled_children,
)
from jiuwen_memory.retrieval.fuser import Fuser, FuserProducer
from jiuwen_memory.retrieval.fuser_impl.secondary_scorer import (
    SecondaryScorer,
    SecondaryScorerProducer,
)
from jiuwen_memory.retrieval.query_parser import QueryParser, QueryParserProducer
from jiuwen_memory.retrieval.retriever import RetrieverProducer
from jiuwen_memory.retrieval.schema_temporal.pipeline import (
    OrdinaryRetrieval,
    SchemaTemporalPipelineExtension,
    build_schema_temporal_extension,
)
from jiuwen_memory.retrieval.selector import Selector, SelectorProducer
from jiuwen_memory.retrieval.staged_retriever import RetrieveState, StagedRetriever
from jiuwen_memory.retrieval.trace_projection import trajectory_steps
from jiuwen_memory.retrieval.types import (
    DisclosureLevel,
    RecallChannel,
    RetrievalQuery,
    RetrievalResult,
)
from jiuwen_memory.retrieval.unified_index.assembly import maybe_build_unified_flow
from jiuwen_memory.retrieval.unified_index.evidence import EvidencePacker
from jiuwen_memory.storage.domain_store import DomainStore
from jiuwen_memory.storage.store_manager import StoreManagerProducer, resolve_name

from .hierarchy_rollup import RollupRequest, rollup_candidates
from .predicate_builder import (
    build_hierarchy_filters,
    build_rollup_role_filters,
    build_system_filters,
)
from .unit_reader import UnitReader

logger = get_logger(__name__)

# 精排输入限长出厂默认（retriever params 可经 rerank_max_query_chars /
# rerank_max_doc_chars 覆盖；上调须自行承担精排超时风险）：交叉编码器负载 =
# query 长度 × 候选数，超长 query（如 10KB）会把远程 rerank 服务顶到
# reranker_timeout（默认 120s）才返回。召回向量化仍用全量 query，这里只
# 截断送精排的文本；相关性以头部为主，故头部截断。
_MAX_RERANK_QUERY_CHARS = 2000
_MAX_RERANK_DOC_CHARS = 4000

# Schema temporal Property 直达召回并行的共享线程池默认：每请求最多 1 个 worker
# （与普通召回并发，不引入额外并行度），超时降级避免后端卡死拖垮整条检索链。
_SCHEMA_TEMPORAL_EXECUTOR_MAX_WORKERS = 1
_SCHEMA_TEMPORAL_RECALL_TIMEOUT = 30.0


def _truncate_rerank_inputs(
    query: str, units: list[MemoryUnit], query_limit: int, doc_limit: int
) -> tuple[str, list[MemoryUnit]]:
    """精排输入限长：query/content 超长会把远程 rerank 顶满 reranker_timeout。

    content 截断只落在送精排的**临时副本**上（单段截断内容），不改写真源。
    """
    truncated = [
        unit
        if len(unit.content) <= doc_limit
        else replace(unit, segments=[Segment(content=unit.content[:doc_limit])])
        for unit in units
    ]
    return query[:query_limit], truncated


def _cancel_future(future: Future) -> None:
    """Best-effort cancel of a timed-out pre-recall future.

    ``cancel`` only succeeds if the task has not started; a running task
    cannot be interrupted in Python. We still call it so a queued-but-unstarted
    task is dropped instead of running after the caller has already degraded.
    """

    if not future.done():
        future.cancel()


class PipelineRetriever(StagedRetriever):
    """编排 parse → 谓词 → recall/真源复核 → fuse → rerank → disclose。"""

    def __init__(
        self,
        parser: QueryParser,
        fuser: Fuser,
        discloser: Discloser,
        unit_reader: UnitReader | None,
        reranker: Reranker | None = None,
        over_fetch_factor: int = 4,
        over_fetch_floor: int = 60,
        recall_max: int = 100,
        rerank_max: int = 60,
        min_score: float = 0.0,
        # 相对阈值默认关闭，与 defaults.py 的 retriever params 保持一致。
        min_score_ratio: float = 0.0,
        min_score_ratio_uncalibrated: float = 0.0,
        min_results: int = 0,
        *,
        domain_store: DomainStore,
        schema_temporal_extension: SchemaTemporalPipelineExtension | None = None,
        doc_mode: bool = False,
        # 精排输入限长：与 reranker_timeout 同走 retriever params 通道。
        rerank_max_query_chars: int = _MAX_RERANK_QUERY_CHARS,
        rerank_max_doc_chars: int = _MAX_RERANK_DOC_CHARS,
        schema_temporal_executor_max_workers: int = _SCHEMA_TEMPORAL_EXECUTOR_MAX_WORKERS,
        schema_temporal_recall_timeout: float = _SCHEMA_TEMPORAL_RECALL_TIMEOUT,
        # 选取算子（F10 经验记忆）：相关性过滤后、top_k 前的名额分配；不配置时链路不变。
        selector: Selector | None = None,
        # 次级排序（retrieval F11）：总开关默认关；开启时须注入 SecondaryScorer。
        secondary_rank_enabled: bool = False,
        secondary_scorer: SecondaryScorer | None = None,
        # Top-K 后置内容打包（retrieval F15）：总开关默认关；开启时须注入 ContentPacker。
        content_pack_enabled: bool = False,
        content_packer: ContentPacker | None = None,
        unified_flow: Any | None = None,
    ) -> None:
        self._parser = parser
        self._fuser = fuser
        self._discloser = discloser
        self._reader = unit_reader
        self._domain = domain_store
        self._schema_temporal_extension = schema_temporal_extension
        self._expander: Expander | None = None
        # 选取算子（mem2.0 §2.4）：相关性过滤后、截断 top_k 前的可选阶段。
        # 未配置（对话记忆检索）时链路行为不变。
        self._selector = selector
        # 文档模式标志：ShadowRecaller.channel()=DOCUMENT，但 parser 产出的
        # parsed.channels 默认含 [KEYWORD, GRAPH]（+VECTOR）不含 DOCUMENT。
        # _domain.recall 用 `r.channel() in channels` 过滤 recaller——DOCUMENT 不在
        # enabled 里则 ShadowRecaller 被过滤 → 召回落空（F09 §5.6 S14 根因之二）。
        # retrieve() 据此标志把 DOCUMENT 补进 enabled（不改 ShadowRecaller.channel()，
        # 保持其 DOCUMENT 语义）。
        self._doc_mode = doc_mode
        self._reranker = reranker
        # 召回超采样：每路取 max(top_k*factor, floor)，撒宽网喂融合。
        self._over_fetch_factor = max(1, int(over_fetch_factor))
        self._over_fetch_floor = max(1, int(over_fetch_floor))
        # 召回硬上限：封顶每路 recall_k，防止调用方超大 top_k 经 factor 放大压垮后端
        # （0=不限）。融合池 ≤ recall_max×通道数 → 间接封顶下游点读/复核/重排。
        self._recall_max = max(0, int(recall_max))
        # 两旋钮矛盾时上限赢（保护优先），但要让运维可见，避免 floor 静默失效。
        if 0 < self._recall_max < self._over_fetch_floor:
            logger.warning(
                "recall_max(%d) < over_fetch_floor(%d)：召回硬上限压过下限，"
                "每路生效召回宽度为 recall_max",
                self._recall_max,
                self._over_fetch_floor,
            )
        # 精排预算：recheck+rerank 封顶（控 cross-encoder 成本），但不低于 top_k。
        self._rerank_max = max(1, int(rerank_max))
        self._min_score = float(min_score)
        self._min_score_ratio = float(min_score_ratio)
        self._min_score_ratio_uncalibrated = float(min_score_ratio_uncalibrated)
        self._min_results = max(0, int(min_results))
        # 精排输入限长上限（护栏旋钮，上调须自行承担精排超时风险）。
        self._rerank_max_query_chars = max(1, int(rerank_max_query_chars))
        self._rerank_max_doc_chars = max(1, int(rerank_max_doc_chars))
        # Schema temporal Property 直达召回的共享线程池：构造期创建，避免每请求新建
        # executor 造成线程数失控，也避免惰性初始化的 check-then-set 竞态（并发首请求
        # 可能各建一个 executor，旧池未 shutdown 即被覆盖）。ThreadPoolExecutor 构造
        # 不创建线程（submit 时才建），未启用 schema_temporal 的请求无线程成本；
        # join 设超时，超时按 TEMPORAL 通道错误降级，不阻塞整条链路。
        self._schema_temporal_executor = ThreadPoolExecutor(
            max_workers=max(1, int(schema_temporal_executor_max_workers)),
            thread_name_prefix="schema-temporal-property",
        )
        self._schema_temporal_recall_timeout = max(0.0, float(schema_temporal_recall_timeout))
        if secondary_rank_enabled and secondary_scorer is None:
            raise ValidationError("secondary_rank_enabled=true 但未注入 secondary_scorer")
        self._secondary_rank_enabled = bool(secondary_rank_enabled)
        self._secondary_scorer = secondary_scorer
        if content_pack_enabled and content_packer is None:
            raise ValidationError("content_pack_enabled=true 但未注入 content_packer")
        self._content_pack_enabled = bool(content_pack_enabled)
        self._content_packer = content_packer
        self._unified_flow = unified_flow

    @property
    def content_pack_enabled(self) -> bool:
        """当前 Retriever 默认是否启用 Top-K 后置内容打包。"""
        return self._content_pack_enabled

    @property
    def content_packer(self) -> ContentPacker | None:
        """当前 Retriever 绑定的 ContentPacker 算子实例。"""
        return self._content_packer

    @property
    def storage(self) -> DomainStore:
        """当前 Retriever 使用的数据面 DomainStore 实例。

        Store拆分 F07：需要管理面能力时由装配层经 ``StoreManagerProducer`` 取 manager，
        Retriever 运行期只持数据面。
        """
        return self._domain

    def operator_type(self) -> RetrievalOperatorType:
        return RetrievalOperatorType.RETRIEVER

    def bind_expander(self, expander: Expander) -> None:
        """装配阶段绑定同源的展开算子，不引入第二份存储配置。"""
        self._expander = expander

    def health(self) -> None:
        return None

    def query_parsers(self) -> tuple[QueryParser, ...]:
        return (self._parser,)

    def retrieve(self, scope: Scope, query: RetrievalQuery) -> RetrievalResult:
        # 捕获必须包住完整编排；直接调用和 Access 调用共用相同边界。
        with capture_trace() if query.with_trajectory else nullcontext() as capture:
            result = self._retrieve(scope, query)
            if capture is not None:
                result.trajectory = trajectory_steps(capture)
            return result

    @traced("retrieve", level=TraceLevel.SIMPLE)
    def _retrieve(self, scope: Scope, query: RetrievalQuery) -> RetrievalResult:
        state = RetrieveState.start(scope, query)
        state.run.component = type(self).__name__
        self.validate(state)
        state.log_start()
        trace_event(type(self).__name__, "request", lambda: {
            "query": query.text, "query_context": list(query.query_context or ()),
            "top_k": query.top_k, "pipeline": query.pipeline,
        }, level=TraceLevel.DEBUG)
        if not self.parse(state):
            return state.empty_result()
        self.build_filters(state)
        self.select_channels(state)
        self.plan_budget(state)
        trace_event(type(self).__name__, "recall_query", lambda: {
            "rewritten": state.parsed.rewritten,
            "tokens": state.parsed.tokens, "keywords": state.parsed.keywords,
            "filters": asdict(state.parsed.scalar_filters) if state.parsed.scalar_filters else None,
            "channels": [c.value for c in state.channels] if state.channels else [],
            "recall_limit": state.recall_k, "rank_limit": state.budget_n,
            "vector_dimensions": len(state.parsed.vector),
        }, level=TraceLevel.DEBUG)
        self.recall_and_fuse(state)
        state.cut_to_budget()
        self.rerank(state)
        if query.rollup:
            self.rollup(state)
        self.threshold(state)
        self.secondary_rank(state)
        self.select(state)
        state.cut_to_top_k()
        do_pack = (
            query.content_pack if query.content_pack is not None else self._content_pack_enabled
        )
        if do_pack:
            self.pack_content(state)
        self.disclose(state)
        state.build_result()
        if query.expand_depth:
            self.expand(state)
            if query.defer_expansion:
                if state.result is None:
                    raise RuntimeError("expand must produce a result")
                self._attach_evidence_pack(state, state.result)
                return state.result
        result = self.finalize(state)
        self._attach_evidence_pack(state, result)
        return result

    def validate(self, state: RetrieveState) -> None:
        query = state.query
        hierarchy = HierarchyQuery.from_query(query)
        validate_expand_depth(query.expand_depth, hierarchy.hierarchy_kind)
        validate_rollup(query.rollup, hierarchy.hierarchy_kind)
        if query.expand_depth and not isinstance(query.disclosure, DisclosureLevel):
            raise ValidationError("展开 disclosure 必须是 DisclosureLevel")
        if query.expand_depth and self._expander is None:
            raise UnsupportedCapabilityError(
                "expand_depth", str(query.expand_depth), "PipelineRetriever",
                "当前 Retriever 未装配 Expander",
            )
        # 入参校验：top_k 非法直接拒绝（可预期的调用错误）。
        if query.top_k <= 0:
            raise ValidationError(f"top_k must be positive, got {query.top_k}")
        if query.max_tokens is not None and query.max_tokens <= 0:
            raise ValidationError(f"max_tokens must be positive, got {query.max_tokens}")

        state.hierarchy = hierarchy

    def parse(self, state: RetrieveState) -> bool:
        query = state.query
        hierarchy = state.hierarchy
        if hierarchy is None:
            raise RuntimeError("validate must complete first")
        step = state.run.step
        trace_id, scope_dims = state.run.trace_id, state.run.scope_dims
        # 空 query 短路：无可检索信号，返回空结果而非把空串喂给各后端。
        if not query.text.strip():
            step("parse", perf_counter(), detail={"skipped": "empty_query"})
            logger.debug(
                "Retriever.retrieve empty query: trace_id=%s scope_dims=%s",
                trace_id,
                scope_dims,
            )
            state.run.log_done(0, 0, 0)
            return False

        # [2] 查询理解
        t0 = perf_counter()
        parsed = self._parser.parse(replace(query))
        parsed.hierarchy_kind = hierarchy.hierarchy_kind
        candidate_hierarchy = replace(hierarchy, hierarchy_role=None) if query.rollup else hierarchy
        parsed.hierarchy_role = candidate_hierarchy.hierarchy_role
        parsed.span_start = hierarchy.span_start
        parsed.span_end = hierarchy.span_end
        if not parsed.raw.strip():
            step("parse", t0, detail={"skipped": "empty_after_parse"})
            return False
        # 调用方自定义透传配置随 parsed 下达各召回路（自定义 Recaller 按约定读取）；
        # 在此统一接力，无需各 parser 实现感知。
        parsed.extensions = dict(query.extensions)
        if query.schema_temporal is not None:
            # 提前下沉 typed 字段：并行提交前的 should_select 必须能读到它。
            parsed.extensions["schema_temporal"] = query.schema_temporal
        if query.rollup and query.as_of is not None:
            parsed.as_of = query.as_of
        parse_detail = {"rewrite": parsed.rewrite_status}
        if parsed.rewrite_fallback_reason:
            parse_detail["fallback_reason"] = parsed.rewrite_fallback_reason
        if parsed.rewrite_status == "no_intent":
            parse_detail["skipped"] = "no_retrieval_intent"
        step("parse", t0, n=len(parsed.tokens), detail=parse_detail)

        trace_event(type(self).__name__, "query_rewrite", lambda: {
            "raw": parsed.raw, "rewritten": parsed.rewritten, "intent": parsed.intent,
            "tokens": parsed.tokens, "keywords": parsed.keywords,
            "rewrite_status": parsed.rewrite_status,
        }, level=TraceLevel.DEBUG)
        if parsed.rewrite_status == "no_intent":
            logger.debug(
                "Retriever.retrieve no retrieval intent: trace_id=%s scope_dims=%s",
                trace_id,
                scope_dims,
            )
            return False

        state.parsed = parsed
        return True

    def build_filters(self, state: RetrieveState) -> None:
        query = state.query
        hierarchy = state.hierarchy
        if hierarchy is None:
            raise RuntimeError("validate must complete first")
        parsed = state.parsed
        if parsed is None:
            raise RuntimeError("parse must complete first")
        candidate_hierarchy = replace(hierarchy, hierarchy_role=None) if query.rollup else hierarchy
        # [3a] 前置谓词：系统谓词（lifecycle×as_of / 时间窗）与用户表达式 AND 外包一同下推。
        #      用户表达式作整体 child——绝不摊平，防其 OR 稀释 lifecycle 等安全谓词。
        sys_filters = build_hierarchy_filters(candidate_hierarchy) + build_system_filters(
            parsed.as_of, parsed.time_from, parsed.time_to, query.include_archived
        )
        user_filters = parsed.scalar_filters  # parser 已 normalize 的用户表达式（供 §6 复核）
        if query.rollup:
            parser_filters = [] if user_filters is None else [user_filters]
            user_filters = and_merge(
                query.filters, [*parser_filters, *build_rollup_role_filters(hierarchy)],
            )
        parsed.scalar_filters = and_merge(user_filters, sys_filters)

        parsed.include_archived = query.include_archived
        parsed.recheck_filters = user_filters
        state.user_filters = user_filters

    def select_channels(self, state: RetrieveState) -> None:
        query = state.query
        parsed = state.parsed
        if parsed is None:
            raise RuntimeError("parse must complete first")
        # 通道选择：调用级 query.channels 覆盖 parser 建议；显式空列表不是“全部”。
        if query.channels == []:
            raise ValidationError("channels must be omitted or contain at least one channel")
        enabled = query.channels if query.channels is not None else (parsed.channels or None)
        # 文档模式：ShadowRecaller.channel()=DOCUMENT 不在 parser 默认 channels 内
        # （[KEYWORD, GRAPH]+可选 VECTOR），这里补进去——否则 ShadowRecaller 被
        # `r.channel() in channels` 过滤掉 → 召回落空（F09 §5.6 S14 根因之二）。
        # 调用方若显式传 query.channels 仍尊重其选择（仅补、不替；DOCUMENT 缺失时才加）。
        if self._doc_mode and enabled is not None:
            if RecallChannel.DOCUMENT not in enabled:
                enabled = [*enabled, RecallChannel.DOCUMENT]
                # 文档模式召回能否命中的关键：DOCUMENT 缺失即 ShadowRecaller 被
                # channels 过滤掉 → 召回恒空（F09 §5.6 S14 根因之二）。
                logger.info(
                    "PipelineRetriever: DOCUMENT injected into channels "
                    "(doc_mode=%s)", self._doc_mode,
                )
        state.channels = enabled

    def plan_budget(self, state: RetrieveState) -> None:
        query = state.query
        # 召回超采样（撒宽网）与精排预算（控成本）解耦：
        #   recall_k = max(top_k*factor, floor)  —— 每路召回宽度
        #   budget_n = max(rerank_max, top_k)    —— recheck+rerank 封顶，永不欠 top_k
        recall_k = max(query.top_k * self._over_fetch_factor, self._over_fetch_floor)
        if self._recall_max > 0:
            recall_k = min(recall_k, self._recall_max)  # 硬上限：封顶后端召回压力
        budget_n = max(self._rerank_max, query.top_k)

        state.recall_k, state.budget_n = recall_k, budget_n

    def recall_and_fuse(self, state: RetrieveState) -> None:
        query = state.query
        parsed = state.parsed
        if parsed is None:
            raise RuntimeError("parse must complete first")
        record_step = state.run.record
        trace_id, scope_dims = state.run.trace_id, state.run.scope_dims
        scope, enabled = state.scope, state.channels
        recall_k, budget_n = state.recall_k, state.budget_n
        # [3b-6] DomainStore 的全局首选值选择三条 recall/get/rank 路径。
        # Property 直达召回与普通召回并行：parse 后立即提交，disclosure 后 join。
        parallel_recall = None
        if self._schema_temporal_extension is not None and not (
            query.expand_depth and query.defer_expansion
        ):
            try:
                parallel = self._schema_temporal_extension.should_select(parsed)
            except Exception as exc:
                # 非法 schema_temporal 扩展不得破坏普通检索；留给 apply 的降级路径报错。
                logger.warning(
                    "Retriever.parallel property recall skipped: trace_id=%s error_type=%s "
                    "error=%s",
                    trace_id,
                    type(exc).__name__,
                    redact_for_log(safe_error_message(exc)),
                )
                parallel = False
            if parallel:
                parallel_recall = self._schema_temporal_executor.submit(
                    self._schema_temporal_extension.recall_property_hits,
                    scope,
                    parsed,
                    user_filters=state.user_filters,
                )
        pipeline = self._domain.preferred_retrieval_pipeline()
        t0 = perf_counter()
        errors: list[ChannelError]
        if pipeline == RetrievalPipeline.RECALL_GET_RANK:
            recalled = self._domain.recall(
                scope, parsed, channels=enabled, recall_limit=recall_k
            )
            materialized = _materialize_recalled(self._domain, scope, recalled, parsed)
            self._add_unified_candidates(
                scope, parsed, materialized, record_step
            )
            fused = self._fuser.fuse(
                parsed, [batch.candidates for batch in materialized.batches]
            )
            errors = materialized.errors
        elif pipeline == RetrievalPipeline.RECALL_AND_GET_RANK:
            materialized = self._domain.recall_and_get(
                scope, parsed, channels=enabled, recall_limit=recall_k
            )
            materialized = _filter_materialized(materialized, parsed)
            self._add_unified_candidates(
                scope, parsed, materialized, record_step
            )
            fused = self._fuser.fuse(
                parsed, [batch.candidates for batch in materialized.batches]
            )
            errors = materialized.errors
        else:
            ranked = self._domain.retrieve(
                scope,
                parsed,
                self._fuser,
                channels=enabled,
                recall_limit=recall_k,
                rank_limit=budget_n,
            )
            fused = [
                candidate for candidate in ranked.candidates if _passes_recheck(candidate, parsed)
            ]
            self._append_unified_candidates(scope, parsed, fused, record_step)
            errors = ranked.errors

        for error in errors:
            logger.warning(
                "Retriever.recall degraded: trace_id=%s scope_dims=%s channel=%s "
                "source=%s error_type=%s error=%s",
                trace_id,
                scope_dims,
                error.channel.value,
                error.source,
                error.error_type,
                redact_for_log(error.message),
            )
        recall_cost_ms = (perf_counter() - t0) * 1000.0
        if pipeline == RetrievalPipeline.RETRIEVE:
            record_step(
                "recall",
                recall_cost_ms,
                len(fused),
                detail={"pipeline": pipeline.value, "errors": str(len(errors))},
            )
        else:
            for batch in materialized.batches:
                record_step(
                    "recall",
                    recall_cost_ms,
                    len(batch.candidates),
                    batch.channel,
                    {"source": batch.source, "pipeline": pipeline.value},
                )
            for error in errors:
                record_step(
                    "recall",
                    recall_cost_ms,
                    channel=error.channel,
                    detail={
                        "source": error.source,
                        "degraded": error.error_type,
                        "error": error.message,
                    },
                )

        explain_fusion = getattr(self._fuser, "explain", None)
        fusion_detail = explain_fusion() if callable(explain_fusion) else {}
        record_step("fuse", 0.0, n=len(fused), detail=fusion_detail)

        trace_event(type(self).__name__, "recall_results", lambda: {
            "candidates": [{"unit_id": c.unit_id, "score": c.score,
                            "channel": c.channel.value} for c in fused],
        }, level=TraceLevel.DEBUG)
        state.candidates, state.errors = fused, list(errors)
        state.property_recall = parallel_recall

    def _attach_evidence_pack(self, state: RetrieveState, result: RetrievalResult) -> None:
        flow = self._unified_flow
        if flow is None or not getattr(flow.config, "evidence_ordered_pack", False):
            return
        parsed = state.parsed
        extension = (getattr(parsed, "extensions", {}) or {}).get("unified_snapshot_version", "")
        packer = EvidencePacker(flow.config)
        result.evidence_pack = packer.build(
            state.scope,
            state.query,
            list(state.final),
            readback=lambda scope, ids: self._domain.get_for_recall(scope, ids),
            snapshot_version=str(extension),
        )

    def _add_unified_candidates(
        self, scope: Scope, parsed: ParsedQuery, materialized: RecallResult, record_step
    ) -> None:
        if self._unified_flow is None:
            return
        base = [candidate for batch in materialized.batches for candidate in batch.candidates]
        t0 = perf_counter()
        try:
            outcome = self._unified_flow.expand(scope, parsed, base)
        except Exception as exc:  # noqa: BLE001 - fallback keeps authorized base results
            record_step(
                "unified_expand", (perf_counter() - t0) * 1000.0, 0, RecallChannel.GRAPH,
                detail={"actual_mode": "fallback", "fallback_reason": type(exc).__name__},
            )
            return
        record_step(
            "unified_expand", (perf_counter() - t0) * 1000.0,
            len(outcome.candidates), RecallChannel.GRAPH,
            detail=_unified_detail(outcome.diagnostics),
        )
        if outcome.candidates:
            materialized.batches.append(
                RecallBatch(RecallChannel.GRAPH, "unified", outcome.candidates)
            )

    def _append_unified_candidates(
        self, scope: Scope, parsed: ParsedQuery, fused: list, record_step
    ) -> None:
        if self._unified_flow is None:
            return
        t0 = perf_counter()
        try:
            outcome = self._unified_flow.expand(scope, parsed, list(fused))
        except Exception as exc:  # noqa: BLE001
            record_step(
                "unified_expand", (perf_counter() - t0) * 1000.0, 0, RecallChannel.GRAPH,
                detail={"actual_mode": "fallback", "fallback_reason": type(exc).__name__},
            )
            return
        record_step(
            "unified_expand", (perf_counter() - t0) * 1000.0,
            len(outcome.candidates), RecallChannel.GRAPH,
            detail=_unified_detail(outcome.diagnostics),
        )
        seen = {candidate.unit_id for candidate in fused}
        for candidate in outcome.candidates:
            if candidate.unit_id in seen:
                continue
            seen.add(candidate.unit_id)
            fused.append(candidate)

    def rerank(self, state: RetrieveState) -> None:
        query = state.query
        parsed = state.parsed
        if parsed is None:
            raise RuntimeError("parse must complete first")
        survivors = state.candidates
        step, record_step = state.run.step, state.run.record
        trace_id = state.run.trace_id
        # [7] 可选重排：内容已物化，按 ParsedQuery.rewritten 的相关性精排
        do_rerank = query.rerank if query.rerank is not None else (self._reranker is not None)
        reranked = False
        if do_rerank and self._reranker is not None and survivors:
            t0 = perf_counter()
            try:
                # rerank 输入截断护栏：query/doc 超长会把精排请求卡满 120s 超时
                # （issue #231 实测 124.9s）；rewrite 后的 query 可能更长，同样截断。
                query_text, rerank_units = _truncate_rerank_inputs(
                    parsed.rewritten,
                    [candidate.unit for candidate in survivors],
                    self._rerank_max_query_chars,
                    self._rerank_max_doc_chars,
                )
                scores = self._reranker.rerank(query_text, rerank_units)
            except BackendError as exc:
                detail = {
                    "skipped": "reranker_unavailable",
                    "error": safe_error_message(exc),
                }
                logger.warning(
                    "Retriever.rerank unavailable: trace_id=%s error=%s",
                    trace_id,
                    redact_for_log(detail["error"]),
                )
                record_step("rerank", (perf_counter() - t0) * 1000.0, len(survivors), detail=detail)
            else:
                order = sorted(range(len(survivors)), key=lambda i: scores[i], reverse=True)
                survivors = [replace(survivors[i], score=scores[i]) for i in order]
                step(
                    "rerank",
                    t0,
                    n=len(survivors),
                    detail={"query_source": "parsed.rewritten", "rewrite": parsed.rewrite_status},
                )
                reranked = True
        elif do_rerank and self._reranker is None:
            # 显式要求精排但装配未注入 reranker：记轨迹让降级可见（阈值走未校准路径）。
            record_step(
                "rerank", 0.0, n=len(survivors), detail={"skipped": "no_reranker_configured"}
            )

        # [7a] 语义去重 + 冲突消解（锦上添花）：resolve 输出保留候选的稳定子序列，
        #      不合成/改写内容——内容变更的单一真相源是写侧 Evolver。任何失败降级为
        #      keep_all（不丢候选），轨迹记 degraded + 脱敏 error。
        #      仅在精排成功（reranked）后运行：精排已降级时后端不可用，resolve 会
        #      对同一故障后端再打一次（超时翻倍，见 issue #231），须跳过。
        if reranked and survivors:
            t0 = perf_counter()
            pre_count = len(survivors)
            try:
                # resolve 复用精排已算好的 score（不二次打分），候选送完整真源；限长
                # 护栏与总预算在 LLMReranker 内部处理，被截断的候选只保留不丢。
                resolution = self._reranker.resolve(
                    parsed.rewritten,
                    [candidate.unit for candidate in survivors],
                    scores=[candidate.score for candidate in survivors],
                )
                survivors = [survivors[i] for i in resolution.kept_indices]
                record_step(
                    "resolve",
                    (perf_counter() - t0) * 1000.0,
                    n=len(resolution.kept_indices),
                    detail={
                        "in": str(pre_count),
                        "out": str(len(resolution.kept_indices)),
                        "duplicates": str(len(resolution.duplicates)),
                        "conflict_dropped": str(len(resolution.conflict_dropped)),
                    },
                )
            except Exception as exc:
                detail = {
                    "skipped": "degraded",
                    "error": safe_error_message(exc),
                }
                # 与 rerank 降级分支同口径：record_step 仅在 with_trajectory 时落轨迹，
                # 生产默认不带轨迹，须补一条 warning 日志让 resolve 失效可观测。
                logger.warning(
                    "Retriever.resolve degraded: trace_id=%s error=%s",
                    trace_id,
                    redact_for_log(detail["error"]),
                )
                record_step(
                    "resolve",
                    (perf_counter() - t0) * 1000.0,
                    n=len(survivors),
                    detail=detail,
                )

        trace_event(type(self).__name__, "rerank_results", lambda: {
            "calibrated": reranked,
            "candidates": [{"unit_id": c.unit_id, "score": c.score} for c in survivors],
        }, level=TraceLevel.DEBUG)
        state.candidates, state.calibrated = survivors, reranked

    def rollup(self, state: RetrieveState) -> None:
        query = state.query
        parsed = state.parsed
        if parsed is None:
            raise RuntimeError("parse must complete first")
        hierarchy = state.hierarchy
        if hierarchy is None:
            raise RuntimeError("validate must complete first")
        scope, survivors, errors = state.scope, state.candidates, state.errors
        reuse_children = uses_recalled_children(query)
        step = state.run.step
        t0 = perf_counter()
        rolled = rollup_candidates(self._domain, RollupRequest(
            scope=scope, query=parsed, target_role=hierarchy.hierarchy_role,
            candidates=survivors,
            child_depth=query.expand_depth if reuse_children else 0,
        ))
        survivors = rolled.candidates
        errors = list(errors)
        errors.extend(ChannelError(
            RecallChannel.HIERARCHY, "rollup", issue, f"rollup: {issue}",
        ) for issue in rolled.issues)
        step("rollup", t0, n=len(survivors), detail={
            "algorithm": "maxp", "admitted": str(rolled.admitted_count),
            "boosted": str(rolled.boosted_count), "visited": str(rolled.visited_count),
            "complete": str(not rolled.issues).lower(), "issues": ",".join(rolled.issues),
            "target_role": hierarchy.hierarchy_role.value if hierarchy.hierarchy_role else "",
        })
        parsed.hierarchy_role = hierarchy.hierarchy_role

        state.candidates, state.rolled, state.errors = survivors, rolled, errors

    def threshold(self, state: RetrieveState) -> None:
        query = state.query
        survivors, reranked = state.candidates, state.calibrated
        step = state.run.step
        # [8] 统一阈值过滤：精排路径用校准分；未精排路径仅使用相对阈值。
        t0 = perf_counter()
        survivors, threshold_detail = apply_threshold(
            survivors,
            query.top_k,
            calibrated=reranked,
            min_score=self._min_score,
            min_score_ratio=self._min_score_ratio,
            min_score_ratio_uncalibrated=self._min_score_ratio_uncalibrated,
            min_results=self._min_results,
        )
        step("threshold", t0, n=len(survivors), detail=threshold_detail)

        state.candidates = survivors

    def select(self, state: RetrieveState) -> None:
        """在阈值之后、top_k 之前分配经验名额并保留选取生成的条目副本。"""
        if self._selector is None:
            return
        started_at = perf_counter()
        state.candidates = self._selector.select(state.candidates, state.query)
        state.run.step("select", started_at, n=len(state.candidates))

    def secondary_rank(self, state: RetrieveState) -> None:
        """可选次级排序：阈值之后、top_k 截断之前，只重排不增删候选。"""
        parsed = state.parsed
        if parsed is None:
            raise RuntimeError("parse must complete first")
        # [8b] 次级排序：只重排已通过阈值的候选（不复活被砍候选），排完再截 top_k。
        state.candidates = self._secondary_rank(
            parsed, state.candidates, state.calibrated, state.run.trace_id, state.run.record
        )

    def pack_content(self, state: RetrieveState) -> None:
        """Top-K 后置内容打包：cut_to_top_k 之后、Discloser 之前筛选与压缩候选。

        启停由编排层判断（``RetrievalQuery.content_pack`` 优先，未设置时取
        ``content_pack_enabled``）；进入本阶段即执行打包。
        """
        parsed = state.parsed
        if parsed is None:
            raise RuntimeError("parse must complete first")
        state.final = self._pack_content(
            state.query, parsed, state.final, state.run.trace_id, state.run.record
        )

    def disclose(self, state: RetrieveState) -> None:
        query = state.query
        parsed = state.parsed
        if parsed is None:
            raise RuntimeError("parse must complete first")
        final = state.final
        units = {candidate.unit_id: candidate.unit for candidate in final}
        step = state.run.step
        # [10] 渐进式披露（纯内容塑形，复用已点读的 units）
        t0 = perf_counter()
        items = self._discloser.disclose(
            parsed, final, units,
            DisclosureLevel.L0 if query.expand_depth else query.disclosure,
            max_tokens=None if query.expand_depth else query.max_tokens,
        )
        disclose_detail = {}
        if query.expand_depth:
            disclose_detail = {"mode": "prepare_expansion", "budget": "after_root_selection"}
        elif query.disclosure == DisclosureLevel.ADAPTIVE:
            disclose_detail = {
                "mode": "adaptive",
                "max_tokens": str(query.max_tokens or ""),
                "estimated_tokens": str(sum(_estimate_tokens(item.content) for item in items)),
                "levels": ",".join(item.level.value for item in items),
            }
        step("disclose", t0, n=len(items), detail=disclose_detail)

        trace_event(type(self).__name__, "retrieval_results", lambda: {
            "items": [{"unit_id": item.unit_id, "content": item.content,
                       "score": item.score} for item in items],
        }, level=TraceLevel.DEBUG)
        state.items = items

    def expand(self, state: RetrieveState) -> None:
        query = state.query
        parsed = state.parsed
        if parsed is None:
            raise RuntimeError("parse must complete first")
        scope, final, result = state.scope, state.final, state.result
        if result is None:
            raise RuntimeError("build_result must complete first")
        rolled, recalled_candidates = state.rolled, state.recalled_children
        reuse_children = uses_recalled_children(query)
        parsed_filters = [] if parsed.recheck_filters is None else [parsed.recheck_filters]
        child_filters = and_merge(query.filters, parsed_filters)
        source = ExpansionSource(
            scope=scope,
            query=replace(
                parsed, hierarchy_role=None,
                scalar_filters=child_filters,
                recheck_filters=child_filters,
            ),
            expander=self._expander,
            discloser=self._discloser,
        )
        prepared = prepare_expansion(result, source, final)
        if reuse_children and rolled is not None:
            prepared.keep_recalled(recalled_candidates, rolled.recalled_parents)
        if query.defer_expansion:
            state.result = prepared
            return
        state.result = complete_expansion(result, [prepared], query)

    def finalize(self, state: RetrieveState) -> RetrievalResult:
        query = state.query
        parsed = state.parsed
        if parsed is None:
            raise RuntimeError("parse must complete first")
        scope, final, result = state.scope, state.final, state.result
        if result is None:
            raise RuntimeError("build_result must complete first")
        user_filters, step = state.user_filters, state.run.step
        trace_id = state.run.trace_id
        precollected_property_hits = None
        precollected_errors: list[ChannelError] = []
        parallel_recall = state.property_recall
        if parallel_recall is not None:
            timeout = self._schema_temporal_recall_timeout or None
            try:
                precollected_property_hits, precollected_errors = (
                    parallel_recall.result(timeout=timeout)
                )
            except FutureTimeoutError as exc:
                logger.warning(
                    "Retriever.parallel property recall timed out after %.1fs: "
                    "trace_id=%s",
                    self._schema_temporal_recall_timeout,
                    trace_id,
                )
                _cancel_future(parallel_recall)
                result = replace(
                    result,
                    errors=[
                        *result.errors,
                        ChannelError(
                            RecallChannel.TEMPORAL,
                            "parallel_property_recall",
                            type(exc).__name__,
                            f"timed out after {self._schema_temporal_recall_timeout}s",
                        ),
                    ],
                )
                # 失败后不再串行重跑 Property 直达召回：重试无法被同一条超时约束，后端已慢
                # 时会把尾延迟翻倍；本次请求以零直达命中继续，Entity/Source 路径不受影响。
                precollected_property_hits = []
            except Exception as exc:
                logger.warning(
                    "Retriever.parallel property recall degraded: trace_id=%s error_type=%s "
                    "error=%s",
                    trace_id,
                    type(exc).__name__,
                    redact_for_log(safe_error_message(exc)),
                )
                result = replace(
                    result,
                    errors=[
                        *result.errors,
                        ChannelError(
                            RecallChannel.TEMPORAL,
                            "parallel_property_recall",
                            type(exc).__name__,
                            safe_error_message(exc),
                        ),
                    ],
                )
                precollected_property_hits = []
        if self._schema_temporal_extension is None:
            return result
        return self._schema_temporal_extension.apply(
            scope,
            query,
            parsed,
            OrdinaryRetrieval(list(final), result),
            user_filters=user_filters,
            record_step=step,
            precollected_property_hits=precollected_property_hits,
            precollected_errors=precollected_errors or None,
        )

    def _secondary_rank(
        self,
        parsed: ParsedQuery,
        survivors: list[ScoredCandidate],
        calibrated: bool,
        trace_id: str,
        record_step,
    ) -> list[ScoredCandidate]:
        """调用 SecondaryScorer 做带内重排；关闭 / 异常时候选顺序不变，均记轨迹。"""
        if not self._secondary_rank_enabled or self._secondary_scorer is None:
            record_step(
                "secondary_rank", 0.0, n=len(survivors),
                detail={"enabled": "false", "skipped": "disabled"},
            )
            return survivors
        scorer = self._secondary_scorer
        detail = {"enabled": "true", "calibrated": str(calibrated).lower()}
        t0 = perf_counter()
        try:
            # explain 也是业务实现的代码，与打分同属降级范围。
            detail.update(scorer.explain())
            # 未精排路径由编排层门控，不依赖业务算子遵守契约；算子内部门控保留作第二道防线。
            if not calibrated:
                detail["skipped"] = "uncalibrated"
                record_step(
                    "secondary_rank", (perf_counter() - t0) * 1000.0, len(survivors),
                    detail=detail,
                )
                return survivors
            ranked, score_detail = scorer.score_with_detail(
                parsed, survivors, calibrated=calibrated
            )
            if len(ranked) != len(survivors) or {c.unit_id for c in ranked} != {
                c.unit_id for c in survivors
            }:
                raise ValidationError("SecondaryScorer 只能重排，不得增删候选")
        except Exception as exc:  # noqa: BLE001 - 业务算子失败降级为原顺序，不阻断检索
            detail["error"] = safe_error_message(exc)
            logger.warning(
                "Retriever.secondary_rank failed, keep original order: trace_id=%s error=%s",
                trace_id,
                redact_for_log(detail["error"]),
            )
            record_step(
                "secondary_rank", (perf_counter() - t0) * 1000.0, len(survivors), detail=detail
            )
            return survivors
        detail.update(score_detail)
        record_step("secondary_rank", (perf_counter() - t0) * 1000.0, len(ranked), detail=detail)
        return ranked

    def _pack_content(
        self,
        query: RetrievalQuery,
        parsed: ParsedQuery,
        final: list[ScoredMemoryUnit],
        trace_id: str,
        record_step,
    ) -> list[ScoredMemoryUnit]:
        """调用 ContentPacker 对 Top-K 候选筛选与压缩；异常时降级保留原候选并记轨迹。"""
        if self._content_packer is None:
            record_step(
                "content_pack",
                0.0,
                n=len(final),
                detail={"skipped": "no_content_packer_configured"},
            )
            return final
        if query.expand_depth:
            record_step(
                "content_pack",
                0.0,
                n=len(final),
                detail={"skipped": "expand_depth"},
            )
            return final
        if not final:
            record_step(
                "content_pack",
                0.0,
                n=0,
                detail={"skipped": "empty_candidates"},
            )
            return final

        packer = self._content_packer
        keep_count = bool(query.content_pack_keep_count)
        detail: dict[str, str] = {
            "enabled": "true",
            "keep_count": "true" if keep_count else "false",
        }
        t0 = perf_counter()
        try:
            detail.update(packer.explain())
            packed, pack_detail = (
                packer.pack_with_detail(parsed, list(final), keep_count=True)
                if keep_count
                else packer.pack_with_detail(parsed, list(final))
            )
            packed_ids = [cand.unit_id for cand in packed]
            # 多重集子集：每个 unit_id 的输出次数不得超过输入次数；覆盖空结果、增条、
            # 伪造 id，以及「输入已有重复 id 时输出再膨胀」的漏检。
            # 必须用 ``<=``（不能用 ``>``）：Counter 的 ``>`` 要求对方每个键都更小，
            # 伪造新 id 或只膨胀部分 id 时 ``>`` 会得到 False 而漏检。
            if not packed or not (
                Counter(packed_ids) <= Counter(cand.unit_id for cand in final)
            ):
                raise ValidationError("ContentPacker 返回结果必须是输入候选的非空多重集子集")
            # 请求级 keep_count：业务要求返回条数不得少于输入 Top-K。
            if keep_count and len(packed) != len(final):
                raise ValidationError(
                    "content_pack_keep_count=true 时 ContentPacker 不得改变候选条数"
                )
        except Exception as exc:  # noqa: BLE001 - 业务算子失败降级为原候选，不阻断检索
            err_msg = safe_error_message(exc)
            detail["error"] = err_msg
            logger.warning(
                "Retriever.content_pack failed, keep original top_k: trace_id=%s error=%s",
                trace_id,
                redact_for_log(err_msg),
            )
            record_step(
                "content_pack", (perf_counter() - t0) * 1000.0, len(final), detail=detail
            )
            return final

        detail.update(pack_detail)
        record_step("content_pack", (perf_counter() - t0) * 1000.0, len(packed), detail=detail)
        return list(packed)


# -- 注册到 RetrieverProducer（实现自注册，新增无需改 producer/装配入口） -------- #


@RetrieverProducer.register("pipeline")
def _build(config):
    # 召回路装配归 CompositeStoreManager 工厂（按 vector_enabled 等开关构建期同步
    # 组装）；这里只取 manager 与其 domain_store——非 Composite 实现自带检索路径。
    manager = StoreManagerProducer.resolve(config)
    kv_name = resolve_name(config, "kv_store")
    domain = manager.domain_store(resolve_name(config, "domain_store"))
    # 精排器与 UnitReader 的真源 kv 与索引/构建侧共享同一实例。
    reranker = (
        RerankerProducer.dep(config, default="overlap")
        if config.get("rerank_enabled", True)
        else None
    )
    discloser = DiscloserProducer.dep(config, default="truncating")
    secondary_rank_enabled = as_bool(
        Factory.cfg_get(config, "secondary_rank_enabled", None), default=False
    )
    content_pack_enabled = as_bool(
        Factory.cfg_get(config, "content_pack_enabled", None), default=False
    )
    # 显式配置的 content_packer 引用一律经标准依赖解析（无效引用装配期 fail fast）；
    # 未配置时仅在总开关开启时取缺省实现。
    has_packer_cfg = config.params.get(ContentPackerProducer.TOP_NAME) is not None
    doc_mode = should_write_document(config.get(WRITE_DOCUMENT_KEY, False))
    # 选取算子默认关（对话记忆检索不配置；经验 profile 显式打开，mem2.0 §2.4）。
    # 开关与 reranker 的 rerank_enabled 同构：true 而未指名时取缺省实现 experience。
    selector = (
        SelectorProducer.dep(config, default="experience")
        if config.get("selector_enabled", False)
        else None
    )
    unit_reader = None if doc_mode else (
        UnitReader(manager.kv(kv_name)) if manager.has_kv(kv_name) else None
    )
    retriever = PipelineRetriever(
        QueryParserProducer.dep(config, default="simple"),
        FuserProducer.dep(config, default="rrf"),
        discloser,
        unit_reader,
        reranker,
        over_fetch_factor=int(Factory.cfg_get(config, "over_fetch_factor", 4)),
        over_fetch_floor=int(Factory.cfg_get(config, "over_fetch_floor", 60)),
        # 回退值 = 出厂默认（与 defaults.py 的 retriever params 保持一致）：实例级覆盖会
        # 整体替换 params，漏写键时落到这里——回退到出厂行为而非静默关闭防护。
        recall_max=int(Factory.cfg_get(config, "recall_max", 100)),
        rerank_max=int(Factory.cfg_get(config, "rerank_max", 60)),
        min_score=float(Factory.cfg_get(config, "min_score", 0.0)),
        min_score_ratio=float(Factory.cfg_get(config, "min_score_ratio", 0.0)),
        min_score_ratio_uncalibrated=float(
            Factory.cfg_get(config, "min_score_ratio_uncalibrated", 0.0)
        ),
        min_results=int(Factory.cfg_get(config, "min_results", 0)),
        domain_store=domain,
        schema_temporal_extension=build_schema_temporal_extension(
            config,
            manager,
            domain,
            reranker,
            discloser,
        ),
        doc_mode=doc_mode,
        rerank_max_query_chars=int(
            Factory.cfg_get(config, "rerank_max_query_chars", _MAX_RERANK_QUERY_CHARS)
        ),
        rerank_max_doc_chars=int(
            Factory.cfg_get(config, "rerank_max_doc_chars", _MAX_RERANK_DOC_CHARS)
        ),
        schema_temporal_executor_max_workers=int(
            Factory.cfg_get(
                config, "schema_temporal_executor_max_workers",
                _SCHEMA_TEMPORAL_EXECUTOR_MAX_WORKERS,
            )
        ),
        schema_temporal_recall_timeout=float(
            Factory.cfg_get(
                config, "schema_temporal_recall_timeout", _SCHEMA_TEMPORAL_RECALL_TIMEOUT
            )
        ),
        selector=selector,
        secondary_rank_enabled=secondary_rank_enabled,
        secondary_scorer=(
            SecondaryScorerProducer.dep(config, default="default")
            if secondary_rank_enabled
            else None
        ),
        content_pack_enabled=content_pack_enabled,
        content_packer=(
            ContentPackerProducer.dep(config, default="default")
            if (content_pack_enabled or has_packer_cfg)
            else None
        ),
        unified_flow=maybe_build_unified_flow(config, domain),
    )
    retriever.bind_expander(ExpanderProducer.build("default", {"domain_store": domain}, config.ctx))
    return retriever


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def apply_threshold(
    survivors: list[ScoredCandidate],
    top_k: int,
    *,
    calibrated: bool,
    min_score: float = 0.0,
    min_score_ratio: float = 0.0,
    min_score_ratio_uncalibrated: float = 0.0,
    min_results: int = 0,
) -> tuple[list[ScoredCandidate], dict[str, str]]:
    """应用统一相关性阈值，返回保留候选与轨迹明细。"""
    n_in = len(survivors)
    positive = sorted(
        (su for su in survivors if su.score > 0.0),
        key=lambda su: su.score,
        reverse=True,
    )
    # 绝对阈值仅在校准（已精排）路径生效；相对阈值分路取不同默认：
    # 校准分较可信取严，未校准 RRF 分聚集取松，避免过度偏好多通道一致。
    abs_min = min_score if calibrated else 0.0
    ratio = min_score_ratio if calibrated else min_score_ratio_uncalibrated
    base_detail = {
        "in": str(n_in),
        "positive": str(len(positive)),
        "calibrated": str(calibrated),
        "min_score": f"{abs_min:g}",
        "min_score_ratio": f"{ratio:g}",
    }
    if not positive:
        return [], {
            **base_detail,
            "passed": "0",
            "backfilled": "0",
            "out": "0",
            "dropped": str(n_in),
        }

    max_score = positive[0].score

    def _pass(score: float) -> bool:
        if abs_min > 0.0 and score < abs_min:
            return False
        if ratio > 0.0 and max_score > 0.0 and score < ratio * max_score:
            return False
        return True

    n_pass = 0
    for su in positive:
        if _pass(su.score):
            n_pass += 1
        else:
            break

    floor = min(max(0, int(min_results)), top_k) if min_results > 0 else 0
    keep_n = max(n_pass, floor)
    kept = positive[:keep_n]
    backfilled = max(0, len(kept) - n_pass)
    return kept, {
        **base_detail,
        "passed": str(n_pass),
        "backfilled": str(backfilled),
        "out": str(len(kept)),
        "dropped": str(n_in - len(kept)),
    }


def _unified_detail(diagnostics: dict[str, Any]) -> dict[str, str]:
    """Project only disclosure-safe diagnostics into the retrieval trajectory."""

    def safe_json(value: Any) -> str:
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            return "{}"

    return {
        "config_version": str(diagnostics.get("config_version", "")),
        "generation": str(diagnostics.get("generation", "")),
        "actual_mode": str(diagnostics.get("actual_mode", "")),
        "status": str(diagnostics.get("status", "")),
        "seed_total": str(diagnostics.get("seed_total", 0)),
        "seed_channels": safe_json(diagnostics.get("seed_channels", {})),
        "strategies": safe_json(diagnostics.get("strategies", {})),
        "candidate_counts": safe_json(diagnostics.get("candidate_counts", {})),
        "truncated": str(diagnostics.get("truncated", False)),
        "fallback_reason": str(diagnostics.get("fallback_reason", "")),
        "resolver": safe_json(diagnostics.get("resolver", {})),
        "timeout": str(diagnostics.get("timeout", False)),
    }


def _materialize_recalled(
    domain: DomainStore,
    scope: Scope,
    recalled: RecallResult[ScoredUnit],
    query,
) -> RecallResult[ScoredMemoryUnit]:
    """读取 id 仅去重 IO，随后恢复每个物理入口的全部候选证据。"""
    unit_ids: list[str] = []
    seen: set[str] = set()
    for batch in recalled.batches:
        for candidate in batch.candidates:
            if candidate.unit_id not in seen:
                seen.add(candidate.unit_id)
                unit_ids.append(candidate.unit_id)
    units = {unit.id: unit for unit in domain.get_for_recall(scope, unit_ids)}
    batches: list[RecallBatch[ScoredMemoryUnit]] = []
    errors = list(recalled.errors)
    for batch in recalled.batches:
        materialized: list[ScoredMemoryUnit] = []
        for candidate in batch.candidates:
            unit = units.get(candidate.unit_id)
            if unit is None:
                errors.append(
                    ChannelError(
                        batch.channel,
                        batch.source,
                        "MissingMemoryUnit",
                        f"MemoryUnit not found: {candidate.unit_id}",
                    )
                )
                continue
            scored = ScoredMemoryUnit(
                unit, candidate.score, candidate.channel, candidate.evidence
            )
            if _passes_recheck(scored, query):
                materialized.append(scored)
        batches.append(RecallBatch(batch.channel, batch.source, materialized))
    return RecallResult(batches=batches, errors=errors)


def _filter_materialized(
    result: RecallResult[ScoredMemoryUnit], query
) -> RecallResult[ScoredMemoryUnit]:
    batches: list[RecallBatch[ScoredMemoryUnit]] = []
    for batch in result.batches:
        candidates = [
            candidate
            for candidate in batch.candidates
            if _passes_recheck(candidate, query)
        ]
        batches.append(RecallBatch(batch.channel, batch.source, candidates))
    return RecallResult(batches=batches, errors=result.errors)


def _passes_recheck(candidate: ScoredMemoryUnit, query: ParsedQuery) -> bool:
    return is_retrieval_candidate(
        candidate.unit,
        query,
        filters=query.recheck_filters,
    )
