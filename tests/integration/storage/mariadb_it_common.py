# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MariaDB 真库集成验证共用件（env 门控、scope、清理、直查 helper）。"""

from __future__ import annotations

import os

import pytest

from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.storage.kv_impl.mariadb_kv import MariaDBKVStore

DSN = os.environ.get("MARIADB_TEST_DSN", "")
ADMIN_DSN = os.environ.get("MARIADB_TEST_ADMIN_DSN", "")
requires_db = pytest.mark.skipif(
    not DSN, reason="MARIADB_TEST_DSN 未设置，跳过 MariaDB 真库集成验证"
)

SCOPE = Scope(
    org="it-org", space="it-space", user="it-user", agent="it-agent", session="it-session"
)
KV_IT_TABLE = "agent_memory_kv_it"
VEC_IT_TABLE = "agent_memory_vec_it"
_IT_SCOPE_WHERE = (
    "scope_org = 'it-org' AND scope_space = 'it-space' AND scope_user = 'it-user' "
    "AND scope_agent = 'it-agent' AND scope_session = 'it-session'"
)


def it_tables() -> tuple[str, str]:
    return KV_IT_TABLE, VEC_IT_TABLE


def _it_scope_where() -> str:
    return _IT_SCOPE_WHERE


def sql_rows(store, statement, params=()):
    """模块内直查 helper：走 Store 事务执行并取回全部行。"""
    with store.transaction() as cursor:
        cursor.execute(statement, params)
        try:
            return cursor.fetchall()
        except Exception:
            return []


def kv_store_fixture():
    return MariaDBKVStore(dsn=DSN, table=KV_IT_TABLE)
