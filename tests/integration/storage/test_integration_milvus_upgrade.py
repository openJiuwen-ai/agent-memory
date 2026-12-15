"""真实 Milvus 集成测试：复用原 collection 升级时旧物理 ID 行不得被新版本看到。

旧编码（无版本分量）的物理 ID 行如果仍在原 collection 里，只按 ``scope_*`` 过滤搜索会
命中它们，而点读/删除按新物理 ID 定位不到——搜得到却读不到、删不掉。这里直接写入一条
旧格式行，验证搜索与点读都只看当前版本命名空间。Milvus 不可达时自动 skip。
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
    store = MilvusVectorStore(
        uri=MILVUS_URI,
        dim=DIM,
        collection=f"itest_upgrade_{uuid.uuid4().hex[:8]}",
    )
    try:
        store.health()
        _ = store.client  # 触发建集合与装载
    except Exception as exc:
        pytest.skip(f"milvus unreachable on {MILVUS_URI}: {exc}")
    yield store
    with suppress(Exception):
        store.client.drop_collection(private(store, "_collection"))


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
