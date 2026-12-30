"""去重决策测试：OrchestratingEvolver 的 _dedup_batch / _dedup_single / _llm_dedup_decide 方法。

覆盖 ADD / NOOP / UPDATE / SUPERSEDE 四种决策 + 降级场景。
使用内联轻量 Store / Plugin 实现，不依赖外部 API 或 conftest。
"""

from __future__ import annotations

import hashlib
import json
import math
from contextlib import nullcontext
from datetime import UTC, datetime
from threading import Barrier, get_ident
from unittest.mock import Mock, patch

import pytest

from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.embedder.base import Embedder
from jiuwen_memory.common.errors import (
    ConflictError,
    LLMServiceError,
    MissingShardPlacementError,
    NotFoundError,
)
from jiuwen_memory.common.llm.base import LLM
from jiuwen_memory.common.type_def import (
    MD_TITLE_KEY,
    MEMORY_CLASS_KEY,
    DedupDecision,
    FilterClause,
    FilterOp,
    LifecycleState,
    MemoryTier,
    MemoryUnit,
    Modality,
    RetrievalPipeline,
    Scope,
    Segment,
    Temporal,
    inherited_system_metadata,
    memory_key,
)
from jiuwen_memory.common.type_def.feature import Relation
from jiuwen_memory.common.type_def.memory_codec import dumps, loads
from jiuwen_memory.common.type_def.memory_filter import matches_filter_value
from jiuwen_memory.common.type_def.scope import scoped_unit_key
from jiuwen_memory.construction.abstractor import Abstractor
from jiuwen_memory.construction.associator import Associator
from jiuwen_memory.construction.base import OperatorType
from jiuwen_memory.construction.evolver import EvolveMode, EvolveResult
from jiuwen_memory.construction.evolver_impl.conflict_consolidator import (
    ConflictConsolidator,
    ConsolidatePlan,
)
from jiuwen_memory.construction.evolver_impl.memory_consolidation import (
    MemoryConsolidation,
    _compatible,
    _member,
    consolidate,
)
from jiuwen_memory.construction.evolver_impl.orchestrating_evolver import (
    _DEDUP_BATCH_SYSTEM_PROMPT,
    _DEDUP_SYSTEM_PROMPT,
    OrchestratingEvolver,
)
from jiuwen_memory.construction.extractor import Extractor
from jiuwen_memory.construction.index_builder import (
    IndexBuilder,
    SchemaPropertyIndexingBuilder,
    UnitCommitState,
    UnitCommitStatus,
)
from jiuwen_memory.storage._schema_property_index import SchemaPropertyIndex
from jiuwen_memory.storage.base import StoreType
from jiuwen_memory.storage.graph import GraphStore
from jiuwen_memory.storage.kv import KVStore, load_units
from jiuwen_memory.storage.security import StorageAccessContext
from jiuwen_memory.storage.types import (
    IndexRemoveMode,
    IndexWriteMode,
    ScoredID,
    VectorRecord,
)
from jiuwen_memory.storage.vector import VectorStore
from tests.conftest import make_storage
from tests.support.whitebox import private, private_method, set_private

pytestmark = pytest.mark.unit

# ---------------------------------------------------------------------------
# 内联轻量实现（避免依赖有 import 问题的 fixtures.py）
# ---------------------------------------------------------------------------


class _MemoryKVStore(KVStore):
    """纯内存 KVStore。"""

    def __init__(self) -> None:
        self._data: dict[str, dict[str, bytes]] = {}

    def store_type(self) -> StoreType:
        return StoreType.KV

    def health(self) -> None:
        return None

    def _sk(self, scope: Scope) -> str:
        return f"{scope.org}/{scope.space}/{scope.user}/{scope.agent}/{scope.session}"

    def insert(self, scope, key, value, ttl=0.0):
        sk = self._sk(scope)
        b = self._data.setdefault(sk, {})
        if key in b:
            raise ConflictError("kv", key)
        b[key] = value

    def update(self, scope, key, value, ttl=0.0):
        sk = self._sk(scope)
        b = self._data.get(sk, {})
        if key not in b:
            raise NotFoundError("kv", key)
        b[key] = value

    def delete(self, scope, key):
        self._data.get(self._sk(scope), {}).pop(key, None)

    def get(self, scope, key):
        b = self._data.get(self._sk(scope), {})
        if key not in b:
            raise NotFoundError("kv", key)
        return b[key]

    def mget(self, scope, keys):
        b = self._data.get(self._sk(scope), {})
        out = []
        for key in keys:
            if key not in b:
                raise NotFoundError("kv", key)
            out.append(b[key])
        return out

    def exists(self, scope, key):
        return key in self._data.get(self._sk(scope), {})

    def scan(self, scope, prefix=""):
        b = self._data.get(self._sk(scope), {})
        return [(k, v) for k, v in b.items() if k.startswith(prefix)]

    def list(self, scope, **kwargs):
        raise NotImplementedError

    def scopes(self):
        result = []
        for sk in self._data:
            p = sk.split("/")
            result.append(Scope(org=p[0], space=p[1], user=p[2], agent=p[3], session=p[4]))
        return result


class _MemoryVectorStore(VectorStore):
    """纯内存 VectorStore：暴力 cosine。"""

    def __init__(self) -> None:
        self._data: dict[str, dict[str, VectorRecord]] = {}

    def store_type(self) -> StoreType:
        return StoreType.VECTOR

    def health(self) -> None:
        return None

    def _sk(self, scope: Scope) -> str:
        return f"{scope.org}/{scope.space}/{scope.user}/{scope.agent}/{scope.session}"

    def insert(self, scope, records):
        b = self._data.setdefault(self._sk(scope), {})
        for r in records:
            if r.id in b:
                raise ConflictError("vector", r.id)
            b[r.id] = r

    def update(self, scope, records):
        b = self._data.get(self._sk(scope), {})
        for r in records:
            if r.id not in b:
                raise NotFoundError("vector", r.id)
            b[r.id] = r

    def delete(self, scope, ids):
        b = self._data.get(self._sk(scope), {})
        for i in ids:
            b.pop(i, None)

    def get(self, scope, ids):
        b = self._data.get(self._sk(scope), {})
        return [b[i] for i in ids if i in b]

    def search(self, scope, query):
        b = self._data.get(self._sk(scope), {})
        q_vec = query.vector
        q_norm = math.sqrt(sum(x * x for x in q_vec))
        if q_norm == 0:
            return []
        results = []
        for rid, rec in b.items():
            r_norm = math.sqrt(sum(x * x for x in rec.vector))
            if r_norm == 0:
                continue
            cosine = sum(a * b for a, b in zip(q_vec, rec.vector)) / (q_norm * r_norm)
            if cosine > 0:
                results.append(ScoredID(id=rid, score=cosine))
        results.sort(key=lambda x: x.score, reverse=True)
        return results[: query.top_k]


class _HashEmbedder(Embedder):
    """确定性 hash 向量（同文本 → cosine=1.0，不同文本 → cosine<1.0）。"""

    def __init__(self, dim=64) -> None:
        self._dim = dim

    def plugin_type(self):
        return PluginType.EMBEDDER

    def health(self) -> None:
        return None

    def embed(self, texts):
        return [self._vec(t) for t in texts]

    def dimension(self):
        return self._dim

    def _vec(self, text):
        h = hashlib.sha256(text.encode()).digest()
        vec = [float(h[i % len(h)]) / 255.0 - 0.5 for i in range(self._dim)]
        norm = math.sqrt(sum(x * x for x in vec))
        return [x / norm for x in vec] if norm else vec


class _MockLLM(LLM):
    """Mock LLM：返回预定义字符串列表。"""

    def __init__(self, responses=None) -> None:
        self._responses = responses or []
        self._call_count = 0
        self._messages: list[list[object]] = []

    def plugin_type(self):
        return PluginType.LLM

    def health(self) -> None:
        return None

    def chat(self, messages, **options):
        r = self._responses[self._call_count % len(self._responses)] if self._responses else ""
        self._call_count += 1
        self._messages.append(list(messages))
        return r

    @property
    def messages(self) -> list[list[object]]:
        return self._messages


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------

_DEFAULT_SCOPE = Scope(org="test", user="alice", agent="a1", session="s1")


class NoopExtractor(Extractor):
    """Mock Extractor：返回空列表（去重测试不依赖 Extractor 产出）。"""

    def operator_type(self) -> OperatorType:
        return OperatorType.EXTRACTOR

    def health(self) -> None:
        return None

    def extract(self, units: list[MemoryUnit], *, context=None) -> list[MemoryUnit]:
        return []


class NoopAbstractor(Abstractor):
    """Mock Abstractor：返回空列表。"""

    def operator_type(self) -> OperatorType:
        return OperatorType.ABSTRACTOR

    def health(self) -> None:
        return None

    def abstract(self, units: list[MemoryUnit]) -> list[MemoryUnit]:
        return []


class NoopAssociator(Associator):
    """Mock Associator：返回空列表。"""

    def operator_type(self) -> OperatorType:
        return OperatorType.ASSOCIATOR

    def health(self) -> None:
        return None

    def associate(self, units: list[MemoryUnit]) -> list[MemoryUnit]:
        return []


class NoopIndexBuilder(IndexBuilder):
    """Mock IndexBuilder：只交付 Storage，不建派生索引。

    IndexBuilder 是记忆写入的唯一入口，替身必须交付 Storage，否则去重测试读不到
    真源；派生索引与去重判定无关，此处省略。
    """

    def __init__(self, storage) -> None:
        self._storage = storage

    def read_domain_store(self):
        return self._storage

    def operator_type(self) -> OperatorType:
        return OperatorType.INDEX_BUILDER

    def health(self) -> None:
        return None

    def build(
        self, units: list[MemoryUnit], *, mode: IndexWriteMode = IndexWriteMode.ALL
    ) -> None:
        for unit in units:
            self._storage.add(unit.scope, [unit])

    def update(
        self, units: list[MemoryUnit], *, mode: IndexWriteMode = IndexWriteMode.ALL
    ) -> None:
        for unit in units:
            self._storage.update(unit.scope, [unit])

    def remove(
        self, units: list[MemoryUnit], *, mode: IndexRemoveMode = IndexRemoveMode.HARD
    ) -> None:
        pass

    def rebuild(self) -> None:
        pass


class NoopGraphStore(GraphStore):
    """Mock GraphStore：什么都不做。"""

    def store_type(self):
        return StoreType.GRAPH

    def health(self) -> None:
        return None

    def seed_ids(self, scope, tokens, *, extensions=None):
        return []

    def insert(self, scope, nodes=None, edges=None):
        pass

    def update(self, scope, nodes=None, edges=None):
        pass

    def delete(self, scope, node_ids=None, edge_ids=None):
        pass

    def get(self, scope, node_ids):
        return []

    def search(self, scope, query):
        return []


def _make_evolver(
    kv: KVStore,
    vector_store: VectorStore,
    embedder: Embedder,
    llm: LLM,
    **dedup_kwargs,
) -> OrchestratingEvolver:
    """创建 OrchestratingEvolver 实例（注入 mock 算子）。

    去重召回侧由 VectorDedup 承担（向量召回），阈值拆分：min/top_k/tier/scope
    下沉 recaller，medium/high 留 evolver。
    """
    from jiuwen_memory.construction.dedup_impl.vector_dedup import VectorDedup

    recaller_kwargs = {
        "min_similarity": dedup_kwargs.get("dedup_min_similarity", 0.5),
        "top_k": dedup_kwargs.get("dedup_top_k", 5),
        "tier_filter": dedup_kwargs.get("dedup_tier_filter", True),
        "scope_filter": dedup_kwargs.get("dedup_scope_filter", True),
    }
    evolver_kwargs: dict[str, object] = {}
    for key in ("dedup_medium_similarity", "dedup_high_similarity", "conflict_consolidator"):
        if key in dedup_kwargs:
            evolver_kwargs[key] = dedup_kwargs[key]
    storage = make_storage(kv=kv, vector=vector_store, graph=NoopGraphStore())
    dedup = VectorDedup(storage=storage, embedder=embedder, **recaller_kwargs)
    return OrchestratingEvolver(
        extractor=NoopExtractor(),
        abstractor=NoopAbstractor(),
        associator=NoopAssociator(),
        index_builder=NoopIndexBuilder(storage.domain_store()),
        storage=storage,
        message_store=storage.kv(),
        dedup=dedup,
        llm=llm,
        **evolver_kwargs,
    )


