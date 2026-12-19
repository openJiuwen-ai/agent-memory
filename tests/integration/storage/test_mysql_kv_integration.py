# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run the same KV contracts against MySQL and MariaDB.

Set MARIADB_TEST_DSN and MARIADB_TEST_ADMIN_DSN to isolated test databases.
KV_TEST_DIALECT selects the configured producer target (mariadb by default).
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import uuid4

import pytest

from jiuwen_memory.common.errors import (
    ConflictError,
    HealthCheckError,
    NotFoundError,
    ValidationError,
)
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource
from jiuwen_memory.config.context import AssemblyContext
from jiuwen_memory.config.routing import ActiveRouter, RoutingKVStore
from jiuwen_memory.storage._mysql import parse_kv_dsn, quote_identifier
from jiuwen_memory.storage._privacy_kv import PrivacyKVStore
from jiuwen_memory.storage.kv import KvProducer
from jiuwen_memory.storage.kv_impl.mysql_kv import MySQLKVStore
from tests.integration.storage.mysql_it_common import (
    ADMIN_DSN,
    DIALECT,
    DSN,
    KV_IT_TABLE,
    SCOPE,
    requires_db,
    sql_rows,
)

pytestmark = [pytest.mark.integration, requires_db]


def build_store(*, dsn, table, dialect=DIALECT, auto_create_schema=True):
    params = {"dsn": dsn, "table": table, "auto_create_schema": auto_create_schema}
    return KvProducer.build(dialect, params, AssemblyContext())


@pytest.fixture(scope="module")
def kv_store() -> MySQLKVStore:
    store = build_store(dsn=DSN, table=KV_IT_TABLE)
    try:
        yield store
    finally:
        try:
            with store.transaction() as cursor:
                cursor.execute(f"DROP TABLE IF EXISTS `{KV_IT_TABLE}`")
        finally:
            store.close()


@contextmanager
def temporary_store(kv_store, table):
    store = build_store(dsn=DSN, table=table)
    try:
        store.health()
        yield store
    finally:
        store.close()
        with kv_store.transaction() as cursor:
            cursor.execute(f"DROP TABLE IF EXISTS {quote_identifier(table)}")


def test_insert_get_update_delete(kv_store):
    kv_store.insert(SCOPE, "k1", b"v1", ttl=0.0)
    assert kv_store.get(SCOPE, "k1") == b"v1"
    kv_store.update(SCOPE, "k1", b"v2", ttl=120.0)
    assert kv_store.get(SCOPE, "k1") == b"v2"
    assert kv_store.exists(SCOPE, "k1") is True
    kv_store.delete(SCOPE, "k1")
    with pytest.raises(NotFoundError):
        kv_store.get(SCOPE, "k1")


def test_exact_keys_scopes_and_binary_payload(kv_store):
    adjacent_scope = replace(SCOPE, org=SCOPE.org + " ")
    value = bytes(range(256))
    try:
        kv_store.insert(SCOPE, "case", value)
        kv_store.insert(SCOPE, "case ", b"key")
        kv_store.insert(adjacent_scope, "case", b"scope")
        assert kv_store.mget(SCOPE, ["case ", "case"]) == [b"key", value]
        assert kv_store.read_many(adjacent_scope, ["case"]) == {"case": b"scope"}
    finally:
        kv_store.delete(adjacent_scope, "case")


def test_bounded_migration_resumes_after_key(kv_store):
    for key in ["/memory/a", "/memory/b", "/memory/c"]:
        kv_store.insert(SCOPE, key, key.encode())
    rows = list(kv_store.migration_records(SCOPE, after="/memory/a", max_value_bytes=4))
    assert [(r.key, r.value, r.cursor) for r in rows] == [
        ("/memory/b", None, "/memory/b"), ("/memory/c", None, "/memory/c")
    ]


def test_conflict_and_create_if_absent(kv_store):
    kv_store.insert(SCOPE, "k2", b"v")
    with pytest.raises(ConflictError):
        kv_store.insert(SCOPE, "k2", b"other")
    kv_store.create_if_absent(SCOPE, "k3", b"v")
    with pytest.raises(ConflictError):
        kv_store.create_if_absent(SCOPE, "k3", b"other")


