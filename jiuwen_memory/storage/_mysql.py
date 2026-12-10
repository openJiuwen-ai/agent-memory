# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MySQL-protocol connections, transaction boundaries, schema checks and scope predicates."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from jiuwen_memory.common.errors import (
    AgentMemoryError,
    BackendError,
    HealthCheckError,
    ValidationError,
)
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.type_def import Scope

from ._support import as_bool, scope_dims, wrap_backend

logger = get_logger(__name__)
_SCOPE_COLUMNS = ("scope_org", "scope_space", "scope_user", "scope_agent", "scope_session")
_SCOPE_DIMS = ("org", "space", "user", "agent", "session")
# utf8mb4 下 5 个 scope 维 + id 的复合主键 ≤ 3072 字节：120*4*5 + 165*4 = 3060。
# 主键三合一（唯一性 + 五维点查 + 层级前缀扫描），且表内仅 expires 一个二级索引，
# 胖主键的复制成本有界；120 字符 scope 维覆盖企业邮箱主流长度，超限显式报错。
_BINARY_COLLATIONS = {"mariadb": "utf8mb4_nopad_bin", "mysql": "utf8mb4_0900_bin"}
SCOPE_DIM_MAX_CHARS = 120
ID_MAX_CHARS = 165
DUPLICATE_KEY_ERROR = 1062
UNKNOWN_DATABASE_ERROR = 1049
# 并发首启建表竞态的错误码幂等清单（1050 表已存在 / 1061 索引已存在）。
DDL_RACE_ERRORS = frozenset({1050, 1061})
# 服务器 wait_timeout 杀掉的空闲连接：2006 server gone away / 2013 lost connection /
# 4031 ER_CLIENT_INTERACTION_TIMEOUT（MariaDB 10.5+ 的空闲超时错误码）。
STALE_CONNECTION_ERRORS = frozenset({2006, 2013, 4031})
_UTC_TIME_ZONE = "+00:00"

SCOPE_COLUMN_DEFS = tuple(
    f"{name} VARCHAR({SCOPE_DIM_MAX_CHARS}) NOT NULL DEFAULT ''" for name in _SCOPE_COLUMNS
)
KEY_COLUMN_DEF = f"`key` VARCHAR({ID_MAX_CHARS}) NOT NULL"


# -- DSN / 标识符 / 数值校验 ----------------------------------------------------- #


def quote_identifier(value: str) -> str:
    """SQL 标识符安全引用（反引号；MySQL/MariaDB 标识符上限 64 字符）。"""
    error = "MySQL/MariaDB identifiers must contain 1..64 UTF-8 characters without NUL"
    if not isinstance(value, str):
        raise ValidationError(error)
    if not value or "\0" in value or len(value) > 64:
        raise ValidationError(error)
    return "`" + value.replace("`", "``") + "`"


def positive_int(value: Any, name: str, *, maximum: int | None = None) -> int:
    if isinstance(value, bool):
        raise ValidationError(f"{name} must be a positive integer")
    try:
        result = int(value)
        valid = float(value) == result and result > 0
    except (TypeError, ValueError, OverflowError):
        valid = False
    if not valid or (maximum is not None and result > maximum):
        raise ValidationError(
            f"{name} must be a positive integer" + (f" <= {maximum}" if maximum is not None else "")
        )
    return result


