# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""最小实现：:class:`~storage.kv.KVStore` 的纯内存键值存储。

按 scope 原生隔离（scope 折成命名空间键），支持统一 CRUD + ``scan`` 范围枚举。
``ttl`` 以秒计、``0`` 永不过期；过期键在访问（get/exists/scan）时惰性清除。
无外部依赖。
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict
from collections.abc import Iterator
from heapq import nsmallest

from jiuwen_memory.common.errors import ConflictError, NotFoundError
from jiuwen_memory.common.type_def import MEMORY_KEY_PREFIX, FilterExpr, Scope
from jiuwen_memory.storage.base import StoreType
from jiuwen_memory.storage.capability import StoreCapability
from jiuwen_memory.storage.kv import ConditionalKV, KvProducer, KVStore
from jiuwen_memory.storage.migration import MigrationRecord
from jiuwen_memory.storage.types import KVMemoryListResult

from .memory_list import list_memory_entries

_ScopeKey = tuple[str, str, str, str, str]


def _skey(scope: Scope) -> _ScopeKey:
    """把 scope 折成可哈希的命名空间键（隔离单位）。"""
    return (scope.org, scope.space, scope.user, scope.agent, scope.session)


class InMemoryKVStore(KVStore, ConditionalKV):
    """纯内存键值存储：``{scope: {key: (value, expires_at)}}``，按 scope 隔离。

    同时实现 :class:`~storage.kv.ConditionalKV`（单把可重入锁内完成原子条件
    操作），可作为分片归属存储在测试与无外部服务部署中使用。
    """

    supports_atomic_batch = True

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._data: dict[_ScopeKey, dict[str, tuple[bytes, float | None]]] = (
            defaultdict(dict)
        )

    @staticmethod
    def supports_compare_and_swap() -> bool:
        return True

    def compare_and_swap(self, scope, key, expected, value) -> bool:
        with self._lock:
            namespace = _skey(scope)
            if self._live(namespace, key) != expected:
                return False
            if value is None:
                self._data[namespace].pop(key, None)
                if not self._data[namespace]:
                    self._data.pop(namespace, None)
            else:
                self._data[namespace][key] = (value, None)
            return True

    def compare_and_swap_many(self, writes) -> bool:
        with self._lock:
            if any(self._live(_skey(scope), key) != old for scope, key, old, _ in writes):
                return False
            for scope, key, _, new in writes:
                self._data[_skey(scope)][key] = (new, None)
            return True

    def store_type(self) -> StoreType:
        return StoreType.KV

    def capabilities(self) -> frozenset[StoreCapability]:
        return frozenset({StoreCapability.CONDITIONAL_KV})

    def migration_identity(self) -> object:
        return ("memory", id(self))

    def health(self) -> None:
        return None

    def insert(self, scope: Scope, key: str, value: bytes, ttl: float = 0.0) -> None:
        with self._lock:
            sk = _skey(scope)
            if self._live(sk, key) is not None:
                raise ConflictError("kv", key)
            self._data[sk][key] = (value, time.time() + ttl if ttl else None)

    def update(self, scope: Scope, key: str, value: bytes, ttl: float = 0.0) -> None:
        with self._lock:
            sk = _skey(scope)
            if self._live(sk, key) is None:
                raise NotFoundError("kv", key)
            self._data[sk][key] = (value, time.time() + ttl if ttl else None)

    def delete(self, scope: Scope, key: str) -> None:
        with self._lock:
            sk = _skey(scope)
            bucket = self._data.get(sk)
            if bucket is not None:
                bucket.pop(key, None)
                if not bucket:
                    self._data.pop(sk, None)

    def get(self, scope: Scope, key: str) -> bytes:
        with self._lock:
            value = self._live(_skey(scope), key)
            if value is None:
                raise NotFoundError("kv", key)
            return value

    def mget(
        self, scope: Scope, keys: list[str], *, relax_session: bool = False
    ) -> list[bytes]:
        # 按下标一一对应；不去重，重复 key 各下标独立返回。任一缺失即报
        # NotFoundError（与 get 一致），不在批量点读里静默省略。
        with self._lock:
            if relax_session:
                # 检索物化侧的跨 session 回读：org/space/user/agent 四段仍严格等值，
                # session 段不参与匹配（与影子索引 get_units(relax_session=True) 同口径）。
                namespace = _skey(scope)[:4]
                hits: dict[str, bytes] = {}
                for candidate in list(self._data):
                    if candidate[:4] != namespace:
                        continue
                    for key in keys:
                        if key in hits:
                            continue
                        value = self._live(candidate, key)
                        if value is not None:
                            hits[key] = value
                out = []
                for key in keys:
                    value = hits.get(key)
                    if value is None:
                        raise NotFoundError("kv", key)
                    out.append(value)
                return out
            sk = _skey(scope)
            out: list[bytes] = []
            for key in keys:
                value = self._live(sk, key)
                if value is None:
                    raise NotFoundError("kv", key)
                out.append(value)
            return out

    def mget_partial(self, scope: Scope, keys: list[str]) -> dict[str, bytes]:
        unique = list(dict.fromkeys(keys))
        if not unique:
            return {}
        # 常见路径仍走一次批量 mget（子类若包装 mget 统计/审计，不会被绕过）；
        # 任一缺失时再按 key 取命中子集。
        try:
            return dict(zip(unique, self.mget(scope, unique), strict=True))
        except NotFoundError:
            pass
        out: dict[str, bytes] = {}
        with self._lock:
            sk = _skey(scope)
            for key in unique:
                value = self._live(sk, key)
                if value is not None:
                    out[key] = value
        return out

    def exists(self, scope: Scope, key: str) -> bool:
        with self._lock:
            return self._live(_skey(scope), key) is not None

    def scan(self, scope: Scope, prefix: str = "") -> list[tuple[str, bytes]]:
        with self._lock:
            sk = _skey(scope)
            bucket = self._data.get(sk)
            if not bucket:
                return []
            out: list[tuple[str, bytes]] = []
            for key in list(bucket.keys()):  # list(...) 固化键，便于惰性删除
                value = self._live(sk, key)
                if value is not None and key.startswith(prefix):
                    out.append((key, value))
            return out

    def scan_prefix(self, scope: Scope, prefix: str, *, limit: int) -> list[tuple[str, bytes]]:
        if limit <= 0:
            return []
        with self._lock:
            sk = _skey(scope)
            rows = []
            now = time.time()
            for key, (value, expires_at) in self._data[sk].items():
                if key.startswith(prefix) and (expires_at is None or expires_at > now):
                    rows.append((key, value))
                    if len(rows) >= limit:
                        break
            return rows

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
            return [
                Scope(org=k[0], space=k[1], user=k[2], agent=k[3], session=k[4])
                for k, bucket in self._data.items()
                if bucket
            ]

    def migration_scan_supported(self) -> bool:
        return True

    def migration_read(self, scope: Scope, key: str, *, max_value_bytes: int) -> bytes | None:
        with self._lock:
            value = self._live(_skey(scope), key)
            if value is None:
                raise NotFoundError("kv", key)
            return value if len(value) <= max_value_bytes else None

    def migration_records(
        self, scope: Scope, *, after: str = "", max_value_bytes: int = 134217728
    ) -> Iterator[MigrationRecord]:
        sk = _skey(scope)
        while True:
            with self._lock:
                keys = nsmallest(
                    64, (key for key in self._data[sk]
                         if key > after and key.startswith(MEMORY_KEY_PREFIX))
                )
            if not keys:
                return
            for key in keys:
                after = key
                try:
                    value = self.migration_read(scope, key, max_value_bytes=max_value_bytes)
                except NotFoundError:
                    continue
                yield MigrationRecord(key, value, key)

    def compare_exchange(
        self, scope: Scope, key: str, expected: bytes, replacement: bytes | None
    ) -> bool:
        with self._lock:
            sk = _skey(scope)
            if self._live(sk, key) != expected:
                return False
            if replacement is None:
                del self._data[sk][key]
                if not self._data[sk]:
                    self._data.pop(sk, None)
            else:
                self._data[sk][key] = (replacement, self._data[sk][key][1])
            return True

    # -- ConditionalKV（F09 D6）：单锁内完成原子条件操作 ------------------------- #

    def create_if_absent(self, scope: Scope, key: str, value: bytes) -> None:
        sk = _skey(scope)
        with self._lock:
            if self._live(sk, key) is not None:
                raise ConflictError("key", key)
            self._data[sk][key] = (value, None)

    def replace_if_value(
        self, scope: Scope, key: str, expected: bytes, value: bytes
    ) -> None:
        sk = _skey(scope)
        with self._lock:
            current = self._live(sk, key)
            if current is None or current != expected:
                raise ConflictError("key", key)
            self._data[sk][key] = (value, None)

    def delete_if_value(self, scope: Scope, key: str, expected: bytes) -> bool:
        sk = _skey(scope)
        with self._lock:
            current = self._live(sk, key)
            if current is None or current != expected:
                return False
            del self._data[sk][key]
            if not self._data[sk]:
                self._data.pop(sk, None)
            return True

    def read_many(self, scope: Scope, keys: list[str]) -> dict[str, bytes]:
        sk = _skey(scope)
        out: dict[str, bytes] = {}
        with self._lock:
            for key in keys:
                value = self._live(sk, key)
                if value is not None:
                    out[key] = value
        return out

    def remaining_ttl(self, scope: Scope, key: str) -> float | None:
        sk = _skey(scope)
        with self._lock:
            value = self._live(sk, key)
            if value is None:
                return None
            _, expires_at = self._data[sk][key]
        if expires_at is None:
            return 0.0
        remaining = expires_at - time.time()
        return remaining if remaining > 0 else None

    def now(self) -> float:
        return time.time()

    def scan_entries(self, scope: Scope, prefix: str = "") -> list[tuple[str, bytes]]:
        return self.scan(scope, prefix)

    def _live(self, sk: _ScopeKey, key: str) -> bytes | None:
        """返回未过期的值；已过期则惰性删除并返回 None。"""
        bucket = self._data.get(sk)
        if not bucket:
            return None
        rec = bucket.get(key)
        if rec is None:
            return None
        value, expires_at = rec
        if expires_at is not None and expires_at <= time.time():
            del bucket[key]
            if not bucket:
                self._data.pop(sk, None)
            return None
        return value


# -- 注册到 KvProducer（接口层定义的工厂；实现自注册，新增无需改 producer/build_kernel） -------- #


@KvProducer.register("memory")
def _build(config):
    return InMemoryKVStore()
