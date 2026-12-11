# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""RedisKVStore — 基于 Redis 的 :class:`~storage.kv.KVStore` 实现。

``redis`` 客户端在首次使用时惰性导入与连接，故未安装 ``redis-py`` 或后端未就绪
时，仍可 ``import storage`` 与注册工厂；只有真正访问后端才会触发 ``BackendError``。
``scope`` 入参对 Redis key 做命名空间隔离（``org:space:user:agent:session:<key>``），同一
逻辑 ``key`` 在不同 scope 下互不可见。``ttl`` 为秒（float），``0`` 表示永不过期。

连接串 ``url`` 可经 :class:`~config.config_source.ConfigSource` 晚绑定（key
``kv_store.url``，S08）；URL 变化时丢弃旧客户端并重连。旧库数据不自动迁移。
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from typing import Any, TypeVar
from urllib.parse import unquote_plus

from jiuwen_memory.common.errors import (
    BackendError,
    ConflictError,
    HealthCheckError,
    NotFoundError,
    ValidationError,
)
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.redis_compat import (
    backoff_delay,
    eval_or_watch,
    execute_watched,
    parse_lua_mode,
    watch_cas,
    watched_pipeline,
)
from jiuwen_memory.common.type_def import MEMORY_KEY_PREFIX, FilterExpr, Scope
from jiuwen_memory.storage.kv import KvProducer
from jiuwen_memory.storage.migration import MigrationRecord, opaque_location

from .._support import (
    read_ssl_config,
    reject_url_tls_params,
    require_tls_scheme,
    scope_segments,
    wrap_backend,
)
from ..base import StoreType
from ..capability import StoreCapability
from ..kv import ConditionalKV, KVStore
from ..types import KVMemoryListResult
from .memory_list import list_memory_entries
from .redis_space_cache import RedisSpaceCache, RedisSpaceReader

_WatchResult = TypeVar("_WatchResult")


def _decode_scope_segment(segment: str) -> str:
    return "" if segment == "_" else segment


def _binary_response_url(url: str) -> str:
    """Redis gives URL options precedence over kwargs; KV always reads bytes."""
    location, fragment_separator, fragment = url.partition("#")
    address, _, query = location.partition("?")
    kept = "&".join(
        item for item in query.split("&")
        if unquote_plus(item.partition("=")[0]) != "decode_responses"
    )
    if kept == query:
        return url
    # Preserve unix:/// paths, credentials and escaping of all other options.
    return address + (f"?{kept}" if kept else "") + fragment_separator + fragment


