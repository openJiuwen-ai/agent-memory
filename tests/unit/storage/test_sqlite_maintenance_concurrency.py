"""Two real SQLite connections must not overwrite or mutate expired maintenance targets."""

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.bootstrap import register_plugins
from jiuwen_memory.common.errors import BackendError, ConflictError, NotFoundError
from jiuwen_memory.common.security.storage_sec.cryptography import CryptographyProducer
from jiuwen_memory.common.type_def import MemoryUnit, Scope, Segment, memory_key
from jiuwen_memory.common.type_def.memory_codec import dumps
from jiuwen_memory.config.context import AssemblyContext
from jiuwen_memory.control.ingest_job import IngestJob
from jiuwen_memory.control.job_impl.ingest_job import InProcessIngestJobController
from jiuwen_memory.control.job_impl.ingest_store import encode_job, job_key
from jiuwen_memory.storage.kv import kv_call_timeout
from jiuwen_memory.storage.kv_impl.encrypted_kv_store import EncryptedKVStore
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore

pytestmark = pytest.mark.unit
SCOPE = Scope(org="acme", user="alice")


def test_status_of_expired_sqlite_lease_executes_no_writes(tmp_path, monkeypatch):
    path = str(tmp_path / "jobs.db")
    writer = SQLiteKVStore(path)
    now = datetime.now(UTC)
    job = IngestJob("ing_test", "payload", "source", SCOPE, "running", now, now)
    writer.insert(SCOPE, job_key(job.id), encode_job(job))
    writer.insert(SCOPE, f"/ingest/leases/{job.id}", b"active", ttl=-1)
    writer.close()
    connect = sqlite3.connect
    statements = []

    def traced_connection(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", traced_connection)
    store = SQLiteKVStore(path)
    owner = InProcessIngestJobController(kv=store, require_shared=True)
    try:
        status = owner.status(job.id, scope=SCOPE)
        assert status.status == "failed" and status.retry_requires_reconciliation
        assert statements and all(
            sql.startswith(("PRAGMA table_info", "SELECT")) for sql in statements
        ), statements
    finally:
        owner.close()
        store.close()


@pytest.mark.parametrize("operation", ["insert", "update", "get", "exists", "remaining_ttl"])
def test_sqlite_driver_errors_use_the_backend_error_contract(tmp_path, monkeypatch, operation):
    path = tmp_path / "locked.db"
    connect = sqlite3.connect
    connections = []

    def connect_store(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connections.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", connect_store)
    store = SQLiteKVStore(str(path))
    try:
        store.insert(SCOPE, "key", b"active", ttl=30)
        (connection,) = connections
        connection.execute("PRAGMA busy_timeout=0")
        with closing(connect(path, isolation_level=None)) as blocker:
            if operation in {"insert", "update"}:
                blocker.execute("BEGIN IMMEDIATE")
                args = (SCOPE, "key", b"renewed")
            else:
                connection.set_authorizer(lambda *args: sqlite3.SQLITE_DENY)
                args = (SCOPE, "key")
            with pytest.raises(BackendError) as caught:
                getattr(store, operation)(*args)
            assert isinstance(caught.value.__cause__, sqlite3.Error)
    finally:
        store.close()


def test_two_connection_import_has_one_winner_without_overwrite(tmp_path, monkeypatch):
    rendezvous = threading.Barrier(2)
    connect = sqlite3.connect

    class CoordinatedConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            cursor = super().execute(sql, parameters)
            if sql.startswith(("SELECT value, expires_at", "SELECT CASE WHEN length(value)")) and (
                not self.in_transaction
            ):
                row = cursor.fetchone()
                if row is None:
                    rendezvous.wait(timeout=5)
                return SimpleNamespace(fetchone=lambda: row)
            return cursor

    monkeypatch.setattr(
        sqlite3, "connect", lambda *args, **kwargs: connect(
            *args, **kwargs, factory=CoordinatedConnection
        )
    )
    register_plugins()
    crypto = CryptographyProducer.build(
        "local", {"key_provider": {"target": "local", "params": {"key_hex": "11" * 32}}},
        AssemblyContext(),
    )
    stores = [SQLiteKVStore(str(tmp_path / "memory.db")) for _ in range(2)]
    wrappers = [EncryptedKVStore(store, crypto) for store in stores]
    records = [
        dumps(MemoryUnit(id="id", scope=SCOPE, segments=[Segment(content=str(index))]))
        for index in range(2)
    ]
    try:
        for store in stores:
            store.health()

        def imported(index):
            try:
                wrappers[index].migrate_plaintext(
                    SCOPE, memory_key("id"), records[index], operation="migrate"
                )
                return index
            except ConflictError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(imported, range(2)))
        winners = [index for index in outcomes if index is not None]
        assert len(winners) == 1, "concurrent imports must conflict instead of replacing the winner"
        assert wrappers[0].get(SCOPE, memory_key("id")) == records[winners[0]]
        stores[1].insert(SCOPE, "after-conflict", b"transaction rolled back")
    finally:
        for store in stores:
            store.close()


@pytest.mark.parametrize("operation", ["delete", "replace", "renew", "batch"])
@pytest.mark.parametrize("wait_for", ["instance", "database"])
def test_mutation_checks_expiry_after_all_lock_waits(tmp_path, monkeypatch, operation, wait_for):
    key = "/ingest/leases/one" if operation == "batch" else "key"
    now = [1000.0]
    held, release, sampled, started = (threading.Event() for _ in range(4))
    watch = [False]
    connect = sqlite3.connect

    class ObservedConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if watch[0] and wait_for == "instance" and sql == "SELECT 1":
                held.set()
                assert release.wait(5), "health lock holder was not released"
            return super().execute(sql, parameters)

    def opened(*args, **kwargs):
        connection = connect(*args, **kwargs, factory=ObservedConnection)

        def traced(statement):
            if watch[0] and wait_for == "database" and statement.startswith(
                ("BEGIN IMMEDIATE", "UPDATE kv", "DELETE FROM kv", "INSERT OR REPLACE INTO kv")
            ):
                held.set()

        connection.set_trace_callback(traced)
        return connection

    def clock():
        if threading.current_thread().name.startswith("cas"):
            sampled.set()
        return now[0]

    monkeypatch.setattr(sqlite3, "connect", opened)
    monkeypatch.setattr("jiuwen_memory.storage.kv_impl.sqlite_kv_store.time.time", clock)
    path = tmp_path / "memory.db"
    store = SQLiteKVStore(str(path))
    blocker = connect(path, isolation_level=None)
    try:
        store.insert(SCOPE, key, b"old", ttl=1)
        watch[0] = True
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="health") as health_pool:
            health = None
            if wait_for == "instance":
                health = health_pool.submit(store.health)
                assert held.wait(5)
            else:
                blocker.execute("BEGIN IMMEDIATE")

            def changed():
                started.set()
                if operation == "batch":
                    return store.renew_leases(
                        [(SCOPE, key)], ttl=30, deadline=time.monotonic() + 2,
                    ) != ["lost"]
                if operation == "renew":
                    with pytest.raises(NotFoundError):
                        store.update(SCOPE, key, b"renewed", ttl=30)
                    return False
                replacement = b"encrypted" if operation == "replace" else None
                return store.compare_exchange(SCOPE, key, b"old", replacement)

            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="cas") as cas_pool:
                outcome = cas_pool.submit(changed)
                assert started.wait(5)
                if wait_for == "database":
                    assert held.wait(5)
                else:
                    # Old code samples before waiting for the instance lock; new code cannot.
                    sampled.wait(0.1)
                now[0] = 1002.0
                release.set()
                blocker.commit()
                assert outcome.result(timeout=5) is False
            if health is not None:
                health.result(timeout=5)
        with closing(connect(path)) as connection:
            row = connection.execute(
                "SELECT value, expires_at FROM kv WHERE key=?", (key,),
            ).fetchone()
        assert row == (b"old", 1001.0), "expired records must not be replaced or cleared"
    finally:
        release.set()
        blocker.close()
        store.close()


