# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""VectorStore.similarity_metric 与 BatchSearchableVectorStore 能力协议、分片路由与代理单测。"""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from jiuwen_memory.common.errors import (
    BackendError,
    PermissionDeniedError,
    UnsupportedStorageCapabilityError,
)
from jiuwen_memory.common.type_def import FilterClause, FilterOp, Scope
from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource
from jiuwen_memory.config.routing import ActiveRouter, RoutingVectorStore
from jiuwen_memory.storage.base import StoreType
from jiuwen_memory.storage.capability import StoreCapability, capabilities_of
from jiuwen_memory.storage.security import StorageAction, StorageSecurity
from jiuwen_memory.storage.shard_routing import RuleBasedShardResolver, ShardLocation
from jiuwen_memory.storage.shard_search import STORAGE_SHARD_FIELD
from jiuwen_memory.storage.store_manager_impl.composite_store_manager import (
    CompositeStoreManager,
)
from jiuwen_memory.storage.types import ScoredID, VectorQuery, VectorRecord
from jiuwen_memory.storage.vector import (
    BatchSearchableVectorStore,
    VectorStore,
    resolve_search_batch,
)
from jiuwen_memory.storage.vector_impl.in_memory_vector_store import InMemoryVectorStore
from jiuwen_memory.storage.vector_impl.mariadb_vector import MariaDBVectorStore
from jiuwen_memory.storage.vector_impl.milvus_vector import (
    _MILVUS_SEARCH_BATCH_MAX_NQ,
    MilvusVectorStore,
)
from jiuwen_memory.storage.vector_impl.opengauss_vector import OpenGaussVectorStore
from jiuwen_memory.storage.vector_impl.pgvector_vector import PgVectorStore
from jiuwen_memory.storage.vector_impl.shard_routed_vector import ShardRoutedVectorStore

pytestmark = pytest.mark.unit

SCOPE = Scope(org="acme", space="s1", user="u1")


class _FlagVectorStore(InMemoryVectorStore):
    def __init__(
        self,
        *,
        higher: bool = True,
        metric: str | None = "cosine",
        batch_search: bool = False,
        truncate_batch: bool = False,
    ) -> None:
        super().__init__()
        self._higher = higher
        self._metric = metric
        self._batch_search = batch_search
        self._truncate_batch = truncate_batch
        self.batch_calls: list[int] = []

    def score_higher_is_better(self) -> bool:
        return self._higher

    def similarity_metric(self) -> str | None:
        return self._metric

    def capabilities(self) -> frozenset[StoreCapability]:
        caps = set(super().capabilities())
        if self._batch_search:
            caps.add(StoreCapability.BATCH_SEARCH)
        return frozenset(caps)

    def search_batch(
        self, scope: Scope, queries: list[VectorQuery]
    ) -> list[list[ScoredID]]:
        if not self._batch_search:
            raise UnsupportedStorageCapabilityError(
                "batch_search not enabled on _FlagVectorStore"
            )
        self.batch_calls.append(len(queries))
        results = [self.search(scope, query) for query in queries]
        if self._truncate_batch and results:
            return results[:-1]
        return results


class _NoopLocator:
    @staticmethod
    def locate(scope: Scope, unit_ids: list[str]) -> ShardLocation:
        _ = (scope, unit_ids)
        return ShardLocation()


