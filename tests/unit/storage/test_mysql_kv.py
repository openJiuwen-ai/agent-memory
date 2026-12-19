"""MySQL/MariaDB KV adapter: SQL shapes, TTL/CAS semantics, revival and pool contracts."""

from __future__ import annotations

# pylint: disable=protected-access  # White-box assertions cover pool and revival paths.
import sys
import time as time_module
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.errors import (
    BackendError,
    ConflictError,
    HealthCheckError,
    NotFoundError,
    ValidationError,
)
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.config import AssemblyContext
from jiuwen_memory.control.job_impl.ingest_job import InProcessIngestJobController
from jiuwen_memory.storage._mysql import (
    ID_MAX_CHARS,
    SCOPE_DIM_MAX_CHARS,
    MySQLStoreBase,
    _ConnectionPool,
    parse_kv_dsn,
)
from jiuwen_memory.storage.bootstrap import register_backends
from jiuwen_memory.storage.capability import StoreCapability
from jiuwen_memory.storage.kv import KvProducer, LeaseRenewal, kv_call_timeout
from jiuwen_memory.storage.kv_impl.mysql_kv import _MAX_IN_PARAMS, MySQLKVStore
from jiuwen_memory.storage.migration import MigrationRecord, opaque_location
from jiuwen_memory.storage.privacy_impl import KVPrivacyStore
from jiuwen_memory.storage.types import KVMemoryListResult
from tests.unit.storage.mysql_fixtures import (
    RecordingConnection,
    RecordingCursor,
    RecordingPool,
    RoutedCursor,
    bind_cursor,
)

pytestmark = pytest.mark.unit
SCOPE = Scope(org="org", space="space", user="user", agent="agent", session="session")
SCOPE_PARAMS = ("org", "space", "user", "agent", "session")
DSN = "mariadb://user:secret@example.invalid:3306/memory"


def make_store(**kwargs):
    kwargs.setdefault("dsn", DSN)
    kwargs.setdefault("dialect", "mariadb")
    return MySQLKVStore(**kwargs)


def calls(cursor, prefix: str):
    return [c for c in cursor.calls if c[0].startswith(prefix)]


def test_registered_factory_is_lazy_and_validates_required_parameters():
    register_backends()
    assert "mariadb" in KvProducer.known()
    with pytest.raises(ValidationError, match="dsn"):
        KvProducer.build("mariadb", {}, AssemblyContext())
    store = KvProducer.build(
        "mariadb",
        {"dsn": DSN, "auto_create_schema": "false", "pool_timeout": 0.25},
        AssemblyContext(),
    )
    assert isinstance(store, MySQLKVStore)
    assert store.connection_budget() == 8
    assert store.resource_descriptor() == "example.invalid:3306/memory/agent_memory_kv"
    assert "secret" not in store.resource_descriptor()
    assert store._auto_create_schema is False
    assert StoreCapability.CONDITIONAL_KV in store.capabilities()
    assert StoreCapability.RESOURCE_DESCRIPTOR in store.capabilities()
    assert store.store_type().value == "kv"


@pytest.mark.parametrize("verify_params", [{}, {"ssl_verify": False}])
def test_factory_rejects_ca_without_tls_verification(verify_params):
    register_backends()
    with pytest.raises(ValidationError, match="ssl_ca_cert requires ssl_verify=true"):
        KvProducer.build(
            "mariadb", {"dsn": DSN, "ssl_ca_cert": "ca.pem", **verify_params}, AssemblyContext()
        )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"pool_min_size": 10, "pool_max_size": 2},
        {"connect_timeout": float("inf")},
        {"connect_timeout": 0},
        {"connect_timeout": True},
        {"connect_timeout": False},
        {"pool_timeout": -1},
        {"pool_timeout": True},
        {"pool_ping_idle_seconds": -1},
        {"pool_ping_idle_seconds": True},
        {"pool_ping_idle_seconds": False},
        {"ssl_verify": True},
        {"table": "a" * 65},
    ],
)
def test_invalid_configuration_fails_before_connection(kwargs):
    with pytest.raises(ValidationError):
        make_store(**kwargs)


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://u:p@h:5432/db",
        "mariadb://u:p@h:3306",
        "mariadb://u:p@/db",
        "mariadb://u:p@h:3306/db?ssl_ca=/tmp/ca.pem",
        "mariadb://u:p@h/db?host=other",
        "mariadb://u:p@h/db?database=other",
        "mariadb://u:p@h/db?charset=latin1",
        "mariadb://u:p@h/db?charset=utf8mb4&charset=utf8mb4",
        "mariadb://u:p@h/db?local_infile=1",
        "mariadb://u:p@h/db?read_timeout=invalid",
    ],
)
def test_invalid_dsn_fails_at_construction(dsn):
    with pytest.raises(ValidationError):
        make_store(dsn=dsn)


def test_store_base_requires_explicit_config_namespace():
    with pytest.raises(TypeError, match="config_namespace"):
        MySQLStoreBase(dsn=DSN, table="memory")


@pytest.mark.parametrize("path", ["db/extra", "db%2Fextra", "/db"])
def test_dsn_requires_one_database_path_segment(path):
    with pytest.raises(ValidationError, match="single database name"):
        parse_kv_dsn(f"mariadb://host:3306/{path}")


def test_dsn_userinfo_is_percent_decoded():
    kwargs = parse_kv_dsn("mariadb://u:p%40ss@h:3306/db")
    assert kwargs["password"] == "p@ss"
    assert kwargs["user"] == "u"


def test_dsn_parses_and_pins_defaults():
    kwargs = parse_kv_dsn("mysql://u:p@h/db?charset=utf8mb4")
    assert kwargs["host"] == "h"
    assert kwargs["port"] == 3306
    assert kwargs["database"] == "db"
    assert kwargs["charset"] == "utf8mb4"


def test_late_bound_dsn_database_change_is_rejected(monkeypatch):
    """连接串在运行期换库须重新装配。"""
    store = make_store()

    def rotated(namespace=None, field=None, fallback=None):
        return "mariadb://user:secret@example.invalid:3306/other_db"

    monkeypatch.setattr(
        "jiuwen_memory.config.binding.resolve_connection_url",
        lambda *args, **kwargs: rotated(),
    )
    with pytest.raises(ValidationError, match="物理位置"):
        store._acquire_lease()
    assert store._lease is None


@pytest.mark.parametrize(
    "rotated",
    [
        "mariadb://user:secret@other-host:3306/memory",
        "mariadb://user:secret@example.invalid:3307/memory",
    ],
)
def test_late_bound_dsn_endpoint_change_is_rejected(monkeypatch, rotated):
    """换 host/port 会绕过分片物理身份去重，必须在运行期拒绝。"""
    store = make_store()
    monkeypatch.setattr(
        "jiuwen_memory.config.binding.resolve_connection_url",
        lambda *args, **kwargs: rotated,
    )
    with pytest.raises(ValidationError, match="物理位置"):
        store._acquire_lease()
    assert store._lease is None


def test_late_bound_dsn_credential_rotation_stays_allowed(monkeypatch):
    """同位置的凭据轮换是运维常规动作，必须放行。"""
    store = make_store()
    rotated = "mariadb://rotated:fresh@example.invalid:3306/memory"
    monkeypatch.setattr(
        "jiuwen_memory.config.binding.resolve_connection_url",
        lambda *args, **kwargs: rotated,
    )
    assert store._resolved_dsn() == rotated


# -- schema DDL ------------------------------------------------------------------- #


def test_index_name_fits_identifier_limit_for_long_tables():
    """构造期放行 ≤64 字符表名，索引名不得再超限（用摘要短名）。"""
    store = make_store(table="a" * 60)
    cursor = RecordingCursor()
    store._create_schema_objects(cursor)
    index_sql = calls(cursor, "create index")[0][0]
    backtick_name = index_sql.split("create index ", 1)[1].split(" on", 1)[0]
    assert len(backtick_name) - 2 <= 64


