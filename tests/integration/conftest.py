# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Isolated MariaDB databases for real governance integration tests."""

import os
import uuid
from urllib.parse import urlsplit

import pytest


@pytest.fixture
def mariadb_governance_dsn():
    raw = os.getenv("MARIADB_GOVERNANCE_TEST_DSN")
    if not raw:
        pytest.skip("set MARIADB_GOVERNANCE_TEST_DSN to a disposable test database administrator")
    import pymysql

    from jiuwen_memory.common.security._mariadb_state import _connection_options

    database = f"gov_test_{uuid.uuid4().hex}"
    with pymysql.connect(**_connection_options(raw), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            f"CREATE DATABASE `{database}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
        )
        try:
            yield urlsplit(raw)._replace(path=f"/{database}").geturl()
        finally:
            cur.execute(f"DROP DATABASE `{database}`")