def test_vector_store_base_defaults_and_impls_declare_similarity_metric() -> None:
    """VectorStore 基类仅默认 similarity_metric=None，不扩 batch 方法；各 impl 按能力声明。"""

    class _BareVectorStore(VectorStore):
        def store_type(self) -> StoreType:
            return StoreType.VECTOR

        def health(self) -> None:
            return None

        def insert(self, scope: Scope, records: list[VectorRecord]) -> None:
            _ = (scope, records)

        def update(self, scope: Scope, records: list[VectorRecord]) -> None:
            _ = (scope, records)

        def delete(self, scope: Scope, ids: list[str]) -> None:
            _ = (scope, ids)

        def get(self, scope: Scope, ids: list[str]) -> list[VectorRecord]:
            _ = (scope, ids)
            return []

        def search(self, scope: Scope, query: VectorQuery) -> list[ScoredID]:
            _ = (scope, query)
            return []

    bare = _BareVectorStore()
    assert bare.similarity_metric() is None
    assert StoreCapability.BATCH_SEARCH not in capabilities_of(bare)
    assert not isinstance(bare, BatchSearchableVectorStore)
    assert not hasattr(VectorStore, "search_batch")
    assert not hasattr(VectorStore, "supports_search_batch")

    mem = InMemoryVectorStore()
    assert mem.similarity_metric() == "cosine"
    assert StoreCapability.BATCH_SEARCH not in capabilities_of(mem)

    milvus_cos = MilvusVectorStore(uri="http://localhost:19530", dim=2, metric_type="COSINE")
    milvus_ip = MilvusVectorStore(uri="http://localhost:19530", dim=2, metric_type="IP")
    milvus_l2 = MilvusVectorStore(uri="http://localhost:19530", dim=2, metric_type="L2")
    assert milvus_cos.similarity_metric() == "cosine"
    assert milvus_ip.similarity_metric() == "ip"
    assert milvus_l2.similarity_metric() is None
    assert StoreCapability.BATCH_SEARCH in capabilities_of(milvus_cos)
    assert StoreCapability.BATCH_SEARCH in capabilities_of(milvus_ip)
    assert isinstance(milvus_cos, BatchSearchableVectorStore)

    dsn = "mariadb://u:p@localhost:3306/db"
    maria_cos = MariaDBVectorStore(dsn=dsn, dim=2)
    maria_l2 = MariaDBVectorStore(dsn=dsn, dim=2, metric_type="L2")
    assert maria_cos.similarity_metric() == "cosine"
    assert maria_l2.similarity_metric() is None
    assert StoreCapability.BATCH_SEARCH not in capabilities_of(maria_cos)

    pg_cos = PgVectorStore(dsn="postgresql://u:p@localhost:5432/db", dim=2, metric_type="COSINE")
    pg_ip = PgVectorStore(dsn="postgresql://u:p@localhost:5432/db", dim=2, metric_type="IP")
    pg_l2 = PgVectorStore(dsn="postgresql://u:p@localhost:5432/db", dim=2, metric_type="L2")
    assert pg_cos.similarity_metric() == "cosine"
    assert pg_ip.similarity_metric() == "ip"
    assert pg_l2.similarity_metric() is None
    assert StoreCapability.BATCH_SEARCH not in capabilities_of(pg_cos)

    og_cos = OpenGaussVectorStore(
        dsn="postgresql://u:p@localhost:5432/db", dim=2, metric_type="COSINE"
    )
    og_ip = OpenGaussVectorStore(
        dsn="postgresql://u:p@localhost:5432/db", dim=2, metric_type="IP"
    )
    og_l2 = OpenGaussVectorStore(
        dsn="postgresql://u:p@localhost:5432/db", dim=2, metric_type="L2"
    )
    assert og_cos.similarity_metric() == "cosine"
    assert og_ip.similarity_metric() == "ip"
    assert og_l2.similarity_metric() is None
    assert StoreCapability.BATCH_SEARCH not in capabilities_of(og_cos)


