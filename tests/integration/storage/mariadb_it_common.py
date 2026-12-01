# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MariaDB 真库集成验证共用件（env 门控、scope、清理、直查 helper）。"""

from __future__ import annotations

import os
from uuid import uuid4

import pytest

from jiuwen_memory.common.type_def import Scope

DSN = os.environ.get("MARIADB_TEST_DSN", "")
ADMIN_DSN = os.environ.get("MARIADB_TEST_ADMIN_DSN", "")
requires_db = pytest.mark.skipif(
    not DSN, reason="MARIADB_TEST_DSN 未设置，跳过 MariaDB 真库集成验证"
)

SCOPE = Scope(
    org="it-org", space="it-space", user="it-user", agent="it-agent", session="it-session"
)
KV_IT_TABLE = f"kv_it_{uuid4().hex}"


def sql_rows(store, statement, params=()):
    with store.transaction() as cursor:
        cursor.execute(statement, params)
        return cursor.fetchall()
