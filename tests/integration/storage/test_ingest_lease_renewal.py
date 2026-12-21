# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Ingest lease renewal against real PostgreSQL and single-node Redis."""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace
from uuid import uuid4

import pytest

from jiuwen_memory.common.errors import BackendError, PermissionDeniedError, ValidationError
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource
from jiuwen_memory.control.job_impl import ingest_store
from jiuwen_memory.control.job_impl.ingest_job import InProcessIngestJobController
from jiuwen_memory.storage._support import scope_namespace
from jiuwen_memory.storage.kv import LeaseRenewal, kv_call_timeout
from jiuwen_memory.storage.kv_impl.postgres_kv import PostgresKVStore
from jiuwen_memory.storage.kv_impl.redis_kv import RedisKVStore
from jiuwen_memory.storage.security import StorageSecurity
from jiuwen_memory.storage.store_manager_impl import CompositeStoreManager

pytestmark = pytest.mark.integration
PREFIX = "/ingest/leases/"
LIVE = LeaseRenewal.RENEWED
LOST = LeaseRenewal.LOST
RETRY = LeaseRenewal.RETRY


class _ContendedPostgres(PostgresKVStore):
    """Hold transactions on the real pool loop to exercise row, table and pool contention."""

    @contextmanager
    def blocker(self):
        async def acquire():
            return await self.pool.acquire()

        conn = self._run(acquire())
        try:
            yield conn
        finally:
            if conn.is_in_transaction():
                self.execute(conn, "ROLLBACK")
            self._run(self.pool.release(conn))

    def execute(self, connection, sql, *args):
        self._run(connection.execute(sql, *args))

    def lock_row(self, connection, key):
        self.execute(connection, f"SELECT key FROM {self._table_ref} WHERE key=$1 FOR UPDATE", key)

    @property
    def table_ref(self):
        return self._table_ref

    def new_client(self):
        return PostgresKVStore(dsn=self._resolved_dsn(), schema=self._schema)


@pytest.fixture
def pg():
    pytest.importorskip("asyncpg")
    dsn = os.getenv("AGENT_MEMORY_TEST_PG_DSN")
    if not dsn:
        pytest.skip("AGENT_MEMORY_TEST_PG_DSN is required")
    schema = "lease_" + uuid4().hex
    store = _ContendedPostgres(dsn=dsn, schema=schema, pool_max_size=2)
    store.health()
    try:
        yield store
    finally:
        try:
            store.execute(store.pool, f'DROP SCHEMA "{schema}" CASCADE')
        finally:
            store.close()


@pytest.fixture
def redis_config():
    pytest.importorskip("redis")
    url = os.getenv("AGENT_MEMORY_TEST_REDIS_URL")
    if not url:
        pytest.skip("AGENT_MEMORY_TEST_REDIS_URL is required")
    return DictConfigSource({"kv_store.url": url})


@pytest.fixture
def redis_store(redis_config, request):
    store = RedisKVStore(
        config_source=redis_config, space_query_index=False,
        redis_lua=getattr(request, "param", True),
    )
    try:
        yield store
    finally:
        store.close()


def _observe_socket(client):
    pool = client.connection_pool

    class ObservedConnection(pool.connection_class):
        @property
        def socket(self):
            return self._sock

    pool.connection_class = ObservedConnection


@pytest.fixture
def redis_no_lua(redis_config):
    with closing(RedisKVStore(config_source=redis_config, redis_lua=False)) as store:
        yield store


@pytest.mark.parametrize("backend", ["pg", "redis_store", "redis_no_lua"])
def test_renew_remote_mixed_leases(backend, request):
    store = request.getfixturevalue(backend)
    scope = Scope(org=uuid4().hex, space="s", user="u", agent="a", session="x")
    keys = [(scope, PREFIX + name) for name in ("short", "long", "forever", "gone", "expired")]
    other = (replace(scope, session="y"), keys[0][1])
    try:
        for entry, ttl in zip(keys, (5, 100, 0, 5, 0.01), strict=True):
            store.insert(*entry, b"\xff\x00opaque", ttl=ttl)
        store.delete(*keys[3])
        time.sleep(0.02)
        results = store.renew_leases(
            [*keys, other, keys[0]], ttl=30, deadline=time.monotonic() + 2,
        )
        assert results == [LIVE, LIVE, LOST, LOST, LOST, LOST, LIVE]
        assert 25 < store.remaining_ttl(*keys[0]) <= 30
        assert 95 < store.remaining_ttl(*keys[1]) <= 100
        assert store.remaining_ttl(*keys[2]) == 0
        assert all(store.get(*entry) == b"\xff\x00opaque" for entry in keys[:3])
        assert all(not store.exists(*entry) for entry in [*keys[3:], other])
    finally:
        for entry in keys:
            store.delete(*entry)