@pytest.mark.parametrize("candidate_title", ["杭州居民", "", None])
def test_dedup_update_syncs_title_to_user_md(tmp_path, candidate_title) -> None:
    """#288：UPDATE 的新标题须贯穿去重、影子索引及 USER.md 写回。"""
    from jiuwen_memory.common.tokenizer.tokenizer_impl.whitespace_tokenizer import (
        WhitespaceTokenizer,
    )
    from jiuwen_memory.construction.index_builder_impl.document_index_builder import (
        DocumentIndexBuilder,
    )
    from jiuwen_memory.storage.domain_store_impl import CompositeDomainStore
    from jiuwen_memory.storage.markdown_impl.local_markdown_store import LocalMarkdownStore
    from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import SqliteDocumentShadowIndex
    from jiuwen_memory.storage.store_manager_impl import CompositeStoreManager

    manager = CompositeStoreManager(
        markdown=LocalMarkdownStore(root=str(tmp_path)),
        shadow_index=SqliteDocumentShadowIndex(
            db_path=str(tmp_path / "shadow.db"), tokenizer=WhitespaceTokenizer()
        ),
    )
    domain = CompositeDomainStore(
        manager=manager, write_document=True,
        preferred_pipeline=RetrievalPipeline.RECALL_GET_RANK,
    )
    llm = _MockLLM(responses=["用户居住在杭州"])
    evolver = OrchestratingEvolver(
        extractor=NoopExtractor(), abstractor=NoopAbstractor(), associator=NoopAssociator(),
        index_builder=DocumentIndexBuilder(domain), storage=manager,
        message_store=_MemoryKVStore(), dedup=None, llm=llm,
    )
    existing = _make_unit("e1", "用户居住在上海")
    existing.system_metadata = {MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "上海居民"}
    domain.add(existing.scope, [existing])
    candidate = _make_unit("c1", "用户居住在杭州")
    candidate.system_metadata[MEMORY_CLASS_KEY] = "user_profile"
    if candidate_title is not None:
        candidate.system_metadata[MD_TITLE_KEY] = candidate_title
    result = EvolveResult()

    # 定向验证内部去重决策，避免模型路由影响此存储回归。
    # pylint: disable-next=protected-access
    evolver._apply_decision(candidate, DedupDecision.UPDATE, existing, 0.8, result)

    title = candidate_title or ""
    assert result.updated_ids == [existing.id]
    assert (tmp_path / "USER.md").read_text(encoding="utf-8") == (
        f"# {title}\n用户居住在杭州\n\n"
    )
    (updated,) = domain.get(existing.scope, [existing.id])
    assert updated.system_metadata[MD_TITLE_KEY] == title
    assert updated.content == "用户居住在杭州"
    assert existing.system_metadata[MD_TITLE_KEY] == "上海居民"
    # 验证测试替身的调用计数，防止额外模型调用。
    assert llm._call_count == 1  # pylint: disable=protected-access


def _create_stores():
    """创建内存 Store 实例。"""
    return {"kv": _MemoryKVStore(), "vector": _MemoryVectorStore()}


def _make_unit(
    unit_id: str,
    content: str,
    scope: Scope = _DEFAULT_SCOPE,
    tier: MemoryTier = MemoryTier.EPISODIC,
) -> MemoryUnit:
    """创建测试 MemoryUnit 并写入 KVStore + VectorStore。"""
    unit = MemoryUnit(
        id=unit_id,
        scope=scope,
        tier=tier,
        segments=[Segment(content=content, source=Modality.TEXT)],
        lifecycle=LifecycleState.ACTIVE,
        temporal=Temporal(
            t_message=datetime(2026, 1, 1 if unit_id.startswith("e") else 2, tzinfo=UTC)
        ),
    )
    return unit


def _index_unit(
    unit: MemoryUnit,
    kv: KVStore,
    vector_store: VectorStore,
    embedder: Embedder,
) -> None:
    """将 unit 写入 KVStore + VectorStore（模拟 IndexBuilder.build 的效果）。"""
    kv.insert(unit.scope, memory_key(unit.id), dumps(unit))
    vector = embedder.embed([unit.content])[0]
    record = VectorRecord(
        id=f"{unit.id}-0",
        vector=vector,
        metadata={"unit_id": unit.id, "tier": unit.tier.value, "seq": "0"},
    )
    vector_store.insert(unit.scope, [record])


# ---------------------------------------------------------------------------
# CONFLICT_CONSOLIDATE 落盘层（R1 / R2 / R3）
# ---------------------------------------------------------------------------


class _GroupedForwardBuilder(IndexBuilder):
    """最小直写构建器：批量路径写真源并逐条返回 COMMITTED（模拟 hybrid 的 forward 段）。"""

    def __init__(self, kv: KVStore) -> None:
        self._kv = kv

    @staticmethod
    def operator_type() -> OperatorType:
        return OperatorType.INDEX_BUILDER

    @staticmethod
    def health() -> None:
        return None

    @staticmethod
    def supports_grouped_build() -> bool:
        return True

    def build_grouped(self, units: list[MemoryUnit]) -> list[UnitCommitStatus]:
        for unit in units:
            self._kv.insert(unit.scope, memory_key(unit.id), dumps(unit))
        return [
            UnitCommitStatus(unit_id=unit.id, state=UnitCommitState.COMMITTED)
            for unit in units
        ]

    def build(
        self, units: list[MemoryUnit], *, mode: IndexWriteMode = IndexWriteMode.ALL
    ) -> None:
        for unit in units:
            self._kv.insert(unit.scope, memory_key(unit.id), dumps(unit))

    @staticmethod
    def update(
        units: list[MemoryUnit], *, mode: IndexWriteMode = IndexWriteMode.ALL
    ) -> None:
        pass

    @staticmethod
    def remove(
        units: list[MemoryUnit], *, mode: IndexRemoveMode = IndexRemoveMode.HARD
    ) -> None:
        pass

    @staticmethod
    def rebuild() -> None:
        pass


def test_grouped_property_write_feeds_conflict_clusters() -> None:
    """add 的 grouped 路径写入两条同实体属性后，CONFLICT_CONSOLIDATE 必须能成簇。"""
    stores = _create_stores()
    kv = stores["kv"]
    writer = SchemaPropertyIndexingBuilder(
        _GroupedForwardBuilder(kv), SchemaPropertyIndex(kv)
    )
    first = _schema_property("b1", "Jon is a banker")
    second = _schema_property("b2", "Jon is a teacher")
    writer.build_grouped([first, second])

    clusters_seen = []
    consolidator = ConflictConsolidator(kv=kv, llm=_MockLLM())
    original_cluster = consolidator.cluster

    def cluster(units):
        clusters = original_cluster(units)
        clusters_seen.extend(clusters)
        return clusters

    consolidator.cluster = cluster  # type: ignore[method-assign]
    evolver = _make_evolver(
        kv,
        stores["vector"],
        _HashEmbedder(),
        _MockLLM(),
        conflict_consolidator=consolidator,
    )

    evolver.evolve([first], EvolveMode.CONFLICT_CONSOLIDATE)

    assert clusters_seen, "grouped 写入的 property 必须能被反向索引展开成簇"
    assert {unit.id for unit in clusters_seen[0].memories} == {"b1", "b2"}


class _FakeConsolidator:
    """直接返回固定计划的假 consolidator（重载语义复用真源 KV）。"""

    def __init__(self, plan: ConsolidatePlan, kv) -> None:
        self._plan = plan
        self._kv = kv

    def plan(self, seeds):  # noqa: ARG002
        return self._plan

    def load_fresh(self, scope, unit_ids):
        return load_units(self._kv, scope, unit_ids)


def _schema_property(
    unit_id: str,
    content: str,
    *,
    entity_id: str = "E-jon",
    prop: str = "occupation",
    lifecycle: LifecycleState = LifecycleState.ACTIVE,
) -> MemoryUnit:
    return MemoryUnit(
        id=unit_id,
        scope=_DEFAULT_SCOPE,
        tier=MemoryTier.SEMANTIC,
        segments=[Segment(content=content, source=Modality.TEXT)],
        lifecycle=lifecycle,
        temporal=Temporal(),
        system_metadata={
            "extraction_mode": "schema",
            "schema_entity_id": entity_id,
            "schema_entity_name": "Jon",
            "schema_entity_type": "person",
            "schema_property_name": prop,
            "schema_property_operation": "set",
        },
    )


class TestConflictConsolidateApply:
    """验证 `_evolve_conflict_consolidate` 的落盘与标记语义。"""

    @staticmethod
    def test_additions_are_persisted_without_dedup():
        """产物（create/merge）直接落盘，不过相似去重——同内容也不会被 NOOP。"""
        stores = _create_stores()
        embedder = _HashEmbedder()

        seed = _schema_property("b1", "Jon is a banker")
        _index_unit(seed, stores["kv"], stores["vector"], embedder)

        # 产物与 seed 内容完全相同：若走 dedup 会被高相似 NOOP；直接落盘应保留
        prod = _schema_property("p1", "Jon is a banker")
        plan = ConsolidatePlan(run_id="run-1", additions=[prod], processed_unit_ids={"b1"})
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            embedder,
            _MockLLM(),
            conflict_consolidator=_FakeConsolidator(plan, stores["kv"]),
        )

        result = evolver.evolve([seed], EvolveMode.CONFLICT_CONSOLIDATE)

        assert "p1" in result.created_ids
        assert loads(stores["kv"].get(_DEFAULT_SCOPE, memory_key("p1"))) is not None
        # seed 本体内容不被产物影响，只追加 done 标记
        stored = loads(stores["kv"].get(_DEFAULT_SCOPE, memory_key("b1")))
        assert stored.content == "Jon is a banker"
        assert stored.system_metadata.get("consolidation_done_at")

    @staticmethod
    def test_retired_seed_is_not_marked():
        """被退役的 seed 不得打 done 标记（P7 按 retired_ids 排除）。"""
        stores = _create_stores()
        embedder = _HashEmbedder()

        seed = _schema_property("b1", "Jon is a banker")
        _index_unit(seed, stores["kv"], stores["vector"], embedder)

        plan = ConsolidatePlan(run_id="run-1", retire=[seed], processed_unit_ids={"b1"})
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            embedder,
            _MockLLM(),
            conflict_consolidator=_FakeConsolidator(plan, stores["kv"]),
        )

        evolver.evolve([seed], EvolveMode.CONFLICT_CONSOLIDATE)

        stored = loads(stores["kv"].get(_DEFAULT_SCOPE, memory_key("b1")))
        assert stored.lifecycle is LifecycleState.SUPERSEDED
        assert not stored.system_metadata.get("consolidation_done_at")

    @staticmethod
    def test_failed_cluster_not_marked():
        """R2：LLM 失败的簇（processed_unit_ids 为空）不得打 done 标记。"""
        stores = _create_stores()
        embedder = _HashEmbedder()

        seed = _schema_property("b1", "Jon is a banker")
        _index_unit(seed, stores["kv"], stores["vector"], embedder)

        # 模拟 plan 失败：无任何产出、processed_unit_ids 为空
        plan = ConsolidatePlan(run_id="run-x")
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            embedder,
            _MockLLM(),
            conflict_consolidator=_FakeConsolidator(plan, stores["kv"]),
        )

        evolver.evolve([seed], EvolveMode.CONFLICT_CONSOLIDATE)

        stored = loads(stores["kv"].get(_DEFAULT_SCOPE, memory_key("b1")))
        assert not stored.system_metadata.get("consolidation_done_at")

    @staticmethod
    def test_invalid_group_action_leaves_stored_units_active_and_retryable():
        stores = _create_stores()
        kv = stores["kv"]
        embedder = _HashEmbedder()
        units = [
            _schema_property("one", "A"),
            _schema_property("two", "B"),
            _schema_property("three", "C"),
        ]
        for unit in units:
            _index_unit(unit, kv, stores["vector"], embedder)
        relations = '{"issue_groups":[{"issue_type":"conflict","memory_ids":["mem1","mem2"]}]}'
        llm = _MockLLM([
            relations,
            '{"actions":[{"type":"archive","unit_id":"mem3"}]}',
            relations,
            '{"actions":[{"type":"archive","unit_id":"mem1"}]}',
        ])
        evolver = _make_evolver(
            kv, stores["vector"], embedder, llm,
            conflict_consolidator=ConflictConsolidator(kv=kv, llm=llm),
        )

        failed = evolver.evolve(units, EvolveMode.CONFLICT_CONSOLIDATE)

        assert not failed.superseded_ids
        for unit in load_units(kv, _DEFAULT_SCOPE, [u.id for u in units]):
            assert unit.lifecycle is LifecycleState.ACTIVE
            assert "consolidation_done_at" not in unit.system_metadata
        retried = evolver.evolve(units, EvolveMode.CONFLICT_CONSOLIDATE)
        assert retried.superseded_ids == ["one"]
        assert len(llm.messages) == 4
        for unit in load_units(kv, _DEFAULT_SCOPE, ["two", "three"]):
            assert unit.system_metadata["consolidation_done_at"]

    @staticmethod
    def test_expanded_cluster_member_is_marked():
        """簇内被展开拉入、但不在 seeds 里的老成员也要打标记，否则簇永不 settled。"""
        stores = _create_stores()
        embedder = _HashEmbedder()

        seed = _schema_property("b2", "Jon is a teacher")
        old = _schema_property("b1", "Jon is a banker")
        for unit in (seed, old):
            _index_unit(unit, stores["kv"], stores["vector"], embedder)

        plan = ConsolidatePlan(run_id="run-1", processed_unit_ids={"b1", "b2"})
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            embedder,
            _MockLLM(),
            conflict_consolidator=_FakeConsolidator(plan, stores["kv"]),
        )

        evolver.evolve([seed], EvolveMode.CONFLICT_CONSOLIDATE)

        for unit_id in ("b1", "b2"):
            stored = loads(stores["kv"].get(_DEFAULT_SCOPE, memory_key(unit_id)))
            assert stored.system_metadata.get("consolidation_done_at"), unit_id