def test_schema_ddl_is_idempotent_and_bin_collated():
    store = make_store()
    cursor = RecordingCursor()
    store._create_schema_objects(cursor)
    table_sql, _ = cursor.calls[0]
    assert table_sql.startswith(f"create table if not exists {store._table_ref} (")
    assert "`key` varchar(165) not null" in table_sql
    assert "value mediumblob not null" in table_sql
    assert "collate=utf8mb4_nopad_bin" in table_sql
    assert (
        "primary key (scope_org, scope_space, scope_user, scope_agent, scope_session, `key`)"
        in table_sql
    )
    index_sql = calls(cursor, "create index")[0][0]
    assert "am_" in index_sql and "_expires" in index_sql
    assert "(expires_at)" in index_sql
    # 建索引前先探测同义索引（预建脚本可能已建）。
    assert calls(cursor, "select index_name")


# -- CRUD 与 TTL 语义 --------------------------------------------------------------- #


def test_get_filters_expired_rows_and_raises_not_found():
    store = make_store()
    cursor = RecordingCursor()
    bind_cursor(store, cursor)
    with pytest.raises(NotFoundError):
        store.get(SCOPE, "missing")
    statement, params = calls(cursor, "select value")[0]
    assert "scope_org = %s and scope_space = %s and scope_user = %s" in statement
    assert " and org = " not in statement
    assert "`key` = %s" in statement
    assert "expires_at is null or expires_at > unix_timestamp(now(6)) + 0.0" in statement
    assert params == (*SCOPE_PARAMS, "missing")


def test_get_returns_bytes():
    store = make_store()
    cursor = RecordingCursor(one=[(b"payload",)])
    bind_cursor(store, cursor)
    assert store.get(SCOPE, "k") == b"payload"


def test_update_rowcount_zero_is_not_found_and_writes_ttl_case():
    store = make_store()
    cursor = RecordingCursor(one=[(1,)], rowcounts=[1, 0])
    bind_cursor(store, cursor)
    with pytest.raises(NotFoundError):
        store.update(SCOPE, "k", b"v", ttl=60.0)
    statement, params = calls(cursor, "update")[0]
    assert "set value = %s" in statement
    ttl_case = "case when %s + 0.0 > 0 then unix_timestamp(now(6)) + 0.0 + %s else null end"
    assert ttl_case in statement
    assert "expires_at is null or expires_at > unix_timestamp(now(6)) + 0.0" in statement
    assert params[:3] == (b"v", 60.0, 60.0)


def test_delete_is_unconditional_and_idempotent():
    store = make_store()
    cursor = RecordingCursor()
    bind_cursor(store, cursor)
    store.delete(SCOPE, "gone")
    statement, params = calls(cursor, "delete")[0]
    assert "expires_at" not in statement
    assert params == (*SCOPE_PARAMS, "gone")


def test_mget_preserves_order_and_requires_all_keys():
    store = make_store()
    cursor = RecordingCursor(batches=[[("a", b"1"), ("b", b"2")]])
    bind_cursor(store, cursor)
    assert store.mget(SCOPE, ["b", "a", "b"]) == [b"2", b"1", b"2"]
    assert calls(cursor, "select `key`")[0][1] == (*SCOPE_PARAMS, "b", "a")

    cursor2 = RecordingCursor(batches=[[("a", b"1")]])
    bind_cursor(store, cursor2)
    with pytest.raises(NotFoundError):
        store.mget(SCOPE, ["a", "missing"])


def test_partial_skips_missing_and_deduplicates_before_one_live_read():
    store = make_store()
    cursor = RecordingCursor(batches=[[("a", b"")]])
    bind_cursor(store, cursor)
    assert store.mget_partial(SCOPE, []) == {}
    assert store.mget_partial(SCOPE, ["a", "missing", "a"]) == {"a": b""}
    [(statement, params)] = cursor.calls
    assert "expires_at" in statement and "scope_session = %s" in statement
    assert params == (*SCOPE_PARAMS, "a", "missing")


def test_scan_uses_left_prefix_without_like():
    store = make_store()
    cursor = RecordingCursor(batches=[[("/memory/x", b"1")]])
    bind_cursor(store, cursor)
    assert store.scan(SCOPE, "/memory/") == [("/memory/x", b"1")]
    statement, params = calls(cursor, "select `key`")[0]
    assert "like" not in statement
    assert "left(`key`, char_length(%s)) = %s" in statement
    assert params[-2:] == ("/memory/", "/memory/")


def test_scopes_returns_distinct_five_dims():
    store = make_store()
    cursor = RecordingCursor(batches=[[("o", "s", "u", "a", "e")]])
    bind_cursor(store, cursor)
    assert store.scopes() == [Scope(org="o", space="s", user="u", agent="a", session="e")]
    statement = calls(cursor, "select distinct")[0][0]
    assert statement.count("scope_") == 5


def test_remaining_ttl_contract_boundaries():
    store = make_store()
    missing = RecordingCursor()
    bind_cursor(store, missing)
    assert store.remaining_ttl(SCOPE, "k") is None

    permanent = RecordingCursor(one=[(None, None)])
    bind_cursor(store, permanent)
    assert store.remaining_ttl(SCOPE, "k") == 0.0

    expired = RecordingCursor(one=[(100.0, -5.0)])
    bind_cursor(store, expired)
    assert store.remaining_ttl(SCOPE, "k") is None

    live = RecordingCursor(one=[(1_000_000.0, 42.5)])
    bind_cursor(store, live)
    assert store.remaining_ttl(SCOPE, "k") == 42.5


def test_now_reads_storage_clock():
    store = make_store()
    cursor = RecordingCursor(one=[(1_700_000_000.25,)])
    bind_cursor(store, cursor)
    assert store.now() == 1_700_000_000.25
    assert "unix_timestamp(now(6))" in calls(cursor, "select")[0][0]


def test_list_delegates_to_scan_and_isolates_bad_bytes(monkeypatch):
    store = make_store()
    monkeypatch.setattr(store, "scan", lambda scope, prefix="": [])
    result = store.list(SCOPE)
    assert isinstance(result, KVMemoryListResult)
    assert result.count == 0

    monkeypatch.setattr(store, "scan", lambda scope, prefix="": [("/memory/x", b"\xff")]
    )
    assert store.list(SCOPE).count == 0  # 坏字节被 load_memory_unit 隔离


def existing_cursor(store, *, existed=True, key_rows=None, engine="InnoDB"):
    if key_rows is None:
        key_rows = [
            (name, None, store._collation, "varchar", 165 if name == "key" else 120)
            for name in store.EXPECTED_PRIMARY_KEY
        ]
    return RoutedCursor({
        "select table_name from information_schema.tables": [("kv",)] if existed else [],
        "select column_name from information_schema.columns": [
            (name,) for name in store.EXPECTED_SHAPE_COLUMNS
        ],
        "index_name = 'primary'": key_rows,
        "select engine from information_schema.tables": [(engine,)],
        "select column_name, data_type, is_nullable": [
            ("value", "mediumblob", "NO"), ("expires_at", "double", "YES")
        ],
    })


def test_create_schema_idempotent_tolerates_ddl_races():
    store = make_store()
    for statement, code in [("create table", 1050), ("create index", 1061)]:
        raced = existing_cursor(store, existed=False)
        raced.failures[statement] = Exception(code, "already exists")
        store._create_schema_idempotent(raced)

    # 非竞态错误原样上抛（BackendError 归一发生在 _new_pool 建池边界，不在本层吞）。
    fatal = RecordingCursor(failures={"create table": Exception(1146, "no db")})
    with pytest.raises(Exception, match="no db"):
        store._create_schema_idempotent(fatal)


# -- insert 复活路径 --------------------------------------------------------------- #


def test_insert_revives_expired_row_in_one_transaction(monkeypatch):
    store = make_store()
    cursor = RecordingCursor(rowcounts=[1, 1])
    pool = RecordingPool(cursor)
    monkeypatch.setattr(store, "_new_pool", lambda dsn: pool)

    store.insert(SCOPE, "k", b"v", ttl=30.0)

    (lock_sql, lock_params), (revival_sql, revival_params) = cursor.calls
    assert lock_sql.startswith("insert into")
    assert lock_sql.endswith("on duplicate key update `key` = `key`")
    assert lock_params == (*SCOPE_PARAMS, "k")
    assert revival_sql.startswith("update")
    assert "expires_at is not null and expires_at <= unix_timestamp(now(6)) + 0.0" in revival_sql
    assert revival_params[:3] == (b"v", 30.0, 30.0)
    assert pool.connection.commits == 1
    assert pool.connection.rollbacks == 0
    assert pool.returns == [(pool.connection, False)]


