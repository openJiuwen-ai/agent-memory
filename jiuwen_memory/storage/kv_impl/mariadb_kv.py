# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MariaDB/MySQL-backed :class:`~storage.kv.KVStore` implementation.

一张 MariaDB 或 MySQL 表承载全部 scope 的 bytes 值与 TTL，契约与 ``postgres_kv`` 逐条对齐
（行为对照表见 ``docs/features/storage/F10-mariadb-kv-backend.md``）：

- 同时实现 :class:`~storage.kv.ConditionalKV`（原子创建 / 整值条件替换与删除 /
  批量部分读 / 存储侧时间），可作分片归属存储；``rowcount`` 语义依赖连接级
  ``CLIENT.FOUND_ROWS``（见 ``_mariadb`` 铁律 1）。
- ``insert`` 使用 UPSERT 为指定完整主键取得排他锁，再按锁后的数据库时钟判断
  过期与否。其他依赖 TTL 的条件写也在判断前取得相同行锁。
- TTL 用存储侧时钟 ``UNIX_TIMESTAMP(NOW(6))``（连接时区已钉死 UTC），与 PG 的
  ``clock_timestamp()`` 同哲学：多实例写者共享同一时间源，CAS/过期判定不依赖
  应用机 NTP 一致性。
"""

from __future__ import annotations

from collections.abc import Iterator
from hashlib import sha256
from typing import Any

from jiuwen_memory.common.errors import ConflictError, NotFoundError, ValidationError
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.type_def import MEMORY_KEY_PREFIX, FilterExpr, Scope
from jiuwen_memory.storage._mariadb import (
    _SCOPE_COLUMNS,
    DUPLICATE_KEY_ERROR,
    KEY_COLUMN_DEF,
    SCOPE_COLUMN_DEFS,
    MariaDBStoreBase,
    _close_connection,
    _error_code,
    live_clause,
    now_sql,
    quote_identifier,
    scope_clause,
    validate_namespace_lengths,
)
from jiuwen_memory.storage._support import read_ssl_config, wrap_backend
from jiuwen_memory.storage.base import StoreType
from jiuwen_memory.storage.capability import StoreCapability
from jiuwen_memory.storage.kv import ConditionalKV, KvProducer, KVStore, kv_config_source
from jiuwen_memory.storage.migration import MigrationRecord, opaque_location
from jiuwen_memory.storage.types import KVMemoryListResult

from .memory_list import list_memory_entries


class MariaDBKVStore(MariaDBStoreBase, KVStore, ConditionalKV):
    """一张 MariaDB 或 MySQL 表承载全部 scope 的 bytes 值与 TTL。

    同时实现 :class:`~storage.kv.ConditionalKV`（F09 D6），可作分片归属存储。
    """

    EXPECTED_SHAPE_COLUMNS = ("key", "value", "expires_at", *_SCOPE_COLUMNS)
    EXPECTED_PRIMARY_KEY = (*_SCOPE_COLUMNS, "key")
    #: value 列（MEDIUMBLOB）上限 16 MiB；超过时在发送 SQL 前拒绝，兼容非严格 SQL 模式。
    MAX_VALUE_BYTES = (1 << 24) - 1

    def __init__(
        self,
        *,
        dsn: str,
        table: str = "agent_memory_kv",
        pool_min_size: int = 1,
        pool_max_size: int = 8,
        pool_timeout: float = 30,
        connect_timeout: float = 10,
        pool_ping_idle_seconds: float = 30.0,
        auto_create_schema: bool = True,
        ssl_verify: bool = False,
        ssl_ca_cert: str | None = None,
        config_source=None,
        config_namespace: str = "kv_store",
        dialect: str = "mariadb",
    ) -> None:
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
            dialect=dialect,
        )

        # PyMySQL performs percent interpolation only when execute receives bound arguments.
        self._bound_table_ref = self._table_ref.replace("%", "%%")

    # -- schema ------------------------------------------------------------------- #

    def _create_schema_objects(self, cursor) -> None:
        scope_defs = ", ".join(SCOPE_COLUMN_DEFS)
        cursor.execute(
            f"CREATE TABLE IF NOT EXISTS {self._table_ref} ("
            f"{KEY_COLUMN_DEF}, "
            "value MEDIUMBLOB NOT NULL, "
            "expires_at DOUBLE NULL, "
            f"{scope_defs}, "
            "PRIMARY KEY (scope_org, scope_space, scope_user, scope_agent, scope_session, `key`)"
            f") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE={self._collation}"
        )
        # 摘要短索引名：表名上限 64 字符，拼接后缀会撞标识符上限（openGauss 同型）。
        # 预建脚本可能已用别的名字建了同义索引——先探测，避免热写路径上双份索引。
        if self._has_expires_index(cursor):
            return
        digest = sha256(self._table.encode()).hexdigest()[:12]
        cursor.execute(
            f"CREATE INDEX {quote_identifier(f'am_{digest}_expires')} "
            f"ON {self._table_ref} (expires_at)"
        )

    def _validate_existing_shape(self, cursor) -> None:
        super()._validate_existing_shape(cursor)
        table, names = self._metadata_table()
        cursor.execute(
            "SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE FROM information_schema.COLUMNS "
            f"WHERE {table} AND COLUMN_NAME IN ('value','expires_at')", names,
        )
        columns = {name: (kind, nullable) for name, kind, nullable in cursor.fetchall()}
        if (
            columns.get("value") not in {("mediumblob", "NO"), ("longblob", "NO")}
            or columns.get("expires_at") != ("double", "YES")
        ):
            raise ValidationError("SQL KV requires a binary value and nullable DOUBLE expiry")

        # An additional unique key may forbid another namespace from storing the same key.
        cursor.execute(
            "SELECT INDEX_NAME, COLUMN_NAME, SUB_PART FROM information_schema.STATISTICS "
            f"WHERE {table} AND NON_UNIQUE = 0 AND INDEX_NAME <> 'PRIMARY'", names,
        )
        indexes: dict[str, set[str]] = {}
        for index, column, prefix in cursor.fetchall():
            complete_columns = indexes.setdefault(index, set())
            if prefix is None:
                complete_columns.add(column)
        for index, complete_columns in indexes.items():
            if not complete_columns.issuperset(self.EXPECTED_PRIMARY_KEY):
                raise ValidationError(
                    f"MySQL/MariaDB KV unique index {index!r} must include the full scope and key"
                )

    @classmethod
    def _validate_value(cls, value: bytes) -> None:
        if len(value) > cls.MAX_VALUE_BYTES:
            raise ValidationError(f"MySQL/MariaDB KV value exceeds {cls.MAX_VALUE_BYTES} bytes")

    def _has_expires_index(self, cursor) -> bool:
        """表上是否已存在以 ``expires_at`` 为唯一首列的索引（任一名字）。"""
        table, names = self._metadata_table()
        cursor.execute(
            "SELECT INDEX_NAME, COLUMN_NAME, SEQ_IN_INDEX FROM information_schema.STATISTICS "
            f"WHERE {table} AND SEQ_IN_INDEX = 1 ORDER BY INDEX_NAME", names,
        )
        return any(str(row[1]) == "expires_at" for row in cursor.fetchall())

    @staticmethod
    def _expiry_sql() -> str:
        # 值大于 0 才写 TTL；0/负值表示永久（NULL）。
        return f"CASE WHEN %s + 0.0 > 0 THEN {now_sql()} + %s ELSE NULL END"

    @staticmethod
    def _scope_params(scope: Scope) -> tuple[str, str, str, str, str]:
        return scope.org, scope.space, scope.user, scope.agent, scope.session

    # -- 统一 CRUD 动词 ------------------------------------------------------------ #

    def insert(self, scope: Scope, key: str, value: bytes, ttl: float = 0.0) -> None:
        self._validate_value(value)
        validate_namespace_lengths(scope, (key,))
        clause, params = scope_clause(scope, exact=True)
        insert_sql = (
            f"INSERT INTO {self._bound_table_ref} "
            "(scope_org, scope_space, scope_user, scope_agent, scope_session, "
            "`key`, value, expires_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, X'', 0) "
            "ON DUPLICATE KEY UPDATE `key` = `key`"
        )
        revival_sql = (
            f"UPDATE {self._bound_table_ref} SET value = %s, expires_at = {self._expiry_sql()} "
            f"WHERE {clause} AND `key` = %s "
            f"AND (expires_at IS NOT NULL AND expires_at <= {now_sql()})"
        )

        def go() -> None:
            # UPSERT takes an exclusive record lock even for an existing key. A new row
            # starts expired and remains invisible until this same transaction commits.
            with self.transaction() as cursor:
                cursor.execute(insert_sql, (*params, key))
                cursor.execute(revival_sql, (value, ttl, ttl, *params, key))
                if cursor.rowcount == 0:
                    raise ConflictError(entity="key", key=key)

        self.run_in_transaction(go, action=f"{self._dialect} insert {key!r}")

    def _lock_key(self, cursor, clause: str, dimensions: list[str], key: str) -> bool:
        # NOW(6) is fixed at statement start. Wait for the row before the TTL-sensitive DML.
        cursor.execute(
            f"SELECT 1 FROM {self._bound_table_ref} WHERE {clause} AND `key` = %s FOR UPDATE",
            (*dimensions, key),
        )
        return cursor.fetchone() is not None

    def update(self, scope: Scope, key: str, value: bytes, ttl: float = 0.0) -> None:
        self._validate_value(value)
        validate_namespace_lengths(scope, (key,))
        clause, params = scope_clause(scope, exact=True)
        statement = (
            f"UPDATE {self._bound_table_ref} SET value = %s, expires_at = {self._expiry_sql()} "
            f"WHERE {clause} AND `key` = %s AND {live_clause()}"
        )

        def go() -> None:
            with self.transaction() as cursor:
                if not self._lock_key(cursor, clause, params, key):
                    raise NotFoundError(entity="key", key=key)
                cursor.execute(statement, (value, ttl, ttl, *params, key))
                if cursor.rowcount == 0:
                    raise NotFoundError(entity="key", key=key)

        self.run_in_transaction(go, action=f"{self._dialect} update {key!r}")

    def delete(self, scope: Scope, key: str) -> None:
        clause, params = scope_clause(scope, exact=True)
        statement = f"DELETE FROM {self._bound_table_ref} WHERE {clause} AND `key` = %s"

        def go() -> None:
            with self.transaction() as cursor:
                cursor.execute(statement, (*params, key))

        self.run_in_transaction(go, action=f"{self._dialect} delete {key!r}")

    def get(self, scope: Scope, key: str) -> bytes:
        clause, params = scope_clause(scope, exact=True)
        statement = (
            f"SELECT value FROM {self._bound_table_ref} "
            f"WHERE {clause} AND `key` = %s AND {live_clause()}"
        )

        def go() -> bytes:
            with self.transaction() as cursor:
                cursor.execute(statement, (*params, key))
                row = cursor.fetchone()
            if row is None:
                raise NotFoundError(entity="key", key=key)
            return bytes(row[0])

        return self.run_in_transaction(go, action=f"{self._dialect} get {key!r}", read_only=True)

    def mget(self, scope: Scope, keys: list[str]) -> list[bytes]:
        if not keys:
            return []
        clause, params = scope_clause(scope, exact=True)
        placeholders = ", ".join("%s" for _ in keys)
        statement = (
            f"SELECT `key`, value FROM {self._bound_table_ref} "
            f"WHERE {clause} AND `key` IN ({placeholders}) AND {live_clause()}"
        )

        def go() -> list[bytes]:
            with self.transaction() as cursor:
                cursor.execute(statement, (*params, *keys))
                rows = cursor.fetchall()
            values = {str(row[0]): bytes(row[1]) for row in rows}
            for key in keys:
                if key not in values:
                    raise NotFoundError(entity="key", key=key)
            return [values[key] for key in keys]

        return self.run_in_transaction(
            go, action=f"{self._dialect} mget {len(keys)} keys", read_only=True
        )

    def exists(self, scope: Scope, key: str) -> bool:
        clause, params = scope_clause(scope, exact=True)
        statement = (
            f"SELECT 1 FROM {self._bound_table_ref} "
            f"WHERE {clause} AND `key` = %s AND {live_clause()}"
        )

        def go() -> bool:
            with self.transaction() as cursor:
                cursor.execute(statement, (*params, key))
                return cursor.fetchone() is not None

        return self.run_in_transaction(go, action=f"{self._dialect} exists {key!r}", read_only=True)

    def scan(self, scope: Scope, prefix: str = "") -> list[tuple[str, bytes]]:
        clause, params = scope_clause(scope, exact=True)
        statement = (
            f"SELECT `key`, value FROM {self._bound_table_ref} "
            f"WHERE {clause} AND LEFT(`key`, CHAR_LENGTH(%s)) = %s AND {live_clause()}"
        )

        def go() -> list[tuple[str, bytes]]:
            with self.transaction() as cursor:
                cursor.execute(statement, (*params, prefix, prefix))
                rows = cursor.fetchall()
            return [(str(row[0]), bytes(row[1])) for row in rows]

        return self.run_in_transaction(
            go, action=f"{self._dialect} scan {prefix!r}", read_only=True
        )

    def list(
        self,
        scope: Scope,
        *,
        offset: int = 0,
        limit: int = 100,
        memory_types: list[str] | None = None,
        filters: FilterExpr | None = None,
        extensions: dict[str, str] | None = None,
    ) -> KVMemoryListResult:
        return list_memory_entries(
            self.scan(scope, MEMORY_KEY_PREFIX),
            scope,
            offset=offset,
            limit=limit,
            memory_types=memory_types,
            filters=filters,
            extensions=extensions,
        )

    def scopes(self) -> list[Scope]:
        statement = (
            "SELECT DISTINCT scope_org, scope_space, scope_user, scope_agent, scope_session "
            f"FROM {self._bound_table_ref}"
        )

        def go() -> list[Scope]:
            with self.transaction() as cursor:
                cursor.execute(statement, ())
                rows = cursor.fetchall()
            return [
                Scope(org=row[0], space=row[1], user=row[2], agent=row[3], session=row[4])
                for row in rows
            ]

        return self.run_in_transaction(go, action=f"{self._dialect} scopes", read_only=True)

    def remaining_ttl(self, scope: Scope, key: str) -> float | None:
        clause, params = scope_clause(scope, exact=True)
        statement = (
            f"SELECT expires_at, expires_at - {now_sql()} AS remaining "
            f"FROM {self._bound_table_ref} WHERE {clause} AND `key` = %s"
        )

        def go() -> float | None:
            with self.transaction() as cursor:
                cursor.execute(statement, (*params, key))
                row = cursor.fetchone()
            if row is None:
                return None
            if row[0] is None:
                return 0.0
            remaining = float(row[1])
            # 已过期（尚未物理删除）按缺失处理：迁移层不能把它写成 ttl=0 的永久副本。
            return remaining if remaining > 0 else None

        return self.run_in_transaction(go, action=f"{self._dialect} ttl {key!r}", read_only=True)

    # -- ConditionalKV（F09 D6/D7）：整值比较的原子条件操作 ----------------------- #

    def create_if_absent(self, scope: Scope, key: str, value: bytes) -> None:
        self._validate_value(value)
        validate_namespace_lengths(scope, (key,))
        statement = (
            f"INSERT INTO {self._bound_table_ref} "
            "(scope_org, scope_space, scope_user, scope_agent, scope_session, "
            "`key`, value, expires_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, NULL)"
        )

        def go() -> None:
            # 无过期复活语义：命中主键即冲突（对齐 PG 的 ON CONFLICT DO NOTHING）。
            with self.transaction() as cursor:
                try:
                    cursor.execute(statement, (*self._scope_params(scope), key, value))
                except Exception as exc:
                    if _error_code(exc) == DUPLICATE_KEY_ERROR:
                        raise ConflictError(entity="key", key=key) from None
                    raise

        self.run_in_transaction(go, action=f"{self._dialect} conditional create {key!r}")

    def replace_if_value(self, scope: Scope, key: str, expected: bytes, value: bytes) -> None:
        self._validate_value(value)
        clause, params = scope_clause(scope, exact=True)
        statement = (
            f"UPDATE {self._bound_table_ref} SET value = %s "
            f"WHERE {clause} AND `key` = %s AND value = %s"
        )

        def go() -> None:
            with self.transaction() as cursor:
                cursor.execute(statement, (value, *params, key, expected))
                if cursor.rowcount == 0:
                    raise ConflictError(entity="key", key=key)

        self.run_in_transaction(go, action=f"{self._dialect} conditional replace {key!r}")

    def delete_if_value(self, scope: Scope, key: str, expected: bytes) -> bool:
        clause, params = scope_clause(scope, exact=True)
        statement = (
            f"DELETE FROM {self._bound_table_ref} WHERE {clause} AND `key` = %s AND value = %s"
        )

        def go() -> bool:
            with self.transaction() as cursor:
                cursor.execute(statement, (*params, key, expected))
                return cursor.rowcount > 0

        return self.run_in_transaction(go, action=f"{self._dialect} conditional delete {key!r}")

    def read_many(self, scope: Scope, keys: list[str]) -> dict[str, bytes]:
        if not keys:
            return {}
        clause, params = scope_clause(scope, exact=True)
        placeholders = ", ".join("%s" for _ in keys)
        statement = (
            f"SELECT `key`, value FROM {self._bound_table_ref} "
            f"WHERE {clause} AND `key` IN ({placeholders})"
        )

        def go() -> dict[str, bytes]:
            with self.transaction() as cursor:
                cursor.execute(statement, (*params, *keys))
                rows = cursor.fetchall()
            return {str(row[0]): bytes(row[1]) for row in rows}

        return self.run_in_transaction(
            go, action=f"{self._dialect} conditional read {len(keys)} keys", read_only=True
        )

    def now(self) -> float:
        def go() -> float:
            with self.transaction() as cursor:
                cursor.execute(f"SELECT {now_sql()}", ())
                row = cursor.fetchone()
            return float(row[0])

        return self.run_in_transaction(go, action=f"{self._dialect} clock", read_only=True)

    def scan_entries(self, scope: Scope, prefix: str = "") -> list[tuple[str, bytes]]:
        return self.scan(scope, prefix)

    # -- CAS / compare_exchange（与 PG 版本逐字对齐语义） --------------------------- #

    @staticmethod
    def supports_compare_and_swap() -> bool:
        return True

    def compare_and_swap(self, scope, key, expected, value) -> bool:
        if value is not None:
            self._validate_value(value)
        if expected is None:
            if value is None:
                try:
                    self.get(scope, key)
                except NotFoundError:
                    return True
                return False
            try:
                self.insert(scope, key, value)
            except ConflictError:
                return False
            return True
        clause, dimensions = scope_clause(scope, exact=True)
        predicate = (
            f"{clause} AND `key` = %s AND value = %s "
            f"AND (expires_at IS NULL OR expires_at > {now_sql()})"
        )
        params: tuple[Any, ...] = (*dimensions, key, expected)
        if value is None:
            statement = f"DELETE FROM {self._bound_table_ref} WHERE {predicate}"
        else:
            statement = (
                f"UPDATE {self._bound_table_ref} SET value = %s, expires_at = NULL "
                f"WHERE {predicate}"
            )
            params = (value, *params)

        def go() -> bool:
            with self.transaction() as cursor:
                if not self._lock_key(cursor, clause, dimensions, key):
                    return False
                cursor.execute(statement, params)
                return cursor.rowcount > 0

        return self.run_in_transaction(go, action=f"{self._dialect} conditional update")

    def compare_exchange(
        self, scope: Scope, key: str, expected: bytes, replacement: bytes | None
    ) -> bool:
        if replacement is not None:
            self._validate_value(replacement)
        clause, params = scope_clause(scope, exact=True)
        where = (
            f"{clause} AND `key`=%s AND value=%s AND "
            f"(expires_at IS NULL OR expires_at > {now_sql()})"
        )
        if replacement is None:
            statement = f"DELETE FROM {self._bound_table_ref} WHERE {where}"
            values: tuple[Any, ...] = (*params, key, expected)
        else:
            statement = f"UPDATE {self._bound_table_ref} SET value=%s WHERE {where}"
            values = (replacement, *params, key, expected)

        def go() -> bool:
            with self.transaction() as cursor:
                if not self._lock_key(cursor, clause, params, key):
                    return False
                cursor.execute(statement, values)
                return cursor.rowcount > 0

        return self.run_in_transaction(go, action=f"{self._dialect} compare_exchange")

    # -- 受控维护（migration 契约） ------------------------------------------------- #

    def backend_info(self) -> tuple[str, str | None]:
        if self._dialect == "mysql":
            return "mysql", None
        return super().backend_info()

    def migration_scan_supported(self) -> bool:
        return True

    def migration_identity(self) -> object:
        dsn = self._resolved_dsn()
        # ASCII lowercase names have identical spelling in all three server modes.
        names = (self._database, self._table)
        if not all(name.isascii() and name == name.lower() for name in names):
            # Validate aliases during the all-port preflight, before any port is mutated.
            # Connecting without a database uses no schema bootstrap or data privileges.
            with wrap_backend(f"{self._dialect} migration identity"):
                import pymysql

                conn = self._open_session(pymysql, self._connect_kwargs(dsn, with_database=False))
                _close_connection(conn)
        return opaque_location(self._dialect, self._describe_dsn(dsn))

    def migration_read(self, scope: Scope, key: str, *, max_value_bytes: int) -> bytes | None:
        clause, params = scope_clause(scope, exact=True)
        statement = (
            f"SELECT CASE WHEN OCTET_LENGTH(value) <= %s THEN value END "
            f"FROM {self._bound_table_ref} WHERE {clause} AND `key` = %s AND {live_clause()}"
        )

        def go() -> bytes | None:
            with self.transaction() as cursor:
                cursor.execute(statement, (max_value_bytes, *params, key))
                row = cursor.fetchone()
            if row is None:
                raise NotFoundError("kv", key)
            return bytes(row[0]) if row[0] is not None else None

        return self.run_in_transaction(
            go, action=f"{self._dialect} bounded migration read", read_only=True
        )

    def migration_records(
        self, scope: Scope, *, after: str = "", max_value_bytes: int = 134217728
    ) -> Iterator[MigrationRecord]:
        clause, params = scope_clause(scope, exact=True)
        while True:
            keys = self.run_in_transaction(
                lambda: self._migration_key_page(clause, params, after),
                action=f"{self._dialect} bounded migration scan",
                read_only=True,
            )
            if not keys:
                return
            for (key,) in keys:
                after = str(key)
                try:
                    value = self.migration_read(scope, after, max_value_bytes=max_value_bytes)
                except NotFoundError:
                    continue
                yield MigrationRecord(after, value, after)

    def _migration_key_page(
        self, clause: str, params: list[str], after: str
    ) -> list[tuple[str]]:
        with self.transaction() as cursor:
            cursor.execute(
                f"SELECT `key` FROM {self._bound_table_ref} WHERE {clause} "
                "AND LEFT(`key`, CHAR_LENGTH(%s)) = %s AND `key` > %s "
                "ORDER BY `key` ASC LIMIT 64",
                (*params, MEMORY_KEY_PREFIX, MEMORY_KEY_PREFIX, after),
            )
            return [(str(row[0]),) for row in cursor.fetchall()]

    # -- 自描述 ---------------------------------------------------------------- #

    def store_type(self) -> StoreType:
        return StoreType.KV

    def capabilities(self) -> frozenset[StoreCapability]:
        return frozenset(
            {StoreCapability.CONDITIONAL_KV, StoreCapability.RESOURCE_DESCRIPTOR}
        )


@KvProducer.register("mysql")
@KvProducer.register("mariadb")
def _build(config):
    backend = f"{config.target} KV"
    ssl = read_ssl_config(config, backend=backend)
    return MariaDBKVStore(
        dsn=Factory.require_param(config, "dsn", backend=backend),
        dialect=config.target,
        ssl_verify=ssl.verify,
        ssl_ca_cert=ssl.ca_cert,
        table=Factory.cfg_get(config, "table", "agent_memory_kv"),
        pool_min_size=Factory.cfg_get(config, "pool_min_size", 1),
        pool_max_size=Factory.cfg_get(config, "pool_max_size", 8),
        pool_timeout=Factory.cfg_get(config, "pool_timeout", 30),
        connect_timeout=Factory.cfg_get(config, "connect_timeout", 10),
        pool_ping_idle_seconds=Factory.cfg_get(config, "pool_ping_idle_seconds", 30.0),
        auto_create_schema=Factory.cfg_get(config, "auto_create_schema", True),
        config_source=kv_config_source(),
    )
