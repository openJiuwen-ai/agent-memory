# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for optional VectorStore.upsert(), MilvusVectorStore.upsert(), and callers."""

from __future__ import annotations

import pytest

from jiuwen_memory.common.errors import (
    BackendError,
    ConflictError,
    PermissionDeniedError,
    RelocationInProgressError,
)
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource
from jiuwen_memory.config.routing import ActiveRouter, RoutingVectorStore
from jiuwen_memory.construction.evolver_impl.schema_entity_registry import SchemaEntityRegistry
from jiuwen_memory.construction.index_builder_impl._index_ops import scope_key, write_vector_index
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from jiuwen_memory.storage.security import StorageAccessContext, StorageAction, StorageSecurity
from jiuwen_memory.storage.shard_routing import RuleBasedShardResolver, ShardLocation
from jiuwen_memory.storage.shard_search import STORAGE_SHARD_FIELD
from jiuwen_memory.storage.store_manager_impl.composite_store_manager import CompositeStoreManager
from jiuwen_memory.storage.types import VectorRecord
from jiuwen_memory.storage.vector_impl.in_memory_vector_store import InMemoryVectorStore
from jiuwen_memory.storage.vector_impl.milvus_vector import MilvusVectorStore
from jiuwen_memory.storage.vector_impl.shard_routed_vector import ShardRoutedVectorStore
from tests.support.whitebox import set_private

pytestmark = pytest.mark.unit


class _FakeMilvusClient:
    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self.query_calls: list[dict] = []
        self.insert_calls: list[dict] = []
        self.upsert_calls: list[dict] = []
        self.upsert_error: Exception | None = None
        self.commit_before_upsert_error: bool = False

    def query(self, collection: str, **kwargs) -> list[dict]:
        self.query_calls.append({"collection": collection, **kwargs})
        return list(self.rows.values())

    def insert(self, collection: str, *, data: list[dict]) -> None:
        self.insert_calls.append({"collection": collection, "data": data})
        for row in data:
            self.rows[row["id"]] = row

    def upsert(self, collection: str, *, data: list[dict]) -> None:
        self.upsert_calls.append({"collection": collection, "data": data})
        if self.upsert_error is not None:
            if self.commit_before_upsert_error:
                for row in data:
                    self.rows[row["id"]] = row
            raise self.upsert_error
        for row in data:
            self.rows[row["id"]] = row

    @staticmethod
    def delete(collection: str, **kwargs) -> None:
        _ = (collection, kwargs)


def _milvus_store(
    collection: str = "mem_vec",
) -> tuple[MilvusVectorStore, _FakeMilvusClient]:
    store = MilvusVectorStore(uri="http://milvus:19530", collection=collection, dim=2)
    client = _FakeMilvusClient()
    set_private(store, "_client", client)
    set_private(store, "_client_uri", "http://milvus:19530")
    return store, client


class _RecordingSecurity(StorageSecurity):
    def __init__(self, *, denied: set[StorageAction] | None = None) -> None:
        self.denied = set(denied or ())
        self.calls: list[tuple[object, Scope, StorageAction, str]] = []

    def authorize(self, access, scope, action, resource) -> None:
        self.calls.append((access, scope, action, resource))
        if action in self.denied:
            raise PermissionDeniedError(f"denied {action.value}")


class _StaticLocator:
    def __init__(self, mapping: dict[str, str], *, moving: set[str] | None = None) -> None:
        self._mapping = mapping
        self._moving = frozenset(moving or ())

    def locate(self, scope: Scope, keys: list[str]) -> ShardLocation:
        _ = scope
        return ShardLocation(
            found={
                key: self._mapping[key]
                for key in keys
                if key in self._mapping and key not in self._moving
            },
            unlocated=frozenset(
                key for key in keys if key not in self._mapping and key not in self._moving
            ),
            moving=frozenset(key for key in keys if key in self._moving),
        )


