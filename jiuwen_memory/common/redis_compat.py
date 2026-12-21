# Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All rights reserved.
"""Redis 脚本命令(EVAL/EVALSHA)被禁环境的兼容原语（WATCH/MULTI/EXEC 等价路径）。

共享 Redis 可通过命令重命名或 ACL 禁用 EVAL/EVALSHA。本模块提供 Redis KV 后端与
分布式锁后端共享的无 Lua 原语：

- :func:`eval_disabled_error`：识别服务端对脚本命令的两类拒绝
  （rename-command 的未知命令或 ACL 明确拒绝 EVAL/EVALSHA 命令）；
- 进程级 memo（按 client 对象弱引用）：首个拒绝命中后标记，后续调用直接走
  WATCH 路径，避免每拍重复撞墙刷错误日志；
- :func:`watch_cas` / :func:`watch_cas_async`：owner-token 校验式 CAS（锁
  release/renew 的无 Lua 等价物），同步/异步双形态；
- :func:`eval_or_watch` / :func:`eval_or_watch_async`：eval 优先、命中禁用
  错误即 memo 并改走 WATCH 的统一包装（惰性降级，非禁用类错误原样上抛）；
- :func:`parse_lua_mode`：``redis_lua`` 配置项的强制转换（bool 或
  true/false/on/off 字符串，非法值显式报错——显式声明优于静默兜底）；
- :func:`backoff_delay`：WatchError 乐观重试的全抖动退避。

等价性前提：Redis 事务（WATCH/MULTI/EXEC）与 Lua 同为单连接串行化执行；
本项目仅支持单机/主从（不支持 Cluster），无跨槽问题。被 WATCH 的键在
EXEC 前因 TTL 过期同样触发 abort（Redis ≥7 行为，有真机回归测试钉住），
与 Lua 的原子语义一致；WATCH 路径不引入新的崩溃窗口（写集全部入 MULTI）。
"""

from __future__ import annotations

import random
import re
import weakref
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

from jiuwen_memory.common.errors import BackendError, ValidationError
from jiuwen_memory.common.log import get_logger

logger = get_logger(__name__)

# redis-py strips the RESP error prefix on some server versions. Match the
# command position, since usernames, keys and the argument preview may contain "eval".
_SCRIPT_COMMAND = r"""['"`]eval(?:sha)?['"`]"""
_UNKNOWN_SCRIPT = re.compile(rf"^(?:ERR )?unknown command {_SCRIPT_COMMAND}(?:,|$)", re.I)
_DENIED_SCRIPT = re.compile(
    r"^(?:NOPERM )?(?:this user|user .+?) has no permissions to run the "
    rf"{_SCRIPT_COMMAND} command(?: or its subcommand)?[.]?$",
    re.I,
)

# 按 client 对象的进程级 memo（弱引用：client 关闭/GC 后自动出集，
# 天然适配 KV 后端按连接指纹重建 client 的行为）
_EVAL_DISABLED_CLIENTS: weakref.WeakSet[Any] = weakref.WeakSet()

_LUA_TRUE_MODES = frozenset({"true", "on"})
_LUA_FALSE_MODES = frozenset({"false", "off"})


def _eval_denial_reason(exc: Exception) -> str | None:
    """仅按命令位置识别脚本拒绝；返回可安全记录的固定原因。"""
    from redis.exceptions import ResponseError  # redis is optional until a Redis backend runs

    if not isinstance(exc, ResponseError):
        return None
    message = str(exc)
    if _UNKNOWN_SCRIPT.match(message):
        return "unknown_command"
    if _DENIED_SCRIPT.match(message):
        return "permission_denied"
    return None


def eval_disabled_error(exc: Exception) -> bool:
    """仅识别 Redis 对 EVAL/EVALSHA 命令本身的拒绝，其他 ACL 拒绝向上传播。"""
    return _eval_denial_reason(exc) is not None


def mark_eval_disabled(client: Any, disabled: bool = True) -> None:
    """标记/清除该 client 的脚本命令不可用（启动期主动置位或首撞后惰性标记）。"""
    if disabled:
        _EVAL_DISABLED_CLIENTS.add(client)
    else:
        _EVAL_DISABLED_CLIENTS.discard(client)


def is_eval_disabled(client: Any) -> bool:
    """该 client 是否已标记脚本命令禁用（memo 命中则无需再试 eval）。"""
    return client in _EVAL_DISABLED_CLIENTS


