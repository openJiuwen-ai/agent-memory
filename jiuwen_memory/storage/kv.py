# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""KVStore — 键值存储，统一 CRUD + 范围枚举。

``scope`` 为显式第一入参，对 key 做命名空间隔离（同一逻辑 ``key`` 在不同
scope 下互不可见）。``ttl`` 单位为秒（float），``0`` 表示永不过期。

在 CRUD 之上，``list`` 查询某 scope 下的 MemoryUnit，``scan`` 扫描原始
``(key, value)``，``scopes`` 列出有哪些 scope。通用扫描继续承载 lifecycle sweep /
Space offboarding，MemoryUnit 的过滤、计数和分页则由独立 list 契约承载。

本模块另定义 **存储能力契约** :class:`ConditionalKV`：原子创建、按完整值的条件
替换 / 条件删除、批量部分读取与存储侧当前时间。它是分片归属记录（F09 D6/D7）的
依赖，不是 ``KVStore`` 的一部分——普通 KV 实现可以只声明能力而不实现该接口时
在装配期被拒绝。
"""

from __future__ import annotations

import math
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from enum import StrEnum

from jiuwen_memory.common.errors import (
    BackendError,
    NotFoundError,
    UnsupportedCapabilityError,
    ValidationError,
)
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.log import get_logger, metadata_for_log, scope_for_log
from jiuwen_memory.common.type_def import MEMORY_KEY_PREFIX, FilterExpr, MemoryUnit, Scope
from jiuwen_memory.common.type_def.memory import memory_key
from jiuwen_memory.common.type_def.memory_codec import MemoryCodecVersionError, loads
from jiuwen_memory.common.type_def.scope import SCOPE_DIMS

from ._support import scope_dims
from .base import BaseStore
from .migration import MigrationRecord
from .space_queries import SpaceQueries
from .types import KVMemoryListResult

logger = get_logger(__name__)
# Per-call budget for background KV workers. Request threads keep driver defaults.
kv_call_timeout: ContextVar[float | None] = ContextVar("kv_call_timeout", default=None)
_PRIVATE_BUILD: ContextVar[bool] = ContextVar("private_kv_build", default=False)


class LeaseRenewal(StrEnum):
    RENEWED = "renewed"
    LOST = "lost"
    RETRY = "retry"
    DENIED = "denied"


def lease_remaining(deadline: float) -> float:
    """Seconds left in the calling process's monotonic budget."""
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not math.isfinite(remaining):
        raise BackendError("ingest lease renewal deadline exceeded")
    return remaining


def validate_lease_keys(keys: list[tuple[Scope, str]]) -> None:
    prefix = "/ingest/leases/"
    if any(not key.startswith(prefix) or key == prefix for _, key in keys):
        raise ValidationError("only ingest lease keys may be renewed")


def validate_lease_ttl(ttl: float) -> None:
    # Redis Lua represents integer milliseconds exactly up to 2**53.
    if not 0.001 <= ttl <= (2**53 - 1) / 1000:
        raise ValidationError("lease TTL must be representable in positive milliseconds")


def kv_config_source():
    """Private backend locations are fixed; ordinary KV keeps ConfigSource late binding."""
    if _PRIVATE_BUILD.get():
        return None
    from jiuwen_memory.config.config_source import ConfigSourceProducer

    return ConfigSourceProducer.get_cached("default")


class KvProducer(Factory):
    """KVStore 的注册式工厂（与契约同处一地，消费方只依赖接口层即可取实例）。

    ``name`` 即后端名（如 memory / sqlite / redis）。各实现在 ``kv_impl`` 下以
    ``@KvProducer.register("<后端>")`` 自注册——**注册发生在 import 实现模块时**，由
    :func:`storage.bootstrap.register_backends` 统一触发（装配入口在组装前调用一次）。
    """

    TOP_NAME = "kv_store"

    @classmethod
    def build(cls, target, params, ctx, *, name=""):
        store = super().build(target, params, ctx, name=name)
        if _PRIVATE_BUILD.get():
            return store
        from jiuwen_memory.common.security.privacy.base import optional_privacy
        from jiuwen_memory.config.context import ComponentConfig
        from jiuwen_memory.storage._privacy_kv import PrivacyKVStore

        config = ComponentConfig(dict(params or {}), ctx, target, name)
        privacy = optional_privacy(config)
        if privacy is None:
            return store
        return PrivacyKVStore(store, privacy)

    @classmethod
    def build_named(cls, name, ctx):
        if _PRIVATE_BUILD.get():
            raise ValidationError("private KV dependencies must be inline, outside public ports")
        return super().build_named(name, ctx)

    @classmethod
    def build_private(cls, config):
        """Build an isolated inline backend without recursively assembling PrivacyProtection."""
        spec = config.params.get("kv_store")
        if not isinstance(spec, dict) or not isinstance(spec.get("target"), str):
            raise ValidationError("privacy KV requires an inline kv_store definition")
        token = _PRIVATE_BUILD.set(True)
        try:
            return cls.dep(config)
        finally:
            _PRIVATE_BUILD.reset(token)


