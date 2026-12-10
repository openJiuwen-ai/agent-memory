# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""RedisLockProvider 无 Lua 模式的单元测试：off 零脚本命令、惰性降级、开关强转。

通过 redis-py 的脚本注册和调用路径模拟 EVALSHA 被拒，WATCH/MULTI 由 fakeredis 承载。
契约是异步的，本仓未装 pytest-asyncio，沿用既有约定：同步用例内 ``asyncio.run``。
"""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from fakeredis.aioredis import FakeRedis as AsyncFakeRedis
from redis import asyncio as redis_asyncio
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError

from jiuwen_memory.common.errors import BackendError, ValidationError
from jiuwen_memory.common.lock.lock import LockHandle, LockProducer
from jiuwen_memory.common.lock.lock_impl.redis_lock import RedisLockProvider
from jiuwen_memory.common.redis_compat import is_eval_disabled
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.config import AssemblyContext

pytestmark = pytest.mark.unit

_URL = "redis://localhost:6379/0"
_SCOPE = Scope(org="acme", space="workspace", user="u1")
_NAME = "write"


@pytest.fixture
def redis_client(monkeypatch):
    client = AsyncFakeRedis(decode_responses=True)
    monkeypatch.setattr(client, "register_script", Mock(wraps=client.register_script))
    denied_evalsha = AsyncMock(side_effect=ResponseError("unknown command 'EVALSHA'"))
    monkeypatch.setattr(client, "evalsha", denied_evalsha)
    monkeypatch.setattr(client, "eval", AsyncMock(side_effect=AssertionError("unexpected EVAL")))
    script_load = AsyncMock(side_effect=AssertionError("unexpected SCRIPT LOAD"))
    monkeypatch.setattr(client, "script_load", script_load)
    monkeypatch.setattr(redis_asyncio.Redis, "from_url", Mock(return_value=client))
    return client


def test_lock_off_mode_never_registers_scripts(redis_client) -> None:
    provider = RedisLockProvider(url=_URL, redis_lua=False)

    async def scenario() -> None:
        await provider.health()
        handle = await provider.acquire(_SCOPE, _NAME, wait_timeout_ms=0)
        assert await provider.renew(handle) is True
        await provider.release(handle)
        assert await redis_client.get(handle.key) is None

    asyncio.run(scenario())
    redis_client.register_script.assert_not_called()
    redis_client.evalsha.assert_not_awaited()
    assert not is_eval_disabled(redis_client)


def test_lock_lua_mode_still_registers_scripts(redis_client) -> None:
    provider = RedisLockProvider(url=_URL)
    asyncio.run(provider.health())
    assert redis_client.register_script.call_count == 2


def test_lock_lazy_mode_degrades_on_denial_then_memoizes(redis_client) -> None:
    provider = RedisLockProvider(url=_URL)

    async def scenario() -> None:
        handle = await provider.acquire(_SCOPE, _NAME, wait_timeout_ms=0)
        assert await provider.renew(handle) is True
        assert is_eval_disabled(redis_client)
        assert await provider.renew(handle) is True
        await provider.release(handle)
        assert await redis_client.get(handle.key) is None
        renew_source, = (
            call.args[0] for call in redis_client.register_script.call_args_list
            if "PEXPIRE" in call.args[0]
        )
        renew_sha = AsyncFakeRedis.register_script(redis_client, renew_source).sha
        redis_client.evalsha.assert_awaited_once_with(
            renew_sha, 1, handle.key, handle.token, handle.lease_ms
        )

    asyncio.run(scenario())


def test_lock_fail_closed_on_backend_errors_even_in_off_mode(redis_client, monkeypatch) -> None:
    provider = RedisLockProvider(url=_URL, redis_lua=False)
    monkeypatch.setattr(
        redis_client.connection_pool, "get_connection",
        AsyncMock(side_effect=RedisConnectionError()),
    )
    handle = LockHandle(key="am:lock:v1:workspace:x", token="tok", lease_ms=30000)
    with pytest.raises(BackendError):
        asyncio.run(provider.renew(handle))


def test_lock_factory_coerces_redis_lua_flag(redis_client) -> None:
    off = LockProducer.build(
        "redis", {"url": _URL, "redis_lua": "off"}, AssemblyContext(), name="t1"
    )
    on = LockProducer.build("redis", {"url": _URL}, AssemblyContext(), name="t2")

    async def scenario() -> None:
        await off.health()
        redis_client.register_script.assert_not_called()
        await on.health()
        assert redis_client.register_script.call_count == 2

    asyncio.run(scenario())
    with pytest.raises(ValidationError):
        LockProducer.build(
            "redis", {"url": _URL, "redis_lua": "bogus"}, AssemblyContext(), name="t3"
        )


def test_lock_renew_false_when_pexpire_misses_on_stale_expiry(redis_client, monkeypatch) -> None:
    """EXEC reports zero keys affected by PEXPIRE."""
    provider = RedisLockProvider(url=_URL, redis_lua=False)

    async def scenario() -> None:
        handle = await provider.acquire(_SCOPE, _NAME)
        connection = redis_client.connection_pool.connection_class
        read_response = connection.read_response

        async def zero_affected(conn, *args, **kwargs):
            response = await read_response(conn, *args, **kwargs)
            return [0] if isinstance(response, list) else response

        monkeypatch.setattr(connection, "read_response", zero_affected)
        assert await provider.renew(handle) is False

    asyncio.run(scenario())


def test_lock_renew_stranger_token_is_false_and_extends_nothing(redis_client) -> None:
    provider = RedisLockProvider(url=_URL, redis_lua=False)
    key = "am:lock:v1:workspace:write"

    async def scenario() -> None:
        await redis_client.set(key, "other-token", px=30000)
        stranger = LockHandle(key=key, token="mine", lease_ms=60000)
        assert await provider.renew(stranger) is False
        assert 0 < await redis_client.pttl(key) <= 30000

    asyncio.run(scenario())


def test_lock_watch_path_with_decode_responses_true(redis_client) -> None:
    provider = RedisLockProvider(url=_URL, redis_lua=False)

    async def scenario() -> None:
        handle = await provider.acquire(_SCOPE, _NAME)
        assert await redis_client.get(handle.key) == handle.token
        assert await provider.renew(handle) is True
        await provider.release(handle)
        assert await redis_client.get(handle.key) is None

    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["renew", "release"])
@pytest.mark.parametrize("change", ["same_owner", "new_owner", "continuous_contention"])
def test_watch_conflict_rechecks_lock_owner(redis_client, monkeypatch, operation, change):
    async def scenario():
        provider = RedisLockProvider(url=_URL, redis_lua=False)
        handle = await provider.acquire(_SCOPE, _NAME)
        connection = redis_client.connection_pool.connection_class
        send = connection.send_command
        attempts = 0

        async def concurrent_write(conn, *args, **kwargs):
            nonlocal attempts
            if args[0] != "MULTI":
                return await send(conn, *args, **kwargs)
            attempts += 1
            if change == "new_owner":
                await redis_client.set(handle.key, "other", px=60000)
            elif attempts == 1 or change == "continuous_contention":
                await redis_client.pexpire(handle.key, 60000)
            return await send(conn, *args, **kwargs)

        monkeypatch.setattr(connection, "send_command", concurrent_write)
        action = provider.renew if operation == "renew" else provider.release
        if change == "continuous_contention":
            with pytest.raises(BackendError):
                await action(handle)
            assert await redis_client.get(handle.key) == handle.token
            return
        result = await action(handle)
        if change == "new_owner":
            assert await redis_client.get(handle.key) == "other"
            if operation == "renew":
                assert result is False
        elif operation == "renew":
            assert result is True
            assert await redis_client.get(handle.key) == handle.token
        else:
            assert await redis_client.get(handle.key) is None

    asyncio.run(scenario())


def test_watch_disconnect_during_release_raises_backend_error(redis_client, monkeypatch):
    async def scenario():
        provider = RedisLockProvider(url=_URL, redis_lua=False)
        handle = await provider.acquire(_SCOPE, _NAME)
        conn = redis_client.connection_pool.connection_class
        send = conn.send_command
        disconnected = False

        async def disconnect_before_get(self, *args, **kwargs):
            nonlocal disconnected
            if args[0] == "GET" and not disconnected:
                disconnected = True
                raise RedisConnectionError("lost connection after WATCH")
            return await send(self, *args, **kwargs)

        monkeypatch.setattr(conn, "send_command", disconnect_before_get)
        with pytest.raises(BackendError):
            await provider.release(handle)
        assert disconnected
        assert await redis_client.get(handle.key) == handle.token

    asyncio.run(scenario())
