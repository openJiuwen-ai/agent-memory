# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SQLite 主体凭据库。主体角色按 org/user/agent 索引，凭据保留完整签发作用域。"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from jiuwen_memory.common.errors import BackendError, ValidationError
from jiuwen_memory.common.security._private_sqlite import open_private_sqlite, sqlite_open_mode
from jiuwen_memory.common.security.authentication.authentication_impl._api_key_hash import (
    build_hasher,
)
from jiuwen_memory.common.security.authentication.key_store import (
    KeyStoreProducer,
    PrincipalKeyStore,
    fingerprint,
    generate_api_key,
    key_prefix,
    validate_key_issuance,
    validate_principal_registration,
)
from jiuwen_memory.common.security.types import AuthContext, Role
from jiuwen_memory.common.type_def.scope import Scope

_DUMMY_KEY = "dummy-key-for-timing-pad"
_CREDENTIAL = "api_key"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS principal_keys (
    key_fp TEXT PRIMARY KEY,
    key_prefix TEXT NOT NULL,
    key_hash TEXT NOT NULL,
    org TEXT NOT NULL,
    user TEXT NOT NULL DEFAULT '',
    agent TEXT NOT NULL DEFAULT '',
    space TEXT NOT NULL DEFAULT '',
    session TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_principal_keys_prefix ON principal_keys(key_prefix);
CREATE INDEX IF NOT EXISTS idx_principal_keys_actor ON principal_keys(org, user, agent, revoked);
CREATE TABLE IF NOT EXISTS principal_roles (
    org TEXT NOT NULL,
    user TEXT NOT NULL DEFAULT '',
    agent TEXT NOT NULL DEFAULT '',
    registered_role TEXT NOT NULL,
    PRIMARY KEY (org, user, agent)
);
"""


def _stored_role(name: str) -> Role:
    """Only locally issuable roles can be restored from the principal registry."""
    role = Role.__members__.get(name)
    if role not in (Role.USER, Role.ADMIN):
        raise BackendError("invalid role in principal key store")
    return role


def _check_schema(conn: sqlite3.Connection) -> None:
    if conn.execute("PRAGMA user_version").fetchone()[0] != 0:
        raise BackendError("unsupported credential database version")
    conn.execute(
        "SELECT key_fp,key_prefix,key_hash,org,user,agent,space,session,role,revoked,created_at"
        " FROM principal_keys LIMIT 0"
    )
    conn.execute("SELECT org,user,agent,registered_role FROM principal_roles LIMIT 0")


def _open_db(path: str) -> sqlite3.Connection:
    """按 F04 §5.2 的落盘不变量打开/创建 key 库文件。"""
    initialize = sqlite_open_mode.get() != "existing"
    try:
        conn = open_private_sqlite(path, initialize=initialize)
    except OSError as exc:
        raise ValidationError("cannot open a private key store file") from exc
    try:
        if not initialize:
            _check_schema(conn)
            return conn
        conn.executescript(_SCHEMA)
        # A missing scope cannot be reconstructed. Revoke affected credentials before migration.
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(principal_keys)")}
            missing = {"space", "session"} - columns
            if missing:
                conn.execute("UPDATE principal_keys SET revoked=1")
                for name in sorted(missing):
                    conn.execute(
                        f"ALTER TABLE principal_keys ADD COLUMN {name} TEXT NOT NULL DEFAULT ''"
                    )
    except BaseException:
        conn.close()
        raise
    return conn


class SQLiteKeyStore(PrincipalKeyStore):
    """SQLite 持久化注册表 + Argon2id 校验；语义镜像 ``InMemoryKeyStore``。"""

    def __init__(
        self, path: str, hasher: Any, mismatch_errors: tuple[type[BaseException], ...]
    ) -> None:
        self._hasher = hasher
        self._mismatch_errors = mismatch_errors
        self._lock = threading.RLock()
        self._dummy_hash: str = hasher.hash(_DUMMY_KEY)
        with self._database():
            self._conn = _open_db(path)

    @contextmanager
    def _database(self):
        with self._lock:
            try:
                yield
            except sqlite3.Error as exc:
                raise BackendError("credential database unavailable") from exc

    # -- 内部 ------------------------------------------------------------ #

    @contextmanager
    def _write(self):
        # Take SQLite's write lock before checking the role, including across connections.
        with self._database():
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._conn.commit()
            except BaseException:
                # A failed COMMIT can leave this long-lived connection in a write transaction.
                self._conn.rollback()
                raise

    def _verify(self, stored_hash: str, provided: str) -> bool:
        try:
            return bool(self._hasher.verify(stored_hash, provided))
        except self._mismatch_errors:
            return False

    def register_principal(self, actor: Scope, role: Role) -> None:
        validate_principal_registration(actor, role)
        actor = replace(actor)
        with self._write():
            existing = self.get_role(actor)
            if existing is not None and existing is not role:
                raise ValidationError("principal already has a different role")
            self._conn.execute(
                "INSERT INTO principal_roles (org, user, agent, registered_role)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT(org, user, agent) DO UPDATE"
                " SET registered_role = excluded.registered_role",
                (actor.org, actor.user, actor.agent, role.name),
            )

    def issue(self, actor: Scope, role: Role) -> str:
        api_key = generate_api_key()
        self.persist_issued_key(actor, role, api_key)
        return api_key

    def persist_issued_key(self, actor: Scope, role: Role, api_key: str) -> None:
        validate_key_issuance(actor, role)
        actor = replace(actor)
        key_fp = fingerprint(api_key)
        key_hash = self._hasher.hash(api_key)  # 昂贵，锁外算
        created_at = datetime.now(UTC).isoformat()
        with self._write():
            existing = self.get_role(actor)
            if existing is not None and existing is not role:
                raise ValidationError(
                    f"principal already has role {existing.value}"
                )
            self._conn.execute(
                "INSERT INTO principal_keys"
                " (key_fp, key_prefix, key_hash, org, user, agent, space, session,"
                " role, revoked, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
                (
                    key_fp,
                    key_prefix(api_key),
                    key_hash,
                    actor.org,
                    actor.user,
                    actor.agent,
                    actor.space,
                    actor.session,
                    role.name,
                    created_at,
                ),
            )

    def resolve(self, api_key: str) -> AuthContext | None:
        # 与 memory 实现同一时序垫规则：命中 / 有候选未命中 / 无候选三条路径都恰好
        # 一次 Argon2 verify（§2.3.2 侧信道防护）。最终确认读 DB——另一进程写入的
        # 撤销在本进程下一次认证即生效。
        with self._database():
            candidates = self._conn.execute(
                "SELECT key_fp, key_hash FROM principal_keys"
                " WHERE key_prefix = ? AND revoked = 0",
                (key_prefix(api_key),),
            ).fetchall()
        for key_fp, key_hash in candidates:
            if self._verify(key_hash, api_key):
                with self._database():
                    row = self._conn.execute(
                        "SELECT org,user,agent,space,session,role FROM principal_keys"
                        " WHERE key_fp = ? AND revoked = 0", (key_fp,)
                    ).fetchone()
                if row is not None:
                    org, user, agent, space, session, role = row
                    return AuthContext(
                        actor=Scope(org=org, user=user, agent=agent, space=space, session=session),
                        role=_stored_role(role), credential_type=_CREDENTIAL, credential_id=key_fp,
                    )
        if not candidates:
            self._verify(self._dummy_hash, api_key)
        return None

    def revoke(self, key_fp: str) -> None:
        with self._write():
            self._conn.execute("UPDATE principal_keys SET revoked=1 WHERE key_fp=?", (key_fp,))

    def is_revoked(self, credential_id: str) -> bool:
        with self._database():
            row = self._conn.execute(
                "SELECT revoked FROM principal_keys WHERE key_fp=?", (credential_id,)
            ).fetchone()
        return row is not None and bool(row[0])

    def get_role(self, actor: Scope) -> Role | None:
        identity = (actor.org, actor.user, actor.agent)
        with self._database():
            role, = self._conn.execute(
                "SELECT COALESCE("
                "(SELECT registered_role FROM principal_roles WHERE org=? AND user=? AND agent=?),"
                "(SELECT role FROM principal_keys WHERE org=? AND user=? AND agent=?"
                " AND revoked=0 LIMIT 1))",
                (*identity, *identity),
            ).fetchone()
        return _stored_role(role) if role is not None else None

    def list_credentials(self, subject: Scope | None = None) -> list[dict[str, Any]]:
        where = " WHERE org=? AND user=? AND agent=?" if subject is not None else ""
        params = (subject.org, subject.user, subject.agent) if subject is not None else ()
        with self._database():
            rows = self._conn.execute(
                "SELECT key_fp, org, user, agent, space, session, role, revoked, created_at"
                " FROM principal_keys" + where + " ORDER BY created_at, key_fp",
                params,
            ).fetchall()
        return [
            {
                "key_fp": key_fp,
                "actor": {
                    "org": org, "user": user, "agent": agent, "space": space, "session": session,
                },
                "role": _stored_role(role_name),
                "revoked": bool(revoked),
                "created_at": created_at,
            }
            for key_fp, org, user, agent, space, session, role_name, revoked, created_at in rows
        ]

    def health(self) -> None:
        with self._database():
            _check_schema(self._conn)

    def close(self) -> None:
        with self._database():
            self._conn.close()


@KeyStoreProducer.register(
    "sqlite", config_inspectors={"at_rest_locations": lambda config: {"path": config.get("path")}}
)
def _build(config):
    from jiuwen_memory.config.encryption import _validate_at_rest_declaration

    _validate_at_rest_declaration("key_store", config)
    path = KeyStoreProducer.cfg_get(config, "path", None)
    if not isinstance(path, str) or not path:
        raise ValidationError(
            "key_store 'sqlite' requires params.path (key 库文件路径；容器部署挂持久卷)"
        )
    hasher, mismatch_errors = build_hasher("sqlite")
    return SQLiteKeyStore(path=path, hasher=hasher, mismatch_errors=mismatch_errors)
