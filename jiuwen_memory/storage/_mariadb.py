# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MariaDB/MySQL SQL backend primitives; no PostgreSQL compatibility assumptions.

驱动为 PyMySQL（MIT，纯 Python，免编译）；Store 接口是同步的，直接用同步客户端，
不经事件循环桥接（与 ``_opengauss.py`` 同型，与 ``_pg.py`` 的 asyncpg 桥接不同）。

方言适配铁律（与 PostgreSQL/openGauss 后端的行为对齐点）：
1. 连接必须带 ``CLIENT.FOUND_ROWS``——否则 ``UPDATE`` 的 ``rowcount`` 是**被改动**
   行数而非被匹配行数，值未变化的条件替换会被误判为「不匹配」；
2. ``INSERT ... ON CONFLICT`` / ``RETURNING`` / ``= ANY`` / 部分索引 / ``bytea``
   均不存在：预检 + 多行语句原子性、``rowcount`` 判定、``IN (...)`` 展开、
   普通索引、``BLOB`` 等价物替代；
3. schema DDL 不用 ``GET_LOCK``（session 级锁引入连接亲和与超时路径）：以
   ``IF NOT EXISTS`` 为主、并发竞态按错误码幂等消化（1050/1061，同型先例见
   agent-runtime 建表竞态清单）；数据路径靠单事务 + 语句级原子性保证——1062
   冲突只回滚当前语句、事务继续可用，insert 的「预检 + 复活」因此在**同一事务**
   内完成（一次提交、不可分割）；
4. metadata 过滤编译为 ``JSON_EXTRACT`` 系列（MariaDB 的 JSON 是 LONGTEXT 别名，
   无 jsonb 运算符），缺失键经 ``COALESCE(..., FALSE)`` 归一为 FALSE（与 PG 的
   三值逻辑对齐）；数值统一经 ``+ 0.0`` 归一为 DOUBLE 再比较（``CAST AS DOUBLE``
   在 10.x 部分小版本不可用，算术归一是全版本安全写法）；
5. 时间取 ``UNIX_TIMESTAMP(NOW(6)) + 0.0``：微秒精度 epoch 秒（TTL 为 float）；
   ``NOW()`` 依赖会话时区，故每条连接建立时统一 ``SET time_zone='+00:00'``，
   消除部署侧时区差异（``UNIX_TIMESTAMP`` 输出为绝对 epoch，语义与时区无关）；
6. TLS 只认 ``ssl_verify`` / ``ssl_ca_cert`` 装配参数；连接串里的 ``ssl_*`` 查询
   参数一律拒绝（PyMySQL 无 URL 自理通道，静默丢弃比拒绝更危险）；
7. 标识符限制：库/表名 ≤ 64 字符，一律反引号引用（MariaDB ``sql_mode=ORACLE``
   等模式下保留字更多，裸标识符会 1064）；五维 scope 与 id 列宽受 utf8mb4 复合
   主键 3072 字节上限约束（scope 维 120 字符、id/key 165 字符，合计 3060 字节），
   超限在写入路径显式报 ``ValidationError``，不做静默截断（PG 后端无此限制）；
8. DSN 的 database（即 PG 的 schema 位）必须存在——连接目标库不存在且
   ``auto_create_schema=true`` 时自动建库重试一次；
9. 陈旧连接自愈：服务器侧 ``wait_timeout`` 杀掉的空闲连接以 2006/2013/4031 报
   错，数据路径统一捕获后丢弃连接并**重试一次**（所有操作在操作级幂等，复活路径
   的 INSERT+条件 UPDATE 重放同样安全）；借出侧配合「空闲超阈值先 ping」探活
   （等价 SQLAlchemy ``pool_pre_ping``，成本只在长闲置后发生）。