def parse_kv_dsn(dsn: str, *, dialect: str = "mariadb") -> dict[str, Any]:
    """``mysql://user:pass@host:3306/db?charset=utf8mb4`` → PyMySQL 连接参数。

    数据库由 URL 路径指定。查询参数只支持 charset=utf8mb4 与正整数读写超时；
    凭据、目的地址、事务和 TLS 属性各有唯一配置来源。
    """
    if not isinstance(dsn, str) or not dsn.strip():
        raise ValidationError("MySQL/MariaDB requires a non-empty dsn")
    try:
        parts = urlsplit(dsn.strip())
    except ValueError as exc:
        raise ValidationError("Invalid MySQL/MariaDB dsn") from exc
    if dialect == "mysql" and parts.scheme != "mysql":
        raise ValidationError("MySQL dsn must use the mysql:// scheme")
    if parts.scheme not in ("mariadb", "mysql"):
        raise ValidationError(
            f"MySQL/MariaDB dsn must use the mysql:// or mariadb:// scheme, got {parts.scheme!r}"
        )
    if parts.fragment:
        raise ValidationError("MySQL/MariaDB dsn must not include a fragment")
    if not parts.hostname:
        raise ValidationError("MySQL/MariaDB dsn requires a host")
    database = unquote(parts.path.removeprefix("/"))
    if not database:
        raise ValidationError("MySQL/MariaDB dsn requires a database name in the path")
    if "/" in database:
        raise ValidationError("MySQL/MariaDB dsn path must contain a single database name")
    try:
        port = parts.port
    except ValueError as exc:  # 非法端口（如 :notaport）由 urlsplit 抛 ValueError
        raise ValidationError(f"MySQL/MariaDB dsn has an invalid port: {exc}") from exc
    if port == 0:
        raise ValidationError("MySQL/MariaDB dsn port must be positive")
    kwargs: dict[str, Any] = {
        "host": parts.hostname,
        "port": port or 3306,
        "user": unquote(parts.username) if parts.username else "root",
        "password": unquote(parts.password) if parts.password else "",
        "database": database,
    }
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key.lower().startswith("ssl"):
            raise ValidationError("Use ssl_verify / ssl_ca_cert to configure MySQL/MariaDB TLS")
        if key not in {"charset", "read_timeout", "write_timeout"} or key in kwargs:
            raise ValidationError(f"Unsupported or duplicate MySQL/MariaDB dsn parameter: {key!r}")
        if key == "charset":
            if value.lower() != "utf8mb4":
                raise ValidationError("MySQL/MariaDB requires charset=utf8mb4")
            kwargs[key] = "utf8mb4"
        else:
            kwargs[key] = positive_int(value, key)
    return kwargs


def now_sql() -> str:
    return "UNIX_TIMESTAMP(NOW(6)) + 0.0"


def live_clause(column: str = "expires_at") -> str:
    """未过期谓词（NULL=永久视为存活）。"""
    return f"({column} IS NULL OR {column} > {now_sql()})"


def scope_clause(scope: Scope, *, exact: bool) -> tuple[str, list[str]]:
    """编译 scope 谓词；CRUD 用五维精确匹配，检索只约束有效维度。

    MySQL/MariaDB 按字面值存取（不像 openGauss A 兼容把 '' 存为 NULL），无须前缀占位。
    """
    dims = (
        [(dim, getattr(scope, dim)) for dim in _SCOPE_DIMS]
        if exact
        else scope_dims(scope)
    )
    # 维度名 → 物理列名 scope_<dim>；层级检索走复合主键最左前缀。
    return " AND ".join(f"scope_{dim} = %s" for dim, _ in dims), [value for _, value in dims]


def validate_namespace_lengths(scope: Scope, ids: Sequence[str]) -> None:
    """utf8mb4 复合主键宽度上限（铁律 7）：scope 维与 id 超限显式报错。

    该限制只属于 MySQL/MariaDB 后端；错误文案显式指向，避免被误判为产品级约束。
    """
    for dim in _SCOPE_DIMS:
        value = getattr(scope, dim)
        if len(value) > SCOPE_DIM_MAX_CHARS:
            raise ValidationError(
                f"scope {dim} 超出 MySQL/MariaDB 后端主键宽度上限："
                f"{len(value)} > {SCOPE_DIM_MAX_CHARS} 字符"
                "（MySQL/MariaDB 后端有此限制；PostgreSQL/openGauss 后端不受限）"
            )
    for id_ in ids:
        if len(id_) > ID_MAX_CHARS:
            raise ValidationError(
                f"id 超出 MySQL/MariaDB 后端主键宽度上限：{len(id_)} > {ID_MAX_CHARS} 字符"
                "（MySQL/MariaDB 后端有此限制；PostgreSQL/openGauss 后端不受限）"
            )


# -- 错误码工具 ------------------------------------------------------------------- #


def _error_code(exc: Exception) -> int | None:
    """PyMySQL 异常携带 ``args[0]`` 错误码（1062/1049/1213/2006…）；无码返回 None。"""
    args = getattr(exc, "args", ())
    if args and isinstance(args[0], int):
        return args[0]
    return None


