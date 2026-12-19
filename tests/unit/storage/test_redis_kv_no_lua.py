# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""RedisKVStore 无 Lua 模式的单元测试：五方法行为契约、off 零脚本命令、惰性降级。

WATCH/MULTI/EXEC 由 fakeredis 模拟；「EVAL 被禁」由覆盖 eval 抛
unknown command 的假件模拟。ConditionalKV 契约的权威测试在
test_integration_shard_conditional.py（真后端），此处覆盖无 Lua 分支的实现行为。
"""

import time
from unittest.mock import Mock

import pytest
from fakeredis import FakeRedis
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError

from jiuwen_memory.common.errors import BackendError, ConflictError, NotFoundError
from jiuwen_memory.common.redis_compat import is_eval_disabled
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.config import AssemblyContext
from jiuwen_memory.storage._support import scope_namespace
from jiuwen_memory.storage.kv import KvProducer
from jiuwen_memory.storage.kv_impl import redis_kv as redis_kv_module
from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore

pytestmark = pytest.mark.unit

_SCOPE = Scope(org="acme", space="test", user="u1")


class _InjectedStore(RedisKVStore):
    """注入现成客户端，绕过真实建连（沿用既有子类覆盖 client 的测试惯例）。"""

    def __init__(self, client: object, **kwargs: object) -> None:
        super().__init__(space_query_index=False, **kwargs)
        self._injected = client

    @property
    def client(self) -> object:
        return self._injected


def _no_lua_store() -> _InjectedStore:
    class NoLuaRedis(FakeRedis):
        eval = Mock(side_effect=AssertionError("redis_lua=off must not issue EVAL"))
        evalsha = Mock(side_effect=AssertionError("redis_lua=off must not issue EVALSHA"))

    return _InjectedStore(NoLuaRedis(), redis_lua=False)


def _client_with_eval_disabled(monkeypatch) -> FakeRedis:
    denied = ResponseError("unknown command 'EVAL'")
    monkeypatch.setattr(FakeRedis, "eval", Mock(side_effect=denied))
    return FakeRedis()


def _monkeypatch_zero_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(redis_kv_module, "backoff_delay", lambda *a, **k: 0.0)


# ------------------------------------------------------------------ off 模式行为


def test_off_mode_compare_and_swap_absent_and_present() -> None:
    store = _no_lua_store()
    # absent 语义：expected=None，键缺失才写
    assert store.compare_and_swap(_SCOPE, "k1", None, b"v1") is True
    assert store.get(_SCOPE, "k1") == b"v1"
    assert store.compare_and_swap(_SCOPE, "k1", None, b"v2") is False  # 已存在
    # present 语义
    assert store.compare_and_swap(_SCOPE, "k1", b"v1", b"v2") is True
    assert store.compare_and_swap(_SCOPE, "k1", b"v1", b"v3") is False
    assert store.get(_SCOPE, "k1") == b"v2"


def test_off_mode_compare_and_swap_delete_branch() -> None:
    store = _no_lua_store()
    assert store.compare_and_swap(_SCOPE, "k1", None, None) is True
    store.insert(_SCOPE, "k1", b"v1")
    assert store.compare_and_swap(_SCOPE, "k1", None, None) is False
    assert store.compare_and_swap(_SCOPE, "k1", b"v1", None) is True  # value=None → DEL
    with pytest.raises(NotFoundError):
        store.get(_SCOPE, "k1")
    store.insert(_SCOPE, "k2", b"v1")
    assert store.compare_and_swap(_SCOPE, "k2", b"other", None) is False
    assert store.get(_SCOPE, "k2") == b"v1"  # 不删他人值


def test_off_mode_replace_if_value_keeps_ttl() -> None:
    store = _no_lua_store()
    store.insert(_SCOPE, "k1", b"v1", ttl=60.0)
    store.replace_if_value(_SCOPE, "k1", b"v1", b"v2")
    assert store.get(_SCOPE, "k1") == b"v2"
    ttl = store.remaining_ttl(_SCOPE, "k1")
    assert ttl is not None and 0 < ttl <= 60.0

    with pytest.raises(ConflictError):
        store.replace_if_value(_SCOPE, "k1", b"mismatch", b"v3")

    # 永久键（无 TTL）替换后仍永久
    store2 = _no_lua_store()
    store2.insert(_SCOPE, "perm", b"v1")
    store2.replace_if_value(_SCOPE, "perm", b"v1", b"v2")
    assert store2.remaining_ttl(_SCOPE, "perm") == pytest.approx(0.0)


def test_off_mode_replace_if_value_missing_raises_conflict() -> None:
    store = _no_lua_store()
    with pytest.raises(ConflictError):
        store.replace_if_value(_SCOPE, "ghost", b"v1", b"v2")


def test_off_mode_delete_if_value() -> None:
    store = _no_lua_store()
    store.insert(_SCOPE, "k1", b"v1")
    assert store.delete_if_value(_SCOPE, "k1", b"other") is False
    assert store.get(_SCOPE, "k1") == b"v1"
    assert store.delete_if_value(_SCOPE, "k1", b"v1") is True
    with pytest.raises(NotFoundError):
        store.get(_SCOPE, "k1")


def test_off_mode_compare_exchange_replace_and_delete() -> None:
    store = _no_lua_store()
    store.insert(_SCOPE, "k1", b"v1", ttl=30.0)
    assert store.compare_exchange(_SCOPE, "k1", b"v1", b"v2") is True
    assert store.get(_SCOPE, "k1") == b"v2"
    ttl = store.remaining_ttl(_SCOPE, "k1")
    assert ttl is not None and 0 < ttl <= 30.0

    assert store.compare_exchange(_SCOPE, "k1", b"v2", None) is True  # delete 分支
    with pytest.raises(NotFoundError):
        store.get(_SCOPE, "k1")


def test_off_mode_compare_exchange_mismatch_and_missing() -> None:
    store = _no_lua_store()
    store.insert(_SCOPE, "k1", b"v1")
    assert store.compare_exchange(_SCOPE, "k1", b"other", b"v2") is False
    assert store.compare_exchange(_SCOPE, "ghost", b"v1", b"v2") is False
    assert store.get(_SCOPE, "k1") == b"v1"


def test_off_mode_migration_read_bounds_and_missing() -> None:
    store = _no_lua_store()
    store.insert(_SCOPE, "small", b"hello")
    assert store.migration_read(_SCOPE, "small", max_value_bytes=64) == b"hello"
    store.insert(_SCOPE, "big", b"x" * 128)
    assert store.migration_read(_SCOPE, "big", max_value_bytes=64) is None  # oversized
    with pytest.raises(NotFoundError):
        store.migration_read(_SCOPE, "ghost", max_value_bytes=64)


# ------------------------------------------------------------------ 惰性降级（store 级）


def test_store_lazy_mode_degrades_on_denial(monkeypatch) -> None:
    client = _client_with_eval_disabled(monkeypatch)
    store = _InjectedStore(client, redis_lua=True)  # 默认 lua，首撞禁用错误后降级
    assert store.compare_and_swap(_SCOPE, "k1", None, b"v1") is True  # eval 被拒 → WATCH 写入
    assert store.get(_SCOPE, "k1") == b"v1"
    assert is_eval_disabled(client)
    store.replace_if_value(_SCOPE, "k1", b"v1", b"v2")  # memo 命中，不再发 EVAL
    assert store.get(_SCOPE, "k1") == b"v2"
    assert store.delete_if_value(_SCOPE, "k1", b"v2") is True
    client.eval.assert_called_once()


def test_store_default_mode_attempts_eval(monkeypatch) -> None:
    # 默认 redis_lua=True：正常客户端走 eval；此处用会抛非禁用错误的假件验证
    # eval 确实被发起，异常仍经公开接口报告为后端错误。

    client = FakeRedis()
    error = ResponseError("connection reset by peer")
    monkeypatch.setattr(FakeRedis, "eval", Mock(side_effect=error))
    store = _InjectedStore(client, redis_lua=True)
    with pytest.raises(BackendError):
        store.compare_and_swap(_SCOPE, "k1", None, b"v1")
    client.eval.assert_called_once()
    assert not is_eval_disabled(client)


# ------------------------------------------------------------------ 工厂


@pytest.mark.parametrize(
    ("options", "expected_eval_calls"),
    [({"redis_lua": "off"}, 0), ({}, 1)],
    ids=["explicit-off", "default-on"],
)
def test_kv_factory_coerces_redis_lua_flag(monkeypatch, options, expected_eval_calls):
    client = _client_with_eval_disabled(monkeypatch)
    monkeypatch.setattr(Redis, "from_url", Mock(return_value=client))
    store = KvProducer.build(
        "redis", {"url": "redis://localhost:6399/0", **options}, AssemblyContext()
    )

    assert store.compare_and_swap(_SCOPE, "k1", None, b"v1") is True
    assert store.get(_SCOPE, "k1") == b"v1"
    assert client.eval.call_count == expected_eval_calls


# -- 事务冲突、后端故障与边界回值 --


def test_watch_error_retry_succeeds_on_third_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    _monkeypatch_zero_backoff(monkeypatch)
    store = _no_lua_store()
    store.insert(_SCOPE, "k1", b"expected")
    connection = store.client.connection_pool.connection_class
    send = connection.send_command
    attempts = 0

    def race_twice(conn, *args, **kwargs):
        nonlocal attempts
        if args[0] != "MULTI":
            return send(conn, *args, **kwargs)
        attempts += 1
        if attempts <= 2:
            store.update(_SCOPE, "k1", b"expected")
        return send(conn, *args, **kwargs)

    monkeypatch.setattr(connection, "send_command", race_twice)
    store.replace_if_value(_SCOPE, "k1", b"expected", b"v2")
    assert attempts == 3
    assert store.get(_SCOPE, "k1") == b"v2"


@pytest.mark.parametrize(
    ("method", "args", "kwargs"),
    [
        ("compare_and_swap", (b"expected", b"v2"), {}),
        ("compare_exchange", (b"expected", b"v2"), {}),
        ("replace_if_value", (b"expected", b"v2"), {}),
        ("delete_if_value", (b"expected",), {}),
        ("migration_read", (), {"max_value_bytes": 64}),
    ],
)
@pytest.mark.parametrize("disconnect", [False, True], ids=["conflict-budget", "disconnect"])
def test_watch_failures_report_backend_error(
    monkeypatch: pytest.MonkeyPatch, method: str, args: tuple, kwargs: dict, disconnect: bool
) -> None:
    store = _no_lua_store()
    store.insert(_SCOPE, "k1", b"expected")
    connection = store.client.connection_pool.connection_class
    send = connection.send_command
    calls = 0

    def fail_execute(conn, *args, **kwargs):
        nonlocal calls
        if args[0] != "MULTI":
            return send(conn, *args, **kwargs)
        calls += 1
        if disconnect:
            raise RedisConnectionError("connection lost during transaction")
        store.update(_SCOPE, "k1", b"expected")
        return send(conn, *args, **kwargs)

    _monkeypatch_zero_backoff(monkeypatch)
    monkeypatch.setattr(connection, "send_command", fail_execute)
    with pytest.raises(BackendError):
        getattr(store, method)(_SCOPE, "k1", *args, **kwargs)
    assert calls == (1 if disconnect else 3)
    assert store.get(_SCOPE, "k1") == b"expected"


@pytest.mark.parametrize("method", ["replace_if_value", "compare_exchange"])
def test_replacement_keeps_absolute_deadline_during_client_delay(monkeypatch, method):
    store = _no_lua_store()
    store.insert(_SCOPE, "k1", b"v1", ttl=60)
    name = f"{scope_namespace(_SCOPE)}:k1"
    deadline = store.client.pexpiretime(name)
    connection = store.client.connection_pool.connection_class
    send = connection.send_command

    def delayed_execute(conn, *args, **kwargs):
        if args[0] == "MULTI":
            time.sleep(0.025)
        return send(conn, *args, **kwargs)

    monkeypatch.setattr(connection, "send_command", delayed_execute)
    getattr(store, method)(_SCOPE, "k1", b"v1", b"v2")
    assert store.get(_SCOPE, "k1") == b"v2"
    assert store.client.pexpiretime(name) == deadline


@pytest.mark.parametrize("method", ["delete_if_value", "compare_and_swap"])
def test_matching_delete_returns_false_when_exec_reports_no_deletion(monkeypatch, method):
    store = _no_lua_store()
    store.insert(_SCOPE, "k1", b"expected")
    connection = store.client.connection_pool.connection_class
    read_response = connection.read_response

    def zero_affected(conn, *args, **kwargs):
        response = read_response(conn, *args, **kwargs)
        return [0] if isinstance(response, list) else response

    monkeypatch.setattr(connection, "read_response", zero_affected)

    if method == "delete_if_value":
        deleted = store.delete_if_value(_SCOPE, "k1", b"expected")
    else:
        deleted = store.compare_and_swap(_SCOPE, "k1", b"expected", None)
    assert deleted is False


def test_compare_exchange_delete_branch_ignores_pttl_like_lua(monkeypatch):
    store = _no_lua_store()
    store.insert(_SCOPE, "k1", b"expected")
    connection = store.client.connection_pool.connection_class
    send = connection.send_command
    commands = []

    def record(conn, command, *args, **kwargs):
        commands.append(command)
        return send(conn, command, *args, **kwargs)

    monkeypatch.setattr(connection, "send_command", record)
    assert store.compare_exchange(_SCOPE, "k1", b"expected", None) is True
    assert "PTTL" not in commands
    with pytest.raises(NotFoundError):
        store.get(_SCOPE, "k1")