class MigrationVerificationError(BackendError):
    """Mutation committed, but persisted readback could not be verified."""

    committed = True

    def __init__(self) -> None:
        super().__init__("migration committed but readback verification failed")


class KVStore(BaseStore):
    # Maximum character count for auxiliary keys (outside /memory/).
    # None keeps the historical format for stores without an advertised limit.
    auxiliary_key_max_chars: int | None = None

    @property
    def media_revision_view(self) -> bool:
        """Whether stable image aliases resolve through the atomic source record."""
        return False

    supports_atomic_batch = False

    #: 单个 value 的物理上限（字节）；``None`` 表示后端不设上限。
    #: 只描述**落盘字节**，不含上层编码膨胀——按上限规划容量的调用方（如隐私状态的
    #: ``max_state_bytes``）必须自行预留信封与 base64 的膨胀空间。
    max_value_bytes: int | None = None

    def supports_lease_renewal(self) -> bool:
        return False

    def renew_leases(
        self, keys: list[tuple[Scope, str]], *, ttl: float, deadline: float,
    ) -> list[LeaseRenewal]:
        """Extend live ingest leases without changing values. Return one result per input.

        deadline is absolute monotonic time. Unknown batch outcomes raise BackendError.
        """
        raise UnsupportedCapabilityError("renew_leases", "kv", "storage")

    def compare_and_swap_many(
        self, writes: list[tuple[Scope, str, bytes | None, bytes]],
    ) -> bool:
        """Replace all matching live values atomically. None expects an absent key."""
        raise UnsupportedCapabilityError("compare_and_swap_many", "kv", "storage")

    def space_queries(self) -> SpaceQueries | None:
        """Index service for this logical KV view, when supported by the backend."""
        return None

    def backend_info(self) -> tuple[str, str | None]:
        """Return the active backend and optional local path without opening a connection.

        Connection URLs and credentials are excluded.
        """
        return type(self).__name__, None

    def migration_read(self, scope: Scope, key: str, *, max_value_bytes: int) -> bytes | None:
        """Optional bounded exact read; None is oversized, missing still raises NotFoundError."""
        raise UnsupportedCapabilityError("bounded_migration_read", "kv", "storage")

    def migration_scan_supported(self) -> bool:
        return False

    def migration_records(
        self, scope: Scope, *, after: str = "", max_value_bytes: int = 134217728
    ) -> Iterator[MigrationRecord]:
        """Optional bounded /memory/ iteration; oversized values must not be materialized."""
        raise UnsupportedCapabilityError("bounded_migration_scan", "kv", "storage")

    def migration_scope_supported(self, scope: Scope) -> bool:
        """Whether this resource Scope round-trips through the physical namespace."""
        return True

    def migration_identity(self) -> object:
        """Optional opaque physical location identity for maintenance deduplication."""
        raise UnsupportedCapabilityError("migration_identity", "kv", "storage")

    def compare_exchange(
        self, scope: Scope, key: str, expected: bytes, replacement: bytes | None
    ) -> bool:
        """Optional atomic replace/delete preserving absolute expiry; no missing-key insert.

        False means missing, expired or changed. None deletes only the matching value.
        Plugins must implement atomically or refuse; read-then-write is not a fallback.
        """
        raise UnsupportedCapabilityError("compare_exchange", "kv", "storage")

    def coordination_key(self) -> tuple[str, str | int]:
        """Identify a live KV resource for in-process coordination; default to object identity."""
        return ("instance", id(self))

    @contextmanager
    def bind_coordination(self, key: tuple[str, str | int]) -> Iterator[None]:
        """Keep operations in this context on the expected resource or fail closed."""
        if self.coordination_key() != key:
            raise BackendError("ingest job store changed; reassemble the runtime")
        yield

    @property
    def persistent_atomic_records(self) -> bool:
        """Fixed durable namespace with atomic single-record replacement (not CAS)."""
        return False

    def supports_shared_records(self) -> bool:
        """Whether independent processes can address records on the same configured resource.

        An external KV can override this when it has no durable resource descriptor.
        Deployment must still point all replicas at the same physical resource.
        """
        return self.resource_descriptor() is not None or self.persistent_atomic_records

    def claim_single_writer(self, namespace: str) -> None:
        """Hold an exclusive management writer claim until store.close(); fail if unsupported."""
        raise UnsupportedCapabilityError(
            "single_writer", namespace, "storage", "KV backend cannot enforce a single writer"
        )

    def release_single_writer(self, namespace: str) -> None:
        """Release an acquired claim without closing a borrowed Store connection."""
        raise UnsupportedCapabilityError(
            "single_writer", namespace, "storage", "KV backend cannot release a writer claim"
        )

    @staticmethod
    def supports_compare_and_swap() -> bool:
        """Whether this implementation supports atomic conditional byte replacement."""
        return False

    @staticmethod
    def compare_and_swap(
        scope: Scope, key: str, expected: bytes | None, value: bytes | None
    ) -> bool:
        """Atomically compare and replace a live value; None means absent/delete.

        Successful replacements have no TTL. Expired values compare as absent.
        Return False on mismatch; backend failures must raise, never report success.
        This optional capability preserves compatibility with third-party plugins.
        """
        raise ValidationError("KV backend does not support compare_and_swap")

    @abstractmethod
    def insert(self, scope: Scope, key: str, value: bytes, ttl: float = 0.0) -> None:
        """在 ``scope`` 下新建 ``key``；已存在时报冲突。"""

    @abstractmethod
    def update(self, scope: Scope, key: str, value: bytes, ttl: float = 0.0) -> None:
        """覆写 ``scope`` 下已有 ``key``；不存在时报缺失。"""

    @abstractmethod
    def delete(self, scope: Scope, key: str) -> None:
        """删除 ``scope`` 下的 ``key``（幂等）。"""

    @abstractmethod
    def get(self, scope: Scope, key: str) -> bytes:
        """读取 ``scope`` 下 ``key`` 的值；不存在时报缺失。"""

    @abstractmethod
    def mget(self, scope: Scope, keys: list[str]) -> list[bytes]:
        """批量读取 ``scope`` 下多个 ``key`` 的值。

        返回 ``list[bytes]`` 与 ``keys`` **按下标一一对应**；不去重，调用方可传重复
        key，各下标独立返回该 key 的值（语义同 Redis ``MGET``）。缺失语义与
        :meth:`get` 一致：任一 key 不存在即抛 :class:`~common.errors.NotFoundError`，
        不静默省略——批量点读不承担「索引↔真源短暂不一致」的兜底职责。省逐条 ``get``
        的接口往返是唯一目的；去重（如有需要）由调用方负责，不下沉到本接口。
        """

    def mget_for_recall(
        self, scope: Scope, keys: list[str], *,
        authorize_owner: Callable[[Scope], None] | None = None,
    ) -> list[tuple[Scope, str, bytes]]:
        """Read recall candidates under ``scope_dims(scope)``, retaining their owners.

        Missing/expired keys are omitted. Each (full Scope, key) occurs once;
        ordering is unspecified. Ordinary ``get``/``mget`` remain exact reads.
        The compatibility implementation enumerates namespaces, filters them before
        reading values, then uses exact reads (including wrappers' TTL/AAD/routing).
        Backends may push the same predicates and requested keys down to storage.
        When provided, authorize_owner must succeed before reading each owner's
        values (or decrypting them). Authorization failures propagate.
        """
        if not keys:
            return []
        unique = list(dict.fromkeys(keys))
        dims = scope_dims(scope)
        owners = [scope] if len(dims) == len(SCOPE_DIMS) else self.scopes()
        result: list[tuple[Scope, str, bytes]] = []
        for owner in owners:
            if not all(getattr(owner, dim) == value for dim, value in dims):
                continue
            if authorize_owner is not None:
                authorize_owner(owner)
            try:
                values = self.mget(owner, unique)
            except NotFoundError:
                for key in unique:
                    try:
                        result.append((owner, key, self.get(owner, key)))
                    except NotFoundError:
                        continue
            else:
                result.extend((owner, key, value) for key, value in zip(unique, values))
        return result

    @abstractmethod
    def exists(self, scope: Scope, key: str) -> bool:
        """返回 ``scope`` 下 ``key`` 是否存在。"""

    @abstractmethod
    def scan(self, scope: Scope, prefix: str = "") -> list[tuple[str, bytes]]:
        """
        扫描 ``scope`` 下的全部 ``(key, value)``（可选只取 ``prefix`` 开头的
        key）。物理约束在该 ``scope`` 内，不跨 scope；已过期的键不返回。
        顺序由实现定义（调用方不应依赖）。
        """

    def scan_prefix(self, scope: Scope, prefix: str, *, limit: int) -> list[tuple[str, bytes]]:
        """Read at most ``limit`` raw entries under a prefix without materializing the rest."""
        raise UnsupportedCapabilityError("bounded_prefix_scan", "", type(self).__name__)

    @abstractmethod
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
        """查询 ``scope`` 下的 MemoryUnit，返回当前页条目和分页前匹配总数。"""

    def supports_remaining_ttl(self) -> bool:
        """Whether a None result from remaining_ttl means missing/expired, not unsupported."""
        return False

    def remaining_ttl(self, scope: Scope, key: str) -> float | None:
        """返回 key 的剩余 TTL（秒），契约见下；默认实现不声明该能力。

        - **永久记录**（无过期）→ ``0.0``；
        - key 不存在、**已过期但尚未被物理删除**、或后端无法给出剩余 TTL → ``None``。

        迁移 / 重新分区只在拿到正数或 ``0.0`` 时才写入目标：把「已过期」当成 ``0.0``
        会让一条本该消失的记录变成永久副本。
        """
        return None

    @abstractmethod
    def scopes(self) -> list[Scope]:
        """
        枚举本存储中已用过的全部 scope（命名空间）。与 :meth:`scan` 互补：
        ``scan`` 枚举一个 scope 内的键，``scopes`` 枚举有哪些 scope。供需要「无
        scope 入参做全局 sweep/offboarding」的管理任务使用。目标治理/生命周期操作
        必须携带显式 Scope，不得仅按 id 借此跨 scope 猜测。顺序由实现定义。
        """