def test_insert_conflict_on_live_row_rolls_back(monkeypatch):
    store = make_store()
    cursor = RecordingCursor(rowcounts=[1, 0])
    pool = RecordingPool(cursor)
    monkeypatch.setattr(store, "_new_pool", lambda dsn: pool)

    with pytest.raises(ConflictError):
        store.insert(SCOPE, "k", b"v")
    assert pool.connection.commits == 0
    assert pool.connection.rollbacks == 1


def test_insert_non_duplicate_error_propagates_as_backend_error():
    store = make_store()
    cursor = RecordingCursor(failures={"insert into": Exception(1146, "no table")})
    bind_cursor(store, cursor)
    with pytest.raises(BackendError):
        store.insert(SCOPE, "k", b"v")


def test_insert_validates_namespace_lengths_before_any_sql():
    store = make_store()
    cursor = RecordingCursor()
    bind_cursor(store, cursor)
    long_scope = Scope(
        org="o" * (SCOPE_DIM_MAX_CHARS + 1), space="s", user="u", agent="a", session="e"
    )
    with pytest.raises(ValidationError, match="MariaDB"):
        store.insert(long_scope, "k", b"v")
    with pytest.raises(ValidationError, match="MariaDB"):
        store.insert(SCOPE, "k" * (ID_MAX_CHARS + 1), b"v")
    assert cursor.calls == []


# -- ConditionalKV ---------------------------------------------------------------- #


def test_create_if_absent_conflict_on_duplicate():
    store = make_store()
    cursor = RecordingCursor(failures={"insert into": Exception(1062, "dup")})
    bind_cursor(store, cursor)
    with pytest.raises(ConflictError):
        store.create_if_absent(SCOPE, "k", b"v")
    # create 路径没有复活语义：不存在 UPDATE 语句。
    assert calls(cursor, "update") == []


def test_replace_if_value_matches_whole_value():
    store = make_store()
    cursor = RecordingCursor(rowcounts=[1])
    bind_cursor(store, cursor)
    store.replace_if_value(SCOPE, "k", b"old", b"new")
    statement, params = calls(cursor, "update")[0]
    assert "value = %s" in statement
    assert params == (b"new", *SCOPE_PARAMS, "k", b"old")

    cursor2 = RecordingCursor(rowcounts=[0])
    bind_cursor(store, cursor2)
    with pytest.raises(ConflictError):
        store.replace_if_value(SCOPE, "k", b"stale", b"new")


def test_delete_if_value_returns_rowcount_truth():
    store = make_store()
    cursor = RecordingCursor(rowcounts=[1])
    bind_cursor(store, cursor)
    assert store.delete_if_value(SCOPE, "k", b"v") is True
    cursor2 = RecordingCursor(rowcounts=[0])
    bind_cursor(store, cursor2)
    assert store.delete_if_value(SCOPE, "k", b"v") is False


def test_read_many_is_partial_without_expiry_filter():
    store = make_store()
    cursor = RecordingCursor(batches=[[("a", b"1")]])
    bind_cursor(store, cursor)
    assert store.read_many(SCOPE, ["a", "gone"]) == {"a": b"1"}
    assert "expires_at" not in calls(cursor, "select `key`")[0][0]


def test_compare_and_swap_branches():
    store = make_store()
    absent = RecordingCursor()
    bind_cursor(store, absent)
    assert store.compare_and_swap(SCOPE, "k", None, None) is True

    conflict = RecordingCursor(rowcounts=[1, 0])
    bind_cursor(store, conflict)
    assert store.compare_and_swap(SCOPE, "k", None, b"v") is False

    update = RecordingCursor(one=[(1,)], rowcounts=[1, 1])
    bind_cursor(store, update)
    assert store.compare_and_swap(SCOPE, "k", b"old", b"new") is True
    statement, params = calls(update, "update")[0]
    assert "expires_at = null" in statement
    assert params == (b"new", *SCOPE_PARAMS, "k", b"old")

    delete = RecordingCursor(one=[(1,)], rowcounts=[1, 0])
    bind_cursor(store, delete)
    assert store.compare_and_swap(SCOPE, "k", b"old", None) is False


def test_compare_exchange_preserves_expiry():
    store = make_store()
    cursor = RecordingCursor(one=[(1,)], rowcounts=[1, 1])
    bind_cursor(store, cursor)
    assert store.compare_exchange(SCOPE, "k", b"old", b"new") is True
    assert "expires_at = null" not in calls(cursor, "update")[0][0]


# -- 陈旧连接自愈 ------------------------------------------------------------------ #


def test_stale_connection_retries_operation_once():
    store = make_store()
    cursor = RecordingCursor(
        one=[(b"payload",)],
        failures={"select value": Exception(2006, "server gone away")},
    )
    bind_cursor(store, cursor)
    assert store.get(SCOPE, "k") == b"payload"
    assert len(calls(cursor, "select value")) == 2


def test_non_stale_errors_do_not_retry():
    store = make_store()
    cursor = RecordingCursor(failures={"select value": Exception(1146, "no table")})
    bind_cursor(store, cursor)
    with pytest.raises(BackendError):
        store.get(SCOPE, "k")
    assert len(calls(cursor, "select value")) == 1


# -- migration 契约 ----------------------------------------------------------------- #


def test_migration_read_bounds_value_and_reports_identity():
    store = make_store()
    oversized = RecordingCursor(one=[(None,)])
    bind_cursor(store, oversized)
    assert store.migration_read(SCOPE, "k", max_value_bytes=4) is None

    missing = RecordingCursor()
    bind_cursor(store, missing)
    with pytest.raises(NotFoundError):
        store.migration_read(SCOPE, "k", max_value_bytes=4)

    assert store.migration_scan_supported() is True
    assert store.migration_identity() == store.migration_identity()


def test_migration_records_iterates_pages_without_oversized_values(monkeypatch):
    store = make_store()
    pages = iter([[("k1",), ("k2",)], []])
    monkeypatch.setattr(store, "_migration_key_page", lambda clause, params, after: next(pages))

    def fake_read(scope, key, *, max_value_bytes):
        if key == "k1":
            return b"v1"
        raise NotFoundError("kv", key)

    monkeypatch.setattr(store, "migration_read", fake_read)
    records = list(store.migration_records(SCOPE))
    assert records == [MigrationRecord("k1", b"v1", "k1")]


def test_lease_slot_released_when_getconn_fails(monkeypatch):
    """池借出失败（超时/池关闭）不得泄漏 lease 名额，否则退役池永不显式关闭。"""
    store = make_store()
    pool = RecordingPool()

    def boom():
        raise BackendError("MariaDB connection pool is closed")

    pool.getconn = boom
    monkeypatch.setattr(store, "_new_pool", lambda dsn: pool)
    with pytest.raises(HealthCheckError):
        store.health()
    assert store._lease.active == 0
    store.close()
    assert pool.closed == 1  # 名额归零后，close() 必须显式关闭退役池


# -- 连接池 ------------------------------------------------------------------- #


def test_pool_pings_after_idle_and_discards_dead():
    c1, c2, c3 = RecordingConnection(), RecordingConnection(), RecordingConnection()
    pool = _ConnectionPool(0, 4, connect=iter([c1, c2, c3]).__next__, timeout=1)
    assert pool.getconn() is c1  # 新建并借出
    pool.putconn(c1)
    # 归还后人为把 idle_since 拨老，触发下一次借出的 ping 探活。
    pool._idle[0] = (c1, time_module.monotonic() - 60)
    assert pool.getconn() is c1
    assert c1.pings == 1

    assert pool.getconn() is c2  # idle 已空 → 新建借出
    c2.dead = True
    pool.putconn(c2)
    pool._idle[-1] = (c2, time_module.monotonic() - 60)
    assert pool.getconn() is c3  # c2 ping 失败被丢弃，向下新建
    assert c2.open is False


def test_ensure_rejects_preexisting_table_with_wrong_shape():
    """同名异形预存表：缺预期列即拒绝写入（防 1072 与数据损坏）。"""
    store = make_store()
    cursor = RecordingCursor(
        one=[("agent_memory_kv",)],                       # information_schema.TABLES：表存在
        batches=[[("id",), ("embedding",), ("scope_org",)]],  # information_schema.COLUMNS：异形
    )
    with pytest.raises(ValidationError, match="expires_at"):
        store._create_schema_idempotent(cursor)


