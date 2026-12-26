# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""PostgreSQL-backed :class:`~storage.kv.KVStore` implementation."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from jiuwen_memory.common.errors import ConflictError, NotFoundError
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.type_def import MEMORY_KEY_PREFIX, FilterExpr, Scope
from jiuwen_memory.storage.kv import KvProducer, kv_call_timeout
from jiuwen_memory.storage.migration import MigrationRecord, opaque_location

from .._pg import PgStoreBase, _quote_ident, pg_scope_clause
from .._support import read_ssl_config, wrap_backend
from ..base import StoreType
from ..capability import StoreCapability
from ..kv import ConditionalKV, LeaseRenewal, LeaseRenewingKVStore, lease_remaining
from ..types import KVMemoryListResult
from .memory_list import list_memory_entries


class PostgresKVStore(PgStoreBase, LeaseRenewingKVStore, ConditionalKV):
    """一张 PostgreSQL 表承载全部 scope 的 bytes 值与 TTL。

    同时实现 :class:`~storage.kv.ConditionalKV`（``INSERT ... ON CONFLICT``、
    条件 ``UPDATE`` / ``DELETE ... RETURNING``、``SELECT ... = ANY`` 部分读、
    ``clock_timestamp()`` 存储侧时间），可作分片归属存储。
    """

    def __init__(
        self,
        *,
        dsn: str,
        schema: str = "public",
        table: str = "agent_memory_kv",
        pool_min_size: int = 1,
        pool_max_size: int = 8,
        connect_timeout: float = 10.0,
        application_name: str = "agent_memory",
        auto_create_schema: bool = True,
        ssl_verify: bool = False,
        ssl_ca_cert: str | None = None,
        config_source=None,
        config_namespace: str = "kv_store",
    ) -> None:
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
        self._bound_dsn: ContextVar[str | None] = ContextVar("postgres_kv_bound", default=None)

    @staticmethod
    def _run(coro: Coroutine[Any, Any, Any], timeout: float | None = None) -> Any:
        budget = kv_call_timeout.get()
        if budget is not None:
            # Cancel the operation on the pool loop, including time spent acquiring a slot.
            coro = asyncio.wait_for(coro, timeout=budget)
        return PgStoreBase._run(coro, timeout)

    def _resolved_dsn(self) -> str:
        return self._bound_dsn.get() or super()._resolved_dsn()

    def _renew_leases(self, keys, ttl, deadline) -> list[LeaseRenewal]:
        identities = [(*self._scope_params(scope), key) for scope, key in keys]
        columns = "scope_org, scope_space, scope_user, scope_agent, scope_session, key"
        # Six arrays keep the parameter count independent of the number of jobs.
        arrays = ", ".join(f"${i}::text[]" for i in range(1, 7))
        predicate = f"({columns}) IN (SELECT * FROM unnest({arrays}))"
        select = f"SELECT {columns} FROM {self._table_ref} WHERE {predicate}"
        update = f"""
            UPDATE {self._table_ref}
            SET expires_at = greatest(
                expires_at, extract(epoch from clock_timestamp()) + $7::float8
            )
            WHERE {predicate} AND expires_at > extract(epoch from clock_timestamp())
            RETURNING {columns}
        """

        def remaining():
            return lease_remaining(deadline)

        async def renew(pool):
            async with (
                asyncio.timeout(remaining()),
                pool.acquire(timeout=remaining()) as conn,
                conn.transaction(isolation="read_committed"),
            ):
                millis = math.ceil(remaining() * 1000)
                await conn.execute(f"SET LOCAL statement_timeout = {millis}", timeout=remaining())

                async def fetch_keys(statement, records, *args):
                    if not records:
                        return set()
                    rows = await conn.fetch(
                        statement, *zip(*records, strict=True), *args, timeout=remaining(),
                    )
                    return {tuple(row) for row in rows}

                locked = await fetch_keys(select + " FOR UPDATE SKIP LOCKED", identities)
                renewed = await fetch_keys(update, locked, ttl)
                # A row visible to a plain read may also be pending deletion. Only a
                # committed, never-recreated job identity can make absence conclusive.
                retry = await fetch_keys(select, set(identities) - locked)
                remaining()
            return [
                LeaseRenewal.RENEWED if k in renewed else
                LeaseRenewal.RETRY if k in retry else LeaseRenewal.LOST
                for k in identities
            ]

        with wrap_backend("postgres lease renewal"):
            pool = self._get_pool(remaining)
            return self._run(renew(pool))

    def coordination_key(self) -> tuple[str, str]:
        kind, digest = self.migration_identity()
        return kind, digest.hex()

    @contextmanager
    def bind_coordination(self, key: tuple[str, str | int]) -> Iterator[None]:
        token = self._bound_dsn.set(self._resolved_dsn())
        try:
            with super().bind_coordination(key):
                yield
        finally:
            self._bound_dsn.reset(token)

    # -- ConditionalKV（F09 D6）：整值比较的原子条件操作 ------------------------- #

    def create_if_absent(self, scope: Scope, key: str, value: bytes) -> None:
        statement = f"""
            INSERT INTO {self._table_ref} (
                scope_org, scope_space, scope_user, scope_agent, scope_session,
                key, value, expires_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, NULL)
            ON CONFLICT (
                scope_org, scope_space, scope_user, scope_agent, scope_session, key
            )
            DO NOTHING
            RETURNING 1
        """
        with wrap_backend(f"postgres conditional create {key!r}"):
            if self._fetch_one(statement, (*self._scope_params(scope), key, value)) is None:
                raise ConflictError(entity="key", key=key)

    def replace_if_value(
        self, scope: Scope, key: str, expected: bytes, value: bytes
    ) -> None:
        clause, params = pg_scope_clause(scope, exact=True)
        statement = f"""
            UPDATE {self._table_ref} SET value = %s
            WHERE {clause} AND key = %s AND value = %s
            RETURNING 1
        """
        with wrap_backend(f"postgres conditional replace {key!r}"):
            row = self._fetch_one(statement, (value, *params, key, expected))
        if row is None:
            raise ConflictError(entity="key", key=key)

    def delete_if_value(self, scope: Scope, key: str, expected: bytes) -> bool:
        clause, params = pg_scope_clause(scope, exact=True)
        statement = f"""
            DELETE FROM {self._table_ref}
            WHERE {clause} AND key = %s AND value = %s
            RETURNING 1
        """
        with wrap_backend(f"postgres conditional delete {key!r}"):
            return self._fetch_one(statement, (*params, key, expected)) is not None

    def read_many(self, scope: Scope, keys: list[str]) -> dict[str, bytes]:
        if not keys:
            return {}
        clause, params = pg_scope_clause(scope, exact=True)
        statement = f"""
            SELECT key, value FROM {self._table_ref}
            WHERE {clause} AND key = ANY(%s)
        """
        with wrap_backend(f"postgres conditional read {len(keys)} keys"):
            rows = self._fetch_all(statement, (*params, keys))
        return {str(row[0]): bytes(row[1]) for row in rows}

    def supports_remaining_ttl(self) -> bool:
        return True

    def remaining_ttl(self, scope: Scope, key: str) -> float | None:
        clause, params = pg_scope_clause(scope, exact=True)
        statement = f"""
            SELECT expires_at,
                   expires_at - extract(epoch from clock_timestamp()) AS remaining
            FROM {self._table_ref}
            WHERE {clause} AND key = %s
        """
        with wrap_backend(f"postgres ttl {key!r}"):
            row = self._fetch_one(statement, (*params, key))
        if row is None:
            return None
        if row[0] is None:
            return 0.0
        remaining = float(row[1])
        # 已过期（尚未物理删除）按缺失处理：迁移层不能把它写成 ttl=0 的永久副本。
        return remaining if remaining > 0 else None

    def now(self) -> float:
        with wrap_backend("postgres clock"):
            row = self._fetch_one("SELECT extract(epoch from clock_timestamp())", ())
        return float(row[0])

    def scan_entries(self, scope: Scope, prefix: str = "") -> list[tuple[str, bytes]]:
        return self.scan(scope, prefix)

    @staticmethod
    def _expiry_sql() -> str:
        # 守卫参数须显式 ::numeric：裸参数与整数 0 比较时 PG 推断为 int4，
        # asyncpg 会把 float ttl 截断成 0，CASE 恒走 ELSE 使 TTL 失效（psycopg
        # 客户端声明 float8 类型故无此问题）。
        return (
            "CASE WHEN %s::numeric > 0 THEN "
            "extract(epoch from clock_timestamp()) + %s ELSE NULL END"
        )

    @staticmethod
    def _scope_params(scope: Scope) -> tuple[str, str, str, str, str]:
        return scope.org, scope.space, scope.user, scope.agent, scope.session

    def store_type(self) -> StoreType:
        return StoreType.KV

    def capabilities(self) -> frozenset[StoreCapability]:
        return frozenset(
            {StoreCapability.CONDITIONAL_KV, StoreCapability.RESOURCE_DESCRIPTOR}
        )

    def migration_identity(self) -> tuple[str, bytes]:
        return opaque_location("postgres", self._resolved_dsn(), self._table_ref)

    def health(self) -> None:
        self._health()

    @staticmethod
    def supports_compare_and_swap() -> bool:
        return True

    @property
    def persistent_atomic_records(self) -> bool:
        """A fixed PostgreSQL namespace supports durable per-record publication."""
        return self._config_source is None

    def compare_and_swap(self, scope, key, expected, value) -> bool:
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
        clause, dimensions = pg_scope_clause(scope, exact=True)
        predicate = (
            f"{clause} AND key = %s AND value = %s "
            "AND (expires_at IS NULL OR expires_at > extract(epoch from clock_timestamp()))"
        )
        params = (*dimensions, key, expected)
        if value is None:
            statement = f"DELETE FROM {self._table_ref} WHERE {predicate} RETURNING 1"
        else:
            statement = (
                f"UPDATE {self._table_ref} SET value = %s, expires_at = NULL "
                f"WHERE {predicate} RETURNING 1"
            )
            params = (value, *params)
        with wrap_backend("postgres conditional update"):
            return self._fetch_one(statement, params) is not None

    supports_atomic_batch = True

    def compare_and_swap_many(self, writes) -> bool:
        pool = self.pool
        table = self._table_ref
        identity = "scope_org, scope_space, scope_user, scope_agent, scope_session, key"
        live = "expires_at IS NULL OR expires_at > extract(epoch from clock_timestamp())"
        absent = (
            f"INSERT INTO {table} AS current ({identity}, value) VALUES ($1,$2,$3,$4,$5,$6,$7) "
            f"ON CONFLICT ({identity}) DO UPDATE SET value=EXCLUDED.value, expires_at=NULL "
            "WHERE current.expires_at <= extract(epoch from clock_timestamp()) RETURNING 1"
        )
        predicate = " AND ".join(f"{name}=${i}" for i, name in enumerate(identity.split(", "), 1))
        present = (
            f"UPDATE {table} SET value=$7, expires_at=NULL WHERE {predicate} "
            f"AND value=$8 AND ({live}) RETURNING 1"
        )

        async def commit() -> None:
            async with pool.acquire() as connection, connection.transaction():
                for scope, key, old, new in sorted(
                    writes, key=lambda write: (*self._scope_params(write[0]), write[1]),
                ):
                    params = (*self._scope_params(scope), key, new)
                    statement = absent if old is None else present
                    if old is not None:
                        params = (*params, old)
                    if await connection.fetchval(statement, *params) is None:
                        raise ConflictError("kv", key)

        with wrap_backend("postgres conditional batch"):
            try:
                self._run(commit())
            except ConflictError:
                return False
        return True

    def insert(self, scope: Scope, key: str, value: bytes, ttl: float = 0.0) -> None:
        statement = f"""
            INSERT INTO {self._table_ref} AS current (
                scope_org, scope_space, scope_user, scope_agent, scope_session,
                key, value, expires_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, {self._expiry_sql()})
            ON CONFLICT (
                scope_org, scope_space, scope_user, scope_agent, scope_session, key
            )
            DO UPDATE SET value = EXCLUDED.value, expires_at = EXCLUDED.expires_at
            WHERE current.expires_at IS NOT NULL
              AND current.expires_at <= extract(epoch from clock_timestamp())
            RETURNING 1
        """
        params = (*self._scope_params(scope), key, value, ttl, ttl)
        with wrap_backend(f"postgres insert {key!r}"):
            if self._fetch_one(statement, params) is None:
                raise ConflictError(entity="key", key=key)

    def update(self, scope: Scope, key: str, value: bytes, ttl: float = 0.0) -> None:
        statement = f"""
            UPDATE {self._table_ref} SET
                value = %s,
                expires_at = {self._expiry_sql()}
            WHERE scope_org = %s
              AND scope_space = %s
              AND scope_user = %s
              AND scope_agent = %s
              AND scope_session = %s
              AND key = %s
              AND (expires_at IS NULL OR expires_at > extract(epoch from clock_timestamp()))
            RETURNING 1
        """
        params = (value, ttl, ttl, *self._scope_params(scope), key)
        with wrap_backend(f"postgres update {key!r}"):
            if self._fetch_one(statement, params) is None:
                raise NotFoundError(entity="key", key=key)

    def delete(self, scope: Scope, key: str) -> None:
        clause, params = pg_scope_clause(scope, exact=True)
        statement = f"DELETE FROM {self._table_ref} WHERE {clause} AND key = %s"
        with wrap_backend(f"postgres delete {key!r}"):
            self._execute(statement, (*params, key))

    def migration_scan_supported(self) -> bool:
        return True

    def migration_read(self, scope: Scope, key: str, *, max_value_bytes: int) -> bytes | None:
        clause, params = pg_scope_clause(scope, exact=True)
        with wrap_backend("postgres bounded migration read"):
            row = self._fetch_one(
                f"SELECT CASE WHEN octet_length(value)<=%s THEN value END "
                f"FROM {self._table_ref} WHERE {clause} AND key=%s AND "
                "(expires_at IS NULL OR expires_at>extract(epoch from clock_timestamp()))",
                (max_value_bytes, *params, key),
            )
        if row is None:
            raise NotFoundError("kv", key)
        return bytes(row[0]) if row[0] is not None else None

    def migration_records(
        self, scope: Scope, *, after: str = "", max_value_bytes: int = 134217728
    ) -> Iterator[MigrationRecord]:
        clause, params = pg_scope_clause(scope, exact=True)
        while True:
            with wrap_backend("postgres bounded migration scan"):
                keys = self._fetch_all(
                    f"SELECT key FROM {self._table_ref} WHERE {clause} "
                    "AND starts_with(key,%s) AND key>%s ORDER BY key LIMIT 64",
                    (*params, MEMORY_KEY_PREFIX, after),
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

    def compare_exchange(
        self, scope: Scope, key: str, expected: bytes, replacement: bytes | None
    ) -> bool:
        clause, params = pg_scope_clause(scope, exact=True)
        where = (f"{clause} AND key=%s AND value=%s AND "
                 "(expires_at IS NULL OR expires_at > extract(epoch from clock_timestamp()))")
        if replacement is None:
            statement = f"DELETE FROM {self._table_ref} WHERE {where} RETURNING 1"
            values = (*params, key, expected)
        else:
            statement = f"UPDATE {self._table_ref} SET value=%s WHERE {where} RETURNING 1"
            values = (replacement, *params, key, expected)
        with wrap_backend("postgres compare_exchange"):
            return self._fetch_one(statement, values) is not None

    def get(self, scope: Scope, key: str) -> bytes:
        clause, params = pg_scope_clause(scope, exact=True)
        statement = f"""
            SELECT value FROM {self._table_ref}
            WHERE {clause}
              AND key = %s
              AND (expires_at IS NULL OR expires_at > extract(epoch from clock_timestamp()))
        """
        with wrap_backend(f"postgres get {key!r}"):
            row = self._fetch_one(statement, (*params, key))
        if row is None:
            raise NotFoundError(entity="key", key=key)
        return bytes(row[0])

    def mget(self, scope: Scope, keys: list[str]) -> list[bytes]:
        if not keys:
            return []
        clause, params = pg_scope_clause(scope, exact=True)
        statement = f"""
            SELECT key, value FROM {self._table_ref}
            WHERE {clause}
              AND key = ANY(%s)
              AND (expires_at IS NULL OR expires_at > extract(epoch from clock_timestamp()))
        """
        with wrap_backend(f"postgres mget {len(keys)} keys"):
            rows = self._fetch_all(statement, (*params, keys))
        values = {str(row[0]): bytes(row[1]) for row in rows}
        for key in keys:
            if key not in values:
                raise NotFoundError(entity="key", key=key)
        return [values[key] for key in keys]

    def mget_for_recall(
        self, scope: Scope, keys: list[str], *,
        authorize_owner: Callable[[Scope], None] | None = None,
    ) -> list[tuple[Scope, str, bytes]]:
        if not keys:
            return []
        clause, params = pg_scope_clause(scope, exact=False)
        if authorize_owner is not None:
            # Discover coordinates only; never fetch plaintext before owner authorization.
            with wrap_backend("postgres recall owners"):
                owners = self._fetch_all(
                    "SELECT DISTINCT scope_org, scope_space, scope_user, "
                    "scope_agent, scope_session "
                    f"FROM {self._table_ref} WHERE {clause or 'TRUE'} AND key = ANY(%s) "
                    "AND (expires_at IS NULL OR expires_at > "
                    "extract(epoch from clock_timestamp()))",
                    (*params, list(dict.fromkeys(keys))),
                )
            result = []
            for row in owners:
                owner = Scope(org=row[0], space=row[1], user=row[2], agent=row[3], session=row[4])
                authorize_owner(owner)
                # Exact reads prevent a newly inserted, unauthorized owner entering the batch.
                result.extend(self._recall_exact_values(owner, keys))
            return result
        statement = f"""
            SELECT scope_org, scope_space, scope_user, scope_agent, scope_session, key, value
            FROM {self._table_ref}
            WHERE {clause or 'TRUE'}
              AND key = ANY(%s)
              AND (expires_at IS NULL OR expires_at > extract(epoch from clock_timestamp()))
        """
        with wrap_backend(f"postgres recall mget {len(keys)} keys"):
            rows = self._fetch_all(statement, (*params, list(dict.fromkeys(keys))))
        return [
            (Scope(org=row[0], space=row[1], user=row[2], agent=row[3], session=row[4]),
             str(row[5]), bytes(row[6]))
            for row in rows
        ]

    def _recall_exact_values(self, scope: Scope, keys: list[str]) -> list[tuple[Scope, str, bytes]]:
        clause, params = pg_scope_clause(scope, exact=True)
        with wrap_backend("postgres exact recall values"):
            rows = self._fetch_all(
                f"SELECT key, value FROM {self._table_ref} WHERE {clause} AND key = ANY(%s) "
                "AND (expires_at IS NULL OR expires_at > extract(epoch from clock_timestamp()))",
                (*params, list(dict.fromkeys(keys))),
            )
        return [(scope, str(key), bytes(value)) for key, value in rows]

    def exists(self, scope: Scope, key: str) -> bool:
        clause, params = pg_scope_clause(scope, exact=True)
        statement = f"""
            SELECT 1 FROM {self._table_ref}
            WHERE {clause}
              AND key = %s
              AND (expires_at IS NULL OR expires_at > extract(epoch from clock_timestamp()))
        """
        with wrap_backend(f"postgres exists {key!r}"):
            return self._fetch_one(statement, (*params, key)) is not None

    def scan(self, scope: Scope, prefix: str = "") -> list[tuple[str, bytes]]:
        clause, params = pg_scope_clause(scope, exact=True)
        statement = f"""
            SELECT key, value FROM {self._table_ref}
            WHERE {clause}
              AND starts_with(key, %s)
              AND (expires_at IS NULL OR expires_at > extract(epoch from clock_timestamp()))
        """
        with wrap_backend(f"postgres scan {prefix!r}"):
            rows = self._fetch_all(statement, (*params, prefix))
        return [(str(row[0]), bytes(row[1])) for row in rows]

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
            f"FROM {self._table_ref}"
        )
        with wrap_backend("postgres scopes"):
            rows = self._fetch_all(statement, ())
        return [
            Scope(org=row[0], space=row[1], user=row[2], agent=row[3], session=row[4])
            for row in rows
        ]

    async def _ensure_schema(self, pool: Any) -> None:
        async with pool.acquire() as conn:
            if not self._auto_create_schema:
                await self._require_table(conn)
                return
            # advisory xact lock 依赖显式事务（spike 铁律 3），DDL 整体包一个事务。
            async with conn.transaction():
                await self._lock_schema(conn)
                await self._create_schema(conn)
                await conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self._table_ref} (
                        scope_org text NOT NULL,
                        scope_space text NOT NULL,
                        scope_user text NOT NULL,
                        scope_agent text NOT NULL,
                        scope_session text NOT NULL,
                        key text NOT NULL,
                        value bytea NOT NULL,
                        expires_at double precision,
                        PRIMARY KEY (
                            scope_org, scope_space, scope_user, scope_agent,
                            scope_session, key
                        )
                    )
                    """
                )
                await conn.execute(
                    f"CREATE INDEX IF NOT EXISTS {_quote_ident(self._table + '_expires_idx')} "
                    f"ON {self._table_ref} (expires_at) "
                    "WHERE expires_at IS NOT NULL"
                )


@KvProducer.register("postgres")
def _build(config):
    # sslmode 是参数形态的真开关，无须校验 dsn scheme（见 _pg.PgStoreBase.pool）。
    from jiuwen_memory.storage.kv import kv_config_source

    ssl = read_ssl_config(config, backend="postgres KV")
    return PostgresKVStore(
        dsn=Factory.require_param(config, "dsn", backend="postgres KV"),
        ssl_verify=ssl.verify,
        ssl_ca_cert=ssl.ca_cert,
        schema=Factory.cfg_get(config, "schema", "public"),
        table=Factory.cfg_get(config, "table", "agent_memory_kv"),
        pool_min_size=Factory.cfg_get(config, "pool_min_size", 1),
        pool_max_size=Factory.cfg_get(config, "pool_max_size", 8),
        connect_timeout=Factory.cfg_get(config, "connect_timeout", 10.0),
        application_name=Factory.cfg_get(config, "application_name", "agent_memory"),
        auto_create_schema=Factory.cfg_get(config, "auto_create_schema", True),
        config_source=None if config.get("fixed_connection", False) else kv_config_source(),
    )