class LeaseRenewingKVStore(KVStore):
    """Shared input and ordering contract for native lease renewal backends."""

    def supports_lease_renewal(self) -> bool:
        return True

    def renew_leases(
        self, keys: list[tuple[Scope, str]], *, ttl: float, deadline: float,
    ) -> list[LeaseRenewal]:
        if not keys:
            return []
        validate_lease_keys(keys)
        validate_lease_ttl(ttl)
        positions = {}
        unique = []
        indices = []
        for scope, key in keys:
            identity = (scope.org, scope.space, scope.user, scope.agent, scope.session, key)
            if identity not in positions:
                positions[identity] = len(unique)
                unique.append((scope, key))
            indices.append(positions[identity])
        lease_remaining(deadline)
        outcomes = self._renew_leases(unique, ttl, deadline)
        result = [outcomes[i] for i in indices]
        lease_remaining(deadline)
        return result

    @abstractmethod
    def _renew_leases(
        self, keys: list[tuple[Scope, str]], ttl: float, deadline: float,
    ) -> list[LeaseRenewal]:
        """One physical batch with unique, validated lease keys."""


class ConditionalKV(ABC):
    """``KVStore`` 的原子条件操作能力契约（F09 D6 / D7）。

    归属记录依赖这些操作保证「同一 id 同时至多一次 insert 成功」：

    - :meth:`create_if_absent`：不存在才创建（原子）；
    - :meth:`replace_if_value` / :meth:`delete_if_value`：比较**整条值**后再写入 /
      删除，用于按操作 token 提交与回收归属；
    - :meth:`read_many`：批量部分读取，缺失的 key 不报错（这不是 ``mget``）；
    - :meth:`now`：存储侧当前时间，用于判断 ``pending`` 是否超期；
    - :meth:`scan_entries`：范围枚举（对账用）。

    声明为 :class:`~storage.capability.StoreCapability.CONDITIONAL_KV` 的实现必须
    保证上述每个方法各自原子；批量读取不要求跨 key 快照一致。
    """

    @abstractmethod
    def create_if_absent(self, scope: Scope, key: str, value: bytes) -> None:
        """``key`` 不存在时创建；已存在抛 :class:`~common.errors.ConflictError`。"""

    @abstractmethod
    def replace_if_value(
        self, scope: Scope, key: str, expected: bytes, value: bytes
    ) -> None:
        """当前值等于 ``expected`` 时替换为 ``value``；不等抛 ``ConflictError``。"""

    @abstractmethod
    def delete_if_value(self, scope: Scope, key: str, expected: bytes) -> bool:
        """当前值等于 ``expected`` 时删除，返回是否删除；不等返回 ``False``。"""

    @abstractmethod
    def read_many(self, scope: Scope, keys: list[str]) -> dict[str, bytes]:
        """批量读取存在的 key；缺失的 key 不出现在结果里（部分结果）。"""

    @abstractmethod
    def now(self) -> float:
        """返回存储侧当前时间（Unix 秒），用于超期判断。"""

    @abstractmethod
    def scan_entries(self, scope: Scope, prefix: str = "") -> list[tuple[str, bytes]]:
        """扫描 ``prefix`` 开头的键值对（对账用，顺序不承诺）。"""