# ---------------------------------------------------------------------------
# 测试类
# ---------------------------------------------------------------------------


class TestDedupAdd:
    """ADD 场景：无相似记忆或相似度低于阈值 → 直接落盘。"""

    @staticmethod
    def test_no_hits_returns_add():
        """VectorStore.search 返回空 → ADD（新事实）。"""
        stores = _create_stores()
        plugins = {"embedder": _HashEmbedder(), "llm": _MockLLM()}
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            plugins["embedder"],
            plugins["llm"],
        )

        candidate = _make_unit("c1", "用户偏好简洁回答风格")
        decision, existing, similarity = private(evolver, "_dedup_single")(candidate)

        assert decision == DedupDecision.ADD
        assert existing is None
        assert similarity == pytest.approx(0.0)

    @staticmethod
    def test_low_similarity_returns_add():
        """相似度低于 medium_threshold → ADD。"""
        stores = _create_stores()
        plugins = {"embedder": _HashEmbedder(), "llm": _MockLLM()}
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            plugins["embedder"],
            plugins["llm"],
            dedup_min_similarity=0.3,
            dedup_medium_similarity=0.7,
        )

        # 先索引一条已有记忆
        existing_unit = _make_unit("e1", "Python GIL 机制详解")
        _index_unit(existing_unit, stores["kv"], stores["vector"], plugins["embedder"])

        # 候选：与已有记忆不相似（hash embedder 下不同文本 cosine<1.0）
        candidate = _make_unit("c1", "用户偏好简洁回答风格")
        decision, existing, similarity = private(evolver, "_dedup_single")(candidate)

        # HashEmbedder 对不同文本产出不同向量，cosine 应低于 medium_threshold
        assert decision == DedupDecision.ADD

    @staticmethod
    def test_add_persisted_to_kv():
        """ADD 决策 → 候选落盘到 KVStore。"""
        stores = _create_stores()
        plugins = {"embedder": _HashEmbedder(), "llm": _MockLLM()}
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            plugins["embedder"],
            plugins["llm"],
        )

        candidates = [_make_unit("c1", "新事实")]
        result = private(evolver, "_dedup_batch")(candidates)

        assert result.created_ids == ["c1"]
        # 验证 KVStore 中有记录（evolver 落盘用 memory_key 前缀）
        unit = loads(stores["kv"].get(_DEFAULT_SCOPE, memory_key("c1")))
        assert unit is not None
        assert unit.id == "c1"


class TestDedupNoop:
    """NOOP 场景：候选与已有记忆完全重叠 → 跳过。"""

    @staticmethod
    def test_exact_duplicate_direct_noop():
        """完全相同且无实质差异 → direct NOOP（不写库）。"""
        stores = _create_stores()
        # HashEmbedder：同文本 → cosine=1.0，不同文本 → cosine<1.0
        # 需要构造同文本场景来触发高相似度
        llm = _MockLLM(responses=[json.dumps({"decision": "noop", "reason": "完全相同"})])
        plugins = {"embedder": _HashEmbedder(), "llm": llm}
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            plugins["embedder"],
            plugins["llm"],
        )

        # 先索引已有记忆
        existing_unit = _make_unit("e1", "用户偏好简洁回答风格")
        _index_unit(existing_unit, stores["kv"], stores["vector"], plugins["embedder"])

        # 候选：与已有记忆文本完全相同 → cosine=1.0 → direct NOOP
        candidate = _make_unit("c1", "用户偏好简洁回答风格")
        decision, existing, similarity = private(evolver, "_dedup_single")(candidate)

        assert decision == DedupDecision.NOOP
        assert existing is not None
        assert similarity >= 0.85
        assert private(llm, "_call_count") == 0

    @staticmethod
    def test_score_below_default_high_similarity_routes_to_llm():
        """默认 high=1.0：0.99 相似仍交 LLM，避免阈值短路语义更正。"""
        stores = _create_stores()
        llm = _MockLLM(responses=[json.dumps({"decision": "noop", "reason": "重复"})])
        plugins = {"embedder": _HashEmbedder(), "llm": llm}
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            plugins["embedder"],
            plugins["llm"],
        )
        existing = _make_unit("e1", "用户偏好简洁回答风格")
        candidate = _make_unit("c1", "用户偏好简洁回答风格")
        setattr(private(evolver, "_dedup"), "recall", lambda unit: [(existing, 0.99)])

        result = private(evolver, "_dedup_batch")([candidate])

        assert private(llm, "_call_count") == 1
        assert result.created_ids == []

    @staticmethod
    def test_noop_not_written_to_kv():
        """NOOP → 候选不写入 KVStore。"""
        stores = _create_stores()
        llm = _MockLLM(responses=[json.dumps({"decision": "noop", "reason": "完全相同"})])
        plugins = {"embedder": _HashEmbedder(), "llm": llm}
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            plugins["embedder"],
            plugins["llm"],
        )

        existing_unit = _make_unit("e1", "用户偏好简洁回答风格")
        _index_unit(existing_unit, stores["kv"], stores["vector"], plugins["embedder"])

        candidates = [_make_unit("c1", "用户偏好简洁回答风格")]
        result = private(evolver, "_dedup_batch")(candidates)

        assert result.created_ids == []
        assert result.updated_ids == []
        assert result.superseded_ids == []
        # 候选 id 不在 KVStore 中（NOOP 不落盘）
        with pytest.raises(NotFoundError):
            stores["kv"].get(_DEFAULT_SCOPE, memory_key("c1"))


class TestDedupDirectNoopDelta:
    """高相似但有实质差异时，不走 direct_noop，改走 LLM。"""

    @staticmethod
    def test_high_similarity_month_change_routes_to_llm():
        stores = _create_stores()
        llm = _MockLLM(
            responses=[json.dumps({"decision": "supersede", "existing_id": "e1", "reason": "更新"})]
        )
        plugins = {"embedder": _HashEmbedder(), "llm": llm}
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            plugins["embedder"],
            plugins["llm"],
            dedup_high_similarity=0.9,
        )
        existing_unit = _make_unit("existing-real-1", "会议定于3月举行")
        _index_unit(existing_unit, stores["kv"], stores["vector"], plugins["embedder"])
        candidate = _make_unit("candidate-real-1", "会议定于5月举行")

        def fake_recall(unit: MemoryUnit):
            return [(existing_unit, 0.95)]

        setattr(private(evolver, "_dedup"), "recall", fake_recall)

        decision, existing, similarity = private(evolver, "_dedup_single")(candidate)

        assert private(llm, "_call_count") == 1, "有实质差异时应走 LLM 而非 direct_noop"
        assert decision == DedupDecision.SUPERSEDE
        assert existing.id == "existing-real-1"
        assert similarity == pytest.approx(0.95)

    @staticmethod
    def test_high_similarity_month_change_routes_to_llm_in_batch():
        """_dedup_batch 路径：高相似但有月份差异 → 不入 direct_noop，改入 need_llm。"""
        stores = _create_stores()
        llm = _MockLLM(
            responses=[json.dumps({"decision": "supersede", "existing_id": "e1", "reason": "更新"})]
        )
        plugins = {"embedder": _HashEmbedder(), "llm": llm}
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            plugins["embedder"],
            plugins["llm"],
            dedup_high_similarity=0.9,
        )
        existing_unit = _make_unit("existing-real-1", "会议定于3月举行")
        _index_unit(existing_unit, stores["kv"], stores["vector"], plugins["embedder"])
        candidate = _make_unit("candidate-real-1", "会议定于5月举行")

        def fake_recall(unit: MemoryUnit):
            return [(existing_unit, 0.95)]

        setattr(private(evolver, "_dedup"), "recall", fake_recall)

        result = private(evolver, "_dedup_batch")([candidate])

        assert private(llm, "_call_count") == 1, "有实质差异时 batch 应走 LLM"
        assert result.superseded_ids == ["existing-real-1"]
        assert result.created_ids == ["candidate-real-1"]
        assert result.updated_ids == []


class TestDedupLLMTargetSelection:
    """LLM 明确指定的旧单元必须覆盖默认最高相似项。"""

    @pytest.mark.parametrize(
        "prompt", [_DEDUP_SYSTEM_PROMPT, _DEDUP_BATCH_SYSTEM_PROMPT]
    )
    def test_prompt_requires_existing_target(self, prompt: str):
        assert '"existing_id"' in prompt
        assert "MUST be non-null" in prompt
        assert "highest similarity score" in prompt

    @pytest.mark.parametrize("existing_id", [None, "e999"])
    def test_modifying_decision_target_validation(
        self,
        existing_id: str | None,
    ):
        stores = _create_stores()
        payload = {"decision": "supersede", "reason": "目标缺失或非法"}
        if existing_id is not None:
            payload["existing_id"] = existing_id
        llm = _MockLLM(responses=[json.dumps(payload)])
        plugins = {"embedder": _HashEmbedder(), "llm": llm}
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            plugins["embedder"],
            plugins["llm"],
        )
        existing = _make_unit("existing-real-1", "中午吃了麦当劳")
        _index_unit(existing, stores["kv"], stores["vector"], plugins["embedder"])
        candidate = _make_unit("candidate-real-1", "中午实际吃了汉堡王")

        setattr(
            private(evolver, "_dedup"),
            "recall",
            lambda unit: [(existing, 0.95)],
        )

        result = private(evolver, "_dedup_batch")([candidate])

        assert result.created_ids == ["candidate-real-1"]
        if existing_id is None:
            assert result.superseded_ids == ["existing-real-1"]
            expected_lifecycle = LifecycleState.SUPERSEDED
        else:
            assert result.superseded_ids == []
            expected_lifecycle = LifecycleState.ACTIVE
        assert loads(
            stores["kv"].get(_DEFAULT_SCOPE, memory_key("existing-real-1"))
        ).lifecycle == expected_lifecycle

    @staticmethod
    def test_batch_uses_unique_existing_references_and_rejects_cross_candidate_target():
        stores = _create_stores()
        llm = _MockLLM(responses=[
            json.dumps([
                {"candidate_id": "c1", "decision": "add", "existing_id": None},
                {"candidate_id": "c2", "decision": "update", "existing_id": "e1"},
            ])
        ])
        evolver = _make_evolver(
            stores["kv"], stores["vector"], _HashEmbedder(), llm,
        )
        first = _make_unit("candidate-real-1", "用户喜欢咖啡")
        second = _make_unit("candidate-real-2", "用户住在杭州")
        first_hit = _make_unit("existing-real-1", "用户喝咖啡")
        second_hit = _make_unit("existing-real-2", "用户住在上海")
        targets: dict[str, MemoryUnit] = {}

        result = evolver._llm_dedup_decide_batch(  # pylint: disable=protected-access
            [
                (first, [(first_hit, 0.8)]),
                (second, [(second_hit, 0.8)]),
            ],
            targets=targets,
        )

        prompt = "\n".join(message.content for message in llm.messages[0])
        assert prompt.count("e|e1|") == 1
        assert prompt.count("e|e2|") == 1
        assert first.id not in prompt
        assert second.id not in prompt
        assert first_hit.id not in prompt
        assert second_hit.id not in prompt
        assert result == {
            first.id: DedupDecision.ADD,
            second.id: DedupDecision.ADD,
        }
        assert targets == {}, "e1 只属于第一个候选，第二个候选不得跨块引用"


class TestDedupSupersede:
    """SUPERSEDE 场景：新版替代旧版 → 新版落盘 + 旧版标记 SUPERSEDED。"""

    @staticmethod
    def test_supersede_marks_old_superseded():
        """SUPERSEDE → 新版落盘 + 旧版 lifecycle=SUPERSEDED。

        HashEmbedder 对同文本产出 cosine=1.0，不同文本 cosine 极低。
        所以用同文本触发高相似度，LLM 判定 supersede 来测试。
        """
        stores = _create_stores()
        llm = _MockLLM(
            responses=[
                json.dumps({"decision": "supersede", "existing_id": "e1", "reason": "新版更完整"})
            ]
        )
        plugins = {"embedder": _HashEmbedder(), "llm": llm}
        # 抬高 high 阈值（>1.0），让同文本 cosine=1.0 落入 medium~high 的 LLM 判定区间，
        # 强制走 mock LLM 判 supersede（否则 1.0≥high 会被短路成 NOOP 跳过 LLM）。
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            plugins["embedder"],
            plugins["llm"],
            dedup_high_similarity=1.01,
        )

        # 先索引旧版记忆
        old_unit = _make_unit("e1", "用户偏好简洁回答风格")
        _index_unit(old_unit, stores["kv"], stores["vector"], plugins["embedder"])

        # 候选：与旧版**同文本** → cosine=1.0 → LLM 判定 supersede
        candidate = _make_unit("c1", "用户偏好简洁回答风格")
        result = private(evolver, "_dedup_batch")([candidate])

        assert "c1" in result.created_ids
        assert "e1" in result.superseded_ids

        # 验证旧版 lifecycle 已变更
        old_from_kv = loads(stores["kv"].get(_DEFAULT_SCOPE, memory_key("e1")))
        assert old_from_kv.lifecycle == LifecycleState.SUPERSEDED
        assert old_from_kv.temporal.t_invalid is not None

        # 验证新版已落盘
        new_from_kv = loads(stores["kv"].get(_DEFAULT_SCOPE, memory_key("c1")))
        assert new_from_kv.supersedes == "e1"


