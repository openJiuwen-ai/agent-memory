"""PipelineRetriever integration tests."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from time import perf_counter, sleep
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.bootstrap import register_plugins
from jiuwen_memory.common.embedder.base import EmbedderProducer
from jiuwen_memory.common.errors import BackendError, ValidationError
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.feature_extractor.feature_extractor_impl.keyword_feature_extractor import (  # noqa: E501
    KeywordFeatureExtractor,
)
from jiuwen_memory.common.llm.base import LLM
from jiuwen_memory.common.reranker.base import Reranker, RerankResolution
from jiuwen_memory.common.reranker.reranker_impl.overlap_reranker import OverlapReranker
from jiuwen_memory.common.type_def import (
    ChatMessage,
    EntityRecord,
    EntityStoreFilters,
    FilterClause,
    FilterOp,
    MemoryUnit,
    RetrievalPipeline,
    hash_entity_text,
    memory_key,
)
from jiuwen_memory.common.type_def.memory import LifecycleState
from jiuwen_memory.common.type_def.memory_codec import dumps
from jiuwen_memory.common.type_def.scope import Scope, space_id_from_scope
from jiuwen_memory.config.context import AssemblyContext
from jiuwen_memory.config.defaults import default_config_dict
from jiuwen_memory.retrieval.base import RetrievalOperatorType
from jiuwen_memory.retrieval.bootstrap import register_operators
from jiuwen_memory.retrieval.content_packer import ContentPacker, PackStrategy
from jiuwen_memory.retrieval.content_packer_impl.adaptive_content_packer import (
    AdaptiveContentPacker,
)
from jiuwen_memory.retrieval.discloser_impl.structured_discloser import StructuredDiscloser
from jiuwen_memory.retrieval.fuser import Fuser
from jiuwen_memory.retrieval.fuser_impl.rrf_fuser import RRFFuser
from jiuwen_memory.retrieval.fuser_impl.secondary_scorer import SecondaryScorer
from jiuwen_memory.retrieval.fuser_impl.secondary_scorer.default_secondary_scorer import (
    DefaultSecondaryScorer,
)
from jiuwen_memory.retrieval.fuser_impl.weighted_rrf_fuser import WeightedRRFFuser
from jiuwen_memory.retrieval.query_parser_impl.simple_query_parser import SimpleQueryParser
from jiuwen_memory.retrieval.retriever import RetrieverProducer
from jiuwen_memory.retrieval.retriever_impl.pipeline_retriever import PipelineRetriever
from jiuwen_memory.retrieval.types import (
    DisclosureLevel,
    ParsedQuery,
    RecallChannel,
    RetrievalQuery,
    ScoredUnit,
)
from jiuwen_memory.storage.bootstrap import register_backends
from jiuwen_memory.storage.domain_store_impl import CompositeDomainStore
from jiuwen_memory.storage.domain_store_impl.keyword_recaller import KeywordRecaller
from jiuwen_memory.storage.domain_store_impl.recaller import Recaller, RecallerProducer
from jiuwen_memory.storage.domain_store_impl.vector_recaller import VectorRecaller
from jiuwen_memory.storage.fulltext import FulltextProducer
from jiuwen_memory.storage.kv import KvProducer
from jiuwen_memory.storage.store_manager_impl import CompositeStoreManager
from jiuwen_memory.storage.vector import VectorProducer
from tests.conftest import DEFAULT_SCOPE, index_unit, make_unit, make_world

pytestmark = pytest.mark.integration


class RecordingLLM(LLM):
    """记录 prompt / options 并按脚本返回的确定性 LLM 桩。"""

    def __init__(self, response: str | None = None, *, error: Exception | None = None) -> None:
        self.response = response
        self.error = error
        self.calls = 0
        self.messages: list[list[ChatMessage]] = []

    def plugin_type(self) -> PluginType:
        return PluginType.LLM

    def health(self) -> None:
        return None

    def chat(self, messages: list[ChatMessage], **options: object) -> str:
        self.calls += 1
        self.messages.append(list(messages))
        if self.error is not None:
            raise self.error
        if self.response is not None:
            return self.response
        content = messages[-1].content
        query = content.split("<current_query>\n", 1)[1].split("\n</current_query>", 1)[0]
        return json.dumps({"rewritten": query}, ensure_ascii=False)


class RecordingReranker(Reranker):
    """记录精排输入并保持候选原始顺序，便于断言 query 来源。"""

    def __init__(self) -> None:
        self.queries: list[str] = []

    def plugin_type(self) -> PluginType:
        return PluginType.RERANKER

    def health(self) -> None:
        return None

    def rerank(self, query: str, units: list[MemoryUnit]) -> list[float]:
        self.queries.append(query)
        return [1.0 - index / 100.0 for index in range(len(units))]


class RecordingOverlapReranker(OverlapReranker):
    """记录精排 query，同时保留真实 overlap 打分行为。"""

    def __init__(self, tokenizer) -> None:
        super().__init__(tokenizer)
        self.queries: list[str] = []

    def rerank(self, query: str, units: list[MemoryUnit]) -> list[float]:
        self.queries.append(query)
        return super().rerank(query, units)


class _StaticEntityStore:
    """只服务 KeywordRecaller 实体反查的最小测试桩。"""

    def __init__(self, record: EntityRecord) -> None:
        self.record = record
        self.calls = 0
        self.requested_hashes: set[str] = set()

    def find_by_entity_text_hash(
        self,
        scope,
        entity_text_hashes: tuple[str, ...],
        *,
        filters: EntityStoreFilters,
        shards=None,
        limit: int = 500,
    ) -> list[EntityRecord]:
        del scope, filters, shards, limit
        self.calls += 1
        self.requested_hashes.update(entity_text_hashes)
        return [self.record] if self.record.entity_text_hash in set(entity_text_hashes) else []


class _BlockingDomainStore:
    """no-intent 必须在任何 DomainStore 路径前短路。"""

    def __init__(self, pipeline: RetrievalPipeline):
        self.pipeline = pipeline

    def preferred_retrieval_pipeline(self) -> RetrievalPipeline:
        return self.pipeline

    @staticmethod
    def recall(*args, **kwargs):
        raise AssertionError("recall must not run for no_intent")

    @staticmethod
    def recall_and_get(*args, **kwargs):
        raise AssertionError("recall_and_get must not run for no_intent")

    @staticmethod
    def retrieve(*args, **kwargs):
        raise AssertionError("retrieve must not run for no_intent")


class FailingRecaller(Recaller):
    """Fault-injection recaller used to verify per-channel degradation."""

    def health(self) -> None:
        return None

    def channel(self) -> RecallChannel:
        return RecallChannel.VECTOR

    def recall(self, scope: Scope, query: ParsedQuery, top_k: int) -> list[ScoredUnit]:
        raise BackendError("simulated backend outage")


class StaticRecaller(Recaller):
    """Fixed candidate recaller used to verify post-rerank filtering."""

    def __init__(
        self,
        candidates: list[ScoredUnit],
        channel: RecallChannel = RecallChannel.KEYWORD,
    ) -> None:
        self._candidates = candidates
        self._channel = channel
        self.calls: list[int] = []

    def health(self) -> None:
        return None

    def channel(self) -> RecallChannel:
        return self._channel

    def recall(self, scope: Scope, query: ParsedQuery, top_k: int) -> list[ScoredUnit]:
        self.calls.append(top_k)
        return self._candidates[:top_k]


class StaticReranker(Reranker):
    """Deterministic reranker returning predefined scores in input order."""

    def __init__(self, scores: list[float]) -> None:
        self._scores = scores

    def plugin_type(self) -> PluginType:
        return PluginType.RERANKER

    def health(self) -> None:
        return None

    def rerank(self, query: str, units: list[MemoryUnit]) -> list[float]:
        return self._scores[: len(units)]


class SlowRecaller(Recaller):
    """Delayed recaller used to verify channel-level parallelism."""

    def __init__(self, channel: RecallChannel, unit_id: str, delay_seconds: float) -> None:
        self._channel = channel
        self._unit_id = unit_id
        self._delay_seconds = delay_seconds

    def health(self) -> None:
        return None

    def channel(self) -> RecallChannel:
        return self._channel

    def recall(self, scope: Scope, query: ParsedQuery, top_k: int) -> list[ScoredUnit]:
        sleep(self._delay_seconds)
        return [ScoredUnit(self._unit_id, 1.0, self._channel)]


def _storage_for(world, recallers: list) -> CompositeDomainStore:
    """复用 world 的各 Store 建双面栈（manager + 数据面），绑定测试 recaller。"""
    manager = CompositeStoreManager(
        kv=world.kv, vector=world.vector, fulltext=world.fulltext
    )
    domain_store = CompositeDomainStore(
        manager=manager, preferred_pipeline=RetrievalPipeline.RECALL_GET_RANK
    )
    domain_store.bind_recallers(recallers)
    manager.bind_domain_store(domain_store)
    return domain_store


@pytest.fixture
def indexed_world(world, unit_factory, index_unit_fn):
    index_unit_fn(world, unit_factory("u1", "alice likes coffee"))
    index_unit_fn(world, unit_factory("u2", "bob likes tea"))
    return world


def test_end_to_end_recall(indexed_world, scope) -> None:
    result = indexed_world.retriever.retrieve(
        scope,
        RetrievalQuery(text="coffee", top_k=5, with_trajectory=True),
    )

    assert "u1" in [item.unit_id for item in result.items]
    assert result.trajectory


def test_empty_query_returns_empty(indexed_world, scope) -> None:
    result = indexed_world.retriever.retrieve(scope, RetrievalQuery(text="   ", top_k=5))

    assert result.items == []


def test_noise_only_query_short_circuits_after_parse(indexed_world, scope) -> None:
    parser = SimpleQueryParser(
        indexed_world.tokenizer,
        indexed_world.embedder,
        feature_extractor=KeywordFeatureExtractor(indexed_world.tokenizer),
        sanitize=True,
    )
    retriever = PipelineRetriever(
        parser,
        RRFFuser(),
        indexed_world.discloser,
        indexed_world.unit_reader,
        domain_store=_storage_for(indexed_world, []),
    )

    result = retriever.retrieve(
        scope,
        RetrievalQuery(text="[Fri 2026-03-27 06:16 UTC]", top_k=5, with_trajectory=True),
    )

    stages = [step.stage for step in result.trajectory]
    parse_steps = [step for step in result.trajectory if step.stage == "parse"]
    assert result.items == [], "噪声 query 清洗为空后应返回空结果"
    assert "recall" not in stages, "清洗为空后不应触发任何召回通道"
    assert parse_steps[0].detail["skipped"] == "empty_after_parse", "轨迹应记录解析后空短路"


def test_invalid_top_k_raises(indexed_world, scope) -> None:
    with pytest.raises(ValidationError):
        indexed_world.retriever.retrieve(scope, RetrievalQuery(text="coffee", top_k=0))


def _rewrite_retriever(world, llm, *, rewrite_enabled: bool = True) -> PipelineRetriever:
    """构造接入改写 parser 的真实内存检索栈。"""
    parser = SimpleQueryParser(
        world.tokenizer,
        world.embedder,
        feature_extractor=KeywordFeatureExtractor(world.tokenizer),
        llm=llm,
        rewrite_enabled=rewrite_enabled,
    )
    return PipelineRetriever(
        parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        domain_store=_storage_for(world, [world.keyword, world.vector_recaller]),
    )


def test_rewrite_used_end_to_end(indexed_world, scope) -> None:
    llm = RecordingLLM(json.dumps({"rewritten": "alice coffee"}, ensure_ascii=False))
    retriever = _rewrite_retriever(indexed_world, llm)

    result = retriever.retrieve(
        scope,
        RetrievalQuery(
            text="do you remember where alice likes coffee?",
            top_k=5,
            with_trajectory=True,
        )
    )

    parse_step = [step for step in result.trajectory if step.stage == "parse"][0]
    assert "u1" in [item.unit_id for item in result.items], "改写后的 query 应命中候选"
    assert llm.calls == 1, "改写启用时应只调用一次 LLM"
    assert parse_step.detail["rewrite"] == "used", "轨迹应记录改写状态 used"


def test_rewrite_context_reaches_prompt_and_recalls_end_to_end(indexed_world, scope) -> None:
    llm = RecordingLLM(json.dumps({"rewritten": "alice coffee"}, ensure_ascii=False))
    retriever = _rewrite_retriever(indexed_world, llm)

    result = retriever.retrieve(
        scope,
        RetrievalQuery(
            text="她喜欢什么咖啡？",
            query_context=("用户：alice 喜欢咖啡。",),
            top_k=5,
            with_trajectory=True,
        ),
    )

    content = llm.messages[0][-1].content
    assert content.index("<current_query>") < content.index("<recent_context>")
    assert "她喜欢什么咖啡？" in content
    assert "alice 喜欢咖啡" in content
    assert "u1" in [item.unit_id for item in result.items]


def test_rewrite_context_candidate_survives_rewritten_rerank() -> None:
    world = make_world()
    index_unit(world, make_unit("u1", "alice likes coffee"))
    index_unit(world, make_unit("u2", "她喜欢咖啡"))
    llm = RecordingLLM(json.dumps({"rewritten": "alice coffee"}, ensure_ascii=False))
    parser = SimpleQueryParser(
        world.tokenizer,
        world.embedder,
        feature_extractor=KeywordFeatureExtractor(world.tokenizer),
        llm=llm,
        rewrite_enabled=True,
    )
    reranker = RecordingOverlapReranker(world.tokenizer)
    retriever = PipelineRetriever(
        parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        reranker,
        domain_store=_storage_for(
            world,
            [
                StaticRecaller(
                    [
                        ScoredUnit("u1", 1.0, RecallChannel.KEYWORD),
                        ScoredUnit("u2", 0.9, RecallChannel.KEYWORD),
                    ]
                )
            ],
        ),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE,
        RetrievalQuery(
            text="她喜欢什么咖啡？",
            query_context=("用户：alice 喜欢咖啡。",),
            top_k=2,
            rerank=True,
            with_trajectory=True,
        ),
    )

    ids = [item.unit_id for item in result.items]
    assert "u1" in ids, "rewritten 精排应保留由上下文恢复主体的候选"
    assert reranker.queries == ["alice coffee"], "used 状态精排应直接收到 rewritten"
    rerank_step = [step for step in result.trajectory if step.stage == "rerank"][0]
    assert rerank_step.detail["query_source"] == "parsed.rewritten"
    assert rerank_step.detail["rewrite"] == "used"


def test_rewrite_and_entity_expansion_use_separate_inputs() -> None:
    world = make_world()
    index_unit(world, make_unit("u1", "alice likes coffee"))
    world.kv.insert(
        DEFAULT_SCOPE,
        memory_key("u2"),
        dumps(make_unit("u2", "deployment rollback plan")),
    )
    document = world.fulltext.get(DEFAULT_SCOPE, ["u1"])[0]
    world.fulltext.update(
        DEFAULT_SCOPE,
        [replace(document, metadata={**document.metadata, "entities": ["alice"]})],
    )
    entity_hash = hash_entity_text("alice")
    entity_store = _StaticEntityStore(
        EntityRecord(
            id="entity-alice",
            space_id=space_id_from_scope(DEFAULT_SCOPE),
            entity_text="alice",
            entity_type="PROPER",
            linked_memory_ids=("u1", "u2"),
            filters=EntityStoreFilters.from_scope(DEFAULT_SCOPE),
            entity_text_hash=entity_hash,
        )
    )
    manager = CompositeStoreManager(
        kv=world.kv, vector=world.vector, fulltext=world.fulltext
    )
    domain_store = CompositeDomainStore(
        manager=manager, preferred_pipeline=RetrievalPipeline.RECALL_GET_RANK
    )
    domain_store.bind_recallers([KeywordRecaller(manager, entity_store=entity_store)])
    manager.bind_domain_store(domain_store)
    llm = RecordingLLM(json.dumps({"rewritten": "alice coffee"}, ensure_ascii=False))
    parser = SimpleQueryParser(
        world.tokenizer,
        world.embedder,
        feature_extractor=KeywordFeatureExtractor(world.tokenizer),
        llm=llm,
        rewrite_enabled=True,
    )
    retriever = PipelineRetriever(
        parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        domain_store=domain_store,
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE,
        RetrievalQuery(
            text="她喜欢什么咖啡？",
            query_context=("用户：alice 喜欢咖啡。",),
            top_k=5,
        ),
    )

    ids = {item.unit_id for item in result.items}
    assert {"u1", "u2"} <= ids, "rewrite 命中 batch1 后实体扩展应带入关联候选"
    assert entity_store.calls == 1, "实体扩展应基于 batch1 metadata 反查一次"
    assert entity_store.requested_hashes == {entity_hash}
    assert llm.calls == 1, "entity expansion 不应触发第二次 rewrite"


@pytest.mark.parametrize("rewrite_enabled", [False, True])
def test_rewrite_fallback_and_off_rerank_sanitized_raw(rewrite_enabled) -> None:
    world = make_world()
    index_unit(world, make_unit("u1", "alice likes coffee"))
    index_unit(world, make_unit("u2", "她喜欢咖啡"))
    llm = RecordingLLM("not json")
    parser = SimpleQueryParser(
        world.tokenizer,
        world.embedder,
        feature_extractor=KeywordFeatureExtractor(world.tokenizer),
        llm=llm,
        rewrite_enabled=rewrite_enabled,
    )
    reranker = RecordingReranker()
    retriever = PipelineRetriever(
        parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        reranker,
        domain_store=_storage_for(
            world,
            [
                StaticRecaller(
                    [
                        ScoredUnit("u1", 1.0, RecallChannel.KEYWORD),
                        ScoredUnit("u2", 0.9, RecallChannel.KEYWORD),
                    ]
                )
            ],
        ),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE,
        RetrievalQuery(text="她喜欢什么咖啡？", top_k=2, rerank=True, with_trajectory=True),
    )

    assert reranker.queries == ["她喜欢什么咖啡？"]
    expected_status = "fallback" if rewrite_enabled else "off"
    rerank_step = [step for step in result.trajectory if step.stage == "rerank"][0]
    assert rerank_step.detail["rewrite"] == expected_status


@pytest.mark.parametrize(
    "pipeline",
    [
        RetrievalPipeline.RECALL_GET_RANK,
        RetrievalPipeline.RECALL_AND_GET_RANK,
        RetrievalPipeline.RETRIEVE,
    ],
)
def test_rewrite_no_intent_short_circuits_all_storage_pipelines(
    indexed_world, scope, pipeline
) -> None:
    llm = RecordingLLM('{"rewritten": null}')
    reranker = RecordingReranker()
    parser = SimpleQueryParser(
        indexed_world.tokenizer,
        indexed_world.embedder,
        feature_extractor=KeywordFeatureExtractor(indexed_world.tokenizer),
        llm=llm,
        rewrite_enabled=True,
    )
    retriever = PipelineRetriever(
        parser,
        RRFFuser(),
        indexed_world.discloser,
        indexed_world.unit_reader,
        reranker,
        domain_store=_BlockingDomainStore(pipeline),
    )

    result = retriever.retrieve(
        scope,
        RetrievalQuery(text="谢谢，明白了", top_k=5, with_trajectory=True),
    )

    assert result.items == []
    assert result.errors == []
    parse_step = next(step for step in result.trajectory if step.stage == "parse")
    assert parse_step.detail["rewrite"] == "no_intent"
    assert parse_step.detail["skipped"] == "no_retrieval_intent"
    assert llm.calls == 1
    assert reranker.queries == [], "no_intent 应在精排前短路"



def test_rewrite_fallback_end_to_end(indexed_world, scope) -> None:
    llm = RecordingLLM("not json")
    retriever = _rewrite_retriever(indexed_world, llm)

    result = retriever.retrieve(
        scope, RetrievalQuery(text="coffee", top_k=5, with_trajectory=True)
    )

    parse_step = [step for step in result.trajectory if step.stage == "parse"][0]
    assert "u1" in [item.unit_id for item in result.items], "改写失败应回退 raw query"
    assert llm.calls == 1, "改写失败时不应在 parser 内重试"
    assert parse_step.detail["rewrite"] == "fallback", "轨迹应记录 fallback"
    assert parse_step.detail["fallback_reason"] == "invalid_json", "轨迹应记录 fallback 原因"


def test_rewrite_off_default_end_to_end(indexed_world, scope) -> None:
    llm = RecordingLLM()
    retriever = _rewrite_retriever(indexed_world, llm, rewrite_enabled=False)

    result = retriever.retrieve(
        scope, RetrievalQuery(text="coffee", top_k=5, with_trajectory=True)
    )

    parse_step = [step for step in result.trajectory if step.stage == "parse"][0]
    assert "u1" in [item.unit_id for item in result.items], "默认链路应正常检索"
    assert llm.calls == 0, "rewrite 关闭时不应调用 LLM"
    assert parse_step.detail["rewrite"] == "off", "轨迹应记录 rewrite off"



def test_invalid_max_tokens_raises(indexed_world, scope) -> None:
    with pytest.raises(ValidationError):
        indexed_world.retriever.retrieve(
            scope,
            RetrievalQuery(
                text="coffee",
                disclosure=DisclosureLevel.ADAPTIVE,
                max_tokens=0,
            ),
        )


def test_excludes_superseded_end_to_end(indexed_world, scope, unit_factory, index_unit_fn) -> None:
    index_unit_fn(
        indexed_world, unit_factory("old", "coffee old", lifecycle=LifecycleState.SUPERSEDED)
    )

    result = indexed_world.retriever.retrieve(scope, RetrievalQuery(text="coffee", top_k=10))

    ids = {item.unit_id for item in result.items}
    assert "u1" in ids
    assert "old" not in ids


def test_include_archived_option(indexed_world, scope, unit_factory, index_unit_fn) -> None:
    index_unit_fn(
        indexed_world, unit_factory("arc", "coffee archived", lifecycle=LifecycleState.ARCHIVED)
    )

    default = indexed_world.retriever.retrieve(scope, RetrievalQuery(text="coffee", top_k=10))
    opened = indexed_world.retriever.retrieve(
        scope, RetrievalQuery(text="coffee", top_k=10, include_archived=True)
    )

    assert "arc" not in {item.unit_id for item in default.items}
    assert "arc" in {item.unit_id for item in opened.items}


def test_channels_override_skips_other_channels(indexed_world, scope) -> None:
    result = indexed_world.retriever.retrieve(
        scope,
        RetrievalQuery(
            text="coffee", top_k=5, channels=[RecallChannel.KEYWORD], with_trajectory=True
        ),
    )

    recalled = {step.channel for step in result.trajectory if step.stage == "recall"}
    assert recalled == {RecallChannel.KEYWORD}


def test_trajectory_records_stages_and_cost(indexed_world, scope) -> None:
    result = indexed_world.retriever.retrieve(
        scope, RetrievalQuery(text="coffee", top_k=5, with_trajectory=True)
    )

    stages = {step.stage for step in result.trajectory}
    assert "recheck" in stages
    fuse = [step for step in result.trajectory if step.stage == "fuse"][0]
    assert fuse.detail["strategy"] == "rrf"
    assert all(step.cost_ms >= 0.0 for step in result.trajectory)


def test_channel_failure_isolated(indexed_world, scope) -> None:
    retriever = PipelineRetriever(
        indexed_world.parser,
        RRFFuser(),
        indexed_world.discloser,
        indexed_world.unit_reader,
        domain_store=_storage_for(indexed_world, [FailingRecaller(), indexed_world.keyword]),
    )

    result = retriever.retrieve(scope, RetrievalQuery(text="coffee", top_k=5, with_trajectory=True))

    assert "u1" in [item.unit_id for item in result.items]
    degraded = [step for step in result.trajectory if step.detail.get("degraded")]
    assert degraded
    assert degraded[0].detail["degraded"] == "BackendError"


def test_recall_channels_run_in_parallel(scope) -> None:
    world = make_world()
    index_unit(world, make_unit("u1", "alice likes coffee"))
    index_unit(world, make_unit("u2", "bob likes tea"))
    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        domain_store=_storage_for(
            world,
            [
                SlowRecaller(RecallChannel.KEYWORD, "u1", 0.10),
                SlowRecaller(RecallChannel.VECTOR, "u2", 0.10),
            ],
        ),
    )

    t0 = perf_counter()
    result = retriever.retrieve(
        scope, RetrievalQuery(text="coffee tea", top_k=5, with_trajectory=True)
    )
    elapsed = perf_counter() - t0

    assert elapsed < 0.17
    assert {item.unit_id for item in result.items} == {"u1", "u2"}
    recall_steps = [step for step in result.trajectory if step.stage == "recall"]
    assert [step.channel for step in recall_steps] == [
        RecallChannel.KEYWORD,
        RecallChannel.VECTOR,
    ]


def test_rerank_toggle_per_call() -> None:
    world = make_world(rerank=True)
    index_unit(world, make_unit("u1", "alice likes coffee"))

    on = world.retriever.retrieve(
        DEFAULT_SCOPE, RetrievalQuery(text="coffee", top_k=5, with_trajectory=True)
    )
    off = world.retriever.retrieve(
        DEFAULT_SCOPE, RetrievalQuery(text="coffee", top_k=5, rerank=False, with_trajectory=True)
    )

    assert "rerank" in {step.stage for step in on.trajectory}
    assert "rerank" not in {step.stage for step in off.trajectory}


def test_rerank_filters_zero_score_candidates() -> None:
    world = make_world()
    index_unit(world, make_unit("hit", "coffee"))
    index_unit(world, make_unit("noise", "tea"))
    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        OverlapReranker(world.tokenizer),
        domain_store=_storage_for(
            world,
            [
                StaticRecaller(
                    [
                        ScoredUnit("hit", 1.0, RecallChannel.KEYWORD),
                        ScoredUnit("noise", 0.9, RecallChannel.KEYWORD),
                    ]
                )
            ],
        ),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE, RetrievalQuery(text="coffee", top_k=5, with_trajectory=True)
    )

    assert [item.unit_id for item in result.items] == ["hit"]
    threshold = [step for step in result.trajectory if step.stage == "threshold"][0]
    assert threshold.detail["dropped"] == "1"


def test_min_score_applies_when_reranked() -> None:
    world = make_world()
    for uid in ["u1", "u2", "u3"]:
        index_unit(world, make_unit(uid, f"{uid} candidate"))
    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        StaticReranker([0.9, 0.45, 0.1]),
        min_score=0.5,
        domain_store=_storage_for(
            world,
            [
                StaticRecaller(
                    [
                        ScoredUnit("u1", 1.0, RecallChannel.KEYWORD),
                        ScoredUnit("u2", 0.9, RecallChannel.KEYWORD),
                        ScoredUnit("u3", 0.8, RecallChannel.KEYWORD),
                    ]
                )
            ],
        ),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE, RetrievalQuery(text="candidate", top_k=3, with_trajectory=True)
    )

    assert [item.unit_id for item in result.items] == ["u1"], "精排后应按绝对阈值欠填"
    threshold = [step for step in result.trajectory if step.stage == "threshold"][0]
    assert threshold.detail["calibrated"] == "True"
    assert threshold.detail["passed"] == "1"


def test_min_score_skipped_when_rerank_disabled() -> None:
    world = make_world()
    for uid in ["u1", "u2"]:
        index_unit(world, make_unit(uid, f"{uid} candidate"))
    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        StaticReranker([0.01, 0.01]),
        min_score=0.4,
        domain_store=_storage_for(
            world,
            [
                StaticRecaller(
                    [
                        ScoredUnit("u1", 1.0, RecallChannel.KEYWORD),
                        ScoredUnit("u2", 0.9, RecallChannel.KEYWORD),
                    ]
                )
            ],
        ),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE,
        RetrievalQuery(text="candidate", top_k=2, rerank=False, with_trajectory=True),
    )

    assert [item.unit_id for item in result.items] == ["u1", "u2"]
    threshold = [step for step in result.trajectory if step.stage == "threshold"][0]
    assert threshold.detail["calibrated"] == "False"


def test_threshold_under_fills_below_top_k() -> None:
    world = make_world()
    for uid in ["u1", "u2", "u3"]:
        index_unit(world, make_unit(uid, f"{uid} candidate"))
    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        StaticReranker([0.95, 0.7, 0.2]),
        min_score_ratio=0.8,
        domain_store=_storage_for(
            world,
            [
                StaticRecaller(
                    [
                        ScoredUnit("u1", 1.0, RecallChannel.KEYWORD),
                        ScoredUnit("u2", 0.9, RecallChannel.KEYWORD),
                        ScoredUnit("u3", 0.8, RecallChannel.KEYWORD),
                    ]
                )
            ],
        ),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE, RetrievalQuery(text="candidate", top_k=3, with_trajectory=True)
    )

    assert [item.unit_id for item in result.items] == ["u1"]
    threshold = [step for step in result.trajectory if step.stage == "threshold"][0]
    assert threshold.detail["dropped"] == "2"


def test_budget_expands_to_top_k() -> None:
    # rerank_max 小于 top_k 时，精排预算自动扩展到 top_k，避免静默欠召。
    world = make_world()
    candidates = []
    for index in range(1, 5):
        uid = f"u{index}"
        index_unit(world, make_unit(uid, f"{uid} candidate"))
        candidates.append(ScoredUnit(uid, 1.0, RecallChannel.KEYWORD))
    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        over_fetch_factor=1,
        over_fetch_floor=1,
        rerank_max=2,
        domain_store=_storage_for(world, [StaticRecaller(candidates)]),
    )

    result = retriever.retrieve(DEFAULT_SCOPE, RetrievalQuery(text="candidate", top_k=4))

    assert [item.unit_id for item in result.items] == ["u1", "u2", "u3", "u4"]


def test_over_fetch_recall_width() -> None:
    # 每路召回量 = max(top_k*factor, floor)，撒宽网喂融合。
    world = make_world()
    candidates = []
    for index in range(1, 7):
        uid = f"u{index}"
        index_unit(world, make_unit(uid, f"{uid} candidate"))
        candidates.append(ScoredUnit(uid, 1.0, RecallChannel.KEYWORD))

    factor_driven = StaticRecaller(candidates)
    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        over_fetch_factor=3,
        over_fetch_floor=1,
        domain_store=_storage_for(world, [factor_driven]),
    )
    result = retriever.retrieve(DEFAULT_SCOPE, RetrievalQuery(text="candidate", top_k=2))
    assert factor_driven.calls == [6], "factor 主导：max(2*3, 1) = 6"
    assert [item.unit_id for item in result.items] == ["u1", "u2"]

    floor_driven = StaticRecaller(candidates)
    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        over_fetch_factor=1,
        over_fetch_floor=5,
        domain_store=_storage_for(world, [floor_driven]),
    )
    retriever.retrieve(DEFAULT_SCOPE, RetrievalQuery(text="candidate", top_k=2))
    assert floor_driven.calls == [5], "floor 主导：max(2*1, 5) = 5"


def test_recall_max_caps_recall_k() -> None:
    # 超大 top_k 经 factor 放大后被 recall_max 硬上限封顶，保护后端。
    world = make_world()
    recaller = StaticRecaller([])
    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        over_fetch_factor=4,
        over_fetch_floor=60,
        recall_max=100,
        domain_store=_storage_for(world, [recaller]),
    )

    retriever.retrieve(DEFAULT_SCOPE, RetrievalQuery(text="candidate", top_k=50))

    # max(50*4, 60) = 200，被 recall_max=100 封顶。
    assert recaller.calls == [100], "recall_k 应被 recall_max 硬上限封顶"


def test_direct_constructor_default_recall_max_caps_recall_k() -> None:
    # 直接构造也应使用出厂默认 recall_max=100，避免绕过工厂后后端召回压力失控。
    world = make_world()
    recaller = StaticRecaller([])
    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        domain_store=_storage_for(world, [recaller]),
    )

    retriever.retrieve(DEFAULT_SCOPE, RetrievalQuery(text="candidate", top_k=50))

    assert recaller.calls == [100], "直接构造默认值应与工厂出厂默认 recall_max=100 一致"


def test_retrieval_over_fetch_read_from_config() -> None:
    candidates = [
        ScoredUnit(f"u{index}", 1.0, RecallChannel.KEYWORD)
        for index in range(1, 12)
    ]
    recaller = StaticRecaller(candidates)

    def build_recording_recaller(_config):
        return recaller

    RecallerProducer.register("recording_config_test")(build_recording_recaller)

    raw = default_config_dict()
    raw["globals"]["graph_enabled"] = False
    raw["globals"]["vector_enabled"] = False
    # recaller 选择键归数据面：覆盖 domain_stores.default 的 keyword_recaller 装配。
    raw["store_manager"]["default"]["params"]["domain_stores"]["default"][
        "keyword_recaller"
    ] = {"target": "recording_config_test"}
    params = raw["retriever"]["default"]["params"]
    params["over_fetch_factor"] = 3
    params["over_fetch_floor"] = 7
    params["recall_max"] = 11
    params["rerank_max"] = 9
    ctx = AssemblyContext.from_dict(raw)

    register_plugins()
    register_backends()
    register_operators()
    Factory.reset_all()
    try:
        retriever = RetrieverProducer.build_named("default", ctx)
        kv = KvProducer.build_named("default", ctx)
        for candidate in candidates:
            kv.insert(
                DEFAULT_SCOPE,
                memory_key(candidate.unit_id),
                dumps(make_unit(candidate.unit_id, f"{candidate.unit_id} candidate")),
            )
        result = retriever.retrieve(
            DEFAULT_SCOPE,
            RetrievalQuery(text="candidate", top_k=4, with_trajectory=True),
        )
    finally:
        Factory.reset_all()

    assert isinstance(retriever, PipelineRetriever)
    assert recaller.calls == [11], "max(4*3, 7)=12，应被 recall_max=11 封顶"
    recheck = [step for step in result.trajectory if step.stage == "recheck"][0]
    assert recheck.candidate_count == 9, "rerank_max=9 应控制进入 recheck 的预算"


def test_configured_calibrated_threshold_active() -> None:
    # 校准路径（走了 rerank）配置相对阈值 0.6 时按比例裁剪，而不是只保留正分门。
    # 出厂默认已改为 0.0（见 test_direct_constructor_threshold_off_by_default），
    # 故此处显式传参——本用例锁的是阈值机制，不是某个默认值。
    world = make_world()
    for uid in ["u1", "u2"]:
        index_unit(world, make_unit(uid, f"{uid} candidate"))
    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        StaticReranker([0.95, 0.2]),
        min_score_ratio=0.6,
        domain_store=_storage_for(
            world,
            [
                StaticRecaller(
                    [
                        ScoredUnit("u1", 1.0, RecallChannel.KEYWORD),
                        ScoredUnit("u2", 0.9, RecallChannel.KEYWORD),
                    ]
                )
            ],
        ),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE, RetrievalQuery(text="candidate", top_k=2, with_trajectory=True)
    )

    assert [item.unit_id for item in result.items] == ["u1"], "低于 0.6×最高分的候选应被裁剪"
    threshold = [step for step in result.trajectory if step.stage == "threshold"][0]
    assert threshold.detail["calibrated"] == "True"
    assert threshold.detail["min_score_ratio"] == "0.6"
    assert threshold.detail["dropped"] == "1"


def test_configured_uncalibrated_threshold_active() -> None:
    # 未精排路径按 min_score_ratio_uncalibrated 走较松的相对阈值（此处配 0.3）。
    world = make_world()
    candidates = []
    for index in range(1, 5):
        uid = f"u{index}"
        index_unit(world, make_unit(uid, f"{uid} candidate"))
        candidates.append(ScoredUnit(uid, 1.0, RecallChannel.KEYWORD))
    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(k=0),
        world.discloser,
        world.unit_reader,
        min_score_ratio_uncalibrated=0.3,
        domain_store=_storage_for(world, [StaticRecaller(candidates)]),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE,
        RetrievalQuery(text="candidate", top_k=4, rerank=False, with_trajectory=True),
    )

    assert [item.unit_id for item in result.items] == ["u1", "u2", "u3"]
    threshold = [step for step in result.trajectory if step.stage == "threshold"][0]
    assert threshold.detail["calibrated"] == "False"
    assert threshold.detail["min_score_ratio"] == "0.3"
    assert threshold.detail["dropped"] == "1"


def test_direct_constructor_threshold_off_by_default() -> None:
    # 直接构造的出厂默认：校准/未校准两路相对阈值均为 0，不按比例裁剪。
    # 锁定默认值本身——与上面两个显式配置用例互补。
    world = make_world()
    candidates = []
    for index in range(1, 5):
        uid = f"u{index}"
        index_unit(world, make_unit(uid, f"{uid} candidate"))
        candidates.append(ScoredUnit(uid, 1.0, RecallChannel.KEYWORD))
    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(k=0),
        world.discloser,
        world.unit_reader,
        domain_store=_storage_for(world, [StaticRecaller(candidates)]),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE,
        RetrievalQuery(text="candidate", top_k=4, rerank=False, with_trajectory=True),
    )

    assert [item.unit_id for item in result.items] == ["u1", "u2", "u3", "u4"]
    threshold = [step for step in result.trajectory if step.stage == "threshold"][0]
    assert threshold.detail["min_score_ratio"] == "0", "出厂默认相对阈值应为 0"
    assert threshold.detail["dropped"] == "0"


def test_configured_threshold_active_end_to_end() -> None:
    # 生产装配 + 显式开启相对阈值（ratio 0.6）的端到端行为：低于最高分 60% 的候选
    # 被裁剪，相关结果不被清空。补齐「测试构造走阈值全关、生产装配走阈值开」的
    # 覆盖缺口。出厂默认已改为 0.0（见 test_default_config_threshold_off_end_to_end），
    # 故此处显式配置——本用例锁的是阈值机制本身，不是某个默认值。
    raw = default_config_dict()
    raw["globals"]["graph_enabled"] = False
    raw["retriever"]["default"]["params"]["min_score_ratio"] = 0.6
    ctx = AssemblyContext.from_dict(raw)

    register_plugins()
    register_backends()
    register_operators()
    Factory.reset_all()
    try:
        retriever = RetrieverProducer.build_named("default", ctx)
        # 经各 Producer 取与 retriever 共享的同一批 store/embedder 实例做写侧索引。
        stack = SimpleNamespace(
            kv=KvProducer.build_named("default", ctx),
            vector=VectorProducer.build_named("default", ctx),
            fulltext=FulltextProducer.build_named("default", ctx),
            embedder=EmbedderProducer.build_named("default", ctx),
        )
        index_unit(stack, make_unit("u1", "alice likes coffee"))
        index_unit(stack, make_unit("u2", "bob drinks coffee"))

        result = retriever.retrieve(
            DEFAULT_SCOPE,
            RetrievalQuery(text="alice coffee", top_k=10, with_trajectory=True),
        )
    finally:
        Factory.reset_all()

    # overlap 精排分：u1 命中 2/3 查询词、u2 命中 1/3 → 0.6 ratio 裁掉 u2、保留 u1。
    assert [item.unit_id for item in result.items] == ["u1"], "阈值应裁剪低分候选且不清空结果"
    threshold = [step for step in result.trajectory if step.stage == "threshold"][0]
    assert threshold.detail["calibrated"] == "True", "默认装配 rerank 恒开应走校准路径"
    assert threshold.detail["min_score_ratio"] == "0.6", "显式配置的相对阈值应生效"
    assert threshold.detail["dropped"] == "1", "低于比例线的候选应被裁剪"


def test_default_config_threshold_off_end_to_end() -> None:
    # 出厂默认 min_score_ratio=0.0：相对阈值不裁剪，弱相关候选保留交由调用方 top_k
    # 决定。相对阈值会随融合分布变化误杀尾部候选（分层召回下尤甚——有无 layers
    # 属索引覆盖差异而非相关性差异），故默认关闭，需要时按场景显式开启。
    raw = default_config_dict()
    raw["globals"]["graph_enabled"] = False
    ctx = AssemblyContext.from_dict(raw)

    register_plugins()
    register_backends()
    register_operators()
    Factory.reset_all()
    try:
        retriever = RetrieverProducer.build_named("default", ctx)
        stack = SimpleNamespace(
            kv=KvProducer.build_named("default", ctx),
            vector=VectorProducer.build_named("default", ctx),
            fulltext=FulltextProducer.build_named("default", ctx),
            embedder=EmbedderProducer.build_named("default", ctx),
        )
        index_unit(stack, make_unit("u1", "alice likes coffee"))
        index_unit(stack, make_unit("u2", "bob drinks coffee"))

        result = retriever.retrieve(
            DEFAULT_SCOPE,
            RetrievalQuery(text="alice coffee", top_k=10, with_trajectory=True),
        )
    finally:
        Factory.reset_all()

    assert [item.unit_id for item in result.items] == ["u1", "u2"], "默认不应按比例裁剪"
    threshold = [step for step in result.trajectory if step.stage == "threshold"][0]
    assert threshold.detail["min_score_ratio"] == "0", "出厂默认相对阈值应为 0"
    assert threshold.detail["dropped"] == "0"


def test_rerank_requested_without_reranker_records_skip() -> None:
    # 显式要求精排但装配未注入 reranker：降级须在轨迹可见，阈值走未校准路径。
    world = make_world()
    index_unit(world, make_unit("u1", "coffee beans"))
    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        None,
        domain_store=_storage_for(world, [world.keyword]),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE, RetrievalQuery(text="coffee", rerank=True, with_trajectory=True)
    )

    rerank_steps = [step for step in result.trajectory if step.stage == "rerank"]
    assert rerank_steps, "请求精排但无 reranker 时应记录 rerank 轨迹步"
    assert rerank_steps[0].detail["skipped"] == "no_reranker_configured"
    threshold = [step for step in result.trajectory if step.stage == "threshold"][0]
    assert threshold.detail["calibrated"] == "False", "无 reranker 时阈值应走未校准路径"


def test_recall_max_below_floor_warns(monkeypatch) -> None:
    # recall_max 压过 over_fetch_floor 属于矛盾配置：上限赢，但装配期必须告警可见。
    # 直接桩掉模块 logger.warning——不依赖全局日志传播配置（setup_logging 会关 propagate）。
    import jiuwen_memory.retrieval.retriever_impl.pipeline_retriever as pr_module

    warnings: list[str] = []
    monkeypatch.setattr(
        pr_module.logger, "warning", lambda msg, *args: warnings.append(msg % args)
    )
    world = make_world()

    PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        over_fetch_floor=60,
        recall_max=30,
        # 构造期告警测试：不触发召回，数据面给最小可用实例即可。
        domain_store=CompositeDomainStore(
            manager=CompositeStoreManager(),
            preferred_pipeline=RetrievalPipeline.RECALL_GET_RANK,
        ),
    )

    assert warnings, "recall_max < over_fetch_floor 应产生装配期告警"
    assert "recall_max" in warnings[0], "告警文案应指明 recall_max 压过下限"


def test_adaptive_disclosure_records_actual_levels_in_trajectory() -> None:
    world = make_world()
    index_unit(
        world,
        make_unit("u1", "packages/foo package manager is pnpm. dependency installs use pnpm."),
    )
    index_unit(
        world,
        make_unit("u2", "root workspace package manager is npm. dependency installs use npm."),
    )
    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(),
        StructuredDiscloser(),
        world.unit_reader,
        domain_store=_storage_for(
            world,
            [
                StaticRecaller(
                    [
                        ScoredUnit("u1", 1.0, RecallChannel.KEYWORD),
                        ScoredUnit("u2", 1.0, RecallChannel.KEYWORD),
                    ]
                )
            ],
        ),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE,
        RetrievalQuery(
            text="package manager",
            top_k=2,
            disclosure=DisclosureLevel.ADAPTIVE,
            max_tokens=1000,
            with_trajectory=True,
        ),
    )

    assert [item.level for item in result.items] == [DisclosureLevel.L1, DisclosureLevel.L1]
    disclose = [step for step in result.trajectory if step.stage == "disclose"][0]
    assert disclose.detail["mode"] == "adaptive"
    assert disclose.detail["max_tokens"] == "1000"
    assert disclose.detail["levels"] == "l1,l1"
    assert int(disclose.detail["estimated_tokens"]) > 0


def test_weighted_rrf_and_structured_discloser_run_in_pipeline() -> None:
    world = make_world()
    index_unit(
        world,
        make_unit(
            "keyword_hit",
            "packages/foo package manager is pnpm. dependency installs must run there.",
        ),
    )
    index_unit(
        world,
        make_unit(
            "vector_hit",
            "root workspace package manager is npm. dependency installs run from root.",
        ),
    )
    retriever = PipelineRetriever(
        world.parser,
        WeightedRRFFuser(
            k=0,
            channel_weights={RecallChannel.KEYWORD: 2.0, RecallChannel.VECTOR: 1.0},
        ),
        StructuredDiscloser(),
        world.unit_reader,
        domain_store=_storage_for(
            world,
            [
                StaticRecaller(
                    [ScoredUnit("keyword_hit", 0.3, RecallChannel.KEYWORD)],
                    RecallChannel.KEYWORD,
                ),
                StaticRecaller(
                    [ScoredUnit("vector_hit", 0.99, RecallChannel.VECTOR)],
                    RecallChannel.VECTOR,
                ),
            ],
        ),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE,
        RetrievalQuery(
            text="package manager pnpm",
            top_k=2,
            disclosure=DisclosureLevel.L1,
            with_trajectory=True,
        ),
    )

    assert [item.unit_id for item in result.items] == ["keyword_hit", "vector_hit"]
    fuse = [step for step in result.trajectory if step.stage == "fuse"][0]
    assert fuse.detail == {
        "strategy": "weighted_rrf",
        "rrf_k": "0",
        "channel_weights": "keyword=2,vector=1",
    }
    top = result.items[0]
    # 三层都填：abstract(L0) 含 [summary]/[why]，overview(L1) 含 [evidence]
    assert "[summary] packages/foo package manager is pnpm." in top.abstract
    assert "[why] keyword(rank=1,score=0.3,weight=2,contribution=2)" in top.abstract
    assert "[evidence] packages/foo package manager is pnpm." in top.overview


def test_user_tag_filter_applied_end_to_end(
    indexed_world, scope, unit_factory, index_unit_fn
) -> None:
    """调用方 filters 后置生效：Store 忽略下推时，检索层读真源兜底过滤（G2）。"""
    index_unit_fn(indexed_world, unit_factory("w", "coffee work note", tags=["work"]))

    result = indexed_world.retriever.retrieve(
        scope,
        RetrievalQuery(
            text="coffee",
            top_k=10,
            filters=[FilterClause("tags", FilterOp.CONTAINS, "work")],
        ),
    )

    ids = {item.unit_id for item in result.items}
    assert "w" in ids  # 命中且带 work 标签
    assert "u1" not in ids  # 命中 coffee 但无 work 标签 → 被后置过滤剔除


def test_default_config_attaches_l0_l1_recallers() -> None:
    """默认 config（无 globals.layers_index_enabled）下，pipeline 默认接入 L0/L1 recaller。

    回归 #5：构建侧默认 true、召回侧原默认 false → 默认态下分层索引被建却不被查。
    对齐后召回侧默认 true，默认 config 应挂上 keyword/vector 的 l0/l1 recaller，
    且 defaults 已配 layers_l0/l1 具名 store → recaller 拿到非 None store。
    """
    raw = default_config_dict()
    # 不设 globals.layers_index_enabled —— 验证默认值对齐（应默认 true）
    raw["globals"].pop("layers_index_enabled", None)
    ctx = AssemblyContext.from_dict(raw)

    register_plugins()
    register_backends()
    register_operators()
    Factory.reset_all()
    try:
        retriever = RetrieverProducer.build_named("default", ctx)
        assert isinstance(retriever, PipelineRetriever)
        storage = retriever.storage
        assert isinstance(storage, CompositeDomainStore)

        # (channel, layer) 联合 key——keyword/vector 各 l0/l1，共四路
        by_key = {
            (r.channel().value, r.layer): r
            for r in storage.recallers
            if isinstance(r, (KeywordRecaller, VectorRecaller))
        }
        # 默认接入四路分层 recaller（keyword+vector 各 l0/l1）
        assert ("keyword", "l0") in by_key
        assert ("keyword", "l1") in by_key
        assert ("vector", "l0") in by_key
        assert ("vector", "l1") in by_key

        def _store_of(r):
            # KeywordRecaller.fulltext_store / VectorRecaller.vector_store
            return getattr(r, "fulltext_store", None) or getattr(r, "vector_store", None)

        # defaults 已配 layers_l0/l1 具名 store → store 非空（非降级）
        for key, r in by_key.items():
            assert _store_of(r) is not None, f"{key} recaller 未注入分层 store"
    finally:
        Factory.reset_all()


# -- 次级排序（retrieval 次级排序 F11）：threshold 之后、top_k 之前 ------------------------ #


class _ExplodingScorer(SecondaryScorer):
    def operator_type(self) -> RetrievalOperatorType:
        return RetrievalOperatorType.SECONDARY_SCORER

    def health(self) -> None:
        return None

    def explain(self) -> dict[str, str]:
        return {"strategy": "exploding"}

    def score(self, query, candidates, *, calibrated):
        raise RuntimeError("boom")


class _MinimalScorer(SecondaryScorer):
    """按契约只实现 score：不定义 explain，也不定义 score_with_detail。"""

    def operator_type(self) -> RetrievalOperatorType:
        return RetrievalOperatorType.SECONDARY_SCORER

    def health(self) -> None:
        return None

    def score(self, query, candidates, *, calibrated):
        return list(reversed(candidates))


class _ExplainExplodingScorer(_MinimalScorer):
    def explain(self) -> dict[str, str]:
        raise RuntimeError("explain boom")


def _secondary_world(importances: dict[str, str]):
    world = make_world()
    now = datetime.now(UTC)
    for uid, importance in importances.items():
        unit = make_unit(uid, f"{uid} candidate")
        unit.system_metadata["importance"] = importance
        unit.temporal.t_ingest = now
        index_unit(world, unit)
    recaller = StaticRecaller(
        [
            ScoredUnit(uid, 1.0 - index / 10.0, RecallChannel.KEYWORD)
            for index, uid in enumerate(importances)
        ]
    )
    return world, _storage_for(world, [recaller])


def _secondary_retriever(world, domain_store, scores, **kwargs) -> PipelineRetriever:
    return PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        StaticReranker(scores),
        domain_store=domain_store,
        **kwargs,
    )


def test_secondary_rank_trajectory_recorded() -> None:
    world, domain = _secondary_world({"u1": "0.1", "u2": "0.9"})
    retriever = _secondary_retriever(
        world, domain, [0.9, 0.88],
        secondary_rank_enabled=True, secondary_scorer=DefaultSecondaryScorer(),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE, RetrievalQuery(text="candidate", top_k=5, with_trajectory=True)
    )

    stages = [step.stage for step in result.trajectory]
    assert stages.index("threshold") < stages.index("secondary_rank") < stages.index("disclose")
    detail = [s for s in result.trajectory if s.stage == "secondary_rank"][0].detail
    assert detail["enabled"] == "true"
    assert detail["calibrated"] == "true"
    assert detail["strategy"] == "band_tiebreak"
    for key in ("band_count", "reordered", "max_band_size", "score_band",
                "importance_weight", "recency_weight", "recency_tau_days"):
        assert key in detail, key
    assert [item.unit_id for item in result.items] == ["u2", "u1"]


def test_secondary_rank_after_threshold_before_topk() -> None:
    world, domain = _secondary_world({"u1": "0.1", "u2": "0.5", "u3": "0.9", "u4": "1.0"})
    retriever = _secondary_retriever(
        world, domain, [0.9, 0.88, 0.86, 0.3],
        min_score=0.5,
        secondary_rank_enabled=True, secondary_scorer=DefaultSecondaryScorer(),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE, RetrievalQuery(text="candidate", top_k=2, with_trajectory=True)
    )

    # u4 重要度最高但被阈值砍掉，不得复活；同带 u1..u3 先按次要键重排再截 top_k=2。
    assert [item.unit_id for item in result.items] == ["u3", "u2"]


def test_secondary_rank_disabled_keeps_order_and_records_skip() -> None:
    world, domain = _secondary_world({"u1": "0.1", "u2": "0.9"})
    retriever = _secondary_retriever(world, domain, [0.9, 0.88])

    result = retriever.retrieve(
        DEFAULT_SCOPE, RetrievalQuery(text="candidate", top_k=5, with_trajectory=True)
    )

    assert [item.unit_id for item in result.items] == ["u1", "u2"]
    detail = [s for s in result.trajectory if s.stage == "secondary_rank"][0].detail
    assert detail == {"enabled": "false", "skipped": "disabled"}


def test_secondary_rank_skipped_on_uncalibrated_path() -> None:
    world, domain = _secondary_world({"u1": "0.1", "u2": "0.9"})
    retriever = _secondary_retriever(
        world, domain, [0.9, 0.88],
        secondary_rank_enabled=True, secondary_scorer=DefaultSecondaryScorer(),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE,
        RetrievalQuery(text="candidate", top_k=5, rerank=False, with_trajectory=True),
    )

    assert [item.unit_id for item in result.items] == ["u1", "u2"]
    detail = [s for s in result.trajectory if s.stage == "secondary_rank"][0].detail
    assert detail == {
        "enabled": "true",
        "calibrated": "false",
        **DefaultSecondaryScorer().explain(),
        "skipped": "uncalibrated",
    }


def test_secondary_rank_uncalibrated_gated_by_orchestrator() -> None:
    # _MinimalScorer 不看 calibrated、总是反转：未精排路径由编排层门控，算子不被调用。
    world, domain = _secondary_world({"u1": "0.1", "u2": "0.9"})
    retriever = _secondary_retriever(
        world, domain, [0.9, 0.88],
        secondary_rank_enabled=True, secondary_scorer=_MinimalScorer(),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE,
        RetrievalQuery(text="candidate", top_k=5, rerank=False, with_trajectory=True),
    )

    assert [item.unit_id for item in result.items] == ["u1", "u2"]
    detail = [s for s in result.trajectory if s.stage == "secondary_rank"][0].detail
    assert detail == {"enabled": "true", "calibrated": "false", "skipped": "uncalibrated"}


def test_secondary_scorer_exception_falls_back_to_original_order() -> None:
    world, domain = _secondary_world({"u1": "0.1", "u2": "0.9"})
    retriever = _secondary_retriever(
        world, domain, [0.9, 0.88],
        secondary_rank_enabled=True, secondary_scorer=_ExplodingScorer(),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE, RetrievalQuery(text="candidate", top_k=5, with_trajectory=True)
    )

    assert [item.unit_id for item in result.items] == ["u1", "u2"]
    detail = [s for s in result.trajectory if s.stage == "secondary_rank"][0].detail
    assert "error" in detail


def test_secondary_rank_minimal_scorer_only_implements_score() -> None:
    world, domain = _secondary_world({"u1": "0.1", "u2": "0.9"})
    retriever = _secondary_retriever(
        world, domain, [0.9, 0.88],
        secondary_rank_enabled=True, secondary_scorer=_MinimalScorer(),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE, RetrievalQuery(text="candidate", top_k=5, with_trajectory=True)
    )

    assert [item.unit_id for item in result.items] == ["u2", "u1"]
    detail = [s for s in result.trajectory if s.stage == "secondary_rank"][0].detail
    assert detail == {"enabled": "true", "calibrated": "true"}


def test_secondary_scorer_explain_exception_falls_back_to_original_order() -> None:
    world, domain = _secondary_world({"u1": "0.1", "u2": "0.9"})
    retriever = _secondary_retriever(
        world, domain, [0.9, 0.88],
        secondary_rank_enabled=True, secondary_scorer=_ExplainExplodingScorer(),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE, RetrievalQuery(text="candidate", top_k=5, with_trajectory=True)
    )

    assert [item.unit_id for item in result.items] == ["u1", "u2"]
    detail = [s for s in result.trajectory if s.stage == "secondary_rank"][0].detail
    assert "explain boom" in detail["error"]


def test_secondary_rank_enabled_requires_scorer() -> None:
    world, domain = _secondary_world({"u1": "0.1"})
    with pytest.raises(ValidationError):
        _secondary_retriever(world, domain, [0.9], secondary_rank_enabled=True)


@pytest.mark.parametrize("enabled", [True, "true"])
def test_secondary_rank_assembled_from_config(enabled) -> None:
    # pylint: disable=protected-access
    raw = default_config_dict()
    raw["retriever"]["default"]["params"]["secondary_rank_enabled"] = enabled
    ctx = AssemblyContext.from_dict(raw)
    register_plugins()
    register_backends()
    register_operators()
    Factory.reset_all()
    try:
        retriever = RetrieverProducer.build_named("default", ctx)
    finally:
        Factory.reset_all()

    assert isinstance(retriever._secondary_scorer, DefaultSecondaryScorer)
    assert retriever._secondary_rank_enabled is True


class _ResolvingReranker(Reranker):
    """resolve 覆写桩：按预置 keep 下标返回子序列（去重/冲突消解装配注入验证）。"""

    def __init__(self, keep_indices: list[int]) -> None:
        self.keep_indices = keep_indices

    def plugin_type(self) -> PluginType:
        return PluginType.RERANKER

    def health(self) -> None:
        return None

    def rerank(self, query: str, units: list[MemoryUnit]) -> list[float]:
        return [1.0 for _ in units]

    def resolve(
        self, query: str, units: list[MemoryUnit], scores: list[float] | None = None
    ) -> RerankResolution:
        return RerankResolution(
            kept_indices=self.keep_indices,
            duplicates=[],
            conflict_dropped=[i for i in range(len(units)) if i not in self.keep_indices],
        )


class _FailingResolveReranker(Reranker):
    """resolve 抛异常的桩：验证降级回原候选 + 轨迹 degraded。"""

    def plugin_type(self) -> PluginType:
        return PluginType.RERANKER

    def health(self) -> None:
        return None

    def rerank(self, query: str, units: list[MemoryUnit]) -> list[float]:
        return [1.0 for _ in units]

    def resolve(
        self, query: str, units: list[MemoryUnit], scores: list[float] | None = None
    ) -> RerankResolution:
        raise RuntimeError("resolve boom")


def _resolve_world(reranker: Reranker) -> tuple[PipelineRetriever, CompositeDomainStore]:
    world = make_world()
    index_unit(world, make_unit("u1", "alice likes coffee"))
    index_unit(world, make_unit("u2", "bob likes tea"))
    parser = SimpleQueryParser(
        world.tokenizer,
        world.embedder,
        feature_extractor=KeywordFeatureExtractor(world.tokenizer),
    )
    domain = _storage_for(
        world,
        [
            StaticRecaller(
                [
                    ScoredUnit("u1", 1.0, RecallChannel.KEYWORD),
                    ScoredUnit("u2", 0.9, RecallChannel.KEYWORD),
                ]
            )
        ],
    )
    retriever = PipelineRetriever(
        parser, RRFFuser(), world.discloser, world.unit_reader, reranker, domain_store=domain
    )
    return retriever, domain


def test_resolve_injected_keeps_subsequence() -> None:
    """resolve 装配注入：轨迹含 resolve 步，结果为处理后子序列。"""
    retriever, _ = _resolve_world(_ResolvingReranker(keep_indices=[1]))

    result = retriever.retrieve(
        DEFAULT_SCOPE,
        RetrievalQuery(text="coffee", top_k=5, rerank=True, with_trajectory=True),
    )

    resolve_steps = [step for step in result.trajectory if step.stage == "resolve"]
    assert resolve_steps, "resolve 注入后应记录 resolve 轨迹步"
    assert resolve_steps[0].detail["out"] == "1"
    assert [item.unit_id for item in result.items] == ["u2"]


def test_resolve_not_injected_is_noop_keep_all() -> None:
    """未覆写 resolve 的普通 reranker：resolve 步记录但保持全保留（duplicates=0）。"""
    retriever, _ = _resolve_world(RecordingReranker())

    result = retriever.retrieve(
        DEFAULT_SCOPE,
        RetrievalQuery(text="coffee", top_k=5, rerank=True, with_trajectory=True),
    )

    resolve_steps = [step for step in result.trajectory if step.stage == "resolve"]
    assert resolve_steps, "普通 reranker 也统一调 resolve（默认 keep_all）"
    assert resolve_steps[0].detail["out"] == "2"
    assert resolve_steps[0].detail["duplicates"] == "0"
    assert sorted(item.unit_id for item in result.items) == ["u1", "u2"]


def test_resolve_failure_degrades_to_original_candidates() -> None:
    """resolve 实现抛异常：降级回原候选，轨迹 detail 含 degraded。"""
    retriever, _ = _resolve_world(_FailingResolveReranker())

    result = retriever.retrieve(
        DEFAULT_SCOPE,
        RetrievalQuery(text="coffee", top_k=5, rerank=True, with_trajectory=True),
    )

    resolve_steps = [step for step in result.trajectory if step.stage == "resolve"]
    assert resolve_steps, "resolve 失败也应记录轨迹步"
    assert resolve_steps[0].detail["skipped"] == "degraded"
    assert sorted(item.unit_id for item in result.items) == ["u1", "u2"]


# =========================================================================== #
# ContentPacker（retrieval F14：Top-K 后置筛选与压缩算子）
# =========================================================================== #


class _MinimalKeepFirstPacker(ContentPacker):
    def operator_type(self) -> RetrievalOperatorType:
        return RetrievalOperatorType.CONTENT_PACKER

    def health(self) -> None:
        return None

    def pack(self, query: ParsedQuery, candidates: list):
        return candidates[:1]


class _ExplodingPacker(ContentPacker):
    def operator_type(self) -> RetrievalOperatorType:
        return RetrievalOperatorType.CONTENT_PACKER

    def health(self) -> None:
        return None

    def pack(self, query: ParsedQuery, candidates: list):
        raise RuntimeError("pack boom")


class _ForgedUnitPacker(ContentPacker):
    def operator_type(self) -> RetrievalOperatorType:
        return RetrievalOperatorType.CONTENT_PACKER

    def health(self) -> None:
        return None

    def pack(self, query: ParsedQuery, candidates: list):
        forged = make_unit("forged-id", "forged content")
        return [replace(candidates[0], unit=forged)]


class _InflatingDuplicatePacker(ContentPacker):
    """把末条候选膨胀为 3 份，用于验证输入已有重复 id 时的多重集子集守卫。"""

    def operator_type(self) -> RetrievalOperatorType:
        return RetrievalOperatorType.CONTENT_PACKER

    def health(self) -> None:
        return None

    def pack(self, query: ParsedQuery, candidates: list):
        last = candidates[-1]
        return [last, last, last]


class _DuplicateEmittingFuser(Fuser):
    """模拟自定义 Fuser 产出含重复 unit_id 的候选，走公开 retrieve 验证守卫。"""

    def operator_type(self) -> RetrievalOperatorType:
        return RetrievalOperatorType.FUSER

    def health(self) -> None:
        return None

    def fuse(self, query: ParsedQuery, candidates: list):
        flat = [cand for batch in candidates for cand in batch]
        return [flat[0], flat[0], flat[1]]


def _content_pack_world(texts: dict[str, str]):
    world = make_world()
    event_day = datetime(2023, 5, 7, 10, 0, tzinfo=UTC)
    for uid, text in texts.items():
        unit = make_unit(uid, text)
        unit.temporal.t_event = event_day
        index_unit(world, unit)
    recaller = StaticRecaller(
        [
            ScoredUnit(uid, 1.0 - idx / (len(texts) + 1), RecallChannel.KEYWORD)
            for idx, uid in enumerate(texts)
        ]
    )
    return world, _storage_for(world, [recaller])


def test_content_pack_after_topk_shapes_per_unit_items_and_records_trajectory() -> None:
    texts = {
        "u1": "On 2023-05-07, The user adopted a golden retriever named Max.",
        "u2": "The assistant suggested a Saturday puppy training class.",
        "u3": "The user's sister works as an assistant manager in Denver.",
    }
    world, domain = _content_pack_world(texts)
    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        domain_store=domain,
        content_pack_enabled=True,
        content_packer=AdaptiveContentPacker(budget_ratio=1.0),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE,
        RetrievalQuery(
            text="golden retriever Max",
            top_k=2,
            disclosure=DisclosureLevel.L2,
            with_trajectory=True,
        ),
    )

    stages = [step.stage for step in result.trajectory]
    assert stages.index("secondary_rank") < stages.index("content_pack") < stages.index("disclose")
    pack_step = next(step for step in result.trajectory if step.stage == "content_pack")
    assert pack_step.detail.get("strategy") == PackStrategy.ROLE_COMPACT.value
    assert pack_step.detail.get("in") == "2"
    assert [item.unit_id for item in result.items] == ["u1", "u2"]
    assert result.items[0].content == "U adopted a golden retriever named Max."
    assert result.items[1].content == "A suggested a Saturday puppy training class."
    # KV 真源中的原始 MemoryUnit 不得被原地修改。
    stored = domain.get(DEFAULT_SCOPE, ["u1"])[0]
    assert stored.content == texts.get("u1")


def test_content_pack_keep_count_preserves_topk_cardinality() -> None:
    """请求级 keep_count：大 top_k 下也不删条，轨迹标记 keep_count / suppressed_drops。"""
    texts = {
        f"u{i}": (
            f"On 2023-05-07, The user talked about unrelated hobby topic number {i} "
            "during a casual weekend conversation with friends."
        )
        for i in range(25)
    }
    texts["u20"] = "On 2023-05-07, The user adopted a golden retriever named Max in Boston."
    world, domain = _content_pack_world(texts)
    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        domain_store=domain,
        content_pack_enabled=True,
        content_packer=AdaptiveContentPacker(budget_ratio=0.5),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE,
        RetrievalQuery(
            text="golden retriever Max Boston",
            top_k=25,
            disclosure=DisclosureLevel.L2,
            with_trajectory=True,
            content_pack_keep_count=True,
        ),
    )

    pack_step = next(step for step in result.trajectory if step.stage == "content_pack")
    assert pack_step.detail.get("keep_count") == "true"
    assert pack_step.detail.get("dropped") == "0"
    assert int(pack_step.detail.get("suppressed_drops", "0")) > 0
    assert len(result.items) == 25


def test_content_pack_drop_filters_low_value_units_for_large_topk() -> None:
    texts = {
        f"u{i}": (
            f"On 2023-05-07, The user talked about unrelated hobby topic number {i} "
            "during a casual weekend conversation with friends."
        )
        for i in range(25)
    }
    texts["u20"] = "On 2023-05-07, The user adopted a golden retriever named Max in Boston."
    world, domain = _content_pack_world(texts)
    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        domain_store=domain,
        content_pack_enabled=True,
        content_packer=AdaptiveContentPacker(budget_ratio=0.8),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE,
        RetrievalQuery(
            text="golden retriever Max Boston",
            top_k=25,
            disclosure=DisclosureLevel.L2,
            with_trajectory=True,
        ),
    )

    pack_step = next(step for step in result.trajectory if step.stage == "content_pack")
    assert pack_step.detail.get("strategy") == PackStrategy.DROP.value
    assert len(result.items) < 25
    assert "u20" in {item.unit_id for item in result.items}
    kept_u20 = next(item for item in result.items if item.unit_id == "u20")
    assert kept_u20.content == texts.get("u20")


def test_content_pack_query_override_toggles_assembled_retriever() -> None:
    register_plugins()
    register_backends()
    register_operators()
    Factory.reset_all()
    try:
        ctx = AssemblyContext.from_dict(default_config_dict())
        retriever = RetrieverProducer.build_named("default", ctx)
        unit = make_unit("u1", "The user adopted a golden retriever named Max.")
        retriever.storage.add(DEFAULT_SCOPE, [unit])
        # 默认关闭：不产出 content_pack 轨迹步，保留原文。
        off_res = retriever.retrieve(
            DEFAULT_SCOPE,
            RetrievalQuery(
                text="Max",
                top_k=5,
                rerank=False,
                channels=[RecallChannel.KEYWORD],
                disclosure=DisclosureLevel.L2,
                with_trajectory=True,
            ),
        )
        assert "content_pack" not in {s.stage for s in off_res.trajectory}

        # 单次查询显式开启 content_pack=True。
        on_res = retriever.retrieve(
            DEFAULT_SCOPE,
            RetrievalQuery(
                text="Max",
                top_k=5,
                rerank=False,
                content_pack=True,
                channels=[RecallChannel.KEYWORD],
                disclosure=DisclosureLevel.L2,
                with_trajectory=True,
            ),
        )
        assert "content_pack" in {s.stage for s in on_res.trajectory}
    finally:
        Factory.reset_all()


def test_content_packer_invalid_reference_fails_fast_even_when_disabled() -> None:
    """总开关关闭时，显式配置但不存在的 content_packer 引用仍须在装配期报错。"""
    register_plugins()
    register_backends()
    register_operators()
    Factory.reset_all()
    try:
        cfg = default_config_dict()
        cfg.get("retriever", {}).get("default", {}).get("params", {})[
            "content_packer"
        ] = "missing_packer"
        ctx = AssemblyContext.from_dict(cfg)
        with pytest.raises(Exception, match="missing_packer"):
            RetrieverProducer.build_named("default", ctx)
    finally:
        Factory.reset_all()


def test_content_pack_switch_gates_stage_override_at_orchestration() -> None:
    """开关在编排层判断：只覆写 pack_content 的变体关闭时不被调用，单次开启时才调用。"""
    world, domain = _content_pack_world({"u1": "alpha fact", "u2": "beta fact"})
    calls: list[int] = []

    class _SpyPackRetriever(PipelineRetriever):
        def pack_content(self, state) -> None:
            calls.append(len(state.final))
            state.final = state.final[:1]

    retriever = _SpyPackRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        domain_store=domain,
    )

    off_res = retriever.retrieve(DEFAULT_SCOPE, RetrievalQuery(text="fact", top_k=5))
    assert calls == [], "content_pack_enabled 默认关闭时不得调用 pack_content"
    assert [item.unit_id for item in off_res.items] == ["u1", "u2"]

    on_res = retriever.retrieve(
        DEFAULT_SCOPE, RetrievalQuery(text="fact", top_k=5, content_pack=True)
    )
    assert calls == [2], "RetrievalQuery.content_pack=True 时须调用一次 pack_content"
    assert [item.unit_id for item in on_res.items] == ["u1"]

    enabled_retriever = _SpyPackRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        domain_store=domain,
        content_pack_enabled=True,
        content_packer=AdaptiveContentPacker(),
    )
    enabled_retriever.retrieve(
        DEFAULT_SCOPE, RetrievalQuery(text="fact", top_k=5, content_pack=False)
    )
    assert calls == [2], "RetrievalQuery.content_pack=False 须覆盖全局开启"


@pytest.mark.parametrize("bad_packer", [_ExplodingPacker(), _ForgedUnitPacker()])
def test_content_pack_faulty_packer_degrades_to_original_topk(bad_packer: ContentPacker) -> None:
    world, domain = _content_pack_world({"u1": "alpha fact", "u2": "beta fact"})
    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        domain_store=domain,
        content_pack_enabled=True,
        content_packer=bad_packer,
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE,
        RetrievalQuery(text="fact", top_k=5, with_trajectory=True),
    )

    assert [item.unit_id for item in result.items] == ["u1", "u2"]
    pack_step = next(step for step in result.trajectory if step.stage == "content_pack")
    assert "error" in pack_step.detail


def test_content_pack_rejects_inflated_duplicates_when_input_has_dup_ids() -> None:
    """输入已有重复 unit_id 时，输出不得再膨胀同一 id（多重集子集守卫）。"""
    world, domain = _content_pack_world({"u1": "alpha fact", "u2": "beta fact"})
    retriever = PipelineRetriever(
        world.parser,
        _DuplicateEmittingFuser(),
        world.discloser,
        world.unit_reader,
        domain_store=domain,
        content_pack_enabled=True,
        content_packer=_InflatingDuplicatePacker(),
    )

    result = retriever.retrieve(
        DEFAULT_SCOPE,
        RetrievalQuery(text="fact", top_k=5, rerank=False, with_trajectory=True),
    )

    assert [item.unit_id for item in result.items] == ["u1", "u1", "u2"]
    pack_step = next(step for step in result.trajectory if step.stage == "content_pack")
    assert "error" in pack_step.detail


def test_content_pack_minimal_subclass_and_missing_packer_validation() -> None:
    world, domain = _content_pack_world({"u1": "alpha fact", "u2": "beta fact"})
    with pytest.raises(ValidationError):
        PipelineRetriever(
            world.parser,
            RRFFuser(),
            world.discloser,
            world.unit_reader,
            domain_store=domain,
            content_pack_enabled=True,
        )

    retriever = PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        domain_store=domain,
        content_pack_enabled=True,
        content_packer=_MinimalKeepFirstPacker(),
    )
    result = retriever.retrieve(
        DEFAULT_SCOPE, RetrievalQuery(text="fact", top_k=5, with_trajectory=True)
    )
    assert [item.unit_id for item in result.items] == ["u1"]

    # 自定义打包器实现双参 pack_with_detail（未声明 keep_count/**kwargs）：
    # 默认 keep_count=False 时正常生效；显式 keep_count=True 时因不支持保条数而安全降级回原 Top-K。
    class _TwoArgDetailPacker:
        def __init__(self) -> None:
            self._tag = "yes"

        def explain(self) -> dict[str, str]:
            return {"custom_packer": self._tag}

        def pack_with_detail(self, query: ParsedQuery, candidates: list):
            _ = query
            return candidates[:1], {"custom": self._tag}

    custom_retriever = PipelineRetriever(
        world.parser,
        RRFFuser(),
        world.discloser,
        world.unit_reader,
        domain_store=domain,
        content_pack_enabled=True,
        content_packer=_TwoArgDetailPacker(),  # type: ignore[arg-type]
    )
    normal_res = custom_retriever.retrieve(
        DEFAULT_SCOPE, RetrievalQuery(text="fact", top_k=5, with_trajectory=True)
    )
    assert [item.unit_id for item in normal_res.items] == ["u1"]
    normal_step = next(s for s in normal_res.trajectory if s.stage == "content_pack")
    assert normal_step.detail.get("custom") == "yes"

    kept_res = custom_retriever.retrieve(
        DEFAULT_SCOPE,
        RetrievalQuery(
            text="fact", top_k=5, with_trajectory=True, content_pack_keep_count=True
        ),
    )
    assert [item.unit_id for item in kept_res.items] == ["u1", "u2"]
    kept_step = next(s for s in kept_res.trajectory if s.stage == "content_pack")
    assert "error" in kept_step.detail
