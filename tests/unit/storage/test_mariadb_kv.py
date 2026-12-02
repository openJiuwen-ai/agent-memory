"""MariaDB KV adapter: SQL shapes, TTL/CAS semantics, revival and pool contracts."""

from __future__ import annotations

# pylint: disable=protected-access  # White-box assertions cover pool and revival paths.
import time as time_module

import pytest

from jiuwen_memory.common.errors import (
    BackendError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.config import AssemblyContext
from jiuwen_memory.storage._mariadb import (
    ID_MAX_CHARS,
    SCOPE_DIM_MAX_CHARS,
    _ConnectionPool,
    parse_mariadb_dsn,
)
from jiuwen_memory.storage.bootstrap import register_backends
from jiuwen_memory.storage.capability import StoreCapability
from jiuwen_memory.storage.kv import KvProducer
from jiuwen_memory.storage.kv_impl.mariadb_kv import MariaDBKVStore
from jiuwen_memory.storage.migration import MigrationRecord
from jiuwen_memory.storage.types import KVMemoryListResult
from tests.unit.storage.mariadb_fixtures import (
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
    return MariaDBKVStore(**kwargs)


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
    assert isinstance(store, MariaDBKVStore)
    assert store.connection_budget() == 8
    assert store.resource_descriptor() == "example.invalid:3306/memory/agent_memory_kv"
    assert "secret" not in store.resource_descriptor()
    assert store._auto_create_schema is False
    assert StoreCapability.CONDITIONAL_KV in store.capabilities()
    assert StoreCapability.RESOURCE_DESCRIPTOR in store.capabilities()
    assert store.store_type().value == "kv"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"pool_min_size": 10, "pool_max_size": 2},
        {"connect_timeout": float("inf")},
        {"connect_timeout": 0},
        {"pool_timeout": -1},
        {"pool_timeout": True},
        {"pool_ping_idle_seconds": -1},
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


def test_dsn_userinfo_is_percent_decoded():
    kwargs = parse_mariadb_dsn("mariadb://u:p%40ss@h:3306/db")
    assert kwargs["password"] == "p@ss"
    assert kwargs["user"] == "u"


def test_dsn_parses_and_pins_defaults():
    kwargs = parse_mariadb_dsn("mysql://u:p@h/db?charset=utf8mb4")
    assert kwargs["host"] == "h"
    assert kwargs["port"] == 3306
    assert kwargs["database"] == "db"
    assert kwargs["charset"] == "utf8mb4"


def test_late_bound_dsn_database_change_is_rejected(monkeypatch):
    """晚绑定 dsn 换库：语句目标 ``_table_ref`` 仍钉在构造期库名，会静默写错地方。
    必须在换池时显式拒绝（要求重新装配），不得静默跨库。"""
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
    backtick_name = index_sql.split("if not exists ", 1)[1].split(" on", 1)[0]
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
    cursor = RecordingCursor(rowcounts=[0])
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


# -- 修订版方案的行为变更（单事务复活 / 错误码幂等 DDL） ------------------------------- #


def test_insert_conflict_opens_single_transaction(monkeypatch):
    """1062 是语句级回滚：预检 INSERT 与复活 UPDATE 必须同事务、一次 commit。"""
    store = make_store()
    cursor = RecordingCursor(rowcounts=[1], failures={"insert into": Exception(1062, "dup")})
    opens: list[int] = []

    from contextlib import contextmanager as _cm

    @_cm
    def counting_transaction():
        opens.append(1)
        yield cursor

    monkeypatch.setattr(store, "transaction", counting_transaction)
    store.insert(SCOPE, "k", b"v", ttl=30.0)
    assert len(opens) == 1


def existing_cursor(store, *, existed=True, key_rows=None, engine="InnoDB"):
    if key_rows is None:
        key_rows = [
            (name, None, "utf8mb4_nopad_bin", "varchar", 165 if name == "key" else 120)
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


def test_insert_conflict_then_revives_expired_row():
    store = make_store()
    cursor = RecordingCursor(rowcounts=[1], failures={"insert into": Exception(1062, "dup")})
    bind_cursor(store, cursor)
    store.insert(SCOPE, "k", b"v", ttl=30.0)
    revival_sql, revival_params = calls(cursor, "update")[0]
    assert "expires_at is not null and expires_at <= unix_timestamp(now(6)) + 0.0" in revival_sql
    assert revival_params[:3] == (b"v", 30.0, 30.0)


def test_insert_conflict_on_live_row_raises_conflict():
    store = make_store()
    cursor = RecordingCursor(rowcounts=[0], failures={"insert into": Exception(1062, "dup")})
    bind_cursor(store, cursor)
    with pytest.raises(ConflictError):
        store.insert(SCOPE, "k", b"v")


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

    conflict = RecordingCursor(rowcounts=[0], failures={"insert into": Exception(1062, "dup")})
    bind_cursor(store, conflict)
    assert store.compare_and_swap(SCOPE, "k", None, b"v") is False

    update = RecordingCursor(rowcounts=[1])
    bind_cursor(store, update)
    assert store.compare_and_swap(SCOPE, "k", b"old", b"new") is True
    statement, params = calls(update, "update")[0]
    assert "expires_at = null" in statement
    assert params == (b"new", *SCOPE_PARAMS, "k", b"old")

    delete = RecordingCursor(rowcounts=[0])
    bind_cursor(store, delete)
    assert store.compare_and_swap(SCOPE, "k", b"old", None) is False


def test_compare_exchange_preserves_expiry():
    store = make_store()
    cursor = RecordingCursor(rowcounts=[1])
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
    from jiuwen_memory.common.errors import HealthCheckError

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
    """ping 在持池锁时执行会让全池借还排队（PyMySQL 读无超时，一条被防火墙
    吞掉的连接能无限挂起）。探活必须发生在锁外。"""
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
            pass

        def closeall(self):
            closed.append(1)

    monkeypatch.setattr("jiuwen_memory.storage._mariadb._ConnectionPool", FakePool)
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


def test_connect_kwargs_pin_utc_timezone_and_found_rows():
    """连接级两个承重设置：UTC 时区（TTL 语义不随部署漂移）与 FOUND_ROWS
    （rowcount=匹配行数，ConditionalKV 三个条件写的正确性依赖它）。"""
    store = make_store()
    kwargs = store._connect_kwargs(DSN)
    assert kwargs["init_command"] == "SET time_zone = '+00:00'"
    assert kwargs["autocommit"] is False
    assert kwargs["binary_prefix"] is True
    assert kwargs["charset"] == "utf8mb4"

    captured: dict[str, object] = {}

    class FakePymysql:
        @staticmethod
        def connect(**kw):
            captured.update(kw)
            return RecordingConnection()

    # 不依赖驱动已安装：FOUND_ROWS 位常量由本测试固定（driver 侧只是 bit 1<<1）。
    found_rows_flag = 1 << 1
    store._connect(FakePymysql, None, {**kwargs, "client_flag": found_rows_flag})
    assert captured["client_flag"] & found_rows_flag


def test_tls_requires_negotiated_cipher_and_discards_plaintext(monkeypatch):
    store = make_store(ssl_verify=True, ssl_ca_cert="unused-ca.pem")
    conn = RecordingConnection(RecordingCursor(one=[("Ssl_cipher", "")]))

    class Driver:
        @staticmethod
        def connect(**kwargs):
            return conn

    with pytest.raises(BackendError, match="verified TLS"):
        store._connect(Driver, None, store._connect_kwargs(DSN))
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
    """预存表列齐但无主键：唯一性静默失效（同 key 可插两行、create_if_absent 假成功）。
    S06 铁律 2 要求 (scope, id) 唯一由后端强制，故必须拒绝。"""
    store = make_store()
    cursor = RecordingCursor(
        one=[("agent_memory_kv",)],
        batches=[
            [(name,) for name in
             ("key", "value", "expires_at", "scope_org", "scope_space",
              "scope_user", "scope_agent", "scope_session")],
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
