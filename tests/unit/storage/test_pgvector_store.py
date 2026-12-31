# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline unit tests for PgVectorStore: extension_schema, native upsert, and index modes."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

import pytest

from jiuwen_memory.common.errors import BackendError, PermissionDeniedError, ValidationError
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.config import AssemblyContext
from jiuwen_memory.construction.index_builder_impl._index_ops import scope_key, write_vector_index
from jiuwen_memory.storage.bootstrap import register_backends
from jiuwen_memory.storage.security import StorageAccessContext, StorageAction, StorageSecurity
from jiuwen_memory.storage.shard_routing import RuleBasedShardResolver, ShardLocation
from jiuwen_memory.storage.store_manager_impl.composite_store_manager import CompositeStoreManager
from jiuwen_memory.storage.types import VectorQuery, VectorRecord
from jiuwen_memory.storage.vector import VectorProducer
from jiuwen_memory.storage.vector_impl.pgvector_vector import PgVectorStore
from jiuwen_memory.storage.vector_impl.shard_routed_vector import ShardRoutedVectorStore
from tests.support.whitebox import private, private_method, set_private

pytestmark = pytest.mark.unit

DSN = "postgresql://user:pass@localhost:5432/agent_memory"
SCOPE = Scope(org="acme", space="s1", user="u1", agent="a1", session="sess1")


class _FakeConn:
    def __init__(
        self,
        log: list[tuple[str, str, tuple[Any, ...]]],
        *,
        ext_version: str | None = "0.8.3",
        ext_schema: str = "public",
        table_exists: bool = True,
        table_has_rows: bool = False,
        actual_dim: int = 4,
        fetch_rows: list[tuple[Any, ...]] | None = None,
        execute_error: Exception | None = None,
    ) -> None:
        self._log = log
        self._ext_version = ext_version
        self._ext_schema = ext_schema
        self._table_exists = table_exists
        self._table_has_rows = table_has_rows
        self._actual_dim = actual_dim
        self._fetch_rows = fetch_rows or []
        self._execute_error = execute_error

    @asynccontextmanager
    async def transaction(self):
        self._log.append(("tx_begin", "", ()))
        yield
        self._log.append(("tx_commit", "", ()))

    async def execute(self, sql: str, *params: Any) -> str:
        self._log.append(("execute", sql, params))
        if self._execute_error is not None:
            raise self._execute_error
        return "OK"

    async def fetch(self, sql: str, *params: Any) -> list[tuple[Any, ...]]:
        self._log.append(("fetch", sql, params))
        if self._execute_error is not None:
            raise self._execute_error
        return list(self._fetch_rows)

    async def fetchrow(self, sql: str, *params: Any) -> tuple[Any, ...] | None:
        self._log.append(("fetchrow", sql, params))
        if "FROM pg_extension" in sql:
            if self._ext_version is None:
                return None
            if "pg_namespace" in sql:
                return (self._ext_version, self._ext_schema)
            return (self._ext_version,)
        if "SELECT EXISTS" in sql:
            if "pg_class" in sql:
                return (self._table_exists,)
            return (self._table_has_rows,)
        if "a.atttypmod" in sql:
            return (self._actual_dim,)
        return None


class _FakePool:
    def __init__(
        self,
        *,
        ext_version: str | None = "0.8.3",
        ext_schema: str = "public",
        table_exists: bool = True,
        table_has_rows: bool = False,
        actual_dim: int = 4,
        fetch_rows: list[tuple[Any, ...]] | None = None,
        execute_error: Exception | None = None,
    ) -> None:
        self.calls: list[tuple[str, str, tuple[Any, ...]]] = []
        self._conn = _FakeConn(
            self.calls,
            ext_version=ext_version,
            ext_schema=ext_schema,
            table_exists=table_exists,
            table_has_rows=table_has_rows,
            actual_dim=actual_dim,
            fetch_rows=fetch_rows,
            execute_error=execute_error,
        )

    @asynccontextmanager
    async def acquire(self):
        yield self._conn

    async def close(self) -> None:
        return None


