# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""EncryptedKVStore — KVStore 加密装饰器。

该实现不包含具体加解密算法，只在 KV 边界统一构造
``CryptoContext`` / AAD，并委托注入的 ``CryptographyProvider``。真实算法位于
``jiuwen_memory.common.security.storage_sec.cryptography.cryptography_impl``。
本类负责 KV value 的写前加密和读后解密。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from typing import Any

from jiuwen_memory.common.errors import (
    BackendError,
    ConflictError,
    NotFoundError,
    UnsupportedCapabilityError,
    ValidationError,
)
from jiuwen_memory.common.plaintext import require_ciphertext
from jiuwen_memory.common.security.basic_sec.types import CryptoContext
from jiuwen_memory.common.security.storage_sec.cryptography import (
    CryptographyProducer,
    CryptographyProvider,
)
from jiuwen_memory.common.type_def import (
    MEMORY_KEY_PREFIX,
    MESSAGES_KEY_PREFIX,
    TRAJECTORIES_KEY_PREFIX,
    FilterExpr,
    Scope,
)
from jiuwen_memory.storage.base import StoreType
from jiuwen_memory.storage.capability import StoreCapability, capabilities_of
from jiuwen_memory.storage.kv import (
    ConditionalKV,
    KvProducer,
    KVStore,
    LeaseRenewal,
    MigrationVerificationError,
)
from jiuwen_memory.storage.migration import MigrationRecord
from jiuwen_memory.storage.security import (
    EnabledStoreSecurity,
    StoreEncryptionBinding,
    StoreSecurity,
)
from jiuwen_memory.storage.types import KVMemoryListResult

from .memory_list import list_memory_entries

_AAD_VERSION = 1
_PURPOSE_MEMORY_UNIT = "memory_unit"
_PURPOSE_RAW_MESSAGE = "raw_message"
_PURPOSE_KV_VALUE = "kv_value"
#: ENC1 信封在密文之外的开销上界（头部 + 包裹密钥 + 两处 nonce + key id + GCM tag）。
#: 声明 ``max_value_bytes`` 时按它预留，宁可保守也不让加密后的值撞上 raw 后端上限。
_ENVELOPE_RESERVE_BYTES = 1024


def _purpose_for_key(key: str) -> str:
    if key.startswith(MEMORY_KEY_PREFIX):
        return _PURPOSE_MEMORY_UNIT
    if key.startswith(MESSAGES_KEY_PREFIX):
        return _PURPOSE_RAW_MESSAGE
    # 轨迹记录与原文消息同为"对话原文"性质（含用户消息明文），AAD purpose 一致
    if key.startswith(TRAJECTORIES_KEY_PREFIX):
        return _PURPOSE_RAW_MESSAGE
    return _PURPOSE_KV_VALUE


def _scope_payload(scope: Scope) -> dict[str, str]:
    return {
        "org": scope.org,
        "space": str(getattr(scope, "space", "")),
        "user": scope.user,
        "agent": scope.agent,
        "session": scope.session,
    }


