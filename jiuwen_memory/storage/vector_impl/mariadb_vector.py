# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exact cosine and Euclidean search over native MariaDB VECTOR columns.

Search applies the requested scope and metadata predicates before limiting results.
The database computes distances over candidate rows without a vector index. The
cost depends on the effective scope, embedding dimension and chosen query plan.
"""

from __future__ import annotations

import json
import math
import re
import struct
from typing import Any

from jiuwen_memory.common.errors import ConflictError, NotFoundError, ValidationError
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.storage._mysql import (
    _SCOPE_COLUMNS,
    DUPLICATE_KEY_ERROR,
    ID_MAX_CHARS,
    SCOPE_COLUMN_DEFS,
    MySQLStoreBase,
    _error_code,
    positive_int,
    scope_clause,
    validate_namespace_lengths,
)
from jiuwen_memory.storage._support import read_ssl_config
from jiuwen_memory.storage.base import StoreType
from jiuwen_memory.storage.capability import StoreCapability
from jiuwen_memory.storage.types import ScoredHit, ScoredID, VectorQuery, VectorRecord
from jiuwen_memory.storage.vector import VectorProducer, VectorStore
from jiuwen_memory.storage.vector_impl._mariadb_filter import json_path, json_text, search_where

logger = get_logger(__name__)

# The full utf8mb4 Scope/id primary key shares MariaDB's 65,535-byte row limit.
_MAX_VECTOR_DIM = 15_612
_FLOAT32_MAX = 3.4028234663852886e38
_VECTOR_DIM_RE = re.compile(r"vector\((\d+)\)", re.IGNORECASE)
_JSON_CHECK_DDL = re.compile(
    r'^[ \t]+(?:["`]?metadata["`]? longtext\b|CONSTRAINT\b)[^\r\n]*'
    r' CHECK \(json_valid\((?:`metadata`|"metadata"|metadata)\)\),?$',
    re.IGNORECASE | re.MULTILINE,
)
# Bound squared norms away from float32 underflow/overflow in the server's
# cosine implementation. Ordinary unit-normalized embeddings are inside this range.
_MIN_COSINE_NORM = 2.0**-63
_MAX_VECTOR_NORM = 2.0**63
_MIN_VECTOR_VERSION = (11, 7, 0)
_METRICS = {
    "COSINE": ("VEC_DISTANCE_COSINE", lambda distance: 1.0 - distance),
    "L2": ("VEC_DISTANCE_EUCLIDEAN", lambda distance: 1.0 / (1.0 + distance)),
}


class MariaDBVectorStore(MySQLStoreBase, VectorStore):
    """MariaDB ``VECTOR`` 列上的精确扫描向量存储（scope 收窄 + LIMIT 截断）。"""

    def __init__(
        self,
        *,
        dsn: str,
        dim: int,
        table: str = "agent_memory_vectors",
        metric_type: str = "COSINE",
        pool_min_size: int = 1,
        pool_max_size: int = 8,
        pool_timeout: float = 30,
        connect_timeout: float = 10,
        pool_ping_idle_seconds: float = 30.0,
        auto_create_schema: bool = True,
        ssl_verify: bool = False,
        ssl_ca_cert: str | None = None,
        config_source=None,
        config_namespace: str = "vector_store",
    ) -> None:
        self._dim = positive_int(dim, "dim", maximum=_MAX_VECTOR_DIM)
        self._zero_vector = bytes(self._dim * 4)
        self._metric = str(metric_type).upper()
        if self._metric not in _METRICS:
            raise ValidationError(
                "MariaDB metric_type must be COSINE or L2 "
                "(no inner-product distance function exists on MariaDB)"
            )
        super().__init__(
            dsn=dsn,
            table=table,
            pool_min_size=pool_min_size,
            pool_max_size=pool_max_size,
            pool_timeout=pool_timeout,
            connect_timeout=connect_timeout,
            pool_ping_idle_seconds=pool_ping_idle_seconds,
            auto_create_schema=auto_create_schema,
            ssl_verify=ssl_verify,
            ssl_ca_cert=ssl_ca_cert,
            config_source=config_source,
            config_namespace=config_namespace,
        )

    # -- 服务器门禁 ---------------------------------------------------------------- #

    def _validate_server(self, cursor) -> str:
        raw = super()._validate_server(cursor)
        match = re.match(r"(?:5\.5\.5-)?(\d+)\.(\d+)\.(\d+)", raw)
        if match is None:
            raise ValidationError(f"无法解析 MariaDB 服务器版本：{raw!r}")
        version = tuple(map(int, match.groups()))
        if version < _MIN_VECTOR_VERSION:
            raise ValidationError(
                f"MariaDB 向量后端要求服务器版本 >= 11.7（VECTOR 函数 GA 版），"
                f"实际 {version[0]}.{version[1]}.{version[2]}"
            )
        self._check_l2_distance(cursor)
        return raw

    def _check_l2_distance(self, cursor) -> None:
        if self._metric != "L2":
            return
        # Probe native Euclidean distance at float32 boundaries so defective builds
        # are rejected before DDL while backported fixes still pass.
        large = struct.pack("<f", _MAX_VECTOR_NORM)
        negative = struct.pack("<f", -_MAX_VECTOR_NORM)
        tiny = struct.pack("<f", 1e-30)
        cursor.execute(
            "SELECT VEC_DISTANCE_EUCLIDEAN(%s, %s), VEC_DISTANCE_EUCLIDEAN(%s, %s)",
            (large, negative, tiny, bytes(4)),
        )
        distances = cursor.fetchone()
        expected_tiny = struct.unpack("<f", tiny)[0]
        valid = (
            isinstance(distances, (tuple, list))
            and len(distances) == 2
            and all(
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)
                for value in distances
            )
            and math.isclose(distances[0], 2 * _MAX_VECTOR_NORM, rel_tol=1e-6, abs_tol=0.0)
            and math.isclose(distances[1], expected_tiny, rel_tol=1e-6, abs_tol=0.0)
        )
        if not valid:
            raise ValidationError(
                "MariaDB 的原生 L2 距离不满足 float32 向量的数值范围；"
                "请使用通过边界检测的服务端（已验证 11.8.10），或配置 COSINE"
            )

    # -- schema ------------------------------------------------------------------- #

    def _create_schema_objects(self, cursor) -> None:
        scope_defs = ", ".join(SCOPE_COLUMN_DEFS)
        cursor.execute(
            f"CREATE TABLE IF NOT EXISTS {self._table_ref} ("
            f"id VARCHAR({ID_MAX_CHARS}) NOT NULL, "
            f"embedding VECTOR({self._dim}) NOT NULL, "
            "metadata JSON NOT NULL, "
            f"{scope_defs}, "
            "PRIMARY KEY (scope_org, scope_space, scope_user, scope_agent, scope_session, id)"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin"
        )

    EXPECTED_SHAPE_COLUMNS = ("id", "embedding", "metadata", *_SCOPE_COLUMNS)
    EXPECTED_PRIMARY_KEY = (*_SCOPE_COLUMNS, "id")

    def _validate_existing_shape(self, cursor) -> None:
        super()._validate_existing_shape(cursor)
        self._validate_unique_indexes(cursor)
        self._validate_embedding_dim(cursor)
        table, names = self._metadata_table("c")
        # MariaDB exposes the JSON alias as LONGTEXT plus a canonical CHECK clause.
        cursor.execute(
            "SELECT c.DATA_TYPE, c.IS_NULLABLE, c.CHARACTER_SET_NAME, EXISTS ("
            "SELECT 1 FROM information_schema.CHECK_CONSTRAINTS AS k "
            "WHERE BINARY k.CONSTRAINT_SCHEMA = BINARY c.TABLE_SCHEMA "
            "AND BINARY k.TABLE_NAME = BINARY c.TABLE_NAME "
            "AND k.CHECK_CLAUSE = 'json_valid(`metadata`)') "
            "FROM information_schema.COLUMNS AS c "
            f"WHERE {table} AND c.COLUMN_NAME = 'metadata'",
            names,
        )
        metadata = cursor.fetchone()
        if metadata == ("longtext", "NO", "utf8mb4", 1):
            return
        if metadata == ("longtext", "NO", "utf8mb4", 0):
            # Table-only grants can hide CHECK_CONSTRAINTS while SHOW CREATE remains visible.
            cursor.execute(f"SHOW CREATE TABLE {self._table_ref}")
            ddl = cursor.fetchone()
            if ddl and _JSON_CHECK_DDL.search(ddl[1]):
                return
        raise ValidationError(
            "MariaDB vector metadata requires JSON NOT NULL or "
            "utf8mb4 LONGTEXT NOT NULL with CHECK (JSON_VALID(metadata))"
        )

    def _validate_embedding_dim(self, cursor) -> None:
        table, names = self._metadata_table()
        cursor.execute(
            "SELECT COLUMN_TYPE, IS_NULLABLE FROM information_schema.COLUMNS "
            f"WHERE {table} AND COLUMN_NAME = 'embedding'",
            names,
        )
        row = cursor.fetchone()
        match = _VECTOR_DIM_RE.fullmatch(str(row[0])) if row else None
        if not match or int(match.group(1)) != self._dim or row[1] != "NO":
            raise ValidationError(
                f"MariaDB 表 {self._database}.{self._table} 的 embedding 列要求 "
                f"VECTOR({self._dim}) NOT NULL，实际 {row!r}"
            )

    # -- 写入路径 ------------------------------------------------------------------- #

    def _vector_bytes(self, vector: list[float]) -> bytes:
        """校验维度/有限性/float32 范围（COSINE 拒绝零向量）后打包为 little-endian float32。"""
        if len(vector) != self._dim:
            raise ValidationError(f"向量维度不一致：期望 {self._dim}，实际 {len(vector)}")
        try:
            values = [float(value) for value in vector]
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValidationError("vector values must be finite float32 numbers") from exc
        if any(not math.isfinite(value) or abs(value) > _FLOAT32_MAX for value in values):
            raise ValidationError("vector values must be finite float32 numbers")
        encoded = struct.pack(f"<{self._dim}f", *values)
        norm = math.hypot(*struct.unpack(f"<{self._dim}f", encoded))
        if norm > _MAX_VECTOR_NORM:
            raise ValidationError("vector norm exceeds the supported MariaDB VECTOR range")
        if self._metric == "COSINE" and norm < _MIN_COSINE_NORM:
            raise ValidationError("cosine vector norm is zero or too small for float32 distance")
        return encoded

    def _unpack_vector(self, raw: Any) -> list[float]:
        """``VECTOR`` 列原始字节 → float 列表（与 :meth:`_vector_bytes` 互逆）。"""
        data = bytes(raw)
        if len(data) != self._dim * 4:
            raise ValidationError(f"存储的向量字节长度异常：{len(data)} != dim({self._dim}) × 4")
        return list(struct.unpack(f"<{self._dim}f", data))

    def insert(self, scope: Scope, records: list[VectorRecord]) -> None:
        self._write_vectors(scope, records, update=False)

    def insert_for_relocation(self, scope: Scope, records: list[VectorRecord]) -> None:
        """Allow a retry when the destination already stores the same serialized records."""
        try:
            self.insert(scope, records)
        except ConflictError as conflict:
            rows = self.get(scope, [record.id for record in records])
            if len(rows) != len(records):
                raise conflict
            stored = {row.id: row for row in rows}
            for record in records:
                row = stored[record.id]
                vector = self._unpack_vector(self._vector_bytes(record.vector))
                metadata = json.loads(json_text(record.metadata))
                if row.vector != vector or json.dumps(row.metadata, sort_keys=True) != json.dumps(
                    metadata, sort_keys=True,
                ):
                    raise conflict

    def update(self, scope: Scope, records: list[VectorRecord]) -> None:
        self._write_vectors(scope, records, update=True)

    def _write_vectors(self, scope: Scope, records: list[VectorRecord], *, update: bool) -> None:
        if not records:
            return
        ids = [record.id for record in records]
        if len(ids) != len(set(ids)):
            if update:
                raise ValidationError("duplicate vector ids in update batch")
            raise ConflictError(entity="vector", message="duplicate vector ids in insert batch")
        validate_namespace_lengths(scope, ids)
        rows = [
            (self._vector_bytes(record.vector), json_text(record.metadata)) for record in records
        ]
        scope_sql, scope_params = scope_clause(scope, exact=True)

        def go() -> None:
            with self.transaction() as cursor:
                if update:
                    statement = (
                        f"UPDATE {self._bound_table_ref} SET embedding = %s, metadata = %s "
                        f"WHERE {scope_sql} AND id = %s"
                    )
                    for id_, (embedding, metadata) in sorted(zip(ids, rows)):
                        cursor.execute(statement, (embedding, metadata, *scope_params, id_))
                        if cursor.rowcount == 0:
                            raise NotFoundError(entity="vector", key=id_)
                else:
                    statement = (
                        f"INSERT INTO {self._bound_table_ref} "
                        "(scope_org, scope_space, scope_user, scope_agent, scope_session, "
                        "id, embedding, metadata) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
                    )
                    try:
                        # PyMySQL bounds multi-row statements by encoded size. All pages
                        # share this transaction, including rollbacks on later conflicts.
                        cursor.executemany(
                            statement,
                            [
                                (*scope_params, id_, embedding, metadata)
                                for id_, (embedding, metadata) in sorted(zip(ids, rows))
                            ],
                        )
                    except Exception as exc:
                        if _error_code(exc) == DUPLICATE_KEY_ERROR:
                            raise ConflictError(
                                entity="vector", message="vector id already exists"
                            ) from exc
                        raise

        self.run_in_transaction(go, action="mariadb vector write batch")

    # -- 点查 / 删除 ---------------------------------------------------------------- #

    def get(self, scope: Scope, ids: list[str]) -> list[VectorRecord]:
        if not ids:
            return []
        scope_sql, scope_params = scope_clause(scope, exact=True)
        placeholders = ", ".join("%s" for _ in ids)
        # 读原始字节而非 VEC_ToText：文本格式化只有 ~6 位有效数字，会让
        # VectorRecord 与写入前不相等（搬迁的幂等复制比较依赖精确往返），
        # 且省掉每行一次 json.loads。
        statement = (
            f"SELECT id, embedding, metadata FROM {self._bound_table_ref} "
            f"WHERE {scope_sql} AND id IN ({placeholders})"
        )

        def go() -> list[VectorRecord]:
            with self.transaction() as cursor:
                cursor.execute(statement, (*scope_params, *ids))
                rows = cursor.fetchall()
            return [
                VectorRecord(
                    id=str(row[0]),
                    vector=self._unpack_vector(row[1]),
                    metadata=json.loads(str(row[2])),
                )
                for row in rows
            ]

        return self.run_in_transaction(go, action="mariadb vector get", read_only=True)

    def delete(self, scope: Scope, ids: list[str]) -> None:
        if not ids:
            return
        scope_sql, scope_params = scope_clause(scope, exact=True)
        placeholders = ", ".join("%s" for _ in ids)
        statement = (
            f"DELETE FROM {self._bound_table_ref} WHERE {scope_sql} AND id IN ({placeholders})"
        )

        def go() -> None:
            with self.transaction() as cursor:
                cursor.execute(statement, (*scope_params, *ids))

        self.run_in_transaction(go, action="mariadb vector delete")

    def record_ids_for_units(self, scope: Scope, unit_ids: list[str]) -> dict[str, list[str]]:
        """``UNIT_RECORD_LOOKUP`` 能力实现：按 metadata.unit_id 反查记录 id。

        metadata 为无索引 JSON 列，代价 ∝ scope 行数（能力契约允许；量级预期见 F14）。
        """
        if not unit_ids:
            return {}
        scope_sql, scope_params = scope_clause(scope, exact=True)
        unit_path = json_path("unit_id")
        unit_ref = "JSON_UNQUOTE(JSON_EXTRACT(metadata, %s))"
        placeholders = ", ".join("%s" for _ in unit_ids)
        statement = (
            f"SELECT id, {unit_ref} FROM {self._bound_table_ref} "
            f"WHERE {scope_sql} AND JSON_TYPE(JSON_EXTRACT(metadata, %s)) = 'STRING' "
            f"AND BINARY {unit_ref} IN ({placeholders})"
        )

        def go() -> dict[str, list[str]]:
            with self.transaction() as cursor:
                cursor.execute(
                    statement, (unit_path, *scope_params, unit_path, unit_path, *unit_ids)
                )
                rows = cursor.fetchall()
            result: dict[str, list[str]] = {}
            for id_, unit_id in rows:
                result.setdefault(str(unit_id), []).append(str(id_))
            return result

        return self.run_in_transaction(go, action="mariadb vector unit lookup", read_only=True)

    # -- 检索路径（精确扫描） ----------------------------------------------------------- #

    def _search(self, scope: Scope, query: VectorQuery, *, metadata: bool) -> list[ScoredHit]:
        top_k = positive_int(query.top_k, "top_k")
        vector = self._vector_bytes(query.vector)
        where, where_params = search_where(scope, query.filters)
        distance_fn, to_score = _METRICS[self._metric]
        if self._metric == "COSINE":
            # Existing tables may contain zero/extreme vectors from an L2 writer.
            # MariaDB can score these as perfect matches even for orthogonal queries.
            where += " AND VEC_DISTANCE_EUCLIDEAN(embedding, %s) BETWEEN %s AND %s"
            where_params.extend([self._zero_vector, _MIN_COSINE_NORM, _MAX_VECTOR_NORM])
        columns = f"id, {distance_fn}(embedding, %s) AS distance"
        if metadata:
            columns += ", metadata"
        # 父范围查询下同一个 id 可在多个子 Scope 各有一行且距离相同；排序键带上五维 Scope，
        # 让 LIMIT 截断由语句决定，而不依赖存储引擎的扫描顺序。
        statement = (
            f"SELECT {columns} FROM {self._bound_table_ref} WHERE {where} "
            f"HAVING distance IS NOT NULL ORDER BY distance ASC, id ASC, "
            f"{', '.join(_SCOPE_COLUMNS)} LIMIT %s"
        )

        def go() -> list[ScoredHit]:
            with self.transaction() as cursor:
                cursor.execute(statement, (vector, *where_params, top_k))
                rows = cursor.fetchall()
            return [
                ScoredHit(
                    id=str(id_),
                    score=to_score(float(distance)),
                    metadata=json.loads(str(extra[0])) if metadata else {},
                )
                for id_, distance, *extra in rows
            ]

        return self.run_in_transaction(go, action="mariadb vector search", read_only=True)

    def search(self, scope: Scope, query: VectorQuery) -> list[ScoredID]:
        hits = self._search(scope, query, metadata=query.return_metadata)
        return [
            ScoredID(
                id=hit.id,
                score=hit.score,
                metadata=hit.metadata if query.return_metadata else None,
            )
            for hit in hits
        ]

    def recall(
        self,
        scope: Scope,
        query: VectorQuery,
        output_fields: list[str] | None = None,
    ) -> list[ScoredHit]:
        if any(field != "metadata" for field in output_fields or []):
            logger.info("MariaDBVectorStore.recall supports only the metadata output field")
        return self._search(scope, query, metadata="metadata" in (output_fields or []))

    # -- 自描述 ---------------------------------------------------------------- #

    def store_type(self) -> StoreType:
        return StoreType.VECTOR

    def capabilities(self) -> frozenset[StoreCapability]:
        return frozenset(
            {
                StoreCapability.RESOURCE_DESCRIPTOR,
                StoreCapability.SHARD_PREFILTER,
                StoreCapability.UNIT_RECORD_LOOKUP,
            }
        )

    def similarity_metric(self) -> str | None:
        return "cosine" if self._metric == "COSINE" else None

    def score_higher_is_better(self) -> bool:
        return True


@VectorProducer.register(
    "mariadb",
    config_inspectors={"at_rest_locations": lambda config: {"dsn": config.get("dsn")}},
)
def _build(config):
    from jiuwen_memory.config.config_source import ConfigSourceProducer

    ssl = read_ssl_config(config, backend="mariadb vector")
    return MariaDBVectorStore(
        dsn=Factory.require_param(config, "dsn", backend="mariadb vector"),
        dim=Factory.cfg_get(config, "dim", Factory.cfg_get(config, "embedder_dim", 0)),
        ssl_verify=ssl.verify,
        ssl_ca_cert=ssl.ca_cert,
        table=Factory.cfg_get(config, "table", "agent_memory_vectors"),
        metric_type=Factory.cfg_get(config, "metric_type", "COSINE"),
        pool_min_size=Factory.cfg_get(config, "pool_min_size", 1),
        pool_max_size=Factory.cfg_get(config, "pool_max_size", 8),
        pool_timeout=Factory.cfg_get(config, "pool_timeout", 30),
        connect_timeout=Factory.cfg_get(config, "connect_timeout", 10),
        pool_ping_idle_seconds=Factory.cfg_get(config, "pool_ping_idle_seconds", 30.0),
        auto_create_schema=Factory.cfg_get(config, "auto_create_schema", True),
        config_source=ConfigSourceProducer.get_cached("default"),
    )