def test_revival_of_expired_row(kv_store):
    kv_store.insert(SCOPE, "k4", b"old", ttl=0.0)
    # 手动把行改成已过期，模拟 TTL 到期的残留行。
    sql_rows(kv_store, f"UPDATE {KV_IT_TABLE} SET expires_at = 1 WHERE `key` = %s", ("k4",))
    kv_store.insert(SCOPE, "k4", b"new", ttl=0.0)  # 单事务复活，不抛 Conflict
    assert kv_store.get(SCOPE, "k4") == b"new"


def test_ttl_expiry_is_missing(kv_store):
    kv_store.insert(SCOPE, "k5", b"v", ttl=600)
    assert kv_store.remaining_ttl(SCOPE, "k5") > 0
    # 用 SQL 直接把行改成已过期：真等 0.6 秒时「插入后尚未到期」在负载下会变成竞态，
    # 断言只能靠运气通过。到期语义由数据库时钟判定，与这条行是否被真实计时到期无关。
    sql_rows(kv_store, f"UPDATE {KV_IT_TABLE} SET expires_at = 1 WHERE `key` = %s", ("k5",))
    with pytest.raises(NotFoundError):
        kv_store.get(SCOPE, "k5")
    assert kv_store.remaining_ttl(SCOPE, "k5") is None
    assert ("k5", b"v") not in kv_store.scan(SCOPE)


def test_cas_and_compare_exchange(kv_store):
    kv_store.insert(SCOPE, "k6", b"v1")
    assert kv_store.compare_and_swap(SCOPE, "k6", b"v1", b"v2") is True
    assert kv_store.compare_and_swap(SCOPE, "k6", b"v1", b"v3") is False
    assert kv_store.compare_exchange(SCOPE, "k6", b"v2", b"v3") is True
    assert kv_store.compare_exchange(SCOPE, "k6", b"v3", None) is True
    with pytest.raises(NotFoundError):
        kv_store.get(SCOPE, "k6")


def test_same_value_conditional_replace_preserves_absolute_expiry(kv_store):
    key = "same_value_with_ttl"
    kv_store.insert(SCOPE, key, b"value", ttl=60.0)
    query = f"SELECT expires_at FROM {KV_IT_TABLE} WHERE `key` = %s"
    [(expiry_before,)] = sql_rows(kv_store, query, (key,))

    kv_store.replace_if_value(SCOPE, key, b"value", b"value")

    assert expiry_before is not None
    assert sql_rows(kv_store, query, (key,)) == ((expiry_before,),)


def test_concurrent_create_if_absent_single_winner(kv_store):
    results: list[str] = []
    errors: list[Exception] = []
    barrier = threading.Barrier(8)

    def worker(n: int) -> None:
        barrier.wait()
        try:
            kv_store.create_if_absent(SCOPE, f"race-{n % 2}", b"v")
            results.append("ok")
        except ConflictError:
            results.append("conflict")
        except Exception as exc:  # pragma: no cover - 观测窗口
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert results.count("ok") == 2  # 两个键各一个赢家
    assert results.count("conflict") == 6


def test_pooled_connections_run_at_read_committed(kv_store):
    """会话在建连时钉 READ COMMITTED，不从服务器默认值（两种服务器都是 RR）继承。"""
    statement = (
        "SELECT @@transaction_isolation" if DIALECT == "mysql" else "SELECT @@tx_isolation"
    )
    with kv_store.transaction() as cursor:
        cursor.execute(statement)
        assert str(cursor.fetchone()[0]).upper() == "READ-COMMITTED"


