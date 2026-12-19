"""Native conditional KV writes, including independent SQLite connections."""

import asyncio
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing, nullcontext
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, patch

import pytest

from jiuwen_memory.common._support import scope_namespace
from jiuwen_memory.common.errors import BackendError, PermissionDeniedError, ValidationError
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.storage._privacy_kv import PrivacyKVStore
from jiuwen_memory.storage.kv_impl.encrypted_kv_store import EncryptedKVStore
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from jiuwen_memory.storage.kv_impl.postgres_kv import PostgresKVStore
from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore
from jiuwen_memory.storage.security import StorageAction, StorageSecurity
from jiuwen_memory.storage.store_manager_impl import CompositeStoreManager

pytestmark = pytest.mark.unit
SCOPE = Scope(org="o", space="s", user="u", agent="a", session="x")


@pytest.fixture(params=["memory", "sqlite", "encrypted"])
def backend(request, tmp_path, privacy_crypto):
    if request.param == "sqlite":
        kv = SQLiteKVStore(str(tmp_path / "cas.sqlite"))
    else:
        kv = InMemoryKVStore()
    store = EncryptedKVStore(kv, privacy_crypto) if request.param == "encrypted" else kv
    yield store
    if hasattr(kv, "close"):
        kv.close()


def test_cas_distinguishes_absent_empty_mismatch_update_and_delete(backend):
    assert backend.supports_compare_and_swap()
    assert backend.compare_and_swap(SCOPE, "key", None, b"")
    assert not backend.compare_and_swap(SCOPE, "key", None, b"bad")
    assert not backend.compare_and_swap(SCOPE, "key", b"wrong", None)
    assert backend.get(SCOPE, "key") == b""
    assert backend.compare_and_swap(SCOPE, "key", b"", b"new")
    assert backend.compare_and_swap(SCOPE, "key", b"new", None)
    assert backend.compare_and_swap(SCOPE, "key", None, None)
    assert not backend.exists(SCOPE, "key")


def test_atomic_batch_checks_both_scopes_before_writing_or_leaving_repair_record(backend):
    other = replace(SCOPE, session="other")
    assert backend.supports_atomic_batch
    backend.insert(SCOPE, "a", b"original")
    backend.insert(other, "b", b"user edit")
    changes = [
        (SCOPE, "a", b"original", b"merged"),
        (other, "b", b"stale", b"archived"),
        (SCOPE, "repair", None, b"a,b"),
    ]
    assert not backend.compare_and_swap_many(changes)
    assert backend.get(SCOPE, "a") == b"original"
    assert not backend.exists(SCOPE, "repair")
    changes[1] = (other, "b", b"user edit", b"archived")
    assert backend.compare_and_swap_many(changes)
    assert backend.get(SCOPE, "a") == b"merged"
    assert backend.get(other, "b") == b"archived"
    assert backend.get(SCOPE, "repair") == b"a,b"


@pytest.mark.parametrize("dimension", ["org", "space", "user", "agent", "session"])
def test_cas_isolates_all_scope_dimensions(backend, dimension):
    backend.insert(SCOPE, "key", b"original")
    other = replace(SCOPE, **{dimension: "other"})
    assert not backend.compare_and_swap(other, "key", b"original", b"changed")
    assert backend.compare_and_swap(other, "key", None, b"independent")
    assert backend.get(SCOPE, "key") == b"original"


def test_expired_values_compare_as_absent_and_success_clears_ttl(backend, monkeypatch):
    start = time.time()
    monkeypatch.setattr(time, "time", lambda: start)
    backend.insert(SCOPE, "key", b"old", ttl=10)
    monkeypatch.setattr(time, "time", lambda: start + 11)
    assert not backend.compare_and_swap(SCOPE, "key", b"old", b"wrong")
    assert backend.compare_and_swap(SCOPE, "key", None, b"new")
    monkeypatch.setattr(time, "time", lambda: start + 1000)
    assert backend.get(SCOPE, "key") == b"new"


def test_sqlite_absence_check_under_get_permission_leaves_expired_row(tmp_path, monkeypatch):
    class ReadOnly(StorageSecurity):
        def authorize(self, access, scope, action, resource):
            if action is not StorageAction.GET:
                raise PermissionDeniedError("write denied")

    path = tmp_path / "cas.sqlite"
    start = time.time()
    store = SQLiteKVStore(str(path))
    try:
        store.insert(SCOPE, "key", b"old", ttl=10)
        monkeypatch.setattr(time, "time", lambda: start + 11)
        kv = CompositeStoreManager(kv=store, security=ReadOnly()).kv()
        assert kv.compare_and_swap(SCOPE, "key", None, None)
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("SELECT value FROM kv WHERE key='key'").fetchone() == (b"old",)
    finally:
        store.close()


