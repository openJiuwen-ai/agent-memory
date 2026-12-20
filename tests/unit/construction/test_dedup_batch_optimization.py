# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""批量去重召回（Dedup.recall_batch / begin_batch）与 Evolver 合批落盘单测。"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.chunker.base import Chunker, ChunkerProducer
from jiuwen_memory.common.chunker.chunker_impl.fixed_window_chunker import FixedWindowChunker
from jiuwen_memory.common.embedder.base import Embedder
from jiuwen_memory.common.errors import (
    BackendError,
    ConflictError,
    UnsupportedCapabilityError,
    UnsupportedStorageCapabilityError,
    ValidationError,
)
from jiuwen_memory.common.llm.base import LLM
from jiuwen_memory.common.tokenizer.tokenizer_impl.whitespace_tokenizer import (
    WhitespaceTokenizer,
)
from jiuwen_memory.common.type_def import (
    Chunk,
    DedupDecision,
    LifecycleState,
    MemoryTier,
    MemoryUnit,
    Scope,
    Segment,
    Temporal,
    memory_key,
)
from jiuwen_memory.common.type_def.chat import ChatMessage
from jiuwen_memory.common.type_def.memory_codec import loads
from jiuwen_memory.config.context import AssemblyContext
from jiuwen_memory.config.defaults import default_config_dict
from jiuwen_memory.construction.dedup import Dedup, DedupBatchContext, DedupProducer
from jiuwen_memory.construction.dedup_impl.batch_context import BasicDedupBatchContext
from jiuwen_memory.construction.dedup_impl.keyword_dedup import KeywordDedup
from jiuwen_memory.construction.dedup_impl.vector_dedup import VectorDedup
from jiuwen_memory.construction.evolver import (
    EvolveMode,
    EvolveResult,
    EvolverProducer,
    ExtractNotCommittedError,
)
from jiuwen_memory.construction.evolver_impl.batch_persist import (
    flush_batch_persist_state,
)
from jiuwen_memory.construction.evolver_impl.dynamic_evolver import (
    ConsolidateDecision,
    DynamicEvolver,
)
from jiuwen_memory.construction.evolver_impl.orchestrating_evolver import (
    OrchestratingEvolver,
    _BatchPersistState,
    _unit_key,
)
from jiuwen_memory.construction.index_builder import (
    IndexBuilder,
    IndexBuilderProducer,
    UnitCommitState,
    UnitCommitStatus,
)
from jiuwen_memory.construction.index_builder_impl.hybrid_index_builder import HybridIndexBuilder
from jiuwen_memory.construction.prompt_registry import PHASE_CONSOLIDATE, PromptRegistry
from jiuwen_memory.storage.capability import StoreCapability
from jiuwen_memory.storage.fulltext_impl.in_memory_fulltext_store import InMemoryFulltextStore
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from jiuwen_memory.storage.store_manager_impl.composite_store_manager import (
    CompositeStoreManager,
)
from jiuwen_memory.storage.types import ScoredID, VectorQuery
from jiuwen_memory.storage.vector_impl.in_memory_vector_store import InMemoryVectorStore
from tests.unit.construction.fixtures import capture_created

pytestmark = pytest.mark.unit

SCOPE = Scope(org="acme", space="s1", user="u1")


class _MapEmbedder(Embedder):
    """按文本前缀映射固定单位向量并统计 embed 调用次数。"""

    def __init__(self, mapping: dict[str, list[float]]) -> None:
        self._mapping = mapping
        self.calls: list[list[str]] = []

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        out: list[list[float]] = []
        for text in texts:
            vec = self._mapping.get(text)
            if vec is None:
                for prefix, mapped in self._mapping.items():
                    if prefix in text:
                        vec = mapped
                        break
            out.append(list(vec) if vec is not None else [0.0, 0.0, 0.0, 1.0])
        return out

    def dimension(self) -> int:
        return 4

    def plugin_type(self) -> PluginType:
        return PluginType.EMBEDDER

    def health(self) -> None:
        return None


class _ScriptedLLM(LLM):
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls = 0

    def chat(self, messages: list[ChatMessage], **kwargs) -> str:
        _ = (messages, kwargs)
        self.calls += 1
        if not self._responses:
            return json.dumps({"decision": "add", "reason": "default"})
        return self._responses.pop(0)

    def plugin_type(self) -> PluginType:
        return PluginType.LLM

    def health(self) -> None:
        return None


class _SpyVectorStore(InMemoryVectorStore):
    def __init__(
        self,
        *,
        higher_is_better: bool = True,
        metric: str | None = "cosine",
        batch_search: bool = False,
    ) -> None:
        super().__init__()
        self._higher = higher_is_better
        self._metric = metric
        self._batch_search = batch_search
        self.search_calls = 0
        self.search_batch_calls = 0
        self.search_batch_error: Exception | None = None
        self.truncate_search_batch = False

    def score_higher_is_better(self) -> bool:
        return self._higher

    def similarity_metric(self) -> str | None:
        return self._metric if self._higher else None

    def capabilities(self) -> frozenset[StoreCapability]:
        caps = set(super().capabilities())
        if self._batch_search:
            caps.add(StoreCapability.BATCH_SEARCH)
        return frozenset(caps)

    def _score_query(self, scope: Scope, query: VectorQuery) -> list[ScoredID]:
        if self._metric != "ip":
            return super().search(scope, query)
        records = self._snapshot(scope)
        scored: list[ScoredID] = []
        for rec in records:
            dot = sum(x * y for x, y in zip(query.vector, rec.vector))
            scored.append(ScoredID(id=rec.id, score=float(dot)))
        scored.sort(key=lambda item: item.score, reverse=True)
        return scored[: query.top_k]

    def search(self, scope: Scope, query: VectorQuery) -> list[ScoredID]:
        self.search_calls += 1
        return self._score_query(scope, query)

    def search_batch(
        self, scope: Scope, queries: list[VectorQuery]
    ) -> list[list[ScoredID]]:
        if not self._batch_search:
            raise UnsupportedStorageCapabilityError("batch_search disabled")
        self.search_batch_calls += 1
        if self.search_batch_error is not None:
            raise self.search_batch_error
        results = [self._score_query(scope, query) for query in queries]
        if self.truncate_search_batch and results:
            return results[:-1]
        return results


class _SpyKVStore(InMemoryKVStore):
    def __init__(self) -> None:
        super().__init__()
        self.mget_calls: list[list[str]] = []

    def mget(self, scope: Scope, keys: list[str]) -> list[bytes]:
        self.mget_calls.append(list(keys))
        return super().mget(scope, keys)


class _SpyIndexBuilder(HybridIndexBuilder):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.events: list[tuple[str, list[str]]] = []

    def build(self, units: list[MemoryUnit], **kwargs) -> None:
        self.events.append(("build", [u.id for u in units]))
        super().build(units, **kwargs)

    def build_grouped(self, units: list[MemoryUnit]) -> list[UnitCommitStatus]:
        self.events.append(("build", [u.id for u in units]))
        return super().build_grouped(units)

    def update(self, units: list[MemoryUnit], **kwargs) -> None:
        self.events.append(("update", [u.id for u in units]))
        super().update(units, **kwargs)


def _unit(
    uid: str,
    content: str,
    *,
    scope: Scope = SCOPE,
    system_metadata: dict | None = None,
    t_message: datetime | None = None,
) -> MemoryUnit:
    ts = t_message or datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    return MemoryUnit(
        id=uid,
        scope=scope,
        tier=MemoryTier.SEMANTIC,
        lifecycle=LifecycleState.ACTIVE,
        segments=[Segment(content=content)],
        temporal=Temporal(t_ingest=ts, t_message=ts),
        system_metadata=dict(system_metadata or {}),
    )


@dataclass
class _TestStack:
    kv: _SpyKVStore
    vec: _SpyVectorStore
    embedder: _MapEmbedder
    llm: _ScriptedLLM
    index: _SpyIndexBuilder
    dedup: VectorDedup
    evolver: OrchestratingEvolver


def _make_stack(
    mapping: dict[str, list[float]],
    llm_responses: list[str] | None = None,
    *,
    metric: str | None = "cosine",
    batch_search: bool = False,
    dynamic: bool = False,
) -> _TestStack:
    return _make_stack_with_chunker(
        mapping,
        FixedWindowChunker(),
        llm_responses=llm_responses,
        metric=metric,
        batch_search=batch_search,
    ) if not dynamic else _make_dynamic_stack(
        mapping,
        FixedWindowChunker(),
        llm_responses=llm_responses,
        metric=metric,
        batch_search=batch_search,
    )