def test_concurrent_absent_batch_writes_yield_one_winner_and_one_false(kv_store, monkeypatch):
    """两个事务同时对同一个缺席键做 expected=None 的批量 CAS：一个 True、一个 False。

    REPEATABLE READ 下第一轮对不存在的行 FOR UPDATE 取间隙锁，间隙锁彼此兼容，随后
    各自 INSERT 互相等对方的间隙锁——一方拿到 1213 死锁。钉 READ COMMITTED 后不加
    间隙锁，后到者在唯一键上等到先到者提交，拿 1062 按冲突处理。第二轮若沿用
    ON DUPLICATE KEY UPDATE，重复键不报错而是改写，两个都返回 True（丢失更新）。
    """
    table = f"kv_cas_race_{uuid4().hex}"
    with temporary_store(kv_store, table) as first:
        second = build_store(dsn=DSN, table=table)
        # 两方都探完缺席键才去写：把时序相关的竞态固定成确定结果。
        probed = threading.Barrier(2, timeout=10)
        original = getattr(MySQLKVStore, "_lock_key")

        def locking(self, cursor, clause, dimensions, key):
            found = original(self, cursor, clause, dimensions, key)
            probed.wait()
            return found

        monkeypatch.setattr(MySQLKVStore, "_lock_key", locking)
        key = f"absent-{uuid4().hex}"
        outcomes: dict[str, object] = {}

        def swap(name: str, store: MySQLKVStore) -> None:
            try:
                outcomes[name] = store.compare_and_swap_many([(SCOPE, key, None, name.encode())])
            except Exception as exc:  # 观测窗口：调用方实际看到什么就记什么
                outcomes[name] = exc

        try:
            second.health()
            threads = [
                threading.Thread(target=swap, args=("a", first)),
                threading.Thread(target=swap, args=("b", second)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)

            assert sorted(repr(value) for value in outcomes.values()) == ["False", "True"], (
                "并发写同一个缺席键必须分出胜负：不能是后端故障，也不能两个都成功"
            )
            winner = next(name for name, value in outcomes.items() if value is True)
            assert first.get(SCOPE, key) == winner.encode(), "落盘的必须是赢家的值"
        finally:
            second.close()


@pytest.mark.parametrize("state", ["absent", "live", "expired"])
def test_contended_insert_reports_only_winner_or_conflict(kv_store, state):
    workers = 8

    def insert(start, key):
        start.wait(timeout=10)
        try:
            kv_store.insert(SCOPE, key, b"new")
        except ConflictError:
            return False
        return True

    with ThreadPoolExecutor(workers) as pool:
        for turn in range(5):
            key = f"contended-{state}-{turn}"
            if state != "absent":
                kv_store.insert(SCOPE, key, b"old")
            if state == "expired":
                sql_rows(
                    kv_store, f"UPDATE {KV_IT_TABLE} SET expires_at=1 WHERE `key`=%s", (key,)
                )
            start = threading.Barrier(workers)

            attempts = [pool.submit(insert, start, key) for _ in range(workers)]
            winners = sum(attempt.result() for attempt in attempts)
            assert winners == (0 if state == "live" else 1)
            assert kv_store.get(SCOPE, key) == (b"old" if state == "live" else b"new")


@pytest.mark.parametrize("method", ["update", "compare_and_swap", "compare_exchange"])
def test_ttl_is_checked_after_waiting_for_a_locked_key(kv_store, method):
    key = f"expiring-{uuid4().hex}"
    kv_store.insert(SCOPE, key, b"old")

    def mutate():
        if method == "update":
            with pytest.raises(NotFoundError):
                kv_store.update(SCOPE, key, b"new")
        else:
            assert not getattr(kv_store, method)(SCOPE, key, b"transition", b"new")

    with ThreadPoolExecutor(1) as pool:
        with kv_store.transaction() as holder:
            holder.execute(
                f"UPDATE {KV_IT_TABLE} SET value=%s WHERE `key`=%s", (b"transition", key)
            )
            waiting = pool.submit(mutate)
            # Same-user PROCESSLIST is visible to the ordinary test account.
            deadline = time.monotonic() + 10
            while True:
                holder.execute(
                    "SELECT ID FROM information_schema.PROCESSLIST "
                    "WHERE ID <> CONNECTION_ID() AND LOCATE(%s, INFO) > 0", (key,),
                )
                if holder.fetchone():
                    break
                assert time.monotonic() < deadline, "writer did not reach its locking statement"
                time.sleep(0.01)
            # The new value first becomes visible on commit, already expired.
            holder.execute(
                f"UPDATE {KV_IT_TABLE} SET expires_at=UNIX_TIMESTAMP(NOW(6)) WHERE `key`=%s",
                (key,),
            )
        waiting.result(timeout=10)
    assert not kv_store.exists(SCOPE, key)


def test_column_width_rejection(kv_store):
    long_scope = Scope(org="o" * 121, space="s", user="u", agent="a", session="e")
    with pytest.raises(ValidationError):
        kv_store.insert(long_scope, "k", b"v")


def test_ddl_idempotent_rebuild():
    # 同表第二次建 Store（ensure 再跑一遍）必须无错。
    store = build_store(dsn=DSN, table=KV_IT_TABLE)
    store.health()
    store.close()


def test_auto_create_database_on_missing():
    # 自动建库要求账号具备 CREATE 特权；业务账号通常只有单库权限（缺权时报
    # 1044 属预期行为）。用管理员 DSN 验证建库通路本身。
    import pymysql

    if not ADMIN_DSN:
        pytest.skip("MARIADB_TEST_ADMIN_DSN is required to create a database")
    admin_kwargs = parse_kv_dsn(ADMIN_DSN)
    database = f"am%auto_{uuid4().hex}"
    new_dsn = urlsplit(ADMIN_DSN)._replace(path=f"/{quote(database, safe='')}").geturl()
    store = build_store(dsn=new_dsn, table="probe_kv")
    with pymysql.connect(**{**admin_kwargs, "database": None}) as conn:
        try:
            store.insert(SCOPE, "probe", b"1")
            assert store.get(SCOPE, "probe") == b"1"
        finally:
            store.close()
            with conn.cursor() as cursor:
                cursor.execute(f"DROP DATABASE IF EXISTS `{database}`")


def test_preexisting_table_without_primary_key_is_rejected():
    """列齐但无主键的运维建表：唯一性会静默失效，必须在装配期拒绝。"""
    import pymysql

    kwargs = parse_kv_dsn(DSN)
    table = f"am_nopk_{uuid4().hex}"
    with pymysql.connect(**kwargs) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"CREATE TABLE `{table}` ("
                "`key` VARCHAR(165) NOT NULL, value MEDIUMBLOB NOT NULL, "
                "expires_at DOUBLE NULL, "
                "scope_org VARCHAR(120) NOT NULL DEFAULT '', "
                "scope_space VARCHAR(120) NOT NULL DEFAULT '', "
                "scope_user VARCHAR(120) NOT NULL DEFAULT '', "
                "scope_agent VARCHAR(120) NOT NULL DEFAULT '', "
                "scope_session VARCHAR(120) NOT NULL DEFAULT ''"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin"
            )
        try:
            with pytest.raises(ValidationError, match="主键"):
                build_store(dsn=DSN, table=table).health()
        finally:
            with conn.cursor() as cursor:
                cursor.execute(f"DROP TABLE `{table}`")