@pytest.mark.parametrize("sqlite", [False, True])
def test_competing_writers_have_exactly_one_winner(tmp_path, sqlite):
    path = str(tmp_path / "shared.sqlite")
    first = SQLiteKVStore(path) if sqlite else InMemoryKVStore()
    second = SQLiteKVStore(path) if sqlite else first
    first.insert(SCOPE, "key", b"old")
    barrier = Barrier(2)

    def attempt(store, value):
        barrier.wait(timeout=10)
        return store.compare_and_swap(SCOPE, "key", b"old", value)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(attempt, first, b"one")
            b = pool.submit(attempt, second, b"two")
            assert sorted([a.result(timeout=15), b.result(timeout=15)]) == [False, True]
        assert first.get(SCOPE, "key") in (b"one", b"two")
    finally:
        if sqlite:
            first.close()
            second.close()


@pytest.mark.parametrize("prefix", ["/memory/", "/messages/"])
def test_privacy_wrapper_rejects_truth_bypass(prefix):
    store = PrivacyKVStore(InMemoryKVStore(), object())
    with pytest.raises(ValidationError):
        store.compare_and_swap(SCOPE, prefix + "one", None, b"unprotected")
    assert store.compare_and_swap(SCOPE, "/system/one", None, b"safe")


@pytest.mark.parametrize("outcome", ["success", "mismatch", "error"])
def test_postgres_atomic_batch_commits_or_rolls_back_one_transaction(monkeypatch, outcome):
    other = replace(SCOPE, session="y")
    rows = {("x", "shared"): b"", ("y", "shared"): b"other"}
    calls = []

    async def fetchval(statement, *params):
        bucket, key, new, *old = params[4:]
        calls.append((bucket, key, old, new))
        row = (bucket, key)
        if old:
            assert "expires_at IS NULL" in statement
            if outcome == "error":
                raise RuntimeError("failed second update")
            if rows.get(row) != old[0]:
                return None
        else:
            assert "current.expires_at <=" in statement
            if row in rows:
                return None
        rows[row] = new
        return 1

    @asynccontextmanager
    async def transaction():
        saved = rows.copy()
        try:
            yield
        except Exception:
            rows.clear()
            rows.update(saved)
            raise

    @asynccontextmanager
    async def acquire():
        yield SimpleNamespace(fetchval=fetchval, transaction=transaction)

    store = PostgresKVStore(dsn="postgresql://example.invalid/db")
    monkeypatch.setattr(store, "_run", asyncio.run)
    writes = [
        (other, "shared", b"stale" if outcome == "mismatch" else b"other", b"replace"),
        (SCOPE, "new", None, b""),
    ]
    with patch.object(PostgresKVStore, "pool", new_callable=PropertyMock) as pool:
        pool.return_value = SimpleNamespace(acquire=acquire)
        if outcome == "error":
            with pytest.raises(BackendError, match="failed second update"):
                store.compare_and_swap_many(writes)
        else:
            assert store.compare_and_swap_many(writes) is (outcome == "success")
    assert [call[:2] for call in calls] == [("x", "new"), ("y", "shared")]
    assert rows[("x", "shared")] == b""
    assert rows.get(("x", "new")) == (b"" if outcome == "success" else None)
    assert rows[("y", "shared")] == (b"replace" if outcome == "success" else b"other")


@pytest.mark.parametrize("reply", [0, 1, RuntimeError("failed Redis read")])
def test_redis_atomic_batch_uses_one_script_and_distinguishes_absent_from_empty(reply):
    other = replace(SCOPE, session="y")
    store = RedisKVStore(url="redis://example.invalid:6379/0")

    def eval_batch(script, count, *arguments):
        assert count == 2
        assert script.index("redis.call('GET'") < script.index("redis.call('SET'")
        assert arguments[:count] == (
            f"{scope_namespace(SCOPE)}:shared",
            f"{scope_namespace(other)}:shared",
        )
        assert arguments[0] != arguments[1]
        assert arguments[count:] == ("absent", b"", b"", "present", b"", b"replace")
        if isinstance(reply, Exception):
            raise reply
        return reply

    client = Mock(eval=Mock(side_effect=eval_batch), connection=Mock())
    client.client.return_value = nullcontext(client)
    writes = [(SCOPE, "shared", None, b""), (other, "shared", b"", b"replace")]
    with patch.object(RedisKVStore, "client", new_callable=PropertyMock) as connection:
        connection.return_value = client
        if isinstance(reply, Exception):
            with pytest.raises(BackendError, match="failed Redis read"):
                store.compare_and_swap_many(writes)
        else:
            assert store.compare_and_swap_many(writes) is bool(reply)
    client.eval.assert_called_once()