def test_ensure_accepts_preexisting_table_with_expected_shape():
    store = make_store()
    cursor = existing_cursor(store)
    store._create_schema_idempotent(cursor)  # 形状一致：建索引收尾，不抛
    assert calls(cursor, "create index")


def test_idle_ping_runs_outside_pool_lock():
    """空闲连接探活期间其他线程仍可借还连接。"""
    import threading

    pool = _ConnectionPool(0, 2, connect=iter([RecordingConnection()]).__next__, timeout=2)
    conn = pool.getconn()
    ping_started = threading.Event()
    probe_result: dict[str, bool | None] = {"acquired": None}

    def stuck_ping(reconnect=False):
        ping_started.set()
        time_module.sleep(0.3)  # 模拟静默丢包的 COM_PING

    conn.ping = stuck_ping
    pool.putconn(conn)
    pool._idle[0] = (conn, time_module.monotonic() - 60)

    def probe():
        ping_started.wait(1)
        acquired = pool._condition.acquire(blocking=False)
        probe_result["acquired"] = acquired
        if acquired:
            pool._condition.release()

    probe_thread = threading.Thread(target=probe)
    probe_thread.start()
    pool.getconn()  # 主线程借出：触发空闲探活
    probe_thread.join(2)
    assert probe_result["acquired"] is True


def test_new_pool_closes_pool_on_keyboard_interrupt(monkeypatch):
    """init 的建表阶段被 Ctrl-C 打断：池必须关闭，且 KeyboardInterrupt 原样上抛。"""
    store = make_store()
    closed: list[int] = []

    class FakePool:
        def __init__(self, *args, **kwargs):
            self.connection = RecordingConnection()

        def getconn(self, deadline=None):
            return self.connection

        def putconn(self, conn, close=False):
            assert conn is self.connection

        def closeall(self):
            self.connection.close()
            closed.append(1)

    monkeypatch.setattr("jiuwen_memory.storage._mysql._ConnectionPool", FakePool)
    monkeypatch.setattr(
        store,
        "_create_schema_idempotent",
        lambda cursor: (_ for _ in ()).throw(KeyboardInterrupt()),
    )
    # CI 只装 [dev] extra（不含 PyMySQL）：缺失时 _new_pool 先把 ImportError 归一为
    # BackendError，测不到中断路径——此时跳过；装了驱动才验证。
    pytest.importorskip("pymysql", reason="PyMySQL 未安装，跳过建池中断回收路径")
    with pytest.raises(KeyboardInterrupt):
        store._new_pool(DSN)
    assert closed == [1]


@pytest.mark.parametrize(
    ("target", "version", "comment"),
    [
        ("mysql", "8.4.13", "MySQL Community Server"),
        ("mariadb", "11.8.8-MariaDB", "MariaDB Server"),
    ],
)
def test_pool_connections_pin_utc_timezone_and_found_rows(monkeypatch, target, version, comment):
    register_backends()
    dsn = f"{target}://user:secret@example.invalid:3306/memory"
    store = KvProducer.build(target, {"dsn": dsn}, AssemblyContext())
    captured: dict[str, object] = {}
    found_rows_flag = 1 << 1

    def connect(**kwargs):
        captured.update(kwargs)
        rows = [(version, comment, 0, "memory", "agent_memory_kv")]
        return RecordingConnection(RecordingCursor(one=rows))

    monkeypatch.setitem(sys.modules, "pymysql", SimpleNamespace(connect=connect))
    client = SimpleNamespace(FOUND_ROWS=found_rows_flag)
    monkeypatch.setitem(sys.modules, "pymysql.constants", SimpleNamespace(CLIENT=client))
    monkeypatch.setattr(store, "_create_schema_idempotent", lambda cursor: None)
    try:
        store.health()
    finally:
        store.close()

    assert captured.get("client_flag", 0) & found_rows_flag
    assert captured["init_command"] == "SET time_zone = '+00:00'"
    assert captured["autocommit"] is False
    assert captured["binary_prefix"] is True
    assert captured["charset"] == "utf8mb4"


@pytest.mark.parametrize(
    ("target", "version", "comment"),
    [
        ("mysql", "8.4.13", "MySQL Community Server"),
        ("mariadb", "11.8.8-MariaDB", "MariaDB Server"),
    ],
)
def test_connections_pin_read_committed_isolation(monkeypatch, target, version, comment):
    """建连即钉 READ COMMITTED，不依赖服务器默认值（与 PostgreSQL 同口径）。

    两种服务器的默认级别都是 REPEATABLE READ：``compare_and_swap_many`` 第一轮对
    不存在的行 ``FOR UPDATE`` 会取间隙锁，间隙锁彼此兼容，两个并发写入各自插入时
    互相等待对方的间隙锁，一方拿到 1213 死锁而不是契约承诺的 ``False``。
    """
    register_backends()
    store = KvProducer.build(
        target, {"dsn": f"{target}://user:secret@example.invalid:3306/memory"}, AssemblyContext()
    )
    cursor = RecordingCursor(one=[(version, comment, 0, "memory", "agent_memory_kv")])

    def connect(**kwargs):
        return RecordingConnection(cursor)

    monkeypatch.setitem(sys.modules, "pymysql", SimpleNamespace(connect=connect))
    client = SimpleNamespace(FOUND_ROWS=0)
    monkeypatch.setitem(sys.modules, "pymysql.constants", SimpleNamespace(CLIENT=client))
    monkeypatch.setattr(store, "_create_schema_idempotent", lambda cursor: None)
    try:
        store.health()
    finally:
        store.close()

    [(statement, params)] = calls(cursor, "set session transaction isolation level")
    assert "read committed" in statement, "隔离级别是常量，不从服务器默认值继承"
    assert params == ()
    statements = [sql for sql, _ in cursor.calls]
    pinned_at = statements.index(statement)
    first_table_access = next(i for i, sql in enumerate(statements) if "agent_memory_kv`" in sql)
    assert pinned_at < first_table_access, (
        "必须早于任何访问业务表的语句，否则首批事务跑在服务器默认级别上"
    )


def test_health_reports_table_failure_on_an_existing_pool(monkeypatch):
    store = make_store(table="kv_for_health")
    cursor = RecordingCursor()
    pool = RecordingPool(cursor)
    monkeypatch.setattr(store, "_new_pool", lambda dsn: pool)

    store.health()
    [(probe, _)] = cursor.calls
    assert probe.endswith("from `memory`.`kv_for_health` limit 0")
    failure = RuntimeError(1142, "SELECT command denied to user for table 'kv_for_health'")
    cursor.failures[probe] = failure

    with pytest.raises(HealthCheckError) as exc:
        store.health()
    assert exc.value.__cause__ is failure
    assert len(pool.returns) == 2
    store.close()
    assert pool.closed == 1


def test_tls_requires_negotiated_cipher_and_discards_plaintext(monkeypatch):
    store = make_store(ssl_verify=True, ssl_ca_cert="unused-ca.pem")
    conn = RecordingConnection(RecordingCursor(one=[("Ssl_cipher", "")]))

    class Driver:
        @staticmethod
        def connect(**kwargs):
            return conn

    with pytest.raises(BackendError, match="verified TLS"):
        store._connect(Driver, store._connect_kwargs(DSN))
    assert not conn.open


def test_verified_driver_refuses_no_tls_server_before_sending_authentication(monkeypatch):
    import ssl

    pymysql = pytest.importorskip("pymysql")
    store = make_store(ssl_verify=True, ssl_ca_cert="unused-ca.pem")
    monkeypatch.setattr(
        pymysql.connections.Connection, "_create_ssl_ctx", lambda *_: ssl.create_default_context()
    )
    conn = pymysql.connect(defer_connect=True, **store._connect_kwargs(DSN))
    conn.server_version = "10.11.20-MariaDB"
    conn.server_capabilities = 0
    conn.salt = b"01234567890123456789"
    monkeypatch.setattr(conn, "write_packet", lambda _: pytest.fail("sent cleartext handshake"))
    with pytest.raises(pymysql.OperationalError, match="SSL is required"):
        conn._request_authentication()