def test_percent_in_custom_table_round_trips(kv_store):
    table = f"kv%prod_{uuid4().hex}"
    with temporary_store(kv_store, table) as store:
        store.insert(SCOPE, "custom", b"value")
        assert store.get(SCOPE, "custom") == b"value"
        assert store.scopes() == [SCOPE]


def check_folded_aliases(lower):
    database = parse_kv_dsn(DSN)["database"]
    aliases = [(DSN, lower.upper(), lower)]
    if database.upper() != database:
        path = f"/{quote(database.upper(), safe='')}"
        aliases.append((urlsplit(DSN)._replace(path=path).geturl(), lower, database))
    for dsn, table, expected_name in aliases:
        with closing(build_store(dsn=dsn, table=table)) as alias:
            for operation in (alias.migration_identity, alias.health):
                with pytest.raises(ValidationError) as error:
                    operation()
                assert expected_name in str(error.value)
            with pytest.raises(ValidationError):
                alias.insert(SCOPE, "alias-write", b"wrong")


def test_table_names_respect_server_case_mode(kv_store):
    lower = f"kv_case_{uuid4().hex}"
    with temporary_store(kv_store, lower) as canonical:
        canonical.insert(SCOPE, "k", b"lower")
        if sql_rows(kv_store, "SELECT @@lower_case_table_names")[0][0] == 0:
            with temporary_store(kv_store, lower.upper()) as distinct:
                distinct.insert(SCOPE, "k", b"upper")
                assert distinct.get(SCOPE, "k") == b"upper"
        else:
            check_folded_aliases(lower)
            assert not canonical.exists(SCOPE, "alias-write")
        assert canonical.get(SCOPE, "k") == b"lower"


