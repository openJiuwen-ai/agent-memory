# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""F09 S4：EntityStore 契约补齐（Scope / shards / 增量 UNLINK / 兼容适配器）。"""

from __future__ import annotations

import sys
from types import ModuleType

import pytest

from jiuwen_memory.common.errors import (
    UnsupportedCapabilityError,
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

    def __init__(self) -> None:
        self.created_settings: dict | None = None

    @staticmethod
    def exists(**_kwargs: object) -> bool:
        """索引视为不存在，让 store 走创建分支。"""
        return False

    def create(self, **kwargs: object) -> None:
        """记录建索引 settings，请求体由 bulk 记录。"""
        settings = kwargs.get("settings")
        self.created_settings = dict(settings) if isinstance(settings, dict) else None


class _CapturingBulkClient:
    """只记录 bulk 请求体的 ES client 桩，不发起网络调用。"""

    def __init__(self) -> None:
        """初始化索引桩与请求记录。"""
        self.indices = _FakeElasticsearchIndices()
        self.operations: list[dict] = []
        self.routing: str = ""
        self.refresh: str = ""

    def bulk(self, *, operations: list[dict], refresh: str, routing: str) -> dict:
        """记录本次 bulk 请求体，并按一条成功 item 返回。"""
        self.operations = list(operations)
        self.routing = routing
        self.refresh = refresh
        doc_id = operations[0]["update"]["_id"] if operations else ""
        return {"items": [{"update": {"_id": doc_id, "status": 200}}]}


def _es_store_for_bulk(monkeypatch: pytest.MonkeyPatch, **store_kwargs: object):
    """用假 elasticsearch 模块装配 store，不触碰被测对象的受保护成员。"""
    from jiuwen_memory.storage.entity_impl.elasticsearch_entity_store import (
        ElasticsearchEntityStore,
    )

    client = _CapturingBulkClient()

    def create_client(*_args: object, **_kwargs: object) -> _CapturingBulkClient:
        return client

    elasticsearch = ModuleType("elasticsearch")
    elasticsearch.Elasticsearch = create_client
    # 装配期 api 风格校验读已装客户端大版本（F11）；本套用例语境是 8.x。
    elasticsearch.__version__ = "8.13.4"
    monkeypatch.setitem(sys.modules, "elasticsearch", elasticsearch)

    return ElasticsearchEntityStore(hosts="http://localhost:9200", **store_kwargs), client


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


def test_es_entity_store_default_settings_and_wait_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """默认构造不写 refresh_interval（沿用 ES 1s），bulk 保持 wait_for，声明不支持语义检索。"""
    default_store, default_client = _es_store_for_bulk(monkeypatch)
    assert default_store.supports_semantic_search is False
    assert InMemoryEntityStore().supports_semantic_search is True
    default_store.execute_operations(
        SCOPE,
        [EntityOperation(type=EntityOpType.LINK, record_id="e1", link_memory_ids=("u2",))],
    )
    assert default_client.refresh == "wait_for"
    assert default_client.indices.created_settings == {
        "number_of_shards": 32,
        "number_of_replicas": 1,
    }


def test_es_entity_store_custom_index_settings_and_env_expansion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """自定义 refresh_interval / number_of_replicas=0 与 YAML ${VAR} 展开均准确透传。"""
    from jiuwen_memory.config.config import Config
    from jiuwen_memory.config.context import AssemblyContext
    from jiuwen_memory.storage.entity_store import EntityStoreProducer

    tuned_store, tuned_client = _es_store_for_bulk(
        monkeypatch,
        number_of_shards=1,
        number_of_replicas=0,
        refresh_interval=" 100MS ",
    )
    tuned_store.ensure_index()
    assert tuned_client.indices.created_settings == {
        "number_of_shards": 1,
        "number_of_replicas": 0,
        "refresh_interval": "100ms",
    }

    built = EntityStoreProducer.build(
        "elasticsearch",
        {
            "hosts": "http://localhost:9200",
            "number_of_shards": " 1 ",
            "number_of_replicas": "0",
            "refresh_interval": "50ms",
            # 单测不连网：显式声明风格跳过装配期 auto 探测（F11）。
            "api_style": "8",
        },
        AssemblyContext(),
    )
    # pylint: disable=protected-access
    assert built._build_index_settings() == {
        "number_of_shards": 1,
        "number_of_replicas": 0,
        "refresh_interval": "50ms",
    }

    yaml_ctx = Config.from_yaml_str(
        """
        entity_store:
          default:
            target: elasticsearch
            params:
              hosts: "http://localhost:9200"
              number_of_shards: "${UNSET_ENTITY_SHARDS:-1}"
              number_of_replicas: "${UNSET_ENTITY_REPLICAS:-0}"
              refresh_interval: "${UNSET_ENTITY_REFRESH:-}"
              api_style: "8"
          fallback_empty:
            target: elasticsearch
            params:
              hosts: "http://localhost:9200"
              number_of_replicas: "${UNSET_ENTITY_REPLICAS:-}"
              refresh_interval: "   "
              api_style: "8"
        """
    ).context()
    built_from_yaml = EntityStoreProducer.build_named("default", yaml_ctx)
    built_empty_env = EntityStoreProducer.build_named("fallback_empty", yaml_ctx)
    # pylint: disable=protected-access
    assert built_from_yaml._build_index_settings() == {
        "number_of_shards": 1,
        "number_of_replicas": 0,
    }
    assert built_empty_env._build_index_settings() == {
        "number_of_shards": 32,
        "number_of_replicas": 1,
    }


def test_es_entity_store_zero_fallback_compat_and_long_timeout() -> None:
    """list_limit/shards 兼容 0 回落默认；replicas=0 透传；长 timeout 放行对应刷新间隔。"""
    from jiuwen_memory.storage.entity_impl.elasticsearch_entity_store import (
        ElasticsearchEntityStore,
    )

    long_timeout_store = ElasticsearchEntityStore(
        hosts="http://localhost:9200",
        refresh_interval="30s",
        request_timeout=60,
    )
    # pylint: disable=protected-access
    assert long_timeout_store._refresh_interval == "30s"

    zero_fallback = ElasticsearchEntityStore(
        hosts="http://localhost:9200",
        list_limit=0,
        number_of_shards="0",
        number_of_replicas=0,
    )
    # pylint: disable=protected-access
    assert zero_fallback._list_limit == 10000
    assert zero_fallback._number_of_shards == 32
    assert zero_fallback._number_of_replicas == 0


@pytest.mark.parametrize(
    ("bad_interval", "request_timeout"),
    [
        ("-1", None),
        ("0ms", None),
        ("0s", None),
        ("1.5s", None),
        ("1\uff10ms", None),
        ("abc", None),
        (True, None),
        (100, None),
        ("10s", None),
        ("30s", None),
        ("1m", None),
        ("30s", float("inf")),
        ("30s", "inf"),
    ],
)
def test_es_entity_store_rejects_invalid_refresh_interval(
    bad_interval: object,
    request_timeout: object,
) -> None:
    """非法 refresh_interval（含负数/0/小数/Unicode 数字/非字符串/超 timeout/非有限超时）均拒绝。"""
    from jiuwen_memory.storage.entity_impl.elasticsearch_entity_store import (
        ElasticsearchEntityStore,
    )

    kwargs: dict[str, object] = {
        "hosts": "http://localhost:9200",
        "refresh_interval": bad_interval,
    }
    if request_timeout is not None:
        kwargs["request_timeout"] = request_timeout
    with pytest.raises(ValidationError, match="refresh_interval"):
        ElasticsearchEntityStore(**kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("param_name", "bad_value"),
    [
        ("number_of_replicas", -1),
        ("number_of_replicas", "-1"),
        ("number_of_replicas", True),
        ("number_of_replicas", False),
        ("number_of_replicas", 1.5),
        ("number_of_replicas", "1.5"),
        ("number_of_replicas", "abc"),
        ("number_of_shards", -1),
        ("number_of_shards", "-1"),
        ("number_of_shards", True),
        ("number_of_shards", "1.5"),
    ],
)
def test_es_entity_store_rejects_invalid_int_settings(
    param_name: str,
    bad_value: object,
) -> None:
    """整型索引配置拒绝负数、布尔、小数与非法字符串。"""
    from jiuwen_memory.storage.entity_impl.elasticsearch_entity_store import (
        ElasticsearchEntityStore,
    )

    with pytest.raises(ValidationError, match=param_name):
        ElasticsearchEntityStore(
            hosts="http://localhost:9200",
            **{param_name: bad_value},  # type: ignore[arg-type]
        )


def test_entity_store_supports_semantic_search_and_shard_consistency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """supports_semantic_search 全链路透传，且混合分片声明与 search() 行为一致（S09 §6）。"""
    from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource
    from jiuwen_memory.config.routing import ActiveRouter, RoutingStoreManager
    from jiuwen_memory.storage.entity_impl.shard_routed_entity import ShardRoutedEntityStore
    from jiuwen_memory.storage.security import StorageSecurity
    from jiuwen_memory.storage.store_manager_impl.composite_store_manager import (
        CompositeStoreManager,
    )

    es_store, _ = _es_store_for_bulk(monkeypatch)
    resolver = RuleBasedShardResolver(shards=["s1", "s2"], default_shard="s1", rules=[])

    mem_s1 = InMemoryEntityStore()
    mem_s1.execute_operations(
        SCOPE, [EntityOperation(type=EntityOpType.INSERT, record=record("e1"))]
    )
    hetero = ShardRoutedEntityStore(
        resolver=resolver,
        locator=_NoopLocator(),
        mode="split",
        stores={"s1": mem_s1, "s2": es_store},
    )
    homo_s1 = InMemoryEntityStore()
    homo_s1.execute_operations(
        SCOPE, [EntityOperation(type=EntityOpType.INSERT, record=record("e1"))]
    )
    homo = ShardRoutedEntityStore(
        resolver=resolver,
        locator=_NoopLocator(),
        mode="split",
        stores={"s1": homo_s1, "s2": InMemoryEntityStore()},
    )
    shared_es = ShardRoutedEntityStore(
        resolver=resolver, locator=_NoopLocator(), mode="shared", inner=es_store
    )
    shared_mem_inner = InMemoryEntityStore()
    shared_mem_inner.execute_operations(
        SCOPE, [EntityOperation(type=EntityOpType.INSERT, record=record("e1"))]
    )
    shared_mem = ShardRoutedEntityStore(
        resolver=resolver, locator=_NoopLocator(), mode="shared", inner=shared_mem_inner
    )

    assert hetero.supports_semantic_search is False
    assert homo.supports_semantic_search is True
    assert shared_es.supports_semantic_search is False
    assert shared_mem.supports_semantic_search is True

    # S09 §6：混合分片声明 supports_semantic_search=False 时，即使 shards 收窄到内存分片
    # 也必须在 search() 入口统一抛 UnsupportedCapabilityError，而非部分成功、部分抛错。
    for target_shards in (None, frozenset({"s1"}), frozenset({"s2"})):
        with pytest.raises(UnsupportedCapabilityError):
            hetero.search(
                SCOPE, [1.0, 0.0], top_k=3, filters=FILTERS, shards=target_shards
            )
    with pytest.raises(UnsupportedCapabilityError):
        shared_es.search(SCOPE, [1.0, 0.0], top_k=3, filters=FILTERS)

    # 全部分片均支持语义检索时，search() 正常返回结果
    homo_hits = homo.search(SCOPE, [1.0, 0.0], top_k=3, filters=FILTERS, shards=frozenset({"s1"}))
    assert [h.record.id for h in homo_hits] == ["e1"]
    shared_hits = shared_mem.search(SCOPE, [1.0, 0.0], top_k=3, filters=FILTERS)
    assert [h.record.id for h in shared_hits] == ["e1"]

    class _NoAuthShouldBeCalled(StorageSecurity):
        def __init__(self) -> None:
            self.calls = 0

        def authorize(self, access, scope, action, resource) -> None:
            _ = (access, scope, action, resource)
            self.calls += 1

    sec = _NoAuthShouldBeCalled()
    mgr_es = CompositeStoreManager(entity=es_store, security=sec)
    mgr_mem = CompositeStoreManager(entity=InMemoryEntityStore(), security=sec)
    assert mgr_es.entity().supports_semantic_search is False
    assert mgr_mem.entity().supports_semantic_search is True
    assert sec.calls == 0, "读取只读能力属性 supports_semantic_search 不得触发 authorize"

    with pytest.warns(DeprecationWarning):
        legacy_default = LegacyEntityStoreAdapter(_LegacyStore())
    assert legacy_default.supports_semantic_search is True

    cfg = DictConfigSource({"store_manager.active": "es"})
    routed_mgr = RoutingStoreManager(
        ActiveRouter(
            namespace="store_manager",
            instances={"es": mgr_es, "mem": mgr_mem},
            config_source=cfg,
            default_name="es",
        )
    )
    port = routed_mgr.entity()
    assert port.supports_semantic_search is False
    cfg.put("store_manager.active", "mem")
    assert port.supports_semantic_search is True


def test_es_entity_store_unlink_update_and_delete_mixed_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UNLINK_UPDATE 与 DELETE 混批：验证请求顺序、action_meta 对齐及 UNLINK_UPDATE 不容忍 404。"""
    mix_store, mix_client = _es_store_for_bulk(monkeypatch)
    seen_bulk_ops: list[list[dict]] = []
    responses = iter(
        [
            {
                "items": [
                    {"update": {"_id": "e1", "status": 200}},
                    {"delete": {"_id": "e2", "status": 404}},
                ]
            },
            {
                "items": [
                    {"update": {"_id": "e1", "status": 404}},
                    {"delete": {"_id": "e2", "status": 404}},
                ]
            },
        ]
    )

    def _recording_bulk(*, operations: list[dict], **_kwargs: object) -> dict:
        seen_bulk_ops.append(list(operations))
        return next(responses)

    monkeypatch.setattr(mix_client, "bulk", _recording_bulk)
    mix_ops = [
        EntityOperation(type=EntityOpType.UNLINK_UPDATE, record=record("e1")),
        EntityOperation(type=EntityOpType.DELETE, record_id="e2"),
    ]
    mix_res = mix_store.execute_operations(SCOPE, mix_ops)
    assert [next(iter(item)) for item in seen_bulk_ops[0] if "doc" not in item] == [
        "update",
        "delete",
    ]
    assert seen_bulk_ops[0][0]["update"]["_id"] == "e1"
    assert seen_bulk_ops[0][2]["delete"]["_id"] == "e2"
    assert mix_res.successful_ids == ["e1", "e2"]
    assert mix_res.failed_ids == []

    # UNLINK_UPDATE 404 记入 failed_ids（tolerant=False），DELETE 404 仍视为成功（tolerant=True）
    mix_res_404 = mix_store.execute_operations(SCOPE, mix_ops)
    assert mix_res_404.successful_ids == ["e2"]
    assert mix_res_404.failed_ids == ["e1"]