"""

from __future__ import annotations

import json
import math
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from jiuwen_memory.common.errors import (
    AgentMemoryError,
    BackendError,
    HealthCheckError,
    ValidationError,
)
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.type_def import (
    FilterClause,
    FilterExpr,
    FilterGroup,
    FilterLogic,
    FilterOp,
    Scope,
    normalize,
)

from ._support import as_bool, sanitize_resource_id, scope_dims, wrap_backend

logger = get_logger(__name__)
_SCOPE_COLUMNS = ("scope_org", "scope_space", "scope_user", "scope_agent", "scope_session")
_SCOPE_DIMS = ("org", "space", "user", "agent", "session")
_RANGE_OPS = {FilterOp.GT: ">", FilterOp.GTE: ">=", FilterOp.LT: "<", FilterOp.LTE: "<="}
# utf8mb4 下 5 个 scope 维 + id 的复合主键 ≤ 3072 字节：120*4*5 + 165*4 = 3060。
# 主键三合一（唯一性 + 五维点查 + 层级前缀扫描），且表内仅 expires 一个二级索引，
# 胖主键的复制成本有界；120 字符 scope 维覆盖企业邮箱主流长度，超限显式报错。
SCOPE_DIM_MAX_CHARS = 120
ID_MAX_CHARS = 165
DUPLICATE_KEY_ERROR = 1062
UNKNOWN_DATABASE_ERROR = 1049
# 并发首启建表竞态的错误码幂等清单（1050 表已存在 / 1061 索引已存在）。
DDL_RACE_ERRORS = frozenset({1050, 1061})
# 服务器 wait_timeout 杀掉的空闲连接：2006 server gone away / 2013 lost connection /
# 4031 ER_CLIENT_INTERACTION_TIMEOUT（MariaDB 10.5+ 的空闲超时错误码）。
STALE_CONNECTION_ERRORS = frozenset({2006, 2013, 4031})
_NUMERIC_JSON_TYPES = ("INTEGER", "UNSIGNED", "DOUBLE", "SHORT")
_UTC_TIME_ZONE = "+00:00"

SCOPE_COLUMN_DEFS = tuple(
    f"{name} VARCHAR({SCOPE_DIM_MAX_CHARS}) NOT NULL DEFAULT ''" for name in _SCOPE_COLUMNS
)
ID_COLUMN_DEF = f"id VARCHAR({ID_MAX_CHARS}) NOT NULL"
KEY_COLUMN_DEF = f"`key` VARCHAR({ID_MAX_CHARS}) NOT NULL"


# -- DSN / 标识符 / 数值校验 ----------------------------------------------------- #


def quote_identifier(value: str) -> str:
    """SQL 标识符安全引用（反引号；MariaDB 标识符上限 64 字符）。"""
    error = "MariaDB identifiers must contain 1..64 UTF-8 characters without NUL"
    if not isinstance(value, str):
        raise ValidationError(error)
    if not value or "\0" in value or len(value) > 64:
        raise ValidationError(error)
    return "`" + value.replace("`", "``") + "`"


def json_text(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ValidationError("MariaDB metadata must be finite JSON data") from exc


def json_path(key: str) -> str:
    """metadata 键 → JSON 路径字面量（键内特殊字符一律双引号包裹）。"""
    if not isinstance(key, str) or not key:
        raise ValidationError("metadata filter key must be a non-empty string")
    escaped = key.replace("\\", "\\\\").replace('"', '\\"')
    return f'$."{escaped}"'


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


def parse_mariadb_dsn(dsn: str) -> dict[str, Any]:
    """``mariadb://user:pass@host:3306/db?charset=utf8mb4`` → PyMySQL 连接参数。

    database 必填（即 PG 后端的 schema 位）；``charset`` 与少量布尔参数按类型
    透传，其余查询参数原样透传为 ``pymysql.connect`` 关键字；``connect_timeout``
    不从 DSN 读取（一律由 params.connect_timeout 决定）；``ssl_*`` 一律拒绝
    （铁律 6），TLS 只由 ``ssl_verify`` / ``ssl_ca_cert`` 承载。
    """
    if not isinstance(dsn, str) or not dsn.strip():
        raise ValidationError("MariaDB requires a non-empty dsn")
    parts = urlsplit(dsn.strip())
    if parts.scheme not in ("mariadb", "mysql"):
        raise ValidationError(
            f"MariaDB dsn must use the mariadb:// or mysql:// scheme, got {parts.scheme!r}"
        )
    if not parts.hostname:
        raise ValidationError("MariaDB dsn requires a host")
    database = parts.path.lstrip("/")
    if not database:
        raise ValidationError("MariaDB dsn requires a database name in the path")
    try:
        port = parts.port
    except ValueError as exc:  # 非法端口（如 :notaport）由 urlsplit 抛 ValueError
        raise ValidationError(f"MariaDB dsn has an invalid port: {exc}") from exc
    kwargs: dict[str, Any] = {
        "host": parts.hostname,
        "port": port or 3306,
        "user": unquote(parts.username) if parts.username else "root",
        "password": unquote(parts.password) if parts.password else "",
        "database": unquote(database),
    }
    grouped: dict[str, list[str]] = {}
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        grouped.setdefault(key, []).append(value)
    ssl_conflicts = sorted(key for key in grouped if key.lower().startswith("ssl"))
    if ssl_conflicts:
        raise ValidationError(
            f"MariaDB dsn must not carry TLS query parameters {ssl_conflicts}; "
            "use ssl_verify / ssl_ca_cert params instead"
        )
    for key, values in grouped.items():
        value = values[0]
        if key == "charset":
            kwargs["charset"] = value
        elif key in ("ssl_verify_cert", "ssl_verify_identity", "ssl_disabled"):
            kwargs[key] = as_bool(value, default=False)
        else:
            kwargs[key] = value
    return kwargs


def now_sql() -> str:
    return "UNIX_TIMESTAMP(NOW(6)) + 0.0"


def live_clause(column: str = "expires_at") -> str:
    """未过期谓词（NULL=永久视为存活）。"""
    return f"({column} IS NULL OR {column} > {now_sql()})"


# -- metadata 过滤编译 ----------------------------------------------------------- #


def _scalar_clause(key: str, value: Any) -> tuple[str, list[Any]]:
    """过滤键（metadata JSON 路径）一律作为绑定参数——normalize 后的键可含任意
    字符（引号、反斜杠），内联进 SQL 字面量既会打断语句也构成注入面。"""
    path = json_path(key)
    if isinstance(value, bool):
        # JSON 里的布尔与 1/0 严格区分（同 PG jsonb 的类型化语义）。
        return (
            "(COALESCE(JSON_TYPE(JSON_EXTRACT(metadata, %s)) IN ('BOOLEAN') "
            "AND JSON_EXTRACT(metadata, %s) = %s, FALSE))",
            [path, path, json_text(value)],
        )
    if isinstance(value, str):
        return (
            "(COALESCE(JSON_TYPE(JSON_EXTRACT(metadata, %s)) IN ('STRING') "
            "AND JSON_UNQUOTE(JSON_EXTRACT(metadata, %s)) = %s, FALSE))",
            [path, path, value],
        )
    if isinstance(value, (int, float)):
        return (
            "(COALESCE(JSON_TYPE(JSON_EXTRACT(metadata, %s)) IN ("
            + ", ".join(f"'{t}'" for t in _NUMERIC_JSON_TYPES)
            + ") AND (JSON_EXTRACT(metadata, %s) + 0.0) = %s, FALSE))",
            [path, path, value],
        )
    raise ValidationError(f"unsupported MariaDB filter literal: {value!r}")


def compile_mariadb_filter(expr: FilterExpr | None) -> tuple[str, list[Any]]:
    """把规范化的 ``FilterExpr`` 编译为参数化 JSON SQL；缺失键统一视为 FALSE。"""
    expr = normalize(expr)
    if expr is None:
        return "", []
    if isinstance(expr, FilterClause):
        key, op, value = expr.field, expr.op, expr.value
        if op in (FilterOp.EQ, FilterOp.NE, FilterOp.IN, FilterOp.NOT_IN):
            values = value if op in (FilterOp.IN, FilterOp.NOT_IN) else [value]
            parts, params = [], []
            for item in values:
                part, part_params = _scalar_clause(key, item)
                parts.append(part)
                params.extend(part_params)
            sql = "(" + " OR ".join(parts) + ")"
            if op in (FilterOp.NE, FilterOp.NOT_IN):
                return f"(NOT COALESCE({sql}, FALSE))", params
            return sql, params
        if op is FilterOp.CONTAINS:
            path = json_path(key)
            return (
                "(COALESCE(JSON_TYPE(JSON_EXTRACT(metadata, %s)) = 'ARRAY' "
                "AND JSON_CONTAINS(JSON_EXTRACT(metadata, %s), %s), FALSE))",
                [path, path, json_text(value)],
            )
        if op in _RANGE_OPS:
            path = json_path(key)
            return (
                "(COALESCE(JSON_TYPE(JSON_EXTRACT(metadata, %s)) IN ("
                + ", ".join(f"'{t}'" for t in _NUMERIC_JSON_TYPES)
                + ") AND (JSON_EXTRACT(metadata, %s) + 0.0) "
                + f"{_RANGE_OPS[op]} %s, FALSE))",
                [path, path, value],
            )
        raise ValidationError(f"unsupported MariaDB filter operator: {op}")
    if not isinstance(expr, FilterGroup):
        raise ValidationError("invalid MariaDB filter expression")
    children = [compile_mariadb_filter(child) for child in expr.children]
    params = [v for _, values in children for v in values]
    if expr.logic is FilterLogic.NOT:
        return f"(NOT COALESCE({children[0][0]}, FALSE))", params
    separator = " AND " if expr.logic is FilterLogic.AND else " OR "
    return "(" + separator.join(sql for sql, _ in children) + ")", params


def scope_clause(scope: Scope, *, exact: bool) -> tuple[str, list[str]]:
    """编译 scope 谓词；CRUD 用五维精确匹配，检索只约束有效维度。

    MariaDB 按字面值存取（不像 openGauss A 兼容把 '' 存为 NULL），无须前缀占位。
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

    该限制只属于 MariaDB 后端；错误文案显式指向，避免被误判为产品级约束。
    """
    for dim in _SCOPE_DIMS:
        value = getattr(scope, dim)
        if len(value) > SCOPE_DIM_MAX_CHARS:
            raise ValidationError(
                f"scope {dim} 超出 MariaDB 后端主键宽度上限："
                f"{len(value)} > {SCOPE_DIM_MAX_CHARS} 字符"
                "（仅 MariaDB 后端有此限制；PostgreSQL/openGauss 后端不受限）"
            )
    for id_ in ids:
        if len(id_) > ID_MAX_CHARS:
            raise ValidationError(
                f"id 超出 MariaDB 后端主键宽度上限：{len(id_)} > {ID_MAX_CHARS} 字符"
                "（仅 MariaDB 后端有此限制；PostgreSQL/openGauss 后端不受限）"
            )


def _search_where(scope: Scope, filters: FilterExpr | None) -> tuple[str, list[Any]]:
    scope_sql, scope_params = scope_clause(scope, exact=False)
    filter_sql, filter_params = compile_mariadb_filter(filters)
    return " AND ".join(p for p in (scope_sql, filter_sql) if p) or "TRUE", [
        *scope_params,
        *filter_params,
    ]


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
        logger.warning("MariaDB connection close failed; session discarded from pool")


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
                        raise BackendError("MariaDB connection pool is closed")
                    if self._idle:
                        candidate = self._idle.pop()
                        break
                    if self._size < self._maximum:
                        self._size += 1
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise BackendError("MariaDB timed out waiting for a connection slot")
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
                raise BackendError("MariaDB connection pool is closed")
            return conn

    def putconn(self, conn: Any, close: bool = False) -> None:
        with self._condition:
            if self._borrowed.pop(id(conn), None) is not conn:
                raise BackendError("MariaDB connection was not borrowed from this pool")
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


class MariaDBStoreBase:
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
        config_namespace: str = "vector_store",
    ) -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValidationError("MariaDB requires a non-empty dsn")
        if as_bool(ssl_verify, default=False) and not ssl_ca_cert:
            raise ValidationError("MariaDB ssl_verify requires ssl_ca_cert")
        # database 即 PG 的 schema 位：resource_descriptor 保持 endpoint/database/table 形态。
        self._dsn = dsn
        self._dsn_kwargs = parse_mariadb_dsn(dsn)
        self._database = self._dsn_kwargs["database"]
        self._table = table
        self._table_ref = f"{quote_identifier(self._database)}.{quote_identifier(table)}"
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
        try:
            self._pool_ping_idle = float(pool_ping_idle_seconds)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValidationError("pool_ping_idle_seconds must be non-negative and finite") from exc
        if not math.isfinite(self._pool_ping_idle) or self._pool_ping_idle < 0:
            raise ValidationError("pool_ping_idle_seconds must be non-negative and finite")
        self._auto_create_schema = as_bool(auto_create_schema, default=True)
        self._ssl_verify = as_bool(ssl_verify, default=False)
        self._ssl_ca_cert = ssl_ca_cert
        self._config_source, self._config_namespace = config_source, config_namespace
        self._pool_lock = threading.RLock()
        self._pool_init_lock = threading.Lock()
        self._lease: _PoolLease | None = None

    @staticmethod
    def _positive_seconds(value: Any, name: str) -> int:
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
        live_database = parse_mariadb_dsn(live)["database"]
        if live_database != self._database:
            raise ValidationError(
                f"MariaDB dsn 的 database 在运行期发生变化（{self._database!r} → "
                f"{live_database!r}）：语句目标与去重身份已绑定构造期库名，换库必须"
                "重新装配实例（不支持靠 dsn 晚绑定跨库迁移）"
            )
        return live

    def _connect_kwargs(self, dsn: str, *, with_database: bool = True) -> dict[str, Any]:
        kwargs = parse_mariadb_dsn(dsn)
        if not with_database:
            kwargs.pop("database", None)
        kwargs.setdefault("charset", "utf8mb4")
        kwargs["connect_timeout"] = self._connect_timeout
        kwargs["autocommit"] = False
        # 铁律 5：NOW() 依赖会话时区，统一钉死 UTC，TTL 语义不随部署时区漂移。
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
        # 铁律 1：FOUND_ROWS 让 rowcount 是匹配行数；无此 flag 值未变的条件写
        # 会被误判为不匹配（ConflictError / NotFoundError）。
        kwargs["client_flag"] = CLIENT.FOUND_ROWS
        pool: _ConnectionPool | None = None
        try:
            pool = _ConnectionPool(
                self._pool_min,
                self._pool_max,
                connect=lambda: self._connect(pymysql, CLIENT, kwargs),
                timeout=self._pool_timeout,
                ping_idle_seconds=self._pool_ping_idle,
            )
            conn = pool.getconn()
            try:
                conn.autocommit = False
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
                raise BackendError(f"mariadb init: {exc}") from exc
            raise
        return pool

    def _connect(self, pymysql: Any, client: Any, kwargs: dict[str, Any]) -> Any:
        """建连；目标库不存在且 auto_create_schema 时自动建库重试一次。"""
        try:
            return pymysql.connect(**kwargs)
        except Exception as exc:
            if self._auto_create_schema and _error_code(exc) == UNKNOWN_DATABASE_ERROR:
                bootstrap = dict(kwargs)
                bootstrap.pop("database", None)
                conn = pymysql.connect(**bootstrap)
                try:
                    with conn.cursor() as cursor:
                        cursor.execute(
                            "CREATE DATABASE IF NOT EXISTS "
                            + quote_identifier(kwargs["database"])
                            + " CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"
                        )
                    conn.commit()
                finally:
                    conn.close()
                return pymysql.connect(**kwargs)
            raise

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        """单次事务（不加 wrap_backend：由 :meth:`run_in_transaction` 统一归一）。"""
        lease = self._acquire_lease()
        conn = None
        try:
            conn = lease.pool.getconn()
            conn.autocommit = False
            with self._transaction_on(conn) as cursor:
                yield cursor
        finally:
            if conn is not None:
                lease.pool.putconn(conn, close=not conn.open)
            # 名额无条件归还（含 getconn 失败路径）：泄漏会让退役池的
            # active==0 永不成立，旧池失去显式关闭时机（openGauss 同型教训）。
            with self._pool_lock:
                lease.active -= 1
                if lease.retired and lease.active == 0:
                    lease.pool.closeall()

    def run_in_transaction(self, fn: Callable[[Any], Any], *, action: str) -> Any:
        """数据路径统一入口：异常归一 BackendError + 陈旧连接自愈重试一次。

        ``fn`` 接收 cursor 并自带事务边界（内部使用 :meth:`transaction`）；
        重放整个 ``fn`` 是安全的——所有数据操作在**操作级**幂等（含 insert 的
        INSERT+条件 UPDATE 复活路径：重放时 INSERT 再次 1062，UPDATE 原语重放）。
        """
        with wrap_backend(action):
            try:
                return fn()
            except Exception as exc:
                if not _is_stale_connection_error(exc):
                    raise
                logger.info("MariaDB stale connection; retrying once: %s", action)
                return fn()

    @contextmanager
    def _transaction_on(self, conn: Any) -> Iterator[Any]:
        cursor = conn.cursor()
        try:
            yield cursor
            conn.commit()
        except BaseException:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cursor.close()

    def _create_schema_idempotent(self, cursor) -> None:
        """``IF NOT EXISTS`` 为主、竞态错误码兜底的幂等 DDL。

        多实例并发首启时，两条 ``IF NOT EXISTS`` 之间仍可能撞上 1050（表已被并发
        实例建成）/ 1061（索引已存在），按幂等消化；其余错误原样上抛。
        表已存在时先做形状校验：异形表（同名不同用途、或旧 schema）缺失预期列时
        拒绝写入——否则后续索引 DDL 会以 1072 之类的隐晦错误崩掉，且写入有损坏风险。
        """
        if self._table_exists(cursor):
            self._validate_existing_shape(cursor)
        try:
            self._create_schema_objects(cursor)
        except Exception as exc:
            if _error_code(exc) not in DDL_RACE_ERRORS:
                raise
            logger.info("MariaDB schema DDL race resolved idempotently: %s", exc)

    def _validate_existing_shape(self, cursor) -> None:
        if not self.EXPECTED_SHAPE_COLUMNS:
            return
        cursor.execute(
            "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
            (self._database, self._table),
        )
        present = {str(row[0]) for row in cursor.fetchall()}
        missing = [name for name in self.EXPECTED_SHAPE_COLUMNS if name not in present]
        if missing:
            raise ValidationError(
                f"MariaDB 表 {self._database}.{self._table} 已存在但缺少预期列 {missing}；"
                "拒绝写入以防数据损坏——请更换 table 名或人工处理该表"
            )
        self._validate_primary_key(cursor)
        self._validate_collation(cursor)

    def _validate_primary_key(self, cursor) -> None:
        """预存表主键必须与预期完全一致。

        仅查列名不够：一张「列齐但无主键」的表会让 (scope, id) 唯一性静默失效——
        同一 key 可插多行、``create_if_absent`` 假成功，直接违反 S06 铁律 2；
        含自增代理主键的运维建表是常见错误形态。因此按 ``STATISTICS`` 的
        ``SEQ_IN_INDEX`` 取主键列序逐位比对，缺主键或列序不符一律拒绝。
        """
        if not self.EXPECTED_PRIMARY_KEY:
            return
        cursor.execute(
            "SELECT COLUMN_NAME FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND INDEX_NAME = 'PRIMARY' "
            "ORDER BY SEQ_IN_INDEX",
            (self._database, self._table),
        )
        actual = tuple(str(row[0]) for row in cursor.fetchall())
        if actual != self.EXPECTED_PRIMARY_KEY:
            raise ValidationError(
                f"MariaDB 表 {self._database}.{self._table} 的主键 {list(actual)} "
                f"与预期 {list(self.EXPECTED_PRIMARY_KEY)} 不一致；"
                "无主键或代理主键会让 (scope, id) 唯一性静默失效，拒绝写入——"
                "请更换 table 名或人工修正该表"
            )

    def _validate_collation(self, cursor) -> None:
        """表 collation 必须大小写敏感（utf8mb4_bin）。

        默认 ``utf8mb4_general_ci`` 大小写不敏感，会让 ``key``/scope 等值在同表内
        把 ``K`` 与 ``k`` 视作同一个键，破坏跨后端一致的键语义。
        """
        cursor.execute(
            "SELECT TABLE_COLLATION FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
            (self._database, self._table),
        )
        row = cursor.fetchone()
        collation = str(row[0]) if row and row[0] is not None else ""
        if collation and not collation.lower().endswith("_bin"):
            raise ValidationError(
                f"MariaDB 表 {self._database}.{self._table} 的 collation {collation!r} "
                "不是大小写敏感（_bin）；会让键等值把大小写视为相同，拒绝写入——"
                "请改用 utf8mb4_bin 重建该表或更换 table 名"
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
        return f"{sanitize_resource_id(self._resolved_dsn())}/{self._database}/{self._table}"

    def health(self) -> None:
        """探活走 COM_PING 轻路径，不为健康检查开事务；一切失败统一 HealthCheckError
        （与 PG / openGauss 后端同口径，调用方按同一异常类型处理探活失败）。"""
        lease = self._acquire_lease()
        conn = None
        try:
            conn = lease.pool.getconn()
            conn.ping(reconnect=False)
        except Exception as exc:
            if isinstance(exc, KeyboardInterrupt):
                raise
            raise HealthCheckError(f"MariaDB health check failed: {type(exc).__name__}") from exc
        finally:
            if conn is not None:
                lease.pool.putconn(conn, close=not conn.open)
            with self._pool_lock:
                lease.active -= 1
                if lease.retired and lease.active == 0:
                    lease.pool.closeall()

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
                f"MariaDB 表不存在：{self._database}.{self._table}；"
                "请预建或启用 auto_create_schema"
            )

    def _table_exists(self, cursor) -> bool:
        cursor.execute(
            "SELECT TABLE_NAME FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND TABLE_TYPE IN "
            "('BASE TABLE', 'VIEW')",
            (self._database, self._table),
        )
        return cursor.fetchone() is not None

    @staticmethod
    def _raw_version(cursor) -> str:
        cursor.execute("SELECT VERSION()")
        row = cursor.fetchone()
        return str(row[0]) if row else ""

    @staticmethod
    def parse_version(raw: str) -> tuple[int, int, int]:
        """``11.8.2-MariaDB`` → (11, 8, 2)；数值头解析失败报错。"""
        parts = raw.split("-", 1)[0].split(".")
        if len(parts) < 2 or not all(part.isdigit() for part in parts):
            raise ValidationError(f"无法解析 MariaDB 服务器版本：{raw!r}")
        numbers = [int(part) for part in parts[:3]]
        while len(numbers) < 3:
            numbers.append(0)
        return numbers[0], numbers[1], numbers[2]

    @classmethod
    def server_version(cls, cursor) -> tuple[int, int, int]:
        """``VERSION()`` 的数值三元组（非 MariaDB 服务器同样可解析）。"""
        return cls.parse_version(cls._raw_version(cursor))