class _ContendedSQLite(SQLiteKVStore):
    """Expose the actual connection and its mutex for lock injection and PRAGMA checks."""

    @property
    def connection(self):
        return self._require_conn()

    @property
    def mutex(self):
        return self._lock


def test_sqlite_restores_custom_busy_timeout(tmp_path):
    path = tmp_path / "jobs.db"
    key = (SCOPE, "/ingest/leases/test")
    with closing(_ContendedSQLite(str(path))) as store, closing(sqlite3.connect(path)) as blocker:
        store.insert(*key, b"old", ttl=5)
        conn = store.connection
        conn.execute("PRAGMA busy_timeout=1371")
        with store.mutex, pytest.raises(BackendError):
            store.renew_leases([key], ttl=30, deadline=time.monotonic() + 0.02)
        blocker.execute("BEGIN IMMEDIATE")
        start = time.monotonic()
        with pytest.raises(BackendError):
            store.renew_leases([key], ttl=30, deadline=start + 0.05)
        assert time.monotonic() - start < 1
        assert conn.execute("PRAGMA busy_timeout").fetchone() == (1371,)
        blocker.rollback()
        assert store.remaining_ttl(*key) <= 5
        assert store.renew_leases([key], ttl=30, deadline=time.monotonic() + 1) == ["renewed"]
        assert conn.execute("PRAGMA busy_timeout").fetchone() == (1371,)