class _RecordingSecurity(StorageSecurity):
    def __init__(self, *, denied: set[StorageAction] | None = None) -> None:
        self.denied = set(denied or ())
        self.calls: list[tuple[object, Scope, StorageAction, str]] = []

    def authorize(self, access, scope, action, resource) -> None:
        self.calls.append((access, scope, action, resource))
        if action in self.denied:
            raise PermissionDeniedError(f"denied {action.value}")


class _StaticLocator:
    def __init__(self, mapping: dict[str, str]) -> None:
        self._mapping = mapping

    def locate(self, scope: Scope, keys: list[str]) -> ShardLocation:
        _ = scope
        return ShardLocation(
            found={key: self._mapping[key] for key in keys if key in self._mapping},
            unlocated=frozenset(key for key in keys if key not in self._mapping),
            moving=frozenset(),
        )


def _bound_store(
    *,
    table: str = "agent_memory_vectors",
    dim: int = 4,
    metric_type: str = "COSINE",
    index_type: str = "hnsw",
    extension_schema: str | None = None,
    ivfflat_lists: int = 100,
    ivfflat_probes: int = 10,
    ivfflat_max_probes: int | None = None,
    auto_create_schema: bool = True,
    create_extension: bool = True,
    table_has_rows: bool = False,
    pool: _FakePool | None = None,
) -> tuple[PgVectorStore, _FakePool]:
    fake_pool = pool or _FakePool(
        ext_schema=extension_schema or "public",
        table_has_rows=table_has_rows,
        actual_dim=dim,
    )
    store = PgVectorStore(
        dsn=DSN,
        table=table,
        dim=dim,
        metric_type=metric_type,
        index_type=index_type,
        extension_schema=extension_schema,
        ivfflat_lists=ivfflat_lists,
        ivfflat_probes=ivfflat_probes,
        ivfflat_max_probes=ivfflat_max_probes,
        auto_create_schema=auto_create_schema,
        create_extension=create_extension,
    )
    set_private(store, "_pool", fake_pool)
    set_private(store, "_pool_dsn", DSN)
    return store, fake_pool


def test_pgvector_constructor_validates_extension_schema_and_ivfflat_params() -> None:
    with pytest.raises(ValidationError, match="dim"):
        PgVectorStore(dsn=DSN, dim=True)  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="extension_schema"):
        PgVectorStore(dsn=DSN, dim=4, extension_schema="")
    with pytest.raises(ValidationError, match="extension_schema"):
        PgVectorStore(dsn=DSN, dim=4, extension_schema="   ")
    with pytest.raises(ValidationError, match="ivfflat_lists"):
        PgVectorStore(dsn=DSN, dim=4, index_type="ivfflat", ivfflat_lists=0)
    with pytest.raises(ValidationError, match="ivfflat_lists"):
        PgVectorStore(dsn=DSN, dim=4, index_type="ivfflat", ivfflat_lists=True)  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="ivfflat_probes"):
        PgVectorStore(dsn=DSN, dim=4, index_type="ivfflat", ivfflat_probes=-1)
    with pytest.raises(ValidationError, match="ivfflat_max_probes"):
        PgVectorStore(dsn=DSN, dim=4, index_type="ivfflat", ivfflat_max_probes=0)


def test_pgvector_factory_forwards_extension_schema_and_ivfflat_params() -> None:
    register_backends()
    store = VectorProducer.build(
        "pgvector",
        {
            "dsn": DSN,
            "dim": 8,
            "index_type": "ivfflat",
            "ivfflat_lists": 256,
            "ivfflat_probes": 16,
            "ivfflat_max_probes": 64,
            "extension_schema": " extensions ",
        },
        AssemblyContext(),
    )
    assert isinstance(store, PgVectorStore), "工厂应返回 PgVectorStore 实例"
    assert private(store, "_index_type") == "ivfflat"
    assert private(store, "_ivfflat_lists") == 256
    assert private(store, "_ivfflat_probes") == 16
    assert private(store, "_ivfflat_max_probes") == 64
    assert private(store, "_extension_schema") == "extensions"