class RedisKVStore(KVStore, ConditionalKV):
    """
    Redis KV 后端；支持构造期 url/host 与运行时 ``kv_store.*`` 晚绑定。

    **部署形态：仅支持单机 / 主从（含 Sentinel 的普通客户端场景）**。客户端固定为
    ``redis.Redis``（单节点）：连到 Redis Cluster 时所有命令都发往同一节点，非该节点
    的 key 会收到 ``MOVED``，因此 Cluster 部署**不被支持**——要支持需要接入
    ``redis.RedisCluster`` 客户端并补真实集群集成测试，目前没有实现，也不宣称支持。

    同时实现 :class:`~storage.kv.ConditionalKV`：``SET NX`` 原子创建、Lua 脚本
    （默认）或 WATCH/MULTI/EXEC 事务完成整值比较后再替换 / 删除（保留原 TTL）、
    逐 key ``GET`` 的部分读、``TIME`` 存储侧时间。

    条件写的无 Lua 路径：``redis_lua=off`` 时不发任何
    EVAL/EVALSHA/SCRIPT 命令；``redis_lua=on`` 且服务端禁脚本时经
    :mod:`jiuwen_memory.common.redis_compat` 惰性降级（client 级 memo）。条件不匹配按接口返回，
    连续事务竞争或连接故障抛出 BackendError。
    """

    def __init__(
        self,
        *,
        url: str | None = None,
        host: str = "localhost",
        port: int = 6379,
        db: int = 0,
        password: str | None = None,
        config_source=None,
        config_namespace: str = "kv_store",
        space_query_index: bool = True,
        space_query_batch_size: int = 1000,
        redis_lua: bool | str = True,
        **options: Any,
    ) -> None:
        # 构造期字段为 ConfigSource 缺失时的回落
        self._fallback_url = url
        self._fallback_host = host
        self._fallback_port = int(port)
        self._fallback_db = int(db)
        self._fallback_password = password
        self._config_source = config_source
        self._config_namespace = config_namespace
        # url 分支走 from_url，不读 host 指纹，故 options 需单独留一份透传（见 client）。
        if not isinstance(space_query_index, bool):
            raise ValidationError("space_query_index must be a boolean")
        if (isinstance(space_query_batch_size, bool) or not isinstance(space_query_batch_size, int)
                or not 1 <= space_query_batch_size <= 10000):
            raise ValidationError("space_query_batch_size must be between 1 and 10000")
        self._space_cache = (
            RedisSpaceCache(lambda: self.client, space_query_batch_size)
            if space_query_index else None
        )
        self._space_reader = RedisSpaceReader(
            lambda: self.client, space_query_batch_size, self._space_cache
        )
        self._options = dict(options)
        self._bound_client: tuple[tuple, Any] | None = None
        # False：条件写走无脚本路径；True：eval 优先 + 惰性降级
        self._lua_enabled = parse_lua_mode(redis_lua)

    @property
    def client(self) -> Any:
        """惰性创建 Redis 客户端（``decode_responses=False``，值以 bytes 收发）。

        ``kv_store.url`` 或 ``host``/``port``/``db``/``password`` 经 ConfigSource
        晚绑定；指纹变化时重建客户端。
        """
        key, options = self._client_settings()
        bound = self._bound_client
        if bound is not None and bound[0] == key:
            return bound[1]
        try:
            import redis
        except ImportError as exc:  # 依赖缺失归一为后端不可用
            raise BackendError(
                "redis client not installed (pip install redis)"
            ) from exc
        with wrap_backend("redis connect"):
            if key[0] == "url":
                client = redis.Redis.from_url(
                    _binary_response_url(key[1]), decode_responses=False, **options
                )
            else:
                client = redis.Redis(decode_responses=False, **options)
        self._bound_client = (key, client)
        return client

    @staticmethod
    def _namespaced(scope: Scope, key: str) -> str:
        return ":".join((*scope_segments(scope), key))

    @staticmethod
    def _px(ttl: float) -> int | None:
        return int(ttl * 1000) if ttl and ttl > 0 else None

    def store_type(self) -> StoreType:
        """返回存储类型 ``KV``。"""
        return StoreType.KV

    def capabilities(self) -> frozenset[StoreCapability]:
        return frozenset(
            {StoreCapability.CONDITIONAL_KV, StoreCapability.RESOURCE_DESCRIPTOR}
        )

    def migration_identity(self) -> object:
        key, _ = self._client_settings()
        return opaque_location("redis", key)

    def migration_scope_supported(self, scope: Scope) -> bool:
        values = (scope.org, scope.space, scope.user, scope.agent, scope.session)
        return tuple(_decode_scope_segment(part) for part in scope_segments(scope)) == values

    def health(self) -> None:
        """对 Redis 执行 ``PING``；失败抛 :class:`HealthCheckError`。"""
        try:
            ok = self.client.ping()
        except Exception as exc:
            raise HealthCheckError(f"redis ping failed: {exc}") from exc
        if not ok:
            raise HealthCheckError("redis ping returned falsy")

    def space_queries(self) -> RedisSpaceReader:
        return self._space_reader

    def close(self) -> None:
        """Release an owned client; assembly stops readers before closing dependencies."""
        if self._space_cache is not None:
            self._space_cache.close()
        bound = self._bound_client
        if bound is not None:
            with wrap_backend("redis close"):
                bound[1].close()
            self._bound_client = None

    def _observe(self, scope, key, **known):
        if self._space_cache is None:
            return nullcontext()
        return self._space_cache.mutation(self._namespaced, scope, key, **known)

    def insert(self, scope: Scope, key: str, value: bytes, ttl: float = 0.0) -> None:
        """在 ``scope`` 下新建 ``key``；已存在时报冲突。"""
        nk = self._namespaced(scope, key)
        with self._observe(scope, key, create=True, value=value, ttl=ttl):
            with wrap_backend(f"redis insert {key!r}"):
                ok = self.client.set(nk, value, nx=True, px=self._px(ttl))
            if not ok:  # NX 未写入 = 键已存在
                raise ConflictError(entity="key", key=key)

    @staticmethod
    def supports_compare_and_swap() -> bool:
        return True

    def compare_and_swap(self, scope, key, expected, value) -> bool:
        script = """
        local current = redis.call('GET', KEYS[1])
        if ARGV[1] == 'absent' then
            if current then return 0 end
        elseif current ~= ARGV[2] then return 0 end
        if ARGV[3] == 'delete' then
            redis.call('DEL', KEYS[1])
        else
            redis.call('SET', KEYS[1], ARGV[4])
        end
        return 1
        """
        name = self._namespaced(scope, key)
        if expected is None and value is None:
            with wrap_backend("redis conditional update"):
                return self.client.get(name) is None
        with self._observe(scope, key), wrap_backend("redis conditional update"):
            client = self.client
            if not self._lua_enabled:
                return self._compare_and_swap_watch(client, name, expected, value)
            return bool(eval_or_watch(
                client,
                lambda: client.eval(
                    script, 1, name,
                    "absent" if expected is None else "present", expected or b"",
                    "delete" if value is None else "write", value or b"",
                ),
                lambda: self._compare_and_swap_watch(client, name, expected, value),
                op="kv compare_and_swap",
            ))

    supports_atomic_batch = True

    def compare_and_swap_many(
        self, writes: list[tuple[Scope, str, bytes | None, bytes]],
    ) -> bool:
        if not writes:
            return True
        script = """
        for i, key in ipairs(KEYS) do
            local offset = (i - 1) * 3
            local current = redis.call('GET', key)
            if ARGV[offset + 1] == 'absent' then
                if current then return 0 end
            elseif current ~= ARGV[offset + 2] then
                return 0
            end
        end
        for i, key in ipairs(KEYS) do
            redis.call('SET', key, ARGV[i * 3])
        end
        return 1
        """
        batch = [(self._namespaced(scope, key), old, new) for scope, key, old, new in writes]
        keys = [key for key, _, _ in batch]

        def eval_batch() -> bool:
            args = [
                item for _, old, new in batch
                for item in ("absent" if old is None else "present", old or b"", new)
            ]
            return bool(client.eval(script, len(keys), *keys, *args))

        def watch_batch() -> bool | None:
            with watched_pipeline(client, *keys) as pipe:
                for key, expected, _ in batch:
                    if pipe.command("GET", key, disable_decoding=True) != expected:
                        return False
                # Commit as a single write so a command error cannot persist half the batch.
                replacements = [item for key, _, new in batch for item in (key, new)]
                result = execute_watched(pipe, "MSET", *replacements)
                return None if result is None else bool(result[0])

        with wrap_backend("redis conditional batch"):
            client = self.client
            if not self._lua_enabled:
                return self._run_watched(watch_batch)
            return eval_or_watch(
                client,
                eval_batch,
                lambda: self._run_watched(watch_batch),
                op="kv compare_and_swap_many",
            )

    def update(self, scope: Scope, key: str, value: bytes, ttl: float = 0.0) -> None:
        """覆写 ``scope`` 下已有 ``key``；不存在时报缺失。"""
        nk = self._namespaced(scope, key)
        with self._observe(scope, key, value=value, ttl=ttl):
            with wrap_backend(f"redis update {key!r}"):
                ok = self.client.set(nk, value, xx=True, px=self._px(ttl))
            if not ok:  # XX 未写入 = 键不存在
                raise NotFoundError(entity="key", key=key)

    def delete(self, scope: Scope, key: str) -> None:
        """删除 ``scope`` 下的 ``key``（幂等）。"""
        with self._observe(scope, key, delete=True), wrap_backend(f"redis delete {key!r}"):
            self.client.delete(self._namespaced(scope, key))  # 幂等

    def migration_scan_supported(self) -> bool:
        return True

    def migration_read(self, scope: Scope, key: str, *, max_value_bytes: int) -> bytes | None:
        script = """
        if redis.call('STRLEN',KEYS[1])>tonumber(ARGV[1]) then return {false,1} end
        return {redis.call('GET',KEYS[1]),0}
        """
        name = self._namespaced(scope, key)
        with wrap_backend("redis bounded migration read"):
            client = self.client
            if not self._lua_enabled:
                value, oversized = self._migration_read_watch(client, name, max_value_bytes)
            else:
                value, oversized = eval_or_watch(
                    client,
                    lambda: client.eval(script, 1, name, max_value_bytes),
                    lambda: self._migration_read_watch(client, name, max_value_bytes),
                    op="kv migration_read",
                )
        if oversized:
            return None
        if value is None:
            raise NotFoundError("kv", key)
        return bytes(value)

    def migration_records(
        self, scope: Scope, *, after: str = "", max_value_bytes: int = 134217728
    ) -> Iterator[MigrationRecord]:
        namespace = ":".join(scope_segments(scope)) + ":"
        prefix = namespace + MEMORY_KEY_PREFIX
        state = json.loads(after) if after else {"scan": 0, "pending": []}
        scan, pending = state["scan"], state["pending"]
        if type(scan) is not int or scan < 0:
            raise ValidationError("invalid migration cursor")
        if not isinstance(pending, list):
            raise ValidationError("invalid migration cursor")
        if any(not isinstance(key, str) or not key.startswith(prefix) for key in pending):
            raise ValidationError("invalid migration cursor")
        initial = not after
        pattern = re.sub(r"([\\*?\[\]])", r"\\\1", prefix) + "*"
        while pending or initial or scan:
            if not pending:
                with wrap_backend("redis bounded migration scan"):
                    scan, keys = self.client.scan(cursor=scan, match=pattern, count=64)
                pending = [key.decode() if isinstance(key, bytes) else key for key in keys]
                initial = False
                continue
            key, *pending = pending
            if not key.startswith(prefix):
                raise ValidationError("migration cursor differs from physical Scope")
            cursor = json.dumps({"scan": int(scan), "pending": pending}, separators=(",", ":"))
            logical = key[len(namespace):]
            try:
                value = self.migration_read(scope, logical, max_value_bytes=max_value_bytes)
            except NotFoundError:
                continue
            yield MigrationRecord(logical, value, cursor)

    def compare_exchange(
        self, scope: Scope, key: str, expected: bytes, replacement: bytes | None
    ) -> bool:
        name = self._namespaced(scope, key)
        with self._observe(scope, key), wrap_backend("redis compare_exchange"):
            return self._compare_exchange(name, expected, replacement)

    def get(self, scope: Scope, key: str) -> bytes:
        """读取 ``scope`` 下 ``key`` 的值；不存在时报缺失。"""
        with wrap_backend(f"redis get {key!r}"):
            value = self.client.get(self._namespaced(scope, key))
        if value is None:
            raise NotFoundError(entity="key", key=key)
        return value

    def mget(self, scope: Scope, keys: list[str]) -> list[bytes]:
        """批量读取 ``scope`` 下多个 ``key``；返回与 ``keys`` 下标一一对应。"""
        # 原生 MGET 一次往返召回，返回与 keys 下标一一对应；天然支持重复 key。
        # 缺失位 redis 返回 None，归一为 NotFoundError（与 get 一致）。
        if not keys:
            return []
        namespaced = [self._namespaced(scope, key) for key in keys]
        with wrap_backend(f"redis mget {len(keys)} keys"):
            values = self.client.mget(namespaced)
        out: list[bytes] = []
        for key, value in zip(keys, values):
            if value is None:
                raise NotFoundError(entity="key", key=key)
            out.append(value)
        return out

    def exists(self, scope: Scope, key: str) -> bool:
        """返回 ``scope`` 下 ``key`` 是否存在。"""
        with wrap_backend(f"redis exists {key!r}"):
            return self.client.exists(self._namespaced(scope, key)) > 0

    def scan(self, scope: Scope, prefix: str = "") -> list[tuple[str, bytes]]:
        """扫描 ``scope`` 下全部 ``(key, value)``（可选 ``prefix`` 过滤）。"""
        ns = ":".join(scope_segments(scope)) + ":"  # 该 scope 的命名空间前缀
        with wrap_backend(f"redis scan {prefix!r}"):
            keys = list(self.client.scan_iter(match=f"{ns}{prefix}*"))
            values = self.client.mget(keys) if keys else []
        out: list[tuple[str, bytes]] = []
        for raw, value in zip(keys, values):
            if value is None:  # scan 与 mget 之间过期/删除
                continue
            k = raw.decode("utf-8") if isinstance(raw, bytes) else raw
            out.append((k[len(ns):], value))  # 去掉命名空间前缀还原逻辑 key
        return out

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
        """按记忆列表协议分页枚举 ``scope`` 下条目。"""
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
        """枚举本存储中已用过的全部 scope（命名空间）。"""
        seen: set[tuple[str, str, str, str, str]] = set()
        with wrap_backend("redis scopes"):
            for raw in self.client.scan_iter(match="*"):
                k = raw.decode("utf-8") if isinstance(raw, bytes) else raw
                parts = k.split(":", 5)
                if len(parts) < 6:  # 非本存储写入的键（不足 5 段 scope + key）
                    continue
                seen.add(tuple(parts[:5]))
        # 还原定长五段：``_`` 占位还原为空维度（与 scope_segments 互逆）
        scopes = []
        for segments in seen:
            scopes.append(
                Scope(
                    org=_decode_scope_segment(segments[0]),
                    space=_decode_scope_segment(segments[1]),
                    user=_decode_scope_segment(segments[2]),
                    agent=_decode_scope_segment(segments[3]),
                    session=_decode_scope_segment(segments[4]),
                )
            )
        return scopes

    # -- ConditionalKV（F09 D6）：Lua 或 WATCH 事务保证「比较 + 写入」原子 -------- #

    # KEEPTTL preserves the exact deadline. Servers before Redis 6 reject that
    # SET option with a syntax error; retain their original relative-PX behavior.
    _COMPARE_EXCHANGE_SCRIPT = """
        if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
        if ARGV[2] == 'delete' then return redis.call('DEL', KEYS[1]) end
        local ttl = redis.call('PTTL', KEYS[1])
        if ttl == -1 then
            redis.call('SET', KEYS[1], ARGV[3])
        elseif ttl > 0 then
            local reply = redis.pcall('SET', KEYS[1], ARGV[3], 'KEEPTTL')
            if reply.err == 'ERR syntax error' then
                redis.call('SET', KEYS[1], ARGV[3], 'PX', ttl)
            elseif reply.err then
                return reply
            end
        else
            return 0
        end
        return 1
    """

    _CAD_SCRIPT = """
        local current = redis.call('GET', KEYS[1])
        if not current or current ~= ARGV[1] then return 0 end
        redis.call('DEL', KEYS[1])
        return 1
    """

    _CAS_WATCH_ATTEMPTS = 3

    def create_if_absent(self, scope: Scope, key: str, value: bytes) -> None:
        name = self._namespaced(scope, key)
        with self._observe(scope, key, create=True, value=value):
            with wrap_backend(f"redis conditional create {key!r}"):
                created = self.client.set(name, value, nx=True)
            if not created:
                raise ConflictError("key", key)

    def replace_if_value(
        self, scope: Scope, key: str, expected: bytes, value: bytes
    ) -> None:
        name = self._namespaced(scope, key)
        with self._observe(scope, key):
            with wrap_backend(f"redis conditional replace {key!r}"):
                ok = self._compare_exchange(name, expected, value)
            if not ok:
                raise ConflictError("key", key)

    def delete_if_value(self, scope: Scope, key: str, expected: bytes) -> bool:
        name = self._namespaced(scope, key)
        with self._observe(scope, key), wrap_backend(f"redis conditional delete {key!r}"):
            client = self.client
            if not self._lua_enabled:
                result = self._watch_cas_retry(
                    client, name, expected, "DEL", name
                )
                return result == [1]
            return bool(eval_or_watch(
                client,
                lambda: client.eval(self._CAD_SCRIPT, 1, name, expected),
                lambda: self._watch_cas_retry(
                    client, name, expected, "DEL", name
                ) == [1],
                op="kv delete_if_value",
            ))

    def _run_watched(self, operation: Callable[[], _WatchResult | None]) -> _WatchResult:
        """只重试已确认未提交的事务；None 表示 watch_cas 已判定为竞争。"""
        for attempt in range(self._CAS_WATCH_ATTEMPTS):
            result = operation()
            if result is not None:
                return result
            if attempt + 1 < self._CAS_WATCH_ATTEMPTS:
                time.sleep(backoff_delay(attempt))
        raise BackendError("redis WATCH transaction repeatedly aborted by concurrent writes")

    def _watch_cas_retry(
        self, client: Any, name: str, expected: bytes | None, *command: Any
    ) -> list:
        return self._run_watched(lambda: watch_cas(client, name, expected, *command))

    def _compare_and_swap_watch(
        self, client: Any, name: str, expected: bytes | None, value: bytes | None
    ) -> bool:
        if value is None:
            return self._watch_cas_retry(client, name, expected, "DEL", name) == [1]
        return bool(self._watch_cas_retry(client, name, expected, "SET", name, value))

    def _compare_exchange(self, name: str, expected: bytes, replacement: bytes | None) -> bool:
        client = self.client
        if not self._lua_enabled:
            return self._compare_exchange_watch(client, name, expected, replacement)
        return bool(eval_or_watch(
            client,
            lambda: client.eval(
                self._COMPARE_EXCHANGE_SCRIPT, 1, name, expected,
                "delete" if replacement is None else "replace", replacement or b"",
            ),
            lambda: self._compare_exchange_watch(client, name, expected, replacement),
            op="kv compare_exchange",
        ))

    def _compare_exchange_watch(
        self, client: Any, name: str, expected: bytes, replacement: bytes | None
    ) -> bool:
        if replacement is None:
            return self._watch_cas_retry(client, name, expected, "DEL", name) == [1]

        def replace() -> bool | None:
            with watched_pipeline(client, name) as pipe:
                stored = pipe.command("GET", name, disable_decoding=True)
                if stored != expected or pipe.command("PTTL", name) in (0, -2):
                    return False
                result = execute_watched(pipe, "SET", name, replacement, "KEEPTTL")
                return None if result is None else bool(result[0])

        return self._run_watched(replace)

    def _migration_read_watch(
        self, client: Any, name: str, max_value_bytes: int
    ) -> tuple[bytes | None, bool]:
        """先检查长度，再读取同一版本的值；超限时不传输大值。"""
        def read() -> tuple[bytes | None, bool] | None:
            with watched_pipeline(client, name) as pipe:
                if pipe.command("STRLEN", name) > max_value_bytes:
                    return None, True
                result = execute_watched(pipe, "GET", name)
                return None if result is None else (result[0], False)

        return self._run_watched(read)

    def read_many(self, scope: Scope, keys: list[str]) -> dict[str, bytes]:
        """逐 key 读取（部分结果）；**不用 ``MGET``**。

        归属 key 按 unit_id 散列，``MGET`` 要求同一次命令的所有 key 落在同一 slot，
        在 Cluster 客户端下会 ``CROSSSLOT``；逐 key ``GET`` 不引入这个额外约束，也
        不需要把归属 key 绑定到同一个 hash tag（那会牺牲归属表的分布性）。注意这只是
        **命令层面**的前置条件：当前客户端仍是单节点的 ``redis.Redis``，Cluster 部署
        本身不受支持（见类 docstring），不要据此认为已支持集群。
        """
        if not keys:
            return {}
        names = [self._namespaced(scope, key) for key in keys]
        with wrap_backend(f"redis conditional read {len(keys)} keys"):
            pipe = self.client.pipeline(transaction=False)
            for name in names:
                pipe.get(name)
            values = pipe.execute()
        return {
            key: bytes(value)
            for key, value in zip(keys, values, strict=True)
            if value is not None
        }

    def resource_descriptor(self) -> str:
        from .._support import sanitize_resource_id

        url = self._resolved_url()
        if url:
            return sanitize_resource_id(url)
        conn = self._resolved_host_conn()
        return f"{conn.get('host')}:{conn.get('port')}/{conn.get('db')}"

    def remaining_ttl(self, scope: Scope, key: str) -> float | None:
        name = self._namespaced(scope, key)
        with wrap_backend(f"redis ttl {key!r}"):
            millis = self.client.pttl(name)
        if millis == -2:
            return None  # key 不存在
        if millis == -1:
            return 0.0  # 永久记录
        if millis <= 0:
            # PTTL=0：key 仍存在但剩余不足 1ms，等价于「已过期尚未删除」。
            return None
        return millis / 1000.0

    def now(self) -> float:
        with wrap_backend("redis time"):
            seconds, micros = self.client.time()
        return float(seconds) + float(micros) / 1_000_000

    def scan_entries(self, scope: Scope, prefix: str = "") -> list[tuple[str, bytes]]:
        return self.scan(scope, prefix)

    def _resolved_url(self) -> str | None:
        """解析当前应连接的 Redis URL（ConfigSource ``kv_store.url`` 优先）。"""
        from jiuwen_memory.config.binding import resolve_connection_url

        return resolve_connection_url(
            self._config_source,
            namespace=self._config_namespace,
            field="url",
            fallback=self._fallback_url,
        )

    def _resolved_host_conn(self) -> dict[str, Any]:
        """无 url 时解析 host/port/db/password（ConfigSource 晚绑定）。"""
        from jiuwen_memory.config.active import resolve_bound_value

        host = resolve_bound_value(
            self._config_source,
            namespace=self._config_namespace,
            field="host",
            fallback=self._fallback_host,
        ) or self._fallback_host
        port_raw = resolve_bound_value(
            self._config_source,
            namespace=self._config_namespace,
            field="port",
            fallback=str(self._fallback_port),
        )
        db_raw = resolve_bound_value(
            self._config_source,
            namespace=self._config_namespace,
            field="db",
            fallback=str(self._fallback_db),
        )
        password = resolve_bound_value(
            self._config_source,
            namespace=self._config_namespace,
            field="password",
            fallback=self._fallback_password,
        )
        return {
            "host": host,
            "port": int(port_raw) if port_raw is not None else self._fallback_port,
            "db": int(db_raw) if db_raw is not None else self._fallback_db,
            "password": password if password not in (None, "") else self._fallback_password,
            **self._options,
        }

    def _client_settings(self) -> tuple[tuple, dict[str, Any]]:
        """由同一次配置读取生成连接指纹和建连参数。"""
        url = self._resolved_url()
        if url:
            return ("url", url), self._options
        conn = self._resolved_host_conn()
        return ("host", conn["host"], conn["port"], conn["db"], conn.get("password")), conn