def test_default_vector_store_upsert_raises_not_implemented() -> None:
    store = InMemoryVectorStore()
    with pytest.raises(NotImplementedError):
        store.upsert(Scope(org="o"), [VectorRecord(id="r1", vector=[1.0, 0.0])])


def test_milvus_upsert_skips_existing_ids_query_while_insert_preserves_conflict() -> None:
    store, client = _milvus_store()
    scope = Scope(org="acme", user="u1")
    rec1 = VectorRecord(id="u1-c1", vector=[1.0, 0.0], metadata={"unit_id": "u1"})
    rec1_v2 = VectorRecord(id="u1-c1", vector=[0.0, 1.0], metadata={"unit_id": "u1", "v": 2})

    store.upsert(scope, [])
    assert client.upsert_calls == [] and client.query_calls == []

    store.upsert(scope, [rec1])
    store.upsert(scope, [rec1_v2])
    assert client.query_calls == [], "Milvus upsert 不得触发 _existing_ids 查重"
    assert client.insert_calls == []
    assert len(client.upsert_calls) == 2
    stored = next(iter(client.rows.values()))
    assert stored["logical_id"] == "u1-c1"
    assert stored["metadata"] == {"unit_id": "u1", "v": 2}

    with pytest.raises(ConflictError):
        store.insert(scope, [rec1])
    assert len(client.query_calls) == 1, "insert 契约仍保留冲突预检"


def test_milvus_upsert_wraps_backend_error() -> None:
    store, client = _milvus_store()
    client.upsert_error = RuntimeError("milvus unavailable")
    with pytest.raises(BackendError, match="milvus upsert: milvus unavailable"):
        store.upsert(Scope(org="acme"), [VectorRecord(id="r1", vector=[1.0, 0.0])])


def test_authorized_proxy_requires_add_and_update_for_upsert() -> None:
    store, client = _milvus_store()
    security = _RecordingSecurity()
    manager = CompositeStoreManager(vector=store, security=security)
    scope = Scope(org="acme")
    access = StorageAccessContext(actor=scope)
    rec = VectorRecord(id="r1", vector=[1.0, 0.0])

    manager.vector().upsert(scope, [rec], access=access)
    assert [call[2] for call in security.calls] == [StorageAction.ADD, StorageAction.UPDATE]
    assert len(client.upsert_calls) == 1

    security.calls.clear()
    security.denied = {StorageAction.UPDATE}
    with pytest.raises(PermissionDeniedError, match="denied update"):
        manager.vector().upsert(scope, [rec], access=access)
    assert len(client.upsert_calls) == 1, "未过 UPDATE 授权时不得触达底层 upsert"

    security.denied = {StorageAction.ADD}
    with pytest.raises(PermissionDeniedError, match="denied add"):
        manager.vector().upsert(scope, [rec], access=access)
    assert len(client.upsert_calls) == 1, "未过 ADD 授权时不得触达底层 upsert"


def test_routing_vector_store_forwards_upsert_and_not_implemented() -> None:
    milvus, client = _milvus_store()
    memory = InMemoryVectorStore()
    cfg = DictConfigSource({"vector_store.active": "milvus"})
    router = ActiveRouter(
        namespace="vector_store",
        instances={"milvus": milvus, "memory": memory},
        config_source=cfg,
        default_name="milvus",
    )
    routed = RoutingVectorStore(router)
    scope = Scope(org="acme")
    rec = VectorRecord(id="r1", vector=[1.0, 0.0])

    routed.upsert(scope, [rec])
    assert len(client.upsert_calls) == 1 and client.query_calls == []

    cfg_mem = DictConfigSource({"vector_store.active": "memory"})
    routed_mem = RoutingVectorStore(
        ActiveRouter(
            namespace="vector_store",
            instances={"milvus": milvus, "memory": memory},
            config_source=cfg_mem,
            default_name="memory",
        )
    )
    with pytest.raises(NotImplementedError):
        routed_mem.upsert(scope, [rec])


