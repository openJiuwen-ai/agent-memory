# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MySQL/MariaDB-backed :class:`~storage.kv.KVStore` implementation.

一张 MySQL 或 MariaDB 表承载全部 scope 的 bytes 值与 TTL。

- 同时实现 :class:`~storage.kv.ConditionalKV`（原子创建 / 整值条件替换与删除 /
  批量部分读 / 存储侧时间），可作分片归属存储；``rowcount`` 语义依赖连接级
  ``CLIENT.FOUND_ROWS``（见 ``_mysql`` 铁律 1）。
- ``insert`` 使用 UPSERT 为指定完整主键取得排他锁，再按锁后的数据库时钟判断
  过期与否。其他依赖 TTL 的条件写也在判断前取得相同行锁。
- TTL 用存储侧时钟 ``UNIX_TIMESTAMP(NOW(6))``（连接时区已钉死 UTC），与 PG 的
  ``clock_timestamp()`` 同哲学：多实例写者共享同一时间源，CAS/过期判定不依赖
  应用机 NTP 一致性。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from hashlib import sha256
from typing import Any

from jiuwen_memory.common.errors import ConflictError, NotFoundError, ValidationError
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.type_def import MEMORY_KEY_PREFIX, FilterExpr, Scope
from jiuwen_memory.storage._mysql import (
    _SCOPE_COLUMNS,
    DUPLICATE_KEY_ERROR,
    ID_MAX_CHARS,
    KEY_COLUMN_DEF,
    SCOPE_COLUMN_DEFS,
    MySQLStoreBase,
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
from jiuwen_memory.storage.kv import (
    ConditionalKV,
    KvProducer,
    LeaseRenewal,
    LeaseRenewingKVStore,
    kv_config_source,
)
from jiuwen_memory.storage.migration import MigrationRecord, opaque_location
from jiuwen_memory.storage.types import KVMemoryListResult

from .memory_list import list_memory_entries

#: 批量 IN 列表的占位符上限：MySQL 默认 max_allowed_packet 下 65535 个参数已很宽裕，
#: 分批只为不让单条语句随调用方批量无限增长。
_MAX_IN_PARAMS = 1000


def _placeholders(values: list[Any]) -> str:
    return ", ".join(["%s"] * len(values))


def _chunks(values: list[Any], size: int = _MAX_IN_PARAMS) -> Iterator[list[Any]]:
    for start in range(0, len(values), size):
        yield values[start:start + size]


class MySQLKVStore(MySQLStoreBase, LeaseRenewingKVStore, ConditionalKV):
    """一张 MySQL 或 MariaDB 表承载全部 scope 的 bytes 值与 TTL。

    同时实现 :class:`~storage.kv.ConditionalKV`（F09 D6），可作分片归属存储。
    """

    EXPECTED_SHAPE_COLUMNS = ("key", "value", "expires_at", *_SCOPE_COLUMNS)
    EXPECTED_PRIMARY_KEY = (*_SCOPE_COLUMNS, "key")
    #: value 列（MEDIUMBLOB）上限 16 MiB；超过时在发送 SQL 前拒绝，兼容非严格 SQL 模式。
    MAX_VALUE_BYTES = (1 << 24) - 1
    #: 单键原子批量替换（对话遗忘 / 巩固）在一个事务里完成，语义同 PG / SQLite。
    supports_atomic_batch = True
    #: 辅助键（Schema 属性反向索引等内部键）的字符上限：主键宽度决定 165。
    #: 未声明时上层按 175 字符生成成员键，本后端会以 ValidationError 拒绝（!652）。
    auxiliary_key_max_chars = ID_MAX_CHARS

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
        dialect: str = "mysql",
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
        self._validate_unique_indexes(cursor)

    @property
    def max_value_bytes(self) -> int | None:
        """对外声明的单值物理上限（基类契约），供隐私状态等在装配期校验容量。"""
        return self.MAX_VALUE_BYTES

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
        """批量精确读取；任一 key 缺失或过期即 ``NotFoundError``（同 ``get``）。

        跨会话召回走 :meth:`mget_for_recall`，本接口不再提供放宽会话的开关。
        """
        values = self.mget_partial(scope, keys)
        for key in keys:
            if key not in values:
                raise NotFoundError(entity="key", key=key)
        return [values[key] for key in keys]

    def mget_partial(self, scope: Scope, keys: list[str]) -> dict[str, bytes]:
        unique = list(dict.fromkeys(keys))
        if not unique:
            return {}
        clause, params = scope_clause(scope, exact=True)
        found: dict[str, bytes] = {}
        # 单条 IN 列表的占位符数随调用方批量线性增长；按 _MAX_IN_PARAMS 分批，
        # 让参数上限与语句长度可预期（与召回路径同口径）。
        for chunk in _chunks(unique):
            placeholders = _placeholders(chunk)
            statement = (
                f"SELECT `key`, value FROM {self._bound_table_ref} "
                f"WHERE {clause} AND `key` IN ({placeholders}) AND {live_clause()}"
            )

            def go(statement=statement, chunk=chunk) -> dict[str, bytes]:
                with self.transaction() as cursor:
                    cursor.execute(statement, (*params, *chunk))
                    return {str(key): bytes(value) for key, value in cursor.fetchall()}

            found.update(
                self.run_in_transaction(
                    go, action=f"{self._dialect} mget_partial {len(chunk)} keys", read_only=True
                )
            )
        return found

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

    def supports_remaining_ttl(self) -> bool:
        # None 一律表示缺失/已过期；永久记录返回 0.0（见 remaining_ttl）。
        return True

    def scan_prefix(self, scope: Scope, prefix: str, *, limit: int) -> list[tuple[str, bytes]]:
        """有界前缀读：只取 ``limit`` 行，不把整个前缀的键值物化到内存。"""
        if limit <= 0:
            return []
        clause, params = scope_clause(scope, exact=True)
        statement = (
            f"SELECT `key`, value FROM {self._bound_table_ref} "
            f"WHERE {clause} AND LEFT(`key`, CHAR_LENGTH(%s)) = %s AND {live_clause()} "
            "ORDER BY `key` LIMIT %s"
        )

        def go() -> list[tuple[str, bytes]]:
            with self.transaction() as cursor:
                cursor.execute(statement, (*params, prefix, prefix, limit))
                rows = cursor.fetchall()
            return [(str(row[0]), bytes(row[1])) for row in rows]

        return self.run_in_transaction(
            go, action=f"{self._dialect} scan prefix {prefix!r}", read_only=True
        )

    def mget_for_recall(
        self, scope: Scope, keys: list[str], *,
        authorize_owner: Callable[[Scope], None] | None = None,
    ) -> list[tuple[Scope, str, bytes]]:
        """按 ``scope_dims(scope)`` 下推读取候选，回传各自的完整 owner。

        基类兼容实现要 ``scopes()`` 全表 DISTINCT 再逐 owner ``mget``（O(#scopes)
        往返）。这里按批下推：授权前只取坐标，授权后按精确五维回读。

        每个 ``(Scope, key)`` 只出现一次（基类契约）。owner 坐标是按键分批发现的，
        同一个 owner 的键可以落在不同批里，所以必须把全部批次收齐再去重：逐批
        回读会让它被重复授权，并把命中行完整读回多遍——下游把重复当成「跨会话
        歧义」并整条丢弃，一条本该召回的记忆就此消失。
        """
        if not keys:
            return []
        unique = list(dict.fromkeys(keys))
        if authorize_owner is not None:
            # Scope 不可哈希，按主键的五维坐标去重；dict 保序，授权顺序不随分批漂移。
            discovered: dict[tuple[str, str, str, str, str], Scope] = {}
            for owners in self._recall_owners(scope, unique):
                for owner in owners:
                    discovered.setdefault(self._scope_params(owner), owner)
            result: list[tuple[Scope, str, bytes]] = []
            for owner in discovered.values():
                authorize_owner(owner)
                # 精确回读：授权期间新插入的 owner 不会挤进本批。
                result.extend(self._recall_exact_values(owner, unique))
            return result
        result = []
        for chunk in _chunks(unique):
            result.extend(self._recall_values(scope, chunk))
        return result

    def _recall_owners(self, scope: Scope, keys: list[str]) -> Iterator[list[Scope]]:
        """只发现 owner 坐标，绝不先取明文（授权失败的 owner 不得被读入内存）。"""
        clause, params = scope_clause(scope, exact=False)
        predicate = f"{clause} AND " if clause else ""
        columns = "scope_org, scope_space, scope_user, scope_agent, scope_session"
        for chunk in _chunks(keys):
            statement = (
                f"SELECT DISTINCT {columns} FROM {self._bound_table_ref} "
                f"WHERE {predicate}`key` IN ({_placeholders(chunk)}) AND {live_clause()}"
            )

            def go(statement=statement, chunk=chunk) -> list[Scope]:
                with self.transaction() as cursor:
                    cursor.execute(statement, (*params, *chunk))
                    return [
                        Scope(org=row[0], space=row[1], user=row[2],
                              agent=row[3], session=row[4])
                        for row in cursor.fetchall()
                    ]

            yield self.run_in_transaction(
                go, action=f"{self._dialect} recall owners", read_only=True
            )

    def _recall_values(self, scope: Scope, keys: list[str]) -> list[tuple[Scope, str, bytes]]:
        clause, params = scope_clause(scope, exact=False)
        predicate = f"{clause} AND " if clause else ""
        columns = "scope_org, scope_space, scope_user, scope_agent, scope_session"
        statement = (
            f"SELECT {columns}, `key`, value FROM {self._bound_table_ref} "
            f"WHERE {predicate}`key` IN ({_placeholders(keys)}) AND {live_clause()}"
        )

        def go() -> list[tuple[Scope, str, bytes]]:
            with self.transaction() as cursor:
                cursor.execute(statement, (*params, *keys))
                return [
                    (
                        Scope(org=row[0], space=row[1], user=row[2],
                              agent=row[3], session=row[4]),
                        str(row[5]),
                        bytes(row[6]),
                    )
                    for row in cursor.fetchall()
                ]

        return self.run_in_transaction(
            go, action=f"{self._dialect} recall mget {len(keys)} keys", read_only=True
        )

    def _recall_exact_values(
        self, scope: Scope, keys: list[str]
    ) -> list[tuple[Scope, str, bytes]]:
        clause, params = scope_clause(scope, exact=True)
        result: list[tuple[Scope, str, bytes]] = []
        for chunk in _chunks(keys):
            statement = (
                f"SELECT `key`, value FROM {self._bound_table_ref} "
                f"WHERE {clause} AND `key` IN ({_placeholders(chunk)}) AND {live_clause()}"
            )

            def go(statement=statement, chunk=chunk) -> list[tuple[Scope, str, bytes]]:
                with self.transaction() as cursor:
                    cursor.execute(statement, (*params, *chunk))
                    return [(scope, str(row[0]), bytes(row[1])) for row in cursor.fetchall()]

            result.extend(
                self.run_in_transaction(
                    go, action=f"{self._dialect} exact recall values", read_only=True
                )
            )
        return result

    # -- 多副本摄入：协调绑定与租约续期 -------------------------------------------- #

    def coordination_key(self) -> tuple[str, str]:
        kind, digest = self.migration_identity()
        return kind, digest.hex()

    @contextmanager
    def bind_coordination(self, key: tuple[str, str | int]) -> Iterator[None]:
        """把本轮操作钉在装配时的物理位置；换库后重新装配（对齐 PG）。"""
        token = self._bound_dsn.set(self._resolved_dsn())
        try:
            with super().bind_coordination(key):
                yield
        finally:
            self._bound_dsn.reset(token)

    def _renew_leases(
        self, keys: list[tuple[Scope, str]], ttl: float, deadline: float
    ) -> list[LeaseRenewal]:
        """逐项原子判活并延长到期时间，不写值（契约见 S06「租约续期」）。

        存活判定与延长必须共用**同一个存储端时刻**：两处各取一次 ``NOW(6)`` 时，
        在两条语句之间到期的租约会被判成存活却没有被延长——调用方以为租约还在，
        实际已失效。这里先取一次时钟并作为绑定参数传进两条语句，判活集合与更新
        谓词因此严格一致。已过期的行不复活，永久记录（``NULL``）按 ``LOST`` 返回。
        """
        identities = [(*self._scope_params(scope), key) for scope, key in keys]
        values = ", ".join("(%s, %s, %s, %s, %s, %s)" for _ in identities)
        flat = [value for identity in identities for value in identity]
        predicate = (
            f"(scope_org, scope_space, scope_user, scope_agent, scope_session, `key`) "
            f"IN ({values})"
        )
        live = "expires_at IS NOT NULL AND expires_at > %s"

        def go() -> list[LeaseRenewal]:
            with self.transaction(deadline) as cursor:
                cursor.execute(f"SELECT {now_sql()}", ())
                row = cursor.fetchone()
                now = float(row[0]) if row is not None else 0.0
                # 先按主键序加行锁，避免两个批次以不同顺序互等造成死锁。
                cursor.execute(
                    f"SELECT scope_org, scope_space, scope_user, scope_agent, scope_session, "
                    f"`key` FROM {self._bound_table_ref} WHERE {predicate} AND {live} "
                    "ORDER BY scope_org, scope_space, scope_user, scope_agent, "
                    "scope_session, `key` FOR UPDATE",
                    (*flat, now),
                )
                alive = {
                    (row[0], row[1], row[2], row[3], row[4], row[5])
                    for row in cursor.fetchall()
                }
                cursor.execute(
                    f"UPDATE {self._bound_table_ref} "
                    f"SET expires_at = GREATEST(expires_at, %s + %s) "
                    f"WHERE {predicate} AND {live}",
                    (now, ttl, *flat, now),
                )
            return [
                LeaseRenewal.RENEWED if identity in alive else LeaseRenewal.LOST
                for identity in identities
            ]

        return self.run_in_transaction(go, action=f"{self._dialect} lease renewal")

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
        unique = list(dict.fromkeys(keys))
        found: dict[str, bytes] = {}
        for chunk in _chunks(unique):
            statement = (
                f"SELECT `key`, value FROM {self._bound_table_ref} "
                f"WHERE {clause} AND `key` IN ({_placeholders(chunk)})"
            )

            def go(statement=statement, chunk=chunk) -> dict[str, bytes]:
                with self.transaction() as cursor:
                    cursor.execute(statement, (*params, *chunk))
                    rows = cursor.fetchall()
                return {str(row[0]): bytes(row[1]) for row in rows}

            found.update(
                self.run_in_transaction(
                    go,
                    action=f"{self._dialect} conditional read {len(chunk)} keys",
                    read_only=True,
                )
            )
        return found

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

    def compare_and_swap_many(self, writes) -> bool:
        """一个事务里原子替换整批记录；任一记录不匹配则整批不写。

        ``expected is None`` 表示要求该键不存在或已过期；过期行按缺失处理并就地
        复活（写 ``expires_at = NULL``），与单键 CAS 的成功语义一致。加锁顺序按
        完整主键排序，避免两个批次互等（同 PG 的 ``sorted(writes)``）。
        """
        if not writes:
            return True
        for scope, key, _, new in writes:
            self._validate_value(new)
            validate_namespace_lengths(scope, (key,))
        ordered = sorted(
            writes, key=lambda write: (*self._scope_params(write[0]), write[1])
        )
        identity = (
            "(scope_org, scope_space, scope_user, scope_agent, scope_session, `key`)"
        )

        def go() -> None:
            with self.transaction() as cursor:
                plan: list[tuple[str, Scope, str, bytes]] = []
                # 第一轮：按主键序加锁并校验全部记录。任一项不匹配就抛 ConflictError
                # 整批回滚——返回 False 会正常提交事务，达不到"整批不写"。
                for scope, key, expected, new in ordered:
                    clause, dimensions = scope_clause(scope, exact=True)
                    if not self._lock_key(cursor, clause, dimensions, key):
                        if expected is not None:
                            raise ConflictError("kv", key)
                        plan.append(("insert", scope, key, new))
                        continue
                    cursor.execute(
                        f"SELECT value, {live_clause()} AS live FROM {self._bound_table_ref} "
                        f"WHERE {identity} = (%s, %s, %s, %s, %s, %s)",
                        (*self._scope_params(scope), key),
                    )
                    row = cursor.fetchone()
                    is_live = bool(row[1])
                    if expected is None:
                        if is_live:
                            raise ConflictError("kv", key)
                    elif not is_live or bytes(row[0]) != expected:
                        raise ConflictError("kv", key)
                    plan.append(("update", scope, key, new))
                # 第二轮：此刻每一行要么缺席、要么已被本事务锁住，写入不会覆盖并发改动。
                # 缺席键必须是**纯 INSERT**：``ON DUPLICATE KEY UPDATE`` 遇到并发插入不会
                # 报 1062，而是把对方刚写的值就地改掉——两个写入者都拿到 True，后写的
                # 静默覆盖先写的。会话已钉 READ COMMITTED，第一轮对不存在的行加锁不取
                # 间隙锁，并发写入者不会互相等成死锁；对方先落地时本事务在唯一键上等到
                # 对方提交，拿到 1062 按冲突处理。
                for kind, scope, key, new in plan:
                    if kind == "update":
                        # 行已被第一轮锁住：过期行就地复活，存活行替换已核对过的现值。
                        cursor.execute(
                            f"UPDATE {self._bound_table_ref} SET value = %s, expires_at = NULL "
                            f"WHERE {identity} = (%s, %s, %s, %s, %s, %s)",
                            (new, *self._scope_params(scope), key),
                        )
                        continue
                    try:
                        cursor.execute(
                            f"INSERT INTO {self._bound_table_ref} "
                            "(scope_org, scope_space, scope_user, scope_agent, scope_session, "
                            "`key`, value, expires_at) "
                            "VALUES (%s, %s, %s, %s, %s, %s, %s, NULL)",
                            (*self._scope_params(scope), key, new),
                        )
                    except Exception as exc:
                        if _error_code(exc) == DUPLICATE_KEY_ERROR:
                            raise ConflictError("kv", key) from None
                        raise

        try:
            self.run_in_transaction(go, action=f"{self._dialect} conditional batch")
        except ConflictError:
            return False
        return True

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
        # 两个 target 共用一个实现类，诊断标识按方言区分且保持稳定，不随实现类改名
        # 而变：mysql 沿用 target 名，mariadb 沿用其早先独立交付时的类名。
        if self._dialect == "mysql":
            return "mysql", None
        return "MariaDBKVStore", None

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
                lambda page_after=after: self._migration_key_page(clause, params, page_after),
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
    return MySQLKVStore(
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