def test_rejects_unique_key_that_constrains_other_tenants(kv_store):
    table = f"kv_unique_{uuid4().hex}"
    with temporary_store(kv_store, table) as store:
        sql_rows(kv_store, f"ALTER TABLE {table} ADD UNIQUE KEY only_key (`key`)")
        store.close()
        with pytest.raises(ValidationError, match="unique index"):
            store.health()


def test_conditional_create_explicitly_persists_permanent_row(kv_store):
    table = f"kv_default_{uuid4().hex}"
    with temporary_store(kv_store, table) as store:
        sql_rows(kv_store, f"ALTER TABLE {table} ALTER expires_at SET DEFAULT 0")
        store.close()
        store.create_if_absent(SCOPE, "placement", b"value")
        assert store.remaining_ttl(SCOPE, "placement") == 0.0
        assert store.scan_entries(SCOPE) == [("placement", b"value")]


def test_conditional_kv_matches_retained_expired_rows(kv_store):
    key = "retained_expired_placement"
    kv_store.insert(SCOPE, key, b"value")
    sql_rows(kv_store, f"UPDATE {KV_IT_TABLE} SET expires_at = 1 WHERE `key` = %s", (key,))

    assert not kv_store.exists(SCOPE, key)
    with pytest.raises(ConflictError):
        kv_store.create_if_absent(SCOPE, key, b"replacement")
    assert kv_store.read_many(SCOPE, [key]) == {key: b"value"}
    kv_store.replace_if_value(SCOPE, key, b"value", b"replacement")
    assert not kv_store.exists(SCOPE, key)
    assert kv_store.read_many(SCOPE, [key]) == {key: b"replacement"}
    assert kv_store.delete_if_value(SCOPE, key, b"replacement")
    assert kv_store.read_many(SCOPE, [key]) == {}


@pytest.mark.parametrize("field", ["database", "host", "port"])
def test_dsn_location_rotation_is_rejected(monkeypatch, field):
    """晚绑定换库/换主机/换端口都会让语句目标与物理身份不符，必须拒绝。"""
    changes = {
        "database": {"path": "/agent_memory_other"},
        "host": {"netloc": "other-host:3306"},
        "port": {"netloc": urlsplit(DSN).netloc.rsplit(":", 1)[0] + ":3307"},
    }[field]
    rotated = urlsplit(DSN)._replace(**changes).geturl()
    store = build_store(dsn=DSN, table=KV_IT_TABLE)
    try:
        monkeypatch.setattr(
            "jiuwen_memory.config.binding.resolve_connection_url",
            lambda *a, **k: rotated,
        )
        with pytest.raises(ValidationError, match="物理位置"):
            store.get(SCOPE, "any")
    finally:
        store.close()


def test_health_and_resource_descriptor(kv_store):
    kv_store.health()
    assert "it_pw" not in kv_store.resource_descriptor()


def test_close_releases_connection_and_next_operation_reopens_store(kv_store):
    with temporary_store(kv_store, f"kv_close_{uuid4().hex}") as store:
        store.insert(SCOPE, "persistent", b"value")
        [(original_id,)] = sql_rows(store, "SELECT CONNECTION_ID()")
        query = "SELECT ID FROM information_schema.PROCESSLIST WHERE ID = %s"
        assert sql_rows(kv_store, query, (original_id,)) == ((original_id,),)

        store.close()

        # The server can process the driver's disconnect after close() returns.
        deadline = time.monotonic() + 5
        while sql_rows(kv_store, query, (original_id,)):
            assert time.monotonic() < deadline, "close() left the original server session open"
            time.sleep(0.01)

        assert store.get(SCOPE, "persistent") == b"value"
        assert sql_rows(store, "SELECT CONNECTION_ID()") != ((original_id,),)