def test_milvus_search_batch_groups_chunks_retries_and_rejects_truncation() -> None:
    """MilvusVectorStore.search_batch 按 (filter, top_k) 分组、128 分块、重载重试与截断报错。"""
    store = MilvusVectorStore(uri="http://localhost:19530", dim=2, metric_type="IP")

    class _FakeMilvusClient:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self.loads = 0
            self.fail_not_loaded_once = False
            self.truncate_next = False

        def load_collection(self, collection: str, **kwargs: Any) -> None:
            self.loads += 1

        def search(
            self, collection: str, **kwargs: Any
        ) -> list[list[dict[str, Any]]]:
            data: list[list[float]] = kwargs["data"]
            self.calls.append(
                {
                    "collection": collection,
                    "nq": len(data),
                    "limit": kwargs["limit"],
                    "filter": kwargs["filter"],
                    "output_fields": kwargs["output_fields"],
                    "metric_type": kwargs["search_params"]["metric_type"],
                    "consistency_level": kwargs["consistency_level"],
                }
            )
            if self.fail_not_loaded_once:
                self.fail_not_loaded_once = False
                raise RuntimeError("code=101 collection not loaded")
            rows = [
                [{"entity": {"logical_id": f"id-{int(vec[0])}"}, "distance": vec[1]}]
                for vec in data
            ]
            if self.truncate_next:
                self.truncate_next = False
                return rows[:-1]
            return rows

    fake_client = _FakeMilvusClient()
    # pylint: disable=protected-access
    store._client = fake_client
    store._client_uri = store._resolved_uri()

    assert store.search_batch(SCOPE, []) == []
    assert fake_client.calls == []

    # 1) 按 (filter_expr, top_k) 分组并保持原始顺序
    q0 = VectorQuery(vector=[10.0, 0.9], top_k=5)
    q1 = VectorQuery(
        vector=[20.0, 0.8],
        top_k=5,
        filters=[FilterClause(field="tier", op=FilterOp.EQ, value="semantic")],
    )
    q2 = VectorQuery(vector=[30.0, 0.7], top_k=5)
    q3 = VectorQuery(vector=[40.0, 0.6], top_k=3)
    res = store.search_batch(SCOPE, [q0, q1, q2, q3])
    assert [[h.id for h in row] for row in res] == [["id-10"], ["id-20"], ["id-30"], ["id-40"]]
    assert [c["nq"] for c in fake_client.calls] == [2, 1, 1]
    assert all(c["metric_type"] == "IP" for c in fake_client.calls)

    # 2) 超 128 条按 _MILVUS_SEARCH_BATCH_MAX_NQ 分块
    fake_client.calls.clear()
    many = [
        VectorQuery(vector=[float(i), 0.5], top_k=4)
        for i in range(_MILVUS_SEARCH_BATCH_MAX_NQ + 5)
    ]
    many_res = store.search_batch(SCOPE, many)
    assert len(many_res) == _MILVUS_SEARCH_BATCH_MAX_NQ + 5
    assert [c["nq"] for c in fake_client.calls] == [_MILVUS_SEARCH_BATCH_MAX_NQ, 5]
    assert many_res[-1][0].id == f"id-{_MILVUS_SEARCH_BATCH_MAX_NQ + 4}"

    # 3) 遇 code=101 在原连接上重载并重试一次
    fake_client.calls.clear()
    fake_client.fail_not_loaded_once = True
    retried = store.search_batch(SCOPE, [q0, q2])
    assert store.client is fake_client and fake_client.loads == 1
    assert [[h.id for h in row] for row in retried] == [["id-10"], ["id-30"]]
    assert len(fake_client.calls) == 2

    # 4) 结果条数不匹配（截断）显式抛 BackendError
    fake_client.truncate_next = True
    with pytest.raises(BackendError, match="mismatched result count"):
        store.search_batch(SCOPE, [q0, q2])


