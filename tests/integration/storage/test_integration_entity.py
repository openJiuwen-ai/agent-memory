# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""真实后端集成测试：ElasticsearchEntityStore。

验证真实 Elasticsearch 服务端的索引 settings（``refresh_interval`` /
``number_of_shards`` / ``number_of_replicas=0``）、``refresh="wait_for"`` 写后
立即可见性、以及 ``UNLINK_UPDATE`` / ``DELETE``（含 404）混批返回语义。

需要真实 ES（默认 ``http://localhost:9200``，可用 ``AGENT_MEMORY_TEST_ES_HOSTS`` 覆盖）；
后端不可达时整组自动 skip；每个用例使用唯一索引名并在 teardown 删除。
"""

from __future__ import annotations

import os
import uuid
from contextlib import suppress

import pytest

from jiuwen_memory.common.errors import UnsupportedCapabilityError
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.common.type_def.entity import (
    EntityOperation,
    EntityOpType,
    EntityRecord,
    EntityStoreFilters,
    hash_entity_text,
)
from jiuwen_memory.storage.entity_impl.elasticsearch_entity_store import (
    ElasticsearchEntityStore,
)

pytestmark = pytest.mark.integration

ES_HOSTS = os.getenv("AGENT_MEMORY_TEST_ES_HOSTS", "http://localhost:9200")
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


@pytest.fixture(name="entity_index")
def _entity_index() -> str:
    return f"itest_entity_{uuid.uuid4().hex[:12]}"


@pytest.fixture(name="es_entity")
def _es_entity(entity_index: str):
    """连到真实 ES 的实体存储（自定义短 refresh_interval 与 0 副本）；teardown 删索引。"""
    pytest.importorskip("elasticsearch")
    store = ElasticsearchEntityStore(
        hosts=ES_HOSTS,
        index=entity_index,
        number_of_shards=1,
        number_of_replicas=0,
        refresh_interval="100ms",
    )
    try:
        store.health()
        store.ensure_index()
    except Exception as exc:
        pytest.skip(f"elasticsearch unreachable on {ES_HOSTS}: {exc}")
    yield store, entity_index
    with suppress(Exception):
        store.client.indices.delete(index=entity_index, ignore_unavailable=True)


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