def test_pgvector_ensure_schema_supports_custom_extension_schema_and_checks_mismatch() -> None:
    store, pool = _bound_store(dim=4, extension_schema="extensions", index_type="hnsw")
    asyncio.run(private_method(store, "_ensure_schema")(pool))

    executed = [sql for kind, sql, _ in pool.calls if kind == "execute"]
    assert any('CREATE SCHEMA IF NOT EXISTS "extensions"' in sql for sql in executed), (
        "启用 create_extension 时应先确保 extension_schema 存在"
    )
    assert any(
        'CREATE EXTENSION IF NOT EXISTS vector SCHEMA "extensions"' in sql for sql in executed
    ), "应在指定 extension_schema 中创建 pgvector 扩展"
    assert any('embedding "extensions".vector(4) NOT NULL' in sql for sql in executed), (
        "建表语句应使用 schema 限定的 vector 类型"
    )
    assert any(
        'USING hnsw (embedding "extensions".vector_cosine_ops)' in sql for sql in executed
    ), "HNSW 索引应使用 schema 限定的 opclass"

    # auto_create_schema=False 且扩展位于预期 schema 时校验通过
    match_pool = _FakePool(ext_schema="extensions", actual_dim=4)
    match_store, _ = _bound_store(
        dim=4,
        extension_schema="extensions",
        auto_create_schema=False,
        pool=match_pool,
    )
    asyncio.run(private_method(match_store, "_ensure_schema")(match_pool))

    # auto_create_schema=False 且扩展实际不在配置 schema 时，建池即报错
    mismatch_pool = _FakePool(ext_schema="public", actual_dim=4)
    mismatch_store, _ = _bound_store(
        dim=4,
        extension_schema="extensions",
        auto_create_schema=False,
        pool=mismatch_pool,
    )
    with pytest.raises(ValidationError, match="extension_schema"):
        asyncio.run(private_method(mismatch_store, "_ensure_schema")(mismatch_pool))

    # extension_schema=None 保持既有裸 vector DDL 完全兼容
    default_store, default_pool = _bound_store(dim=4, extension_schema=None, index_type="hnsw")
    asyncio.run(private_method(default_store, "_ensure_schema")(default_pool))
    default_ddl = [sql for kind, sql, _ in default_pool.calls if kind == "execute"]
    assert any(sql == "CREATE EXTENSION IF NOT EXISTS vector" for sql in default_ddl)
    assert any("embedding vector(4) NOT NULL" in sql for sql in default_ddl)
    assert any("USING hnsw (embedding vector_cosine_ops)" in sql for sql in default_ddl)


def test_pgvector_insert_and_update_qualify_vector_type_for_extension_schema() -> None:
    pool = _FakePool(ext_schema="extensions", fetch_rows=[("r1",)])
    store, _ = _bound_store(dim=2, extension_schema="extensions", pool=pool)
    rec = VectorRecord(id="r1", vector=[1.0, 0.0], metadata={"k": "v"})

    store.insert(SCOPE, [rec])
    store.update(SCOPE, [rec])
    fetch_sqls = [sql for kind, sql, _ in pool.calls if kind == "fetch"]
    assert len(fetch_sqls) == 2
    assert '::"extensions".vector' in fetch_sqls[0], "insert 应使用 schema 限定的 vector 转型"
    assert '::"extensions".vector' in fetch_sqls[1], "update 应使用 schema 限定的 vector 转型"


