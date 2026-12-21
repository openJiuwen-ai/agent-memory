# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""在独立的 Redis 实例上验证脚本禁用后的 KV 与锁行为。

普通实例由 AGENT_MEMORY_TEST_REDIS_URL 或 HOST/PORT 指定（默认 localhost:6300）；
禁脚本实例由 AGENT_MEMORY_TEST_REDIS_NO_LUA_URL 或 NO_LUA_PORT 指定（默认 6302）。
如需验证真实 ACL，将 AGENT_MEMORY_TEST_REDIS_ACL_ADMIN_URL 指向允许创建临时用户的测试实例。
"""

from __future__ import annotations

import asyncio
import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from urllib.parse import urlsplit, urlunsplit

import pytest

from jiuwen_memory.common.errors import BackendError, ConflictError
from jiuwen_memory.common.lock.lock import LockHandle
from jiuwen_memory.common.lock.lock_impl.redis_lock import RedisLockProvider
from jiuwen_memory.common.redis_compat import is_eval_disabled
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.storage._support import scope_namespace
from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore
from tests.integration.storage.fixtures import redis_test_client
from tests.support.whitebox import private, private_method

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def normal_redis():
    with redis_test_client() as endpoint:
        yield endpoint


@pytest.fixture(scope="module")
def banned_redis():
    with redis_test_client(no_lua=True) as endpoint:
        import redis

        client = endpoint.client

        for command, args in (("EVAL", ("return 1", 0)), ("EVALSHA", ("0" * 40, 0))):
            try:
                client.execute_command(command, *args)
            except redis.exceptions.NoPermissionError:
                continue
            except redis.ResponseError as exc:
                if "unknown command" in str(exc).lower() and command.lower() in str(exc).lower():
                    continue
                raise AssertionError(f"expected the test service to deny {command}") from exc
            pytest.fail(f"expected the test service to deny {command}")
        yield endpoint


@pytest.fixture(name="scope")
def scope_fixture():
    return Scope(org="no-lua-it-" + secrets.token_hex(10), space="s", user="u")


def redis_key(scope, key):
    return f"{scope_namespace(scope)}:{key}"


@contextmanager
def _store(url, db, scope, keys, *, redis_lua=True):
    store = RedisKVStore(url=url, redis_lua=redis_lua, space_query_index=False)
    try:
        yield store
    finally:
        try:
            db.delete(*(redis_key(scope, key) for key in keys))
        finally:
            store.close()


@pytest.mark.parametrize("decode", ["true", "false", "0"])
@pytest.mark.parametrize(
    ("db_fixture", "lua"),
    [("normal_redis", True), ("normal_redis", False), ("banned_redis", True)],
    ids=["lua", "explicit-off", "auto-fallback"],
)
def test_url_decode_responses_preserves_binary_kv(request, db_fixture, lua, decode, scope):
    service = request.getfixturevalue(db_fixture)
    parts = urlsplit(service.url)
    query = "&".join(filter(None, (parts.query, f"decode_responses={decode}")))
    url = parts._replace(query=query).geturl()
    key = "decode-query"
    with _store(url, service.client, scope, [key], redis_lua=lua) as store:
        store.create_if_absent(scope, key, b"old")
        assert store.compare_exchange(scope, key, b"old", b"\xff")
        assert store.get(scope, key) == b"\xff"
        assert store.migration_read(scope, key, max_value_bytes=1) == b"\xff"
        assert store.delete_if_value(scope, key, b"\xff")


def test_watched_key_expiry_aborts_transaction(normal_redis, scope):
    import redis

    db = normal_redis.client
    key = "am:it:expiry-watch:" + scope.org
    try:
        db.set(key, "v1", px=200)
        with db.pipeline() as pipe:
            pipe.watch(key)
            assert pipe.get(key) == b"v1"
            time.sleep(0.4)
            pipe.multi()
            pipe.set(key, "v2", px=5000)
            with pytest.raises(redis.WatchError):
                pipe.execute()
        assert db.pttl(key) == -2
    finally:
        db.delete(key)


@pytest.mark.parametrize(
    ("db_fixture", "lua"),
    [("normal_redis", False), ("banned_redis", True)],
    ids=["explicit-off", "banned-auto-fallback"],
)
def test_lock_roundtrip(request, db_fixture, lua, scope):
    service = request.getfixturevalue(db_fixture)
    db = service.client
    provider = RedisLockProvider(url=service.url, redis_lua=lua, wait_timeout_ms=1000)
    key = provider.build_key(scope, "write")

    async def scenario():
        async with private_method(provider, "_borrow_loop_client")() as entry:
            handle = await provider.acquire(scope, "write")
            assert await provider.renew(handle)
            if lua:
                assert is_eval_disabled(entry.client)
            stranger = LockHandle(key=key, token="not-mine", lease_ms=30000)
            await provider.release(stranger)
            assert db.get(key) == handle.token.encode()
            await provider.release(handle)
            assert db.get(key) is None

    try:
        asyncio.run(scenario())
    finally:
        db.delete(key)


@pytest.mark.parametrize("lua", [True, False], ids=["auto-fallback", "explicit-off"])
def test_lock_script_denial_is_cached_per_loop_client(banned_redis, scope, lua, monkeypatch):
    from redis.asyncio import Redis

    provider = RedisLockProvider(url=banned_redis.url, redis_lua=lua)
    key = provider.build_key(scope, "write")
    attempts = []
    evalsha = Redis.evalsha

    async def record(client, *args, **kwargs):
        attempts.append(client)
        return await evalsha(client, *args, **kwargs)

    monkeypatch.setattr(Redis, "evalsha", record)

    async def scenario():
        async with provider.guard(scope, "write", auto_renew=False) as handle:
            assert await provider.renew(handle)
            assert await provider.renew(handle)

    try:
        for count in (1, 2):
            asyncio.run(scenario())
            assert banned_redis.client.get(key) is None
            assert len(attempts) == (count if lua else 0)
        if lua:
            assert attempts[0] is not attempts[1]
    finally:
        banned_redis.client.delete(key)


@pytest.mark.parametrize("lua", [True, False], ids=["lua", "watch"])
def test_stale_handle_leaves_binary_owner_untouched(normal_redis, scope, lua):
    provider = RedisLockProvider(url=normal_redis.url, redis_lua=lua)
    key = provider.build_key(scope, "write")

    async def scenario():
        try:
            handle = await provider.acquire(scope, "write")
            normal_redis.client.set(key, b"\xff", px=30000)
            deadline = normal_redis.client.pexpiretime(key)
            assert not await provider.renew(handle, lease_ms=60000)
            await provider.release(handle)
            assert normal_redis.client.get(key) == b"\xff"
            assert normal_redis.client.pexpiretime(key) == deadline
        finally:
            await provider.close_connection()

    try:
        asyncio.run(scenario())
    finally:
        normal_redis.client.delete(key)


def test_concurrent_replace_only_one_wins(normal_redis, scope):
    key = "/__race/cas"
    with _store(normal_redis.url, normal_redis.client, scope, [key], redis_lua=False) as store:
        store.create_if_absent(scope, key, b"v0")
        barrier = threading.Barrier(2)

        def replace():
            barrier.wait(timeout=5)
            try:
                store.replace_if_value(scope, key, b"v0", b"v1")
                return "win"
            except ConflictError:
                return "conflict"

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(replace) for _ in range(2)]
            assert sorted(f.result() for f in futures) == ["conflict", "win"]
        assert store.get(scope, key) == b"v1"


@pytest.mark.parametrize("redis_lua", [True, False], ids=["auto-fallback", "explicit-off"])
def test_banned_server_kv(banned_redis, scope, redis_lua):
    keys = ["k1", "ttl", "k2", "mig", "big"]
    db = banned_redis.client
    with _store(banned_redis.url, db, scope, keys, redis_lua=redis_lua) as store:
        assert store.compare_and_swap(scope, "k1", None, b"v1")
        if redis_lua:
            assert is_eval_disabled(store.client)
        assert store.get(scope, "k1") == b"v1"
        assert store.compare_and_swap(scope, "k1", b"v1", None)
        assert store.compare_and_swap(scope, "k1", None, None)

        store.insert(scope, "ttl", b"v1", ttl=60)
        ttl_key = redis_key(scope, "ttl")
        deadline = db.pexpiretime(ttl_key)
        store.replace_if_value(scope, "ttl", b"v1", b"v2")
        assert db.pexpiretime(ttl_key) == deadline
        assert store.delete_if_value(scope, "ttl", b"v2")

        store.insert(scope, "k2", b"v1", ttl=30)
        exchange_key = redis_key(scope, "k2")
        deadline = db.pexpiretime(exchange_key)
        assert store.compare_exchange(scope, "k2", b"v1", b"v2")
        assert db.pexpiretime(exchange_key) == deadline
        assert store.compare_exchange(scope, "k2", b"v2", None)

        store.insert(scope, "mig", b"payload")
        assert store.migration_read(scope, "mig", max_value_bytes=64) == b"payload"
        store.insert(scope, "big", b"x" * 128)
        assert store.migration_read(scope, "big", max_value_bytes=64) is None


@pytest.mark.parametrize("redis_lua", [True, False], ids=["auto-fallback", "explicit-off"])
def test_banned_server_atomic_batch(banned_redis, scope, redis_lua):
    keys = ["existing", "new"]
    with _store(banned_redis.url, banned_redis.client, scope, keys, redis_lua=redis_lua) as store:
        store.insert(scope, "existing", b"\xff", ttl=60)
        assert store.compare_and_swap_many([
            (scope, "existing", b"\xff", b"\x80"),
            (scope, "new", None, b""),
        ])
        assert is_eval_disabled(store.client) is redis_lua
        assert store.get(scope, "existing") == b"\x80"
        assert store.remaining_ttl(scope, "existing") == 0
        assert store.get(scope, "new") == b""


def test_key_acl_rejection_keeps_lua_enabled(scope):
    """同一账号：越权键应报错；合法键继续使用 Lua，撤掉脚本权限后才切换。"""
    admin_url = os.getenv("AGENT_MEMORY_TEST_REDIS_ACL_ADMIN_URL")
    if admin_url is None:
        pytest.skip("requires AGENT_MEMORY_TEST_REDIS_ACL_ADMIN_URL")
    name = "am-no-lua-test-" + secrets.token_hex(10)
    password = secrets.token_urlsafe(24)
    key = redis_key(scope, "allowed")
    with redis_test_client(admin_url=admin_url) as service:
        admin = service.client
        parsed = urlsplit(admin_url)
        netloc = f"{name}:{password}@" + parsed.netloc.rsplit("@", 1)[-1]
        user_url = urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))
        admin.execute_command(
            "ACL", "SETUSER", name, "reset", "on", ">" + password, "~" + key,
            "+eval", "+get", "+set", "+watch", "+unwatch", "+multi", "+exec", "+select",
        )
        try:
            with _store(user_url, admin, scope, ["allowed", "denied"]) as store:
                with pytest.raises(BackendError):
                    store.compare_and_swap(scope, "denied", None, b"value")
                assert not is_eval_disabled(store.client)
                # 缺失到缺失只检查键，不需要 DEL 权限。
                assert store.compare_and_swap(scope, "allowed", None, None)
                assert store.compare_and_swap(scope, "allowed", None, b"value")
                assert not is_eval_disabled(store.client)
                admin.execute_command("ACL", "SETUSER", name, "-eval", "-evalsha", "+del")
                assert store.compare_and_swap(scope, "allowed", b"value", None)
                assert is_eval_disabled(store.client)
        finally:
            admin.acl_deluser(name)


@pytest.mark.parametrize("redis_lua", [False, True], ids=["explicit-off", "auto-fallback"])
@pytest.mark.parametrize("paused", [False, True], ids=["initial", "recovery"])
def test_banned_server_ingest_renewal(banned_redis, scope, redis_lua, paused, monkeypatch):
    from redis import Redis

    from jiuwen_memory.control.job_impl import ingest_store
    from jiuwen_memory.control.job_impl.ingest_job import InProcessIngestJobController

    monkeypatch.setattr(ingest_store, "LEASE_SECONDS", 3)
    attempts = []
    original = Redis.eval

    def record_eval(client, *args, **kwargs):
        owner = store.client
        assert owner.connection_pool is client.connection_pool
        attempts.append(owner)
        return original(client, *args, **kwargs)

    monkeypatch.setattr(Redis, "eval", record_eval)
    entered, finish = threading.Event(), threading.Event()

    def task():
        entered.set()
        assert finish.wait(10)
        return []

    db = banned_redis.client
    store = RedisKVStore(url=banned_redis.url, redis_lua=redis_lua, space_query_index=False)
    jobs = InProcessIngestJobController(kv=store, require_shared=True)
    leases = private(jobs, "_leases")
    leases.paused = paused
    probes = []
    submitter = threading.current_thread()
    renew = store.renew_leases

    def observe_renewal(keys, **options):
        result = renew(keys, **options)
        if threading.current_thread() is submitter:
            probes.extend(keys)
        return result

    monkeypatch.setattr(store, "renew_leases", observe_renewal)
    try:
        job = jobs.submit(scope=scope, payload_id="p", source_ref="s", task=task).job
        lease_key = f"/ingest/leases/{job.id}"
        assert probes == ([(scope, lease_key)] if paused else [])
        assert not leases.paused
        assert entered.wait(3)
        key = redis_key(scope, lease_key)
        expires = db.pexpiretime(key)
        assert expires > 0
        deadline = time.monotonic() + 5
        while db.pexpiretime(key) <= expires:
            assert time.monotonic() < deadline, "monitor did not extend the active lease"
            time.sleep(0.05)
        assert db.get(key) == b"active"
        assert jobs.status(job.id, scope=scope).status == "running"
        if redis_lua:
            assert attempts and all(is_eval_disabled(client) for client in attempts)
        else:
            assert not attempts
    finally:
        finish.set()
        jobs.close()
        for name, _ in store.scan(scope, "/ingest/"):
            store.delete(scope, name)
        store.close()