class TestDedupUpdate:
    """UPDATE 场景：候选补充已有记忆 → LLM 合成新旧 content → 更新已有 unit。"""

    @staticmethod
    def test_update_merges_content():
        """UPDATE → 已有 unit 的 content 被更新为合成版本。

        HashEmbedder 同文本 → cosine=1.0，LLM 先判定 update 再 merge。
        """
        stores = _create_stores()
        merge_content = "用户偏好简洁回答风格，不喜欢冗长解释"
        llm = _MockLLM(
            responses=[
                json.dumps({"decision": "update", "existing_id": "e1", "reason": "补充"}),
                merge_content,  # 第二次调用：merge content
            ]
        )
        plugins = {"embedder": _HashEmbedder(), "llm": llm}
        # 抬高 high 阈值（>1.0），让同文本 cosine=1.0 落入 LLM 判定区间走 update+merge，
        # 否则 1.0≥high 会被短路成 NOOP（merge_content 也就不会被调用）。
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            plugins["embedder"],
            plugins["llm"],
            dedup_high_similarity=1.01,
        )

        # 先索引已有记忆
        existing_unit = _make_unit("e1", "用户偏好简洁回答风格")
        _index_unit(existing_unit, stores["kv"], stores["vector"], plugins["embedder"])

        # 候选：与已有记忆**同文本**触发 cosine=1.0 → LLM 判定 update
        candidate = _make_unit("c1", "用户偏好简洁回答风格")
        result = private(evolver, "_dedup_batch")([candidate])

        assert "e1" in result.updated_ids
        assert "c1" not in result.created_ids

        # 验证已有 unit 的 content 已被更新
        updated = loads(stores["kv"].get(_DEFAULT_SCOPE, memory_key("e1")))
        assert merge_content in updated.content

        # 验证 provenance 包含候选 id
        assert "c1" in updated.provenance

    @staticmethod
    def test_update_empty_merge_falls_back_to_concatenation():
        """UPDATE 但合并结果为空串 → 视同合并失败，降级拼接新旧内容（Issue #189）。

        LLM 输出抖动返回 200 + 空 content：降级路径产出拼接文本，
        真源不得被空串静默清空。
        """
        stores = _create_stores()
        llm = _MockLLM(
            responses=[
                json.dumps({"decision": "update", "existing_id": "e1", "reason": "候选补充信息"}),
                "",  # 第二次调用（merge content）：HTTP 200 但 content 为空
            ]
        )
        plugins = {"embedder": _HashEmbedder(), "llm": llm}
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            plugins["embedder"],
            plugins["llm"],
            dedup_high_similarity=1.01,
        )

        existing_unit = _make_unit("e1", "用户偏好简洁回答风格")
        _index_unit(existing_unit, stores["kv"], stores["vector"], plugins["embedder"])

        candidate = _make_unit("c1", "用户偏好简洁回答风格")
        result = private(evolver, "_dedup_batch")([candidate])

        # UPDATE 照常执行，但 content 为降级拼接（非空串）
        assert result.updated_ids == ["e1"]
        assert result.created_ids == []

        # 真源内容 = 新旧拼接，未被空串覆写
        kept = loads(stores["kv"].get(_DEFAULT_SCOPE, memory_key("e1")))
        assert kept.content == "用户偏好简洁回答风格\n用户偏好简洁回答风格"


class TestDedupDegradation:
    """降级场景：Embedder/VectorStore/LLM 不可用时的行为。"""

    @staticmethod
    def test_embedder_failure_fallback_add():
        """Embedder 失败 → 全部 ADD（跳过去重）。"""
        stores = _create_stores()
        plugins = {"embedder": _HashEmbedder(), "llm": _MockLLM()}
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            plugins["embedder"],
            plugins["llm"],
        )

        candidate = _make_unit("c1", "测试内容")

        # 手动让 embedder 失败
        def failing_embed(texts):
            raise RuntimeError("Embedder unavailable")

        private(private(evolver, "_dedup"), "_embedder").embed = failing_embed

        decision, existing, similarity = private(evolver, "_dedup_single")(candidate)
        assert decision == DedupDecision.ADD
        assert similarity == pytest.approx(0.0)

    @staticmethod
    def test_vector_store_failure_fallback_add():
        """VectorStore.search 失败 → 全部 ADD。"""
        stores = _create_stores()
        plugins = {"embedder": _HashEmbedder(), "llm": _MockLLM()}
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            plugins["embedder"],
            plugins["llm"],
        )

        candidate = _make_unit("c1", "测试内容")

        # 手动让 VectorStore.search 失败
        def failing_search(scope, query):
            raise RuntimeError("VectorStore unavailable")

        private(private(evolver, "_dedup"), "_vector_store").search = failing_search

        decision, existing, similarity = private(evolver, "_dedup_single")(candidate)
        assert decision == DedupDecision.ADD

    @staticmethod
    def test_llm_failure_rule_based_fallback():
        """LLM 失败 → 按 cosine 阈值规则判定（高相似→NOOP，中相似→SUPERSEDE）。"""
        stores = _create_stores()
        plugins = {"embedder": _HashEmbedder(), "llm": _MockLLM()}
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            plugins["embedder"],
            plugins["llm"],
            dedup_high_similarity=0.85,
            dedup_medium_similarity=0.7,
        )

        # 索引已有记忆
        existing_unit = _make_unit("e1", "用户偏好简洁回答风格")
        _index_unit(existing_unit, stores["kv"], stores["vector"], plugins["embedder"])

        # 手动让 LLM 失败
        def failing_chat(messages, **options):
            raise RuntimeError("LLM unavailable")

        private(evolver, "_llm").chat = failing_chat

        # 候选与已有记忆文本相同 → cosine=1.0 ≥ high_threshold → 降级判定 NOOP
        candidate = _make_unit("c1", "用户偏好简洁回答风格")
        decision, existing, similarity = private(evolver, "_dedup_single")(candidate)

        assert decision == DedupDecision.NOOP
        assert similarity >= 0.85

    @staticmethod
    def test_llm_json_parse_failure_fallback_add():
        """LLM 返回非 JSON → 降级为 ADD。"""
        stores = _create_stores()
        llm = _MockLLM(responses=["I think this is a duplicate"])  # 非 JSON
        plugins = {"embedder": _HashEmbedder(), "llm": llm}
        # 抬高 high 阈值（>1.0），让同文本 cosine=1.0 落入 LLM 判定区间，
        # 才会真的调用 LLM 并触发"返回非 JSON → fallback ADD"路径；
        # 否则 1.0≥high 直接短路 NOOP，LLM 根本不被调用，测不到降级。
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            plugins["embedder"],
            plugins["llm"],
            dedup_high_similarity=1.01,
        )

        # 索引已有记忆
        existing_unit = _make_unit("e1", "用户偏好简洁回答风格")
        _index_unit(existing_unit, stores["kv"], stores["vector"], plugins["embedder"])

        candidate = _make_unit("c1", "用户偏好简洁回答风格")
        decision, existing, similarity = private(evolver, "_dedup_single")(candidate)

        # LLM 返回非 JSON → fallback ADD
        assert decision == DedupDecision.ADD


class TestDedupSelfFilter:
    """候选自身过滤：候选自身的向量记录不应被召回。"""

    @staticmethod
    def test_self_vectors_filtered_from_hits():
        """候选自身的 chunk 向量记录被过滤掉 → 不误判为 NOOP。"""
        stores = _create_stores()
        plugins = {"embedder": _HashEmbedder(), "llm": _MockLLM()}
        evolver = _make_evolver(
            stores["kv"],
            stores["vector"],
            plugins["embedder"],
            plugins["llm"],
        )

        # 先索引候选自身的向量记录（模拟候选已被写入 VectorStore）
        candidate = _make_unit("c1", "测试内容")
        vector = plugins["embedder"].embed([candidate.content])[0]
        record = VectorRecord(
            id=f"{candidate.id}-0",
            vector=vector,
            metadata={"unit_id": candidate.id, "tier": candidate.tier.value},
        )
        stores["vector"].insert(candidate.scope, [record])

        # 候选自身的向量会被过滤掉（因为 id 以 "c1-" 开头）
        decision, existing, similarity = private(evolver, "_dedup_single")(candidate)

        assert decision == DedupDecision.ADD
        assert existing is None


class TestDedupMiddleFilter:
    """中期记忆过滤：dedup.recall 不召回 metadata.middle=true 的命中 unit。

    场景：Engine.write middle=true 把原文落 /memory/ + tier=WORKING + 立即建索引
    （让原文可召回）。后续 evolver EXTRACT 派生 candidate 走 _dedup_batch，
    dedup.recall 会召回与派生语义接近的中期原文——派生本就是从原文抽取的
    事实陈述，语义必然接近 → LLM dedup 判 NOOP → 派生丢失。

    修复：dedup.recall 聚合阶段过滤 metadata.middle=true 命中——中期原文是
    "待 MiddleToLongJob 处理的缓冲态输入"，不进 dedup 对照池，dedup 只查
    "派生是否与已沉淀长期记忆重复"。
    """

    @staticmethod
    def test_middle_marked_unit_not_in_recall_hits():
        """中期原文（metadata.middle=true）不应进 dedup.recall 的命中列表。"""
        from jiuwen_memory.construction.dedup_impl.vector_dedup import VectorDedup

        stores = _create_stores()
        embedder = _HashEmbedder()
        dedup = VectorDedup(
            storage=make_storage(kv=stores["kv"], vector=stores["vector"]),
            embedder=embedder,
            min_similarity=0.0,  # 不过滤低分，便于断言中期原文是否被召回
            top_k=10,
            tier_filter=False,
            scope_filter=False,
        )

        # 中期原文（被打了 middle=true 标记——Engine.write middle 路径的行为）
        middle_unit = _make_unit("mid-1", "dave enjoys hiking on weekends")
        middle_unit.system_metadata["middle"] = "true"
        _index_unit(middle_unit, stores["kv"], stores["vector"], embedder)

        # 派生 candidate——语义接近中期原文（同人物 + 同事件）
        # 真实 LLM extractor 从原文抽取派生，措辞必然高度重叠
        candidate = _make_unit("c1", "Dave likes to go hiking on weekends.")

        hits = dedup.recall(candidate)

        # 关键断言：中期原文 mid-1 不应出现在 hits 里——被 metadata.middle=true 过滤
        hit_ids = {u.id for u, _ in hits}
        assert "mid-1" not in hit_ids, (
            f"中期原文 mid-1 不应进 dedup 命中——派生与其源原文不应判重，"
            f"got hits={hit_ids}"
        )

    @staticmethod
    def test_long_term_unit_still_in_recall_hits():
        """长期记忆（无 middle 标记）仍应正常进 dedup.recall 命中——修复不应误伤。"""
        from jiuwen_memory.construction.dedup_impl.vector_dedup import VectorDedup

        stores = _create_stores()
        embedder = _HashEmbedder()
        dedup = VectorDedup(
            storage=make_storage(kv=stores["kv"], vector=stores["vector"]),
            embedder=embedder,
            min_similarity=0.0,
            top_k=10,
            tier_filter=False,
            scope_filter=False,
        )

        # 长期记忆（无 middle 标记——已沉淀的派生记忆）
        long_unit = _make_unit("long-1", "Dave likes to go hiking on weekends.")
        _index_unit(long_unit, stores["kv"], stores["vector"], embedder)

        # 派生 candidate——与长期记忆文本完全相同 → 应触发 NOOP（这才是真重复）
        candidate = _make_unit("c1", "Dave likes to go hiking on weekends.")
        hits = dedup.recall(candidate)

        hit_ids = {u.id for u, _ in hits}
        assert "long-1" in hit_ids, (
            f"长期记忆 long-1 应正常进 dedup 命中——这才是要查的真重复，"
            f"got hits={hit_ids}"
        )

    @staticmethod
    def test_keyword_dedup_filters_middle_marked_unit():
        """KeywordDedup 同样应过滤中期记忆——与 VectorDedup 行为一致。"""
        from jiuwen_memory.common.tokenizer.tokenizer_impl.whitespace_tokenizer import (
            WhitespaceTokenizer,
        )
        from jiuwen_memory.construction.dedup_impl.keyword_dedup import KeywordDedup
        from jiuwen_memory.storage.fulltext_impl.in_memory_fulltext_store import (
            InMemoryFulltextStore,
        )
        from jiuwen_memory.storage.types import Document

        kv = _MemoryKVStore()
        fulltext = InMemoryFulltextStore(tokenizer=WhitespaceTokenizer())
        dedup = KeywordDedup(
            storage=make_storage(kv=kv, fulltext=fulltext),
            min_similarity=0.0,
            top_k=10,
            tier_filter=False,
            scope_filter=False,
        )

        # 中期原文
        middle_unit = _make_unit("mid-1", "dave enjoys hiking on weekends")
        middle_unit.system_metadata["middle"] = "true"
        kv.insert(middle_unit.scope, memory_key(middle_unit.id), dumps(middle_unit))
        fulltext.insert(
            middle_unit.scope,
            [Document(id=middle_unit.id, text=middle_unit.content)],
        )

        # 派生 candidate
        candidate = _make_unit("c1", "Dave likes to go hiking on weekends.")
        hits = dedup.recall(candidate)

        hit_ids = {u.id for u, _ in hits}
        assert "mid-1" not in hit_ids, (
            f"KeywordDedup 也应过滤中期原文 mid-1，got hits={hit_ids}"
        )