def _aad(scope: Scope, key: str, purpose: str) -> bytes:
    payload = {
        "version": _AAD_VERSION,
        "scope": _scope_payload(scope),
        "key": key,
        "purpose": purpose,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _crypto_context(scope: Scope, key: str, purpose: str) -> CryptoContext:
    """对象标识与格式版本走 :class:`CryptoContext` 的专有字段，不再塞 metadata。

    它们是 安全能力 F04 §信封格式要求 AAD 必须绑定的项，由类型显式承载才能保证每个调用点
    都带上——放 metadata 里漏掉一个不会有任何提示。
    """
    return CryptoContext(
        scope=scope,
        purpose=purpose,
        object_id=key,
        format_version=_AAD_VERSION,
    )


class EncryptedKVStore(KVStore, ConditionalKV):
    """对任意 KVStore 做透明加解密的装饰器。

    底层声明 ``CONDITIONAL_KV`` 时同步转发该能力：条件替换 / 删除先解密比较明文，
    再用**读到的密文**做 CAS——并发变更会生成不同密文，比较自然失败，原子性不打折。
    """

    def __init__(self, raw: KVStore, encryption: CryptographyProvider) -> None:
        if StoreCapability.SHARD_ROUTED in capabilities_of(raw):
            # 分片包装层不是物理表：加密必须落在每个物理分片表 / passthrough /
            # 归属存储上（每分片独立密钥）。外层再包一次会双重加密并丢掉分片粒度，
            # 而「靠方法名转发分片 API」又会让通用装饰器认识某个具体实现（S09 #1 / #9）。
            raise ValidationError(
                "encrypted cannot wrap a shard_routed port: encrypt each physical "
                "shard store instead (table_template / tables / placement_store)"
            )
        self._raw = raw
        self._encryption = encryption
        # 上游 StoreSecurity 契约：加密 Store 覆写 BaseStore 默认的 passthrough，
        # 声明「本后端已启用数据保护」，health 检查委托给加密提供方。
        self._store_security = EnabledStoreSecurity(
            encryption.health, binding=StoreEncryptionBinding(raw, encryption, "ENC1/kv/aad-v1")
        )

    @property
    def security(self) -> StoreSecurity:
        return self._store_security

    @property
    def auxiliary_key_max_chars(self) -> int | None:
        return self._raw.auxiliary_key_max_chars

    def backend_info(self) -> tuple[str, str | None]:
        return self._raw.backend_info()

    def coordination_key(self) -> tuple[str, str | int]:
        return self._raw.coordination_key()

    def bind_coordination(self, key: tuple[str, str | int]) -> AbstractContextManager[None]:
        return self._raw.bind_coordination(key)

    def store_type(self) -> StoreType:
        return StoreType.KV

    def capabilities(self) -> frozenset[StoreCapability]:
        return capabilities_of(self._raw)

    def resource_descriptor(self) -> str | None:
        return self._raw.resource_descriptor()

    @property
    def max_value_bytes(self) -> int | None:
        ceiling = self._raw.max_value_bytes
        if ceiling is None:
            return None
        # 落盘的是 ENC1 信封而不是明文，声明值必须扣掉信封开销，
        # 否则按声明上限写入的明文加密后会被 raw 后端拒绝。
        return max(ceiling - _ENVELOPE_RESERVE_BYTES, 1)

    def connection_budget(self) -> int | None:
        return self._raw.connection_budget()

    def connection_dependencies(self) -> tuple:
        return (self._raw,)

    def health(self) -> None:
        self._raw.health()
        self._encryption.health()

    def supports_shared_records(self) -> bool:
        return self._raw.supports_shared_records()

    def supports_compare_and_swap(self) -> bool:
        return self._raw.supports_compare_and_swap()

    def supports_lease_renewal(self) -> bool:
        return self._raw.supports_lease_renewal()

    def renew_leases(
        self, keys: list[tuple[Scope, str]], *, ttl: float, deadline: float
    ) -> list[LeaseRenewal]:
        return self._raw.renew_leases(keys, ttl=ttl, deadline=deadline)

    def compare_and_swap(self, scope, key, expected, value) -> bool:
        if expected is None:
            raw_expected = None
        else:
            try:
                raw_expected = self._raw.get(scope, key)
            except NotFoundError:
                return False
            if self._decrypt(scope, key, raw_expected) != expected:
                return False
        encoded = self._encrypt(scope, key, value) if value is not None else None
        return self._raw.compare_and_swap(scope, key, raw_expected, encoded)

    @property
    def supports_atomic_batch(self) -> bool:
        return self._raw.supports_atomic_batch

    def compare_and_swap_many(self, writes) -> bool:
        encoded = []
        for scope, key, old, new in writes:
            raw = None
            if old is not None:
                try:
                    raw = self._raw.get(scope, key)
                except NotFoundError:
                    return False
                if self._decrypt(scope, key, raw) != old:
                    return False
            encoded.append((scope, key, raw, self._encrypt(scope, key, new)))
        return self._raw.compare_and_swap_many(encoded)

    def insert(self, scope: Scope, key: str, value: bytes, ttl: float = 0.0) -> None:
        self._raw.insert(scope, key, self._encrypt(scope, key, value), ttl=ttl)

    def update(self, scope: Scope, key: str, value: bytes, ttl: float = 0.0) -> None:
        self._raw.update(scope, key, self._encrypt(scope, key, value), ttl=ttl)

    def delete(self, scope: Scope, key: str) -> None:
        self._raw.delete(scope, key)

    def compare_exchange(
        self, scope: Scope, key: str, expected: bytes, replacement: bytes | None,
    ) -> bool:
        try:
            raw = self._raw.get(scope, key)
        except NotFoundError:
            return False
        if self._decrypt(scope, key, raw) != expected:
            return False
        ciphertext = self._encrypt(scope, key, replacement) if replacement is not None else None
        return self._raw.compare_exchange(scope, key, raw, ciphertext)

    def get(self, scope: Scope, key: str) -> bytes:
        return self._decrypt(scope, key, self._raw.get(scope, key))

    def mget(self, scope: Scope, keys: list[str]) -> list[bytes]:
        # 委托 raw KV 一次性批量取密文（raw 已保证全命中、缺失即抛 NotFoundError），
        # 再逐项解密——AAD 绑定 scope+key+purpose，各 key AAD 不同，不能批量统一
        # 解密（与 list 同款逐项解密）。
        return [
            self._decrypt(scope, key, raw) for key, raw in zip(keys, self._raw.mget(scope, keys))
        ]

    def mget_for_recall(
        self, scope: Scope, keys: list[str], *,
        authorize_owner: Callable[[Scope], None] | None = None,
    ) -> list[tuple[Scope, str, bytes]]:
        records = self._raw.mget_for_recall(scope, keys, authorize_owner=authorize_owner)
        return [
            (owner, key, self._decrypt(owner, key, raw))
            for owner, key, raw in records
        ]

    def exists(self, scope: Scope, key: str) -> bool:
        return self._raw.exists(scope, key)

    def create_if_absent(self, scope: Scope, key: str, value: bytes) -> None:
        self._raw.create_if_absent(scope, key, self._encrypt(scope, key, value))

    def replace_if_value(
        self, scope: Scope, key: str, expected: bytes, value: bytes
    ) -> None:
        current = self._raw.read_many(scope, [key]).get(key)
        if current is None or self._decrypt(scope, key, current) != expected:
            raise ConflictError("key", key)
        self._raw.replace_if_value(
            scope, key, current, self._encrypt(scope, key, value)
        )

    def delete_if_value(self, scope: Scope, key: str, expected: bytes) -> bool:
        current = self._raw.read_many(scope, [key]).get(key)
        if current is None or self._decrypt(scope, key, current) != expected:
            return False
        return self._raw.delete_if_value(scope, key, current)

    def read_many(self, scope: Scope, keys: list[str]) -> dict[str, bytes]:
        return {
            key: self._decrypt(scope, key, value)
            for key, value in self._raw.read_many(scope, keys).items()
        }

    def supports_remaining_ttl(self) -> bool:
        return self._raw.supports_remaining_ttl()

    def remaining_ttl(self, scope: Scope, key: str) -> float | None:
        return self._raw.remaining_ttl(scope, key)

    def now(self) -> float:
        return self._raw.now()

    def scan_entries(self, scope: Scope, prefix: str = "") -> list[tuple[str, bytes]]:
        return [
            (key, self._decrypt(scope, key, value))
            for key, value in self._raw.scan_entries(scope, prefix)
        ]

    def scan(self, scope: Scope, prefix: str = "") -> list[tuple[str, bytes]]:
        return [
            (key, self._decrypt(scope, key, value))
            for key, value in self._raw.scan(scope, prefix=prefix)
        ]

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
        return self._raw.scopes()

    def migration_identity(self) -> object:
        return self._raw.migration_identity()

    def migration_validate_scope(self, scope: Scope) -> None:
        if not self._raw.migration_scope_supported(scope):
            raise UnsupportedCapabilityError("lossless_scope", "kv", "storage")

    def migration_scopes(self) -> list[Scope]:
        return self._raw.scopes()

    def migration_key(self, unit_id: str) -> str:
        return MEMORY_KEY_PREFIX + unit_id

    def migration_scan_supported(self) -> bool:
        return self._raw.migration_scan_supported()

    def migration_records(
        self, scope: Scope, *, after: str = "", max_value_bytes: int = 134217728
    ) -> Iterator[MigrationRecord]:
        for record in self._raw.migration_records(
            scope, after=after, max_value_bytes=max_value_bytes
        ):
            if record.value is None:
                yield record
                continue
            classified = self._encryption.is_ciphertext(record.value)
            if classified is None:
                raise UnsupportedCapabilityError("ciphertext_recognition", "kv", "cryptography")
            if classified:
                self._decrypt(scope, record.key, record.value)
            else:
                yield record

    def migrate_plaintext(
        self, scope: Scope, key: str, expected: bytes, *,
        operation: str, existing_only: bool = False,
    ) -> str:
        """Explicit trusted tool capability. Ordinary reads never call this method.

        Compare exact exported bytes and retain TTL for existing records. A missing
        target can be imported; clearing is always limited to matching plaintext.
        """
        if operation not in {"migrate", "clear"} or expected.startswith(b"ENC1"):
            raise ValidationError("invalid plaintext migration operation")
        try:
            current = self._raw.migration_read(
                scope, key, max_value_bytes=2 * len(expected) + 65536
            )
        except NotFoundError:
            if operation == "clear" or existing_only:
                return "skipped"
            ciphertext = self._verified_encryption(scope, key, expected)
            self._raw.insert(scope, key, ciphertext)
            self._verify_persisted(scope, key, expected)
            return "migrated"
        if current is None:
            raise ConflictError(message="migration target exceeds bounded read limit")
        classified = self._encryption.is_ciphertext(current)
        if classified is None:
            raise UnsupportedCapabilityError("ciphertext_recognition", "kv", "cryptography")
        if classified:
            # Never delete ciphertext, and never repair a damaged envelope.
            plaintext = self._decrypt(scope, key, current)
            if operation == "clear" or plaintext == expected:
                return "skipped"
            raise ConflictError(message="migration target differs from exported record")
        if current != expected:
            raise ConflictError(message="migration target differs from exported record")
        replacement = (
            self._verified_encryption(scope, key, expected) if operation == "migrate" else None
        )
        if not self._raw.compare_exchange(scope, key, expected, replacement):
            raise ConflictError(message="migration target changed or expired")
        if operation == "migrate":
            self._verify_persisted(scope, key, expected)
        return "migrated" if operation == "migrate" else "cleared"

    def _verify_persisted(self, scope: Scope, key: str, plaintext: bytes) -> None:
        try:
            value = self._raw.migration_read(
                scope, key, max_value_bytes=2 * len(plaintext) + 65536
            )
            if value is None or self._decrypt(scope, key, value) != plaintext:
                raise MigrationVerificationError()
        except Exception:
            raise MigrationVerificationError() from None

    def _verified_encryption(self, scope: Scope, key: str, plaintext: bytes) -> bytes:
        ciphertext = self._encrypt(scope, key, plaintext)
        if self._decrypt(scope, key, ciphertext) != plaintext:
            raise BackendError("migration ciphertext verification failed")
        return ciphertext

    def _encrypt(self, scope: Scope, key: str, plaintext: bytes) -> bytes:
        purpose = _purpose_for_key(key)
        context = _crypto_context(scope, key, purpose)
        aad = _aad(scope, key, purpose)
        try:
            return self._encryption.encrypt(plaintext, context=context, aad=aad)
        except Exception as exc:
            raise BackendError(f"kv encryption failed: key={key!r} purpose={purpose!r}") from exc

    def _decrypt(self, scope: Scope, key: str, ciphertext: bytes) -> bytes:
        require_ciphertext(self._encryption, ciphertext)
        purpose = _purpose_for_key(key)
        context = _crypto_context(scope, key, purpose)
        aad = _aad(scope, key, purpose)
        try:
            return self._encryption.decrypt(ciphertext, context=context, aad=aad)
        except Exception as exc:
            raise BackendError(f"kv decryption failed: key={key!r} purpose={purpose!r}") from exc


def _raw_kv_store(config: Any) -> KVStore:
    raw = config.params.get("raw_kv_store")
    if raw is None:
        raise ValidationError("kv_store.encrypted params.raw_kv_store 必须配置")
    if isinstance(raw, str) and raw == config.name:
        raise ValidationError("kv_store.encrypted params.raw_kv_store 不能指向自身")
    return KvProducer.dep(config, param_name="raw_kv_store")


@KvProducer.register("encrypted")
def _build(config):
    return EncryptedKVStore(
        raw=_raw_kv_store(config),
        encryption=CryptographyProducer.dep(config),
    )
