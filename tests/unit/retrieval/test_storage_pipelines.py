"""Retriever 对统一 Storage 三条 pipeline 的选择与等价行为。"""

from __future__ import annotations

import sys
from dataclasses import replace
from unittest.mock import patch

import pytest

from jiuwen_memory.common.errors import BackendError, StorageRetrievalError, ValidationError
from jiuwen_memory.common.reranker.base import Reranker
from jiuwen_memory.common.reranker.reranker_impl.bge_reranker import BGEReranker
from jiuwen_memory.common.type_def import (
    MemoryUnit,
    ParsedQuery,
    RetrievalPipeline,
    Scope,
    ScoredCandidate,
    ScoredMemoryUnit,
    Segment,
)
from jiuwen_memory.retrieval.base import RetrievalOperatorType
from jiuwen_memory.retrieval.discloser import Discloser
from jiuwen_memory.retrieval.fuser_impl.rrf_fuser import RRFFuser
from jiuwen_memory.retrieval.query_parser import QueryParser
from jiuwen_memory.retrieval.retriever_impl.pipeline_retriever import PipelineRetriever
from jiuwen_memory.retrieval.retriever_impl.unit_reader import UnitReader
from jiuwen_memory.retrieval.types import (
    DisclosureLevel,
    RecallChannel,
    RetrievalQuery,
    RetrievedItem,
    ScoredUnit,
)
from jiuwen_memory.storage.domain_store_impl import CompositeDomainStore
from jiuwen_memory.storage.domain_store_impl.recaller import Recaller
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from jiuwen_memory.storage.store_manager_impl import CompositeStoreManager

pytestmark = pytest.mark.unit


class StaticParser(QueryParser):
    def operator_type(self) -> RetrievalOperatorType:
        return RetrievalOperatorType.QUERY_PARSER

    def health(self) -> None:
        return None

    def parse(self, query: RetrievalQuery) -> ParsedQuery:
        return ParsedQuery(raw=query.text, rewritten=query.text)


class IdRecaller(Recaller):
    def __init__(self, channel: RecallChannel, unit_id: str, *, fail: bool = False) -> None:
        self._channel = channel
        self._unit_id = unit_id
        self._fail = fail

    def health(self) -> None:
        return None

    def channel(self) -> RecallChannel:
        return self._channel

    def recall(self, scope: Scope, query: ParsedQuery, top_k: int) -> list[ScoredUnit]:
        if self._fail:
            raise RuntimeError("backend unavailable")
        return [ScoredUnit(self._unit_id, 1.0, self._channel)]


class SimpleDiscloser(Discloser):
    def operator_type(self) -> RetrievalOperatorType:
        return RetrievalOperatorType.DISCLOSER

    def health(self) -> None:
        return None

    def disclose(
        self,
        query: ParsedQuery,
        candidates: list[ScoredCandidate],
        units: dict[str, MemoryUnit],
        level: DisclosureLevel,
        max_tokens: int | None = None,
    ) -> list[RetrievedItem]:
        return [
            RetrievedItem(
                unit_id=candidate.unit_id,
                score=candidate.score,
                content=units[candidate.unit_id].content,
                level=level,
            )
            for candidate in candidates
        ]


class FailingReranker(Reranker):
    def __init__(self, error: Exception) -> None:
        self.error = error

    def plugin_type(self):
        from jiuwen_memory.common.base import PluginType

        return PluginType.RERANKER

    def health(self) -> None:
        return None

    def rerank(self, query: str, units: list[MemoryUnit]) -> list[float]:
        raise self.error


class _ResolveTrackingReranker(FailingReranker):
    """rerank 抛错、resolve 计数的桩：验证精排失败后不会再打同一后端。"""

    def __init__(self, error: Exception) -> None:
        super().__init__(error)
        self.resolve_calls = 0

    def resolve(self, query: str, units: list[MemoryUnit], scores: list[float] | None = None):
        self.resolve_calls += 1
        return super().resolve(query, units)


class CountingKVStore(InMemoryKVStore):
    """统计真源读取量：点读与批读合并计 key 数，不绑定具体读取方法。"""

    def __init__(self) -> None:
        super().__init__()
        self.read_keys = 0

    def get(self, scope: Scope, key: str) -> bytes:
        self.read_keys += 1
        return super().get(scope, key)

    def mget(self, scope: Scope, keys: list[str]) -> list[bytes]:
        self.read_keys += len(keys)
        return super().mget(scope, keys)