@pytest.fixture
def admin_database():
    """Isolate DDL from the operator's existing tables, including the default table."""
    import pymysql

    if not ADMIN_DSN:
        pytest.skip("MARIADB_TEST_ADMIN_DSN is required to create a database")
    database = f"kv_ddl_{uuid4().hex}"
    dsn = urlsplit(ADMIN_DSN)._replace(path=f"/{database}").geturl()
    with pymysql.connect(**{**parse_kv_dsn(ADMIN_DSN), "database": None}) as conn:
        with conn.cursor() as cursor:
            try:
                yield cursor, database, dsn
            finally:
                cursor.execute(f"DROP DATABASE IF EXISTS `{database}`")


@pytest.mark.parametrize(
    ("ddl", "error_code"),
    [
        ("RENAME TABLE {table} TO {table}_renamed", 1146),
        ("ALTER TABLE {table} DROP COLUMN value", 1054),
    ],
)
def test_health_rechecks_table_and_columns_after_pool_created(admin_database, ddl, error_code):
    cursor, database, dsn = admin_database
    table = f"{database}.kv_health"
    with closing(build_store(dsn=dsn, table="kv_health")) as store:
        store.health()
        cursor.execute(ddl.format(table=table))

        with pytest.raises(HealthCheckError) as exc:
            store.health()
        assert exc.value.__cause__.args[0] == error_code


def test_health_rechecks_select_permission_after_pool_created(admin_database):
    cursor, database, dsn = admin_database
    table = f"{database}.kv_health"
    with closing(build_store(dsn=dsn, table="kv_health")) as provisioner:
        provisioner.health()

    user = f"kv_{uuid4().hex[:20]}"
    account = (user, "%")
    password = uuid4().hex
    target = urlsplit(dsn)
    application_dsn = target._replace(
        netloc=f"{user}:{password}@{target.netloc.rsplit('@', 1)[-1]}"
    ).geturl()
    cursor.execute("CREATE USER %s@%s IDENTIFIED BY %s", (*account, password))
    try:
        cursor.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO %s@%s", account)
        with closing(
            build_store(dsn=application_dsn, table="kv_health", auto_create_schema=False)
        ) as store:
            store.health()
            store.insert(SCOPE, "persistent", b"value")
            cursor.execute(f"REVOKE SELECT ON {table} FROM %s@%s", account)

            with pytest.raises(HealthCheckError) as exc:
                store.health()
            assert exc.value.__cause__.args[0] in (1142, 1143)

            cursor.execute(f"GRANT SELECT ON {table} TO %s@%s", account)
            cursor.execute(f"REVOKE INSERT, UPDATE, DELETE ON {table} FROM %s@%s", account)
            store.health()
            assert store.get(SCOPE, "persistent") == b"value"
    finally:
        cursor.execute("DROP USER %s@%s", account)


def test_wrong_dialect_rejects_server_before_creating_database(admin_database):
    cursor, database, dsn = admin_database
    other = "mysql" if DIALECT == "mariadb" else "mariadb"
    wrong_dsn = urlsplit(dsn)._replace(scheme=other).geturl()
    store = build_store(dsn=wrong_dsn, table="agent_memory_kv", dialect=other)
    try:
        with pytest.raises(ValidationError):
            store.health()
        cursor.execute(
            "SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s",
            (database,),
        )
        assert cursor.fetchone() == (0,)
    finally:
        store.close()