def _is_stale_connection_error(exc: Exception) -> bool:
    return _error_code(exc) in STALE_CONNECTION_ERRORS


# -- 连接池与事务 ---------------------------------------------------------------- #


def _close_connection(conn: Any) -> None:
    try:
        conn.close()
    except Exception:
        # Keep driver text and tracebacks out of logs: either may contain connection secrets.
        logger.warning("MySQL/MariaDB connection close failed; session discarded from pool")


class _ConnectionPool:
    """Bounded pool retaining burst capacity; slots reserved before connecting.

    与 ``_opengauss._ConnectionPool`` 同型（借还契约 ``getconn`` / ``putconn`` /
    ``closeall``）；坏连接按 PyMySQL 的 ``conn.open`` 判定，归还时回滚未提交事务。
    借出路径含**空闲探活**：连接空闲超过 ``ping_idle_seconds``（0=每次）先
    ``ping(reconnect=False)``，死连接就地丢弃再取下一个（等价 SQLAlchemy
    ``pool_pre_ping``；服务器 wait_timeout 杀连接不留活口到业务路径）。
    """

    def __init__(
        self,
        minimum: int,
        maximum: int,
        *,
        connect: Callable[[], Any],
        timeout: float,
        ping_idle_seconds: float = 30.0,
    ) -> None:
        self._connect = connect
        self._maximum, self._timeout = maximum, timeout
        self._ping_idle_seconds = max(0.0, float(ping_idle_seconds))
        self._condition = threading.Condition()
        self._idle: list[tuple[Any, float]] = []  # (conn, idle_since monotonic)
        self._borrowed: dict[int, Any] = {}
        self._size = 0
        self._closed = False
        try:
            for _ in range(minimum):
                conn = connect()
                self._idle.append((conn, time.monotonic()))
                self._size += 1
        except BaseException:
            self.closeall()
            raise

    def _healthy(self, conn: Any, idle_since: float) -> bool:
        if not conn.open:
            return False
        if self._ping_idle_seconds <= 0 or time.monotonic() - idle_since > self._ping_idle_seconds:
            try:
                conn.ping(reconnect=False)
            except Exception:
                return False
        return True

    def getconn(self) -> Any:
        deadline = time.monotonic() + self._timeout
        while True:
            candidate: tuple[Any, float] | None = None
            with self._condition:
                while True:
                    if self._closed:
                        raise BackendError("MySQL/MariaDB connection pool is closed")
                    if self._idle:
                        candidate = self._idle.pop()
                        break
                    if self._size < self._maximum:
                        self._size += 1
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise BackendError("MySQL/MariaDB timed out waiting for a connection slot")
                    self._condition.wait(remaining)
            # 慢路径（空闲探活 / 新建连接）一律在池锁外：PyMySQL 建连后 socket 读
            # 无超时，一条被防火墙静默丢弃的连接会让 ping 无限阻塞——持锁执行会
            # 挂起整个池的借还（等价 SQLAlchemy pool_pre_ping 的锁语义）。
            if candidate is not None:
                conn, idle_since = candidate
                healthy = self._healthy(conn, idle_since)
                with self._condition:
                    if not healthy:
                        self._size -= 1
                        self._condition.notify()
                    elif self._closed:
                        self._size -= 1
                        self._condition.notify_all()
                        healthy = False
                    else:
                        self._borrowed[id(conn)] = conn
                        return conn
                _close_connection(conn)
                continue
            try:
                conn = self._connect()
            except BaseException:
                with self._condition:
                    self._size -= 1
                    self._condition.notify()
                raise
            with self._condition:
                closed = self._closed
                if closed:
                    self._size -= 1
                    self._condition.notify_all()
                else:
                    self._borrowed[id(conn)] = conn
            if closed:
                _close_connection(conn)
                raise BackendError("MySQL/MariaDB connection pool is closed")
            return conn

    def putconn(self, conn: Any, close: bool = False) -> None:
        with self._condition:
            if self._borrowed.pop(id(conn), None) is not conn:
                raise BackendError("MySQL/MariaDB connection was not borrowed from this pool")
        discard = close or not conn.open
        if not discard:
            try:
                # 归还前回滚未提交事务；无活动事务时是廉价 no-op。
                conn.rollback()
            except Exception:
                discard = True
        self._release(conn, discard=discard)

    def _release(self, conn: Any, *, discard: bool) -> None:
        with self._condition:
            if not (discard or self._closed):
                self._idle.append((conn, time.monotonic()))
                self._condition.notify()
                return
        _close_connection(conn)
        with self._condition:
            self._size -= 1
            self._condition.notify()

    def closeall(self) -> None:
        with self._condition:
            self._closed = True
            idle, self._idle = self._idle, []
            self._size -= len(idle)
            self._condition.notify_all()
        for conn, _ in idle:
            _close_connection(conn)