def parse_lua_mode(value: Any, *, param: str = "redis_lua") -> bool:
    """
    把 ``redis_lua`` 配置值强制转换为 bool；非法值显式报错。

    YAML/环境变量展开可能产出字符串（如 ``${REDIS_LUA:-on}``），接受
    bool 与 true/false/on/off（大小写不敏感）；其余一律 ValidationError。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _LUA_TRUE_MODES:
            return True
        if lowered in _LUA_FALSE_MODES:
            return False
    raise ValidationError(
        f"{param} 必须是 true/false/on/off（或布尔值），得到 {value!r}"
    )


def _as_bytes(value: Any) -> bytes | None:
    if value is None:
        return None
    return value.encode() if isinstance(value, str) else bytes(value)


class _WatchedSession:
    def __init__(self, connection: Any, command: Callable[..., Any]) -> None:
        self.connection = connection
        self.command = command
        self.finished = False

    # redis-py stores connect callbacks as WeakMethod and requires a bound method.
    @classmethod
    def reject_reconnect(cls, connection: Any) -> None:
        # redis-py may reconnect during send_command even with retries disabled.
        # A new socket has neither the original WATCH nor its acknowledged MULTI.
        raise BackendError("Redis reconnected during WATCH transaction")


@contextmanager
def _pin_watch(connection: Any, command: Callable[..., Any]) -> Iterator[_WatchedSession]:
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import TimeoutError as RedisTimeoutError

    session = _WatchedSession(connection, command)
    deregister = getattr(connection, "deregister_connect_callback", None)
    if deregister is None:
        # redis-py 5.0 can only clear *all* registered callbacks. Use its
        # connection hook for this exclusive lease, preserving other subscribers.
        original_connect = connection.redis_connect_func
        connection.redis_connect_func = session.reject_reconnect
    else:
        connection.register_connect_callback(session.reject_reconnect)
    try:
        yield session
    except (RedisConnectionError, RedisTimeoutError) as exc:
        raise BackendError("Redis WATCH transaction outcome could not be confirmed") from exc
    finally:
        if deregister is None:
            connection.redis_connect_func = original_connect
        else:
            deregister(session.reject_reconnect)


def _expect_status(reply: Any, status: str) -> None:
    if reply not in (status, status.encode("ascii")):
        raise BackendError(f"Redis WATCH transaction expected {status}")


@contextmanager
def watched_pipeline(client: Any, key: str, *other_keys: str) -> Iterator[_WatchedSession]:
    """租用独占连接，在同一服务端会话 WATCH、读取和提交；中途出错则断开连接。"""
    with client.client() as leased:
        connection = leased.connection

        def command(*args: Any, disable_decoding: bool = False) -> Any:
            connection.send_command(*args, check_health=False)
            return connection.read_response(disable_decoding=disable_decoding)

        with _pin_watch(connection, command) as session:
            try:
                _expect_status(command("WATCH", key, *other_keys), "OK")
                yield session
                if not session.finished:
                    _expect_status(command("UNWATCH"), "OK")
            except BaseException as exc:
                # Closing the socket discards any pending transaction and unread replies.
                connection.disconnect()
                raise exc


@asynccontextmanager
async def watched_pipeline_async(client: Any, key: str) -> AsyncIterator[_WatchedSession]:
    """异步独占同一服务端会话；调用者取消时也必须先断开再归还连接。"""
    async with client.client() as leased:
        connection = leased.connection

        async def command(*args: Any, disable_decoding: bool = False) -> Any:
            await connection.send_command(*args, check_health=False)
            return await connection.read_response(disable_decoding=disable_decoding)

        with _pin_watch(connection, command) as session:
            try:
                _expect_status(await command("WATCH", key), "OK")
                yield session
                if not session.finished:
                    _expect_status(await command("UNWATCH"), "OK")
            except BaseException as exc:
                await connection.disconnect(nowait=True)
                raise exc


def _exec_result(session: _WatchedSession, reply: Any, count: int = 1) -> list | None:
    # Only a null EXEC array proves a WATCH conflict. [None] is a committed GET miss.
    if reply is not None:
        if not isinstance(reply, list) or len(reply) != count:
            raise BackendError("Redis EXEC returned unexpected result count")
        for result in reply:
            if isinstance(result, Exception):
                raise result
    session.finished = True
    return reply


def watch_lease_ttls(client: Any, names: list[str], target: int) -> list[bool] | None:
    """批量判活并延长短租约。仅在确认 MULTI 成功后发送写命令。"""
    with watched_pipeline(client, *names) as session:
        conn = session.connection
        reads = [("PTTL", name) for name in names]
        conn.send_packed_command(conn.pack_commands(reads), check_health=False)
        remaining = [conn.read_response() for _ in names]
        writes = [
            ("PEXPIRE", name, target)
            for name, ttl in zip(names, remaining, strict=True) if 0 < ttl < target
        ]
        if writes:
            _expect_status(session.command("MULTI"), "OK")
            conn.send_packed_command(conn.pack_commands(writes), check_health=False)
            for _ in writes:
                _expect_status(conn.read_response(), "QUEUED")
            results = _exec_result(session, session.command("EXEC"), len(writes))
            if results is None:
                return None
            if not all(results):
                raise BackendError("Redis did not extend a watched lease")
        return [ttl > 0 for ttl in remaining]


def execute_watched(session: _WatchedSession, *command: Any) -> list | None:
    """逐项确认 MULTI、QUEUED、EXEC；仅空 EXEC 数组（nil）返回 None 表示竞争。"""
    _expect_status(session.command("MULTI"), "OK")
    _expect_status(session.command(*command), "QUEUED")
    return _exec_result(session, session.command("EXEC"))


async def execute_watched_async(session: _WatchedSession, *command: Any) -> list | None:
    """异步形态的 :func:`execute_watched`。"""
    _expect_status(await session.command("MULTI"), "OK")
    _expect_status(await session.command(*command), "QUEUED")
    return _exec_result(session, await session.command("EXEC"))


def watch_cas(client: Any, key: str, token: bytes | str | None, *command: Any) -> list | None:
    """核对 token 后提交一个 Redis 命令。返回原始 EXEC 数组、[]（不匹配）或 None（竞争）。"""
    with watched_pipeline(client, key) as session:
        stored = session.command("GET", key, disable_decoding=True)
        if stored != _as_bytes(token):
            return []
        return execute_watched(session, *command)


async def watch_cas_async(
    client: Any, key: str, token: bytes | str | None, *command: Any
) -> list | None:
    """异步形态的 :func:`watch_cas`。"""
    async with watched_pipeline_async(client, key) as session:
        stored = await session.command("GET", key, disable_decoding=True)
        if stored != _as_bytes(token):
            return []
        return await execute_watched_async(session, *command)


def _handle_eval_error(client: Any, op: str, exc: Exception) -> None:
    reason = _eval_denial_reason(exc)
    if reason is None:
        raise exc
    mark_eval_disabled(client)
    logger.warning("Redis 脚本命令被拒绝，改用 WATCH。op=%s reason=%s", op or "-", reason)


def eval_or_watch(
    client: Any,
    eval_call: Callable[[], Any],
    watch_call: Callable[[], Any],
    *,
    op: str = "",
) -> Any:
    """
    eval 优先，命中脚本禁用错误即 memo 并改走 WATCH 实现（同步形态）。

    memo 已标记时直接走 WATCH 路径（免每拍重复撞墙）。非禁用类错误
    （网络抖动、语法错误等）原样上抛——降级只针对「服务端拒绝脚本」。
    """
    if is_eval_disabled(client):
        return watch_call()
    try:
        return eval_call()
    except Exception as exc:
        _handle_eval_error(client, op, exc)
    return watch_call()


async def eval_or_watch_async(
    client: Any,
    eval_call: Callable[[], Any],
    watch_call: Callable[[], Any],
    *,
    op: str = "",
) -> Any:
    """异步形态的 :func:`eval_or_watch`，语义完全一致。"""
    if is_eval_disabled(client):
        return await watch_call()
    try:
        return await eval_call()
    except Exception as exc:
        _handle_eval_error(client, op, exc)
    return await watch_call()


def backoff_delay(attempt: int, *, base_ms: float = 5.0, cap_ms: float = 120.0) -> float:
    """
    WatchError 重试退避：[0, min(base*2^attempt, cap)) ms 的全抖动秒值。

    全抖动（full jitter）避免多实例同拍共振重试。
    """
    top = min(base_ms * (2 ** max(int(attempt), 0)), cap_ms)
    return random.uniform(0.0, top) / 1000.0


__all__ = [
    "backoff_delay",
    "eval_disabled_error",
    "eval_or_watch",
    "eval_or_watch_async",
    "execute_watched",
    "execute_watched_async",
    "is_eval_disabled",
    "mark_eval_disabled",
    "parse_lua_mode",
    "watch_cas",
    "watch_cas_async",
    "watched_pipeline",
    "watched_pipeline_async",
]