def test_credentials_default_port_and_encoding_do_not_change_location():
    alternate = make_store(dsn="mysql://new:pass@EXAMPLE.invalid/m%65mory")
    original = make_store()
    assert alternate.resource_descriptor() == original.resource_descriptor()
    assert alternate.migration_identity() == original.migration_identity()


def test_value_size_bound_applies_before_sending_bytes(monkeypatch):
    store = make_store()
    monkeypatch.setattr(type(store), "MAX_VALUE_BYTES", 3)
    for write in (store.insert, store.update, store.create_if_absent):
        with pytest.raises(ValidationError, match="3 bytes"):
            write(SCOPE, "k", b"1234")
    for write in (store.compare_exchange, store.replace_if_value, store.compare_and_swap):
        with pytest.raises(ValidationError, match="3 bytes"):
            write(SCOPE, "k", b"old", b"1234")


def test_tls_kwargs_reach_the_driver():
    """ssl_verify 必须真的把 CA 与双校验开关交给驱动（正向路径，不只测拒绝）。"""
    store = make_store(ssl_verify=True, ssl_ca_cert="/tmp/ca.pem")
    kwargs = store._connect_kwargs(DSN)
    assert kwargs["ssl_ca"] == "/tmp/ca.pem"
    assert kwargs["ssl_verify_cert"] is True
    assert kwargs["ssl_verify_identity"] is True


def test_pool_putconn_rejects_foreign_connection():
    pool = _ConnectionPool(1, 1, connect=RecordingConnection, timeout=1)
    with pytest.raises(BackendError, match="borrowed"):
        pool.putconn(RecordingConnection())


def test_ensure_rejects_table_without_matching_primary_key():
    """预存表必须有完整主键才能保证同一 scope 的 key 唯一。"""
    store = make_store()
    cursor = RecordingCursor(
        one=[("agent_memory_kv",)],
        batches=[
            [(name,) for name in store.EXPECTED_SHAPE_COLUMNS],
            [],  # information_schema.STATISTICS：无 PRIMARY
        ],
    )
    with pytest.raises(ValidationError, match="主键"):
        store._create_schema_idempotent(cursor)


@pytest.mark.parametrize("column", [
    ("key", 25, "utf8mb4_nopad_bin", "varchar", 165),
    ("key", None, "utf8mb4_bin", "varchar", 165),
    ("key", None, "utf8mb4_general_ci", "varchar", 165),
    ("key", None, "utf8mb4_nopad_bin", "char", 165),
])
def test_existing_key_columns_require_exact_comparison(column):
    store = make_store()
    key_rows = [(n, None, "utf8mb4_nopad_bin", "varchar", 120)
                for n in store.EXPECTED_PRIMARY_KEY[:-1]] + [column]
    with pytest.raises(ValidationError, match="主键"):
        store._create_schema_idempotent(existing_cursor(store, key_rows=key_rows))


def test_nontransactional_engine_is_rejected():
    store = make_store()
    with pytest.raises(ValidationError, match="InnoDB"):
        store._create_schema_idempotent(existing_cursor(store, engine="MyISAM"))


def test_rollback_failure_discards_connection_and_preserves_original(monkeypatch):
    store = make_store()
    pool = RecordingPool()
    monkeypatch.setattr(store, "_new_pool", lambda dsn: pool)

    def failed_rollback():
        raise RuntimeError("rollback failed")

    monkeypatch.setattr(pool.connection, "rollback", failed_rollback)
    with pytest.raises(ConflictError):
        with store.transaction():
            raise ConflictError(entity="key", key="k")
    assert not pool.connection.open
    assert pool.returns == [(pool.connection, True)]


def test_commit_ack_loss_does_not_repeat_mutation(monkeypatch):
    store = make_store()
    pool = RecordingPool()
    monkeypatch.setattr(store, "_new_pool", lambda dsn: pool)

    def lost_ack():
        raise Exception(2013, "connection lost during commit")

    monkeypatch.setattr(pool.connection, "commit", lost_ack)
    with pytest.raises(BackendError, match="outcome unknown"):
        store.delete(SCOPE, "key")
    assert len(calls(pool.connection.recording_cursor, "delete")) == 1


def test_migration_page_binds_both_prefix_operands():
    store = make_store()
    cursor = RecordingCursor()
    bind_cursor(store, cursor)
    assert list(store.migration_records(SCOPE, after="/memory/a")) == []
    statement, params = cursor.calls[0]
    assert statement.count("%s") == len(params)
    assert params[-3:] == ("/memory/", "/memory/", "/memory/a")


# -- metadata 过滤编译（共享编译器，向量检索同源） ------------------------------------- #


MYSQL_DSN = "mysql://user:secret@example.invalid:3306/memory"


def test_mysql_store_defaults_to_mysql_dialect():
    store = MySQLKVStore(dsn=MYSQL_DSN)
    assert store.backend_info() == ("mysql", None)
    cursor = RecordingCursor()
    store._create_schema_objects(cursor)
    assert "collate=utf8mb4_0900_bin" in calls(cursor, "create table")[0][0]


@pytest.mark.parametrize("dialect,collation", [
    ("mysql", "utf8mb4_0900_bin"), ("mariadb", "utf8mb4_nopad_bin"),
])
def test_explicit_sql_target_selects_collation_and_migration_identity(dialect, collation):
    from jiuwen_memory.config.encryption import deployment_bindings

    register_backends()
    ctx = AssemblyContext.from_dict({
        "globals": {"storage_encryption_enabled": True},
        "kv_store": {"default": {"target": dialect, "params": {"dsn": MYSQL_DSN}}},
    })
    store = KvProducer.build(dialect, {"dsn": MYSQL_DSN}, ctx)
    cursor = RecordingCursor()
    store._create_schema_objects(cursor)
    assert f"collate={collation}" in calls(cursor, "create table")[0][0]
    assert store.store_type().value == "kv"
    assert store.backend_info() == (("mysql" if dialect == "mysql" else "MariaDBKVStore"), None)
    assert store.supports_compare_and_swap()
    assert store.migration_scan_supported()
    assert store.resource_descriptor() == "example.invalid:3306/memory/agent_memory_kv"
    assert store.migration_identity() == opaque_location(dialect, store.resource_descriptor())
    assert deployment_bindings(ctx) == {}


@pytest.mark.parametrize("dialect,version,comment", [
    ("mysql", "8.4.8", "MySQL Community Server - GPL"),
    ("mariadb", "11.8.8-MariaDB", "MariaDB Server"),
])
def test_selects_matching_server_on_each_connection(dialect, version, comment):
    store = make_store(dsn=MYSQL_DSN, dialect=dialect)
    row = (version, comment, 0, "memory", "agent_memory_kv")
    conn = RecordingConnection(RecordingCursor(one=[row]))
    driver = SimpleNamespace(connect=lambda **_: conn)
    assert store._connect(driver, store._connect_kwargs(MYSQL_DSN)) is conn


@pytest.mark.parametrize("missing_database", [True, False])
@pytest.mark.parametrize("dialect,version,comment", [
    ("mysql", "11.8.8-MariaDB", "MariaDB Server"),
    ("mariadb", "8.4.8", "MySQL Community Server - GPL"),
    ("mysql", "8.0.43", "MySQL Community Server - GPL"),
    ("mysql", "8.4.8", "Percona Server"),
])
def test_wrong_product_is_closed_before_ddl(dialect, version, comment, missing_database):
    store = make_store(dsn=MYSQL_DSN, dialect=dialect)
    row = (version, comment, 0, "memory", "agent_memory_kv")
    conn = RecordingConnection(RecordingCursor(one=[row]))

    def connect(**options):
        if missing_database and "database" in options:
            raise Exception(1049, "unknown database")
        return conn

    with pytest.raises(ValidationError, match="server"):
        store._connect(SimpleNamespace(connect=connect), store._connect_kwargs(MYSQL_DSN))
    assert not conn.open
    assert not calls(conn.recording_cursor, "create")


def test_mysql_dsn_and_dialect_mismatch_fail_at_assembly():
    with pytest.raises(ValidationError, match="mysql://"):
        make_store(dialect="mysql")
    with pytest.raises(ValidationError, match="dialect"):
        make_store(dialect="unsupported")