LEASE = "/ingest/leases/"


def test_renew_mixed_leases(backend):
    keys = [(SCOPE, LEASE + name) for name in ("short", "long", "permanent", "missing")]
    for entry, ttl in zip(keys, (5, 100, 0), strict=False):
        backend.insert(*entry, b"\x00opaque\xff", ttl=ttl)
    assert backend.supports_lease_renewal()
    assert backend.renew_leases(keys, ttl=30, deadline=time.monotonic() + 2) == [
        "renewed", "renewed", "lost", "lost",
    ]
    assert 25 < backend.remaining_ttl(*keys[0]) <= 30
    assert 95 < backend.remaining_ttl(*keys[1]) <= 100
    assert backend.remaining_ttl(*keys[2]) == 0
    assert not backend.exists(*keys[3])
    assert all(backend.get(*entry) == b"\x00opaque\xff" for entry in keys[:3])


def test_expired_lease_never_revives(backend, monkeypatch):
    key = (SCOPE, LEASE + "old")
    start = time.time()
    monkeypatch.setattr(time, "time", lambda: start)
    backend.insert(*key, b"old", ttl=10)
    monkeypatch.setattr(time, "time", lambda: start + 10)
    assert backend.renew_leases([key], ttl=30, deadline=time.monotonic() + 2) == ["lost"]
    assert not backend.exists(*key)


@pytest.mark.parametrize("dimension", ["org", "space", "user", "agent", "session"])
def test_renew_duplicate_full_keys(backend, dimension):
    key = LEASE + "one"
    other = replace(SCOPE, **{dimension: "other"})
    backend.insert(SCOPE, key, b"original", ttl=5)
    keys = [(other, key), (SCOPE, key), (replace(SCOPE), key), (other, key)]
    assert backend.renew_leases(keys, ttl=30, deadline=time.monotonic() + 2) == [
        "lost", "renewed", "renewed", "lost",
    ]


def test_renew_rejects_invalid_batch_before_writes(backend):
    key = (SCOPE, LEASE + "one")
    backend.insert(*key, b"value", ttl=5)
    deadline = time.monotonic() + 2
    assert backend.renew_leases([], ttl=30, deadline=deadline) == []
    for ttl in [0, -1, 0.0001, float("nan"), float("inf"), 1e100]:
        with pytest.raises(ValidationError):
            backend.renew_leases([key], ttl=ttl, deadline=deadline)
    for foreign in [LEASE, "/memory/one", "/ingest/jobs/one"]:
        with pytest.raises(ValidationError):
            backend.renew_leases([key, (SCOPE, foreign)], ttl=30, deadline=deadline)
    with pytest.raises(BackendError):
        backend.renew_leases([key], ttl=30, deadline=time.monotonic() - 1)
    assert backend.remaining_ttl(*key) <= 5


def test_sqlite_lease_batch_without_returning_or_large_parameter_limit(tmp_path, monkeypatch):
    path = tmp_path / "leases.db"
    connect = sqlite3.connect
    statements = []

    def limited_connection(*args, **kwargs):
        conn = connect(*args, **kwargs)
        if hasattr(conn, "setlimit"):  # pysqlite3 only exposes the build-time limit.
            conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 34, 1))
    monkeypatch.setattr(sqlite3, "connect", limited_connection)
    with closing(SQLiteKVStore(str(path))) as store:
        assert store.supports_lease_renewal()
        assert not path.exists()
        keys = [(SCOPE, LEASE + str(i)) for i in range(256)]
        for entry in keys[::2]:
            store.insert(*entry, b"value", ttl=5)
        statements.clear()
        assert store.renew_leases(keys, ttl=30, deadline=time.monotonic() + 2) == [
            "renewed", "lost",
        ] * 128
        sql = [statement.strip().upper() for statement in statements]
        assert sum(statement.startswith("UPDATE KV ") for statement in sql) == 1
        assert all("RETURNING" not in statement and "JSON_" not in statement for statement in sql)
        assert store.remaining_ttl(*keys[0]) > 5
        assert store.renew_leases(keys[:2], ttl=30, deadline=time.monotonic() + 2) == [
            "renewed", "lost",
        ]