@pytest.mark.parametrize(
    ("metric_type", "expected_op"),
    [
        ("COSINE", "<=>"),
        ("L2", "<->"),
        ("IP", "<#>"),
    ],
)
def test_pgvector_search_and_recall_qualify_operator_and_type_for_extension_schema(
    metric_type: str, expected_op: str
) -> None:
    pool_ext = _FakePool(
        ext_schema="extensions",
        fetch_rows=[("doc-1", {"k": "v"}, 0.9)],
    )
    store_ext, _ = _bound_store(
        dim=2,
        metric_type=metric_type,
        extension_schema="extensions",
        pool=pool_ext,
    )
    hits = store_ext.recall(
        SCOPE,
        VectorQuery(vector=[1.0, 0.0], top_k=3),
        output_fields=["metadata"],
    )
    assert len(hits) == 1 and hits[0].id == "doc-1" and hits[0].metadata == {"k": "v"}

    fetch_sql = next(sql for kind, sql, _ in pool_ext.calls if kind == "fetch")
    expected_qualified_op = f'OPERATOR("extensions".{expected_op})'
    assert expected_qualified_op in fetch_sql, (
        "自定义 extension_schema 必须使用 OPERATOR(schema.op)"
    )
    assert '::"extensions".vector' in fetch_sql, "查询向量转换必须限定 extension_schema"

    # 默认 extension_schema=None 保持与既有 SQL 完全兼容
    pool_default = _FakePool(fetch_rows=[("doc-1", 0.9)])
    store_default, _ = _bound_store(dim=2, metric_type=metric_type, pool=pool_default)
    searched = store_default.search(SCOPE, VectorQuery(vector=[1.0, 0.0], top_k=3))
    assert len(searched) == 1 and searched[0].id == "doc-1"
    default_sql = next(sql for kind, sql, _ in pool_default.calls if kind == "fetch")
    assert f"embedding {expected_op} $1::vector" in default_sql
    assert "OPERATOR(" not in default_sql


def test_pgvector_upsert_generates_atomic_on_conflict_dedups_and_validates() -> None:
    store, pool = _bound_store(dim=2, extension_schema="extensions")

    # 空批次直接返回，不触达连接池
    store.upsert(SCOPE, [])
    assert pool.calls == [], "空批次 upsert 不应访问数据库"

    # 即使被后续同 id 覆盖，错误维度也必须在建连前被拦截
    with pytest.raises(ValidationError, match="dimension mismatch"):
        store.upsert(
            SCOPE,
            [
                VectorRecord(id="r1", vector=[1.0]),
                VectorRecord(id="r1", vector=[1.0, 0.0]),
            ],
        )
    assert pool.calls == [], "维度校验失败不应访问数据库"

    # 同批重复 id 按最后一条去重，避免 PostgreSQL CardinalityViolationError
    store.upsert(
        SCOPE,
        [
            VectorRecord(id="r1", vector=[1.0, 0.0], metadata={"v": 1}),
            VectorRecord(id="r2", vector=[0.0, 1.0], metadata={"v": 1}),
            VectorRecord(id="r1", vector=[0.5, 0.5], metadata={"v": 2}),
        ],
    )
    assert len(pool.calls) == 1 and pool.calls[0][0] == "execute", "upsert 应为单条写语句且零预读"
    sql, params = pool.calls[0][1], pool.calls[0][2]
    assert "ON CONFLICT (" in sql and "DO UPDATE SET" in sql
    assert "embedding = EXCLUDED.embedding" in sql and "metadata = EXCLUDED.metadata" in sql
    assert '::"extensions".vector' in sql
    # 去重后只有 2 条记录（每条 8 个参数），且 r1 保留 v=2
    assert len(params) == 16
    assert params[0] == "r1" and params[1] == "[0.5,0.5]" and params[7] == {"v": 2}
    assert params[8] == "r2" and params[9] == "[0.0,1.0]" and params[15] == {"v": 1}