def _make_stack_with_chunker(
    mapping: dict[str, list[float]],
    chunker: Chunker,
    *,
    llm_responses: list[str] | None = None,
    metric: str | None = "cosine",
    batch_search: bool = False,
) -> _TestStack:
    kv = _SpyKVStore()
    ft = InMemoryFulltextStore(tokenizer=WhitespaceTokenizer())
    higher_is_better = metric != "l2"
    vec_metric = None if metric == "l2" else metric
    vec = _SpyVectorStore(
        higher_is_better=higher_is_better,
        metric=vec_metric,
        batch_search=batch_search,
    )
    mgr = CompositeStoreManager(kv=kv, fulltext=ft, vector=vec)
    embedder = _MapEmbedder(mapping)
    llm = _ScriptedLLM(llm_responses or [])
    index = _SpyIndexBuilder(mgr, chunker, embedder, layers_enabled=False)
    dedup = VectorDedup(
        mgr,
        embedder,
        chunker=chunker,
        min_similarity=0.5,
        top_k=5,
        tier_filter=False,
    )
    evolver = OrchestratingEvolver(
        extractor=None,  # type: ignore[arg-type]
        abstractor=None,  # type: ignore[arg-type]
        associator=None,  # type: ignore[arg-type]
        index_builder=index,
        storage=mgr,
        message_store=kv,
        dedup=dedup,
        llm=llm,
        dedup_medium_similarity=0.6,
        dedup_high_similarity=0.95,
    )
    return _TestStack(
        kv=kv,
        vec=vec,
        embedder=embedder,
        llm=llm,
        index=index,
        dedup=dedup,
        evolver=evolver,
    )


def _make_dynamic_stack(
    mapping: dict[str, list[float]],
    chunker: Chunker,
    *,
    llm_responses: list[str] | None = None,
    metric: str | None = "cosine",
    batch_search: bool = False,
) -> _TestStack:
    kv = _SpyKVStore()
    ft = InMemoryFulltextStore(tokenizer=WhitespaceTokenizer())
    higher_is_better = metric != "l2"
    vec_metric = None if metric == "l2" else metric
    vec = _SpyVectorStore(
        higher_is_better=higher_is_better,
        metric=vec_metric,
        batch_search=batch_search,
    )
    mgr = CompositeStoreManager(kv=kv, fulltext=ft, vector=vec)
    embedder = _MapEmbedder(mapping)
    llm = _ScriptedLLM(llm_responses or [])
    index = _SpyIndexBuilder(mgr, chunker, embedder, layers_enabled=False)
    dedup = VectorDedup(
        mgr,
        embedder,
        chunker=chunker,
        min_similarity=0.5,
        top_k=5,
        tier_filter=False,
    )
    prompts = PromptRegistry({PHASE_CONSOLIDATE: {"default": "Return JSON decision."}})
    evolver = DynamicEvolver(
        extractor=None,  # type: ignore[arg-type]
        abstractor=None,  # type: ignore[arg-type]
        associator=None,  # type: ignore[arg-type]
        index_builder=index,
        storage=mgr,
        message_store=kv,
        dedup=dedup,
        llm=llm,
        prompt_registry=prompts,
        dedup_medium_similarity=0.6,
        dedup_high_similarity=0.95,
    )
    return _TestStack(
        kv=kv,
        vec=vec,
        embedder=embedder,
        llm=llm,
        index=index,
        dedup=dedup,
        evolver=evolver,
    )


def test_vector_dedup_recall_batch_batches_embed_and_kv_load() -> None:
    """VectorDedup.recall_batch 合并为 1 次批量 embed、逐条初次 search 与 1 次批量 KV mget。"""
    mapping = {
        "alpha": [1.0, 0.0, 0.0, 0.0],
        "beta": [0.0, 1.0, 0.0, 0.0],
        "gamma": [0.0, 0.0, 1.0, 0.0],
    }
    st = _make_stack(mapping)
    kv, vec, embedder, index, dedup = st.kv, st.vec, st.embedder, st.index, st.dedup
    index.build([_unit("e1", "alpha"), _unit("e2", "beta")])
    embedder.calls.clear()
    vec.search_calls = 0
    kv.mget_calls.clear()

    cands = [_unit("c1", "alpha"), _unit("c2", "beta"), _unit("c3", "gamma")]
    batch_hits = dedup.recall_batch(cands)

    assert len(embedder.calls) == 1 and len(embedder.calls[0]) == 3
    assert vec.search_calls == 3
    assert len(kv.mget_calls) == 1 and set(kv.mget_calls[0]) == {
        memory_key("e1"),
        memory_key("e2"),
    }
    assert [u.id for u, _ in batch_hits[0]] == ["e1"]
    assert [u.id for u, _ in batch_hits[1]] == ["e2"]
    assert batch_hits[2] == []


def test_vector_dedup_in_memory_peer_recheck_enforces_isolations_and_zero_search() -> None:
    """内存 peer 比对遵守全套隔离规则（凭据/类型/scope/ACTIVE/middle），且零远端 search。"""
    mapping = {
        "fact": [1.0, 0.0, 0.0, 0.0],
        "cred": [1.0, 0.0, 0.0, 0.0],
        "other": [0.0, 1.0, 0.0, 0.0],
    }
    st = _make_stack(mapping)
    vec, dedup = st.vec, st.dedup
    cand = _unit("c1", "fact")
    ctx = dedup.begin_batch([cand])
    assert ctx.supports_peer_recheck is True
    vec.search_calls = 0

    dead_peer = _unit("p_dead", "fact")
    dead_peer.lifecycle = LifecycleState.SUPERSEDED
    peers = [
        _unit("p_ok", "fact"),
        _unit("p_cred", "cred", system_metadata={"is_credential": "true"}),
        _unit("p_exp", "fact", system_metadata={"memory_type": "experience"}),
        _unit("p_mid", "fact", system_metadata={"middle": "true"}),
        dead_peer,
        _unit("p_other_scope", "fact", scope=Scope(org="acme", space="s2", user="u1")),
        _unit("p_low", "other"),
        _unit("c1", "fact"),  # self
    ]
    hits = ctx.recall_peers(cand, peers)
    assert [u.id for u, _ in hits] == ["p_ok"]
    assert hits[0][1] == pytest.approx(1.0)
    assert vec.search_calls == 0


    # C1：即使 scope_filter=False 或同 org/space/user 不同 agent/session，也不得跨物理 Scope 命中
    dedup_no_scope_filter = VectorDedup(
        CompositeStoreManager(kv=_SpyKVStore(), vector=_SpyVectorStore()),
        _MapEmbedder(mapping),
        chunker=FixedWindowChunker(),
        min_similarity=0.5,
        top_k=5,
        tier_filter=False,
        scope_filter=False,
    )
    cand_a = _unit("ca", "fact", scope=Scope(org="org_a", space="s1", user="u1", agent="a1"))
    peer_b = _unit("pb", "fact", scope=Scope(org="org_b", space="s2", user="u2", agent="a1"))
    peer_other_agent = _unit(
        "pa2", "fact", scope=Scope(org="org_a", space="s1", user="u1", agent="a2")
    )
    peer_other_session = _unit(
        "ps2", "fact", scope=Scope(org="org_a", space="s1", user="u1", agent="a1", session="s2")
    )
    ctx_no_filter = dedup_no_scope_filter.begin_batch([cand_a])
    assert ctx_no_filter.recall_peers(cand_a, [peer_b, peer_other_agent, peer_other_session]) == []


def test_vector_dedup_disables_peer_recheck_for_unsupported_metric() -> None:
    """L2 或未知度量后端自动关闭内存 peer 复核；COSINE 与 IP 均正常启用。"""
    mapping = {"a": [1.0, 0.0, 0.0, 0.0]}
    dedup_l2 = _make_stack(mapping, metric="l2").dedup
    assert dedup_l2.begin_batch([_unit("c1", "a")]).supports_peer_recheck is False

    dedup_unknown = _make_stack(mapping, metric=None).dedup
    assert dedup_unknown.begin_batch([_unit("c1", "a")]).supports_peer_recheck is False

    dedup_ip = _make_stack(mapping, metric="ip").dedup
    assert dedup_ip.begin_batch([_unit("c1", "a")]).supports_peer_recheck is True


def test_orchestrating_evolver_batches_adds_into_single_build_without_recheck_rpc() -> None:
    """4 条互异 ADD：仅 4 次初次 search、0 次复查 search、1 次批量 index.build。"""
    mapping = {
        "t1": [1.0, 0.0, 0.0, 0.0],
        "t2": [0.0, 1.0, 0.0, 0.0],
        "t3": [0.0, 0.0, 1.0, 0.0],
        "t4": [0.0, 0.0, 0.0, 1.0],
    }
    st = _make_stack(mapping)
    kv, vec, index, evolver = st.kv, st.vec, st.index, st.evolver
    cands = [_unit(f"c{i}", f"t{i}") for i in range(1, 5)]

    # pylint: disable=protected-access
    result = evolver._dedup_batch(cands)

    assert result.created_ids == ["c1", "c2", "c3", "c4"]
    assert vec.search_calls == 4
    assert index.events == [("build", ["c1", "c2", "c3", "c4"])]
    for cid in result.created_ids:
        assert loads(kv.get(SCOPE, memory_key(cid))).id == cid