# ---------------------------------------------------------------------------
# 共享读 helper（点读 load_units / 列表读 list_units）
# ---------------------------------------------------------------------------

def load_memory_unit(raw: bytes, *, scope: Scope, key: str) -> MemoryUnit | None:
    """反序列化一条 MemoryUnit；字节级损坏时隔离该记录并保留定位日志。"""
    try:
        return loads(raw)
    except ValueError as exc:
        if isinstance(exc, MemoryCodecVersionError):
            # Old schema versions must be migrated explicitly, not silently skipped.
            raise
        unit_id = key.removeprefix(MEMORY_KEY_PREFIX)
        logger.warning(
            "MemoryUnit decode failed; skipped record scope=%s unit_id=%s bytes=%d error=%s",
            scope_for_log(scope),
            metadata_for_log({"unit_id": unit_id}, visible_memory_unit_ids={unit_id}),
            len(raw),
            type(exc).__name__,
        )
        return None


def list_units(
    kv: KVStore,
    scope: Scope,
    *,
    offset: int = 0,
    limit: int = 100,
    memory_types: list[str] | None = None,
    filters: FilterExpr | None = None,
    extensions: dict[str, str] | None = None,
) -> tuple[list[MemoryUnit], int]:
    """查询 ``scope`` 下的 MemoryUnit 并反序列化，返回 ``(items, count)``。

    与 :func:`load_units` 对称的列表读 helper（Engine list/全量扫描、Lifecycle
    sweep、EvolveJob/MiddleToLongJob 候选拉取）：``kv.list`` + 逐条 ``loads``
    反序列化，非 MemoryUnit 记录（``loads`` 返回 None）自然过滤；``count`` 为
    分页前匹配总数，透传给分页语义调用方。过滤/排序/分页语义全部由
    ``KVStore.list`` 契约承担，本 helper 不做二次过滤。
    """
    result = kv.list(
        scope,
        offset=offset,
        limit=limit,
        memory_types=memory_types,
        filters=filters,
        extensions=extensions,
    )
    items: list[MemoryUnit] = []
    for key, raw in result.entries:
        unit = load_memory_unit(raw, scope=scope, key=key)
        if unit is not None:
            items.append(unit)
    return items, result.count


def load_units(kv: KVStore, scope: Scope, unit_ids: list[str]) -> list[MemoryUnit]:
    """按 unit_id 从 KV 真源点读 :class:`~common.type_def.MemoryUnit` 列表。

    纯「按 id 点读」场景的共用支撑件（Dedup._load_unit / Governor._find /
    Evolver 源读 / KeywordRecaller 实体扩展）：只做 ``memory_key`` 拼装 +
    ``loads`` 反序列化——**不做**任何过滤/复核（lifecycle/valid-time 判定属
    调用方职责，与 :class:`~retrieval.retriever_impl.unit_reader.UnitReader`
    的复核职责分层）。语义与 ``DomainStore.get`` 对齐：

    - 缺失 id 省略（不抛 NotFoundError）；
    - 按输入顺序返回、重复 id 各自返回（不去重）；
    - 空入参直接返回空列表。
    """
    if not unit_ids:
        return []
    units: list[MemoryUnit] = []
    for unit_id in unit_ids:
        try:
            raw = kv.get(scope, memory_key(unit_id))
        except NotFoundError:
            continue
        unit = load_memory_unit(raw, scope=scope, key=memory_key(unit_id))
        if unit is not None:
            units.append(unit)
    return units