def test_shard_routed_and_routing_vector_store_metric_and_search_batch() -> None:
    """ShardRouted 与 RoutingVectorStore 正确聚合 similarity_metric 并透传 search_batch。"""
    resolver = RuleBasedShardResolver(shards=["s1", "s2"], default_shard="s1", rules=[])

    # shared 模式
    inner_ip = _FlagVectorStore(metric="ip", batch_search=True)
    inner_ip.insert(
        SCOPE,
        [
            VectorRecord(id="a", vector=[1.0, 0.0], metadata={STORAGE_SHARD_FIELD: "s1"}),
            VectorRecord(id="b", vector=[0.0, 1.0], metadata={STORAGE_SHARD_FIELD: "s2"}),
        ],
    )
    shared = ShardRoutedVectorStore(
        resolver=resolver, locator=_NoopLocator(), mode="shared", inner=inner_ip
    )
    assert shared.similarity_metric() == "ip"
    assert StoreCapability.BATCH_SEARCH in capabilities_of(shared)
    shared_res = shared.search_batch(
        SCOPE,
        [VectorQuery(vector=[1.0, 0.0], top_k=1), VectorQuery(vector=[0.0, 1.0], top_k=1)],
    )
    assert [[h.id for h in row] for row in shared_res] == [["a"], ["b"]]
    assert inner_ip.batch_calls == [2]

    shared_trunc = ShardRoutedVectorStore(
        resolver=resolver,
        locator=_NoopLocator(),
        mode="shared",
        inner=_FlagVectorStore(metric="ip", batch_search=True, truncate_batch=True),
    )
    with pytest.raises(BackendError, match="result mismatch"):
        shared_trunc.search_batch(
            SCOPE,
            [VectorQuery(vector=[1.0, 0.0], top_k=1), VectorQuery(vector=[0.0, 1.0], top_k=1)],
        )

    # split 模式：同度量聚合、混合度量归 None、跨分片合批归并
    s1 = _FlagVectorStore(metric="ip", batch_search=True)
    s2 = _FlagVectorStore(metric="ip", batch_search=True)
    s1.insert(SCOPE, [VectorRecord(id="a", vector=[1.0, 0.0])])
    s2.insert(SCOPE, [VectorRecord(id="b", vector=[0.0, 1.0])])
    split_ip = ShardRoutedVectorStore(
        resolver=resolver, locator=_NoopLocator(), mode="split", stores={"s1": s1, "s2": s2}
    )
    assert split_ip.similarity_metric() == "ip"
    assert StoreCapability.BATCH_SEARCH in capabilities_of(split_ip)
    split_res = split_ip.search_batch(
        SCOPE,
        [VectorQuery(vector=[1.0, 0.0], top_k=1), VectorQuery(vector=[0.0, 1.0], top_k=1)],
    )
    assert [[h.id for h in row] for row in split_res] == [["a"], ["b"]]
    assert s1.batch_calls == [2]
    assert s2.batch_calls == [2]

    split_mixed = ShardRoutedVectorStore(
        resolver=resolver,
        locator=_NoopLocator(),
        mode="split",
        stores={
            "s1": _FlagVectorStore(metric="cosine", batch_search=True),
            "s2": _FlagVectorStore(metric="ip", batch_search=False),
        },
    )
    assert split_mixed.similarity_metric() is None
    assert StoreCapability.BATCH_SEARCH not in capabilities_of(split_mixed)
    with pytest.raises(UnsupportedStorageCapabilityError):
        split_mixed.search_batch(SCOPE, [VectorQuery(vector=[1.0, 0.0], top_k=1)])

    split_trunc = ShardRoutedVectorStore(
        resolver=resolver,
        locator=_NoopLocator(),
        mode="split",
        stores={
            "s1": _FlagVectorStore(metric="ip", batch_search=True),
            "s2": _FlagVectorStore(metric="ip", batch_search=True, truncate_batch=True),
        },
    )
    with pytest.raises(BackendError, match="result mismatch"):
        split_trunc.search_batch(
            SCOPE,
            [VectorQuery(vector=[1.0, 0.0], top_k=1), VectorQuery(vector=[0.0, 1.0], top_k=1)],
        )

    # RoutingVectorStore（异构实例）：能力集按全部预装实例交集在生命周期内保持稳定（S09 §6）
    cos_store = _FlagVectorStore(metric="cosine", batch_search=False)
    ip_store = _FlagVectorStore(metric="ip", batch_search=True)
    ip_store.insert(SCOPE, [VectorRecord(id="x", vector=[1.0, 0.0])])
    cfg_hetero = DictConfigSource({"vector_store.active": "cos"})
    routed_hetero = RoutingVectorStore(
        ActiveRouter(
            namespace="vector_store",
            instances={"cos": cos_store, "ip": ip_store},
            config_source=cfg_hetero,
            default_name="cos",
        )
    )
    assert routed_hetero.similarity_metric() == "cosine"
    assert capabilities_of(routed_hetero) == frozenset()
    assert StoreCapability.UNIT_RECORD_LOOKUP not in capabilities_of(routed_hetero)
    assert StoreCapability.SHARD_PREFILTER not in capabilities_of(routed_hetero)
    with pytest.raises(UnsupportedStorageCapabilityError):
        routed_hetero.search_batch(SCOPE, [VectorQuery(vector=[1.0, 0.0], top_k=1)])
    cfg_hetero.put("vector_store.active", "ip")
    assert routed_hetero.similarity_metric() == "ip"
    # 切换 active 后能力集保持稳定，不动态增减
    assert capabilities_of(routed_hetero) == frozenset()
    with pytest.raises(UnsupportedStorageCapabilityError):
        routed_hetero.search_batch(SCOPE, [VectorQuery(vector=[1.0, 0.0], top_k=1)])

    # RoutingVectorStore（同构全支持 BATCH_SEARCH）：切换 active 前后均稳定声明并透传
    m1 = _FlagVectorStore(metric="cosine", batch_search=True)
    m2 = _FlagVectorStore(metric="ip", batch_search=True)
    m1.insert(SCOPE, [VectorRecord(id="x1", vector=[1.0, 0.0])])
    m2.insert(SCOPE, [VectorRecord(id="x2", vector=[1.0, 0.0])])
    cfg_homo = DictConfigSource({"vector_store.active": "m1"})
    routed_homo = RoutingVectorStore(
        ActiveRouter(
            namespace="vector_store",
            instances={"m1": m1, "m2": m2},
            config_source=cfg_homo,
            default_name="m1",
        )
    )
    assert capabilities_of(routed_homo) == frozenset({StoreCapability.BATCH_SEARCH})
    res_m1 = routed_homo.search_batch(SCOPE, [VectorQuery(vector=[1.0, 0.0], top_k=1)])
    assert [[h.id for h in row] for row in res_m1] == [["x1"]]
    cfg_homo.put("vector_store.active", "m2")
    assert capabilities_of(routed_homo) == frozenset({StoreCapability.BATCH_SEARCH})
    res_m2 = routed_homo.search_batch(SCOPE, [VectorQuery(vector=[1.0, 0.0], top_k=1)])
    assert [[h.id for h in row] for row in res_m2] == [["x2"]]