def test_mysql_duplicate_index_race_requires_a_real_expiry_index():
    store = make_store(dsn=MYSQL_DSN, dialect="mysql")
    cursor = existing_cursor(store)
    cursor.failures["create index"] = Exception(1061, "duplicate index")
    reads = 0
    fetchall = cursor.fetchall

    def index_visible_after_race():
        nonlocal reads
        if cursor.calls[-1][0].startswith("select index_name, column_name, seq_in_index"):
            reads += 1
            return [] if reads == 1 else [("competing_name", "expires_at", 1)]
        return fetchall()

    cursor.fetchall = index_visible_after_race
    store._create_schema_idempotent(cursor)
    assert reads == 2
    assert len(calls(cursor, "create index")) == 1
    assert "if not exists" not in calls(cursor, "create index")[0][0]


def test_mysql_bootstrap_database_uses_product_collation_after_verification():
    store = make_store(dsn=MYSQL_DSN, dialect="mysql")
    row = ("8.4.8", "MySQL Community Server", 0, "memory", "agent_memory_kv")
    bootstrap = RecordingConnection(RecordingCursor(one=[row]))
    normal = RecordingConnection(RecordingCursor(one=[row]))
    attempts = iter([None, bootstrap, normal])

    def connect(**kwargs):
        connection = next(attempts)
        if connection is None:
            raise Exception(1049, "unknown database")
        assert ("database" in kwargs) == (connection is normal)
        return connection

    driver = SimpleNamespace(connect=connect)
    result = store._connect(driver, store._connect_kwargs(MYSQL_DSN))
    assert result is normal
    assert not bootstrap.open
    statements = [sql for sql, _ in bootstrap.recording_cursor.calls]
    assert statements[0].startswith("select version(), @@version_comment, @@lower_case_table_names")
    # 建库的排序规则取决于服务器身份，必须校验之后才建库；中间只隔钉隔离级别的常量语句。
    assert statements[1] == "set session transaction isolation level read committed"
    assert statements[2].endswith("character set utf8mb4 collate utf8mb4_0900_bin")


@pytest.mark.parametrize("dialect,version,comment", [
    ("mysql", "8.4.13", "MySQL Community Server"),
    ("mariadb", "11.8.8-MariaDB", "MariaDB Server"),
])
@pytest.mark.parametrize("mode", [1, 2])
def test_folded_names_fail_before_database_creation(dialect, version, comment, mode):
    store = make_store(dsn=MYSQL_DSN.replace("/memory", "/Memory"), dialect=dialect, table="KV")
    conn = RecordingConnection(RecordingCursor(one=[(version, comment, mode, "memory", "kv")]))

    def connect(**kwargs):
        if "database" in kwargs:
            raise Exception(1049, "unknown database")
        return conn

    with pytest.raises(ValidationError, match="lower_case_table_names.*memory.*kv"):
        store._connect(SimpleNamespace(connect=connect), store._connect_kwargs(store._dsn))
    assert not conn.open
    assert not calls(conn.recording_cursor, "create")


@pytest.mark.parametrize("mode", [0, 1, 2])
def test_migration_preflight_checks_mixed_case_without_ddl(monkeypatch, mode):
    store = make_store(dsn=MYSQL_DSN, table="Users", dialect="mysql")
    row = ("8.4.13", "MySQL Community Server", mode, "memory", "users")
    conn = RecordingConnection(RecordingCursor(one=[row]))

    def connect(**kwargs):
        assert "database" not in kwargs
        return conn

    monkeypatch.setitem(sys.modules, "pymysql", SimpleNamespace(connect=connect))
    assert store.resource_descriptor().endswith("/memory/Users")
    assert not conn.recording_cursor.calls
    if mode:
        with pytest.raises(ValidationError, match="lower_case_table_names"):
            store.migration_identity()
    else:
        assert store.migration_identity() == opaque_location("mysql", store.resource_descriptor())
    assert not conn.open
    statements = [sql for sql, _ in conn.recording_cursor.calls]
    assert statements[0].startswith("select version()"), "预检先探测服务器身份"
    assert all(sql.split(" ")[0] in {"select", "set"} for sql in statements), "预检不发 DDL"

# -- mem2.0 新增可选 KV 契约 -------------------------------------------------------- #


def test_declares_shared_ingest_and_auxiliary_key_capabilities():
    """!584 的 _check_capability 只在三项声明齐全时才放行多副本摄入。"""
    store = make_store()
    assert store.supports_lease_renewal() is True
    assert store.supports_compare_and_swap() is True
    assert store.supports_shared_records() is True
    assert store.supports_atomic_batch is True
    assert store.auxiliary_key_max_chars == ID_MAX_CHARS == 165
    assert store.supports_remaining_ttl() is True
    assert store.max_value_bytes == MySQLKVStore.MAX_VALUE_BYTES == (1 << 24) - 1


def test_ingest_controller_accepts_mysql_store_as_shared():
    """回归：!584 合入后缺 renew_leases 会让 MySQL/MariaDB 的异步摄入全部 BackendError。"""
    controller = InProcessIngestJobController(kv=make_store(), require_shared=True)
    try:
        controller._check_capability()  # 不抛即放行多副本摄入
    finally:
        controller.close()


def test_privacy_store_rejects_default_limit_larger_than_mediumblob():
    """默认 64 MiB 的状态上限装不进 16 MiB 的 value 列：装配期拒绝，不留到运行期。"""
    with pytest.raises(ValidationError, match="exceeds the backend value ceiling"):
        KVPrivacyStore(make_store())
    KVPrivacyStore(make_store(), max_state_bytes=MySQLKVStore.MAX_VALUE_BYTES)


def test_renew_leases_reports_renewed_and_lost_per_key():
    store = make_store()
    other = replace(SCOPE, session="s2")
    lease = "/ingest/leases/job"
    cursor = RecordingCursor(
        one=[(1700000000.0,)],
        batches=[
            [(SCOPE.org, SCOPE.space, SCOPE.user, SCOPE.agent, SCOPE.session, lease)],
        ],
    )
    bind_cursor(store, cursor)
    outcomes = store.renew_leases(
        [(SCOPE, lease), (other, lease), (SCOPE, lease)],
        ttl=30.0, deadline=time_module.monotonic() + 30,
    )
    assert outcomes == [
        LeaseRenewal.RENEWED, LeaseRenewal.LOST, LeaseRenewal.RENEWED,
    ], "重复键按首次出现位置回填；未被 FOR UPDATE 选中的 key 报 LOST"

    # 判活与延长必须共用同一个存储端时刻：先取一次时钟，再作为绑定参数传进两条语句。
    clock, clock_params = calls(cursor, "select unix_timestamp(now(6))")[0]
    assert clock_params == ()
    select, params = calls(cursor, "select scope_org")[0]
    assert "for update" in select and "expires_at is not null and expires_at > %s" in select
    assert params == (
        *SCOPE_PARAMS, lease, "org", "space", "user", "agent", "s2", lease, 1700000000.0,
    ), "判活用取好的时钟参数，不在语句里各取一次 NOW(6)"
    update, update_params = calls(cursor, "update")[0]
    assert "greatest(expires_at, %s + %s)" in update
    assert update_params == (
        1700000000.0, 30.0, *SCOPE_PARAMS, lease,
        "org", "space", "user", "agent", "s2", lease, 1700000000.0,
    ), "延长用同一时刻，两条语句的存活集合严格一致"


def test_renew_leases_passes_its_deadline_into_the_transaction():
    store = make_store()
    seen: list[float | None] = []

    @contextmanager
    def transaction(deadline=None):
        seen.append(deadline)
        yield RecordingCursor()

    store.transaction = transaction
    deadline = time_module.monotonic() + 30
    assert store.renew_leases(
        [(SCOPE, "/ingest/leases/job")], ttl=1.0, deadline=deadline
    ) == [LeaseRenewal.LOST]
    assert seen == [deadline], "续租必须把绝对期限传进事务，等锁预算才不会吃掉整轮期限"

    with pytest.raises(ValidationError, match="only ingest lease keys"):
        store.renew_leases(
            [(SCOPE, "/memory/unit")], ttl=1.0, deadline=time_module.monotonic() + 30
        )
    with pytest.raises(ValidationError, match="positive milliseconds"):
        store.renew_leases(
            [(SCOPE, "/ingest/leases/job")], ttl=0.0,
            deadline=time_module.monotonic() + 30,
        )
    with pytest.raises(BackendError, match="deadline exceeded"):
        store.renew_leases(
            [(SCOPE, "/ingest/leases/job")], ttl=1.0,
            deadline=time_module.monotonic() - 1,
        )
    assert store.renew_leases([], ttl=1.0, deadline=time_module.monotonic() + 30) == []