@pytest.mark.parametrize("mode", ["shared", "split"])
def test_shard_routed_vector_upsert_forwards_and_propagates_not_implemented(mode: str) -> None:
    resolver = RuleBasedShardResolver(shards=["s1", "s2"], default_shard="s1", rules=[])
    locator = _StaticLocator({"u1": "s1", "u2": "s2"})
    s1, c1 = _milvus_store("col_s1")
    s2, c2 = _milvus_store("col_s2")
    kwargs = {"inner": s1} if mode == "shared" else {"stores": {"s1": s1, "s2": s2}}
    routed = ShardRoutedVectorStore(resolver=resolver, locator=locator, mode=mode, **kwargs)
    scope = Scope(org="acme")
    records = [
        VectorRecord(id="u1-c1", vector=[1.0, 0.0], metadata={"unit_id": "u1"}),
        VectorRecord(id="u2-c1", vector=[0.0, 1.0], metadata={"unit_id": "u2"}),
    ]

    routed.upsert(scope, records)
    assert c1.query_calls == [] and c2.query_calls == []
    if mode == "shared":
        assert len(c1.upsert_calls) == 2
        shards_written = {row["metadata"][STORAGE_SHARD_FIELD] for row in c1.rows.values()}
        assert shards_written == {"s1", "s2"}
    else:
        assert len(c1.upsert_calls) == 1 and len(c2.upsert_calls) == 1

    mem1, mem2 = InMemoryVectorStore(), InMemoryVectorStore()
    mem_kwargs = {"inner": mem1} if mode == "shared" else {"stores": {"s1": mem1, "s2": mem2}}
    mem_routed = ShardRoutedVectorStore(
        resolver=resolver, locator=locator, mode=mode, **mem_kwargs
    )
    with pytest.raises(NotImplementedError):
        mem_routed.upsert(scope, records)


def test_write_vector_index_prefers_upsert_and_falls_back_only_on_not_implemented() -> None:
    scope = Scope(org="acme", user="u1")
    rec = VectorRecord(id="u1-c1", vector=[1.0, 0.0], metadata={"unit_id": "u1"})
    groups = {scope_key(scope): [rec]}

    # 1. Milvus 直接走 upsert，0 次 query/insert
    milvus, client = _milvus_store()
    write_vector_index(milvus, groups)
    assert len(client.upsert_calls) == 1
    assert client.query_calls == [] and client.insert_calls == []

    # 2. 不支持 upsert 的后端回退 insert → update
    mem = InMemoryVectorStore()
    write_vector_index(mem, groups)
    updated = VectorRecord(id="u1-c1", vector=[0.0, 1.0], metadata={"unit_id": "u1"})
    write_vector_index(mem, {scope_key(scope): [updated]})
    assert mem.get(scope, ["u1-c1"])[0].vector == [0.0, 1.0]


def test_write_vector_index_propagates_permission_denied_without_fallback() -> None:
    """S09：upsert 授权拒绝不得吞错降级到 insert/update。"""
    scope = Scope(org="acme", user="u1")
    rec = VectorRecord(id="u1-c1", vector=[1.0, 0.0], metadata={"unit_id": "u1"})
    groups = {scope_key(scope): [rec]}

    add_only = _RecordingSecurity(denied={StorageAction.UPDATE})
    milvus, client = _milvus_store("col_auth")
    port = CompositeStoreManager(vector=milvus, security=add_only).vector()
    with pytest.raises(PermissionDeniedError, match="denied update"):
        write_vector_index(port, groups)
    assert client.upsert_calls == []
    assert client.insert_calls == []
    assert client.query_calls == []

    # 不支持 upsert 的后端在 insert 遇到权限拒绝时也不得降级到 update
    class _SpyNoUpsertVectorStore(InMemoryVectorStore):
        def __init__(self) -> None:
            super().__init__()
            self.insert_calls = 0
            self.update_calls = 0

        def insert(self, s: Scope, records: list[VectorRecord]) -> None:
            self.insert_calls += 1
            raise PermissionDeniedError("denied add")

        def update(self, s: Scope, records: list[VectorRecord]) -> None:
            self.update_calls += 1
            super().update(s, records)

    spy = _SpyNoUpsertVectorStore()
    with pytest.raises(PermissionDeniedError, match="denied add"):
        write_vector_index(spy, groups)
    assert spy.insert_calls == 1
    assert spy.update_calls == 0


