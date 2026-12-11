# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""common.redis_compat 的单元测试：EVAL 禁用分类、memo、watch_cas、惰性降级。

无 Lua 语义用 fakeredis 跑真 WATCH/MULTI/EXEC（无需 lupa）；禁用环境用自制
假件模拟「EVAL/EVALSHA 一律 unknown command」。契约有异步形态，本仓未装
pytest-asyncio，沿用既有约定：同步用例内 ``asyncio.run``。
"""

import asyncio
import gc
import weakref
from contextlib import asynccontextmanager, contextmanager
from unittest.mock import AsyncMock, Mock

import pytest
from fakeredis import FakeRedis
from fakeredis.aioredis import FakeRedis as AsyncFakeRedis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import NoPermissionError, ResponseError

from jiuwen_memory.common.errors import BackendError, ValidationError
from jiuwen_memory.common.redis_compat import (
    backoff_delay,
    eval_disabled_error,
    eval_or_watch,
    eval_or_watch_async,
    execute_watched,
    execute_watched_async,
    is_eval_disabled,
    mark_eval_disabled,
    parse_lua_mode,
    watch_cas,
    watch_cas_async,
    watched_pipeline,
    watched_pipeline_async,
)

pytestmark = pytest.mark.unit


class _EvalDisabledClient:
    """模拟 ``rename-command EVAL ""`` 的客户端：脚本命令一律 unknown command。"""

    def __init__(self) -> None:
        self.eval_calls = 0

    def eval(self, *args: object) -> object:
        self.eval_calls += 1
        raise ResponseError("unknown command 'EVAL', with args beginning with:")


# ------------------------------------------------------------------ 分类器


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("unknown command 'EVAL', with args beginning with:", True),
        ("unknown command 'EVALSHA'", True),
        ("NOPERM this user has no permissions to run the 'eval' command", True),
        ("User u1 has no permissions to run the 'evalsha' command", True),
        ("unknown command 'GET', with args beginning with: 'eval'", False),
        ("User eval has no permissions to run the 'get' command", False),
        ("WRONGTYPE Operation against a key holding the wrong kind of value", False),
        ("unknown command 'WRONGCMD'", False),
        ("connection reset by peer", False),
    ],
)
def test_eval_disabled_error_classifies_by_message(message: str, expected: bool) -> None:
    assert eval_disabled_error(ResponseError(message)) is expected


def test_key_denial_does_not_memoize_or_change_future_requests() -> None:
    client = _EvalDisabledClient()

    def denied_key():
        raise NoPermissionError("No permissions to access a key")

    with pytest.raises(NoPermissionError):
        eval_or_watch(client, denied_key, lambda: pytest.fail("unexpected fallback"))
    assert not is_eval_disabled(client)
    assert eval_or_watch(client, lambda: "from-eval", lambda: "from-watch") == "from-eval"


# ------------------------------------------------------------------ 开关强制转换


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, True),
        (False, False),
        ("true", True),
        ("false", False),
        ("on", True),
        ("off", False),
        ("  TrUe ", True),
        (" FaLsE  ", False),
        ("  ON ", True),
        (" Off  ", False),
    ],
)
def test_parse_lua_mode_accepts_bool_and_switch_strings(value: object, expected: bool) -> None:
    assert parse_lua_mode(value) is expected


@pytest.mark.parametrize("value", ["1", "yes", "", None, 1, "enabled"])
def test_parse_lua_mode_rejects_invalid(value: object) -> None:
    with pytest.raises(ValidationError):
        parse_lua_mode(value)


# ------------------------------------------------------------------ memo


class _MemoClient:
    """可弱引用的占位 client（object() 实例不支持弱引用）。"""


def test_memo_is_per_client_and_weakly_held() -> None:
    client_a, client_b = _MemoClient(), _MemoClient()
    mark_eval_disabled(client_a)
    assert is_eval_disabled(client_a)
    assert not is_eval_disabled(client_b)

    ref = weakref.ref(client_a)
    del client_a
    gc.collect()
    assert ref() is None  # 弱引用：client 回收后 memo 自动出集


def test_memo_can_be_marked_false() -> None:
    client = _MemoClient()
    mark_eval_disabled(client)
    mark_eval_disabled(client, disabled=False)
    assert not is_eval_disabled(client)


# ------------------------------------------------------------------ watch_cas（同步）


@pytest.mark.parametrize("decode", [True, False])
def test_watch_cas_executes_queue_on_token_match(decode: bool) -> None:
    client = FakeRedis(decode_responses=decode)
    client.set("k", "v1")
    result = watch_cas(client, "k", "v1", "SET", "k", "v2")
    assert result == (["OK"] if decode else [b"OK"])
    assert client.get("k") == ("v2" if decode else b"v2")


def test_watch_cas_compares_binary_value_on_decoding_client() -> None:
    client = FakeRedis(decode_responses=True)
    client.set("k", b"\xff")
    assert watch_cas(client, "k", b"\xff", "DEL", "k") == [1]


def test_watch_cas_skips_write_on_token_mismatch() -> None:
    client = FakeRedis()
    client.set("k", "v1")
    # 空 list = token 不匹配（未写），与 None（WatchError，可重试）可区分
    result = watch_cas(client, "k", "other", "SET", "k", "v2")
    assert result == []
    assert client.get("k") == b"v1"


def test_watch_cas_delete_branch() -> None:
    client = FakeRedis()
    client.set("k", "v1")
    result = watch_cas(client, "k", "v1", "DEL", "k")
    assert result == [1]
    assert client.get("k") is None


def test_watch_cas_returns_none_on_watch_error() -> None:
    client = FakeRedis()
    client.set("k", "v1")

    with watched_pipeline(client, "k") as session:
        client.set("k", "winner")
        assert execute_watched(session, "SET", "k", "v2") is None
    assert client.get("k") == b"winner"


def test_lost_exec_reply_reports_backend_error(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeRedis()
    client.set("k", "old")

    # Let the real driver commit, then simulate loss of its reply while WATCH is active.
    connection_class = client.connection_pool.connection_class
    read_response = connection_class.read_response

    def lose_exec_reply(self, *args, **kwargs):
        response = read_response(self, *args, **kwargs)
        if isinstance(response, list):  # EXEC is the only array reply in this operation
            raise RedisConnectionError("lost EXEC reply")
        return response

    monkeypatch.setattr(connection_class, "read_response", lose_exec_reply)
    with pytest.raises(BackendError):
        watch_cas(client, "k", "old", "SET", "k", "new")
    assert client.get("k") == b"new"


# ------------------------------------------------------------------ watch_cas（异步）


def test_watch_cas_async_executes_on_match() -> None:
    async def scenario() -> None:
        client = AsyncFakeRedis()
        await client.set("k", "v1")
        result = await watch_cas_async(client, "k", "v1", "SET", "k", "v2")
        assert result == [b"OK"]
        assert await client.get("k") == b"v2"

    asyncio.run(scenario())


def test_watch_cas_async_returns_none_on_mismatch() -> None:
    async def scenario() -> None:
        client = AsyncFakeRedis()
        await client.set("k", "v1")
        result = await watch_cas_async(client, "k", "other", "DEL", "k")
        assert result == []
        assert await client.get("k") == b"v1"

    asyncio.run(scenario())


def test_watch_cas_async_returns_none_on_watch_error() -> None:
    async def scenario() -> None:
        client = AsyncFakeRedis()
        await client.set("k", "v1")
        async with watched_pipeline_async(client, "k") as session:
            await client.set("k", "winner")
            assert await execute_watched_async(session, "SET", "k", "v2") is None
        assert await client.get("k") == b"winner"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("replies", "error", "expected_commands"),
    [
        ([b"OK", ResponseError("MULTI denied")], ResponseError, ["WATCH", "MULTI"]),
        ([b"OK", b"OK", b"unexpected"], BackendError, ["WATCH", "MULTI", "GET"]),
        ([b"OK", b"OK", b"QUEUED", []], BackendError, ["WATCH", "MULTI", "GET", "EXEC"]),
        (
            [b"OK", b"OK", b"QUEUED", [ResponseError("command failed")]],
            ResponseError,
            ["WATCH", "MULTI", "GET", "EXEC"],
        ),
    ],
)
@pytest.mark.parametrize("asynchronous", [False, True])
def test_staged_transaction_discards_connection_on_error(
    replies: list, error: type[Exception], expected_commands: list[str], asynchronous: bool
) -> None:
    connection = Mock()
    if asynchronous:
        @asynccontextmanager
        async def async_lease():
            yield Mock(connection=connection)

        client = Mock(client=async_lease)
        connection.send_command = AsyncMock()
        connection.read_response = AsyncMock(side_effect=replies)
        connection.disconnect = AsyncMock()

        async def scenario() -> None:
            async with watched_pipeline_async(client, "key") as session:
                await execute_watched_async(session, "GET", "key")

        with pytest.raises(error):
            asyncio.run(scenario())
        connection.disconnect.assert_awaited_once_with(nowait=True)
    else:
        @contextmanager
        def sync_lease():
            yield Mock(connection=connection)

        client = Mock(client=sync_lease)
        connection.read_response.side_effect = replies
        with pytest.raises(error), watched_pipeline(client, "key") as session:
            execute_watched(session, "GET", "key")
        connection.disconnect.assert_called_once_with()

    assert [call.args[0] for call in connection.send_command.call_args_list] == expected_commands
    callback = connection.register_connect_callback.call_args.args[0]
    connection.deregister_connect_callback.assert_called_once_with(callback)


def test_async_cancellation_discards_pending_transaction_before_release() -> None:
    async def scenario() -> None:
        events = []
        connection = Mock()
        connection.send_command = AsyncMock()
        queued = asyncio.Event()

        async def queue_ack():
            queued.set()
            await asyncio.Future()

        replies = iter([b"OK", b"OK"])

        async def read(*, disable_decoding=False):
            reply = next(replies, None)
            return reply if reply else await queue_ack()

        connection.read_response = read
        connection.disconnect = AsyncMock(side_effect=lambda **kwargs: events.append("disconnect"))

        @asynccontextmanager
        async def lease():
            try:
                yield Mock(connection=connection)
            finally:
                events.append("release")

        async def get():
            async with watched_pipeline_async(Mock(client=lease), "k") as session:
                await execute_watched_async(session, "GET", "k")

        task = asyncio.create_task(get())
        await asyncio.wait_for(queued.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert events == ["disconnect", "release"]
        assert [call.args[0] for call in connection.send_command.call_args_list] == [
            "WATCH", "MULTI", "GET"
        ]

    asyncio.run(scenario())


def test_watch_guard_rejects_reconnect_and_releases_connection_for_reuse() -> None:
    client = FakeRedis()
    with pytest.raises(BackendError, match="reconnected"):
        with watched_pipeline(client, "k") as session:
            client.connection_pool.disconnect()
            session.command("GET", "k")
    assert client.set("k", "reused")


@pytest.mark.parametrize("asynchronous", [False, True])
def test_legacy_connect_hook_restored_after_interrupted_lease(asynchronous: bool) -> None:
    original_connect = Mock()
    connection = Mock(redis_connect_func=original_connect, deregister_connect_callback=None)

    if asynchronous:
        @asynccontextmanager
        async def async_lease():
            yield Mock(connection=connection)

        connection.send_command = AsyncMock()
        connection.read_response = AsyncMock(return_value=b"OK")
        connection.disconnect = AsyncMock()

        async def scenario() -> None:
            async with watched_pipeline_async(Mock(client=async_lease), "k"):
                connection.redis_connect_func(connection)

        with pytest.raises(BackendError, match="reconnected"):
            asyncio.run(scenario())
    else:
        @contextmanager
        def sync_lease():
            yield Mock(connection=connection)

        connection.read_response.return_value = b"OK"
        with pytest.raises(BackendError, match="reconnected"):
            with watched_pipeline(Mock(client=sync_lease), "k"):
                connection.redis_connect_func(connection)

    assert connection.redis_connect_func is original_connect
    connection.register_connect_callback.assert_not_called()


# ------------------------------------------------------------------ 惰性降级


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(
    ("message", "reason"),
    [
        (
            "unknown command 'EVAL', with args beginning with: 'private-key' 'private-token'",
            "unknown_command",
        ),
        (
            "User private-account has no permissions to run the 'evalsha' command",
            "permission_denied",
        ),
    ],
)
def test_fallback_log_only_contains_operation_and_reason(
    asynchronous: bool, message: str, reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Check what reaches the logger, before handlers and privacy filters.
    warning = Mock()
    monkeypatch.setattr("jiuwen_memory.common.redis_compat.logger.warning", warning)
    client = _MemoClient()
    error = ResponseError(message)
    if asynchronous:
        result = asyncio.run(
            eval_or_watch_async(
                client,
                AsyncMock(side_effect=error),
                AsyncMock(return_value="from-watch"),
                op="renew",
            )
        )
    else:
        result = eval_or_watch(
            client, Mock(side_effect=error), Mock(return_value="from-watch"), op="renew"
        )
    assert result == "from-watch"
    assert is_eval_disabled(client)
    warning.assert_called_once()
    template, *args = warning.call_args.args
    assert args == ["renew", reason]
    assert not warning.call_args.kwargs
    rendered = template % tuple(args)
    assert "renew" in rendered and reason in rendered
    assert "private-" not in rendered


def test_eval_or_watch_degrades_once_then_memoizes() -> None:
    client = _EvalDisabledClient()
    watch_calls = []

    def watch_call() -> str:
        watch_calls.append(1)
        return "from-watch"

    def eval_call() -> str:
        return client.eval("s", 1, "k")  # 真正调 client，才会触发禁用错误

    assert eval_or_watch(client, eval_call, watch_call, op="release") == "from-watch"
    assert client.eval_calls == 1
    assert is_eval_disabled(client)

    # memo 命中后不再尝试 eval
    assert eval_or_watch(client, eval_call, watch_call, op="release") == "from-watch"
    assert client.eval_calls == 1
    assert len(watch_calls) == 2


def test_eval_or_watch_propagates_unrelated_errors() -> None:
    client = _EvalDisabledClient()

    def bad_eval() -> str:
        raise ValueError("not a script denial")

    with pytest.raises(ValueError):
        eval_or_watch(client, bad_eval, lambda: "from-watch")
    assert not is_eval_disabled(client)


def test_eval_or_watch_uses_eval_when_available() -> None:
    # 正常客户端：eval 成功（这里用不抛错的假 eval 模拟），不 memo
    healthy = _MemoClient()
    assert eval_or_watch(healthy, lambda: "from-eval", lambda: "from-watch") == "from-eval"
    assert not is_eval_disabled(healthy)


def test_eval_or_watch_async_degrades_once_then_memoizes() -> None:
    client = _MemoClient()
    eval_calls = []
    watch_calls = []

    async def scenario() -> None:
        async def eval_call() -> str:
            eval_calls.append(1)
            raise ResponseError("unknown command 'EVAL'")

        async def watch_call() -> str:
            watch_calls.append(1)
            return "from-watch"

        first = await eval_or_watch_async(client, eval_call, watch_call, op="renew")
        assert first == "from-watch"
        second = await eval_or_watch_async(client, eval_call, watch_call, op="renew")
        assert second == "from-watch"

    asyncio.run(scenario())
    assert len(eval_calls) == 1
    assert len(watch_calls) == 2
    assert is_eval_disabled(client)


# ------------------------------------------------------------------ 退避


def test_backoff_delay_stays_within_cap() -> None:
    for attempt in range(6):
        delay = backoff_delay(attempt, base_ms=5.0, cap_ms=120.0)
        assert 0.0 <= delay <= 0.12


def test_backoff_delay_zero_attempt_can_be_zero() -> None:
    # attempt=0 的上界是 base_ms；全抖动允许 0
    for _ in range(50):
        assert 0.0 <= backoff_delay(0, base_ms=5.0, cap_ms=120.0) <= 0.005
