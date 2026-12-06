# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""F09 S4：EntityStore 契约补齐（Scope / shards / 增量 UNLINK / 兼容适配器）。"""

from __future__ import annotations

import sys
from types import ModuleType

import pytest

from jiuwen_memory.common.errors import (
    UnsupportedStorageCapabilityError,
    ValidationError,
)
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.common.type_def.entity import (
    EntityBatchResult,
    EntityOperation,
    EntityOpType,
    EntityRecord,
    EntityStoreFilters,
    hash_entity_text,
)
from jiuwen_memory.storage.capability import StoreCapability
from jiuwen_memory.storage.entity_impl.in_memory_entity_store import InMemoryEntityStore
from jiuwen_memory.storage.entity_impl.legacy_entity_store_adapter import (
    LegacyEntityStoreAdapter,
)
from jiuwen_memory.storage.entity_impl.shard_routed_entity import ShardRoutedEntityStore
from jiuwen_memory.storage.shard_routing import RuleBasedShardResolver, ShardLocation

pytestmark = pytest.mark.unit

SCOPE = Scope(org="acme", user="u1")
FILTERS = EntityStoreFilters(actor_id="u1")
HASH = hash_entity_text("alice")


def record(record_id: str = "e1", linked: tuple[str, ...] = ("u1",)) -> EntityRecord:
    return EntityRecord(
        id=record_id,
        space_id="acme",
        entity_text="Alice",
        entity_type="PROPER",
        linked_memory_ids=linked,
        filters=FILTERS,
        entity_text_hash=HASH,
        embedding=[1.0, 0.0],
    )


def test_memory_store_unlink_is_incremental_and_keeps_empty_record() -> None:
    """TC-S4-4：UNLINK 从不删除记录；空记录不被查询返回。"""
    store = InMemoryEntityStore()
    store.execute_operations(
        SCOPE, [EntityOperation(type=EntityOpType.INSERT, record=record(linked=("u1", "u2")))]
    )
    result = store.execute_operations(
        SCOPE,
        [
            EntityOperation(
                type=EntityOpType.UNLINK, record_id="e1", unlink_memory_ids=("u1", "u2")
            )
        ],
    )
    assert result.successful_ids == ["e1"]
    assert store.find_by_entity_text_hash(SCOPE, (HASH,), filters=FILTERS) == []
    # 记录还在（未被删除），DELETE_IF_EMPTY 再次确认时删除
    kept = store.execute_operations(
        SCOPE, [EntityOperation(type=EntityOpType.DELETE_IF_EMPTY, record_id="e1")]
    )
    assert kept.successful_ids == ["e1"]


def test_memory_store_delete_if_empty_noop_on_non_empty() -> None:
    store = InMemoryEntityStore()
    store.execute_operations(
        SCOPE, [EntityOperation(type=EntityOpType.INSERT, record=record())]
    )
    store.execute_operations(
        SCOPE, [EntityOperation(type=EntityOpType.DELETE_IF_EMPTY, record_id="e1")]
    )
    assert store.find_by_entity_text_hash(SCOPE, (HASH,), filters=FILTERS)


def test_memory_store_unlink_missing_record_is_idempotent() -> None:
    """TC-S4：对不存在的记录 UNLINK 幂等成功（不报失败）。"""
    store = InMemoryEntityStore()
    result = store.execute_operations(
        SCOPE,
        [
            EntityOperation(
                type=EntityOpType.UNLINK, record_id="missing", unlink_memory_ids=("u1",)
            )
        ],
    )
    assert result.successful_ids == ["missing"]
    assert not result.failed_ids


def test_memory_store_shards_view() -> None:
    """TC-S4-2：关联按分片分组，shards 过滤只返回选中分组。"""
    store = InMemoryEntityStore()
    store.execute_operations(
        SCOPE,
        [
            EntityOperation(
                type=EntityOpType.INSERT,
                record=record(linked=("u1", "u2")),
                memory_shards={"u1": "profile", "u2": "working"},
            )
        ],
    )
    found = store.find_by_entity_text_hash(
        SCOPE, (HASH,), filters=FILTERS, shards=frozenset({"working"})
    )
    assert found[0].linked_memory_ids == ("u2",)
    assert store.find_by_entity_text_hash(
        SCOPE, (HASH,), filters=FILTERS, shards=frozenset({"main"})
    ) == []


