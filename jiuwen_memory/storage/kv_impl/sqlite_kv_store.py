# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""落盘实现：:class:`~storage.kv.KVStore` 的 SQLite 后端（纯标准库 ``sqlite3``）。

一张表承载所有 scope 的键值：``(org,space,user,agent,session,key)`` 为主键、``value`` 为
BLOB、``expires_at`` 为过期 Unix 秒（NULL 永不过期）。scope 各维落列做原生隔离，
``scan`` / ``scopes`` 即带 ``WHERE`` / ``DISTINCT`` 的查询，过期行读时过滤并惰性清除。

数据真正落磁盘（``db_path`` 指向文件；``":memory:"`` 为进程内 SQLite），跨进程/重启
保留。与 :class:`~storage.kv_impl.in_memory_kv_store.InMemoryKVStore` 实现同一 ``KVStore`` 契约 +
``memory_codec`` 字节，故装配时直接替换即可让真源持久化，上层无改动。

线程安全：HTTP surface 多线程，故 ``check_same_thread=False`` + 一把锁串行化访问。
"""

from __future__ import annotations

import math
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from jiuwen_memory.common.errors import BackendError, ConflictError, NotFoundError
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.type_def import MEMORY_KEY_PREFIX, FilterExpr, Scope
from jiuwen_memory.storage._support import wrap_backend
from jiuwen_memory.storage.base import StoreType
from jiuwen_memory.storage.capability import StoreCapability
from jiuwen_memory.storage.kv import (
    KvProducer,
    LeaseRenewal,
    LeaseRenewingKVStore,
    kv_call_timeout,
    lease_remaining,
)
from jiuwen_memory.storage.migration import MigrationRecord, opaque_location
from jiuwen_memory.storage.sync_gate import open_exclusive_writer_file
from jiuwen_memory.storage.types import KVMemoryListResult

from .memory_list import list_memory_entries

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    org TEXT NOT NULL, space TEXT NOT NULL, "user" TEXT NOT NULL,
    agent TEXT NOT NULL, session TEXT NOT NULL,
    key TEXT NOT NULL, value BLOB NOT NULL, expires_at REAL,
    PRIMARY KEY (org, space, "user", agent, session, key)
)
"""


