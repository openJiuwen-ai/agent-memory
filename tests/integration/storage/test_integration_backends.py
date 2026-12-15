"""Redis KV 集成测试，覆盖读写、Scope 隔离及维护操作。

Redis 默认监听 ``localhost:6300``，可用 ``AGENT_MEMORY_TEST_REDIS_PORT`` 覆盖。
每个测试模块探测 Redis 一次。每个用例使用独立的 Scope 并负责清理。
"""

from __future__ import annotations

import os
import uuid

import pytest

from jiuwen_memory.common.errors import NotFoundError
from jiuwen_memory.common.type_def import (
    Scope,
)
from jiuwen_memory.storage._support import scope_namespace, scope_segments
from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore
from tests.integration.storage.fixtures import make_redis_test_store

REDIS_PORT = int(os.getenv("AGENT_MEMORY_TEST_REDIS_PORT", "6300"))


@pytest.fixture(scope="module")
def redis_store(request: pytest.FixtureRequest) -> RedisKVStore:
    pytest.importorskip("redis")
    store = make_redis_test_store("localhost", REDIS_PORT)
    request.addfinalizer(store.close)
    try:
        store.health()
    except Exception as exc:
        pytest.skip(f"redis unreachable on :{REDIS_PORT}: {exc}")
    return store


@pytest.fixture
def kv(redis_store: RedisKVStore):
    """为每个用例创建独立 Scope，并在结束后清理该命名空间。"""
    scope = Scope(org="itest", user=uuid.uuid4().hex)
    yield redis_store, scope
    prefix = scope_namespace(scope) + ":*"
    for key in redis_store.client.scan_iter(match=prefix):
        redis_store.client.delete(key)


def test_kv_full_crud_lifecycle(kv):
    store, scope = kv
    store.insert(scope, "k", b"v1")
    assert store.exists(scope, "k") is True
    assert store.get(scope, "k") == b"v1"
    store.update(scope, "k", b"v2")
    assert store.get(scope, "k") == b"v2"
    store.delete(scope, "k")
    assert store.exists(scope, "k") is False
    with pytest.raises(NotFoundError):
        store.get(scope, "k")


def test_redis_conditional_private_state_and_recovery(kv, privacy_crypto):
    from jiuwen_memory.storage.privacy_impl import EncryptedPrivacyStore, KVPrivacyStore
    from tests.unit.storage.test_kv_compare_and_swap import (
        test_cas_distinguishes_absent_empty_mismatch_update_and_delete as cas_contract,
    )
    from tests.unit.storage.test_privacy_store import write_snapshot

    store, scope = kv
    # Contract uses a separate complete Scope; remove its key after exercising it.
    cas_contract(store)
    private = EncryptedPrivacyStore(KVPrivacyStore(store), privacy_crypto)
    try:
        snapshot = write_snapshot(private, scope=scope)
        private.checkpoint(scope, snapshot.unit)
        private.delete(scope, [snapshot.unit])
        assert private.search(scope, [snapshot.unit]) == []
    finally:
        private.delete(scope, None)


def test_kv_scope_isolation(kv):
    store, scope = kv
    other = Scope(org="itest", user=uuid.uuid4().hex)
    try:
        store.insert(scope, "shared", b"mine")
        store.insert(other, "shared", b"theirs")  # 同名 key 不冲突
        assert store.get(scope, "shared") == b"mine"
        assert store.get(other, "shared") == b"theirs"
        store.delete(scope, "shared")
        assert store.exists(scope, "shared") is False
        assert store.get(other, "shared") == b"theirs"  # 互不影响
    finally:
        store.delete(other, "shared")


def test_legacy_key_whose_org_is_the_version_token_stays_invisible(redis_store):
    """升级前的合法键（org="v2"、逻辑键含 ":"）不能被枚举成别的 scope，也不能被点读。"""
    unique = uuid.uuid4().hex
    legacy_scope = Scope(org="v2", space=unique, user="u", agent="a", session="s")
    legacy_key = ":".join((*scope_segments(legacy_scope), "/memory:legacy"))
    client = redis_store.client
    client.set(legacy_key, b"legacy")
    try:
        # 裸 "v2" 版本分量会把历史键解析成 org=unique 的幽灵 scope
        assert unique not in {scope.org for scope in redis_store.scopes()}
        with pytest.raises(NotFoundError):
            redis_store.get(legacy_scope, "/memory:legacy")
    finally:
        client.delete(legacy_key)


def test_redis_bounded_maintenance_iteration_and_resume(kv):
    store, scope = kv
    for index in range(135):
        store.insert(scope, f"/memory/{index:04d}", b"value")
    store.insert(scope, "/memory/oversized", b"x" * 128)
    records = store.migration_records(scope, max_value_bytes=16)
    first = next(records)
    records.close()
    store.delete(scope, first.key)
    remaining = list(store.migration_records(scope, after=first.cursor, max_value_bytes=16))
    # SCAN may repeat keys; the maintenance CAS is idempotent, but must never miss survivors.
    keys = {record.key for record in remaining}
    assert keys == ({f"/memory/{index:04d}" for index in range(135)} | {"/memory/oversized"}) - {
        first.key
    }
    assert all(record.value is None for record in remaining if record.key.endswith("oversized"))