def test_write_vector_index_propagates_backend_failure_without_insert_update_retry() -> None:
    """upsert 真实后端失败（含已提交但响应超时、分片部分成功）原样传播，不转走 insert/update。"""
    scope = Scope(org="acme", user="u1")
    rec = VectorRecord(id="u1-c1", vector=[1.0, 0.0], metadata={"unit_id": "u1"})
    groups = {scope_key(scope): [rec]}

    # 1. 服务端已完成 upsert 但响应超时：原样抛出 BackendError，不调用 insert/update
    milvus, client = _milvus_store("col_err")
    client.upsert_error = RuntimeError("response timeout after commit")
    client.commit_before_upsert_error = True
    with pytest.raises(BackendError, match="response timeout after commit"):
        write_vector_index(milvus, groups)
    assert len(client.upsert_calls) == 1
    assert client.insert_calls == []
    assert client.query_calls == []

    # 2. 分片部分成功（s1 成功，s2 upsert 超时）：原样抛出并保留精确 failed_ids，不重放整批
    resolver = RuleBasedShardResolver(shards=["s1", "s2"], default_shard="s1", rules=[])
    locator = _StaticLocator({"u1": "s1", "u2": "s2"})
    s1, c1 = _milvus_store("col_s1")
    s2, c2 = _milvus_store("col_s2")
    c2.upsert_error = RuntimeError("shard s2 timeout")
    routed = ShardRoutedVectorStore(
        resolver=resolver, locator=locator, mode="split", stores={"s1": s1, "s2": s2}
    )
    records = [
        VectorRecord(id="u1-c1", vector=[1.0, 0.0], metadata={"unit_id": "u1"}),
        VectorRecord(id="u2-c1", vector=[0.0, 1.0], metadata={"unit_id": "u2"}),
    ]
    with pytest.raises(BackendError, match="shard s2 timeout") as caught:
        write_vector_index(routed, {scope_key(scope): records})
    assert getattr(caught.value, "failed_ids", None) == ["u2-c1"]
    assert len(c1.upsert_calls) == 1 and len(c2.upsert_calls) == 1
    assert c1.insert_calls == [] and c2.insert_calls == []
    assert c1.query_calls == [] and c2.query_calls == []


def test_schema_entity_registry_upsert_vectors_prefers_upsert_and_propagates_denied(
    unit_factory,
) -> None:
    scope = Scope(org="acme", user="u1")
    entity = unit_factory("ent-1", "Alice", scope=scope)
    records = [VectorRecord(id="ent-1:name", vector=[1.0, 0.0], metadata={"unit_id": "ent-1"})]

    milvus, client = _milvus_store("col_ent")
    registry = SchemaEntityRegistry(InMemoryKVStore(), vector_store=milvus)
    # pylint: disable=protected-access
    registry._upsert_vectors(entity, records)
    assert len(client.upsert_calls) == 1
    assert client.query_calls == [] and client.insert_calls == []

    mem = InMemoryVectorStore()
    mem_registry = SchemaEntityRegistry(InMemoryKVStore(), vector_store=mem)
    # pylint: disable=protected-access
    mem_registry._upsert_vectors(entity, records)
    assert mem.get(scope, ["ent-1:name"])[0].id == "ent-1:name"

    # S09：权限拒绝原样传播，不得调用备用 get/update/insert 或落盘 manifest
    kv = InMemoryKVStore()
    add_only = _RecordingSecurity(denied={StorageAction.UPDATE})
    milvus_denied, client_denied = _milvus_store("col_ent_auth")
    port = CompositeStoreManager(vector=milvus_denied, security=add_only).vector()
    denied_registry = SchemaEntityRegistry(kv, vector_store=port)
    with pytest.raises(PermissionDeniedError, match="denied update"):
        # pylint: disable=protected-access
        denied_registry._upsert_vectors(entity, records)
    assert client_denied.upsert_calls == []
    assert client_denied.insert_calls == []
    assert client_denied.query_calls == []
    assert kv.scan(scope) == []