def test_schema_script_can_be_reapplied_to_live_kv(admin_database):
    import pymysql
    from pymysql.constants import CLIENT

    cursor, database, dsn = admin_database
    cursor.execute(f"CREATE DATABASE `{database}`")
    filename = "mysql_kv_schema.sql" if DIALECT == "mysql" else "mariadb_kv_schema.sql"
    script = (Path(__file__).resolve().parents[3] / "scripts" / filename).read_text("utf-8")
    table = "agent_memory_kv"
    with pymysql.connect(**parse_kv_dsn(dsn), client_flag=CLIENT.MULTI_STATEMENTS) as conn:
        with conn.cursor() as ddl:
            store = build_store(dsn=dsn, table=table, auto_create_schema=False)
            try:
                for attempt in range(2):
                    ddl.execute(script)
                    while ddl.nextset():
                        pass
                    if attempt == 0:
                        store.insert(SCOPE, "persist", b"value")
                assert store.get(SCOPE, "persist") == b"value"
                ddl.execute(
                    "SELECT DISTINCT INDEX_NAME FROM information_schema.STATISTICS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s "
                    "AND SEQ_IN_INDEX = 1 AND COLUMN_NAME = 'expires_at' AND NON_UNIQUE = 1",
                    (table,),
                )
                assert len(ddl.fetchall()) == 1
            finally:
                store.close()


def test_exact_batch_reads_through_wrappers(kv_store, privacy):
    parent = replace(SCOPE, session="")
    kv_store.insert(SCOPE, "blank", b"")
    kv_store.insert(SCOPE, "live", b"ok")
    kv_store.insert(SCOPE, "expired", b"old")
    sql_rows(kv_store, f"UPDATE {KV_IT_TABLE} SET expires_at = 1 WHERE `key` = 'expired'")
    router = ActiveRouter(
        namespace="kv_store", instances={"default": kv_store},
        config_source=DictConfigSource(), default_name="default",
    )
    keys = ["live", "blank", "live"]
    for store in (kv_store, RoutingKVStore(router), PrivacyKVStore(kv_store, privacy)):
        assert store.mget(SCOPE, keys) == [b"ok", b"", b"ok"]
    with pytest.raises(NotFoundError):
        kv_store.mget(parent, keys)
    for key in ("expired", "missing"):
        with pytest.raises(NotFoundError):
            kv_store.mget(SCOPE, ["live", key])
    assert kv_store.mget_partial(SCOPE, [*keys, "expired", "missing"]) == {
        "live": b"ok", "blank": b"",
    }
    assert kv_store.mget_partial(SCOPE, ["expired", "missing"]) == {}
    assert kv_store.mget_partial(parent, keys) == {}
    assert kv_store.mget_partial(SCOPE, []) == {}
    assert kv_store.read_many(SCOPE, ["expired"]) == {"expired": b"old"}


def test_call_budget_bounds_lock_wait_on_a_real_server(kv_store):
    """``kv_call_timeout`` 必须在真库上真的收紧等锁，而不只是改了会话变量。

    持锁事务里改同一行，后台预算 0.2 秒；等锁被预算截断而不是等到默认的
    50 秒 ``innodb_lock_wait_timeout``。松开后普通调用恢复部署方配置。
    预算用线程 ``initializer`` 注入，与 ``ingest_job`` 给后台线程设预算的方式一致
    （``ContextVar`` 不跨线程继承）。
    """
    from jiuwen_memory.storage.kv import kv_call_timeout

    key = f"budget-{uuid4().hex}"
    kv_store.insert(SCOPE, key, b"old")
    with ThreadPoolExecutor(
        1, initializer=kv_call_timeout.set, initargs=(0.2,)
    ) as pool:
        with kv_store.transaction() as holder:
            holder.execute(
                f"UPDATE {KV_IT_TABLE} SET value=%s WHERE `key`=%s", (b"locked", key)
            )
            started = time.monotonic()
            future = pool.submit(kv_store.update, SCOPE, key, b"new")
            with pytest.raises(Exception):
                future.result(timeout=10)
            assert time.monotonic() - started < 5, "预算截断了等锁，没有等满默认 50 秒"

    kv_store.update(SCOPE, key, b"after")
    assert kv_store.get(SCOPE, key) == b"after", "预算不泄漏给后续普通调用"