def test_pgvector_upsert_wraps_backend_error_and_works_with_proxy_sharding_and_writer() -> None:
    failing_pool = _FakePool(execute_error=RuntimeError("connection lost"))
    failing_store, _ = _bound_store(dim=2, pool=failing_pool)
    with pytest.raises(BackendError, match="pgvector upsert: connection lost"):
        failing_store.upsert(SCOPE, [VectorRecord(id="r1", vector=[1.0, 0.0])])

    # 授权代理要求同时具备 ADD 与 UPDATE 权限
    store, pool = _bound_store(dim=2)
    security = _RecordingSecurity()
    manager = CompositeStoreManager(vector=store, security=security)
    access = StorageAccessContext(actor=SCOPE)
    rec = VectorRecord(id="u1-c1", vector=[1.0, 0.0], metadata={"unit_id": "u1"})

    manager.vector().upsert(SCOPE, [rec], access=access)
    assert [c[2] for c in security.calls] == [StorageAction.ADD, StorageAction.UPDATE]
    assert len(pool.calls) == 1

    security.denied = {StorageAction.UPDATE}
    with pytest.raises(PermissionDeniedError, match="denied update"):
        manager.vector().upsert(SCOPE, [rec], access=access)
    assert len(pool.calls) == 1, "未通过授权时不得触发底层 upsert"

    # write_vector_index 与 ShardRoutedVectorStore 直接走原生 upsert，0 次 SELECT 预读
    s1, p1 = _bound_store(table="vec_s1", dim=2)
    s2, p2 = _bound_store(table="vec_s2", dim=2)
    resolver = RuleBasedShardResolver(shards=["s1", "s2"], default_shard="s1", rules=[])
    locator = _StaticLocator({"u1": "s1", "u2": "s2"})
    routed = ShardRoutedVectorStore(
        resolver=resolver,
        locator=locator,
        mode="split",
        stores={"s1": s1, "s2": s2},
    )
    records = [
        VectorRecord(id="u1-c1", vector=[1.0, 0.0], metadata={"unit_id": "u1"}),
        VectorRecord(id="u2-c1", vector=[0.0, 1.0], metadata={"unit_id": "u2"}),
    ]
    write_vector_index(routed, {scope_key(SCOPE): records})
    assert len(p1.calls) == 1 and p1.calls[0][0] == "execute"
    assert len(p2.calls) == 1 and p2.calls[0][0] == "execute"
    assert "ON CONFLICT" in p1.calls[0][1] and "ON CONFLICT" in p2.calls[0][1]