@dataclass
class _PoolLease:
    pool: Any
    dsn: str
    active: int = 0
    retired: bool = False


class MySQLStoreBase:
    """Bounded PyMySQL pool with transaction-local state and safe DSN rotation."""

    #: 预存表形状校验的预期列名（information_schema 口径，无反引号）；空 = 不校验。
    EXPECTED_SHAPE_COLUMNS: tuple[str, ...] = ()
    #: 预存表主键的预期列序（有序）；空 = 不校验。唯一性由该主键强制（S06 铁律 2）。
    EXPECTED_PRIMARY_KEY: tuple[str, ...] = ()

    def __init__(
        self,
        *,
        dsn: str,
        table: str,
        pool_min_size: int = 1,
        pool_max_size: int = 8,
        pool_timeout: float = 30,
        connect_timeout: float = 10,
        pool_ping_idle_seconds: float = 30.0,
        auto_create_schema: bool = True,
        ssl_verify: bool = False,
        ssl_ca_cert: str | None = None,
        config_source=None,
        config_namespace: str,
        dialect: str = "mariadb",
    ) -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValidationError("MySQL/MariaDB requires a non-empty dsn")
        verify_tls = as_bool(ssl_verify, default=False)
        if verify_tls and not ssl_ca_cert:
            raise ValidationError("MySQL/MariaDB ssl_verify requires ssl_ca_cert")
        if ssl_ca_cert and not verify_tls:
            raise ValidationError("MySQL/MariaDB ssl_ca_cert requires ssl_verify=true")
        if dialect not in _BINARY_COLLATIONS:
            raise ValidationError("SQL dialect must be mysql or mariadb")
        self._dialect = dialect
        self._collation = _BINARY_COLLATIONS[dialect]
        # database 即 PG 的 schema 位：resource_descriptor 保持 endpoint/database/table 形态。
        self._dsn = dsn
        self._dsn_kwargs = parse_kv_dsn(dsn, dialect=self._dialect)
        self._database = self._dsn_kwargs["database"]
        self._table = table
        self._table_ref = f"{quote_identifier(self._database)}.{quote_identifier(table)}"
        # PyMySQL performs percent interpolation only when execute receives bound arguments.
        self._bound_table_ref = self._table_ref.replace("%", "%%")
        self._pool_min = positive_int(pool_min_size, "pool_min_size")
        self._pool_max = positive_int(pool_max_size, "pool_max_size")
        if self._pool_min > self._pool_max:
            raise ValidationError("pool_min_size must not exceed pool_max_size")
        self._connect_timeout = self._positive_seconds(connect_timeout, "connect_timeout")
        try:
            self._pool_timeout = float(pool_timeout)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValidationError("pool_timeout must be non-negative and finite") from exc
        if (
            isinstance(pool_timeout, bool)
            or not math.isfinite(self._pool_timeout)
            or self._pool_timeout < 0
        ):
            raise ValidationError("pool_timeout must be non-negative and finite")
        if isinstance(pool_ping_idle_seconds, bool):
            raise ValidationError("pool_ping_idle_seconds must be non-negative and finite")
        try:
            self._pool_ping_idle = float(pool_ping_idle_seconds)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValidationError("pool_ping_idle_seconds must be non-negative and finite") from exc
        if not math.isfinite(self._pool_ping_idle) or self._pool_ping_idle < 0:
            raise ValidationError("pool_ping_idle_seconds must be non-negative and finite")
        self._auto_create_schema = as_bool(auto_create_schema, default=True)
        self._ssl_verify = verify_tls
        self._ssl_ca_cert = ssl_ca_cert
        self._config_source, self._config_namespace = config_source, config_namespace
        self._pool_lock = threading.RLock()
        self._pool_init_lock = threading.Lock()
        self._lease: _PoolLease | None = None

    @staticmethod
    def _positive_seconds(value: Any, name: str) -> int:
        if isinstance(value, bool):
            raise ValidationError(f"{name} must be positive and finite")
        try:
            seconds = float(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"{name} must be positive and finite") from exc
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValidationError(f"{name} must be positive and finite")
        return math.ceil(seconds)

    def _resolved_dsn(self) -> str:
        """解析当前生效 dsn；database 必须与构造期一致。

        ``_table_ref`` 在构造期由 fallback dsn 的 library 拼定，语句一律限定
        ``<database>.<table>``；若晚绑定把 dsn 换到**另一个库**，新池连库 B 而
        语句仍指向库 A，写入会静默落到与 ``resource_descriptor`` 描述不符的位置，
        且形状校验核对的是旧库。库名变化属于「改变物理位置」，须重新装配
        （S08：受保护位置变更需重新校验与重装配），故此处显式拒绝。
        """
        from jiuwen_memory.config.binding import resolve_connection_url

        live = resolve_connection_url(
            self._config_source,
            namespace=self._config_namespace,
            field="dsn",
            fallback=self._dsn,
        ) or self._dsn
        live_database = parse_kv_dsn(live, dialect=self._dialect)["database"]
        if live_database != self._database:
            raise ValidationError(
                f"MySQL/MariaDB dsn 的 database 在运行期发生变化（{self._database!r} → "
                f"{live_database!r}）：语句目标与去重身份已绑定构造期库名，换库必须"
                "重新装配实例（不支持靠 dsn 晚绑定跨库迁移）"
            )
        return live

    def _connect_kwargs(self, dsn: str, *, with_database: bool = True) -> dict[str, Any]:
        kwargs = parse_kv_dsn(dsn, dialect=self._dialect)
        if not with_database:
            kwargs.pop("database", None)
        kwargs.setdefault("charset", "utf8mb4")
        kwargs["connect_timeout"] = self._connect_timeout
        kwargs.setdefault("read_timeout", 60)
        kwargs.setdefault("write_timeout", 60)
        kwargs["autocommit"] = False
        kwargs["binary_prefix"] = True
        # NOW() 依赖会话时区，统一钉死 UTC，TTL 语义不随部署时区漂移。
        kwargs["init_command"] = f"SET time_zone = '{_UTC_TIME_ZONE}'"
        if self._ssl_verify:
            # verify-full 等价：校验证书链 + 主机名；缺证书在装配阶段已报错。
            kwargs["ssl_ca"] = self._ssl_ca_cert
            kwargs["ssl_verify_cert"] = True
            kwargs["ssl_verify_identity"] = True
        return kwargs

    def _new_pool(self, dsn: str) -> Any:
        try:
            import pymysql
        except ImportError as exc:
            raise BackendError("PyMySQL client not installed (pip install PyMySQL)") from exc
        from pymysql.constants import CLIENT

        kwargs = self._connect_kwargs(dsn)
        # FOUND_ROWS 让 rowcount 是匹配行数；无此 flag 值未变的条件写
        # 会被误判为不匹配（ConflictError / NotFoundError）。
        kwargs["client_flag"] = CLIENT.FOUND_ROWS
        pool: _ConnectionPool | None = None
        try:
            pool = _ConnectionPool(
                self._pool_min,
                self._pool_max,
                connect=lambda: self._connect(pymysql, kwargs),
                timeout=self._pool_timeout,
                ping_idle_seconds=self._pool_ping_idle,
            )
            conn = pool.getconn()
            try:
                with self._transaction_on(conn) as cursor:
                    if self._auto_create_schema:
                        self._create_schema_idempotent(cursor)
                    else:
                        self._require_existing_table(cursor)
            finally:
                pool.putconn(conn)
        except AgentMemoryError:
            if pool is not None:
                pool.closeall()
            raise
        except BaseException as exc:
            # 含 KeyboardInterrupt：init 中断也必须归还池资源。
            if pool is not None:
                pool.closeall()
            if isinstance(exc, Exception):
                raise BackendError(f"{self._dialect} init: {exc}") from exc
            raise
        return pool

    def _validate_server(self, cursor) -> str:
        """Identify the connected server before running database or table DDL."""
        cursor.execute(
            "SELECT VERSION(), @@version_comment, @@lower_case_table_names, LOWER(%s), LOWER(%s)",
            (self._database, self._table),
        )
        row = cursor.fetchone()
        if not row:
            raise ValidationError("Database server identification is unavailable")
        version, comment, name_mode, lower_database, lower_table = row
        version, comment = version.lower(), comment.lower()
        if self._dialect == "mariadb":
            matches = "mariadb" in f"{version} {comment}"
        else:
            matches = (
                version.startswith("8.4.") and "mariadb" not in version
                and comment.startswith(("mysql community server", "mysql enterprise server"))
            )
        if not matches:
            raise ValidationError(f"Connected server does not match the {self._dialect} target")
        if name_mode and (self._database, self._table) != (lower_database, lower_table):
            raise ValidationError(
                f"lower_case_table_names={name_mode}: configure database {lower_database!r} "
                f"and table {lower_table!r} to identify this resource consistently"
            )
        return version

    def _open_session(self, driver: Any, options: dict[str, Any]) -> Any:
        conn = driver.connect(**options)
        try:
            with conn.cursor() as cursor:
                if self._ssl_verify:
                    cursor.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'")
                    row = cursor.fetchone()
                    if not row or not row[1]:
                        raise BackendError("Connection requires a verified TLS session")
                self._validate_server(cursor)
        except BaseException:
            _close_connection(conn)
            raise
        return conn

    def _connect(self, driver: Any, kwargs: dict[str, Any]) -> Any:
        """建连；目标库不存在且 auto_create_schema 时自动建库重试一次。"""
        try:
            return self._open_session(driver, kwargs)
        except Exception as exc:
            if self._auto_create_schema and _error_code(exc) == UNKNOWN_DATABASE_ERROR:
                bootstrap = dict(kwargs)
                bootstrap.pop("database", None)
                conn = self._open_session(driver, bootstrap)
                try:
                    with conn.cursor() as cursor:
                        cursor.execute(
                            "CREATE DATABASE IF NOT EXISTS "
                            + quote_identifier(kwargs["database"])
                            + f" CHARACTER SET utf8mb4 COLLATE {self._collation}"
                        )
                    conn.commit()
                finally:
                    conn.close()
                return self._open_session(driver, kwargs)
            raise

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        """单次事务（不加 wrap_backend：由 :meth:`run_in_transaction` 统一归一）。"""
        lease = self._acquire_lease()
        conn = None
        discard = False
        try:
            conn = lease.pool.getconn()
            with self._transaction_on(conn) as cursor:
                yield cursor
        except Exception as exc:
            discard = _is_stale_connection_error(exc)
            raise
        finally:
            if conn is not None:
                lease.pool.putconn(conn, close=discard or not conn.open)
            # 名额无条件归还（含 getconn 失败路径）：泄漏会让退役池的
            # active==0 永不成立，旧池失去显式关闭时机（openGauss 同型教训）。
            with self._pool_lock:
                lease.active -= 1
                if lease.retired and lease.active == 0:
                    lease.pool.closeall()

    @staticmethod
    def run_in_transaction(
        fn: Callable[[], Any], *, action: str, read_only: bool = False
    ) -> Any:
        """Only replay read-only operations after losing the connection."""
        with wrap_backend(action):
            try:
                return fn()
            except Exception as exc:
                if not _is_stale_connection_error(exc):
                    raise
                if not read_only:
                    raise BackendError(
                        f"{action}: connection lost, write outcome unknown; reconcile before retry"
                    ) from exc
                logger.info("MySQL/MariaDB stale connection; retrying read once: %s", action)
                return fn()

    @staticmethod
    @contextmanager
    def _transaction_on(conn: Any) -> Iterator[Any]:
        cursor = conn.cursor()
        try:
            yield cursor
            conn.commit()
        except BaseException:
            try:
                conn.rollback()
            except Exception:
                logger.warning("MySQL/MariaDB rollback failed; discarding connection")
                _close_connection(conn)
            try:
                cursor.close()
            except Exception:
                logger.warning("MySQL/MariaDB cursor cleanup failed; discarding connection")
                if conn.open:
                    _close_connection(conn)
            raise
        else:
            cursor.close()

    def _create_schema_idempotent(self, cursor) -> None:
        """``IF NOT EXISTS`` 为主、竞态错误码兜底的幂等 DDL。

        多实例并发首启时，两条 ``IF NOT EXISTS`` 之间仍可能撞上 1050（表已被并发
        实例建成）/ 1061（索引已存在），按幂等消化；其余错误原样上抛。
        表已存在时先做形状校验：异形表（同名不同用途、或旧 schema）缺失预期列时
        拒绝写入——否则后续索引 DDL 会以 1072 之类的隐晦错误崩掉，且写入有损坏风险。
        """
        existed = self._table_exists(cursor)
        if existed:
            self._validate_existing_shape(cursor)
        try:
            self._create_schema_objects(cursor)
        except Exception as exc:
            if _error_code(exc) not in DDL_RACE_ERRORS:
                raise
            # Repeat the idempotent sequence: a competing CREATE TABLE may still be
            # creating its index. A duplicate index name alone does not prove its shape.
            self._create_schema_objects(cursor)
        if not existed:
            self._validate_existing_shape(cursor)

    def _metadata_table(self, alias: str = "") -> tuple[str, tuple[str, ...]]:
        """Match physical names with the server's configured table-name case semantics."""
        prefix = f"{alias}." if alias else ""
        clauses = []
        for column in ("TABLE_SCHEMA", "TABLE_NAME"):
            field = prefix + column
            clauses.append(
                f"(BINARY {field} = BINARY %s OR (@@lower_case_table_names <> 0 "
                f"AND BINARY LOWER({field}) = BINARY LOWER(%s)))"
            )
        return " AND ".join(clauses), (self._database, self._database, self._table, self._table)

    def _validate_existing_shape(self, cursor) -> None:
        if not self.EXPECTED_SHAPE_COLUMNS:
            return
        table, names = self._metadata_table()
        cursor.execute(
            "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
            f"WHERE {table}", names,
        )
        present = {str(row[0]) for row in cursor.fetchall()}
        missing = [name for name in self.EXPECTED_SHAPE_COLUMNS if name not in present]
        if missing:
            raise ValidationError(
                f"MySQL/MariaDB 表 {self._database}.{self._table} 已存在但缺少预期列 {missing}；"
                "拒绝写入以防数据损坏——请更换 table 名或人工处理该表"
            )
        self._validate_primary_key(cursor)
        cursor.execute(
            "SELECT ENGINE FROM information_schema.TABLES "
            f"WHERE {table}", names,
        )
        row = cursor.fetchone()
        if not row or row[0] != "InnoDB":
            raise ValidationError("MySQL/MariaDB requires an InnoDB table for atomic writes")

    def _validate_primary_key(self, cursor) -> None:
        """预存表主键必须与预期完全一致。

        仅查列名不够：一张「列齐但无主键」的表会让 (scope, id) 唯一性静默失效——
        同一 key 可插多行、``create_if_absent`` 假成功，直接违反 S06 铁律 2；
        含自增代理主键的运维建表是常见错误形态。因此按 ``STATISTICS`` 的
        ``SEQ_IN_INDEX`` 取主键列序逐位比对，缺主键或列序不符一律拒绝。
        """
        if not self.EXPECTED_PRIMARY_KEY:
            return
        table, names = self._metadata_table("s")
        cursor.execute(
            "SELECT s.COLUMN_NAME, s.SUB_PART, c.COLLATION_NAME, c.DATA_TYPE, "
            "c.CHARACTER_MAXIMUM_LENGTH FROM information_schema.STATISTICS AS s "
            "JOIN information_schema.COLUMNS AS c ON BINARY c.TABLE_SCHEMA = BINARY s.TABLE_SCHEMA "
            "AND BINARY c.TABLE_NAME = BINARY s.TABLE_NAME AND c.COLUMN_NAME = s.COLUMN_NAME "
            f"WHERE {table} AND s.INDEX_NAME = 'PRIMARY' ORDER BY s.SEQ_IN_INDEX",
            names,
        )
        rows = cursor.fetchall()
        if tuple(row[0] for row in rows) != self.EXPECTED_PRIMARY_KEY:
            raise ValidationError(
                f"MySQL/MariaDB 表 {self._database}.{self._table} 的主键必须为 "
                f"{self.EXPECTED_PRIMARY_KEY}"
            )
        for name, prefix, collation, data_type, width in rows:
            expected_width = SCOPE_DIM_MAX_CHARS if name in _SCOPE_COLUMNS else ID_MAX_CHARS
            if (prefix, collation, data_type, width) != (
                None, self._collation, "varchar", expected_width
            ):
                raise ValidationError(
                    f"MySQL/MariaDB 主键列 {name!r} 必须完整索引 VARCHAR({expected_width}) "
                    f"COLLATE {self._collation}，以保持 scope 与 id 的精确匹配"
                )

    def _validate_unique_indexes(self, cursor) -> None:
        table, names = self._metadata_table()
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
                    f"{self._dialect} unique index {index!r} must include the full scope and key"
                )

    def _acquire_lease(self) -> _PoolLease:
        with self._pool_lock:
            dsn = self._resolved_dsn()
            if self._lease is not None and self._lease.dsn == dsn:
                self._lease.active += 1
                return self._lease
        # Serialize initialization only; returning active sessions never waits for connect/DDL.
        with self._pool_init_lock:
            with self._pool_lock:
                dsn = self._resolved_dsn()
                if self._lease is not None and self._lease.dsn == dsn:
                    self._lease.active += 1
                    return self._lease
            fresh = _PoolLease(self._new_pool(dsn), dsn)
            with self._pool_lock:
                self._retire_pool()
                self._lease = fresh
                fresh.active += 1
            return fresh

    def _retire_pool(self) -> None:
        if self._lease is not None:
            self._lease.retired = True
            if self._lease.active == 0:
                self._lease.pool.closeall()
            self._lease = None

    def close(self) -> None:
        with self._pool_init_lock:
            with self._pool_lock:
                self._retire_pool()

    def connection_budget(self) -> int:
        return self._pool_max

    def resource_descriptor(self) -> str:
        return self._describe_dsn(self._resolved_dsn())

    def _describe_dsn(self, dsn: str) -> str:
        kwargs = parse_kv_dsn(dsn, dialect=self._dialect)
        host = kwargs["host"]
        endpoint = f"[{host}]" if ":" in host else host
        database = quote(self._database, safe="")
        table = quote(self._table, safe="")
        return f"{endpoint}:{kwargs['port']}/{database}/{table}"

    def health(self) -> None:
        """Verify the bound table and read access to its required columns."""
        columns = ", ".join(map(quote_identifier, self.EXPECTED_SHAPE_COLUMNS)) or "*"
        try:
            with self.transaction() as cursor:
                cursor.execute(f"SELECT {columns} FROM {self._table_ref} LIMIT 0")
        except ValidationError:
            raise  # Configuration and pre-provisioned schema errors remain actionable.
        except Exception as exc:
            message = f"{self._dialect} health check failed: {type(exc).__name__}"
            raise HealthCheckError(message) from exc

    # -- schema 工具 ---------------------------------------------------------------- #

    def _create_schema_objects(self, cursor) -> None:
        raise NotImplementedError

    def _require_existing_table(self, cursor) -> None:
        """auto_create_schema=false 时对预建表的校验；子类可加列级检查。"""
        self._require_table(cursor)
        self._validate_existing_shape(cursor)

    def _require_table(self, cursor) -> None:
        if not self._table_exists(cursor):
            raise ValidationError(
                f"MySQL/MariaDB 表不存在：{self._database}.{self._table}；"
                "请预建或启用 auto_create_schema"
            )

    def _table_exists(self, cursor) -> bool:
        table, names = self._metadata_table()
        cursor.execute(
            "SELECT TABLE_NAME FROM information_schema.TABLES "
            f"WHERE {table} AND TABLE_TYPE IN ('BASE TABLE', 'VIEW')", names,
        )
        return cursor.fetchone() is not None