@pytest.mark.parametrize("commit", [True, False])
def test_pg_skip_locked_and_uncommitted_delete(pg, commit):
    names = ("free", "locked", "deleting", "expired", "forever", "deleted")
    keys = [(Scope(), PREFIX + name) for name in names]
    for entry, ttl in zip(keys, (5, 5, 5, 0.01, 0, 5), strict=True):
        pg.insert(*entry, b"old", ttl=ttl)
    pg.delete(*keys[-1])
    time.sleep(0.02)
    with pg.blocker() as blocker:
        pg.execute(blocker, "BEGIN")
        pg.lock_row(blocker, keys[1][1])
        pg.execute(blocker, f"DELETE FROM {pg.table_ref} WHERE key=$1", keys[2][1])
        assert pg.renew_leases(keys, ttl=30, deadline=time.monotonic() + 1) == [
            LIVE, RETRY, RETRY, LOST, LOST, LOST,
        ]
        assert pg.remaining_ttl(*keys[0]) > 25
        assert 0 < pg.remaining_ttl(*keys[1]) <= 5
        pg.execute(blocker, "COMMIT" if commit else "ROLLBACK")
    assert pg.renew_leases(keys, ttl=30, deadline=time.monotonic() + 1) == [
        LIVE, LIVE, LOST if commit else LIVE, LOST, LOST, LOST,
    ]


@pytest.mark.parametrize(("hold", "outcome"), [(0.22, LOST), (0.01, LIVE)])
def test_postgres_locked_row_does_not_block_peer(pg, hold, outcome):
    keys = [(Scope(), PREFIX + name) for name in ("short", "peer")]
    pg.insert(*keys[1], b"peer", ttl=5)
    with pg.blocker() as blocker:
        pg.insert(*keys[0], b"old", ttl=0.145)
        pg.execute(blocker, "BEGIN")
        pg.lock_row(blocker, keys[0][1])
        assert pg.renew_leases(keys, ttl=30, deadline=time.monotonic() + 1) == [RETRY, LIVE]
        assert pg.remaining_ttl(*keys[1]) > 25
        time.sleep(hold)
        pg.execute(blocker, "COMMIT")
    assert pg.renew_leases(keys, ttl=30, deadline=time.monotonic() + 1) == [outcome, LIVE]
    assert pg.exists(*keys[0]) == (outcome is LIVE)


@pytest.mark.parametrize("blocked", ["pool", "table", "initialization"])
def test_pg_renewal_deadline_bounds_wait(pg, blocked):
    key = (Scope(), PREFIX + "blocked")
    pg.insert(*key, b"old", ttl=5)
    store = pg
    with ExitStack() as stack:
        blocker = stack.enter_context(pg.blocker())
        if blocked == "pool":
            stack.enter_context(pg.blocker())
        else:
            pg.execute(blocker, "BEGIN")
            pg.execute(blocker, f"LOCK TABLE {pg.table_ref} IN ACCESS EXCLUSIVE MODE")
            if blocked == "initialization":
                store = stack.enter_context(closing(pg.new_client()))
        start = time.monotonic()
        with pytest.raises(BackendError):
            store.renew_leases([key], ttl=30, deadline=start + 0.08)
        assert time.monotonic() - start < 1
    assert pg.remaining_ttl(*key) <= 5
    assert pg.renew_leases([key], ttl=30, deadline=time.monotonic() + 1) == [LIVE]


def test_redis_renewal_rechecks_batch_after_concurrent_extension(redis_no_lua, monkeypatch):
    scope = Scope(org=uuid4().hex)
    keys = [(scope, PREFIX + name) for name in ("first", "second", "third")]
    db = redis_no_lua.client
    name = f"{scope_namespace(scope)}:{keys[0][1]}"
    token = kv_call_timeout.set(1)
    try:
        with redis_no_lua.client.client() as borrowed:
            connection = borrowed.connection
    finally:
        kv_call_timeout.reset(token)

    send = connection.send_command
    commits = []

    def extend_before_commit(command, *args, **kwargs):
        if command == "EXEC":
            if not commits:
                assert db.pexpire(name, 90000)
            commits.append(command)
        return send(command, *args, **kwargs)

    monkeypatch.setattr(connection, "send_command", extend_before_commit)
    try:
        for entry in keys:
            redis_no_lua.insert(*entry, b"opaque", ttl=5)
        assert redis_no_lua.renew_leases(
            keys, ttl=30, deadline=time.monotonic() + 2,
        ) == [LIVE] * 3
        assert len(commits) == 2
        assert 85 < redis_no_lua.remaining_ttl(*keys[0]) <= 90
        assert all(25 < redis_no_lua.remaining_ttl(*key) <= 30 for key in keys[1:])
    finally:
        for entry in keys:
            redis_no_lua.delete(*entry)