def test_pgvector_ivfflat_and_none_schema_and_knn_settings_are_isolated() -> None:
    # 1a. ivfflat 空表初始化：跳过自动建索引（避免 0 行训练空质心），build_index() 拒绝空表
    empty_ivf_store, empty_ivf_pool = _bound_store(
        dim=4,
        metric_type="L2",
        index_type="ivfflat",
        ivfflat_lists=128,
        ivfflat_probes=12,
        ivfflat_max_probes=48,
        extension_schema="extensions",
        table_has_rows=False,
    )
    asyncio.run(private_method(empty_ivf_store, "_ensure_schema")(empty_ivf_pool))
    empty_ddl_sqls = [sql for kind, sql, _ in empty_ivf_pool.calls if kind == "execute"]
    assert not any("USING ivfflat" in sql for sql in empty_ddl_sqls), (
        "空表初始化不得自动建 IVFFlat 索引"
    )
    assert not any("USING hnsw" in sql for sql in empty_ddl_sqls)
    with pytest.raises(ValidationError, match="empty table"):
        empty_ivf_store.build_index()

    # 1b. ivfflat 非空表初始化 + build_index(rebuild=True)：建对应 lists 与 opclass 索引并 ANALYZE
    ivf_store, ivf_pool = _bound_store(
        dim=4,
        metric_type="L2",
        index_type="ivfflat",
        ivfflat_lists=128,
        ivfflat_probes=12,
        ivfflat_max_probes=48,
        extension_schema="extensions",
        table_has_rows=True,
    )
    asyncio.run(private_method(ivf_store, "_ensure_schema")(ivf_pool))
    ddl_sqls = [sql for kind, sql, _ in ivf_pool.calls if kind == "execute"]
    assert any(
        'USING ivfflat (embedding "extensions".vector_l2_ops) WITH (lists = 128)' in sql
        for sql in ddl_sqls
    ), "表非空时 ivfflat 模式应创建对应 lists 与 opclass 的 IVFFlat 索引"
    assert not any("USING hnsw" in sql for sql in ddl_sqls)

    ivf_pool.calls.clear()
    assert ivf_store.build_index(rebuild=True) is True
    rebuild_sqls = [sql for kind, sql, _ in ivf_pool.calls if kind == "execute"]
    assert any(
        'DROP INDEX IF EXISTS "public"."agent_memory_vectors_embedding_ivfflat_idx"' in sql
        for sql in rebuild_sqls
    )
    assert any(
        'USING ivfflat (embedding "extensions".vector_l2_ops) WITH (lists = 128)' in sql
        for sql in rebuild_sqls
    )
    assert any('ANALYZE "public"."agent_memory_vectors"' in sql for sql in rebuild_sqls)

    # 1c. ivfflat 检索：仅下发 ivfflat.*（必须为 relaxed_order 而非 strict_order），
    #     且通过 MATERIALIZED CTE + `ORDER BY _dist + 0` 保证严格重排
    ivf_pool.calls.clear()
    ivf_store.search(SCOPE, VectorQuery(vector=[1.0, 0.0, 0.0, 0.0], top_k=5))
    ivf_set_sqls = [sql for kind, sql, _ in ivf_pool.calls if kind == "execute"]
    assert ivf_set_sqls == [
        "SET LOCAL ivfflat.probes = 12",
        "SET LOCAL ivfflat.iterative_scan = relaxed_order",
        "SET LOCAL ivfflat.max_probes = 48",
    ]
    ivf_fetch_sql = next(sql for kind, sql, _ in ivf_pool.calls if kind == "fetch")
    assert "WITH relaxed_results AS MATERIALIZED" in ivf_fetch_sql
    assert 'OPERATOR("extensions".<->)' in ivf_fetch_sql
    assert "ORDER BY _dist + 0" in ivf_fetch_sql

    # recall 同样复用 relaxed_order + MATERIALIZED CTE 重排并回带 metadata
    ivf_recall_pool = _FakePool(
        ext_schema="extensions",
        table_has_rows=True,
        fetch_rows=[("doc-1", {"k": "v"}, 0.9)],
    )
    ivf_recall_store, _ = _bound_store(
        dim=4,
        metric_type="COSINE",
        index_type="ivfflat",
        ivfflat_probes=8,
        extension_schema="extensions",
        pool=ivf_recall_pool,
    )
    recalled = ivf_recall_store.recall(
        SCOPE,
        VectorQuery(vector=[1.0, 0.0, 0.0, 0.0], top_k=5),
        output_fields=["metadata"],
    )
    assert len(recalled) == 1 and recalled[0].id == "doc-1" and recalled[0].metadata == {"k": "v"}
    assert [sql for kind, sql, _ in ivf_recall_pool.calls if kind == "execute"] == [
        "SET LOCAL ivfflat.probes = 8",
        "SET LOCAL ivfflat.iterative_scan = relaxed_order",
    ]
    recall_sql = next(sql for kind, sql, _ in ivf_recall_pool.calls if kind == "fetch")
    assert "WITH relaxed_results AS MATERIALIZED" in recall_sql
    assert "metadata" in recall_sql
    assert "ORDER BY _dist + 0" in recall_sql

    # 2. none: 不建向量索引，build_index() 返回 False，检索仅设置 enable_indexscan = off
    none_store, none_pool = _bound_store(dim=4, index_type="none")
    asyncio.run(private_method(none_store, "_ensure_schema")(none_pool))
    none_ddl_sqls = [sql for kind, sql, _ in none_pool.calls if kind == "execute"]
    assert not any("USING hnsw" in sql or "USING ivfflat" in sql for sql in none_ddl_sqls)

    none_pool.calls.clear()
    assert none_store.build_index() is False
    assert none_pool.calls == []
    none_store.search(SCOPE, VectorQuery(vector=[1.0, 0.0, 0.0, 0.0], top_k=5))
    none_set_sqls = [sql for kind, sql, _ in none_pool.calls if kind == "execute"]
    assert none_set_sqls == ["SET LOCAL enable_indexscan = off"]

    # 3. hnsw: 保留既有 hnsw.ef_search / iterative_scan / max_scan_tuples 行为
    hnsw_store, hnsw_pool = _bound_store(dim=4, index_type="hnsw")
    hnsw_store.search(SCOPE, VectorQuery(vector=[1.0, 0.0, 0.0, 0.0], top_k=5))
    hnsw_set_sqls = [sql for kind, sql, _ in hnsw_pool.calls if kind == "execute"]
    assert hnsw_set_sqls == [
        "SET LOCAL hnsw.ef_search = 40",
        "SET LOCAL hnsw.iterative_scan = strict_order",
        "SET LOCAL hnsw.max_scan_tuples = 20000",
    ]