def test_sqlite_symlink_binding_and_connection_follow_the_same_target(tmp_path):
    one, two, link = (tmp_path / name for name in ("one", "two", "current"))
    link.symlink_to(one)
    with closing(SQLiteKVStore(str(link))) as store:
        old = store.coordination_key()
        with store.bind_coordination(old):
            store.insert(SCOPE, "before", b"old")
            redirect = tmp_path / "redirect"
            redirect.symlink_to(two)
            redirect.replace(link)
            assert store.coordination_key() == old
            store.insert(SCOPE, "during", b"old")
        new = store.coordination_key()
        assert new != old
        with store.bind_coordination(new):
            store.insert(SCOPE, "after", b"new")
        with pytest.raises(BackendError), store.bind_coordination(old):
            pytest.fail("the old target must not be rebound")
    with closing(SQLiteKVStore(str(one))) as first, closing(SQLiteKVStore(str(two))) as second:
        assert dict(first.scan(SCOPE)) == {"before": b"old", "during": b"old"}
        assert dict(second.scan(SCOPE)) == {"after": b"new"}


@pytest.mark.parametrize("operation", ["insert", "compare_and_swap", "delete"])
def test_sqlite_ingest_writes_respect_call_budget(tmp_path, operation):
    path = tmp_path / "jobs.db"
    key = "/ingest/leases/test"
    with closing(_ContendedSQLite(str(path))) as store, closing(sqlite3.connect(path)) as blocker:
        store.insert(SCOPE, key, b"original")
        conn = store.connection
        conn.execute("PRAGMA busy_timeout=450")
        blocker.execute("BEGIN IMMEDIATE")
        start = time.monotonic()
        token = kv_call_timeout.set(0.05)
        try:
            with pytest.raises(BackendError):
                if operation == "insert":
                    store.insert(SCOPE, key + "2", b"active", ttl=30)
                elif operation == "compare_and_swap":
                    store.compare_and_swap(SCOPE, key, b"original", b"updated")
                else:
                    store.delete(SCOPE, key)
        finally:
            kv_call_timeout.reset(token)
        assert time.monotonic() - start < 0.35
        assert conn.execute("PRAGMA busy_timeout").fetchone() == (450,)
        blocker.rollback()
        assert store.scan(SCOPE) == [(key, b"original")]


@pytest.mark.parametrize("operation", ["get", "exists", "remaining_ttl"])
@pytest.mark.parametrize("obstacle", ["instance", "database"])
def test_sqlite_monitor_reads_bound_lock_wait_and_restore_timeout(tmp_path, operation, obstacle):
    path = tmp_path / "jobs.db"
    key = (SCOPE, "/ingest/leases/test")
    with closing(_ContendedSQLite(str(path))) as store, closing(sqlite3.connect(path)) as blocker:
        store.insert(*key, b"active", ttl=10)
        conn = store.connection
        conn.execute("PRAGMA busy_timeout=1371")

        def read():
            token = kv_call_timeout.set(0.05)
            try:
                return getattr(store, operation)(*key)
            finally:
                kv_call_timeout.reset(token)

        with ThreadPoolExecutor(max_workers=1) as pool:
            if obstacle == "database":
                blocker.execute("BEGIN EXCLUSIVE")
            else:
                store.mutex.acquire()
            try:
                with pytest.raises(BackendError):
                    pool.submit(read).result(timeout=1)
            finally:
                if obstacle == "database":
                    blocker.rollback()
                else:
                    store.mutex.release()
        assert conn.execute("PRAGMA busy_timeout").fetchone() == (1371,)
        assert store.get(*key) == b"active"
        assert store.renew_leases([key], ttl=30, deadline=time.monotonic() + 1) == ["renewed"]


def test_sqlite_monitor_expired_read_bounds_lazy_delete(tmp_path):
    path = tmp_path / "jobs.db"
    with closing(_ContendedSQLite(str(path))) as store, closing(sqlite3.connect(path)) as blocker:
        store.insert(SCOPE, "old", b"expired", ttl=-1)
        conn = store.connection
        conn.execute("PRAGMA busy_timeout=1371")
        blocker.execute("BEGIN IMMEDIATE")
        token = kv_call_timeout.set(0.05)
        start = time.monotonic()
        try:
            with pytest.raises(BackendError):
                store.exists(SCOPE, "old")
        finally:
            kv_call_timeout.reset(token)
            blocker.rollback()
        assert time.monotonic() - start < 1
        assert conn.execute("PRAGMA busy_timeout").fetchone() == (1371,)
        assert not store.exists(SCOPE, "old")