class TestDedupMemoryTypeIsolation:
    """类型隔离（mem2.0 §2.3「去重按类型隔离」）：对话记忆与经验不互判为重复。

    复现作者记录与复现要求都建立在「去重能把同类认作同一条」之上——把一条
    对话记忆记成经验的一次复现会污染计数。候选是隔离类型时只对照同类；其余
    候选排除两类隔离条目。两条召回路（vector / keyword）同一语义。
    """

    @staticmethod
    def test_vector_dedup_excludes_experience_from_chat_candidate():
        """对话候选不召回同空间同文本的经验条目（内存后端不消费下推谓词，
        靠加载后复核兜底）。
        """
        from jiuwen_memory.construction.dedup_impl.vector_dedup import VectorDedup

        stores = _create_stores()
        embedder = _HashEmbedder()
        dedup = VectorDedup(
            storage=make_storage(kv=stores["kv"], vector=stores["vector"]),
            embedder=embedder,
            min_similarity=0.0,
            top_k=10,
            tier_filter=False,
            scope_filter=False,
        )

        experience = _make_unit("exp-1", "Dave likes to go hiking on weekends.")
        experience.system_metadata["memory_type"] = "experience"
        _index_unit(experience, stores["kv"], stores["vector"], embedder)

        candidate = _make_unit("c1", "Dave likes to go hiking on weekends.")
        hits = dedup.recall(candidate)

        hit_ids = {u.id for u, _ in hits}
        assert "exp-1" not in hit_ids, (
            f"对话候选不得召回经验条目——跨类型误判会污染复现计数，got hits={hit_ids}"
        )

    @staticmethod
    def test_vector_dedup_experience_candidate_matches_same_type():
        """经验候选仍召回同类的经验条目——隔离不是把经验挡在去重之外。"""
        from jiuwen_memory.construction.dedup_impl.vector_dedup import VectorDedup

        stores = _create_stores()
        embedder = _HashEmbedder()
        dedup = VectorDedup(
            storage=make_storage(kv=stores["kv"], vector=stores["vector"]),
            embedder=embedder,
            min_similarity=0.0,
            top_k=10,
            tier_filter=False,
            scope_filter=False,
        )

        experience = _make_unit("exp-1", "Dave likes to go hiking on weekends.")
        experience.system_metadata["memory_type"] = "experience"
        _index_unit(experience, stores["kv"], stores["vector"], embedder)

        candidate = _make_unit("c1", "Dave likes to go hiking on weekends.")
        candidate.system_metadata["memory_type"] = "experience"
        hits = dedup.recall(candidate)

        hit_ids = {u.id for u, _ in hits}
        assert "exp-1" in hit_ids, (
            f"经验候选应召回同类经验条目——经验的重现由它识别，got hits={hit_ids}"
        )

    @staticmethod
    def test_keyword_dedup_excludes_experience_from_chat_candidate():
        """KeywordDedup 同一类型隔离语义——倒排路同样在加载后过滤。"""
        from jiuwen_memory.common.tokenizer.tokenizer_impl.whitespace_tokenizer import (
            WhitespaceTokenizer,
        )
        from jiuwen_memory.construction.dedup_impl.keyword_dedup import KeywordDedup
        from jiuwen_memory.storage.fulltext_impl.in_memory_fulltext_store import (
            InMemoryFulltextStore,
        )
        from jiuwen_memory.storage.types import Document

        kv = _MemoryKVStore()
        fulltext = InMemoryFulltextStore(tokenizer=WhitespaceTokenizer())
        dedup = KeywordDedup(
            storage=make_storage(kv=kv, fulltext=fulltext),
            min_similarity=0.0,
            top_k=10,
            tier_filter=False,
            scope_filter=False,
        )

        experience = _make_unit("exp-1", "dave enjoys hiking on weekends")
        experience.system_metadata["memory_type"] = "experience"
        kv.insert(experience.scope, memory_key(experience.id), dumps(experience))
        fulltext.insert(
            experience.scope,
            [Document(id=experience.id, text=experience.content)],
        )

        candidate = _make_unit("c1", "Dave likes to go hiking on weekends.")
        hits = dedup.recall(candidate)

        hit_ids = {u.id for u, _ in hits}
        assert "exp-1" not in hit_ids, (
            f"KeywordDedup 的对话候选同样不得召回经验条目，got hits={hit_ids}"
        )


class TestDedupEvolveExtract:
    """EXTRACT 模式集成：Extractor 产出 → 去重 → EvolveResult。"""

    @staticmethod
    def test_extract_with_dedup():
        """EXTRACT 模式完整流程：extract → dedup → result。"""
        stores = _create_stores()
        plugins = {"embedder": _HashEmbedder(), "llm": _MockLLM()}

        # 使用真实 MockExtractor（返回候选列表）
        class SimpleExtractor(Extractor):
            def operator_type(self) -> OperatorType:
                return OperatorType.EXTRACTOR

            def health(self) -> None:
                return None

            def extract(self, units, *, context=None):
                return [
                    _make_unit("ext-1", "用户偏好简洁回答风格"),
                    _make_unit("ext-2", "Python 的 GIL 机制"),
                ]

        from jiuwen_memory.construction.dedup_impl.vector_dedup import VectorDedup

        dedup = VectorDedup(
            storage=make_storage(kv=stores["kv"], vector=stores["vector"]),
            embedder=plugins["embedder"],
        )
        storage = make_storage(
            kv=stores["kv"], vector=stores["vector"], graph=NoopGraphStore()
        )
        evolver = OrchestratingEvolver(
            extractor=SimpleExtractor(),
            abstractor=NoopAbstractor(),
            associator=NoopAssociator(),
            index_builder=NoopIndexBuilder(storage.domain_store()),
            storage=storage,
            message_store=storage.kv(),
            dedup=dedup,
            llm=plugins["llm"],
        )

        # 输入两条原始 unit
        input_units = [
            _make_unit("u1", "用户讨论了简洁回答风格"),
            _make_unit("u2", "用户讨论了 Python GIL"),
        ]

        result = evolver.evolve(input_units, EvolveMode.EXTRACT)

        # Extractor 产出的两条候选走去重，无已有记忆 → 全部 ADD
        assert len(result.created_ids) == 2
        assert "ext-1" in result.created_ids
        assert "ext-2" in result.created_ids


class TestDedupImportanceMax:
    """重要度 F12：UPDATE/SUPERSEDE 合并时重要度取 max（只增不减）。"""

    @staticmethod
    def _run(decision: str, existing_importance, candidate_importance):
        stores = _create_stores()
        responses = [json.dumps({"decision": decision, "reason": "test"})]
        if decision == "update":
            responses.append("合并后的内容")
        embedder = _HashEmbedder()
        evolver = _make_evolver(
            stores["kv"], stores["vector"], embedder, _MockLLM(responses=responses),
            dedup_high_similarity=1.01,
        )
        existing = _make_unit("e1", "用户偏好简洁回答风格")
        if existing_importance is not None:
            existing.system_metadata["importance"] = existing_importance
        _index_unit(existing, stores["kv"], stores["vector"], embedder)
        candidate = _make_unit("c1", "用户偏好简洁回答风格")
        if candidate_importance is not None:
            candidate.system_metadata["importance"] = candidate_importance
        private(evolver, "_dedup_batch")([candidate])
        stored_id = "e1" if decision == "update" else "c1"
        return loads(stores["kv"].get(_DEFAULT_SCOPE, memory_key(stored_id)))

    def test_update_takes_max_importance(self):
        merged = self._run("update", "0.50", "0.85")
        assert merged.system_metadata["importance"] == "0.85"

    def test_update_preserves_higher_importance_when_candidate_lower(self):
        merged = self._run("update", "0.95", "0.30")
        assert merged.system_metadata["importance"] == "0.95"

    def test_update_importance_fallback_when_existing_missing(self):
        merged = self._run("update", None, "0.80")
        assert merged.system_metadata["importance"] == "0.80"

    def test_update_compares_importance_numerically(self):
        # 字符串字典序下 "0.5" > "0.45" 成立但 "0.5" > "0.95" 也成立——须按数值取 max。
        merged = self._run("update", "0.5", "0.95")
        assert merged.system_metadata["importance"] == "0.95"

    def test_update_without_any_importance_writes_nothing(self):
        merged = self._run("update", None, None)
        assert "importance" not in merged.system_metadata

    def test_supersede_takes_max_importance(self):
        replacement = self._run("supersede", "0.50", "0.85")
        assert replacement.system_metadata["importance"] == "0.85"

    def test_supersede_preserves_higher_importance_when_candidate_lower(self):
        replacement = self._run("supersede", "0.90", "0.30")
        assert replacement.system_metadata["importance"] == "0.90"


class TestDedupOriginPreserved:
    """重要度 F12：UPDATE 合并保留被合并 existing 的 origin；SUPERSEDE 由新版本自带 origin。"""

    @staticmethod
    def _run(decision: str, existing_origin, candidate_origin):
        stores = _create_stores()
        responses = [json.dumps({"decision": decision, "reason": "test"})]
        if decision == "update":
            responses.append("合并后的内容")
        embedder = _HashEmbedder()
        evolver = _make_evolver(
            stores["kv"], stores["vector"], embedder, _MockLLM(responses=responses),
            dedup_high_similarity=1.01,
        )
        existing = _make_unit("e1", "用户偏好简洁回答风格")
        if existing_origin is not None:
            existing.system_metadata["origin"] = existing_origin
        _index_unit(existing, stores["kv"], stores["vector"], embedder)
        candidate = _make_unit("c1", "用户偏好简洁回答风格")
        if candidate_origin is not None:
            candidate.system_metadata["origin"] = candidate_origin
        private(evolver, "_dedup_batch")([candidate])
        stored_id = "e1" if decision == "update" else "c1"
        return loads(stores["kv"].get(_DEFAULT_SCOPE, memory_key(stored_id)))

    def test_update_keeps_existing_origin_when_candidate_differs(self):
        merged = self._run("update", "original", "inferred")
        assert merged.system_metadata["origin"] == "original"

    def test_update_keeps_existing_inferred_origin(self):
        merged = self._run("update", "inferred", "original")
        assert merged.system_metadata["origin"] == "inferred"

    def test_update_does_not_borrow_candidate_origin_when_existing_missing(self):
        # 存量数据无 origin 时不猜：借候选的 inferred 可能把原文误标为派生。
        merged = self._run("update", None, "inferred")
        assert "origin" not in merged.system_metadata

    def test_supersede_keeps_candidate_origin(self):
        replacement = self._run("supersede", "original", "inferred")
        assert replacement.system_metadata["origin"] == "inferred"


class _EdgeCollectingGraph(NoopGraphStore):
    def __init__(self) -> None:
        self.edges: list[tuple[str, str]] = []

    def insert(self, scope, nodes=None, edges=None):
        for edge in edges or []:
            if edge.source == "deleted":
                raise MissingShardPlacementError([edge.source])
            self.edges.append((edge.source, edge.target))


def test_persist_graph_skips_only_bad_edge() -> None:
    evolver = object.__new__(OrchestratingEvolver)
    graph = _EdgeCollectingGraph()
    set_private(evolver, "_graph", graph)
    set_private(evolver, "_privacy", None)
    unit = _make_unit("e-good", "good")

    private_method(evolver, "_persist_graph")(
        [unit],
        [
            Relation("deleted", "e-good", "related"),
            Relation("e-good", "e-other", "related"),
        ],
    )

    assert graph.edges == [("e-good", "e-other")]