def test_orchestrating_evolver_in_batch_peer_noop_and_update_on_pending_add() -> None:
    """同批内存复核：完全重复直接 NOOP，相似候选对 pending ADD 执行就地 UPDATE 后一次性 build。"""
    mapping = {
        "alice_v1": [1.0, 0.0, 0.0, 0.0],
        "alice_v2": [0.85, 0.52678, 0.0, 0.0],  # cosine = 0.85 (介于 medium=0.6 与 high=0.95)
        "merged_alice": [0.95, 0.31225, 0.0, 0.0],
    }
    t0 = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=5)
    llm_responses = [
        # c3 复核命中 c1 → LLM 判 UPDATE
        json.dumps({"decision": "update", "existing_id": "e1", "reason": "补充细节"}),
        # _merge_content 返回合并正文
        "merged_alice",
    ]
    st = _make_stack(mapping, llm_responses)
    kv, vec, index, evolver = st.kv, st.vec, st.index, st.evolver
    c1 = _unit("c1", "alice_v1", t_message=t0)
    c2_dup = _unit("c2", "alice_v1", t_message=t0)
    c3_upd = _unit("c3", "alice_v2", t_message=t1)

    # pylint: disable=protected-access
    result = evolver._dedup_batch([c1, c2_dup, c3_upd])

    assert result.created_ids == ["c1"]
    assert result.updated_ids == ["c1"]
    assert vec.search_calls == 3
    # c2_dup 内存 NOOP（零 RPC）；c3_upd 触发 UPDATE 前先 flush 缓冲纯 ADD c1，再走原单条 update
    assert index.events == [("build", ["c1"]), ("update", ["c1"])]
    stored = loads(kv.get(SCOPE, memory_key("c1")))
    assert stored.content == "merged_alice"


def test_orchestrating_evolver_supersede_flushes_new_before_marking_old_superseded() -> None:
    """SUPERSEDE 落盘顺序不变量：每条取代均先 build 新版再 update 标旧版 SUPERSEDED。"""
    mapping = {
        "old_fact": [1.0, 0.0, 0.0, 0.0],
        "new_fact_1": [0.85, 0.52678, 0.0, 0.0],
        "new_fact_2": [0.85, 0.52678, 0.0, 0.0],
    }
    t0 = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=5)
    t2 = t0 + timedelta(minutes=10)
    llm_responses = [
        json.dumps(
            [
                {"candidate_id": "c1", "decision": "supersede", "existing_id": "e1"},
                {"candidate_id": "c2", "decision": "supersede", "existing_id": "e2"},
            ]
        ),
    ]
    st = _make_stack(mapping, llm_responses)
    kv, index, evolver = st.kv, st.index, st.evolver
    index.build([_unit("old-1", "old_fact", t_message=t0)])
    index.events.clear()

    c1 = _unit("new-1", "new_fact_1", t_message=t1)
    c2 = _unit("new-2", "new_fact_2", t_message=t2)
    # pylint: disable=protected-access
    result = evolver._dedup_batch([c1, c2])

    assert result.created_ids == ["new-1", "new-2"]
    assert set(result.superseded_ids) == {"old-1", "new-1"}
    assert index.events == [
        ("build", ["new-1"]),
        ("update", ["old-1"]),
        ("build", ["new-2"]),
        ("update", ["new-1"]),
    ]
    assert loads(kv.get(SCOPE, memory_key("old-1"))).lifecycle == LifecycleState.SUPERSEDED
    assert loads(kv.get(SCOPE, memory_key("new-1"))).lifecycle == LifecycleState.SUPERSEDED
    assert loads(kv.get(SCOPE, memory_key("new-2"))).lifecycle == LifecycleState.ACTIVE
    assert loads(kv.get(SCOPE, memory_key("new-2"))).supersedes == "new-1"


def test_orchestrating_evolver_batch_flush_rejects_id_reuse_conflict_atomically() -> None:
    """合批预检若发现任一 ID 与已有真源冲突，先抛 ConflictError 且不落盘同批其余条目。"""
    mapping = {
        "a": [1.0, 0.0, 0.0, 0.0],
        "b": [0.0, 1.0, 0.0, 0.0],
        "b_other": [0.0, 0.0, 1.0, 0.0],
    }
    st = _make_stack(mapping)
    index, evolver = st.index, st.evolver
    index.build([_unit("dup-id", "b")])
    index.events.clear()

    with pytest.raises(ConflictError):
        # pylint: disable=protected-access
        evolver._dedup_batch([_unit("fresh-1", "a"), _unit("dup-id", "b_other")])
    assert index.events == []


def test_keyword_dedup_keeps_fallback_per_item_path() -> None:
    """不支持内存向量复核的 KeywordDedup 自动回落原有逐条复核与落盘路径。"""
    kv = InMemoryKVStore()
    ft = InMemoryFulltextStore(tokenizer=WhitespaceTokenizer())
    mgr = CompositeStoreManager(kv=kv, fulltext=ft)
    index = _SpyIndexBuilder(
        mgr,
        FixedWindowChunker(),
        _MapEmbedder({}),
        layers_enabled=False,
    )
    dedup = KeywordDedup(mgr, min_similarity=0.5, top_k=5, tier_filter=False)
    evolver = OrchestratingEvolver(
        extractor=None,  # type: ignore[arg-type]
        abstractor=None,  # type: ignore[arg-type]
        associator=None,  # type: ignore[arg-type]
        index_builder=index,
        storage=mgr,
        message_store=kv,
        dedup=dedup,
        llm=_ScriptedLLM([]),
    )
    # pylint: disable=protected-access
    result = evolver._dedup_batch([_unit("k1", "alpha"), _unit("k2", "beta")])
    assert result.created_ids == ["k1", "k2"]
    assert index.events == [("build", ["k1"]), ("build", ["k2"])]


def test_dynamic_evolver_batches_consolidate_recall_and_persist_build() -> None:
    """DynamicEvolver 同样享受批量 embed/mget、内存同批复核（0 额外复查）与 1 次批量 build。"""
    mapping = {
        "d1": [1.0, 0.0, 0.0, 0.0],
        "d2": [0.0, 1.0, 0.0, 0.0],
        "d3": [0.0, 0.0, 1.0, 0.0],
    }
    st = _make_stack(mapping, dynamic=True)
    vec, index, evolver = st.vec, st.index, st.evolver
    assert isinstance(evolver, DynamicEvolver)
    cands = [
        _unit("u1", "d1"),
        _unit("u2", "d1"),  # 与 u1 完全重复，应在内存复核被直接 NOOP
        _unit("u3", "d2"),
        _unit("u4", "d3"),
    ]
    # pylint: disable=protected-access
    decisions = evolver._consolidate_step(cands)
    result = evolver._persist_decisions(cands, decisions)

    assert result.created_ids == ["u1", "u3", "u4"]
    assert vec.search_calls == 4
    assert index.events == [("build", ["u1", "u3", "u4"])]


def test_batch_conflict_aborts_before_existing_update_writes() -> None:
    """C2 原子性：同批已有记录 UPDATE + 另一候选 ID 冲突时，先抛 ConflictError 且不改写既有记录。"""
    mapping = {
        "e1_fact": [1.0, 0.0, 0.0, 0.0],
        "e2_fact": [0.0, 1.0, 0.0, 0.0],
        "e2_updated": [0.0, 0.85, 0.52678, 0.0],
        "conflict_fact": [0.0, 0.0, 0.0, 1.0],
    }
    t0 = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=5)
    llm_responses = [
        json.dumps([{"candidate_id": "c1", "decision": "update", "existing_id": "e1"}]),
        "e2_merged_should_not_persist",
    ]
    st = _make_stack(mapping, llm_responses)
    kv, index, evolver = st.kv, st.index, st.evolver
    index.build([_unit("e1", "e1_fact", t_message=t0), _unit("e2", "e2_fact", t_message=t0)])
    index.events.clear()

    c_upd = _unit("c-upd", "e2_updated", t_message=t1)
    c_conflict = _unit("e1", "conflict_fact", t_message=t1)
    with pytest.raises(ConflictError):
        # pylint: disable=protected-access
        evolver._dedup_batch([c_upd, c_conflict])

    assert index.events == [], "冲突先于任何落盘暴露，不得提前更新 e2"
    assert loads(kv.get(SCOPE, memory_key("e2"))).content == "e2_fact"


def test_retry_batch_builds_new_before_repair_and_never_resurrects_superseded() -> None:
    """C2 幂等与持久顺序：重试批先 build 新版再 update 旧版，且已 SUPERSEDED 真源不被复活。"""
    mapping = {
        "c1_fact": [1.0, 0.0, 0.0, 0.0],
        "c2_fact": [0.85, 0.52678, 0.0, 0.0],
    }
    t0 = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=5)

    # 场景 A：真源已有 c1(ACTIVE)，同批重试 c1 并由 c2 取代 c1：
    # c1 走原幂等路径，c2 先 build 再 update(c1)
    llm_a = [json.dumps({"decision": "supersede", "existing_id": "e1", "reason": "覆盖"})]
    st_a = _make_stack(mapping, llm_a)
    kv_a, index_a, evolver_a = st_a.kv, st_a.index, st_a.evolver
    index_a.build([_unit("c1", "c1_fact", t_message=t0)])
    index_a.events.clear()

    # pylint: disable=protected-access
    res_a = evolver_a._dedup_batch(
        [_unit("c1", "c1_fact", t_message=t0), _unit("c2", "c2_fact", t_message=t1)]
    )
    assert res_a.superseded_ids == ["c1"]
    assert index_a.events == [("update", ["c1"]), ("build", ["c2"]), ("update", ["c1"])]
    assert loads(kv_a.get(SCOPE, memory_key("c1"))).lifecycle == LifecycleState.SUPERSEDED
    assert loads(kv_a.get(SCOPE, memory_key("c2"))).lifecycle == LifecycleState.ACTIVE

    # 场景 B：真源已有 c1(SUPERSEDED)，同批重试 [c1, c2] → c1 保持 SUPERSEDED 绝不被复活
    st_b = _make_stack(mapping)
    kv_b, index_b, evolver_b = st_b.kv, st_b.index, st_b.evolver
    superseded_c1 = _unit("c1", "c1_fact", t_message=t0)
    superseded_c1.lifecycle = LifecycleState.SUPERSEDED
    index_b.build([superseded_c1])
    index_b.events.clear()

    # pylint: disable=protected-access
    res_b = evolver_b._dedup_batch(
        [_unit("c1", "c1_fact", t_message=t0), _unit("c2", "c2_fact", t_message=t1)]
    )
    assert set(res_b.created_ids) == {"c1", "c2"}
    assert loads(kv_b.get(SCOPE, memory_key("c1"))).lifecycle == LifecycleState.SUPERSEDED