def _build_retriever(
    pipeline: RetrievalPipeline,
    recallers: list[Recaller],
    reranker: Reranker | None = None,
    min_score: float = 0.0,
) -> tuple[PipelineRetriever, CompositeDomainStore, CountingKVStore, Scope]:
    scope = Scope(org="org", space="space", user="user")
    kv = CountingKVStore()
    manager = CompositeStoreManager(kv=kv)
    domain_store = CompositeDomainStore(manager=manager, preferred_pipeline=pipeline)
    domain_store.bind_recallers(recallers)
    manager.bind_domain_store(domain_store)
    domain_store.add(
        scope, [MemoryUnit(id="u1", scope=scope, segments=[Segment(content="one")])]
    )
    kv.read_keys = 0
    retriever = PipelineRetriever(
        StaticParser(),
        RRFFuser(),
        SimpleDiscloser(),
        UnitReader(kv),
        reranker,
        rerank_max=10,
        min_score=min_score,
        domain_store=domain_store,
    )
    return retriever, domain_store, kv, scope


@pytest.mark.parametrize("pipeline", list(RetrievalPipeline))
def test_all_storage_pipelines_materialize_cross_session_candidates(pipeline) -> None:
    recallers = [
        IdRecaller(RecallChannel.KEYWORD, "session-unit"),
        IdRecaller(RecallChannel.VECTOR, "session-unit"),
    ]
    retriever, domain, _, scope = _build_retriever(pipeline, recallers)
    owner = replace(scope, agent="other-agent", session="s-1")
    domain.add(owner, [MemoryUnit(
        id="session-unit", scope=owner, segments=[Segment(content="session memory")],
    )])

    result = retriever.retrieve(scope, RetrievalQuery(text="session memory", top_k=1))

    assert [item.unit_id for item in result.items] == ["session-unit"], (
        "三条流水线均须按召回范围物化跨 session 真源"
    )
    assert result.items[0].content == "session memory"
    assert not domain.get(scope, ["session-unit"]), "普通点查不能读取其他完整 Scope"


@pytest.mark.parametrize("pipeline", list(RetrievalPipeline))
def test_all_storage_pipelines_return_equivalent_materialized_results(
    pipeline: RetrievalPipeline,
) -> None:
    recallers = [
        IdRecaller(RecallChannel.KEYWORD, "u1"),
        IdRecaller(RecallChannel.VECTOR, "u1"),
    ]
    retriever, _, kv, scope = _build_retriever(pipeline, recallers)

    result = retriever.retrieve(scope, RetrievalQuery(text="one", top_k=1))

    assert [item.unit_id for item in result.items] == ["u1"]
    assert len(result.errors) == 0
    assert kv.read_keys == 1, "跨通道重复 id 应只读取一次真源"


def test_partial_channel_failure_returns_items_and_structured_error() -> None:
    recallers = [
        IdRecaller(RecallChannel.KEYWORD, "u1"),
        IdRecaller(RecallChannel.VECTOR, "u1", fail=True),
    ]
    retriever, _, _, scope = _build_retriever(
        RetrievalPipeline.RECALL_GET_RANK, recallers
    )

    result = retriever.retrieve(scope, RetrievalQuery(text="one", top_k=1))

    assert [item.unit_id for item in result.items] == ["u1"]
    assert len(result.errors) == 1
    assert result.errors[0].channel == RecallChannel.VECTOR
    assert result.errors[0].error_type == "RuntimeError"


def test_fuser_preserves_materialized_unit_and_cross_channel_evidence() -> None:
    scope = Scope(org="org")
    unit = MemoryUnit(id="u1", scope=scope)
    candidates = [
        [ScoredMemoryUnit(unit, 0.8, RecallChannel.KEYWORD)],
        [ScoredMemoryUnit(unit, 0.9, RecallChannel.VECTOR)],
    ]

    fused = RRFFuser().fuse(ParsedQuery(raw="one"), candidates)

    assert isinstance(fused[0], ScoredMemoryUnit)
    assert fused[0].unit is unit
    assert {evidence.channel for evidence in fused[0].evidence} == {
        RecallChannel.KEYWORD,
        RecallChannel.VECTOR,
    }


def test_all_selected_channels_failing_raises_storage_retrieval_error() -> None:
    recallers = [IdRecaller(RecallChannel.KEYWORD, "u1", fail=True)]
    retriever, _, _, scope = _build_retriever(
        RetrievalPipeline.RECALL_GET_RANK, recallers
    )

    with pytest.raises(StorageRetrievalError):
        retriever.retrieve(scope, RetrievalQuery(text="one", top_k=1))


def test_explicit_empty_channels_are_invalid() -> None:
    retriever, _, _, scope = _build_retriever(
        RetrievalPipeline.RECALL_GET_RANK,
        [IdRecaller(RecallChannel.KEYWORD, "u1")],
    )

    with pytest.raises(ValidationError):
        retriever.retrieve(scope, RetrievalQuery(text="one", channels=[]))