class _FixedRecallDedup:
    """返回预置 (unit, score) 命中的去重召回桩，便于精确测试低分共享标识分支。"""

    def __init__(self, hits: list[tuple[MemoryUnit, float]]) -> None:
        self._hits = hits

    def recall(self, _candidate: MemoryUnit) -> list[tuple[MemoryUnit, float]]:
        return list(self._hits)


def _make_fixed_recall_evolver(
    hits: list[tuple[MemoryUnit, float]],
    llm: _MockLLM,
    *,
    dedup_medium_similarity: float = 0.7,
) -> tuple[OrchestratingEvolver, dict]:
    stores = _create_stores()
    storage = make_storage(kv=stores["kv"], vector=stores["vector"], graph=NoopGraphStore())
    for unit, _ in hits:
        storage.domain_store().add(unit.scope, [unit])
    evolver = OrchestratingEvolver(
        extractor=NoopExtractor(),
        abstractor=NoopAbstractor(),
        associator=NoopAssociator(),
        index_builder=NoopIndexBuilder(storage.domain_store()),
        storage=storage,
        message_store=storage.kv(),
        dedup=_FixedRecallDedup(hits),  # type: ignore[arg-type]
        llm=llm,
        dedup_medium_similarity=dedup_medium_similarity,
    )
    return evolver, stores


class TestExactIdentifierLowSimilarityFallback:
    """词面稀释导致 score < dedup_medium_similarity 时，共享精确邮箱/URL 仍交 LLM 判重。"""

    @staticmethod
    def test_batch_shared_email_below_medium_routes_to_llm_and_updates() -> None:
        existing = _make_unit("e-464ccb0e", "用户提到的收件人邮箱地址是 chenruikai@huawei.com。")
        candidate = _make_unit(
            "c-543fa1b0",
            "用户提到的收件人“华为邮箱”具体地址为 "
            "chenruikai@huawei.com（基于上下文及助手执行结果确认）。",
        )
        llm = _MockLLM(
            responses=[
                json.dumps(
                    [
                        {
                            "candidate_id": "c1",
                            "decision": "update",
                            "existing_id": "e1",
                            "reason": "same recipient email with alias",
                        }
                    ]
                ),
                "用户的华为邮箱收件人地址是 chenruikai@huawei.com。",
            ]
        )
        evolver, stores = _make_fixed_recall_evolver([(existing, 0.639)], llm)

        result = private(evolver, "_dedup_batch")([candidate])

        assert result.updated_ids == [existing.id]
        assert result.created_ids == []
        assert private(llm, "_call_count") == 2
        merged = loads(stores["kv"].get(_DEFAULT_SCOPE, memory_key(existing.id)))
        assert merged.content == "用户的华为邮箱收件人地址是 chenruikai@huawei.com。"

    @staticmethod
    def test_batch_distinct_email_below_medium_keeps_direct_add_without_llm() -> None:
        existing = _make_unit("e1", "用户提到的收件人邮箱地址是 alice@example.com。")
        candidate = _make_unit("c1", "用户提到的收件人“测试邮箱”地址是 bob@example.com。")
        llm = _MockLLM(responses=[])
        evolver, _ = _make_fixed_recall_evolver([(existing, 0.63)], llm)

        result = private(evolver, "_dedup_batch")([candidate])

        assert result.created_ids == [candidate.id]
        assert private(llm, "_call_count") == 0

    @staticmethod
    def test_single_shared_url_below_medium_routes_to_llm() -> None:
        existing = _make_unit("e1", "生产发布接口是 https://Deploy.Example.com/api/v1/。")
        candidate = _make_unit(
            "c1", "这次使用的发布端点地址为 https://deploy.example.com/api/v1（附说明）。"
        )
        llm = _MockLLM(
            responses=[
                json.dumps({"decision": "noop", "existing_id": None, "reason": "same endpoint"})
            ]
        )
        evolver, _ = _make_fixed_recall_evolver([(existing, 0.55)], llm)

        decision, hit, score = private(evolver, "_dedup_single")(candidate)

        assert decision == DedupDecision.NOOP
        assert hit is not None and hit.id == existing.id
        assert score == pytest.approx(0.55)
        assert private(llm, "_call_count") == 1

    @staticmethod
    def test_batch_credential_isolation_blocks_shared_email_fallback() -> None:
        existing = _make_unit("e1", "用户常用的发件邮箱地址是 1033994658@qq.com。")
        existing.system_metadata["memory_class"] = "user_profile"
        candidate = _make_unit("c1", "用户邮箱 1033994658@qq.com 的授权码是 secret-code-1234。")
        candidate.system_metadata["memory_class"] = "long_term_memory"
        candidate.system_metadata["is_credential"] = "true"
        llm = _MockLLM(responses=[])
        evolver, _ = _make_fixed_recall_evolver([(existing, 0.62)], llm)

        result = private(evolver, "_dedup_batch")([candidate])

        assert result.created_ids == [candidate.id]
        assert private(llm, "_call_count") == 0

    @staticmethod
    def test_dynamic_evolver_judge_routes_shared_email_below_medium_to_llm() -> None:
        from jiuwen_memory.construction.evolver_impl.dynamic_evolver import DynamicEvolver

        evolver = object.__new__(DynamicEvolver)
        set_private(evolver, "_dedup_high_similarity", 1.0)
        set_private(evolver, "_dedup_medium_similarity", 0.7)
        llm_calls: list[str] = []
        set_private(evolver, "_resolve_consolidate_prompt", lambda _cand: "prompt")
        set_private(
            evolver,
            "_llm_judge",
            lambda cand, hits, _prompt: (
                llm_calls.append(cand.id) or (DedupDecision.UPDATE, hits[0][0], hits[0][1])
            ),
        )
        existing = _make_unit("e1", "收件邮箱是 ops@example.com。")
        shared_cand = _make_unit("c1", "运维通知使用的邮箱为 OPS@EXAMPLE.COM（备注）。")
        distinct_cand = _make_unit("c2", "另一收件邮箱是 dev@example.com。")

        d1, h1, _ = private_method(evolver, "_judge")(shared_cand, [(existing, 0.58)])
        d2, _, _ = private_method(evolver, "_judge")(distinct_cand, [(existing, 0.58)])

        assert d1 == DedupDecision.UPDATE
        assert h1 is existing
        assert d2 == DedupDecision.ADD
        assert llm_calls == ["c1"]

    @staticmethod
    def test_batch_and_single_prioritize_shared_identifier_into_top3_window() -> None:
        distractors = [
            (_make_unit("e1", "第一条无关低分记录。"), 0.65),
            (_make_unit("e2", "第二条无关低分记录。"), 0.62),
            (_make_unit("e3", "第三条无关低分记录。"), 0.60),
        ]
        target = _make_unit("e-target", "收件人邮箱是 target@example.com。")
        hits = [*distractors, (target, 0.55)]
        candidate = _make_unit("c1", "华为联系人邮箱具体为 target@example.com（附说明）。")
        llm = _MockLLM(
            responses=[
                json.dumps(
                    [
                        {
                            "candidate_id": "c1",
                            "decision": "update",
                            "existing_id": "e1",
                            "reason": "matched fourth hit",
                        }
                    ]
                ),
                "华为联系人收件人邮箱是 target@example.com。",
            ]
        )
        evolver, stores = _make_fixed_recall_evolver(hits, llm)

        result = private(evolver, "_dedup_batch")([candidate])

        assert result.updated_ids == [target.id]
        merged = loads(stores["kv"].get(_DEFAULT_SCOPE, memory_key(target.id)))
        assert merged.content == "华为联系人收件人邮箱是 target@example.com。"

        single_llm = _MockLLM(
            responses=[
                json.dumps(
                    {
                        "decision": "update",
                        "existing_id": "e1",
                        "reason": "matched in single path",
                    }
                )
            ]
        )
        single_evolver, _ = _make_fixed_recall_evolver(hits, single_llm)
        decision, selected, score = private(single_evolver, "_dedup_single")(candidate)
        assert decision == DedupDecision.UPDATE
        assert selected is not None and selected.id == target.id
        assert score == pytest.approx(0.55)

    @staticmethod
    def test_dynamic_evolver_prioritizes_shared_identifier_into_top5_window() -> None:
        from jiuwen_memory.construction.evolver_impl.dynamic_evolver import DynamicEvolver

        evolver = object.__new__(DynamicEvolver)
        set_private(evolver, "_dedup_high_similarity", 1.0)
        set_private(evolver, "_dedup_medium_similarity", 0.7)
        seen_top5: list[list[str]] = []
        set_private(evolver, "_resolve_consolidate_prompt", lambda _cand: "prompt")
        set_private(
            evolver,
            "_llm_judge",
            lambda _cand, hits, _prompt: (
                seen_top5.append([u.id for u, _ in hits[:5]])
                or (DedupDecision.UPDATE, hits[0][0], hits[0][1])
            ),
        )
        distractors = [(_make_unit(f"e{i}", f"无关记录 {i}"), 0.68 - i * 0.01) for i in range(5)]
        target = _make_unit("e-target", "目标邮箱 ops@example.com。")
        cand = _make_unit("c1", "补充说明的运维邮箱 ops@example.com。")

        decision, selected, _ = private_method(evolver, "_judge")(
            cand, [*distractors, (target, 0.52)]
        )

        assert decision == DedupDecision.UPDATE
        assert selected is target
        assert seen_top5 and seen_top5[0][0] == "e-target"

    @staticmethod
    def test_exact_url_distinguishes_ports_and_preserves_query_delimiters() -> None:
        from jiuwen_memory.construction.dedup import extract_exact_identifiers

        existing = _make_unit("e1", "测试服务地址是 http://10.0.0.1:8080/api/a。")
        candidate = _make_unit("c1", "备用服务地址是 http://10.0.0.1:9090/api/b。")
        llm = _MockLLM(responses=[])
        evolver, _ = _make_fixed_recall_evolver([(existing, 0.61)], llm)

        result = private(evolver, "_dedup_batch")([candidate])

        assert result.created_ids == [candidate.id]
        assert private(llm, "_call_count") == 0
        assert extract_exact_identifiers(
            "查询接口 https://api.example.com/v1?a=1,2;b=3。"
        ) == frozenset({"https://api.example.com/v1?a=1,2;b=3"})
        # 退化占位 URL 不应剥离成裸 "https"/"http" 造成假碰撞
        assert extract_exact_identifiers("参考 https://... 待定，或 http:///") == frozenset()
        # 紧贴中文时应止步于 ASCII URL 末尾，不吞入后续 CJK 字符
        assert extract_exact_identifiers(
            "访问https://example.com/v1后确认"
        ) == frozenset({"https://example.com/v1"})

    @staticmethod
    def test_exact_email_regex_avoids_quadratic_backtracking() -> None:
        import time

        from jiuwen_memory.construction.dedup import extract_exact_identifiers

        adversarial = "a" * 3000 + "@" + "b." * 1500 + "!"
        start = time.monotonic()
        result = extract_exact_identifiers(adversarial)
        elapsed = time.monotonic() - start

        assert result == frozenset()
        assert elapsed < 0.05, f"email regex backtracking too slow: {elapsed:.3f}s"

    @staticmethod
    def test_medium_score_branches_also_prioritize_out_of_window_shared_identifier() -> None:
        from jiuwen_memory.construction.evolver_impl.dynamic_evolver import DynamicEvolver

        distractors = [
            (_make_unit("e1", "第一条中高分无关记录。"), 0.85),
            (_make_unit("e2", "第二条中高分无关记录。"), 0.82),
            (_make_unit("e3", "第三条中高分无关记录。"), 0.80),
        ]
        target = _make_unit("e-target", "目标收件邮箱是 ops@example.com。")
        hits = [*distractors, (target, 0.52)]
        candidate = _make_unit("c1", "补充别名后的运维邮箱 ops@example.com。")

        # 1) _dedup_batch 中高分分支（best_score >= medium）仍前置第 4 条共享邮箱命中
        batch_llm = _MockLLM(
            responses=[
                json.dumps(
                    [
                        {
                            "candidate_id": "c1",
                            "decision": "update",
                            "existing_id": "e1",
                            "reason": "matched fourth hit above medium",
                        }
                    ]
                ),
                "运维收件邮箱是 ops@example.com。",
            ]
        )
        batch_evolver, _ = _make_fixed_recall_evolver(hits, batch_llm)
        batch_result = private(batch_evolver, "_dedup_batch")([candidate])
        assert batch_result.updated_ids == [target.id]

        # 2) _dedup_single 中高分分支同样前置第 4 条共享邮箱命中
        single_llm = _MockLLM(
            responses=[
                json.dumps(
                    {
                        "decision": "update",
                        "existing_id": "e1",
                        "reason": "matched in single above medium",
                    }
                )
            ]
        )
        single_evolver, _ = _make_fixed_recall_evolver(hits, single_llm)
        decision, selected, score = private(single_evolver, "_dedup_single")(candidate)
        assert decision == DedupDecision.UPDATE
        assert selected is not None and selected.id == target.id
        assert score == pytest.approx(0.52)

        # 3) DynamicEvolver._judge 中高分分支同样前置第 6 条共享邮箱命中进 top-5
        dyn = object.__new__(DynamicEvolver)
        set_private(dyn, "_dedup_high_similarity", 1.0)
        set_private(dyn, "_dedup_medium_similarity", 0.7)
        seen_top5: list[list[str]] = []
        set_private(dyn, "_resolve_consolidate_prompt", lambda _cand: "prompt")
        set_private(
            dyn,
            "_llm_judge",
            lambda _cand, cur_hits, _prompt: (
                seen_top5.append([u.id for u, _ in cur_hits[:5]])
                or (DedupDecision.UPDATE, cur_hits[0][0], cur_hits[0][1])
            ),
        )
        high_distractors = [
            (_make_unit(f"e-hi-{i}", f"高分无关 {i}"), 0.90 - i * 0.02) for i in range(5)
        ]
        dyn_decision, dyn_selected, _ = private_method(dyn, "_judge")(
            candidate, [*high_distractors, (target, 0.52)]
        )
        assert dyn_decision == DedupDecision.UPDATE
        assert dyn_selected is target
        assert seen_top5 and seen_top5[0][0] == "e-target"

    @staticmethod
    def test_consolidate_replacement_abstractor_isolates_credentials() -> None:
        """替换 Abstractor（S09 §7/§11）时公共编排边界统一排除凭据输入并兜底出口。"""

        class _ContractReplacementAbstractor(Abstractor):
            def __init__(self) -> None:
                self.received_batches: list[list[str]] = []

            def operator_type(self) -> OperatorType:
                return OperatorType.ABSTRACTOR

            def health(self) -> None:
                return None

            def abstract(self, units: list[MemoryUnit]) -> list[MemoryUnit]:
                self.received_batches.append([u.id for u in units])
                summary = " | ".join(u.content for u in units)
                return [
                    MemoryUnit(
                        id="abs-replacement-1",
                        scope=units[0].scope,
                        tier=MemoryTier.CORE,
                        segments=[Segment(content=f"summary: {summary}")],
                        provenance=[u.id for u in units],
                        system_metadata=inherited_system_metadata(units),
                        temporal=Temporal(t_ingest=datetime.now(UTC)),
                    )
                ]

        replacement = _ContractReplacementAbstractor()
        llm = _MockLLM(responses=[])
        evolver, stores = _make_fixed_recall_evolver([], llm)
        set_private(evolver, "_abstractor", replacement)

        normal_a = _make_unit("n1", "用户偏好深色主题。")
        normal_b = _make_unit("n2", "用户常在工作日早上检查构建日志。")
        cred = _make_unit("cred-1", "部署邮箱授权码是 smtp-secret-9876。")
        cred.system_metadata["is_credential"] = "true"
        cred.system_metadata[MEMORY_CLASS_KEY] = "long_term_memory"

        # 1) 混合输入：替换插件仅收到非凭据单元，产物不包含凭据原文
        mixed_res = evolver.evolve([normal_a, normal_b, cred], EvolveMode.CONSOLIDATE)
        assert replacement.received_batches == [["n1", "n2"]]
        assert len(mixed_res.created_ids) == 1
        persisted = loads(stores["kv"].get(_DEFAULT_SCOPE, memory_key(mixed_res.created_ids[0])))
        assert "smtp-secret-9876" not in persisted.content
        assert "用户偏好深色主题" in persisted.content
        assert "is_credential" not in persisted.system_metadata

        # 2) 纯凭据输入：公共编排边界短路，替换插件不被调用、无产物落盘
        cred_only_res = evolver.evolve([cred], EvolveMode.CONSOLIDATE)
        assert cred_only_res.created_ids == []
        assert len(replacement.received_batches) == 1

        # 3) 出口兜底：即使产物 provenance 仍引用凭据 ID，编排边界也补标凭据并踢出画像
        leaked_product = MemoryUnit(
            id="abs-leaked",
            scope=_DEFAULT_SCOPE,
            tier=MemoryTier.CORE,
            segments=[Segment(content="包含凭据的摘要")],
            provenance=[cred.id],
            system_metadata={MEMORY_CLASS_KEY: "user_profile"},
            temporal=Temporal(t_ingest=datetime.now(UTC)),
        )
        private_method(evolver, "_enforce_abstracted_credential_isolation")(
            [normal_a, cred], [leaked_product]
        )
        assert leaked_product.system_metadata.get("is_credential") == "true"
        assert leaked_product.system_metadata.get(MEMORY_CLASS_KEY) == "long_term_memory"
        prefetch_clause = FilterClause("system_metadata.is_credential", FilterOp.NE, "true")
        assert not matches_filter_value(
            leaked_product.system_metadata.get("is_credential"),
            prefetch_clause,
        )