def test_vector_dedup_recall_batch_fallbacks_on_embed_search_and_partial_mget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """降级路径：批量 embed 失败、单条 search 失败及 mget 缺项时均平滑降级不拖垮同批其余候选。"""
    mapping = {
        "alpha": [1.0, 0.0, 0.0, 0.0],
        "beta": [0.0, 1.0, 0.0, 0.0],
        "gamma": [0.0, 0.0, 1.0, 0.0],
    }
    st = _make_stack(mapping)
    kv, vec, embedder, index, dedup = st.kv, st.vec, st.embedder, st.index, st.dedup
    index.build([_unit("e1", "alpha"), _unit("e2", "beta"), _unit("e3", "gamma")])
    # 故意删掉 KV 中的 e2（保留向量索引中的 e2-0），触发 mget NotFoundError 回退 load_units
    kv.delete(SCOPE, memory_key("e2"))

    orig_embed = embedder.embed
    orig_search = vec.search

    def _fail_batch_embed(texts: list[str]) -> list[list[float]]:
        if len(texts) > 1:
            raise RuntimeError("batch embed unavailable")
        return orig_embed(texts)

    def _fail_gamma_search(scope: Scope, query: VectorQuery) -> list[ScoredID]:
        if query.vector == mapping["gamma"]:
            raise RuntimeError("single search unavailable")
        return orig_search(scope, query)

    monkeypatch.setattr(embedder, "embed", _fail_batch_embed)
    monkeypatch.setattr(vec, "search", _fail_gamma_search)

    hits = dedup.recall_batch(
        [_unit("c1", "alpha"), _unit("c2", "beta"), _unit("c3", "gamma")]
    )
    assert [u.id for u, _ in hits[0]] == ["e1"]
    assert hits[1] == []
    assert hits[2] == []


def test_pure_noop_batch_skips_domain_prefetch_in_both_evolvers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """全批 NOOP 在 OrchestratingEvolver 与 DynamicEvolver 下均跳过 _domain.get 预读。"""
    mapping = {"same": [1.0, 0.0, 0.0, 0.0]}
    t0 = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)

    # OrchestratingEvolver: direct_noop 批
    st = _make_stack(mapping)
    index, evolver = st.index, st.evolver
    index.build([_unit("e1", "same", t_message=t0)])
    index.events.clear()

    domain_get_calls = 0

    def _fail_domain_get(*_args, **_kwargs):
        nonlocal domain_get_calls
        domain_get_calls += 1
        raise AssertionError("pure NOOP batch should not call domain.get")

    # pylint: disable=protected-access
    monkeypatch.setattr(evolver._domain, "get", _fail_domain_get)
    # pylint: disable=protected-access
    res = evolver._dedup_batch([_unit("c1", "same", t_message=t0)])
    assert res.created_ids == [] and res.updated_ids == [] and res.superseded_ids == []
    assert domain_get_calls == 0

    # DynamicEvolver: 全 NOOP decisions 批
    st2 = _make_stack(mapping, dynamic=True)
    index2, dedup2, dyn = st2.index, st2.dedup, st2.evolver
    assert isinstance(dyn, DynamicEvolver)
    existing = _unit("e1", "same", t_message=t0)
    index2.build([existing])
    index2.events.clear()
    # pylint: disable=protected-access
    monkeypatch.setattr(dyn._domain, "get", _fail_domain_get)
    c_noop = _unit("c2", "same", t_message=t0)
    ctx = dedup2.begin_batch([c_noop])
    dyn_res = dyn._persist_decisions(
        [c_noop],
        [
            ConsolidateDecision(
                candidate=c_noop,
                decision=DedupDecision.NOOP,
                existing=existing,
                score=1.0,
                initial_hits=[(existing, 1.0)],
                batch_ctx=ctx,
            )
        ],
    )
    assert dyn_res.created_ids == []
    assert domain_get_calls == 0


def test_dynamic_evolver_persist_decisions_mid_loop_failure_atomic_semantics() -> None:
    """DynamicEvolver 决策循环中途异常「全有或全无」。

    grouped 转 ExtractNotCommittedError，非 grouped 零落盘直接抛出原异常。
    """
    mapping = {
        "existing_fact": [1.0, 0.0, 0.0, 0.0],
        "fresh_fact": [0.0, 1.0, 0.0, 0.0],
        "conflict_fact": [0.0, 0.0, 1.0, 0.0],
    }
    t0 = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=5)

    class _StubExtractor:
        def __init__(self, outputs: list[MemoryUnit]) -> None:
            self._outputs = outputs

        def extract(self, _units: list[MemoryUnit], context=None) -> list[MemoryUnit]:
            _ = context
            return list(self._outputs)

        @staticmethod
        def structured_modalities() -> frozenset:
            return frozenset()

    def _build_dyn_with_conflict():
        st = _make_stack(mapping, dynamic=True)
        dyn = st.evolver
        assert isinstance(dyn, DynamicEvolver)
        st.index.build([_unit("dup-id", "existing_fact", t_message=t0)])
        st.index.events.clear()
        source = _unit("src-1", "user said something", t_message=t1)
        cand_ok = _unit("fresh-1", "fresh_fact", t_message=t1)
        cand_ok.provenance = ["src-1"]
        cand_conflict = _unit("dup-id", "conflict_fact", t_message=t1)
        cand_conflict.provenance = ["src-1"]
        dyn._extractor = _StubExtractor(  # pylint: disable=protected-access
            [cand_ok, cand_conflict]
        )  # type: ignore[assignment]
        return st, dyn, source

    # 1) grouped：未触发 _mark_persist_started()，转 ExtractNotCommittedError 供逐条重跑
    st_grouped, dyn_grouped, src_grouped = _build_dyn_with_conflict()
    with pytest.raises(ExtractNotCommittedError) as exc_info:
        dyn_grouped.evolve_grouped([src_grouped])
    assert isinstance(exc_info.value.__cause__, ConflictError)
    assert st_grouped.index.events == []
    assert st_grouped.kv.exists(SCOPE, memory_key("fresh-1")) is False

    # 2) 非 grouped 路径：直接抛出原 ConflictError，同批已缓冲的 fresh-1 零落盘
    st_direct, dyn_direct, src_direct = _build_dyn_with_conflict()
    with pytest.raises(ConflictError):
        dyn_direct.evolve([src_direct], EvolveMode.EXTRACT)
    assert st_direct.index.events == []
    assert st_direct.kv.exists(SCOPE, memory_key("fresh-1")) is False


