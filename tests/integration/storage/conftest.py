# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""storage 集成测试目录级夹具。

MariaDB 集成用例的跨运行残留清理：仅在 ``MARIADB_TEST_DSN`` 设置时生效，
未设置时对目录内其余测试零影响。清理逻辑与常量见 ``mariadb_it_common``。
"""

from __future__ import annotations

import pytest

from tests.integration.storage.mariadb_it_common import DSN, _it_scope_where, it_tables


@pytest.fixture(scope="module", autouse=True)
def _clean_mariadb_it_rows_once():
    """模块启动时清掉上一轮 MariaDB 集成运行的残留（用例间状态保留）。"""
    if not DSN:
        yield
        return
    import pymysql

    from jiuwen_memory.storage.kv_impl.mariadb_kv import MariaDBKVStore

    kwargs = MariaDBKVStore(dsn=DSN, table=it_tables()[0])._connect_kwargs(DSN)
    conn = pymysql.connect(**kwargs)
    try:
        with conn.cursor() as cursor:
            for table in it_tables():
                try:
                    cursor.execute(f"DELETE FROM `{table}` WHERE {_it_scope_where()}", ())
                except pymysql.err.MySQLError:
                    pass  # 表尚不存在（首轮）等场景
        conn.commit()
    finally:
        conn.close()
    yield