@pytest.mark.parametrize(
    ("first_class", "second_class"),
    [("daily_memory", "long_term_memory"), ("long_term_memory", "daily_memory")],
)
def test_single_agent_memory_classes_isolated_in_batch_dedup(
    tmp_path, first_class: str, second_class: str,
) -> None:
    """单 Agent 三类 memory_class 同批与跨批均按池隔离，同文三类并存且仅池内去重。"""
    from datetime import date

    from jiuwen_memory.common.tokenizer.tokenizer_impl.whitespace_tokenizer import (
        WhitespaceTokenizer,
    )
    from jiuwen_memory.construction.dedup_impl.keyword_dedup import KeywordDedup
    from jiuwen_memory.construction.dedup_impl.project_team_dedup import ProjectTeamDedup
    from jiuwen_memory.construction.evolver_impl import orchestrating_evolver
    from jiuwen_memory.construction.extractor_impl.document_fact_extractor import (
        DocumentFactExtractor,
    )
    from jiuwen_memory.construction.index_builder_impl.document_index_builder import (
        DocumentIndexBuilder,
    )
    from jiuwen_memory.storage.domain_store_impl import CompositeDomainStore
    from jiuwen_memory.storage.fulltext_impl.in_memory_fulltext_store import InMemoryFulltextStore
    from jiuwen_memory.storage.markdown_impl.local_markdown_store import LocalMarkdownStore
    from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import SqliteDocumentShadowIndex
    from jiuwen_memory.storage.store_manager_impl import CompositeStoreManager
    from jiuwen_memory.storage.types import Document

    class _ConstEmbedder(Embedder):
        @staticmethod
        def plugin_type():
            return PluginType.EMBEDDER

        @staticmethod
        def health() -> None:
            return None

        @staticmethod
        def embed(texts):
            return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

        @staticmethod
        def dimension() -> int:
            return 4

    shared_text = "用户使用杭州节点部署核心服务。"

    def response(source_id: str, classes: list[str]) -> str:
        items = []
        for memory_class in classes:
            items.append({
                "source_id": source_id,
                "content": shared_text,
                "memory_class": memory_class,
                "confidence": 1.0,
                "tier": "semantic",
                "project_fact": False,
                "title": "部署节点",
            })
        return json.dumps(items)

    manager = CompositeStoreManager(
        markdown=LocalMarkdownStore(root=str(tmp_path)),
        shadow_index=SqliteDocumentShadowIndex(
            db_path=str(tmp_path / "shadow.db"),
            tokenizer=WhitespaceTokenizer(),
        ),
    )
    domain = CompositeDomainStore(
        manager=manager,
        write_document=True,
        preferred_pipeline=RetrievalPipeline.RECALL_GET_RANK,
    )
    extractor = DocumentFactExtractor(llm=_MockLLM(responses=[
        response("1", [first_class, second_class, "user_profile", first_class]),
        response("1", ["daily_memory", "long_term_memory"]),
    ]))
    llm = _MockLLM(responses=[])
    dedup = ProjectTeamDedup(manager, _ConstEmbedder(), min_similarity=0.5, tier_filter=False)
    evolver = OrchestratingEvolver(
        extractor=extractor,
        abstractor=NoopAbstractor(),
        associator=NoopAssociator(),
        index_builder=DocumentIndexBuilder(domain),
        storage=manager,
        message_store=_MemoryKVStore(),
        dedup=dedup,
        llm=llm,
    )

    src1 = _make_unit("src-1", "我们把核心服务部署在杭州节点")
    res1 = evolver.evolve([src1], EvolveMode.EXTRACT)
    assert len(res1.created_ids) == 3, "同批三类记忆高相似下仍应各自 ADD 落盘"
    daily_path = tmp_path / "memory" / "daily_memory" / f"{date.today().isoformat()}.md"
    for path in (daily_path, tmp_path / "memory" / "MEMORY.md", tmp_path / "USER.md"):
        assert path.read_text(encoding="utf-8").count(shared_text) == 1, path

    # 池内重复仍正常 NOOP 拦截，且不影响其他类别
    src2 = _make_unit("src-2", "重复确认：核心服务部署在杭州节点")
    with (
        patch.object(dedup, "recall", wraps=dedup.recall) as recall,
        patch.object(orchestrating_evolver, "trace_event", wraps=orchestrating_evolver.trace_event)
        as trace,
    ):
        res2 = evolver.evolve([src2], EvolveMode.EXTRACT)
    candidates = [call.args[0] for call in recall.call_args_list]
    assert [(unit.source_ref, unit.system_metadata[MEMORY_CLASS_KEY]) for unit in candidates] == [
        ("src-2", "daily_memory"), ("src-2", "long_term_memory"),
    ]
    summaries = [call.args[2] for call in trace.call_args_list if call.args[1] == "dedup"]
    assert [summary["direct_noop"] for summary in summaries] == [2]
    assert res2.created_ids == []
    assert not llm.messages, "同类精确重复应直接判为 NOOP"

    # 内存 KeywordDedup 同样只召回同类单元
    kv = _MemoryKVStore()
    ft = InMemoryFulltextStore(WhitespaceTokenizer())
    mem_storage = make_storage(kv=kv, fulltext=ft, graph=NoopGraphStore())
    for uid, mcls in (
        ("k-daily", "daily_memory"),
        ("k-ltm", "long_term_memory"),
        ("k-profile", "user_profile"),
    ):
        unit = MemoryUnit(
            id=uid,
            scope=_DEFAULT_SCOPE,
            tier=MemoryTier.SEMANTIC,
            segments=[Segment(content="hangzhou deploy service")],
            system_metadata={MEMORY_CLASS_KEY: mcls},
        )
        kv.insert(_DEFAULT_SCOPE, memory_key(uid), dumps(unit))
        ft.insert(_DEFAULT_SCOPE, [Document(id=uid, text="hangzhou deploy service")])
    kdedup = KeywordDedup(mem_storage, min_similarity=0.5, tier_filter=False)
    cand_daily = MemoryUnit(
        id="k-cand",
        scope=_DEFAULT_SCOPE,
        tier=MemoryTier.SEMANTIC,
        segments=[Segment(content="hangzhou deploy service")],
        system_metadata={MEMORY_CLASS_KEY: "daily_memory"},
    )
    assert [u.id for u, _ in kdedup.recall(cand_daily)] == ["k-daily"]


@pytest.mark.parametrize("rejected", [False, True])
def test_exact_repeats_bypass_model_and_related_pairs_share_one_review(rejected, monkeypatch):
    monkeypatch.setattr("jiuwen_memory.construction.llm_retry.time.sleep", lambda _: None)
    scope = Scope(org="local", user="alice")
    texts = {
        "a": "我喜欢吃苹果",
        "b": "苹果是我爱吃的水果",
        "c": "做苹果派时我喜欢用青苹果",
        "d": "我喜欢吃苹果",
        "e": "苹果派出炉后晾十分钟",
        "f": "烤好的苹果派要先晾十分钟",
    }
    units = {
        identifier: MemoryUnit(
            id=identifier, scope=scope, tier=MemoryTier.SEMANTIC,
            segments=[Segment(content=text)],
        )
        for identifier, text in texts.items()
    }
    neighbors = {"b": ["a"], "c": ["a"], "d": ["a"], "f": ["e"]}

    def respond(messages, **_kwargs):
        if rejected and model.chat.call_count == 1:
            raise LLMServiceError(400, output_limit_exceeded=True, max_output_tokens=512)
        request = json.loads(messages[-1].content)
        by_text = {text: uid for uid, text in texts.items() if uid != "d"}
        labels = {
            label: by_text[entry["text"]] for label, entry in request["memories"].items()
        }
        assert set(labels.values()) == {"a", "b", "c", "e", "f"}
        pairs = {(labels[pair["older_id"]], labels[pair["newer_id"]]) for pair in request["pairs"]}
        assert pairs == {("a", "b"), ("a", "c"), ("e", "f")}
        return json.dumps({"decisions": [
            {**pair, "action": "duplicate" if labels[pair["newer_id"]] == "b" else "keep"}
            for pair in request["pairs"]
        ]})

    model = Mock(output_token_limit=4096, context_window=4096, count_tokens=len)
    model.chat.side_effect = respond

    def commit_pair(_before, _after, on_commit):
        on_commit()
        return True

    commit = Mock(side_effect=commit_pair)
    result = consolidate(
        [units[uid] for uid in neighbors],
        {
            scoped_unit_key(scope, seed): [units[uid] for uid in peers]
            for seed, peers in neighbors.items()
        },
        dict.fromkeys((scoped_unit_key(scope, seed) for seed in neighbors), "fruit"),
        commit, lambda: None, lambda: model,
    )

    messages = model.chat.call_args_list[0].args[0]
    remaining = model.context_window - sum(len(message.content) for message in messages) - 64
    assert 0 < remaining < model.output_token_limit
    expected = [remaining, 512] if rejected else [remaining]
    assert [c.kwargs["max_tokens"] for c in model.chat.call_args_list] == expected
    assert result.archived_ids == ["d", "b"]
    assert result.updated_ids == ["a"]
    assert commit.call_count == 2


