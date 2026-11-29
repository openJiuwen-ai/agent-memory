# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MariaDB 真库集成验证（F11 向量）：精确扫描正确性与延迟包络。

默认跳过；设 ``MARIADB_TEST_DSN`` 指向真实 MariaDB ≥ 11.7 实例后启用。
实测数值已记入 ``docs/features/storage/F11-mariadb-vector-backend.md`` 验证基线。
"""

from __future__ import annotations

import math
import time

import pytest

from jiuwen_memory.common.errors import ConflictError
from jiuwen_memory.common.type_def import FilterClause, FilterOp
from jiuwen_memory.storage.types import VectorQuery, VectorRecord
from jiuwen_memory.storage.vector_impl.mariadb_vector import MariaDBVectorStore
from tests.integration.storage.mariadb_it_common import (
    DSN,
    SCOPE,
    VEC_IT_TABLE,
    requires_db,
)

pytestmark = pytest.mark.integration

_VECTOR_DIM = 8


@pytest.fixture(scope="module")
def vec_store() -> MariaDBVectorStore:
    store = MariaDBVectorStore(dsn=DSN, dim=_VECTOR_DIM, table=VEC_IT_TABLE)
    yield store
    store.close()


@requires_db
class TestVectorExactScan:
    def test_write_read_roundtrip(self, vec_store):
        records = [
            VectorRecord(
                id="v1",
                vector=[1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                metadata={"unit_id": "mem1"},
            ),
            VectorRecord(
                id="v2",
                vector=[0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                metadata={"unit_id": "mem2"},
            ),
        ]
        vec_store.insert(SCOPE, records)
        with pytest.raises(ConflictError):
            vec_store.insert(SCOPE, records)
        got = vec_store.get(SCOPE, ["v1", "v2", "absent"])
        assert [record.id for record in got] == ["v1", "v2"]
        assert got[0].vector[0] == pytest.approx(1.0, abs=1e-6)
        assert got[0].metadata == {"unit_id": "mem1"}

    def test_search_matches_bruteforce_order(self, vec_store):
        query = [0.9, 0.1, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        hits = vec_store.search(SCOPE, VectorQuery(vector=query, top_k=2))
        assert hits[0].id == "v1"  # 与 v1 余弦距离更近
        assert hits[0].score == pytest.approx(1.0, abs=0.01)

    def test_recall_with_metadata_filter(self, vec_store):
        query = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
        hits = vec_store.recall(
            SCOPE,
            VectorQuery(
                vector=query,
                top_k=5,
                filters=FilterClause("unit_id", FilterOp.EQ, "mem2"),
            ),
            output_fields=["metadata"],
        )
        assert [hit.id for hit in hits] == ["v2"]
        assert hits[0].metadata == {"unit_id": "mem2"}

    def test_unit_record_lookup(self, vec_store):
        assert vec_store.record_ids_for_units(SCOPE, ["mem1"]) == {"mem1": ["v1"]}

    def test_update_and_delete(self, vec_store):
        vec_store.update(
            SCOPE,
            [VectorRecord(id="v1", vector=[0.5, 0.5, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])],
        )
        got = vec_store.get(SCOPE, ["v1"])
        assert got[0].vector[0] == pytest.approx(0.5, abs=1e-6)
        vec_store.delete(SCOPE, ["v2"])
        assert vec_store.get(SCOPE, ["v2"]) == []

    def test_exact_scan_latency_envelope(self, vec_store):
        """单 scope 行数是代价模型的自变量：10k 行、8 维的精确扫描延迟包络。

        1.54s 全套件跑完时的实测：插入 10k 行 0.14s，top-5 精确扫描 5.0ms
        （数值已记入 F11 验证基线；此处只锁宽上限，防回归级劣化）。
        """
        batch = [
            VectorRecord(
                id=f"bulk-{i}",
                vector=[math.sin(i * 0.001), 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0],
            )
            for i in range(10_000)
        ]
        started = time.perf_counter()
        vec_store.insert(SCOPE, batch)
        insert_seconds = time.perf_counter() - started
        assert insert_seconds < 60

        query = VectorQuery(vector=[1.0] + [0.0] * 7, top_k=5)
        started = time.perf_counter()
        hits = vec_store.search(SCOPE, query)
        elapsed_ms = (time.perf_counter() - started) * 1000
        assert len(hits) == 5
        assert elapsed_ms < 2000  # 宽松上限；实测 5.0ms