def test_dedup_interface_batch_capability_and_context_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dedup 接口遵循 S09 §6：未声明批量能力抛 UnsupportedCapabilityError，具体实现在 impl。"""
    kv = InMemoryKVStore()
    ft = InMemoryFulltextStore(tokenizer=WhitespaceTokenizer())
    mgr = CompositeStoreManager(kv=kv, fulltext=ft)
    kw_dedup = KeywordDedup(mgr, min_similarity=0.5, top_k=5, tier_filter=False)
    cand = _unit("c1", "alpha")

    assert kw_dedup.supports_batch_recall() is False
    with pytest.raises(UnsupportedCapabilityError):
        kw_dedup.recall_batch([cand])
    with pytest.raises(UnsupportedCapabilityError):
        kw_dedup.begin_batch([cand])

    basic_ctx = BasicDedupBatchContext([[]], top_k=5)
    assert basic_ctx.supports_peer_recheck is False
    with pytest.raises(UnsupportedCapabilityError):
        basic_ctx.recall_peers(cand, [_unit("p1", "alpha")])

    st = _make_stack({"alpha": [1.0, 0.0, 0.0, 0.0]})
    assert st.dedup.supports_batch_recall() is True
    monkeypatch.setattr(st.dedup, "recall", lambda _c: [])
    assert st.dedup.supports_batch_recall() is False


def test_grouped_extract_batch_add_unifies_related_memories_and_dedup_batch() -> None:
    """batch_add(infer=true) 经 evolve_grouped 统一合批 _related_memories、去重与 build。"""
    mapping = {
        "existing_alpha": [1.0, 0.0, 0.0, 0.0],
        "src_1": [1.0, 0.0, 0.0, 0.0],
        "src_2": [0.0, 1.0, 0.0, 0.0],
        "src_3": [0.0, 0.0, 1.0, 0.0],
        "derived_1": [0.0, 1.0, 0.0, 0.0],
        "derived_2": [0.0, 0.0, 1.0, 0.0],
    }
    t0 = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=5)
    st = _make_stack(mapping)
    kv, vec, embedder, index, evolver = st.kv, st.vec, st.embedder, st.index, st.evolver
    index.build([_unit("e1", "existing_alpha", t_message=t0)])
    embedder.calls.clear()
    vec.search_calls = 0
    kv.mget_calls.clear()
    index.events.clear()

    seen_related: list[list[str]] = []

    class _BatchExtractor:
        @staticmethod
        def extract(units: list[MemoryUnit], context=None) -> list[MemoryUnit]:
            _ = units
            related = context.related_memories if context is not None else []
            seen_related.append([u.id for u in related])
            d1 = _unit("d1", "derived_1", t_message=t1)
            d1.provenance = ["s1"]
            d2 = _unit("d2", "derived_2", t_message=t1)
            d2.provenance = ["s2"]
            return [d1, d2]

        @staticmethod
        def structured_modalities() -> frozenset:
            return frozenset()

    evolver._extractor = _BatchExtractor()  # pylint: disable=protected-access  # type: ignore[assignment]
    sources = [
        _unit("s1", "src_1", system_metadata={"infer": "true"}, t_message=t1),
        _unit("s2", "src_2", system_metadata={"infer": "true"}, t_message=t1),
        _unit("s3", "src_3", system_metadata={"infer": "true"}, t_message=t1),
    ]
    grouped = evolver.evolve_grouped(sources)

    assert seen_related == [["e1"]]
    assert grouped.result.created_ids == ["d1", "d2"]
    assert grouped.sources == {"d1": ["s1"], "d2": ["s2"]}
    # 1 次 _related_memories 批量 embed（3 条）+ 1 次 _dedup_batch 批量 embed（2 条）
    # + 1 次 index.build 内部 embed（2 条）
    assert embedder.calls[0] == ["src_1", "src_2", "src_3"]
    assert embedder.calls[1] == ["derived_1", "derived_2"]
    assert index.events == [("build", ["d1", "d2"])]
    assert kv.mget_calls == [
        [memory_key("e1")],
        [memory_key("d1"), memory_key("d2")],
    ]


def test_vector_dedup_recall_batch_uses_native_search_batch() -> None:
    """支持 search_batch 时按 Scope 合并为 1 次批量检索，零逐条 search。"""
    mapping = {
        "alpha": [1.0, 0.0, 0.0, 0.0],
        "beta": [0.0, 1.0, 0.0, 0.0],
        "gamma": [0.0, 0.0, 1.0, 0.0],
    }
    st = _make_stack(mapping, metric="ip", batch_search=True)
    vec, embedder, index, dedup = st.vec, st.embedder, st.index, st.dedup
    index.build([_unit("e1", "alpha"), _unit("e2", "beta")])
    embedder.calls.clear()
    vec.search_calls = 0
    vec.search_batch_calls = 0

    cands = [_unit("c1", "alpha"), _unit("c2", "beta"), _unit("c3", "gamma")]
    hits = dedup.recall_batch(cands)
    assert len(embedder.calls) == 1
    assert vec.search_batch_calls == 1
    assert vec.search_calls == 0
    assert [u.id for u, _ in hits[0]] == ["e1"]
    assert [u.id for u, _ in hits[1]] == ["e2"]
    assert hits[2] == []


def test_vector_dedup_recall_batch_falls_back_on_search_batch_error() -> None:
    """search_batch 抛异常时自动回退逐条 search，不丢失已有召回命中。"""
    mapping = {
        "alpha": [1.0, 0.0, 0.0, 0.0],
        "beta": [0.0, 1.0, 0.0, 0.0],
        "gamma": [0.0, 0.0, 1.0, 0.0],
    }
    st = _make_stack(mapping, metric="ip", batch_search=True)
    vec, index, dedup = st.vec, st.index, st.dedup
    index.build([_unit("e1", "alpha"), _unit("e2", "beta")])
    vec.search_calls = 0
    vec.search_batch_calls = 0
    vec.search_batch_error = BackendError("transient batch failure")

    cands = [_unit("c1", "alpha"), _unit("c2", "beta"), _unit("c3", "gamma")]
    hits_err = dedup.recall_batch(cands)
    assert vec.search_batch_calls == 1
    assert vec.search_calls == 3
    assert [u.id for u, _ in hits_err[0]] == ["e1"]
    assert [u.id for u, _ in hits_err[1]] == ["e2"]


def test_vector_dedup_recall_batch_falls_back_on_search_batch_size_mismatch() -> None:
    """search_batch 返回结果条数不匹配时自动回退逐条 search。"""
    mapping = {
        "alpha": [1.0, 0.0, 0.0, 0.0],
        "beta": [0.0, 1.0, 0.0, 0.0],
        "gamma": [0.0, 0.0, 1.0, 0.0],
    }
    st = _make_stack(mapping, metric="ip", batch_search=True)
    vec, index, dedup = st.vec, st.index, st.dedup
    index.build([_unit("e1", "alpha"), _unit("e2", "beta")])
    vec.truncate_search_batch = True
    vec.search_calls = 0
    vec.search_batch_calls = 0

    cands = [_unit("c1", "alpha"), _unit("c2", "beta"), _unit("c3", "gamma")]
    hits_trunc = dedup.recall_batch(cands)
    assert vec.search_batch_calls == 1
    assert vec.search_calls == 3
    assert [u.id for u, _ in hits_trunc[0]] == ["e1"]
    assert [u.id for u, _ in hits_trunc[1]] == ["e2"]


def test_ip_metric_peer_scoring_uses_dot_product_and_batches_evolver_writes() -> None:
    """IP 度量下内存 peer 严格用内积 dot(a, b) 打分，且演进路径 1 search_batch + 1 build。"""
    # 非单位向量区分 dot 与 cosine：
    # dot(v_cand, v_low) = 0.6 * 0.6 = 0.36 < 0.5（cosine 为 1.0，必须不被 IP 误命中）
    # dot(v_cand, v_hi)  = 0.6 * 1.5 = 0.90 >= 0.5（精确内积 0.90）
    mapping = {
        "cand": [0.6, 0.0, 0.0, 0.0],
        "peer_low": [0.6, 0.0, 0.0, 0.0],
        "peer_hi": [1.5, 0.0, 0.0, 0.0],
        "t1": [1.0, 0.0, 0.0, 0.0],
        "t2": [0.0, 1.0, 0.0, 0.0],
        "t3": [0.0, 0.0, 1.0, 0.0],
        "t4": [0.0, 0.0, 0.0, 1.0],
    }
    st = _make_stack(mapping, metric="ip", batch_search=True)
    vec, index, dedup, evolver = st.vec, st.index, st.dedup, st.evolver

    cand = _unit("c0", "cand")
    ctx = dedup.begin_batch([cand])
    assert ctx.supports_peer_recheck is True
    peer_hits = ctx.recall_peers(cand, [_unit("p_low", "peer_low"), _unit("p_hi", "peer_hi")])
    assert [u.id for u, _ in peer_hits] == ["p_hi"]
    assert peer_hits[0][1] == pytest.approx(0.9)

    vec.search_calls = 0
    vec.search_batch_calls = 0
    index.events.clear()
    cands = [_unit(f"c{i}", f"t{i}") for i in range(1, 5)]
    # pylint: disable=protected-access
    result = evolver._dedup_batch(cands)
    assert result.created_ids == ["c1", "c2", "c3", "c4"]
    assert vec.search_batch_calls == 1
    assert vec.search_calls == 0
    assert index.events == [("build", ["c1", "c2", "c3", "c4"])]


def test_optional_batch_capability_declared_but_unimplemented_raises_not_implemented() -> None:
    """子类声明支持但漏覆写 recall_peers / recall_batch 时必须抛 NotImplementedError。"""

    class _BrokenBatchContext(DedupBatchContext):
        @property
        def initial_hits(self) -> list[list[tuple[MemoryUnit, float]]]:
            return [[]]

        @property
        def top_k(self) -> int:
            return 5

        @property
        def supports_peer_recheck(self) -> bool:
            return True

    class _BrokenBatchDedup(Dedup):
        def operator_type(self):
            return None

        def health(self) -> None:
            return None

        def recall(self, candidate: MemoryUnit) -> list[tuple[MemoryUnit, float]]:
            _ = candidate
            return []

        def supports_batch_recall(self) -> bool:
            _ = self
            return True

    cand = _unit("c1", "alpha")
    with pytest.raises(NotImplementedError):
        _BrokenBatchContext().recall_peers(cand, [_unit("p1", "alpha")])

    broken_dedup = _BrokenBatchDedup(InMemoryKVStore())
    with pytest.raises(NotImplementedError):
        broken_dedup.recall_batch([cand])
    with pytest.raises(NotImplementedError):
        broken_dedup.begin_batch([cand])


def test_in_batch_peer_recheck_exception_degrades_to_add_best_effort(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """自定义 DedupBatchContext.recall_peers 抛错时记告警并降级 ADD，不中断整批演进。"""
    mapping = {
        "a": [1.0, 0.0, 0.0, 0.0],
        "b": [0.0, 1.0, 0.0, 0.0],
    }

    class _ExplodingPeerContext(BasicDedupBatchContext):
        @property
        def supports_peer_recheck(self) -> bool:
            return True

        def recall_peers(
            self, candidate: MemoryUnit, peers
        ) -> list[tuple[MemoryUnit, float]]:
            if candidate.id:
                raise RuntimeError("boom in custom recall_peers")
            return [(peer, 0.0) for peer in peers]

    for is_dynamic in (False, True):
        st = _make_stack(mapping, dynamic=is_dynamic)
        orig_begin = st.dedup.begin_batch

        def _broken_begin(candidates, _orig=orig_begin):
            ctx = _orig(candidates)
            return _ExplodingPeerContext(ctx.initial_hits, top_k=ctx.top_k)

        monkeypatch.setattr(st.dedup, "begin_batch", _broken_begin)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            if is_dynamic:
                c1, c2 = _unit("c1", "a"), _unit("c2", "b")
                ctx = st.dedup.begin_batch([c1, c2])
                decs = [
                    ConsolidateDecision(c1, DedupDecision.ADD, None, 0.0, [], ctx),
                    ConsolidateDecision(c2, DedupDecision.ADD, None, 0.0, [], ctx),
                ]
                res = st.evolver._persist_decisions([c1, c2], decs)  # pylint: disable=protected-access
            else:
                cands = [_unit("c1", "a"), _unit("c2", "b")]
                res = st.evolver._dedup_batch(cands)  # pylint: disable=protected-access
        assert res.created_ids == ["c1", "c2"]
        assert any("batch recheck failed" in rec.getMessage() for rec in caplog.records)


def test_embed_contents_single_failure_does_not_retry_duplicate_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """len(missing) == 1 失败时不再重复发第二次完全相同的 embed([text]) 请求。"""
    st = _make_stack({"a": [1.0, 0.0, 0.0, 0.0]})
    calls: list[list[str]] = []

    def _fail_embed(texts: list[str]) -> list[list[float]]:
        calls.append(list(texts))
        if texts:
            raise TimeoutError("embed timeout")
        return []

    monkeypatch.setattr(st.embedder, "embed", _fail_embed)
    assert st.dedup.recall_batch([_unit("c1", "only_one")]) == [[]]
    assert calls == [["only_one"]]


def test_direct_add_without_peer_hit_preserves_low_score_log_context(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """无同批 peer 命中时，低分 direct_add 在日志中保留原始 existing_unit_id 与 similarity。"""
    mapping = {
        "existing_low": [0.55, 0.83516, 0.0, 0.0],
        "cand_1": [0.0, 0.0, 1.0, 0.0],
        "cand_2": [1.0, 0.0, 0.0, 0.0],  # cosine(cand_2, existing_low) = 0.55 < medium=0.6
    }
    st = _make_stack(mapping)
    st.index.build([_unit("e_low_01", "existing_low")])
    st.index.events.clear()

    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        # pylint: disable=protected-access
        result = st.evolver._dedup_batch([_unit("c1", "cand_1"), _unit("c2", "cand_2")])

    assert result.created_ids == ["c1", "c2"]
    assert any(
        "existing=e_low_01" in rec.getMessage() and "similarity=0.550" in rec.getMessage()
        for rec in caplog.records
    )


def test_peer_scoring_matches_multi_chunk_maxp_and_custom_chunker_equivalence() -> None:
    """多 chunk 文本与自定义 Chunker 下，内存 peer MaxP 复核与真实建索引后 recall 完全等价。"""

    class _PipeSplitChunker(Chunker):
        def plugin_type(self) -> PluginType:
            return PluginType.CHUNKER

        def health(self) -> None:
            return None

        def chunk(
            self, text: str, unit_id: str, metadata: dict | None = None
        ) -> list[Chunk]:
            parts = [part.strip() for part in text.split("|") if part.strip()]
            return [
                Chunk(
                    id=str(seq),
                    unit_id=unit_id,
                    text=part,
                    seq=seq,
                    metadata=dict(metadata or {}),
                )
                for seq, part in enumerate(parts)
            ]

    # 整文 embedding 与 query 正交（score=0），但第 2 个 chunk 与 query 完全一致（score=1.0）
    mapping = {
        "unrelated_head | matching_tail": [0.0, 0.0, 1.0, 0.0],
        "unrelated_head": [0.0, 1.0, 0.0, 0.0],
        "matching_tail": [1.0, 0.0, 0.0, 0.0],
    }
    chunker = _PipeSplitChunker()
    peer = _unit("p1", "unrelated_head | matching_tail")
    cand = _unit("c1", "matching_tail")

    # 1) 真实建索引 + 单条 recall 路径
    st_single = _make_stack_with_chunker(mapping, chunker)
    st_single.index.build([peer])
    single_hits = st_single.dedup.recall(cand)

    # 2) 同批内存 peer 复核路径
    st_batch = _make_stack_with_chunker(mapping, chunker)
    ctx = st_batch.dedup.begin_batch([peer, cand])
    assert ctx.supports_peer_recheck is True
    peer_hits = ctx.recall_peers(cand, [peer])

    assert [u.id for u, _ in single_hits] == ["p1"]
    assert [u.id for u, _ in peer_hits] == ["p1"]
    assert peer_hits[0][1] == pytest.approx(single_hits[0][1])

    # 未注入 Chunker 时主动关闭 peer 复核，避免未对齐投影引发静默决策分叉
    dedup_no_chunker = VectorDedup(
        CompositeStoreManager(kv=_SpyKVStore(), vector=_SpyVectorStore()),
        _MapEmbedder(mapping),
        chunker=None,
        min_similarity=0.5,
        top_k=5,
        tier_filter=False,
    )
    assert dedup_no_chunker.begin_batch([peer, cand]).supports_peer_recheck is False


def test_peer_scoring_matches_procedural_searchable_text_projection() -> None:
    """PROCEDURAL 单元按 system_metadata['searchable_text'] 投影打分，与索引路径一致。"""
    mapping = {
        "full_6_field_body": [0.0, 1.0, 0.0, 0.0],
        "deploy_skill_searchable": [1.0, 0.0, 0.0, 0.0],
        "query_deploy_skill": [1.0, 0.0, 0.0, 0.0],
    }
    peer = MemoryUnit(
        id="proc-1",
        scope=SCOPE,
        tier=MemoryTier.PROCEDURAL,
        lifecycle=LifecycleState.ACTIVE,
        segments=[Segment(content="full_6_field_body")],
        temporal=Temporal(
            t_ingest=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
            t_message=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
        ),
        system_metadata={"searchable_text": "deploy_skill_searchable"},
    )
    cand = MemoryUnit(
        id="proc-2",
        scope=SCOPE,
        tier=MemoryTier.PROCEDURAL,
        lifecycle=LifecycleState.ACTIVE,
        segments=[Segment(content="query_deploy_skill")],
        temporal=Temporal(
            t_ingest=datetime(2026, 6, 1, 12, 1, tzinfo=UTC),
            t_message=datetime(2026, 6, 1, 12, 1, tzinfo=UTC),
        ),
    )

    st_single = _make_stack(mapping)
    st_single.index.build([peer])
    single_hits = st_single.dedup.recall(cand)

    st_batch = _make_stack(mapping)
    ctx = st_batch.dedup.begin_batch([peer, cand])
    peer_hits = ctx.recall_peers(cand, [peer])

    assert [u.id for u, _ in single_hits] == ["proc-1"]
    assert [u.id for u, _ in peer_hits] == ["proc-1"]
    assert peer_hits[0][1] == pytest.approx(single_hits[0][1])


def test_producer_config_assembly_wires_shared_chunker_to_vector_dedup() -> None:
    """标准 Producer 装配自动将共享 Chunker 注入 VectorDedup，与 HybridIndexBuilder 保持一致。"""
    import jiuwen_memory.common.bootstrap  # noqa: PLC0415
    import jiuwen_memory.construction.bootstrap  # noqa: PLC0415
    import jiuwen_memory.storage.bootstrap  # noqa: PLC0415

    jiuwen_memory.common.bootstrap.register_plugins()
    jiuwen_memory.storage.bootstrap.register_backends()
    jiuwen_memory.construction.bootstrap.register_constructors()

    raw_cfg = default_config_dict()
    raw_cfg["chunker"]["default"] = {
        "target": "fixed_window",
        "params": {"chunk_size": 128, "chunk_overlap": 16},
    }
    ctx = AssemblyContext.from_dict(raw_cfg)
    dedup = DedupProducer.build_named("default", ctx)
    builder = IndexBuilderProducer.build_named("default", ctx)

    assert isinstance(dedup, VectorDedup)
    assert isinstance(builder, HybridIndexBuilder)
    # pylint: disable=protected-access
    assert dedup._chunker is not None
    # pylint: disable=protected-access
    assert isinstance(dedup._chunker, FixedWindowChunker)
    # pylint: disable=protected-access
    assert dedup._chunker is builder._vector_builder._chunker
    assert dedup.begin_batch([_unit("c1", "hello world")]).supports_peer_recheck is True


def test_third_party_dedup_replacement_works_with_evolver_batch_path() -> None:
    """第三方自定义 Dedup 实现（不依赖 VectorDedup）可平滑替换接入 Evolver 批处理。"""

    class _CustomThirdPartyDedup(Dedup):
        def __init__(self, kv: InMemoryKVStore) -> None:
            super().__init__(kv, min_similarity=0.5, top_k=5, tier_filter=False)
            self.recall_calls = 0

        def operator_type(self):
            return None

        def health(self) -> None:
            return None

        def recall(self, candidate: MemoryUnit) -> list[tuple[MemoryUnit, float]]:
            _ = candidate
            self.recall_calls += 1
            return []

    st = _make_stack({"a": [1.0, 0.0, 0.0, 0.0], "b": [0.0, 1.0, 0.0, 0.0]})
    custom_dedup = _CustomThirdPartyDedup(st.kv)
    st.evolver._dedup = custom_dedup  # pylint: disable=protected-access
    # pylint: disable=protected-access
    res = st.evolver._dedup_batch([_unit("c1", "a"), _unit("c2", "b")])
    assert res.created_ids == ["c1", "c2"]
    assert custom_dedup.recall_calls >= 2


def test_producer_assembly_chunker_mismatch_disables_peer_recheck_and_shared_enables() -> None:
    """标准配置下写侧改用不同具名 Chunker 自动关闭 peer 优化；共享非默认 Chunker 正常启用。"""
    import jiuwen_memory.common.bootstrap  # noqa: PLC0415
    import jiuwen_memory.construction.bootstrap  # noqa: PLC0415
    import jiuwen_memory.storage.bootstrap  # noqa: PLC0415

    jiuwen_memory.common.bootstrap.register_plugins()
    jiuwen_memory.storage.bootstrap.register_backends()
    jiuwen_memory.construction.bootstrap.register_constructors()

    # 1) 仅改写侧 constructor 的 chunker 为另一具名实例，dedup 仍用 default：必须关闭 peer 优化
    mismatch_cfg = default_config_dict()
    mismatch_cfg["chunker"]["alt_writer"] = {
        "target": "fixed_window",
        "params": {"chunk_size": 64, "chunk_overlap": 8},
    }
    mismatch_cfg["constructor"]["default"]["params"]["chunker"] = "alt_writer"
    ctx_mismatch = AssemblyContext.from_dict(mismatch_cfg)
    evolver_mismatch = EvolverProducer.build_named("default", ctx_mismatch)
    assert isinstance(evolver_mismatch, OrchestratingEvolver)
    cand = _unit("c1", "hello mismatch")
    # pylint: disable=protected-access
    assert evolver_mismatch._dedup is not None
    # pylint: disable=protected-access
    batch_ctx_mismatch = evolver_mismatch._dedup.begin_batch([cand])
    assert batch_ctx_mismatch.supports_peer_recheck is True
    # pylint: disable=protected-access
    assert evolver_mismatch._open_batch_persist_state(batch_ctx_mismatch, {}, [cand]) is None

    # 2) 读写双方显式共享同一个非默认具名 Chunker：允许优化且投影等价
    shared_cfg = default_config_dict()
    shared_cfg["chunker"]["shared_custom"] = {
        "target": "fixed_window",
        "params": {"chunk_size": 64, "chunk_overlap": 8},
    }
    shared_cfg["constructor"]["default"]["params"]["chunker"] = "shared_custom"
    shared_cfg["dedup"]["default"]["params"]["chunker"] = "shared_custom"
    ctx_shared = AssemblyContext.from_dict(shared_cfg)
    evolver_shared = EvolverProducer.build_named("default", ctx_shared)
    assert isinstance(evolver_shared, OrchestratingEvolver)
    # pylint: disable=protected-access
    assert evolver_shared._dedup is not None
    # pylint: disable=protected-access
    dedup_proj = evolver_shared._dedup.vector_projection()
    # pylint: disable=protected-access
    index_proj = evolver_shared._index.vector_projection()
    assert dedup_proj is not None and index_proj is not None
    assert dedup_proj.matches(index_proj) is True
    # pylint: disable=protected-access
    batch_ctx_shared = evolver_shared._dedup.begin_batch([cand])
    # pylint: disable=protected-access
    assert evolver_shared._open_batch_persist_state(batch_ctx_shared, {}, [cand]) is not None
    assert ChunkerProducer.build_named("shared_custom", ctx_shared) is dedup_proj.chunker


def test_batch_add_committed_only(monkeypatch) -> None:
    other = Scope(org="acme", space="s1", user="u1", session="another")
    st = _make_stack({"a": [1.0, 0.0], "b": [0.0, 1.0]})
    units = [
        _unit("same", "a"), _unit("same", "b", scope=other),
        _unit("failed", "b"), _unit("last", "b", scope=other),
    ]
    batch = _BatchPersistState(st.dedup.begin_batch(units), {})
    for unit in units:
        batch.add_pending(unit, [])
    result = EvolveResult(created_ids=["same", "same", "failed", "last"], created_units=units)

    def build(_units):
        return [
            UnitCommitStatus("same", UnitCommitState.COMMITTED, BackendError("index")),
            UnitCommitStatus("same", UnitCommitState.UNKNOWN),
            UnitCommitStatus("failed", UnitCommitState.FAILED),
            UnitCommitStatus("last", UnitCommitState.COMMITTED),
        ]

    monkeypatch.setattr(st.index, "build_grouped", build)
    with capture_created() as created, pytest.raises(BackendError, match="index"):
        flush_batch_persist_state(
            batch, result, st.index,
            mark_persist_started=lambda: None, record_source=lambda uid, prov: None,
        )
    assert created == [(SCOPE, "same"), (other, "last")]


def test_flush_pure_adds_partial_forward_commit_and_cross_scope_pruning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """build_grouped 部分提交且多 Scope 同 unit_id 时，仅保留已提交条目与来源并精确裁剪。"""
    scope_a = Scope(org="acme", space="s1", user="u_a")
    scope_b = Scope(org="acme", space="s2", user="u_b")
    st = _make_stack({"fa": [1.0, 0.0, 0.0, 0.0], "fb": [0.0, 1.0, 0.0, 0.0]})
    u1_a = _unit("u1", "fa", scope=scope_a)
    u1_b = _unit("u1", "fb", scope=scope_b)
    bs = _BatchPersistState(st.dedup.begin_batch([u1_a, u1_b]), {})
    bs.add_pending(u1_a, ["sa"])
    bs.add_pending(u1_b, ["sb"])
    res = EvolveResult(created_ids=["u1", "u1"], created_units=[u1_a, u1_b])

    orig_build = st.index.build_grouped

    def _partial_build(units: list[MemoryUnit]) -> list[UnitCommitStatus]:
        statuses: list[UnitCommitStatus] = []
        for unit in units:
            if unit.scope == scope_b:
                statuses.append(
                    UnitCommitStatus(
                        unit_id=unit.id,
                        state=UnitCommitState.FAILED,
                        error=ConflictError("kv", unit.id),
                    )
                )
            else:
                statuses.extend(orig_build([unit]))
        return statuses

    monkeypatch.setattr(st.index, "build_grouped", _partial_build)
    recorded_sources: list[tuple[str, list[str]]] = []
    with pytest.raises(ConflictError):
        flush_batch_persist_state(
            bs,
            res,
            st.index,
            mark_persist_started=lambda: None,
            record_source=lambda uid, prov: recorded_sources.append((uid, list(prov))),
        )

    assert res.created_ids == ["u1"]
    assert [(u.scope, u.id) for u in res.created_units] == [(scope_a, "u1")]
    assert recorded_sources == [("u1", ["sa"])]
    assert _unit_key(u1_a) in bs.peer_units
    assert _unit_key(u1_b) not in bs.peer_units


def test_flush_pure_adds_retrieval_index_failure_keeps_committed_truth_and_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正排全提交但检索索引构建失败：保留真源已提交条目与来源，同时继续抛出索引异常。"""
    st = _make_stack({"a": [1.0, 0.0, 0.0, 0.0], "b": [0.0, 1.0, 0.0, 0.0]})
    u1, u2 = _unit("u1", "a"), _unit("u2", "b")
    bs = _BatchPersistState(st.dedup.begin_batch([u1, u2]), {})
    bs.add_pending(u1, ["s1"])
    bs.add_pending(u2, ["s2"])
    res = EvolveResult(created_ids=["u1", "u2"], created_units=[u1, u2])

    def _fail_vec(_units: list[MemoryUnit], **_kwargs) -> None:
        raise BackendError("milvus upsert timeout")

    # pylint: disable=protected-access
    monkeypatch.setattr(st.index._vector_builder, "build", _fail_vec)
    recorded_sources: list[tuple[str, list[str]]] = []
    with pytest.raises(BackendError, match="milvus upsert timeout"):
        flush_batch_persist_state(
            bs,
            res,
            st.index,
            mark_persist_started=lambda: None,
            record_source=lambda uid, prov: recorded_sources.append((uid, list(prov))),
        )

    assert res.created_ids == ["u1", "u2"]
    assert recorded_sources == [("u1", ["s1"]), ("u2", ["s2"])]
    assert st.kv.exists(SCOPE, memory_key("u1")) is True
    assert st.kv.exists(SCOPE, memory_key("u2")) is True


