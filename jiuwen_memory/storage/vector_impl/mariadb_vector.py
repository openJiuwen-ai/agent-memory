# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MariaDB DataVec ``VECTOR`` type VectorStore; exact-scan only by design.

定位（F11，经最强反对者重审收敛）：MariaDB 向量后端服务**中小规模、scope 收窄**
的记忆检索——每次召回都带五维 scope 等值（复合主键最左前缀强制 planner 先收窄
行集），``ORDER BY VEC_DISTANCE_* ... LIMIT`` 只对 scope 内行计算距离，代价
∝ **单 scope 行数**（经验包络：≤ ~5 万行/单 scope，延迟十毫秒量级），不是表总
行数。因此**只做精确扫描**、不建 HNSW ``VECTOR INDEX``：召回 100%、代价可预期、
基线统一 11.7（VECTOR 函数 GA 版），不赌 planner 对过滤查询的索引选择。

方言要点：
- 向量经 **float32 原始字节绑定**（little-endian packed，官方口径比
  ``VEC_FromText`` 快约 5 倍）；读取同样按原始字节解包（``VEC_ToText`` 的文本
  格式化只有 ~6 位有效数字，会让向量与写入前不相等，破坏搬迁的幂等复制比较）；
- 度量仅 COSINE / L2（MariaDB 无内积距离，IP 装配期拒绝）；分数映射
  ``1 - distance`` / ``1/(1 + distance)``，与 openGauss 后端同口径（高分更相关）；
- 服务器门禁：``VERSION()`` 必须是 MariaDB 且 ≥ 11.7（MySQL 服务器的向量语法
  完全不同，非 MariaDB 硬拒绝）；预存表经 ``SHOW CREATE TABLE`` 解析
  ``VECTOR(n)`` 校验维度，解析失败报错不放行；
- metadata 过滤经共享基座的 ``compile_mariadb_filter``（JSON_EXTRACT 系列）
  在 LIMIT 前下推（S06 铁律 10）；JSON 列无索引，过滤代价 ∝ scope 行数。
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
from jiuwen_memory.storage._mariadb import (
    _SCOPE_COLUMNS,
    DUPLICATE_KEY_ERROR,
    ID_COLUMN_DEF,
    SCOPE_COLUMN_DEFS,
    MariaDBStoreBase,
    _error_code,
    _search_where,
    json_path,
    json_text,
    positive_int,
    scope_clause,
    validate_namespace_lengths,
)
from jiuwen_memory.storage._support import read_ssl_config
from jiuwen_memory.storage.base import StoreType
from jiuwen_memory.storage.capability import StoreCapability
from jiuwen_memory.storage.types import ScoredHit, ScoredID, VectorQuery, VectorRecord
from jiuwen_memory.storage.vector import VectorProducer, VectorStore

logger = get_logger(__name__)

_FLOAT32_MAX = 3.4028234663852886e38
_VECTOR_DIM_RE = re.compile(r"embedding`?\s+vector\s*\(\s*(\d+)\s*\)", re.IGNORECASE)
_MIN_VECTOR_VERSION = (11, 7, 0)
_METRICS = {
    "COSINE": ("VEC_DISTANCE_COSINE", lambda distance: 1.0 - distance),
    "L2": ("VEC_DISTANCE_EUCLIDEAN", lambda distance: 1.0 / (1.0 + distance)),
}