def test_redis_reuses_pool_across_deadlines(redis_store):
    key = (Scope(org=uuid4().hex), PREFIX + "one")
    foreground = redis_store.client
    original = foreground.connection_pool.connection_kwargs.copy()
    pools = []
    try:
        redis_store.insert(*key, b"opaque", ttl=5)
        for budget in (2, 1.5, 1, 0.5):
            token = kv_call_timeout.set(budget)
            try:
                pools.append(redis_store.client.connection_pool)
                assert redis_store.renew_leases(
                    [key], ttl=30, deadline=time.monotonic() + budget,
                ) == [LIVE]
            finally:
                kv_call_timeout.reset(token)
        assert len(set(pools)) == 1
        assert redis_store.client is foreground
        assert foreground.connection_pool.connection_kwargs == original
        assert pools[0] is not foreground.connection_pool
    finally:
        redis_store.delete(*key)


def test_redis_reused_socket_timeout_and_retirement(redis_store, redis_config):
    import redis

    foreground = redis_store.client
    token = kv_call_timeout.set(2)
    try:
        client = redis_store.client
        _observe_socket(client)
        assert client.ping()
        pool = client.connection_pool
        kv_call_timeout.set(0.05)
        start = time.monotonic()
        with pytest.raises(redis.exceptions.TimeoutError):
            redis_store.client.blpop(uuid4().hex, timeout=1)
        assert time.monotonic() - start < 0.8
        kv_call_timeout.set(1)
        assert redis_store.client is client and client.ping()
        with client.client() as borrowed, foreground.client() as active:
            held = borrowed.connection
            held.send_command("PING")
            active.connection.send_command("PING")
            url = redis_config.fetch("kv_store.url")
            suffix = "&" if "?" in url else "?"
            redis_config.put("kv_store.url", f"{url}{suffix}client_name=renew_test")
            # A request can observe a changed target before the next monitor tick.
            kv_call_timeout.set(None)
            assert redis_store.client is not foreground
            with pytest.raises(BackendError):
                client.ping()
            kv_call_timeout.set(1)
            assert redis_store.client.connection_pool is not pool
            assert held.read_response() == b"PONG"
            assert active.connection.read_response() == b"PONG"
        assert held.socket is None
    finally:
        kv_call_timeout.reset(token)


@pytest.mark.parametrize("redis_store", [True, False], indirect=True)
def test_redis_unread_reply_is_discarded(redis_store, monkeypatch):
    key = (Scope(org=uuid4().hex), PREFIX + "unread")
    token = kv_call_timeout.set(1)
    try:
        client = redis_store.client
        _observe_socket(client)
        with client.client() as borrowed:
            connection = borrowed.connection
        send = connection.send_packed_command

        def late_send(*args, **kwargs):
            send(*args, **kwargs)
            assert 0 < connection.socket.gettimeout() <= 0.05
            time.sleep(0.07)

        with monkeypatch.context() as patch:
            patch.setattr(connection, "send_packed_command", late_send)
            with pytest.raises(BackendError, match="deadline"):
                redis_store.renew_leases([key], ttl=30, deadline=time.monotonic() + 0.05)
        assert connection.socket is None
        assert client.ping()
        assert connection.socket.gettimeout() == client.connection_pool.connection_kwargs[
            "socket_timeout"
        ]
    finally:
        kv_call_timeout.reset(token)


@pytest.mark.parametrize(
    ("source", "alias"), [("dept:a", "dept_a"), ("dept/a", "dept_a")],
)
@pytest.mark.parametrize("redis_store", [True, False], indirect=True)
def test_redis_ingest_isolates_escaped_scope_from_denied_alias(redis_store, source, alias):
    allowed = Scope(org=uuid4().hex, user=source)
    denied = replace(allowed, user=alias)

    class Policy(StorageSecurity):
        def authorize(self, access, scope, action, resource):
            if scope != allowed:
                raise PermissionDeniedError("denied")

    store = CompositeStoreManager(kv=redis_store, security=Policy()).kv()
    key = PREFIX + "protected"
    redis_store.insert(denied, key, b"active", ttl=10)
    redis_store.insert(allowed, key, b"allowed", ttl=5)
    try:
        assert store.renew_leases(
            [(allowed, key), (denied, key)], ttl=30, deadline=time.monotonic() + 1,
        ) == [LIVE, LeaseRenewal.DENIED]
        assert 25 < redis_store.remaining_ttl(allowed, key) <= 30
        assert 0 < redis_store.remaining_ttl(denied, key) <= 10
        assert redis_store.get(allowed, key) == b"allowed"
        assert redis_store.get(denied, key) == b"active"
        assert redis_store.compare_and_swap(allowed, "/ingest/payloads/one", None, b"p")
        assert not redis_store.exists(denied, "/ingest/payloads/one")
        redis_store.insert(allowed, "/other", b"ordinary")
        assert redis_store.get(allowed, "/other") == b"ordinary"
        assert redis_store.scan(allowed, "/other") == [("/other", b"ordinary")]
        assert redis_store.scan(allowed, PREFIX) == [(key, b"allowed")]
    finally:
        redis_store.delete(denied, key)
        redis_store.delete(allowed, key)
        redis_store.delete(allowed, "/other")
        redis_store.delete(allowed, "/ingest/payloads/one")