def test_authorized_store_proxy_exempts_metadata_and_authorizes_search_batch() -> None:
    """授权代理静态暴露 search_batch（兼容 Python 3.12+ getattr_static），读写鉴权完整。"""

    class _RecordingSecurity(StorageSecurity):
        def __init__(self) -> None:
            self.actions: list[StorageAction] = []

        def authorize(self, access, scope, action, resource) -> None:
            _ = (access, scope, resource)
            self.actions.append(action)

    store = _FlagVectorStore(metric="ip", batch_search=True)
    store.insert(SCOPE, [VectorRecord(id="a", vector=[1.0, 0.0])])
    sec = _RecordingSecurity()
    mgr = CompositeStoreManager(vector=store, security=sec)
    port = mgr.vector()

    assert port.score_higher_is_better() is True
    assert port.similarity_metric() == "ip"
    assert StoreCapability.BATCH_SEARCH in capabilities_of(port)
    # Python 3.12+ Protocol.__instancecheck__ 依赖 inspect.getattr_static，不触发 __getattr__
    assert callable(inspect.getattr_static(port, "search_batch"))
    assert isinstance(port, BatchSearchableVectorStore)
    assert sec.actions == [], "读取只读元信息不应触发 authorize"

    hits = port.search(SCOPE, VectorQuery(vector=[1.0, 0.0], top_k=2))
    assert [h.id for h in hits] == ["a"]
    batch_hits = port.search_batch(SCOPE, [VectorQuery(vector=[1.0, 0.0], top_k=2)])
    assert [[h.id for h in row] for row in batch_hits] == [["a"]]
    assert sec.actions == [StorageAction.SEARCH, StorageAction.SEARCH]

    # 未声明 BATCH_SEARCH 的向量端口不暴露静态 search_batch
    plain_store = InMemoryVectorStore()
    plain_port = CompositeStoreManager(vector=plain_store, security=sec).vector()
    assert StoreCapability.BATCH_SEARCH not in capabilities_of(plain_port)
    with pytest.raises(AttributeError):
        inspect.getattr_static(plain_port, "search_batch")
    assert not isinstance(plain_port, BatchSearchableVectorStore)


def test_authorized_store_proxy_denies_search_batch_with_zero_backend_calls() -> None:
    """授权拒绝时 search_batch / search 均直接抛 PermissionDeniedError 且底层零调用。"""

    class _DenyingSecurity(StorageSecurity):
        def authorize(self, access, scope, action, resource) -> None:
            _ = (access, scope, resource)
            if action is StorageAction.SEARCH:
                raise PermissionDeniedError("search denied")

    store = _FlagVectorStore(metric="ip", batch_search=True)
    store.insert(SCOPE, [VectorRecord(id="a", vector=[1.0, 0.0])])
    mgr = CompositeStoreManager(vector=store, security=_DenyingSecurity())
    port = mgr.vector()

    with pytest.raises(PermissionDeniedError, match="search denied"):
        port.search_batch(SCOPE, [VectorQuery(vector=[1.0, 0.0], top_k=2)])
    with pytest.raises(PermissionDeniedError, match="search denied"):
        port.search(SCOPE, VectorQuery(vector=[1.0, 0.0], top_k=2))
    assert store.batch_calls == []


def test_resolve_search_batch_supports_dynamic_getattr_proxy() -> None:
    """自定义动态 __getattr__ 代理（不满足 getattr_static）经 resolve_search_batch 仍可直走批量。"""

    class _DynamicProxy:
        def __init__(self, inner: VectorStore) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    store = _FlagVectorStore(metric="ip", batch_search=True)
    store.insert(SCOPE, [VectorRecord(id="a", vector=[1.0, 0.0])])
    proxy = _DynamicProxy(store)

    # 验证动态代理确实无法通过 inspect.getattr_static（Python 3.12+ Protocol 判定场景）
    with pytest.raises(AttributeError):
        inspect.getattr_static(proxy, "search_batch")
    assert StoreCapability.BATCH_SEARCH in capabilities_of(proxy)
    batch_fn = resolve_search_batch(proxy)  # type: ignore[arg-type]
    hits = batch_fn(SCOPE, [VectorQuery(vector=[1.0, 0.0], top_k=2)])
    assert [[h.id for h in row] for row in hits] == [["a"]]
    assert store.batch_calls == [1]