def test_transaction_tightens_and_restores_lock_wait_timeout(monkeypatch):
    store = make_store()
    pool = RecordingPool(RecordingCursor(one=[(50,)]))
    monkeypatch.setattr(store, "_new_pool", lambda dsn: pool)
    with store.transaction(deadline=time_module.monotonic() + 30):
        pass
    statements = [sql for sql, _ in pool.connection.recording_cursor.calls]
    assert statements == [
        "select @@session.innodb_lock_wait_timeout",
        "set session innodb_lock_wait_timeout = 30",
        "set session innodb_lock_wait_timeout = 50",
    ], "等锁预算按剩余期限收紧，事务退出后恢复原值，不泄漏给后续普通请求"

    plain = RecordingPool(RecordingCursor(one=[(50,)]))
    monkeypatch.setattr(store, "_new_pool", lambda dsn: plain)
    with store.transaction():
        pass
    assert not plain.connection.recording_cursor.calls, "无期限的事务不动会话变量"


def test_transaction_discards_connection_when_timeout_restore_fails(monkeypatch):
    """复原失败的连接不得回池：带着收紧的会话变量复用，下一个前台调用会莫名提前超时。"""
    store = make_store()
    # 复原语句写回第一轮读到的原值 50；收紧语句写 30，两者不互相命中。
    cursor = RecordingCursor(
        one=[(50,)],
        failures={"set session innodb_lock_wait_timeout = 50": Exception(2013, "lost")},
    )
    pool = RecordingPool(cursor)
    monkeypatch.setattr(store, "_new_pool", lambda dsn: pool)

    with store.transaction(deadline=time_module.monotonic() + 30):
        pass

    assert pool.returns == [(pool.connection, True)], "复原失败的连接必须关闭，不能归还复用"


def test_transaction_honors_the_ambient_kv_call_budget(monkeypatch):
    """``kv_call_timeout`` 是后台摄入监控给单次 KV 调用的等待预算（S06）。

    PostgreSQL / SQLite / Redis 都已消费它；MySQL 若忽略，后台批次里一次等锁
    就能占满整轮摄入期限。这里断言预算被折算成期限并同时收紧取连接、等锁和
    套接字收发上限，事务退出后复原——不泄漏给池里的后续请求。
    """
    store = make_store()
    cursor = RecordingCursor(one=[(50,)])
    pool = RecordingPool(cursor)
    connection = pool.connection
    connection._read_timeout = 60
    connection._write_timeout = 60
    monkeypatch.setattr(store, "_new_pool", lambda dsn: pool)

    token = kv_call_timeout.set(5)
    try:
        with store.transaction() as active:
            assert active is cursor
            assert connection._read_timeout <= 5, "套接字读等待压进预算"
            assert connection._write_timeout <= 5, "套接字写等待压进预算"
            assert "set session innodb_lock_wait_timeout = 5" in [
                sql for sql, _ in cursor.calls
            ], "等锁预算按剩余期限收紧"
    finally:
        kv_call_timeout.reset(token)

    assert (connection._read_timeout, connection._write_timeout) == (60, 60), (
        "归还池前复原驱动配置，后续前台调用不受后台预算影响"
    )
    assert [sql for sql, _ in cursor.calls][-1] == "set session innodb_lock_wait_timeout = 50"


def test_transaction_does_not_widen_tighter_driver_socket_timeouts(monkeypatch):
    """预算比部署方配置更宽时取 min：不能把 read_timeout=1 放宽到 5 秒。"""
    store = make_store()
    pool = RecordingPool(RecordingCursor(one=[(50,)]))
    connection = pool.connection
    connection._read_timeout = 1
    connection._write_timeout = 1
    monkeypatch.setattr(store, "_new_pool", lambda dsn: pool)

    token = kv_call_timeout.set(5)
    try:
        with store.transaction():
            assert (connection._read_timeout, connection._write_timeout) == (1, 1)
    finally:
        kv_call_timeout.reset(token)


def test_transaction_rejects_an_exhausted_call_budget(monkeypatch):
    store = make_store()
    pool = RecordingPool(RecordingCursor(one=[(50,)]))
    monkeypatch.setattr(store, "_new_pool", lambda dsn: pool)

    token = kv_call_timeout.set(-1)
    try:
        with pytest.raises(BackendError, match="call deadline exceeded"):
            with store.transaction():
                pass
    finally:
        kv_call_timeout.reset(token)


def test_mget_partial_chunks_large_key_lists(monkeypatch):
    """单条 IN 列表不随调用方批量无限增长：按 _MAX_IN_PARAMS 分批。"""
    store = make_store()
    cursor = RecordingCursor(batches=[[("k0", b"v")], [("k1500", b"v")]])
    bind_cursor(store, cursor)
    keys = [f"k{index}" for index in range(1500)]

    values = store.mget_partial(SCOPE, keys)

    statements = calls(cursor, "select `key`")
    assert len(statements) == 2, "1500 个键按 1000 上限拆成两条语句"
    assert statements[0][1].count("k0") == 1 and len(statements[0][1]) == 5 + 1000
    assert len(statements[1][1]) == 5 + 500
    assert values == {"k0": b"v", "k1500": b"v"}


def test_read_many_chunks_large_key_lists():
    store = make_store()
    cursor = RecordingCursor(batches=[[("a", b"1")], [("b", b"2")]])
    bind_cursor(store, cursor)
    keys = ["a", *[f"pad{index}" for index in range(1200)], "b"]

    assert store.read_many(SCOPE, keys) == {"a": b"1", "b": b"2"}

    statements = calls(cursor, "select `key`")
    assert [len(params) for _, params in statements] == [5 + 1000, 5 + 202]


def test_base_class_holds_the_shared_mysql_capabilities():
    """向量 / 全文子类（!537 / !586）直接依赖基座这三件，不能只落在 KV 子类里。"""
    assert MySQLStoreBase._validate_server.__annotations__["return"] == "str", (
        "MariaDB 向量按返回的版本号判定 VECTOR 支持"
    )
    assert callable(MySQLStoreBase._validate_unique_indexes)
    # 带 % 的表名由基座统一转义：子类只需读 _bound_table_ref，不必各自重算。
    bare = MySQLStoreBase(dsn=DSN, table="kv%part", config_namespace="kv_store", dialect="mariadb")
    assert bare._bound_table_ref == bare._table_ref.replace("%", "%%")
    assert "%" in bare._table_ref and "%%" in bare._bound_table_ref


def test_validate_server_returns_the_lowercased_version():
    store = make_store()
    cursor = RoutedCursor({
        "select version()": ("11.8.8-MariaDB-log", "mariadb", 0, "memory", "agent_memory_kv"),
    })
    assert store._validate_server(cursor) == "11.8.8-mariadb-log"

    mysql = MySQLKVStore(dsn="mysql://u:p@h:3306/memory", dialect="mysql")
    mysql_cursor = RoutedCursor({
        "select version()": ("8.4.13", "MySQL Community Server - GPL", 0, "memory", "kv"),
    })
    assert mysql._validate_server(mysql_cursor) == "8.4.13"


def test_validate_unique_indexes_requires_the_full_primary_key():
    store = make_store()
    incomplete = RoutedCursor({
        "non_unique = 0": [("uk_key", "key", None)],
    })
    with pytest.raises(ValidationError, match="must include the full scope and key"):
        store._validate_unique_indexes(incomplete)

    # 前缀索引不算完整覆盖：SUB_PART 非空时该列被忽略。
    prefixed = RoutedCursor({
        "non_unique = 0": [("uk_scoped", column, 16) for column in store.EXPECTED_PRIMARY_KEY],
    })
    with pytest.raises(ValidationError, match="must include the full scope and key"):
        store._validate_unique_indexes(prefixed)

    complete = RoutedCursor({
        "non_unique = 0": [("uk_scoped", column, None) for column in store.EXPECTED_PRIMARY_KEY],
    })
    store._validate_unique_indexes(complete)  # 覆盖完整主键即放行