@pytest.mark.parametrize("reverse_order", [False, True])
def test_heterogeneous_split_upsert_falls_back_per_shard_without_data_loss(
    reverse_order: bool,
) -> None:
    """异构 split 分片（s1 支持 upsert、s2 不支持）无论输入顺序如何都不丢写。"""
    resolver = RuleBasedShardResolver(shards=["s1", "s2"], default_shard="s1", rules=[])
    locator = _StaticLocator({"u1": "s1", "u2": "s2", "u3": "s2"})
    s1, c1 = _milvus_store("col_s1")
    s2 = InMemoryVectorStore()
    scope = Scope(org="acme", user="u1")
    # s2 预先存在 u2-c1，但 u3-c1 是全新记录（混合新旧记录同时命中非 upsert 分片）
    s2.insert(scope, [VectorRecord(id="u2-c1", vector=[1.0, 0.0], metadata={"unit_id": "u2"})])

    routed = ShardRoutedVectorStore(
        resolver=resolver, locator=locator, mode="split", stores={"s1": s1, "s2": s2}
    )
    records = [
        VectorRecord(id="u1-c1", vector=[1.0, 0.0], metadata={"unit_id": "u1"}),
        VectorRecord(id="u2-c1", vector=[0.0, 1.0], metadata={"unit_id": "u2", "v": 2}),
        VectorRecord(id="u3-c1", vector=[0.5, 0.5], metadata={"unit_id": "u3"}),
    ]
    if reverse_order:
        records = [records[1], records[2], records[0]]

    write_vector_index(routed, {scope_key(scope): records})

    assert len(c1.upsert_calls) == 1
    assert c1.query_calls == [] and c1.insert_calls == []
    got_s2 = {rec.id: rec for rec in s2.get(scope, ["u2-c1", "u3-c1"])}
    assert set(got_s2) == {"u2-c1", "u3-c1"}
    assert got_s2["u2-c1"].vector == [0.0, 1.0]
    assert got_s2["u2-c1"].metadata == {"unit_id": "u2", "v": 2}
    assert got_s2["u3-c1"].vector == [0.5, 0.5]


def test_shard_routed_upsert_preserves_relocation_error_over_not_implemented() -> None:
    """存在 moving 记录时，非 upsert 分片按单分片回退，不掩盖 RelocationInProgressError。"""
    resolver = RuleBasedShardResolver(shards=["s1", "s2"], default_shard="s1", rules=[])
    locator = _StaticLocator({"u1": "s1", "u2": "s2"}, moving={"u1"})
    s1 = InMemoryVectorStore()
    s2 = InMemoryVectorStore()
    routed = ShardRoutedVectorStore(
        resolver=resolver, locator=locator, mode="split", stores={"s1": s1, "s2": s2}
    )
    scope = Scope(org="acme")
    records = [
        VectorRecord(id="u1-c1", vector=[1.0, 0.0], metadata={"unit_id": "u1"}),
        VectorRecord(id="u2-c1", vector=[0.0, 1.0], metadata={"unit_id": "u2"}),
    ]

    with pytest.raises(RelocationInProgressError) as caught:
        routed.upsert(scope, records)
    assert getattr(caught.value, "failed_ids", None) == ["u1-c1"]
    assert s2.get(scope, ["u2-c1"])[0].id == "u2-c1"