def test_backend_reranker_failure_degrades_to_uncalibrated_results() -> None:
    reranker = FailingReranker(BackendError("model unavailable"))
    retriever, _, _, scope = _build_retriever(
        RetrievalPipeline.RECALL_GET_RANK,
        [IdRecaller(RecallChannel.KEYWORD, "u1")],
        reranker=reranker,
        min_score=0.99,
    )

    result = retriever.retrieve(
        scope, RetrievalQuery(text="one", top_k=1, with_trajectory=True)
    )

    assert [item.unit_id for item in result.items] == ["u1"]
    rerank_step = next(step for step in result.trajectory if step.stage == "rerank")
    assert rerank_step.detail["skipped"] == "reranker_unavailable"
    assert rerank_step.detail["error"] == "model unavailable"
    assert isinstance(rerank_step.detail["error"], str)
    threshold_step = next(step for step in result.trajectory if step.stage == "threshold")
    assert threshold_step.detail["calibrated"] == "False"


def test_rerank_failure_skips_resolve_to_avoid_double_backend_call() -> None:
    """精排失败（BackendError）后不得再对同一故障后端调用 resolve（避免超时翻倍）。"""
    reranker = _ResolveTrackingReranker(BackendError("model unavailable"))
    retriever, _, _, scope = _build_retriever(
        RetrievalPipeline.RECALL_GET_RANK,
        [IdRecaller(RecallChannel.KEYWORD, "u1")],
        reranker=reranker,
        min_score=0.99,
    )

    result = retriever.retrieve(
        scope, RetrievalQuery(text="one", top_k=1, with_trajectory=True)
    )

    assert [item.unit_id for item in result.items] == ["u1"]
    assert reranker.resolve_calls == 0, "精排失败时不得再对同一后端调用 resolve"
    assert "resolve" not in {step.stage for step in result.trajectory}


def test_archived_versions_are_not_filtered_by_current_decisions():
    reranker = _ResolveTrackingReranker(BackendError("unused"))
    retriever, _, _, scope = _build_retriever(
        RetrievalPipeline.RECALL_GET_RANK,
        [IdRecaller(RecallChannel.KEYWORD, "u1")],
        reranker=reranker,
    )
    with patch.object(reranker, "rerank", return_value=[0.8]):
        result = retriever.retrieve(
            scope, RetrievalQuery(text="one", top_k=1, include_archived=True, with_trajectory=True)
        )
    assert [item.unit_id for item in result.items] == ["u1"]
    assert reranker.resolve_calls == 0
    step = next(s for s in result.trajectory if s.stage == "resolve")
    assert step.detail["skipped"] == "historical"


def test_rewrite_cannot_supply_an_effective_time_for_resolution():
    reranker = _ResolveTrackingReranker(BackendError("unused"))
    retriever, _, _, scope = _build_retriever(
        RetrievalPipeline.RECALL_GET_RANK,
        [IdRecaller(RecallChannel.KEYWORD, "u1")],
        reranker=reranker,
    )
    parsed = ParsedQuery(raw="one", rewritten="one on 2026-06-04 12:00")
    with (
        patch.object(StaticParser, "parse", return_value=parsed),
        patch.object(reranker, "rerank", return_value=[0.8]) as rank,
        patch.object(reranker, "resolve", wraps=reranker.resolve) as resolve,
    ):
        retriever.retrieve(scope, RetrievalQuery(text="one", top_k=1))
    assert rank.call_args.args[0] == parsed.rewritten
    assert resolve.call_args.args[0] == parsed.raw


def test_missing_flagembedding_dependency_degrades_reranker(tmp_path):
    """本地模型存在但 FlagEmbedding 缺失时，检索走未精排降级。"""
    reranker = BGEReranker(model_name_or_path=str(tmp_path))
    retriever, _, _, scope = _build_retriever(
        RetrievalPipeline.RECALL_GET_RANK,
        [IdRecaller(RecallChannel.KEYWORD, "u1")],
        reranker=reranker,
        min_score=0.99,
    )

    with patch.dict(sys.modules, {"FlagEmbedding": None}):
        result = retriever.retrieve(
            scope, RetrievalQuery(text="one", top_k=1, with_trajectory=True)
        )

    assert [item.unit_id for item in result.items] == ["u1"]
    rerank_step = next(step for step in result.trajectory if step.stage == "rerank")
    assert rerank_step.detail["skipped"] == "reranker_unavailable"
    assert "FlagEmbedding" in rerank_step.detail["error"]
    threshold_step = next(step for step in result.trajectory if step.stage == "threshold")
    assert threshold_step.detail["calibrated"] == "False"


def test_non_backend_reranker_failure_is_not_swallowed() -> None:
    reranker = FailingReranker(ValueError("invalid reranker output"))
    retriever, _, _, scope = _build_retriever(
        RetrievalPipeline.RECALL_GET_RANK,
        [IdRecaller(RecallChannel.KEYWORD, "u1")],
        reranker=reranker,
    )

    with pytest.raises(ValueError, match="invalid reranker output"):
        retriever.retrieve(scope, RetrievalQuery(text="one", top_k=1))
