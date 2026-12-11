# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""F09：``ConditionalKV`` 契约的真后端集成测试（PG / Redis）。

默认跳过；需要环境：

- PostgreSQL：``AGENT_MEMORY_TEST_PG_DSN``（如 ``postgresql://user:pass@host:5432/db``）
- Redis：``AGENT_MEMORY_TEST_REDIS_PORT``（默认 6300）

两个后端必须各自满足 F09 D6 的原子条件操作与存储侧时间语义。
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from jiuwen_memory.common._support import scope_segments
from jiuwen_memory.common.errors import BackendError, ConflictError
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.storage.kv_impl.encrypted_kv_store import EncryptedKVStore
from jiuwen_memory.storage.kv_impl.postgres_kv import PostgresKVStore
from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore
from tests.integration.storage.fixtures import make_redis_test_store

pytestmark = pytest.mark.integration

PG_DSN = os.getenv("AGENT_MEMORY_TEST_PG_DSN", "")
REDIS_HOST = os.getenv("AGENT_MEMORY_TEST_REDIS_HOST", "localhost")
REDIS_PORT = int(os.getenv("AGENT_MEMORY_TEST_REDIS_PORT", "6300"))


def _require_postgres() -> None:
    asyncpg = pytest.importorskip("asyncpg")
    if not PG_DSN:
        pytest.skip("AGENT_MEMORY_TEST_PG_DSN is not configured")

    async def probe() -> None:
        conn = await asyncpg.connect(PG_DSN, timeout=3)
        try:
            await conn.fetchval("SELECT 1")
        finally:
            await conn.close()

    try:
        asyncio.run(probe())
    except Exception as exc:
        pytest.skip(f"PostgreSQL unavailable: {exc}")


@pytest.fixture(scope="module")
def pg_store():
    _require_postgres()
    table = f"agent_memory_shard_it_{uuid.uuid4().hex[:8]}"
    store = PostgresKVStore(dsn=PG_DSN, table=table, auto_create_schema=True)
    store.health()
    yield store
    from jiuwen_memory.storage._support import wrap_backend

    with wrap_backend("drop shard conditional test table"):
        getattr(store, "_execute")(f"DROP TABLE IF EXISTS {getattr(store, '_table_ref')}")
    store.close()


@pytest.fixture(scope="module")
def redis_store(request: pytest.FixtureRequest) -> RedisKVStore:
    pytest.importorskip("redis")
    store = make_redis_test_store(REDIS_HOST, REDIS_PORT)
    request.addfinalizer(store.close)
    try:
        store.health()
    except Exception as exc:  # pragma: no cover - 环境相关
        pytest.skip(f"redis unavailable on {REDIS_HOST}:{REDIS_PORT}: {exc}")
    return store


@pytest.fixture(params=["postgres", "redis"])
def store(request):
    if request.param == "postgres":
        return request.getfixturevalue("pg_store")
    return request.getfixturevalue("redis_store")


@pytest.mark.parametrize("store", ["postgres"], indirect=True)
def test_conditional_create_replace_delete(store) -> None:
    scope = Scope(org=f"shard-it-{uuid.uuid4().hex[:8]}", user="u1")
    key = "/__shard_placement/unit-1"
    first = b'{"status":"pending","token":"t1"}'
    second = b'{"status":"active","token":"t1"}'

    store.create_if_absent(scope, key, first)
    with pytest.raises(ConflictError):
        store.create_if_absent(scope, key, second)

    with pytest.raises(ConflictError):
        store.replace_if_value(scope, key, b"stale", second)
    store.replace_if_value(scope, key, first, second)
    assert store.read_many(scope, [key]) == {key: second}

    assert store.delete_if_value(scope, key, first) is False
    assert store.delete_if_value(scope, key, second) is True
    assert store.read_many(scope, [key]) == {}


def test_read_many_is_partial(store) -> None:
    scope = Scope(org=f"shard-it-{uuid.uuid4().hex[:8]}", user="u1")
    store.create_if_absent(scope, "k1", b"v1")
    assert store.read_many(scope, ["k1", "missing"]) == {"k1": b"v1"}
    assert store.delete_if_value(scope, "k1", b"v1") is True


@pytest.fixture
def atomic_batch_keys(store):
    first = Scope(org=f"batch-it-{uuid.uuid4().hex}", user="u1", session="a")
    second = replace(first, session="b")
    yield first, second
    for scope in (first, second):
        for key in ("shared", "repair"):
            store.delete(scope, key)