def test_redis_ingest_rejects_reserved_scope_without_renewing_empty_user(redis_store):
    empty = Scope(org=uuid4().hex)
    invalid = replace(empty, user="_")
    key = PREFIX + "protected"
    redis_store.insert(empty, key, b"active", ttl=10)
    try:
        with pytest.raises(ValidationError):
            redis_store.renew_leases([(invalid, key)], ttl=30, deadline=time.monotonic() + 1)
        assert 0 < redis_store.remaining_ttl(empty, key) <= 10
        with pytest.raises(ValidationError):
            redis_store.get(invalid, key)
        with pytest.raises(ValidationError):
            redis_store.compare_and_swap(invalid, "/ingest/payloads/one", None, b"p")
        with pytest.raises(ValidationError):
            redis_store.scan(invalid, "/ingest/")
        with pytest.raises(ValidationError):
            redis_store.insert(invalid, "/other", b"ordinary")
    finally:
        redis_store.delete(empty, key)


@pytest.mark.parametrize("decode", ["true", "false"])
@pytest.mark.parametrize("timeout", [None, 1])
def test_redis_url_preserves_binary_values_for_both_pools(
    redis_store, redis_config, decode, timeout,
):
    url = redis_config.fetch("kv_store.url")
    suffix = "&" if "?" in url else "?"
    redis_config.put("kv_store.url", f"{url}{suffix}decode_responses={decode}")
    scope = Scope(org=uuid4().hex)
    pointer = "/ingest/payloads/test"
    opaque = PREFIX + "binary"
    token = kv_call_timeout.set(timeout)
    try:
        redis_store.insert(scope, pointer, b"job-id", ttl=10)
        redis_store.insert(scope, opaque, b"\xff\x00", ttl=10)
        assert redis_store.get(scope, pointer) == b"job-id"
        assert redis_store.mget(scope, [pointer, opaque]) == [b"job-id", b"\xff\x00"]
    finally:
        kv_call_timeout.reset(token)
        redis_store.delete(scope, pointer)
        redis_store.delete(scope, opaque)


@pytest.mark.parametrize("blocked", ["row", "pool"])
def test_pg_close_retries_terminal_after_contention(pg, monkeypatch, blocked):
    # The shared drain budget is one sixth of the lease (250 ms here).
    monkeypatch.setattr(ingest_store, "LEASE_SECONDS", 1.5)
    scope = Scope(org="test", user="owner")
    owner = InProcessIngestJobController(kv=pg)
    swap = pg.compare_and_swap

    def fail_initial_publication(scope, key, expected, value):
        if key.startswith("/ingest/jobs/") and b'"succeeded"' in value:
            raise BackendError("initial outage")
        return swap(scope, key, expected, value)

    with (
        closing(pg.new_client()) as client,
        closing(InProcessIngestJobController(kv=client)) as observer,
        closing(owner),
        ThreadPoolExecutor(1) as executor,
    ):
        monkeypatch.setattr(pg, "compare_and_swap", fail_initial_publication)
        job = owner.submit(scope=scope, payload_id="p", source_ref="s", task=lambda: []).job
        with pytest.raises(BackendError, match=job.id):
            owner.close()
        assert owner.status(job.id, scope=scope).status == "succeeded"
        assert observer.status(job.id, scope=scope).status == "running"
        with ExitStack() as stack:
            conn = stack.enter_context(pg.blocker())
            if blocked == "row":
                pg.execute(conn, "BEGIN")
                pg.lock_row(conn, f"/ingest/jobs/{job.id}")
            else:
                stack.enter_context(pg.blocker())
            monkeypatch.setattr(pg, "compare_and_swap", swap)
            with pytest.raises(BackendError, match=job.id):
                executor.submit(owner.close).result(timeout=1)
            assert owner.status(job.id, scope=scope).status == "succeeded"
            assert observer.status(job.id, scope=scope).status == "running"
        owner.close()
        assert observer.status(job.id, scope=scope).status == "succeeded"