def test_compare_and_swap_many_locks_in_primary_key_order_then_writes():
    store = make_store()
    other = replace(SCOPE, session="other")
    # 排序后 "other" 的键先于 "session" 的键：先加锁 b、读 b（已过期），再探 c
    # （缺席，不需要读），再加锁 a、读 a（存活），最后按同序写入。
    cursor = RecordingCursor(one=[(1,), (b"old", 0), None, (1,), (b"old", 1)])
    bind_cursor(store, cursor)
    writes = [
        (other, "b", None, b"revived"),
        (other, "c", None, b"created"),
        (SCOPE, "a", b"old", b"new"),
    ]
    assert store.compare_and_swap_many(writes) is True

    locks = calls(cursor, "select 1 from")
    assert [params[-1] for _, params in locks] == ["b", "c", "a"], "按完整主键排序加锁"
    reads = calls(cursor, "select value,")
    assert "(scope_org, scope_space, scope_user, scope_agent, scope_session, `key`) = " in (
        reads[0][0]
    ), "行标识必须是带括号的行构造器，否则整条语句非法"
    assert [params[-1] for _, params in reads] == ["b", "a"], "缺席键不读值"

    written = [c for c in cursor.calls if c[0].startswith(("insert into", "update"))]
    kinds = ["insert" if sql.startswith("insert") else "update" for sql, _ in written]
    assert kinds == ["update", "insert", "update"], (
        "按加锁同序写入；只有第一轮确认缺席的键走 INSERT"
    )
    assert written[0][1] == (b"revived", "org", "space", "user", "agent", "other", "b"), (
        "已加锁的过期行就地复活"
    )
    (insert, insert_params) = written[1]
    assert insert_params == ("org", "space", "user", "agent", "other", "c", b"created")
    assert "on duplicate key" not in insert and insert.rstrip().endswith("null)"), (
        "缺席键必须是纯 INSERT：ODKU 遇到并发插入不报 1062，"
        "而是改写对方刚写的值，两个写入者都返回 True"
    )
    assert written[2][1] == (b"new", *SCOPE_PARAMS, "a")


def test_compare_and_swap_many_mismatch_aborts_the_whole_batch():
    store = make_store()
    # expected 与现值不等：第一条就中止，第二条连锁都不加。
    mismatch = RecordingCursor(one=[(1,), (b"stale", 1)])
    bind_cursor(store, mismatch)
    writes = [(SCOPE, "a", b"old", b"new"), (SCOPE, "b", b"old", b"new")]
    assert store.compare_and_swap_many(writes) is False
    assert not calls(mismatch, "insert into")
    assert len(calls(mismatch, "select 1 from")) == 1

    # 记录缺席但要求 expected：判不匹配。
    absent = RecordingCursor()
    bind_cursor(store, absent)
    assert store.compare_and_swap_many([(SCOPE, "a", b"old", b"new")]) is False

    # expected=None 要求缺席或已过期：过期行按缺失处理，允许复活。
    expired = RecordingCursor(one=[(1,), (b"old", 0)])
    bind_cursor(store, expired)
    assert store.compare_and_swap_many([(SCOPE, "a", None, b"new")]) is True

    # 存活行 + expected=None：判不匹配。
    live = RecordingCursor(one=[(1,), (b"old", 1)])
    bind_cursor(store, live)
    assert store.compare_and_swap_many([(SCOPE, "a", None, b"new")]) is False

    assert store.compare_and_swap_many([]) is True


def test_compare_and_swap_many_reports_duplicate_insert_as_conflict():
    store = make_store()
    cursor = RecordingCursor(failures={"insert into": Exception(1062, "duplicate")})
    bind_cursor(store, cursor)
    assert store.compare_and_swap_many([(SCOPE, "a", None, b"new")]) is False


def test_scan_prefix_bounds_rows_and_keeps_prefix_literal():
    store = make_store()
    cursor = RecordingCursor(batches=[[("/memory/a", b"1")]])
    bind_cursor(store, cursor)
    assert store.scan_prefix(SCOPE, "/memory/%", limit=1) == [("/memory/a", b"1")]
    statement, params = calls(cursor, "select `key`")[0]
    assert "like" not in statement
    assert "left(`key`, char_length(%s)) = %s" in statement
    assert "order by `key` limit %s" in statement
    assert params == (*SCOPE_PARAMS, "/memory/%", "/memory/%", 1)


def test_mget_for_recall_authorizes_each_owner_before_reading_values():
    store = make_store()
    other = replace(SCOPE, session="other")
    cursor = RecordingCursor(batches=[
        [
            (SCOPE.org, SCOPE.space, SCOPE.user, SCOPE.agent, SCOPE.session),
            (other.org, other.space, other.user, other.agent, other.session),
        ],
        [("k", b"v")],
    ])
    bind_cursor(store, cursor)
    authorized: list[str] = []

    def authorize(owner):
        authorized.append(owner.session)
        if owner.session == "other":
            raise PermissionError("denied")

    with pytest.raises(PermissionError):
        store.mget_for_recall(SCOPE, ["k", "k"], authorize_owner=authorize)
    assert authorized == ["session", "other"]
    # 第一个 owner 授权后读到明文；第二个在授权处中断，从未读值。
    reads = calls(cursor, "select `key`, value from")
    assert len(reads) == 1 and reads[0][1] == (*SCOPE_PARAMS, "k")


def test_mget_for_recall_without_authorization_pushes_scope_down_once():
    store = make_store()
    cursor = RecordingCursor(batches=[[("o", "s", "u", "a", "e", "k", b"v")]])
    bind_cursor(store, cursor)
    parent = replace(SCOPE, session="")
    result = store.mget_for_recall(parent, ["k", "k"])
    assert [(owner.session, key, value) for owner, key, value in result] == [("e", "k", b"v")]
    [(statement, params)] = cursor.calls
    where = statement.split(" where ", 1)[1]
    assert "scope_session" not in where, "空 session 维不进谓词（scope_dims 下推）"
    assert params == (parent.org, parent.space, parent.user, parent.agent, "k")
    assert store.mget_for_recall(SCOPE, []) == []


def test_mget_for_recall_reads_an_owner_once_across_key_chunks():
    """同一个 owner 的键落在不同 IN 批次时，只授权一次、只回读一次。

    基类契约要求每个 ``(Scope, key)`` 只出现一次。下游把重复当成「跨会话歧义」并
    整条丢弃，所以重复不是多返回一份，而是让一条本该召回的记忆消失。
    """
    store = make_store()
    keys = [f"k{index:05d}" for index in range(_MAX_IN_PARAMS + 200)]
    parent = replace(SCOPE, session="")

    class OwnedRowsCursor(RecordingCursor):
        """按语句语义回放：owner 查询每批都给出同一个 owner，回读只返回本次 IN 的键。"""

        def fetchall(self):
            statement = self.calls[-1][0]
            if statement.startswith("select distinct"):
                return [(SCOPE.org, SCOPE.space, SCOPE.user, SCOPE.agent, SCOPE.session)]
            asked = self.calls[-1][1][len(SCOPE_PARAMS):]
            return [(key, b"v") for key in asked]

    cursor = OwnedRowsCursor()
    bind_cursor(store, cursor)
    authorized: list[str] = []

    def coords(owner):
        return owner.org, owner.space, owner.user, owner.agent, owner.session

    result = store.mget_for_recall(
        parent, keys, authorize_owner=lambda owner: authorized.append(owner.session)
    )

    assert len(result) == len(keys), "每个 (Scope, key) 恰好一次，跨批次不重复"
    assert len({(*coords(owner), key) for owner, key, _ in result}) == len(keys)
    assert authorized == [SCOPE.session], "同一个 owner 只授权一次"
    assert len(calls(cursor, "select distinct")) == 2, "键数超过一批，owner 分两批发现"
    assert len(calls(cursor, "select `key`, value from")) == 2, "该 owner 只回读一次"


def test_coordination_binding_pins_the_assembled_dsn():
    store = make_store()
    kind, digest = store.coordination_key()
    assert kind == "mariadb" and digest == store.migration_identity()[1].hex()
    original = store._resolved_dsn()
    with store.bind_coordination((kind, digest)):
        assert store._resolved_dsn() == original
    assert store._bound_dsn.get() is None, "绑定只在 with 块内生效"
