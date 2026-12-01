# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MariaDB 真库集成验证（F10 KV）：方言事实与 KV 契约。

默认跳过；设 ``MARIADB_TEST_DSN``（如
``mariadb://agent_memory:it_pw@127.0.0.1:13306/agent_memory``）指向真实 MariaDB
实例后启用。验证单测 recording double 覆盖不了的方言事实：

- 1062 事务内行为（单事务复活的地基）；
- TTL 语义、CAS / create_if_absent 并发竞态、列宽守卫、DDL 幂等重建。

本地验证：
``MARIADB_TEST_DSN=... pytest tests/integration/storage/test_mariadb_kv_integration.py``
"""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from uuid import uuid4

import pytest

from jiuwen_memory.common.errors import ConflictError, NotFoundError, ValidationError
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.storage.kv_impl.mariadb_kv import MariaDBKVStore
from tests.integration.storage.mariadb_it_common import (
    DSN,
    KV_IT_TABLE,
    SCOPE,
    requires_db,
    sql_rows,
)

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def kv_store() -> MariaDBKVStore:
    store = MariaDBKVStore(dsn=DSN, table=KV_IT_TABLE)
    try:
        yield store
    finally:
        try:
            with store.transaction() as cursor:
                cursor.execute(f"DROP TABLE IF EXISTS `{KV_IT_TABLE}`")
        finally:
            store.close()


@requires_db
class TestKVContract:
    def test_insert_get_update_delete(self, kv_store):
        kv_store.insert(SCOPE, "k1", b"v1", ttl=0.0)
        assert kv_store.get(SCOPE, "k1") == b"v1"
        kv_store.update(SCOPE, "k1", b"v2", ttl=120.0)
        assert kv_store.get(SCOPE, "k1") == b"v2"
        assert kv_store.exists(SCOPE, "k1") is True
        kv_store.delete(SCOPE, "k1")
        with pytest.raises(NotFoundError):
            kv_store.get(SCOPE, "k1")

    def test_exact_keys_scopes_and_binary_payload(self, kv_store):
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

    def test_bounded_migration_resumes_after_key(self, kv_store):
        for key in ["/memory/a", "/memory/b", "/memory/c"]:
            kv_store.insert(SCOPE, key, key.encode())
        rows = list(kv_store.migration_records(SCOPE, after="/memory/a", max_value_bytes=4))
        assert [(r.key, r.value, r.cursor) for r in rows] == [
            ("/memory/b", None, "/memory/b"), ("/memory/c", None, "/memory/c")
        ]

    def test_conflict_and_create_if_absent(self, kv_store):
        kv_store.insert(SCOPE, "k2", b"v")
        with pytest.raises(ConflictError):
            kv_store.insert(SCOPE, "k2", b"other")
        kv_store.create_if_absent(SCOPE, "k3", b"v")
        with pytest.raises(ConflictError):
            kv_store.create_if_absent(SCOPE, "k3", b"other")

    def test_revival_of_expired_row(self, kv_store):
        kv_store.insert(SCOPE, "k4", b"old", ttl=0.0)
        # 手动把行改成已过期，模拟 TTL 到期的残留行。
        sql_rows(kv_store, f"UPDATE {KV_IT_TABLE} SET expires_at = 1 WHERE `key` = %s", ("k4",))
        kv_store.insert(SCOPE, "k4", b"new", ttl=0.0)  # 单事务复活，不抛 Conflict
        assert kv_store.get(SCOPE, "k4") == b"new"

    def test_ttl_expiry_is_missing(self, kv_store):
        kv_store.insert(SCOPE, "k5", b"v", ttl=0.6)
        assert kv_store.remaining_ttl(SCOPE, "k5") > 0
        time.sleep(1.1)
        with pytest.raises(NotFoundError):
            kv_store.get(SCOPE, "k5")
        assert kv_store.remaining_ttl(SCOPE, "k5") is None
        assert ("k5", b"v") not in kv_store.scan(SCOPE)

    def test_cas_and_compare_exchange(self, kv_store):
        kv_store.insert(SCOPE, "k6", b"v1")
        assert kv_store.compare_and_swap(SCOPE, "k6", b"v1", b"v2") is True
        assert kv_store.compare_and_swap(SCOPE, "k6", b"v1", b"v3") is False
        assert kv_store.compare_exchange(SCOPE, "k6", b"v2", b"v3") is True
        assert kv_store.compare_exchange(SCOPE, "k6", b"v3", None) is True
        with pytest.raises(NotFoundError):
            kv_store.get(SCOPE, "k6")

    def test_concurrent_create_if_absent_single_winner(self, kv_store):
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

    def test_column_width_rejection(self, kv_store):
        long_scope = Scope(org="o" * 121, space="s", user="u", agent="a", session="e")
        with pytest.raises(Exception, match="MariaDB"):
            kv_store.insert(long_scope, "k", b"v")

    def test_ddl_idempotent_rebuild(self):
        # 同表第二次建 Store（ensure 再跑一遍）必须无错。
        store = MariaDBKVStore(dsn=DSN, table=KV_IT_TABLE)
        store.health()
        store.close()


@requires_db
class TestServerFacts:
    def test_auto_create_database_on_missing(self):
        # 自动建库要求账号具备 CREATE 特权；业务账号通常只有单库权限（缺权时报
        # 1044 属预期行为）。用管理员 DSN 验证建库通路本身。
        import pymysql

        if not DSN:
            pytest.skip("MARIADB_TEST_DSN 未设置")
        from tests.integration.storage.mariadb_it_common import ADMIN_DSN

        if not ADMIN_DSN:
            pytest.skip("MARIADB_TEST_ADMIN_DSN 未设置，跳过自动建库验证")
        base = ADMIN_DSN.rsplit("/", 1)[0]
        admin_kwargs = MariaDBKVStore(dsn=ADMIN_DSN, table=KV_IT_TABLE)._connect_kwargs(ADMIN_DSN)
        database = f"am_auto_{uuid4().hex}"
        store = MariaDBKVStore(dsn=f"{base}/{database}", table="probe_kv")
        with pymysql.connect(**{**admin_kwargs, "database": None}) as conn:
            try:
                store.insert(SCOPE, "probe", b"1")
                assert store.get(SCOPE, "probe") == b"1"
            finally:
                store.close()
                with conn.cursor() as cursor:
                    cursor.execute(f"DROP DATABASE IF EXISTS `{database}`")

    def test_preexisting_table_without_primary_key_is_rejected(self):
        """列齐但无主键的运维建表：唯一性会静默失效，必须在装配期拒绝。"""
        import pymysql

        kwargs = MariaDBKVStore(dsn=DSN, table=KV_IT_TABLE)._connect_kwargs(DSN)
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
                    MariaDBKVStore(dsn=DSN, table=table).health()
            finally:
                with conn.cursor() as cursor:
                    cursor.execute(f"DROP TABLE `{table}`")

    def test_dsn_database_rotation_is_rejected(self, monkeypatch):
        """晚绑定换库会让语句目标与物理位置不符，必须拒绝而非静默跨库写。"""
        store = MariaDBKVStore(dsn=DSN, table=KV_IT_TABLE)
        try:
            monkeypatch.setattr(
                "jiuwen_memory.config.binding.resolve_connection_url",
                lambda *a, **k: DSN.rsplit("/", 1)[0] + "/agent_memory_other",
            )
            with pytest.raises(ValidationError, match="database"):
                store.get(SCOPE, "any")
        finally:
            store.close()

    def test_health_and_resource_descriptor(self, kv_store):
        kv_store.health()
        assert "it_pw" not in kv_store.resource_descriptor()
