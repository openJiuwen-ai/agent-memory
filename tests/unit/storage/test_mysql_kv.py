"""MySQL/MariaDB KV adapter: SQL shapes, TTL/CAS semantics, revival and pool contracts."""

from __future__ import annotations

# pylint: disable=protected-access  # White-box assertions cover pool and revival paths.
import sys
import time as time_module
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
from jiuwen_memory.storage._mysql import (
    ID_MAX_CHARS,
    SCOPE_DIM_MAX_CHARS,
    MySQLStoreBase,
    _ConnectionPool,
    parse_kv_dsn,
)
from jiuwen_memory.storage.bootstrap import register_backends
from jiuwen_memory.storage.capability import StoreCapability
from jiuwen_memory.storage.kv import KvProducer
from jiuwen_memory.storage.kv_impl.mysql_kv import MySQLKVStore
from jiuwen_memory.storage.migration import MigrationRecord, opaque_location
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
    with pytest.raises(ValidationError, match="database"):
        store._acquire_lease()
    assert store._lease is None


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
    assert "%s, %s, %s" in calls(cursor, "select `key`")[0][0]

    cursor2 = RecordingCursor(batches=[[("a", b"1")]])
    bind_cursor(store, cursor2)
    with pytest.raises(NotFoundError):
        store.mget(SCOPE, ["a", "missing"])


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

        def getconn(self):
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
    assert statements[1].endswith("character set utf8mb4 collate utf8mb4_0900_bin")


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
    assert len(conn.recording_cursor.calls) == 1
    assert calls(conn.recording_cursor, "select version")