def test_memory_store_filters_isolate_actor() -> None:
    store = InMemoryEntityStore()
    store.execute_operations(
        SCOPE, [EntityOperation(type=EntityOpType.INSERT, record=record())]
    )
    assert store.find_by_entity_text_hash(
        SCOPE, (HASH,), filters=EntityStoreFilters(actor_id="other")
    ) == []


def test_memory_store_search_scores_embedding() -> None:
    store = InMemoryEntityStore()
    store.execute_operations(
        SCOPE, [EntityOperation(type=EntityOpType.INSERT, record=record())]
    )
    hits = store.search(SCOPE, [1.0, 0.0], top_k=5, filters=FILTERS)
    assert [hit.record.id for hit in hits] == ["e1"]
    assert store.search(SCOPE, [0.0, 1.0], top_k=5, filters=FILTERS) == []


# ---------------------------------------------------------------------------
# 旧签名兼容适配器
# ---------------------------------------------------------------------------


class _LegacyStore:
    """旧签名实现：首参 space_id: str，只有 UNLINK_UPDATE / DELETE。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []
        self._records = {("acme", "e1"): record(linked=("u1", "u2"))}

    @staticmethod
    def store_type():
        return InMemoryEntityStore().store_type()

    @staticmethod
    def health() -> None:
        return None

    @staticmethod
    def ensure_index() -> None:
        return None

    def find_by_entity_text_hash(self, space_id, hashes, *, filters, limit=500):
        self.calls.append(("find", (space_id, hashes)))
        return list(self._records.values()) if space_id == "acme" else []

    def find_by_linked_memory_id(self, space_id, memory_id, *, filters):
        self.calls.append(("linked", (space_id, memory_id)))
        return [
            rec
            for rec in self._records.values()
            if memory_id in rec.linked_memory_ids
        ]

    def execute_operations(self, space_id, operations):
        self.calls.append(("ops", (space_id, tuple(op.type for op in operations))))
        successful: list[str] = []
        for op in operations:
            if op.type is EntityOpType.DELETE:
                self._records.pop((space_id, op.record_id), None)
                successful.append(op.record_id)
            elif op.type is EntityOpType.UNLINK_UPDATE:
                self._records[(space_id, op.record.id)] = op.record
                successful.append(op.record.id)
        return EntityBatchResult(successful_ids=successful, failed_ids=[])

    def search(self, space_id, query_vector, *, top_k, filters):
        self.calls.append(("search", (space_id,)))
        return []


def test_legacy_adapter_translates_scope_and_warns() -> None:
    """TC-S4-14：旧签名适配器可用 + 废弃告警 + 非原子声明。"""
    legacy = _LegacyStore()
    with pytest.warns(DeprecationWarning):
        adapter = LegacyEntityStoreAdapter(legacy, component="third-party")
    assert StoreCapability.ATOMIC_UNLINK not in adapter.capabilities()
    records = adapter.find_by_entity_text_hash(SCOPE, (HASH,), filters=FILTERS)
    assert [item.id for item in records] == ["e1"]
    assert legacy.calls[0] == ("find", ("acme", (HASH,)))
    adapter.execute_operations(
        SCOPE,
        [
            EntityOperation(
                type=EntityOpType.UNLINK, record_id="e1", unlink_memory_ids=("u1",)
            )
        ],
    )
    assert legacy.calls[-1][0] == "ops"
    assert legacy.calls[-1][1][0] == "acme"


def test_legacy_adapter_rejects_shards() -> None:
    with pytest.warns(DeprecationWarning):
        adapter = LegacyEntityStoreAdapter(_LegacyStore())
    with pytest.raises(UnsupportedStorageCapabilityError):
        adapter.find_by_entity_text_hash(
            SCOPE, (HASH,), filters=FILTERS, shards=frozenset({"working"})
        )


def test_shard_routed_rejects_legacy_inner() -> None:
    """TC-S4-10：包装层拒绝未声明 atomic_unlink 的内层。"""
    with pytest.warns(DeprecationWarning):
        adapter = LegacyEntityStoreAdapter(_LegacyStore())
    with pytest.raises(UnsupportedStorageCapabilityError):
        from jiuwen_memory.storage.entity_impl.shard_routed_entity import (
            ShardRoutedEntityStore,
        )

        ShardRoutedEntityStore(
            resolver=RuleBasedShardResolver(
                shards=["main"], default_shard="main", rules=[]
            ),
            locator=_NoopLocator(),
            mode="shared",
            inner=adapter,
        )


class _NoopLocator:
    @staticmethod
    def locate(scope, unit_ids):
        return ShardLocation()


def test_entity_unknown_shard_rejected() -> None:
    store = InMemoryEntityStore()
    with pytest.raises(ValidationError):
        from jiuwen_memory.storage.entity_impl.shard_routed_entity import (
            ShardRoutedEntityStore,
        )

        ShardRoutedEntityStore(
            resolver=RuleBasedShardResolver(
                shards=["main"], default_shard="main", rules=[]
            ),
            locator=_NoopLocator(),
            mode="split",
            stores={"main": store},
        ).find_by_entity_text_hash(
            SCOPE, (HASH,), filters=FILTERS, shards=frozenset({"ghost"})
        )


# ---------------------------------------------------------------------------
# ES 实体：分片视图 / 空记录 / 幂等 404（不连真实 ES，测纯函数）
# ---------------------------------------------------------------------------


def _es_hit(*, by_shard: dict[str, list[str]], union: list[str]) -> dict:
    return {
        "_id": "e1",
        "_source": {
            "space_id": "acme",
            "entity_text_hash": HASH,
            "entity_type": "PROPER",
            "linked_memory_ids": union,
            "linked_by_shard": by_shard,
            "actor_id": "u1",
        },
    }


def test_es_hit_projects_only_selected_shards() -> None:
    """P1：指定 shards 时 ES 返回的关联只能是选中分组的并集。"""
    from jiuwen_memory.storage.entity_impl.elasticsearch_entity_store import (
        ElasticsearchEntityStore,
    )

    hit = _es_hit(by_shard={"profile": ["u1"], "working": ["u2"]}, union=["u1", "u2"])
    assert getattr(ElasticsearchEntityStore, "_hit_to_entity_record")(
        hit, frozenset({"working"})
    ).linked_memory_ids == ("u2",)
    assert getattr(ElasticsearchEntityStore, "_hit_to_entity_record")(
        hit, frozenset({"main"})
    ).linked_memory_ids == ()


def test_es_bulk_404_tolerated_for_idempotent_ops() -> None:
    """P1：split 扇出的 UNLINK / DELETE_IF_EMPTY 在缺失文档上不得计为失败。"""
    from jiuwen_memory.storage.entity_impl.elasticsearch_entity_store import (
        ElasticsearchEntityStore,
    )

    response = {
        "items": [
            {"update": {"_id": "e1@working", "status": 404}},
            {"update": {"_id": "e1@profile", "status": 200}},
            {"create": {"_id": "e2@main", "status": 404}},
        ]
    }
    result = getattr(ElasticsearchEntityStore, "_parse_bulk_response_with_tolerance")(
        response, [("e1@working", True), ("e1@profile", True), ("e2@main", False)]
    )
    assert result.successful_ids == ["e1@working", "e1@profile"]
    assert result.failed_ids == ["e2@main"]


class _FakeElasticsearchIndices:
    """ensure_index 的最小索引桩：索引视为不存在，由 store 走创建分支。"""

    @staticmethod
    def exists(**_kwargs: object) -> bool:
        """索引视为不存在，让 store 走创建分支。"""
        return False

    @staticmethod
    def create(**_kwargs: object) -> None:
        """创建索引无需动作，请求体由 bulk 记录。"""
        return None


class _CapturingBulkClient:
    """只记录 bulk 请求体的 ES client 桩，不发起网络调用。"""

    def __init__(self) -> None:
        """初始化索引桩与请求记录。"""
        self.indices = _FakeElasticsearchIndices()
        self.operations: list[dict] = []
        self.routing: str = ""

    def bulk(self, *, operations: list[dict], refresh: str, routing: str) -> dict:
        """记录本次 bulk 请求体，并按一条成功 item 返回。"""
        self.operations = list(operations)
        self.routing = routing
        doc_id = operations[0]["update"]["_id"] if operations else ""
        return {"items": [{"update": {"_id": doc_id, "status": 200}}]}


def _es_store_for_bulk(monkeypatch: pytest.MonkeyPatch):
    """用假 elasticsearch 模块装配 store，不触碰被测对象的受保护成员。"""
    from jiuwen_memory.storage.entity_impl.elasticsearch_entity_store import (
        ElasticsearchEntityStore,
    )

    client = _CapturingBulkClient()

    def create_client(*_args: object, **_kwargs: object) -> _CapturingBulkClient:
        return client

    elasticsearch = ModuleType("elasticsearch")
    elasticsearch.Elasticsearch = create_client
    monkeypatch.setitem(sys.modules, "elasticsearch", elasticsearch)

    return ElasticsearchEntityStore(hosts="http://localhost:9200"), client


def test_es_link_bulk_keeps_upsert_sibling_to_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1：#386 LINK 的 upsert 必须与 script 平级，嵌进 script 会被 ES 拒收整批。"""
    store, client = _es_store_for_bulk(monkeypatch)
    result = store.execute_operations(
        SCOPE,
        [
            EntityOperation(
                type=EntityOpType.LINK,
                record_id="e1",
                link_memory_ids=("u2",),
                record=record(linked=("u1",)),
            )
        ],
    )

    action, body = client.operations
    assert action == {
        "update": {"_index": "memory_entities", "_id": "e1", "routing": "acme"}
    }
    assert "upsert" not in body["script"], "upsert 不得嵌在 script 内部"
    assert body["upsert"]["linked_memory_ids"] == ["u1"]
    assert body["script"]["params"]["memory_ids"] == ["u2"]
    assert body["scripted_upsert"] is True, "缺失文档时也要执行脚本追加本次 ids"
    assert result.successful_ids == ["e1"]