# -- 注册到 KvProducer（接口层定义的工厂；实现自注册，新增无需改 producer/build_kernel） -------- #


@KvProducer.register("redis")
def _build(config):
    """装配 Redis KV；注入 default ConfigSource 以便运行时晚绑定 ``kv_store.url``。

    三方库后端：url 必填，未配置即在 build 阶段报错（而非惰性连接时才暴露）。
    """
    from jiuwen_memory.storage.kv import kv_config_source

    url = Factory.require_param(config, "url", backend="redis KV")
    ssl = read_ssl_config(config, backend="redis KV")
    options: dict[str, Any] = {}
    if ssl.verify:
        require_tls_scheme(
            url, expected="rediss", component="redis KV", param="params.url"
        )
        reject_url_tls_params(url, backend="redis KV", param="url")
        options["ssl_ca_certs"] = ssl.ca_cert
    return RedisKVStore(
        url=url,
        host=Factory.cfg_get(config, "host", "localhost"),
        port=Factory.cfg_get(config, "port", 6379),
        db=Factory.cfg_get(config, "db", 0),
        password=Factory.cfg_get(config, "password"),
        config_source=kv_config_source(),
        space_query_index=Factory.cfg_get(config, "space_query_index", True),
        space_query_batch_size=Factory.cfg_get(config, "space_query_batch_size", 1000),
        redis_lua=Factory.cfg_get(config, "redis_lua", True),
        **options,
    )
