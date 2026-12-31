# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""pgvector-backed :class:`~storage.vector.VectorStore` implementation."""

from __future__ import annotations

import json
from typing import Any

from jiuwen_memory.common.errors import BackendError, ConflictError, NotFoundError, ValidationError
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.type_def import FilterExpr, Scope
from jiuwen_memory.storage.vector import VectorProducer

from .._pg import (
    PgStoreBase,
    _convert_placeholders,
    _quote_ident,
    compile_pg_filter,
    pg_scope_clause,
)
from .._support import read_ssl_config, wrap_backend
from ..base import StoreType
from ..capability import StoreCapability
from ..types import ScoredHit, ScoredID, VectorQuery, VectorRecord
from ..vector import VectorStore

logger = get_logger(__name__)

_METRICS = {
    "COSINE": {
        "operator": "<=>",
        "opclass": "vector_cosine_ops",
    },
    "L2": {
        "operator": "<->",
        "opclass": "vector_l2_ops",
    },
    "IP": {
        "operator": "<#>",
        "opclass": "vector_ip_ops",
    },
}
_INDEX_TYPES = {"hnsw", "ivfflat", "none"}


def _require_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValidationError(f"pgvector store requires positive '{name}'")
    return value


class PgVectorStore(PgStoreBase, VectorStore):
    """PostgreSQL + pgvector 的 CRUD、原生 upsert、过滤下推与 HNSW/IVFFlat 近邻搜索。"""

    def __init__(
        self,
        *,
        dsn: str,
        schema: str = "public",
        table: str = "agent_memory_vectors",
        dim: int = 0,
        metric_type: str = "COSINE",
        index_type: str = "hnsw",
        hnsw_m: int = 16,
        hnsw_ef_construction: int = 64,
        ef_search: int = 40,
        max_scan_tuples: int = 20000,
        ivfflat_lists: int = 100,
        ivfflat_probes: int = 10,
        ivfflat_max_probes: int | None = None,
        extension_schema: str | None = None,
        create_metadata_index: bool = True,
        pool_min_size: int = 1,
        pool_max_size: int = 8,
        connect_timeout: float = 10.0,
        application_name: str = "agent_memory",
        auto_create_schema: bool = True,
        create_extension: bool = True,
        ssl_verify: bool = False,
        ssl_ca_cert: str | None = None,
        config_source=None,
        config_namespace: str = "vector_store",
    ) -> None:
        dim = _require_positive_int(dim, "dim")
        metric = str(metric_type).upper()
        if metric not in _METRICS:
            raise ValidationError(
                f"unsupported pgvector metric_type {metric_type!r}; "
                f"expected one of {sorted(_METRICS)}"
            )
        index = str(index_type).lower()
        if index not in _INDEX_TYPES:
            raise ValidationError(
                f"unsupported pgvector index_type {index_type!r}; "
                f"expected one of {sorted(_INDEX_TYPES)}"
            )
        ivfflat_lists = _require_positive_int(ivfflat_lists, "ivfflat_lists")
        ivfflat_probes = _require_positive_int(ivfflat_probes, "ivfflat_probes")
        if ivfflat_max_probes is not None:
            ivfflat_max_probes = _require_positive_int(
                ivfflat_max_probes, "ivfflat_max_probes"
            )
        normalized_ext_schema: str | None = None
        if extension_schema is not None:
            if not isinstance(extension_schema, str) or not extension_schema.strip():
                raise ValidationError("pgvector extension_schema must be a non-empty string")
            normalized_ext_schema = extension_schema.strip()
        super().__init__(
            dsn=dsn,
            schema=schema,
            table=table,
            pool_min_size=pool_min_size,
            pool_max_size=pool_max_size,
            connect_timeout=connect_timeout,
            application_name=application_name,
            auto_create_schema=auto_create_schema,
            ssl_verify=ssl_verify,
            ssl_ca_cert=ssl_ca_cert,
            config_source=config_source,
            config_namespace=config_namespace,
            config_dsn_field="dsn",
        )
        self._dim = dim
        self._metric = metric
        self._index_type = index
        self._hnsw_m = hnsw_m
        self._hnsw_ef_construction = hnsw_ef_construction
        self._ef_search = ef_search
        self._max_scan_tuples = max_scan_tuples
        self._ivfflat_lists = ivfflat_lists
        self._ivfflat_probes = ivfflat_probes
        self._ivfflat_max_probes = ivfflat_max_probes
        self._extension_schema = normalized_ext_schema
        self._create_metadata_index = create_metadata_index
        self._create_extension = create_extension

    @property
    def _vector_type_ref(self) -> str:
        if self._extension_schema is None:
            return "vector"
        return f"{_quote_ident(self._extension_schema)}.vector"

    @property
    def _operator_ref(self) -> str:
        operator = _METRICS[self._metric]["operator"]
        if self._extension_schema is None:
            return operator
        return f"OPERATOR({_quote_ident(self._extension_schema)}.{operator})"

    @property
    def _opclass_ref(self) -> str:
        opclass = _METRICS[self._metric]["opclass"]
        if self._extension_schema is None:
            return opclass
        return f"{_quote_ident(self._extension_schema)}.{opclass}"

    def _score_from_distance_sql(self, dist_expr: str) -> str:
        if self._metric == "COSINE":
            return f"1.0 - ({dist_expr})"
        if self._metric == "L2":
            return f"1.0 / (1.0 + ({dist_expr}))"
        return f"-({dist_expr})"

    def _score_sql(self) -> str:
        return self._score_from_distance_sql(
            f"embedding {self._operator_ref} %s::{self._vector_type_ref}"
        )

    @property
    def _ann_index_name(self) -> str | None:
        if self._index_type == "hnsw":
            return f"{self._table}_embedding_hnsw_idx"
        if self._index_type == "ivfflat":
            return f"{self._table}_embedding_ivfflat_idx"
        return None

    def _ann_index_ddl(self) -> str | None:
        idx_name = self._ann_index_name
        if idx_name is None:
            return None
        if self._index_type == "hnsw":
            return (
                f"CREATE INDEX IF NOT EXISTS {_quote_ident(idx_name)} "
                f"ON {self._table_ref} USING hnsw (embedding {self._opclass_ref}) "
                f"WITH (m = {int(self._hnsw_m)}, "
                f"ef_construction = {int(self._hnsw_ef_construction)})"
            )
        return (
            f"CREATE INDEX IF NOT EXISTS {_quote_ident(idx_name)} "
            f"ON {self._table_ref} USING ivfflat (embedding {self._opclass_ref}) "
            f"WITH (lists = {int(self._ivfflat_lists)})"
        )

    @staticmethod
    def _first_duplicate(ids: list[str]) -> str | None:
        seen: set[str] = set()
        for id_ in ids:
            if id_ in seen:
                return id_
            seen.add(id_)
        return None

    def capabilities(self) -> frozenset[StoreCapability]:
        return frozenset(
            {
                StoreCapability.RESOURCE_DESCRIPTOR,
                StoreCapability.SHARD_PREFILTER,
                StoreCapability.UNIT_RECORD_LOOKUP,
            }
        )

    def record_ids_for_units(
        self, scope: Scope, unit_ids: list[str]
    ) -> dict[str, list[str]]:
        """按 ``metadata.unit_id`` 找出该记忆的全部记录 id（F09 D16）。

        依赖 ``metadata`` 上的 jsonb 索引（``create_metadata_index``）；没有索引时
        退化为顺序扫描。
        """
        if not unit_ids:
            return {}
        clause, params = pg_scope_clause(scope, exact=True)
        statement = f"""
            SELECT id, metadata->>'unit_id' AS unit_id
            FROM {self._table_ref}
            WHERE {clause} AND metadata->>'unit_id' = ANY(%s)
        """
        with wrap_backend(f"pgvector record lookup {len(unit_ids)} units"):
            rows = self._fetch_all(statement, (*params, list(unit_ids)))
        out: dict[str, list[str]] = {}
        for row in rows:
            out.setdefault(str(row[1]), []).append(str(row[0]))
        return out

    def store_type(self) -> StoreType:
        return StoreType.VECTOR

    def health(self) -> None:
        self._health()

    def build_index(self, *, rebuild: bool = False) -> bool:
        """按当前 ``index_type`` 创建或重建向量 ANN 索引（推荐 IVFFlat 先装载数据后再调用）。

        - ``index_type="none"``：无 ANN 索引，返回 ``False``；
        - ``index_type="ivfflat"``：要求表内已有数据，否则抛 :class:`ValidationError`，
          防止在空表上训练出空质心；``rebuild=True`` 时先删除同名索引再重建并执行
          ``ANALYZE``；
        - ``index_type="hnsw"``：幂等创建（``rebuild=True`` 时重建）HNSW 索引并
          ``ANALYZE``。
        """
        ddl = self._ann_index_ddl()
        idx_name = self._ann_index_name
        if ddl is None or idx_name is None:
            return False
        pool = self.pool
        idx_ref = f"{_quote_ident(self._schema)}.{_quote_ident(idx_name)}"

        async def go() -> bool:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    await self._lock_schema(conn)
                    if self._index_type == "ivfflat":
                        has_rows = await conn.fetchrow(
                            f"SELECT EXISTS (SELECT 1 FROM {self._table_ref} LIMIT 1)"
                        )
                        if not (has_rows and bool(has_rows[0])):
                            raise ValidationError(
                                f"cannot build ivfflat index on empty table "
                                f"{self._schema}.{self._table}; insert vectors before "
                                "calling build_index()"
                            )
                    if rebuild:
                        await conn.execute(f"DROP INDEX IF EXISTS {idx_ref}")
                    await conn.execute(ddl)
                await conn.execute(f"ANALYZE {self._table_ref}")
                return True

        with wrap_backend("pgvector build_index"):
            return self._run(go())

    def score_higher_is_better(self) -> bool:
        return True

    def similarity_metric(self) -> str | None:
        if self._metric == "COSINE":
            return "cosine"
        if self._metric == "IP":
            return "ip"
        return None

    def insert(self, scope: Scope, records: list[VectorRecord]) -> None:
        if not records:
            return
        duplicate = self._first_duplicate([record.id for record in records])
        if duplicate is not None:
            raise ConflictError(entity="vector", key=duplicate)
        for record in records:
            self._vector_text(record.vector)
        row = f"(%s, %s::{self._vector_type_ref}, %s, %s, %s, %s, %s, %s::jsonb)"
        values = ", ".join(row for _ in records)
        statement = f"""
            INSERT INTO {self._table_ref} (
                id, embedding, scope_org, scope_space, scope_user, scope_agent,
                scope_session, metadata
            )
            VALUES {values}
            ON CONFLICT (
                scope_org, scope_space, scope_user, scope_agent, scope_session, id
            ) DO NOTHING
            RETURNING id
        """
        params = [value for record in records for value in self._record_params(scope, record)]
        pool = self.pool

        async def go() -> None:
            # 批次原子性：部分插入（冲突行被 ON CONFLICT 跳过）须整体回滚——
            # 冲突在事务内抛出，事务上下文退出即 ROLLBACK（psycopg 时期由
            # pool.connection() 异常回滚隐式事务提供同一原子性，asyncpg 默认
            # autocommit 须显式补上）。
            async with pool.acquire() as conn:
                async with conn.transaction():
                    rows = await conn.fetch(_convert_placeholders(statement), *params)
                    inserted = {str(row[0]) for row in rows}
                    if len(inserted) != len(records):
                        conflict = next(
                            record.id for record in records if record.id not in inserted
                        )
                        raise ConflictError(entity="vector", key=conflict)

        with wrap_backend("pgvector insert"):
            self._run(go())

    def update(self, scope: Scope, records: list[VectorRecord]) -> None:
        if not records:
            return
        duplicate = self._first_duplicate([record.id for record in records])
        if duplicate is not None:
            raise ValidationError(f"duplicate vector id in update batch: {duplicate!r}")
        for record in records:
            self._vector_text(record.vector)
        row = f"(%s, %s::{self._vector_type_ref}, %s::jsonb)"
        values = ", ".join(row for _ in records)
        scope_clause, scope_params = pg_scope_clause(scope, exact=True)
        where = "target.id = incoming.id"
        if scope_clause:
            where += f" AND {scope_clause}"
        statement = f"""
            UPDATE {self._table_ref} AS target
            SET embedding = incoming.embedding, metadata = incoming.metadata
            FROM (VALUES {values}) AS incoming(id, embedding, metadata)
            WHERE {where}
            RETURNING target.id
        """
        params: list[Any] = []
        for record in records:
            params.extend([record.id, self._vector_text(record.vector), record.metadata])
        params.extend(scope_params)
        pool = self.pool

        async def go() -> None:
            # 与 insert 同理：部分更新（缺失 id 未命中）在事务内抛 NotFoundError，
            # 事务回滚保证批次要么全更新要么不动。
            async with pool.acquire() as conn:
                async with conn.transaction():
                    rows = await conn.fetch(_convert_placeholders(statement), *params)
                    updated = {str(row[0]) for row in rows}
                    if len(updated) != len(records):
                        missing = next(
                            record.id for record in records if record.id not in updated
                        )
                        raise NotFoundError(entity="vector", key=missing)

        with wrap_backend("pgvector update"):
            self._run(go())

    def upsert(self, scope: Scope, records: list[VectorRecord]) -> None:
        """在 ``scope`` 内按 id 原生原子覆盖写入（``ON CONFLICT DO UPDATE``），无需预读。"""
        if not records:
            return
        for record in records:
            self._vector_text(record.vector)
        # PostgreSQL 单条 ON CONFLICT DO UPDATE 不允许同一主键在 VALUES 中重复出现；
        # 保留同批同 id 的最后一条记录，与幂等覆盖语义对齐。
        deduped = list({record.id: record for record in records}.values())
        row = f"(%s, %s::{self._vector_type_ref}, %s, %s, %s, %s, %s, %s::jsonb)"
        values = ", ".join(row for _ in deduped)
        statement = f"""
            INSERT INTO {self._table_ref} (
                id, embedding, scope_org, scope_space, scope_user, scope_agent,
                scope_session, metadata
            )
            VALUES {values}
            ON CONFLICT (
                scope_org, scope_space, scope_user, scope_agent, scope_session, id
            ) DO UPDATE SET
                embedding = EXCLUDED.embedding,
                metadata = EXCLUDED.metadata
        """
        params = [value for record in deduped for value in self._record_params(scope, record)]
        with wrap_backend("pgvector upsert"):
            self._execute(statement, params)

    def delete(self, scope: Scope, ids: list[str]) -> None:
        if not ids:
            return
        scope_clause, scope_params = pg_scope_clause(scope, exact=True)
        where = "id = ANY(%s::text[])"
        if scope_clause:
            where += f" AND {scope_clause}"
        statement = f"DELETE FROM {self._table_ref} WHERE {where}"
        with wrap_backend("pgvector delete"):
            self._execute(statement, (ids, *scope_params))

    def get(self, scope: Scope, ids: list[str]) -> list[VectorRecord]:
        if not ids:
            return []
        scope_clause, scope_params = pg_scope_clause(scope, exact=True)
        where = "id = ANY(%s::text[])"
        if scope_clause:
            where += f" AND {scope_clause}"
        statement = (
            f"SELECT id, embedding::text, metadata FROM {self._table_ref} WHERE {where}"
        )
        with wrap_backend("pgvector get"):
            rows = self._fetch_all(statement, (ids, *scope_params))
        return [
            VectorRecord(id=str(row[0]), vector=json.loads(row[1]), metadata=row[2] or {})
            for row in rows
        ]

    def search(self, scope: Scope, query: VectorQuery) -> list[ScoredID]:
        query_vector = self._vector_text(query.vector)
        where, where_params = self._search_where(scope, query.filters)
        statement = self._knn_statement(where)
        rows = self._knn_fetch("pgvector search", statement, query, query_vector, where_params)
        return [ScoredID(id=str(row[0]), score=float(row[1])) for row in rows]

    def recall(
        self,
        scope: Scope,
        query: VectorQuery,
        output_fields: list[str] | None = None,
    ) -> list[ScoredHit]:
        # 把"召回 + 取 metadata"合并为同一条 KNN SELECT——仅在 SELECT 列追加
        # metadata，省掉调用方再发一次 get 的往返。output_fields 仅认 "metadata"
        # （归并所需的 unit_id 即在其中），其余值忽略并记日志，与 milvus 后端对齐。
        fetch_meta = bool(output_fields) and "metadata" in output_fields
        if output_fields:
            unknown = [f for f in output_fields if f != "metadata"]
            if unknown:
                logger.info(
                    "PgVectorStore.recall: output_fields only supports 'metadata', ignoring %s",
                    unknown,
                )
        query_vector = self._vector_text(query.vector)
        where, where_params = self._search_where(scope, query.filters)
        statement = self._knn_statement(where, extra_columns="metadata" if fetch_meta else "")
        rows = self._knn_fetch("pgvector recall", statement, query, query_vector, where_params)
        out: list[ScoredHit] = []
        for row in rows:
            if fetch_meta:
                out.append(
                    ScoredHit(id=str(row[0]), score=float(row[2]), metadata=row[1] or {})
                )
            else:
                out.append(ScoredHit(id=str(row[0]), score=float(row[1])))
        return out

    def _knn_fetch(
        self,
        action: str,
        statement: str,
        query: VectorQuery,
        query_vector: str,
        where_params: list[Any],
    ) -> list[Any]:
        """KNN 检索共用路径：显式事务内 SET LOCAL + 单条 SELECT。

        ``SET LOCAL`` 依赖显式事务（spike 铁律 3），事务随连接归还即回退，
        不影响连接池其他使用者。
        """
        pool = self.pool

        async def go() -> list[Any]:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    await self._apply_knn_settings(conn, query)
                    return await conn.fetch(
                        _convert_placeholders(statement),
                        query_vector,
                        *where_params,
                        query_vector,
                        query.top_k,
                    )

        with wrap_backend(action):
            return self._run(go())

    async def _ensure_schema(self, pool: Any) -> None:
        async with pool.acquire() as conn:
            if not self._auto_create_schema:
                await self._require_vector_extension(
                    conn, expected_schema=self._extension_schema
                )
                await self._require_table(conn)
                await self._require_dimension(conn)
                return

            # advisory xact lock 依赖显式事务（spike 铁律 3），DDL 整体包一个事务。
            async with conn.transaction():
                await self._lock_schema(conn)
                if self._create_extension:
                    try:
                        if self._extension_schema is not None:
                            ext_schema_ref = _quote_ident(self._extension_schema)
                            await conn.execute(
                                f"CREATE SCHEMA IF NOT EXISTS {ext_schema_ref}"
                            )
                            await conn.execute(
                                f"CREATE EXTENSION IF NOT EXISTS vector SCHEMA {ext_schema_ref}"
                            )
                        else:
                            await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
                    except Exception as exc:
                        raise BackendError(
                            "创建 pgvector 扩展失败；请由 DBA/云平台预建 vector 扩展"
                        ) from exc
                await self._require_vector_extension(
                    conn, expected_schema=self._extension_schema
                )
                await self._create_schema(conn)
                await conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self._table_ref} (
                        id text NOT NULL,
                        embedding {self._vector_type_ref}({int(self._dim)}) NOT NULL,
                        scope_org text NOT NULL DEFAULT '',
                        scope_space text NOT NULL DEFAULT '',
                        scope_user text NOT NULL DEFAULT '',
                        scope_agent text NOT NULL DEFAULT '',
                        scope_session text NOT NULL DEFAULT '',
                        metadata jsonb NOT NULL DEFAULT '{{}}'::jsonb,
                        PRIMARY KEY (
                            scope_org, scope_space, scope_user, scope_agent,
                            scope_session, id
                        )
                    )
                    """
                )
                await conn.execute(
                    f"CREATE INDEX IF NOT EXISTS {_quote_ident(self._table + '_scope_idx')} "
                    f"ON {self._table_ref} "
                    "(scope_org, scope_space, scope_user, scope_agent, scope_session)"
                )
                if self._create_metadata_index:
                    await conn.execute(
                        f"CREATE INDEX IF NOT EXISTS "
                        f"{_quote_ident(self._table + '_metadata_idx')} "
                        f"ON {self._table_ref} USING gin (metadata jsonb_path_ops)"
                    )
                if self._index_type == "hnsw":
                    hnsw_ddl = self._ann_index_ddl()
                    if hnsw_ddl is not None:
                        await conn.execute(hnsw_ddl)
                elif self._index_type == "ivfflat":
                    # IVFFlat 依赖 k-means 训练聚类质心：仅在表已有数据时自动建索引；
                    # 新建空表跳过自动建索引，避免产生空质心导致检索漏召回。
                    has_rows = await conn.fetchrow(
                        f"SELECT EXISTS (SELECT 1 FROM {self._table_ref} LIMIT 1)"
                    )
                    if has_rows and bool(has_rows[0]):
                        ivf_ddl = self._ann_index_ddl()
                        if ivf_ddl is not None:
                            await conn.execute(ivf_ddl)
                    else:
                        logger.warning(
                            "PgVectorStore: table %s.%s is empty; skipping automatic "
                            "IVFFlat index creation to avoid untrained centroids. "
                            "Load vectors first and call build_index() afterward.",
                            self._schema,
                            self._table,
                        )
                await self._require_dimension(conn)

    async def _require_dimension(self, conn: Any) -> None:
        row = await conn.fetchrow(
            """
            SELECT a.atttypmod
            FROM pg_attribute a
            JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = $1
              AND c.relname = $2
              AND a.attname = 'embedding'
              AND NOT a.attisdropped
            """,
            self._schema,
            self._table,
        )
        if row is None:
            raise ValidationError(
                f"PostgreSQL 向量表缺少 embedding 列：{self._schema}.{self._table}"
            )
        actual = int(row[0])
        if actual != self._dim:
            raise ValidationError(
                f"pgvector 维度不匹配：表为 {actual}，配置 dim={self._dim}"
            )

    def _vector_text(self, vector: list[float]) -> str:
        if len(vector) != self._dim:
            raise ValidationError(
                f"vector dimension mismatch: expected {self._dim}, got {len(vector)}"
            )
        return json.dumps(vector, separators=(",", ":"))

    def _record_params(self, scope: Scope, record: VectorRecord) -> list[Any]:
        # metadata 走 jsonb type codec 直传 dict（spike 铁律 1），无需转型。
        return [
            record.id,
            self._vector_text(record.vector),
            scope.org,
            scope.space,
            scope.user,
            scope.agent,
            scope.session,
            record.metadata,
        ]

    def _search_where(
        self, scope: Scope, filters: FilterExpr | None
    ) -> tuple[str, list[Any]]:
        parts: list[str] = []
        params: list[Any] = []
        scope_clause, scope_params = pg_scope_clause(scope, exact=False)
        if scope_clause:
            parts.append(scope_clause)
            params.extend(scope_params)
        filter_clause, filter_params = compile_pg_filter(filters)
        if filter_clause:
            parts.append(filter_clause)
            params.extend(filter_params)
        return (" AND ".join(parts) if parts else "TRUE"), params

    def _knn_statement(self, where: str, *, extra_columns: str = "") -> str:
        """构造 ANN 检索语句；``extra_columns`` 追加在 SELECT 列（如 ``metadata``）。

        ``search`` 与 ``recall`` 共用同款索引检索调优（HNSW / IVFFlat / none 精确模式）
        与 scope+filters 下推，``recall`` 仅在 SELECT 列上追加 ``metadata``，把
        "召回 + 取 payload"合并为一次查询，省掉调用方再发一次 ``get`` 的往返。``where``
        是已参数化的 SQL 片段字符串（``TRUE`` 或 scope/filter 子句拼接）。
        """
        operator = self._operator_ref
        vec_type = self._vector_type_ref
        extra = f"{extra_columns}, " if extra_columns else ""
        if self._index_type == "ivfflat":
            # pgvector 0.8+ 的 ivfflat.iterative_scan 仅支持 relaxed_order；
            # 按 pgvector 官方做法在 MATERIALIZED CTE 外用 `_dist + 0` 显式重排，
            # 既保证结果严格按距离有序，也防止 PostgreSQL 17+ 规划器消去外层 Sort。
            score_from_dist = self._score_from_distance_sql("_dist")
            return f"""
                WITH relaxed_results AS MATERIALIZED (
                    SELECT id, {extra}(embedding {operator} %s::{vec_type}) AS _dist
                    FROM {self._table_ref}
                    WHERE {where}
                    ORDER BY embedding {operator} %s::{vec_type}
                    LIMIT %s
                )
                SELECT id, {extra}{score_from_dist} AS score
                FROM relaxed_results
                ORDER BY _dist + 0
            """
        score = self._score_sql()
        columns = f"id, {extra}{score} AS score"
        return f"""
            SELECT {columns}
            FROM {self._table_ref}
            WHERE {where}
            ORDER BY embedding {operator} %s::{vec_type}
            LIMIT %s
        """

    async def _apply_knn_settings(self, conn: Any, query: VectorQuery) -> None:
        """在一次事务内按索引类型设置检索参数（随事务结束即失效）。"""
        if self._index_type == "hnsw":
            actual_ef = min(1000, max(self._ef_search, query.top_k * 4))
            await conn.execute(f"SET LOCAL hnsw.ef_search = {int(actual_ef)}")
            await conn.execute("SET LOCAL hnsw.iterative_scan = strict_order")
            await conn.execute(f"SET LOCAL hnsw.max_scan_tuples = {int(self._max_scan_tuples)}")
            return
        if self._index_type == "ivfflat":
            await conn.execute(f"SET LOCAL ivfflat.probes = {int(self._ivfflat_probes)}")
            # pgvector 0.8+ 中 ivfflat.iterative_scan 仅接受 off 与 relaxed_order。
            await conn.execute("SET LOCAL ivfflat.iterative_scan = relaxed_order")
            if self._ivfflat_max_probes is not None:
                await conn.execute(
                    f"SET LOCAL ivfflat.max_probes = {int(self._ivfflat_max_probes)}"
                )
            return
        if self._index_type == "none":
            await conn.execute("SET LOCAL enable_indexscan = off")


@VectorProducer.register(
    "pgvector", config_inspectors={"at_rest_locations": lambda config: {"dsn": config.get("dsn")}}
)
def _build(config):
    # sslmode 是参数形态的真开关，无须校验 dsn scheme（见 _pg.PgStoreBase.pool）。
    from jiuwen_memory.config.config_source import ConfigSourceProducer

    ssl = read_ssl_config(config, backend="pgvector")
    return PgVectorStore(
        dsn=Factory.require_param(config, "dsn", backend="pgvector"),
        ssl_verify=ssl.verify,
        ssl_ca_cert=ssl.ca_cert,
        schema=Factory.cfg_get(config, "schema", "public"),
        table=Factory.cfg_get(config, "table", "agent_memory_vectors"),
        dim=Factory.cfg_get(config, "dim", Factory.cfg_get(config, "embedder_dim", 0)),
        metric_type=Factory.cfg_get(config, "metric_type", "COSINE"),
        index_type=Factory.cfg_get(config, "index_type", "hnsw"),
        hnsw_m=Factory.cfg_get(config, "hnsw_m", 16),
        hnsw_ef_construction=Factory.cfg_get(config, "hnsw_ef_construction", 64),
        ef_search=Factory.cfg_get(config, "ef_search", 40),
        max_scan_tuples=Factory.cfg_get(config, "max_scan_tuples", 20000),
        ivfflat_lists=Factory.cfg_get(config, "ivfflat_lists", 100),
        ivfflat_probes=Factory.cfg_get(config, "ivfflat_probes", 10),
        ivfflat_max_probes=Factory.cfg_get(config, "ivfflat_max_probes", None),
        extension_schema=Factory.cfg_get(config, "extension_schema", None),
        create_metadata_index=Factory.cfg_get(config, "create_metadata_index", True),
        pool_min_size=Factory.cfg_get(config, "pool_min_size", 1),
        pool_max_size=Factory.cfg_get(config, "pool_max_size", 8),
        connect_timeout=Factory.cfg_get(config, "connect_timeout", 10.0),
        application_name=Factory.cfg_get(config, "application_name", "agent_memory"),
        auto_create_schema=Factory.cfg_get(config, "auto_create_schema", True),
        create_extension=Factory.cfg_get(config, "create_extension", True),
        config_source=ConfigSourceProducer.get_cached("default"),
    )