def test_flush_non_grouped_plugin_raising_after_truth_write_marks_unknown_conservatively(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """非 grouped 第三方插件在真源写入后抛 ValidationError/ConflictError 时保守标 UNKNOWN。"""

    class _PostTruthFailBuilder(IndexBuilder):
        def __init__(self, kv: InMemoryKVStore, exc_factory) -> None:
            self._kv = kv
            self._exc_factory = exc_factory

        def operator_type(self):
            return None

        def health(self) -> None:
            return None

        def build(self, units: list[MemoryUnit], *, mode=None) -> None:
            _ = mode
            for unit in units:
                self._kv.insert(unit.scope, memory_key(unit.id), b"truth-written")
                if unit.id == "n2":
                    raise self._exc_factory(unit.id)

        def update(self, units: list[MemoryUnit], *, mode=None) -> None:
            _ = (units, mode)

        def remove(self, units: list[MemoryUnit], *, mode=None) -> None:
            _ = (units, mode)

        def rebuild(self) -> None:
            return None

    for exc_type, exc_factory in (
        (ValidationError, lambda uid: ValidationError(f"derived index invalid for {uid}")),
        (ConflictError, lambda uid: ConflictError("derived_index", uid)),
    ):
        st = _make_stack({"a": [1.0, 0.0, 0.0, 0.0], "b": [0.0, 1.0, 0.0, 0.0]})
        plugin = _PostTruthFailBuilder(st.kv, exc_factory)
        n1, n2 = _unit("n1", "a"), _unit("n2", "b")
        bs = _BatchPersistState(st.dedup.begin_batch([n1, n2]), {})
        bs.add_pending(n1, ["s1"])
        bs.add_pending(n2, ["s2"])
        res = EvolveResult(created_ids=["n1", "n2"], created_units=[n1, n2])

        caplog.clear()
        with caplog.at_level(logging.WARNING), pytest.raises(exc_type):
            flush_batch_persist_state(
                bs,
                res,
                plugin,
                mark_persist_started=lambda: None,
                record_source=lambda _uid, _prov: None,
            )
        assert res.created_ids == ["n1"]
        assert st.kv.exists(SCOPE, memory_key("n2")) is True
        assert any(
            "UNKNOWN commit status" in rec.getMessage() and "n2" in rec.getMessage()
            for rec in caplog.records
        )


def test_mixed_batch_flushes_pure_adds_before_mutation_and_keeps_peer_recheck() -> None:
    """混合批在改写前先合批刷出已攒纯 ADD，且改写后的最新态回写 peer 池供后续免 RPC 复核。"""
    mapping = {
        "existing_e": [1.0, 0.0, 0.0, 0.0],
        "add_1": [0.0, 1.0, 0.0, 0.0],
        "add_2": [0.0, 0.0, 1.0, 0.0],
        "upd_e": [0.95, 0.31225, 0.0, 0.0],
        "merged_e_content": [0.95, 0.31225, 0.0, 0.0],
        "add_3": [0.0, 0.0, 0.0, 1.0],
    }
    t0 = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=5)
    st = _make_stack(mapping, ["merged_e_content"], dynamic=True)
    dyn = st.evolver
    assert isinstance(dyn, DynamicEvolver)
    stored_e = _unit("E", "existing_e", t_message=t0)
    st.index.build([stored_e])
    st.index.events.clear()
    st.vec.search_calls = 0

    a1 = _unit("a1", "add_1", t_message=t1)
    a2 = _unit("a2", "add_2", t_message=t1)
    u_e = _unit("u_e", "upd_e", t_message=t1)
    a3 = _unit("a3", "add_3", t_message=t1)
    a3_dup = _unit("a3_dup", "add_3", t_message=t1)
    ctx = st.dedup.begin_batch([a1, a2, u_e, a3, a3_dup])
    st.vec.search_calls = 0

    decisions = [
        ConsolidateDecision(a1, DedupDecision.ADD, None, 0.0, [], ctx),
        ConsolidateDecision(a2, DedupDecision.ADD, None, 0.0, [], ctx),
        ConsolidateDecision(u_e, DedupDecision.UPDATE, stored_e, 0.95, [(stored_e, 0.95)], ctx),
        ConsolidateDecision(a3, DedupDecision.ADD, None, 0.0, [], ctx),
        ConsolidateDecision(a3_dup, DedupDecision.ADD, None, 0.0, [], ctx),
    ]
    # pylint: disable=protected-access
    res = dyn._persist_decisions([a1, a2, u_e, a3, a3_dup], decisions)

    assert st.vec.search_calls == 0, "批内复核（含 a3_dup 命中 a3）全程零远端 search RPC"
    assert st.index.events == [
        ("build", ["a1", "a2"]),
        ("update", ["E"]),
        ("build", ["a3"]),
    ]
    assert res.created_ids == ["a1", "a2", "a3"]
    assert res.updated_ids == ["E"]


