# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""真实后端集成测试：ElasticsearchEntityStore。

覆盖两组正交用例：

- F11 双版本兼容（7.10.x~8.x）：hash 精确查询、bulk
  INSERT/LINK/UNLINK/DELETE_IF_EMPTY 生命周期、幂等操作的 404 容忍、按
  memory_id 反查、scope 隔离、builder auto 探测装配路径；
- 索引 settings 与可见性：真实服务端的 ``refresh_interval`` /
  ``number_of_shards`` / ``number_of_replicas=0``、``refresh="wait_for"``
  写后立即可见、``UNLINK_UPDATE`` / ``DELETE``（含 404）混批返回语义、
  hash-only 后端的 ``search()`` 能力拒绝。

需要真实 ES：

- 默认 ``http://localhost:9200``（``AGENT_MEMORY_TEST_ES_HOSTS`` 覆盖）
- 7.10.x 集群跑同一全集时设 ``AGENT_MEMORY_TEST_ES_API_STYLE=7``（需已装
  7.17 客户端），与 fulltext 集成同一约定

后端不可达时整组自动 skip；每个用例使用唯一索引名并在 teardown 删除。
"""

from __future__ import annotations

import os
import uuid
from contextlib import suppress

import pytest

from jiuwen_memory.common.errors import BackendError, UnsupportedCapabilityError
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.common.type_def.entity import (
    EntityOperation,
    EntityOpType,
    EntityRecord,
    EntityStoreFilters,
    hash_entity_text,
)
from jiuwen_memory.common.type_def.scope import space_id_from_scope
from jiuwen_memory.storage._es_client import verify_client_major_version
from jiuwen_memory.storage.entity_impl.elasticsearch_entity_store import (
    ElasticsearchEntityStore,
)
from tests.support.whitebox import private

pytestmark = pytest.mark.integration

ES_HOSTS = os.getenv("AGENT_MEMORY_TEST_ES_HOSTS", "http://localhost:9200")
ES_API_STYLE = os.getenv("AGENT_MEMORY_TEST_ES_API_STYLE", "8")
SCOPE = Scope(org="itest", space="entity_space", user="u1")
FILTERS = EntityStoreFilters(actor_id="u1")


def _make_record(
    record_id: str,
    entity_text: str,
    linked: tuple[str, ...],
) -> EntityRecord:
    return EntityRecord(
        id=record_id,
        space_id="entity_space",
        entity_text=entity_text,
        entity_type="PROPER",
        linked_memory_ids=linked,
        filters=FILTERS,
        entity_text_hash=hash_entity_text(entity_text.lower()),
    )


def _record(
    scope: Scope, entity_id: str, text: str, memory_ids: tuple[str, ...] = ()
) -> EntityRecord:
    """F11 用例的 scope 派生记录（space_id / filters 随 scope 走）。"""
    return EntityRecord(
        id=entity_id,
        space_id=space_id_from_scope(scope),
        entity_text=text,
        entity_text_hash=hash_entity_text(text),
        entity_type="person",
        linked_memory_ids=memory_ids,
        filters=EntityStoreFilters.from_scope(scope),
    )


def _filters(scope: Scope) -> EntityStoreFilters:
    return EntityStoreFilters.from_scope(scope)


@pytest.fixture(name="entity_index")
def _entity_index() -> str:
    """为每个测试生成唯一 Elasticsearch index 名称。"""
    return f"itest_entity_{uuid.uuid4().hex[:12]}"


@pytest.fixture(name="estore")
def _estore(entity_index: str):
    """连到真实 ES 的 entity store（唯一 index，风格随环境变量）；teardown 删索引。"""
    pytest.importorskip("elasticsearch")
    # 错配 fail-fast（与 fulltext 集成同一理由）：不把签名 TypeError 吞成 skip。
    verify_client_major_version(ES_API_STYLE, backend="entity integration")
    store = ElasticsearchEntityStore(
        hosts=ES_HOSTS, index=entity_index, api_style=ES_API_STYLE
    )
    try:
        store.health()
        store.ensure_index()
    except Exception as exc:
        pytest.skip(f"elasticsearch unreachable on {ES_HOSTS}: {exc}")
    yield store
    with suppress(Exception):
        store.client.indices.delete(index=entity_index, ignore_unavailable=True)


@pytest.fixture(name="es_entity")
def _es_entity(entity_index: str):
    """连到真实 ES 的实体存储（自定义短 refresh_interval 与 0 副本）；teardown 删索引。"""
    pytest.importorskip("elasticsearch")
    verify_client_major_version(ES_API_STYLE, backend="entity integration")
    store = ElasticsearchEntityStore(
        hosts=ES_HOSTS,
        index=entity_index,
        number_of_shards=1,
        number_of_replicas=0,
        refresh_interval="100ms",
        api_style=ES_API_STYLE,
    )
    try:
        store.health()
        store.ensure_index()
    except Exception as exc:
        pytest.skip(f"elasticsearch unreachable on {ES_HOSTS}: {exc}")
    yield store, entity_index
    with suppress(Exception):
        store.client.indices.delete(index=entity_index, ignore_unavailable=True)


# ------------------------------------------------------- F11 双版本兼容用例


def _hits_by_hash(store: ElasticsearchEntityStore, scope: Scope, text: str) -> list[EntityRecord]:
    return store.find_by_entity_text_hash(scope, (hash_entity_text(text),), filters=_filters(scope))


def test_entity_bulk_lifecycle(estore) -> None:
    """INSERT → hash 查询 → LINK 追加 → 反查 → UNLINK → DELETE_IF_EMPTY 全链。"""
    result = estore.execute_operations(
        SCOPE,
        [
            EntityOperation(
                type=EntityOpType.INSERT, record=_record(SCOPE, "e1", "张三", ("m1",))
            )
        ],
    )
    assert result.successful_ids == ["e1"], "INSERT 应全部成功"
    assert result.failed_ids == []

    hits = _hits_by_hash(estore, SCOPE, "张三")
    assert [r.id for r in hits] == ["e1"]
    assert hits[0].linked_memory_ids == ("m1",)

    result = estore.execute_operations(
        SCOPE,
        [
            EntityOperation(
                type=EntityOpType.LINK, record_id="e1", link_memory_ids=["m2", "m3"]
            )
        ],
    )
    assert result.successful_ids == ["e1"], "LINK 追加成功"
    hits = _hits_by_hash(estore, SCOPE, "张三")
    assert set(hits[0].linked_memory_ids) == {"m1", "m2", "m3"}, "LINK 幂等追加后应含全部关联"

    linked = estore.find_by_linked_memory_id(SCOPE, "m2", filters=_filters(SCOPE))
    assert [r.id for r in linked] == ["e1"], "反查应命中关联实体"

    result = estore.execute_operations(
        SCOPE,
        [
            EntityOperation(
                type=EntityOpType.UNLINK, record_id="e1", unlink_memory_ids=["m1", "m2"]
            )
        ],
    )
    assert result.successful_ids == ["e1"], "UNLINK 成功"
    assert estore.find_by_linked_memory_id(SCOPE, "m2", filters=_filters(SCOPE)) == []
    hits = _hits_by_hash(estore, SCOPE, "张三")
    assert hits[0].linked_memory_ids == ("m3",), "移除的关联不应再出现"

    estore.execute_operations(
        SCOPE,
        [
            EntityOperation(
                type=EntityOpType.UNLINK, record_id="e1", unlink_memory_ids=["m3"]
            )
        ],
    )
    result = estore.execute_operations(
        SCOPE,
        [EntityOperation(type=EntityOpType.DELETE_IF_EMPTY, record_id="e1")],
    )
    assert result.successful_ids == ["e1"], "判空删除应成功"
    assert _hits_by_hash(estore, SCOPE, "张三") == [], "删除后 hash 查询为空"


def test_entity_unlink_on_missing_doc_is_tolerated(estore) -> None:
    """幂等容忍：对不存在的文档 UNLINK 返回 404，按成功计（不产生失败）。"""
    result = estore.execute_operations(
        SCOPE,
        [
            EntityOperation(
                type=EntityOpType.UNLINK, record_id="ghost", unlink_memory_ids=["m1"]
            )
        ],
    )
    assert result.successful_ids == ["ghost"], "404 对幂等操作视为成功"
    assert result.failed_ids == []


def test_entity_scope_isolation(estore) -> None:
    """不同 space 的实体互不可见（space_id routing + term 过滤双保险）。"""
    other = Scope(org="itest", space="entity_space2", user="u1")
    estore.execute_operations(
        SCOPE,
        [
            EntityOperation(
                type=EntityOpType.INSERT,
                record=_record(SCOPE, "e-a", "实体甲", ("m1",)),
            )
        ],
    )
    estore.execute_operations(
        other,
        [
            EntityOperation(
                type=EntityOpType.INSERT,
                record=_record(other, "e-b", "实体甲", ("m9",)),
            )
        ],
    )

    hits_a = _hits_by_hash(estore, SCOPE, "实体甲")
    assert [r.id for r in hits_a] == ["e-a"], "本 scope 只见本 scope 实体"
    hits_b = _hits_by_hash(estore, other, "实体甲")
    assert [r.id for r in hits_b] == ["e-b"], "另一 scope 只见自己的实体"


def test_entity_builder_auto_detects_style_and_smoke(entity_index) -> None:
    """F11 auto 探测路径：经 builder 装配探测服务端大版本并完成一次最小读写。"""
    from jiuwen_memory.config import AssemblyContext
    from jiuwen_memory.storage.bootstrap import register_backends
    from jiuwen_memory.storage.entity_store import EntityStoreProducer

    register_backends()
    try:
        store = EntityStoreProducer.build(
            "elasticsearch",
            # 缺省默认走 8 不探测；本用例专测 auto 探测路径，须显式声明。
            {"hosts": ES_HOSTS, "index": entity_index, "api_style": "auto"},
            AssemblyContext(),
        )
    except BackendError as exc:
        # 同 fulltext 集成的契约：ES 不可达或客户端版本不匹配视为环境不具备，
        # 跳过而不是失败。
        pytest.skip(f"auto assembly unavailable on {ES_HOSTS}: {exc}")
    assert store is not None, "hosts 已配，实体端口应装配成功"
    try:
        store.execute_operations(
            SCOPE,
            [
                EntityOperation(
                    type=EntityOpType.INSERT,
                    record=_record(SCOPE, "e-auto", "自动探测", ("m1",)),
                )
            ],
        )
        hits = _hits_by_hash(store, SCOPE, "自动探测")
        assert [r.id for r in hits] == ["e-auto"], "auto 探测装配的路径必须可读写"
        assert private(store, "_api_style") in {"7", "8"}
    finally:
        with suppress(Exception):
            store.client.indices.delete(index=entity_index, ignore_unavailable=True)


# ------------------------------------------------------- 索引 settings 与混批


def test_es_entity_index_settings_applied(es_entity) -> None:
    """真实 ES 建索引后，服务端 settings 精确生效 shards/replicas=0/refresh_interval。"""
    store, index_name = es_entity
    settings_resp = store.client.indices.get_settings(index=index_name)
    index_settings = settings_resp[index_name]["settings"]["index"]
    assert index_settings["number_of_shards"] == "1"
    assert index_settings["number_of_replicas"] == "0"
    assert index_settings["refresh_interval"] == "100ms"


def test_es_entity_wait_for_immediate_visibility(es_entity) -> None:
    """INSERT + LINK 走 wait_for，不手动 refresh 即可被 hash 与反查接口立即读到。"""
    store, _ = es_entity
    alice = _make_record("e1", "Alice", ("m1",))

    insert_res = store.execute_operations(
        SCOPE,
        [EntityOperation(type=EntityOpType.INSERT, record=alice)],
    )
    assert insert_res.successful_ids == ["e1"]
    assert insert_res.failed_ids == []

    by_hash = store.find_by_entity_text_hash(
        SCOPE, (alice.entity_text_hash,), filters=FILTERS
    )
    assert [r.id for r in by_hash] == ["e1"]
    assert by_hash[0].linked_memory_ids == ("m1",)

    link_res = store.execute_operations(
        SCOPE,
        [EntityOperation(type=EntityOpType.LINK, record_id="e1", link_memory_ids=("m2",))],
    )
    assert link_res.successful_ids == ["e1"]
    assert link_res.failed_ids == []

    by_mem = store.find_by_linked_memory_id(SCOPE, "m2", filters=FILTERS)
    assert [r.id for r in by_mem] == ["e1"]
    assert set(by_mem[0].linked_memory_ids) == {"m1", "m2"}


def test_es_entity_mixed_unlink_update_and_delete_batch(es_entity) -> None:
    """真实 ES 混批：UNLINK_UPDATE 404 记入 failed_ids，DELETE 404 仍记入 successful_ids。"""
    store, _ = es_entity
    alice = _make_record("e1", "Alice", ("m1", "m2"))
    bob = _make_record("e2", "Bob", ("m1",))
    seed_res = store.execute_operations(
        SCOPE,
        [
            EntityOperation(type=EntityOpType.INSERT, record=alice),
            EntityOperation(type=EntityOpType.INSERT, record=bob),
        ],
    )
    assert set(seed_res.successful_ids) == {"e1", "e2"}
    assert seed_res.failed_ids == []

    updated_alice = _make_record("e1", "Alice", ("m2",))
    missing_update = _make_record("e_missing_update", "Ghost", ("m2",))
    mix_res = store.execute_operations(
        SCOPE,
        [
            EntityOperation(type=EntityOpType.UNLINK_UPDATE, record=updated_alice),
            EntityOperation(type=EntityOpType.UNLINK_UPDATE, record=missing_update),
            EntityOperation(type=EntityOpType.DELETE, record_id="e2"),
            EntityOperation(type=EntityOpType.DELETE, record_id="e_missing_delete"),
        ],
    )
    assert set(mix_res.successful_ids) == {"e1", "e2", "e_missing_delete"}
    assert mix_res.failed_ids == ["e_missing_update"]

    # 写后立即复核服务端状态：e1 仅剩 m2，e2 已删除
    after_hash = store.find_by_entity_text_hash(
        SCOPE, (alice.entity_text_hash, bob.entity_text_hash), filters=FILTERS
    )
    assert [r.id for r in after_hash] == ["e1"]
    assert after_hash[0].linked_memory_ids == ("m2",)
    assert store.find_by_linked_memory_id(SCOPE, "m1", filters=FILTERS) == []


def test_es_entity_search_raises_unsupported_capability(es_entity) -> None:
    """hash-only 后端能力声明与 search() 拒绝语义一致。"""
    store, _ = es_entity
    assert store.supports_semantic_search is False
    with pytest.raises(UnsupportedCapabilityError):
        store.search(SCOPE, [1.0, 0.0], top_k=3, filters=FILTERS)