class MariaDBVectorStore(MariaDBStoreBase, VectorStore):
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
        self._dim = positive_int(dim, "dim", maximum=16000)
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

    def _require_vector_server(self, cursor) -> tuple[int, int, int]:
        """必须运行在 MariaDB ≥ 11.7 上；MySQL 服务器的向量语法完全不同，硬拒绝。

        单次 ``SELECT VERSION()`` 同时完成「是否 MariaDB」与版本解析。
        """
        raw = self._raw_version(cursor)
        if "mariadb" not in raw.lower():  # MySQL 版本串不含该字样
            raise ValidationError(
                "MariaDB 向量后端要求 MariaDB 服务器（VECTOR 类型 11.7 GA）；"
                f"检测到非 MariaDB 版本串 {raw!r}，MySQL 的向量语法与本后端不兼容"
            )
        version = self.parse_version(raw)
        if version < _MIN_VECTOR_VERSION:
            raise ValidationError(
                f"MariaDB 向量后端要求服务器版本 >= 11.7（VECTOR 函数 GA 版），"
                f"实际 {version[0]}.{version[1]}.{version[2]}"
            )
        return version

    # -- schema ------------------------------------------------------------------- #

    def _create_schema_objects(self, cursor) -> None:
        self._require_vector_server(cursor)
        scope_defs = ", ".join(SCOPE_COLUMN_DEFS)
        cursor.execute(
            f"CREATE TABLE IF NOT EXISTS {self._table_ref} ("
            f"{ID_COLUMN_DEF}, "
            f"embedding VECTOR({self._dim}) NOT NULL, "
            "metadata JSON NOT NULL, "
            f"{scope_defs}, "
            "PRIMARY KEY (scope_org, scope_space, scope_user, scope_agent, scope_session, id)"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin"
        )

    EXPECTED_SHAPE_COLUMNS = ("id", "embedding", "metadata", *_SCOPE_COLUMNS)
    EXPECTED_PRIMARY_KEY = (*_SCOPE_COLUMNS, "id")

    def _require_existing_table(self, cursor) -> None:
        # super() 内的形状校验（含本类覆写）已覆盖维度检查，这里不重复调用。
        self._require_vector_server(cursor)
        super()._require_existing_table(cursor)

    def _validate_existing_shape(self, cursor) -> None:
        super()._validate_existing_shape(cursor)
        self._validate_embedding_dim(cursor)

    def _validate_embedding_dim(self, cursor) -> None:
        """预存表维度校验：``SHOW CREATE TABLE`` 解析 ``VECTOR(n)``，解析失败报错不放行。"""
        cursor.execute(f"SHOW CREATE TABLE {self._table_ref}")
        row = cursor.fetchone()
        if row is None or len(row) < 2:
            raise ValidationError(
                f"无法读取 MariaDB 表定义：{self._database}.{self._table}"
            )
        match = _VECTOR_DIM_RE.search(str(row[1]))
        if match is None:
            raise ValidationError(
                f"MariaDB 表 {self._database}.{self._table} 缺少 VECTOR 类型的 "
                "embedding 列，或维度无法从表定义解析；拒绝放行以防静默错配"
            )
        actual = int(match.group(1))
        if actual != self._dim:
            raise ValidationError(
                f"MariaDB 向量表 embedding 维度 ({actual}) 与配置 dim ({self._dim}) 不一致"
            )

    # -- 写入路径 ------------------------------------------------------------------- #

    def _vector_bytes(self, vector: list[float]) -> bytes:
        """校验维度/有限性/float32 范围（COSINE 拒绝零向量）后打包为 little-endian float32。"""
        if len(vector) != self._dim:
            raise ValidationError(
                f"向量维度不一致：期望 {self._dim}，实际 {len(vector)}"
            )
        try:
            values = [float(value) for value in vector]
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValidationError("vector values must be finite float32 numbers") from exc
        if any(not math.isfinite(value) or abs(value) > _FLOAT32_MAX for value in values):
            raise ValidationError("vector values must be finite float32 numbers")
        if self._metric == "COSINE" and not any(values):
            raise ValidationError("cosine search cannot index or query a zero vector")
        return struct.pack(f"<{self._dim}f", *values)

    def _unpack_vector(self, raw: Any) -> list[float]:
        """``VECTOR`` 列原始字节 → float 列表（与 :meth:`_vector_bytes` 互逆）。"""
        data = bytes(raw)
        if len(data) != self._dim * 4:
            raise ValidationError(
                f"存储的向量字节长度异常：{len(data)} != dim({self._dim}) × 4"
            )
        return list(struct.unpack(f"<{self._dim}f", data))

    def insert(self, scope: Scope, records: list[VectorRecord]) -> None:
        self._write_vectors(scope, records, update=False)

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
            (self._vector_bytes(record.vector), json_text(record.metadata))
            for record in records
        ]
        scope_sql, scope_params = scope_clause(scope, exact=True)

        def go() -> None:
            with self.transaction() as cursor:
                placeholders = ", ".join("%s" for _ in ids)
                cursor.execute(
                    f"SELECT id FROM {self._table_ref} WHERE {scope_sql} "
                    f"AND id IN ({placeholders}) ORDER BY id ASC",
                    (*scope_params, *ids),
                )
                existing = {str(row[0]) for row in cursor.fetchall()}
                missing = [id_ for id_ in ids if id_ not in existing]
                if update and missing:
                    raise NotFoundError(entity="vector", key=missing[0])
                if not update and existing:
                    first_existing = next(id_ for id_ in ids if id_ in existing)
                    raise ConflictError(entity="vector", key=first_existing)
                if update:
                    statement = (
                        f"UPDATE {self._table_ref} SET embedding = %s, metadata = %s "
                        f"WHERE {scope_sql} AND id = %s"
                    )
                    for (embedding, metadata), id_ in sorted(
                        zip(rows, ids), key=lambda item: item[1]
                    ):
                        cursor.execute(statement, (embedding, metadata, *scope_params, id_))
                        # 预检与写入之间行可能被并发删除：rowcount=0 报缺失，
                        # 整批由事务回滚收尾（契约：id 不存在时报缺失）。
                        if cursor.rowcount == 0:
                            raise NotFoundError(entity="vector", key=id_)
                else:
                    row_sql = "(" + ", ".join("%s" for _ in range(5 + 3)) + ")"
                    params = [
                        value
                        for id_, (embedding, metadata) in zip(ids, rows)
                        for value in (*scope_params, id_, embedding, metadata)
                    ]
                    try:
                        cursor.execute(
                            f"INSERT INTO {self._table_ref} "
                            "(scope_org, scope_space, scope_user, scope_agent, scope_session, "
                            "id, embedding, metadata) VALUES "
                            + ", ".join(row_sql for _ in ids),
                            params,
                        )
                    except Exception as exc:
                        # 多行 INSERT 语句级原子：1062 整体回滚后由事务收尾，转冲突契约。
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
            f"SELECT id, embedding, metadata FROM {self._table_ref} "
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

        return self.run_in_transaction(go, action="mariadb vector get")

    def delete(self, scope: Scope, ids: list[str]) -> None:
        if not ids:
            return
        scope_sql, scope_params = scope_clause(scope, exact=True)
        placeholders = ", ".join("%s" for _ in ids)
        statement = (
            f"DELETE FROM {self._table_ref} WHERE {scope_sql} AND id IN ({placeholders})"
        )

        def go() -> None:
            with self.transaction() as cursor:
                cursor.execute(statement, (*scope_params, *ids))

        self.run_in_transaction(go, action="mariadb vector delete")

    def record_ids_for_units(self, scope: Scope, unit_ids: list[str]) -> dict[str, list[str]]:
        """``UNIT_RECORD_LOOKUP`` 能力实现：按 metadata.unit_id 反查记录 id。

        metadata 为无索引 JSON 列，代价 ∝ scope 行数（能力契约允许；量级预期见 F11）。
        """
        if not unit_ids:
            return {}
        scope_sql, scope_params = scope_clause(scope, exact=True)
        unit_path = json_path("unit_id")
        unit_ref = "JSON_UNQUOTE(JSON_EXTRACT(metadata, %s))"
        placeholders = ", ".join("%s" for _ in unit_ids)
        statement = (
            f"SELECT id, {unit_ref} FROM {self._table_ref} "
            f"WHERE {scope_sql} AND {unit_ref} IN ({placeholders})"
        )

        def go() -> dict[str, list[str]]:
            with self.transaction() as cursor:
                # unit_ref 在 SELECT 列表与 WHERE 各出现一次，路径参数按出现序各给一份。
                cursor.execute(statement, (unit_path, *scope_params, unit_path, *unit_ids))
                rows = cursor.fetchall()
            result: dict[str, list[str]] = {}
            for id_, unit_id in rows:
                result.setdefault(str(unit_id), []).append(str(id_))
            return result

        return self.run_in_transaction(go, action="mariadb vector unit lookup")

    # -- 检索路径（精确扫描） ----------------------------------------------------------- #

    def _search(self, scope: Scope, query: VectorQuery, *, metadata: bool) -> list[ScoredHit]:
        top_k = positive_int(query.top_k, "top_k")
        vector = self._vector_bytes(query.vector)
        where, where_params = _search_where(scope, query.filters)
        distance_fn, to_score = _METRICS[self._metric]
        columns = f"id, {distance_fn}(embedding, %s) AS distance" + (
            ", metadata" if metadata else ""
        )
        statement = (
            f"SELECT {columns} FROM {self._table_ref} WHERE {where} "
            "ORDER BY distance ASC LIMIT %s"
        )

        def go() -> list[ScoredHit]:
            with self.transaction() as cursor:
                cursor.execute(statement, (vector, *where_params, top_k))
                rows = cursor.fetchall()
            return [
                ScoredHit(
                    id=str(row[0]),
                    score=to_score(float(row[1])),
                    metadata=json.loads(str(row[2])) if metadata else {},
                )
                for row in rows
            ]

        return self.run_in_transaction(go, action="mariadb vector search")

    def search(self, scope: Scope, query: VectorQuery) -> list[ScoredID]:
        hits = self._search(scope, query, metadata=False)
        return [ScoredID(id=hit.id, score=hit.score) for hit in hits]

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