def test_es_link_bulk_without_record_has_no_upsert_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1：LINK 不带模板时只追加已存在的物理文档，不得凭空给 upsert/scripted_upsert。"""
    store, client = _es_store_for_bulk(monkeypatch)
    store.execute_operations(
        SCOPE,
        [EntityOperation(type=EntityOpType.LINK, record_id="e1", link_memory_ids=("u2",))],
    )

    body = client.operations[1]
    assert "upsert" not in body
    assert "scripted_upsert" not in body
    assert body["script"]["params"]["memory_ids"] == ["u2"]


class _DictShardLocator:
    """测试用分片定位桩：只有显式给出归属的 id 才能定位。"""

    def __init__(self, mapping: dict[str, str]) -> None:
        """保存 unit_id → shard 的固定映射。"""
        self._mapping = mapping

    def locate(self, scope: Scope, unit_ids: list[str]) -> ShardLocation:
        """返回已定位与未定位的部分结果。"""
        found = {uid: self._mapping[uid] for uid in unit_ids if uid in self._mapping}
        return ShardLocation(found=found, unlocated=frozenset(set(unit_ids) - set(found)))


def _split_es_store(monkeypatch: pytest.MonkeyPatch, mapping: dict[str, str]):
    """按分片建独立 ES store + 捕获 client，检查 split 包装层下发的 bulk 请求体。"""
    from jiuwen_memory.storage.entity_impl.elasticsearch_entity_store import (
        ElasticsearchEntityStore,
    )

    clients: dict[str, _CapturingBulkClient] = {}
    current: dict[str, _CapturingBulkClient] = {}

    def create_client(*_args: object, **_kwargs: object) -> _CapturingBulkClient:
        return current["client"]

    elasticsearch = ModuleType("elasticsearch")
    elasticsearch.Elasticsearch = create_client
    monkeypatch.setitem(sys.modules, "elasticsearch", elasticsearch)

    stores = {}
    for shard in ("working", "profile", "main"):
        current["client"] = _CapturingBulkClient()
        store = ElasticsearchEntityStore(
            hosts="http://localhost:9200", index=f"memory_entities_{shard}"
        )
        assert store.client is current["client"]  # 立即建 client，固定捕获目标
        stores[shard] = store
        clients[shard] = current["client"]

    routed = ShardRoutedEntityStore(
        resolver=RuleBasedShardResolver(
            shards=["working", "profile", "main"], default_shard="main", rules=[]
        ),
        locator=_DictShardLocator(mapping),
        mode="split",
        stores=stores,
    )
    routed.ensure_index()
    return routed, clients


def test_split_link_upsert_template_keeps_same_shard_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2：split 下物理文档缺失时，upsert 模板必须带上同分片的历史关联。

    只带本批新 id 会让历史 ``linked_memory_ids`` 落在所有分片桶之外：按分片过滤
    召回不可见，Grouped UNLINK 也会把它们当成「已无分组」移出并集。
    """
    routed, clients = _split_es_store(
        monkeypatch, {"u1": "profile", "u1b": "profile", "u2": "working"}
    )
    # profile 物理文档「缺失」：不先 INSERT，直接 LINK；record 携带历史关联 u1。
    # u2 属于 working，不得混进 profile 的 upsert 模板。
    result = routed.execute_operations(
        SCOPE,
        [
            EntityOperation(
                type=EntityOpType.LINK,
                record_id="e1",
                link_memory_ids=("u1b",),
                record=record(linked=("u1", "u2")),
            )
        ],
    )

    assert result.successful_ids == ["e1"], result
    assert not clients["working"].operations and not clients["main"].operations
    body = clients["profile"].operations[1]
    assert body["upsert"]["linked_memory_ids"] == ["u1", "u1b"]
    assert body["upsert"]["linked_by_shard"] == {"profile": ["u1", "u1b"]}
    assert body["upsert"]["linked_shards"] == ["profile"]
    assert body["script"]["params"]["memory_ids"] == ["u1b"]
    assert body["script"]["params"]["shards"] == {"u1": "profile", "u1b": "profile"}
    assert body["scripted_upsert"] is True


def test_legacy_adapter_is_configurable_from_yaml() -> None:
    """P1：legacy target 可从配置装配，并自动识别旧签名实现。"""
    from jiuwen_memory.config.context import AssemblyContext
    from jiuwen_memory.storage.entity_store import EntityStoreProducer

    with EntityStoreProducer.registration_scope():
        EntityStoreProducer.register("old_impl")(lambda config: _LegacyStore())
        with pytest.warns(DeprecationWarning):
            adapter = EntityStoreProducer.build(
                "legacy",
                {
                    "legacy_store": {"target": "old_impl"},
                    "component": "third-party",
                },
                AssemblyContext(),
            )
        assert adapter.store_type() is not None
        assert adapter.find_by_entity_text_hash(
            SCOPE, (HASH,), filters=FILTERS
        )[0].id == "e1"


def test_legacy_target_passes_through_new_signature() -> None:
    """新签名实现经 legacy target 时原样返回，不重复包装。"""
    from jiuwen_memory.config.context import AssemblyContext
    from jiuwen_memory.storage.entity_store import EntityStoreProducer

    inner = InMemoryEntityStore()
    adapter = EntityStoreProducer.build(
        "legacy", {"legacy_store": inner}, AssemblyContext()
    )
    assert adapter is inner