def test_older_supersede_and_same_batch_update_on_existing_both_persist_cleanly() -> None:
    """同批 older A -> E 与 UPDATE E（及未来生效取代链）均走原单条路径，无漏写或断链。"""
    mapping = {
        "existing_e": [1.0, 0.0, 0.0, 0.0],
        "older_a": [0.9, 0.43589, 0.0, 0.0],
        "complementary_u": [0.95, 0.31225, 0.0, 0.0],
    }
    t_old = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
    t_mid = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
    t_new = datetime(2026, 6, 1, 11, 0, tzinfo=UTC)

    st = _make_stack(mapping, ["merged_e"], dynamic=True)
    dyn = st.evolver
    assert isinstance(dyn, DynamicEvolver)
    stored_e = _unit("E", "existing_e", t_message=t_mid)
    st.index.build([stored_e])
    st.index.events.clear()

    older_a = _unit("A", "older_a", t_message=t_old)
    comp_u = _unit("U", "complementary_u", t_message=t_new)
    ctx = st.dedup.begin_batch([older_a, comp_u])
    decisions = [
        ConsolidateDecision(
            older_a, DedupDecision.SUPERSEDE, stored_e, 0.9, [(stored_e, 0.9)], ctx
        ),
        ConsolidateDecision(comp_u, DedupDecision.UPDATE, stored_e, 0.95, [(stored_e, 0.95)], ctx),
    ]
    # pylint: disable=protected-access
    res = dyn._persist_decisions([older_a, comp_u], decisions)

    assert st.index.events == [("build", ["A"]), ("update", ["E"])]
    assert res.created_ids == ["A"]
    assert res.updated_ids == ["E"]
    assert st.kv.exists(SCOPE, memory_key("A")) is True
    assert loads(st.kv.get(SCOPE, memory_key("A"))).lifecycle == LifecycleState.SUPERSEDED
    assert loads(st.kv.get(SCOPE, memory_key("E"))).content == "merged_e"


