"""真实 Milvus 集成测试：复用原 collection 升级时旧物理 ID 行不得被新版本看到。

旧编码（无版本分量）的物理 ID 行如果仍在原 collection 里，只按 ``scope_*`` 过滤搜索会
命中它们，而点读/删除按新物理 ID 定位不到——搜得到却读不到、删不掉。这里直接写入一条
旧格式行，验证搜索与点读都只看当前版本命名空间；另验证按新编码最坏转义膨胀计算的
主键上限能写入边界长度的物理 ID。Milvus 不可达时自动 skip。
"""

from __future__ import annotations

import os
import uuid
from contextlib import suppress

import pytest

from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.storage._support import scope_segments
from jiuwen_memory.storage.types import VectorQuery, VectorRecord
from jiuwen_memory.storage.vector_impl.milvus_vector import MilvusVectorStore
from tests.support.whitebox import private

MILVUS_URI = os.getenv("AGENT_MEMORY_TEST_MILVUS_URI", "http://localhost:19530")
DIM = 4


@pytest.fixture(name="mv")
def _mv():
    pytest.importorskip("pymilvus")
    store = _connect_store(f"itest_upgrade_{uuid.uuid4().hex[:8]}")
    try:
        yield store
    finally:
        with suppress(Exception):
            store.client.drop_collection(private(store, "_collection"))


def _connect_store(collection: str, **kwargs) -> MilvusVectorStore:
    store = MilvusVectorStore(
        uri=MILVUS_URI,
        dim=DIM,
        collection=collection,
        **kwargs,
    )
    try:
        store.health()
        _ = store.client  # 触发建集合与装载
    except Exception as exc:
        pytest.skip(f"milvus unreachable on {MILVUS_URI}: {exc}")
    return store


def test_milvus_ignores_rows_from_the_old_id_encoding(mv):
    scope = Scope(org="itest", space="upgrade", user="u1")
    logical_id = "legacy-document"
    legacy_id = ":".join((*scope_segments(scope), logical_id))
    mv.client.insert(
        collection_name=private(mv, "_collection"),
        data=[
            {
                "id": legacy_id,
                "logical_id": logical_id,
                "vector": [1.0, 0.0, 0.0, 0.0],
                "scope_org": scope.org,
                "scope_space": scope.space,
                "scope_user": scope.user,
                "scope_agent": scope.agent,
                "scope_session": scope.session,
                "metadata": {"unit_id": "legacy-unit"},
            }
        ],
    )
    mv.insert(scope, [VectorRecord(id="fresh", vector=[1.0, 0.0, 0.0, 0.0])])
    query = VectorQuery(vector=[1.0, 0.0, 0.0, 0.0], top_k=5)

    assert [hit.id for hit in mv.search(scope, query)] == ["fresh"]
    assert mv.get(scope, [logical_id]) == []


def test_milvus_writes_physical_id_at_configured_max_length() -> None:
    """边界长度主键（版本+分隔符+五段 3× 转义+满长逻辑 ID）可 insert / upsert。"""
    pytest.importorskip("pymilvus")
    scope_len, id_len = 8, 16
    store = _connect_store(
        f"itest_maxlen_{uuid.uuid4().hex[:8]}",
        scope_field_max_length=scope_len,
        id_max_length=id_len,
    )
    try:
        max_scope = ("%/:" * 3)[:scope_len]
        scope = Scope(
            org=max_scope,
            space=max_scope,
            user=max_scope,
            agent=max_scope,
            session=max_scope,
        )
        logical_id = "l" * id_len
        store.insert(scope, [VectorRecord(id=logical_id, vector=[1.0, 0.0, 0.0, 0.0])])
        assert store.get(scope, [logical_id])[0].id == logical_id
        store.upsert(scope, [VectorRecord(id=logical_id, vector=[0.0, 1.0, 0.0, 0.0])])
        assert store.get(scope, [logical_id])[0].vector == [0.0, 1.0, 0.0, 0.0]
    finally:
        with suppress(Exception):
            store.client.drop_collection(private(store, "_collection"))
