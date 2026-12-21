# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise WATCH transaction boundaries with real Redis replies and connection pools."""

import asyncio
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

import pytest

from jiuwen_memory.common.errors import BackendError
from jiuwen_memory.common.lock.lock_impl.redis_lock import RedisLockProvider
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.storage._support import scope_namespace
from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore
from tests.integration.storage.fixtures import redis_test_client
from tests.support.whitebox import private_method

pytestmark = pytest.mark.integration


@pytest.fixture(name="target")
def target_fixture():
    with redis_test_client() as service:
        yield service, Scope(org="watch-it-" + secrets.token_hex(10), space="s", user="u")


@pytest.fixture(name="kv")
def kv_fixture(target):
    service, scope = target
    with closing(RedisKVStore(
        url=service.url, redis_lua=False, space_query_index=False,
        max_connections=1,
    )) as store:
        store.insert(scope, "cas", b"initial", ttl=60)
        try:
            yield store
        finally:
            store.delete(scope, "cas")


def test_conflicting_exec_retries_after_both_read_initial_value(target, kv):
    service, scope = target
    barrier = threading.Barrier(2)

    def compete(store, replacement):
        # This pool has one connection. Observe only this contender's driver replies.
        with store.client.client() as leased:
            connection = leased.connection
        read = connection.read_response
        replies = []

        def observe(*args, **kwargs):
            reply = read(*args, **kwargs)
            replies.append(reply)
            if reply == b"initial":
                barrier.wait(timeout=5)
            return reply

        with patch.object(connection, "read_response", observe):
            won = store.compare_exchange(scope, "cas", b"initial", replacement)
        return replacement, won, replies

    with closing(RedisKVStore(
        url=service.url, redis_lua=False, space_query_index=False, max_connections=1,
    )) as other, ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(compete, kv, b"first")
        second = pool.submit(compete, other, b"second")
        results = [first.result(), second.result()]

    assert sum(won for _, won, _ in results) == 1
    winner, _, committed = next(result for result in results if result[1])
    _, _, aborted = next(result for result in results if not result[1])
    assert [b"OK"] in committed
    assert aborted.count(None) == 1  # Redis returned a null EXEC array.
    assert winner in aborted[aborted.index(None) + 1:]  # The retry read the winner's bytes.
    assert kv.get(scope, "cas") == winner


def test_unconfirmed_exec_is_not_retried(target, kv):
    from redis.exceptions import ConnectionError as RedisConnectionError

    _, scope = target
    with kv.client.client() as leased:
        connection = leased.connection
    send = connection.send_command
    commands = []

    def discard_exec_reply(command, *args, **kwargs):
        commands.append(command)
        send(command, *args, **kwargs)
        if command == "EXEC":
            # Consume the commit reply before AM can read it. QUIT closes this
            # socket on the server so AM sees a real driver disconnect on read.
            assert connection.read_response() == [b"OK"]
            send("QUIT", check_health=False)
            assert connection.read_response() == b"OK"

    with patch.object(connection, "send_command", discard_exec_reply):
        with pytest.raises(BackendError) as caught:
            kv.compare_exchange(scope, "cas", b"initial", b"committed")
    assert isinstance(caught.value.__cause__, RedisConnectionError)
    assert commands.count("WATCH") == commands.count("EXEC") == 1
    assert kv.get(scope, "cas") == b"committed"


def test_cancel_after_queued_returns_clean_connection_to_single_slot_pool(target):
    service, scope = target
    provider = RedisLockProvider(url=service.url, redis_lua=False, max_connections=1)
    key = provider.build_key(scope, "write")

    async def scenario():
        async with private_method(provider, "_borrow_loop_client")() as entry:
            handle = await provider.acquire(scope, "write")
            async with entry.client.client() as leased:
                connection = leased.connection
            read = connection.read_response
            queued = asyncio.Event()

            async def pause_after_queued(*args, **kwargs):
                reply = await read(*args, **kwargs)
                if reply in ("QUEUED", b"QUEUED"):
                    queued.set()
                    await asyncio.Future()
                return reply

            with patch.object(connection, "read_response", pause_after_queued):
                task = asyncio.create_task(provider.release(handle))
                try:
                    await asyncio.wait_for(queued.wait(), timeout=5)
                finally:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task

            assert service.client.get(key) == handle.token.encode()
            await provider.release(handle)
            assert service.client.get(key) is None

    try:
        asyncio.run(scenario())
    finally:
        service.client.delete(key)


@pytest.mark.parametrize("method", [
    "insert", "create_if_absent", "compare_and_swap", "compare_and_swap_many",
    "compare_exchange", "replace_if_value", "delete_if_value",
])
def test_conditional_write_does_not_replay_lost_success(target, method):
    from redis.backoff import NoBackoff
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.retry import Retry

    service, scope = target
    with closing(RedisKVStore(
        url=service.url, space_query_index=False, max_connections=1,
        retry=Retry(NoBackoff(), 1), retry_on_error=[RedisConnectionError],
    )) as store:
        if method not in ("insert", "create_if_absent"):
            store.insert(scope, "key", b"old")
        with store.client.client() as leased:
            connection = leased.connection
        read = connection.read_response
        send = connection.send_command
        commands = []

        def record(command, *args, **kwargs):
            commands.append(command)
            return send(command, *args, **kwargs)

        def lose_reply(*args, **kwargs):
            reply = read(*args, **kwargs)
            if commands[-1] in ("EVAL", "SET", "GET") and commands.count(commands[-1]) == 1:
                if commands[-1] != "GET":
                    assert reply in (1, b"OK")
                connection.disconnect()
                raise RedisConnectionError("lost confirmed server reply")
            return reply

        try:
            with (
                patch.object(connection, "send_command", record),
                patch.object(connection, "read_response", lose_reply),
            ):
                with pytest.raises(BackendError) as caught:
                    if method == "compare_and_swap_many":
                        store.compare_and_swap_many([(scope, "key", b"old", b"new")])
                    elif method in ("insert", "create_if_absent"):
                        getattr(store, method)(scope, "key", b"new")
                    elif method == "delete_if_value":
                        store.delete_if_value(scope, "key", b"old")
                    else:
                        getattr(store, method)(scope, "key", b"old", b"new")
                assert isinstance(caught.value.__cause__, RedisConnectionError)
                assert commands.count("EVAL") + commands.count("SET") == 1
                expected = None if method == "delete_if_value" else b"new"
                assert store.client.get(f"{scope_namespace(scope)}:key") == expected
                assert commands.count("GET") == 2
        finally:
            store.delete(scope, "key")