class SQLiteKVStore(LeaseRenewingKVStore):
    """SQLite 落盘键值存储：scope 各维落列隔离，ttl 惰性过期。

    ``db_path`` 可经 ConfigSource ``kv_store.db_path`` 晚绑定；路径变化时关闭旧连接
    并打开新库（不迁移数据）。
    """

    def __init__(
        self,
        db_path: str = "agent_memory.db",
        *,
        config_source=None,
        config_namespace: str = "kv_store",
    ) -> None:
        self._fallback_db_path = db_path
        self._bound_path: ContextVar[str | None] = ContextVar("sqlite_kv_bound_path", default=None)
        self._config_source = config_source
        self._config_namespace = config_namespace
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._conn_path: str | None = None
        self._writer_claims: dict[str, object] = {}

    @property
    def persistent_atomic_records(self) -> bool:
        return self._config_source is None and self.resource_descriptor() is not None

    def claim_single_writer(self, namespace: str) -> None:
        import hashlib

        if not self.persistent_atomic_records:
            super().claim_single_writer(namespace)
        suffix = hashlib.sha256(namespace.encode()).hexdigest()[:16]
        lock_path = str(Path(self._fallback_db_path).resolve()) + f".{suffix}.writer"
        with self._lock:
            if namespace in self._writer_claims:
                raise ConflictError("writer", message="Registry writer already exists")
            self._writer_claims[namespace] = open_exclusive_writer_file(
                Path(lock_path), "Registry",
            )

    def release_single_writer(self, namespace: str) -> None:
        with self._lock:
            handle = self._writer_claims.pop(namespace, None)
            if handle is not None:
                handle.close()

    # -- 内部 ---------------------------------------------------------------- #

    @staticmethod
    def _expiry(ttl: float) -> float | None:
        return time.time() + ttl if ttl else None

    def backend_info(self) -> tuple[str, str | None]:
        path = self._resolved_db_path()
        if path and path != ":memory:":
            path = str(Path(path).resolve())
        return type(self).__name__, path or None

    def coordination_key(self) -> tuple[str, str | int]:
        descriptor = self.resource_descriptor()
        if descriptor is None:
            return super().coordination_key()
        return ("sqlite", descriptor.removeprefix("sqlite://"))

    @contextmanager
    def bind_coordination(self, key: tuple[str, str | int]) -> Iterator[None]:
        token = self._bound_path.set(self._resolved_db_path())
        try:
            with super().bind_coordination(key):
                yield
        finally:
            self._bound_path.reset(token)

    def capabilities(self) -> frozenset[StoreCapability]:
        return frozenset({StoreCapability.RESOURCE_DESCRIPTOR})

    def resource_descriptor(self) -> str | None:
        path = self._resolved_db_path()
        if not path or path == ":memory:":
            return None
        if str(path).startswith("file:"):
            uri = urlsplit(str(path))
            options = parse_qs(uri.query)
            if (
                unquote(uri.path) in ("", ":memory:")
                or "memory" in options.get("mode", [])
                or "memdb" in options.get("vfs", [])
            ):
                return None
        return f"sqlite://{Path(path).resolve()}"

    def store_type(self) -> StoreType:
        return StoreType.KV

    def health(self) -> None:
        with self._lock:
            self._ensure_conn().execute("SELECT 1")
        return None

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
                self._conn_path = None
            for handle in self._writer_claims.values():
                handle.close()
            self._writer_claims.clear()

    # -- KVStore 契约 -------------------------------------------------------- #

    @staticmethod
    def supports_compare_and_swap() -> bool:
        return True

    def _renew_leases(self, keys, ttl, deadline) -> list[LeaseRenewal]:
        identities = [(s.org, s.space, s.user, s.agent, s.session, key) for s, key in keys]
        columns = 'org, space, "user", agent, session, key'
        live = f"expires_at > ? AND ({columns}) IN (SELECT {columns} FROM temp.lease_batch)"
        with self._write_transaction(deadline) as connection:
            # Stage only unique keys on this connection, independent of the SQL variable limit.
            connection.execute(f"CREATE TEMP TABLE IF NOT EXISTS lease_batch ({columns})")
            connection.executemany("INSERT INTO temp.lease_batch VALUES (?,?,?,?,?,?)", identities)
            # BEGIN IMMEDIATE excludes other writers. Both statements use the same cutoff.
            now = time.time()
            renewed = set(connection.execute(f"SELECT {columns} FROM kv WHERE {live}", (now,)))
            connection.execute(
                f"UPDATE kv SET expires_at = max(expires_at, ?) WHERE {live}", (now + ttl, now),
            )
            connection.execute("DELETE FROM temp.lease_batch")
        return [LeaseRenewal.RENEWED if k in renewed else LeaseRenewal.LOST for k in identities]

    def compare_and_swap(self, scope, key, expected, value) -> bool:
        if expected is None and value is None:
            return self.remaining_ttl(scope, key) is None
        with self._write_transaction() as conn:
            if self._live_value(scope, key) != expected:
                conn.rollback()
                return False
            dimensions = (scope.org, scope.space, scope.user, scope.agent, scope.session, key)
            if value is None:
                conn.execute(
                    'DELETE FROM kv WHERE org=? AND space=? AND "user"=? '
                    "AND agent=? AND session=? AND key=?", dimensions,
                )
            else:
                conn.execute(
                    'INSERT OR REPLACE INTO kv '
                    '(org,space,"user",agent,session,key,value,expires_at) '
                    "VALUES (?,?,?,?,?,?,?,NULL)", (*dimensions, value),
                )
            return True

    supports_atomic_batch = True

    def compare_and_swap_many(self, writes) -> bool:
        with self._lock:
            conn = self._ensure_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                if any(self._live_value(bucket, key) != old for bucket, key, old, _ in writes):
                    conn.rollback()
                    return False
                for bucket, key, _, new in writes:
                    conn.execute(
                        'INSERT INTO kv (org, space, "user", agent, session, key, value) '
                        'VALUES (?,?,?,?,?,?,?) ON CONFLICT (org,space,"user",agent,session,key) '
                        'DO UPDATE SET value=excluded.value, expires_at=NULL',
                        (bucket.org, bucket.space, bucket.user, bucket.agent, bucket.session,
                         key, new),
                    )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return True

    def migration_identity(self) -> object:
        import os

        path = self._resolved_db_path()
        return ("sqlite", id(self)) if path == ":memory:" else opaque_location(
            "sqlite", os.path.normcase(str(Path(path).resolve()))
        )

    def migration_scan_supported(self) -> bool:
        return True

    def migration_read(self, scope: Scope, key: str, *, max_value_bytes: int) -> bytes | None:
        with self._lock:
            row = self._ensure_conn().execute(
                'SELECT CASE WHEN length(value)<=? THEN value END FROM kv WHERE '
                'org=? AND space=? AND "user"=? AND agent=? AND session=? AND key=? '
                'AND (expires_at IS NULL OR expires_at>?)',
                (max_value_bytes, scope.org, scope.space, scope.user, scope.agent,
                 scope.session, key, time.time()),
            ).fetchone()
        if row is None:
            raise NotFoundError("kv", key)
        return bytes(row[0]) if row[0] is not None else None

    def migration_records(
        self, scope: Scope, *, after: str = "", max_value_bytes: int = 134217728
    ) -> Iterator[MigrationRecord]:
        clause = 'org=? AND space=? AND "user"=? AND agent=? AND session=?'
        params = (scope.org, scope.space, scope.user, scope.agent, scope.session)
        while True:
            with self._lock:
                keys = self._ensure_conn().execute(
                    f"SELECT key FROM kv WHERE {clause} AND instr(key, ?) = 1 "
                    "AND key>? ORDER BY key LIMIT 64",
                    (*params, MEMORY_KEY_PREFIX, after),
                ).fetchall()
            if not keys:
                return
            for (key,) in keys:
                after = key
                try:
                    value = self.migration_read(scope, key, max_value_bytes=max_value_bytes)
                except NotFoundError:
                    continue
                yield MigrationRecord(key, value, key)

    def compare_exchange(
        self, scope: Scope, key: str, expected: bytes, replacement: bytes | None
    ) -> bool:
        clause = ('org=? AND space=? AND "user"=? AND agent=? AND session=? '
                  'AND key=? AND value=? AND (expires_at IS NULL OR expires_at>?)')
        with self._write_transaction() as connection:
            # Both the instance lock and SQLite's cross-connection write lock are held.
            params = (scope.org, scope.space, scope.user, scope.agent, scope.session,
                      key, expected, time.time())
            if replacement is None:
                cursor = connection.execute(f"DELETE FROM kv WHERE {clause}", params)
            else:
                cursor = connection.execute(
                    f"UPDATE kv SET value=? WHERE {clause}", (replacement, *params)
                )
            return cursor.rowcount == 1

    def insert(self, scope: Scope, key: str, value: bytes, ttl: float = 0.0) -> None:
        with self._write_transaction() as conn:
            identity = (scope.org, scope.space, scope.user, scope.agent, scope.session, key)
            clause = 'org=? AND space=? AND "user"=? AND agent=? AND session=? AND key=?'
            row = conn.execute(f"SELECT expires_at FROM kv WHERE {clause}", identity).fetchone()
            if row is not None:
                if row[0] is None or row[0] > time.time():
                    raise ConflictError("kv", key)
                conn.execute(f"DELETE FROM kv WHERE {clause}", identity)
            conn.execute(
                'INSERT INTO kv (org,space,"user",agent,session,key,value,expires_at) '
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    scope.org,
                    scope.space,
                    scope.user,
                    scope.agent,
                    scope.session,
                    key,
                    value,
                    self._expiry(ttl),
                ),
            )

    @contextmanager
    def _locked_connection(
        self, operation: str, deadline: float | None = None,
    ) -> Iterator[tuple[sqlite3.Connection, float | None]]:
        """Charge instance and SQLite lock waits to the same per-call budget."""
        timeout = kv_call_timeout.get()
        if deadline is None and timeout is not None:
            deadline = time.monotonic() + timeout
        wait = lease_remaining(deadline) if deadline is not None else -1
        if not self._lock.acquire(timeout=wait):
            raise BackendError(f"sqlite {operation} lock timeout")
        try:
            with wrap_backend(f"sqlite {operation}"):
                connection = self._ensure_conn(deadline)
                previous = None
                try:
                    if deadline is not None:
                        previous = connection.execute("PRAGMA busy_timeout").fetchone()[0]
                        self._set_busy_timeout(connection, deadline)
                    yield connection, deadline
                finally:
                    if previous is not None:
                        connection.execute(f"PRAGMA busy_timeout={previous}")
        finally:
            self._lock.release()

    @contextmanager
    def _write_transaction(self, deadline: float | None = None) -> Iterator[sqlite3.Connection]:
        with self._locked_connection("write transaction", deadline) as (connection, deadline):
            try:
                connection.execute("BEGIN IMMEDIATE")
                if deadline is not None:
                    self._set_busy_timeout(connection, deadline)
                yield connection
                if deadline is not None:
                    self._set_busy_timeout(connection, deadline)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    @staticmethod
    def _set_busy_timeout(conn: sqlite3.Connection, deadline: float) -> None:
        millis = math.ceil(lease_remaining(deadline) * 1000)
        conn.execute(f"PRAGMA busy_timeout={millis}")

    def update(self, scope: Scope, key: str, value: bytes, ttl: float = 0.0) -> None:
        with self._write_transaction() as conn:
            # Sample expiry only after acquiring the cross-connection writer lock.
            now = time.time()
            cursor = conn.execute(
                'UPDATE kv SET value=?, expires_at=? '
                'WHERE org=? AND space=? AND "user"=? AND agent=? AND session=? '
                'AND key=? AND (expires_at IS NULL OR expires_at>?)',
                (value, now + ttl if ttl else None, scope.org, scope.space,
                 scope.user, scope.agent, scope.session, key, now),
            )
            if cursor.rowcount != 1:
                raise NotFoundError("kv", key)

    def delete(self, scope: Scope, key: str) -> None:
        with self._write_transaction() as conn:
            conn.execute(
                'DELETE FROM kv WHERE org=? AND space=? AND "user"=? '
                "AND agent=? AND session=? AND key=?",
                (scope.org, scope.space, scope.user, scope.agent, scope.session, key),
            )

    def get(self, scope: Scope, key: str) -> bytes:
        with self._locked_connection("get") as (_, deadline):
            value = self._live_value(scope, key, deadline)
        if value is None:
            raise NotFoundError("kv", key)
        return value

    def mget(self, scope: Scope, keys: list[str]) -> list[bytes]:
        # 一次 IN 查询召回命中 key → 按 keys 下标一一对应组装；任一缺失报
        # NotFoundError（与 get 一致）。与 list 同款「WHERE 过滤已过期行」语义；
        # 惰性删仍走单 key 的 _live_value/get。不去重：keys 透传。
        if not keys:
            return []
        placeholders = ",".join("?" for _ in keys)
        now = time.time()
        with self._lock:
            conn = self._ensure_conn()
            rows = conn.execute(
                f'SELECT key, value FROM kv WHERE org=? AND space=? AND "user"=? '
                "AND agent=? AND session=? AND key IN "
                f"({placeholders}) AND (expires_at IS NULL OR expires_at > ?)",
                (scope.org, scope.space, scope.user, scope.agent, scope.session, *keys, now),
            ).fetchall()
        hits = {key: bytes(value) for key, value in rows}
        out: list[bytes] = []
        for key in keys:
            value = hits.get(key)
            if value is None:
                raise NotFoundError("kv", key)
            out.append(value)
        return out

    def exists(self, scope: Scope, key: str) -> bool:
        with self._locked_connection("exists") as (_, deadline):
            return self._live_value(scope, key, deadline) is not None

    def supports_remaining_ttl(self) -> bool:
        return True

    def remaining_ttl(self, scope: Scope, key: str) -> float | None:
        with self._locked_connection("remaining TTL") as (conn, _):
            row = conn.execute(
                'SELECT expires_at FROM kv WHERE org=? AND space=? AND "user"=? '
                "AND agent=? AND session=? AND key=?",
                (scope.org, scope.space, scope.user, scope.agent, scope.session, key),
            ).fetchone()
            now = time.time()
        if row is None:
            return None
        if row[0] is None:
            return 0.0
        remaining = float(row[0]) - now
        # 已过期（尚未物理删除）按缺失处理：迁移层不能把它写成 ttl=0 的永久副本。
        return remaining if remaining > 0 else None

    def scan(self, scope: Scope, prefix: str = "") -> list[tuple[str, bytes]]:
        now = time.time()
        with self._lock:
            conn = self._ensure_conn()
            rows = conn.execute(
                'SELECT key, value FROM kv WHERE org=? AND space=? AND "user"=? '
                "AND agent=? AND session=? AND instr(key, ?) = 1 "
                "AND (expires_at IS NULL OR expires_at > ?)",
                (scope.org, scope.space, scope.user, scope.agent, scope.session,
                 prefix, now),
            ).fetchall()
        return [(key, bytes(value)) for key, value in rows]

    def scan_prefix(self, scope: Scope, prefix: str, *, limit: int) -> list[tuple[str, bytes]]:
        if limit <= 0:
            return []
        pattern = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        with self._lock:
            rows = self._ensure_conn().execute(
                'SELECT key, value FROM kv WHERE org=? AND space=? AND "user"=? '
                "AND agent=? AND session=? AND key LIKE ? ESCAPE '\\' "
                "AND substr(key, 1, length(?)) = ? "
                "AND (expires_at IS NULL OR expires_at > ?) LIMIT ?",
                (scope.org, scope.space, scope.user, scope.agent, scope.session,
                 pattern, prefix, prefix, time.time(), limit),
            ).fetchall()
        return [(key, bytes(value)) for key, value in rows]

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
        with self._lock:
            conn = self._ensure_conn()
            rows = conn.execute(
                'SELECT DISTINCT org, space, "user", agent, session FROM kv'
            ).fetchall()
        return [
            Scope(
                org=org_name,
                space=space_name,
                user=user_name,
                agent=agent_name,
                session=session_name,
            )
            for org_name, space_name, user_name, agent_name, session_name in rows
        ]

    def _resolved_db_path(self) -> str:
        bound_path = self._bound_path.get()
        if bound_path is not None:
            return bound_path
        from jiuwen_memory.config.binding import resolve_connection_url

        live = resolve_connection_url(
            self._config_source,
            namespace=self._config_namespace,
            field="db_path",
            fallback=self._fallback_db_path,
        )
        path = live or self._fallback_db_path
        if not path or path == ":memory:" or str(path).startswith("file:"):
            return path
        # Bind and cache the very path we open, even if a configured symlink is retargeted.
        return str(Path(path).resolve())

    def _ensure_conn(self, deadline: float | None = None) -> sqlite3.Connection:
        """按当前 ``db_path`` 惰性打开连接；路径变化则重建。调用方须已持 ``_lock``。"""
        path = self._resolved_db_path()
        if self._conn is not None and self._conn_path == path:
            return self._conn
        if self._conn is not None:
            self._conn.close()
            self._conn = None
            self._conn_path = None
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        try:
            if deadline is not None:
                previous = connection.execute("PRAGMA busy_timeout").fetchone()[0]
                self._set_busy_timeout(connection, deadline)
            self._migrate_schema(connection)
            if deadline is not None:
                connection.execute(f"PRAGMA busy_timeout={previous}")
        except BaseException:
            connection.close()
            raise
        self._conn = connection
        self._conn_path = path
        return connection

    def _require_conn(self) -> sqlite3.Connection:
        """返回已打开连接；调用方须已持锁且刚调用过 ``_ensure_conn``。"""
        conn = self._conn
        if conn is None:
            raise RuntimeError("SQLiteKVStore connection is not open")
        return conn

    def _migrate_schema(self, conn: sqlite3.Connection) -> None:
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(kv)").fetchall()
        }
        if not columns:
            conn.execute(_SCHEMA)
            return
        if "space" in columns:
            return
        conn.execute("ALTER TABLE kv RENAME TO kv_legacy")
        conn.execute(_SCHEMA)
        conn.execute(
            'INSERT INTO kv (org, space, "user", agent, session, key, value, expires_at) '
            'SELECT org, "", "user", agent, session, key, value, expires_at FROM kv_legacy'
        )
        conn.execute("DROP TABLE kv_legacy")

    def _live_value(
        self, scope: Scope, key: str, deadline: float | None = None,
    ) -> bytes | None:
        """返回未过期的值；过期则惰性删除并返回 None（调用方持锁且已 ensure_conn）。"""
        conn = self._require_conn()
        row = conn.execute(
            'SELECT value, expires_at FROM kv WHERE org=? AND space=? AND "user"=? '
            "AND agent=? AND session=? AND key=?",
            (scope.org, scope.space, scope.user, scope.agent, scope.session, key),
        ).fetchone()
        if row is None:
            return None
        value, expires_at = row
        if expires_at is not None and expires_at <= time.time():
            if deadline is not None:
                self._set_busy_timeout(conn, deadline)
            conn.execute(
                'DELETE FROM kv WHERE org=? AND space=? AND "user"=? '
                "AND agent=? AND session=? AND key=? AND value=? AND expires_at=?",
                (scope.org, scope.space, scope.user, scope.agent, scope.session,
                 key, value, expires_at),
            )
            return None
        return bytes(value)


# -- 注册到 KvProducer（接口层定义的工厂；实现自注册，新增无需改 producer/build_kernel） -- #


@KvProducer.register("sqlite")
def _build(config):
    from jiuwen_memory.storage.kv import kv_config_source

    return SQLiteKVStore(
        Factory.cfg_get(config, "db_path", "agent_memory.db"),
        config_source=None if config.get("fixed_path", False) else kv_config_source(),
    )