@pytest.mark.parametrize("cross_class", [False, True])
def test_consolidation_finds_exact_duplicate_after_unreadable_member_in_large_cluster(cross_class):
    scope = Scope(org="local", user="alice")

    def fact(identifier, text):
        return MemoryUnit(
            id=identifier, scope=scope, tier=MemoryTier.SEMANTIC,
            segments=[Segment(content=text)],
        )

    existing = [fact(f"old-{i:02}", f"fruit preference {i}") for i in range(12)]
    exact = fact("old-12", "I like apples")
    seed = fact("seed", "I like apples")
    if cross_class:
        for unit in existing:
            unit.segments[0].content = seed.content
            unit.system_metadata["memory_class"] = "another_class"
    existing.append(exact)
    records = {unit.id: unit for unit in existing}
    members = [_member(unit, [1.0], "fruit") for unit in existing]
    store = Mock()
    store.consolidation_guard.return_value = nullcontext()
    store.consolidation_cluster_revision.return_value = 0
    store.consolidation_page.return_value = (1, [seed])
    store.consolidation_vectors.return_value = [[1.0]]
    store.consolidation_members.return_value = members

    def get_records(_scope, ids, **_kwargs):
        return [records[uid] for uid in ids]

    store.get.side_effect = get_records

    def commit_pair(_before, _after, *, access, on_commit):
        on_commit()
        return True

    store.commit_consolidation.side_effect = commit_pair

    result = MemoryConsolidation(store, None).consolidate_units(
        scope, [scope], None, lambda _: True, lambda unit: unit.id != "old-00",
        lambda *_: None, lambda: None, StorageAccessContext(actor=scope), None,
    )

    assert result.updated_ids == ["old-12"]
    assert result.archived_ids == ["seed"]
    assert store.consolidation_members.call_args.kwargs["partitions"]
    assert store.get.call_count == len(existing)  # The center uses all readable members.


@pytest.mark.parametrize("requested,configured,cap,expected_limit", [
    (8192, 32768, 65536, 8192), (None, 32768, 65536, 32768),
    (None, 4096, None, 4096), (None, None, 4096, 4096), (None, None, None, 16384),
])
def test_review_batch_keeps_all_ten_candidates_of_one_seed_in_a_single_call(
    requested, configured, cap, expected_limit,
):
    scope = Scope(org="local", user="alice")
    facts = {
        name: MemoryUnit(
            id=name, scope=scope, tier=MemoryTier.SEMANTIC, segments=[Segment(content=name)],
        )
        for name in ["a-new", "b-new", "c-new", *(f"old-{i}" for i in range(10))]
    }
    candidates = {
        "a-new": [facts["old-0"]],
        "b-new": [facts[f"old-{i}"] for i in range(10)],
        "c-new": [facts["old-0"]],
    }
    model = Mock(output_token_limit=configured, max_output_tokens=cap)

    def respond(messages, **_kwargs):
        pairs = json.loads(messages[-1].content)["pairs"]
        return json.dumps({"decisions": [{**pair, "action": "keep"} for pair in pairs]})

    model.chat.side_effect = respond
    consolidate(
        [facts[seed] for seed in candidates],
        {scoped_unit_key(scope, seed): peers for seed, peers in candidates.items()},
        dict.fromkeys((scoped_unit_key(scope, seed) for seed in candidates), "fruit"),
        Mock(), lambda: None, lambda: model, max_tokens=requested,
    )

    requests = [json.loads(call.args[0][-1].content) for call in model.chat.call_args_list]
    assert [len(request["pairs"]) for request in requests] == [2, 10]
    assert [call.kwargs["max_tokens"] for call in model.chat.call_args_list] == [expected_limit] * 2
    request = requests[1]
    assert {
        request["memories"][pair["older_id"]]["text"] for pair in request["pairs"]
    } == {"b-new"}


def test_new_statement_matches_readable_cluster_center_even_when_members_do_not_match_alone():
    scope = Scope(org="local", user="alice")
    first, second, seed = [
        MemoryUnit(id=name, scope=scope, tier=MemoryTier.SEMANTIC, segments=[Segment(content=name)])
        for name in ("first", "second", "new")
    ]
    saved = [_member(first, [0.7, 0.71], "fruit"), _member(second, [0.7, -0.71], "fruit")]
    store = Mock()
    store.consolidation_guard.return_value = nullcontext()
    store.consolidation_page.return_value = (1, [seed])
    store.consolidation_vectors.return_value = [[1.0, 0.0]]
    store.consolidation_members.return_value = saved
    units = {"first": first, "second": second}

    def get_units(_scope, ids, **_kwargs):
        found = []
        for uid in ids:
            unit = units.get(uid)
            if unit is not None:
                found.append(unit)
        return found

    store.get.side_effect = get_units
    MemoryConsolidation(store, None).consolidate_units(
        scope, [scope], None, lambda _: True, lambda _: True,
        lambda *_: None, lambda: None, StorageAccessContext(actor=scope), None,
    )
    (assignment,) = store.save_consolidation_members.call_args.args[2]
    assert (assignment.unit_id, assignment.cluster_id) == ("new", "fruit")


@pytest.mark.parametrize(
    ("case", "review", "archive"),
    [
        ("preference", False, True),
        ("event", True, False),
        ("event_missing_time", True, False),
        ("event_both_missing", True, False),
        ("different_tier", True, True),
        ("different_end", True, False),
        ("annotations", True, False),
        ("structured_annotations", True, True),
        ("different_class", True, False),
    ],
)
def test_consolidation_review_and_write_boundaries(case, review, archive):
    event = case.startswith("event")
    units = [
        MemoryUnit(
            id=str(day), scope=Scope(org="local", user="alice", agent=str(day), session=str(day)),
            tier=MemoryTier.EPISODIC if event else MemoryTier.SEMANTIC,
            source_ref=f"source-{day}",
            temporal=Temporal(t_event=datetime(2026, 1, day, tzinfo=UTC)),
            segments=[Segment(content="完成评审" if event else "喜欢 Python")],
        )
        for day in (1, 2)
    ]
    older, newer = units
    if case == "event_missing_time":
        newer.temporal.t_event = None
    elif case == "event_both_missing":
        older.temporal.t_event = None
        newer.temporal.t_event = None
    elif case == "different_tier":
        newer.tier = MemoryTier.EPISODIC
    elif case == "different_end":
        newer.temporal.t_invalid = datetime(2099, 1, 1, tzinfo=UTC)
    elif case == "annotations":
        newer.user_metadata["topic"] = "coding"
        newer.segments[0].content = "偏好 Python"
    elif case == "structured_annotations":
        older.user_metadata["labels"] = {"topics": ["coding"]}
        newer.user_metadata["labels"] = {"topics": ["coding"]}
        newer.segments[0].content = "偏好 Python"
    elif case == "different_class":
        newer.system_metadata.update(memory_class="user_profile", md_filename="USER.md")
        older.system_metadata.update(
            memory_class="long_term_memory", md_filename="memory/MEMORY.md",
        )
        newer.segments[0].content = "偏好 Python"

    def respond(messages, **kwargs):
        payload = json.loads(messages[-1].content)
        [pair] = payload["pairs"]
        assert len(payload["memories"]) == 2
        action = "complement" if case == "different_class" else "duplicate"
        return json.dumps({"decisions": [{**pair, "action": "keep" if event else action}]})

    def commit(_before, _after, on_commit):
        on_commit()
        return True

    model = Mock()
    model.chat.side_effect = respond
    key = scoped_unit_key(newer.scope, newer.id)
    result = consolidate([newer], {key: [older]}, {key: "c"}, commit, lambda: None, lambda: model)
    assert model.chat.call_count == int(review)
    assert result.archived_ids == ([newer.id] if archive else [])
    assert not result.deferred_ids


@pytest.mark.parametrize("field", [
    "project", "team", "group", "shareable", "collective_destination",
])
def test_consolidation_preserves_ownership_boundaries(field):
    scope = Scope(org="local", user="alice")
    left = MemoryUnit(id="a", scope=scope)
    right = MemoryUnit(id="b", scope=scope)
    left.system_metadata[field] = True if field == "shareable" else "team"
    assert not _compatible(left, right)


@pytest.mark.parametrize("destination, directory", [
    ("project", "projects"), ("team", "teams"), ("agent", "agents"),
])
def test_collective_consolidation_uses_destination_not_source(destination, directory):
    scope = Scope(org="local", user="alice", agent="owner")
    path = f"memory/team_memory/{directory}/owner/MEMORY.md"

    def fact(source):
        metadata = {
            "md_filename": path, "collective_destination": destination,
            "project": source, "team": source, "group": source, "shareable": False,
        }
        if destination != "agent":
            metadata[destination] = "owner"
        return MemoryUnit(id=source, scope=scope, system_metadata=metadata)

    left, right = fact("first"), fact("second")
    assert _compatible(left, right)
    right.system_metadata["shareable"] = True
    assert not _compatible(left, right)


def test_consolidation_keeps_diary_dates_separate():
    scope = Scope(org="local", user="alice")
    left = MemoryUnit(id="a", scope=scope)
    right = MemoryUnit(id="b", scope=scope)
    left.system_metadata = {"md_filename": "memory/daily_memory/2026-01-01.md"}
    right.system_metadata = {"md_filename": "memory/daily_memory/2026-01-02.md"}
    assert not _compatible(left, right)
    right.system_metadata["md_filename"] = "memory/MEMORY.md"
    assert not _compatible(left, right)

    diary = "memory/team_memory/projects/P/daily_memory/2026-01-01.md"
    for unit in (left, right):
        unit.system_metadata.update(
            md_filename=diary, collective_destination="project", project="P",
            memory_class="daily_memory", team=unit.id,
        )
    assert not _compatible(left, right)
    right.system_metadata["team"] = left.id
    assert _compatible(left, right)


@pytest.mark.parametrize("second_cluster", ["left", "right"])
def test_consolidation_disjoint_batches_review_concurrently(monkeypatch, second_cluster):
    from jiuwen_memory.construction.evolver_impl import memory_consolidation

    monkeypatch.setattr(memory_consolidation, "_CANDIDATE_LIMIT", 1)
    owner = Scope(user="owner")
    rendezvous = Barrier(2, timeout=5)
    caller = get_ident()
    committed = []

    def unit(identifier):
        return MemoryUnit(
            id=identifier, scope=owner, tier=MemoryTier.SEMANTIC,
            segments=[Segment(content="memory " + identifier)],
        )

    def review(messages, **_options):
        payload = json.loads(messages[-1].content)
        rendezvous.wait()
        return json.dumps({"decisions": [{**payload["pairs"][0], "action": "duplicate"}]})

    def commit(before, after, on_commit):
        assert get_ident() == caller
        committed.append(before[0].id)
        on_commit()
        return True

    seeds = [unit("a"), unit("b")]
    keys = [scoped_unit_key(owner, seed.id) for seed in seeds]
    model = Mock()
    model.chat.side_effect = review
    result = consolidate(
        seeds, {keys[0]: [unit("c")], keys[1]: [unit("d")]},
        {keys[0]: "left", keys[1]: second_cluster}, commit, lambda: None, lambda: model,
    )
    assert len(committed) == len(result.archived_ids) == 2


def test_same_peer_cannot_be_sent_to_another_cluster_after_retirement():
    owner = Scope(user="owner")

    def unit(identifier):
        return MemoryUnit(
            id=identifier, scope=owner, tier=MemoryTier.SEMANTIC,
            segments=[Segment(content="memory " + identifier)],
        )

    first, second, shared = unit("a"), unit("b"), unit("z")
    keys = [scoped_unit_key(owner, seed.id) for seed in (first, second)]

    def review(messages, **_options):
        payload = json.loads(messages[-1].content)
        return json.dumps({"decisions": [{**payload["pairs"][0], "action": "duplicate"}]})

    def commit(before, after, on_commit):
        on_commit()
        return True

    model = Mock()
    model.chat.side_effect = review
    result = consolidate(
        [first, second], {key: [shared] for key in keys},
        {keys[0]: "left", keys[1]: "right"}, commit, lambda: None, lambda: model,
    )
    assert result.archived_ids == ["z"]
    model.chat.assert_called_once()
