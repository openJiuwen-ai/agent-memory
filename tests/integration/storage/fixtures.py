"""Local-database helpers for storage maintenance integration tests."""

import os
import sqlite3
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest

from jiuwen_memory.common.type_def import MemoryUnit, Scope, Segment, memory_key
from jiuwen_memory.common.type_def.memory_codec import dumps
from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore
from jiuwen_memory.storage.kv_impl.redis_space_cache import RedisSpaceCache
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore

if TYPE_CHECKING:
    from redis import Redis


@dataclass(repr=False)
class RedisTestService:
    """Do not display the authenticated URL in pytest fixture diagnostics."""

    url: str
    client: "Redis"


def redis_test_connection_options():
    """Bound waits for optional real Redis services in integration tests."""
    from redis.backoff import NoBackoff
    from redis.retry import Retry

    return {"socket_connect_timeout": 1.0, "socket_timeout": 1.0, "retry": Retry(NoBackoff(), 0)}


@contextmanager
def redis_test_client(*, no_lua=False, admin_url=None):
    """Skip unavailable default services, fail explicitly configured targets."""
    prefix = "AGENT_MEMORY_TEST_REDIS"
    target = f"{prefix}_NO_LUA" if no_lua else prefix
    settings = (f"{target}_URL", f"{target}_PORT", f"{prefix}_HOST")
    required = admin_url is not None or any(key in os.environ for key in settings)
    if required:
        import redis
    else:
        redis = pytest.importorskip("redis")

    url = admin_url if admin_url is not None else os.getenv(settings[0])
    if url is None:
        port = os.getenv(settings[1], "6302" if no_lua else "6300")
        host = os.getenv(settings[2], "localhost")
        if not host or not port:
            pytest.fail("Redis test host and port must have a value", pytrace=False)
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        url = f"redis://{host}:{port}/0"
    with ExitStack() as resources:
        try:
            client = resources.enter_context(
                redis.Redis.from_url(url, **redis_test_connection_options())
            )
            client.ping()
        except (redis.RedisError, ValueError) as exc:
            error_type = type(exc)
        else:
            yield RedisTestService(url, client)
            return
        # Keep exceptions (which may contain credentials) out of the pytest report.
        # Authentication and authorization errors also inherit ConnectionError.
        if not required and error_type in (redis.ConnectionError, redis.TimeoutError):
            pytest.skip("Default Redis test service is unavailable")
        pytest.fail(f"Redis test connection failed ({error_type.__name__})", pytrace=False)


def make_redis_test_store(host: str, port: int) -> RedisKVStore:
    return RedisKVStore(host=host, port=port, **redis_test_connection_options())


def seed_plaintext_memories(
    tmp_path, count: int, scope: Scope, content: str = "secret memory"
) -> int:
    store = SQLiteKVStore(str(tmp_path / "memory.db"))
    try:
        store.health()
    finally:
        store.close()
    rows = []
    for index in range(count):
        unit = MemoryUnit(id=f"batch-{index:05d}", scope=scope, segments=[Segment(content=content)])
        rows.append((scope.org, scope.space, scope.user, scope.agent, scope.session,
                     memory_key(unit.id), dumps(unit)))
    with closing(sqlite3.connect(tmp_path / "memory.db")) as connection:
        connection.executemany(
            'INSERT INTO kv (org,space,"user",agent,session,key,value,expires_at) '
            "VALUES (?, ?, ?, ?, ?, ?, ?, NULL)", rows,
        )
        connection.commit()
    return len(rows[0][-1])


class ControlledRedisStore(RedisKVStore):
    """Expose this test instance's background cache to the fixture."""

    @property
    def cache(self):
        return self._space_cache


class ControlledSpaceCache(RedisSpaceCache):
    """Deterministic lifecycle, deadline and scan controls for Redis integration tests."""

    def expire_sample(self):
        self._next_daily = 0

    @property
    def scan_pages(self):
        return self._pages

    @property
    def stopped(self):
        return self._worker is None and self._users == 0

    @property
    def users(self):
        return self._users

    def wait_for_shutdown(self):
        self._stop.wait()