@pytest.mark.parametrize("encrypted", [False, True])
def test_atomic_batch_rolls_back_and_distinguishes_empty_from_absent(
    store, atomic_batch_keys, privacy_crypto, encrypted,
):
    kv = EncryptedKVStore(store, privacy_crypto) if encrypted else store
    first, second = atomic_batch_keys
    kv.insert(first, "shared", b"")
    kv.insert(second, "shared", b"other")
    changes = [
        (first, "shared", b"", b"merged"),
        (second, "shared", None, b"wrong"),
        (second, "repair", None, b"repair"),
    ]
    assert not kv.compare_and_swap_many(changes)
    assert kv.get(first, "shared") == b""
    assert kv.get(second, "shared") == b"other"
    assert not kv.exists(second, "repair")
    changes[1] = (second, "shared", b"other", b"archived")
    assert kv.compare_and_swap_many(changes)
    assert kv.get(first, "shared") == b"merged"
    assert kv.get(second, "shared") == b"archived"
    assert kv.get(second, "repair") == b"repair"
    if encrypted:
        assert store.get(second, "shared") != b"archived"


def test_atomic_batch_treats_expired_keys_as_absent(store, atomic_batch_keys):
    first, second = atomic_batch_keys
    store.insert(first, "shared", b"old", ttl=0.03)
    store.insert(second, "shared", b"current")
    deadline = time.monotonic() + 3
    while store.exists(first, "shared"):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert store.compare_and_swap_many([
        (first, "shared", None, b"renewed"),
        (second, "shared", b"current", b"replaced"),
    ])
    assert store.get(first, "shared") == b"renewed"
    assert store.remaining_ttl(first, "shared") == 0.0
    assert store.get(second, "shared") == b"replaced"


def test_concurrent_atomic_batches_only_one_wins(store, atomic_batch_keys):
    first, second = atomic_batch_keys
    store.insert(first, "shared", b"old")
    store.insert(second, "shared", b"old")
    barrier = threading.Barrier(2)

    def compete(scopes, value):
        barrier.wait(timeout=5)
        writes = [(scope, "shared", b"old", value) for scope in scopes]
        return store.compare_and_swap_many(writes)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(compete, [first, second], b"a")
        b = pool.submit(compete, [second, first], b"b")
        assert sorted([a.result(timeout=10), b.result(timeout=10)]) == [False, True]
    assert store.get(first, "shared") == store.get(second, "shared")
    assert store.get(first, "shared") in {b"a", b"b"}


def test_atomic_batch_write_exception_rolls_back(store, atomic_batch_keys):
    first, second = atomic_batch_keys
    store.insert(first, "shared", b"old")
    if isinstance(store, PostgresKVStore):
        store.insert(second, "shared", b"other")
        # The test table is dedicated to this suite. Reject the second replacement in SQL.
        execute = getattr(store, "_execute")
        table = getattr(store, "_table_ref")
        execute(
            f"ALTER TABLE {table} ADD CONSTRAINT reject_batch_value "
            "CHECK (value <> decode('72656a656374', 'hex'))",
        )
        try:
            with pytest.raises(BackendError):
                store.compare_and_swap_many([
                    (first, "shared", b"old", b"new"),
                    (second, "shared", b"other", b"reject"),
                ])
            assert store.get(second, "shared") == b"other"
        finally:
            execute(f"ALTER TABLE {table} DROP CONSTRAINT reject_batch_value")
    else:
        key = ":".join((*scope_segments(second), "shared"))
        store.client.rpush(key, b"wrong type")
        with pytest.raises(BackendError):
            store.compare_and_swap_many([
                (first, "shared", b"old", b"new"),
                (second, "shared", None, b"reject"),
            ])
        assert store.client.lrange(key, 0, -1) == [b"wrong type"]
    assert store.get(first, "shared") == b"old"


def test_store_side_clock(store) -> None:
    assert store.now() > 0


def test_concurrent_create_only_one_wins(store) -> None:
    scope = Scope(org=f"shard-it-{uuid.uuid4().hex[:8]}", user="u1")
    key = "/__shard_placement/race"
    barrier = threading.Barrier(2)
    results: list[str] = []

    def worker() -> None:
        barrier.wait()
        try:
            store.create_if_absent(scope, key, b"claimed")
            results.append("ok")
        except ConflictError:
            results.append("conflict")

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count("ok") == 1
    assert store.delete_if_value(scope, key, b"claimed") is True