def test_privacy_index_builder_and_incomplete_projection_spec_disable_peer_recheck(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """PrivacyIndexBuilder 与缺省 embedder/chunker 的投影契约安全关闭优化；异常回执走 UNKNOWN。"""
    from contextlib import nullcontext  # noqa: PLC0415

    from jiuwen_memory.construction.common import VectorProjectionSpec  # noqa: PLC0415
    from jiuwen_memory.construction.privacy_index_builder import (  # noqa: PLC0415
        PrivacyIndexBuilder,
    )

    class _StubPrivacy:
        @staticmethod
        def staging_scope():
            return nullcontext()

        @staticmethod
        def prepare(_unit: MemoryUnit) -> None:
            return None

        @staticmethod
        def refresh_revision(_unit: MemoryUnit) -> None:
            return None

    st = _make_stack({"a": [1.0, 0.0, 0.0, 0.0], "b": [0.0, 1.0, 0.0, 0.0]})
    # 1) PrivacyIndexBuilder 必须返回 vector_projection() == None，自动关闭内存 peer 复核与缓冲
    privacy_builder = PrivacyIndexBuilder(st.index, _StubPrivacy())  # type: ignore[arg-type]
    assert privacy_builder.vector_projection() is None
    st.evolver._index = privacy_builder  # pylint: disable=protected-access
    cand = _unit("c1", "a")
    ctx = st.dedup.begin_batch([cand])
    assert ctx.supports_peer_recheck is True
    # pylint: disable=protected-access
    assert st.evolver._open_batch_persist_state(ctx, {}, [cand]) is None

    # 2) VectorProjectionSpec.matches 对 None chunker/embedder 一律返回 False
    c = FixedWindowChunker()
    e = _MapEmbedder({})
    assert VectorProjectionSpec(chunker=c, embedder=None).matches(
        VectorProjectionSpec(chunker=c, embedder=e)
    ) is False
    assert VectorProjectionSpec(chunker=None, embedder=None).matches(
        VectorProjectionSpec(chunker=None, embedder=None)
    ) is False
    assert VectorProjectionSpec(chunker=c, embedder=e).matches(
        VectorProjectionSpec(chunker=c, embedder=e)
    ) is True

    # 3) build_grouped 返回错位回执触发 align_unit_receipts 异常时保守标记 UNKNOWN 并裁剪
    st2 = _make_stack({"a": [1.0, 0.0, 0.0, 0.0], "b": [0.0, 1.0, 0.0, 0.0]})
    u1, u2 = _unit("u1", "a"), _unit("u2", "b")
    bs = _BatchPersistState(st2.dedup.begin_batch([u1, u2]), {})
    bs.add_pending(u1, ["s1"])
    bs.add_pending(u2, ["s2"])
    res = EvolveResult(created_ids=["u1", "u2"], created_units=[u1, u2])

    def _malformed_receipts(_units: list[MemoryUnit]) -> list[UnitCommitStatus]:
        return [
            UnitCommitStatus(unit_id="wrong-id", state=UnitCommitState.COMMITTED),
            UnitCommitStatus(unit_id="wrong-id", state=UnitCommitState.COMMITTED),
        ]

    monkeypatch.setattr(st2.index, "build_grouped", _malformed_receipts)
    caplog.clear()
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError):
        flush_batch_persist_state(
            bs,
            res,
            st2.index,
            mark_persist_started=lambda: None,
            record_source=lambda _uid, _prov: None,
        )
    assert res.created_ids == []
    assert bs.peer_units == {}
    assert any("UNKNOWN commit status" in rec.getMessage() for rec in caplog.records)




