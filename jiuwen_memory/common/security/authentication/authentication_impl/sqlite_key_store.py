# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SQLite 主体凭据库。主体角色按 org/user/agent 索引，凭据保留完整签发作用域。"""

from __future__ import annotations

import os
import sqlite3
import stat
import threading
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from jiuwen_memory.common.errors import BackendError, ValidationError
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


def _open_db(path: str) -> sqlite3.Connection:
    """按 F04 §5.2 的落盘不变量打开/创建 key 库文件。"""
    target = os.path.abspath(path)
    parent = os.path.dirname(target)
    if not os.path.isdir(parent):
        raise ValidationError(f"key store parent directory does not exist: {parent}")
    if not hasattr(os, "O_NOFOLLOW"):
        raise ValidationError("SQLite key store requires POSIX private file support")
    directory = os.stat(parent)
    if directory.st_uid not in (0, os.geteuid()) or directory.st_mode & 0o022:
        raise ValidationError("key store requires a service- or root-controlled directory")
    try:
        fd = os.open(target, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as exc:
        raise ValidationError("cannot open a private key store file") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValidationError("key store must be an owner-only regular file")
        if info.st_uid != os.geteuid() or info.st_nlink != 1:
            raise ValidationError("key store must be owned exclusively by the service account")
        conn = sqlite3.connect(target, check_same_thread=False)
    finally:
        os.close(fd)
    try:
        conn.executescript(_SCHEMA)
        # The unpublished prototype dropped space/session on write. Keep its records,
        # but require reissuance because a credential's original scope cannot be inferred.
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
        self._conn = _open_db(path)

    # -- 内部 ------------------------------------------------------------ #

    @contextmanager
    def _write(self):
        # Take SQLite's write lock before checking the role, including across connections.
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            yield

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
        validate_key_issuance(actor, role)

        actor = replace(actor)
        api_key = generate_api_key()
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
        return api_key

    def resolve(self, api_key: str) -> AuthContext | None:
        # 与 memory 实现同一时序垫规则：命中 / 有候选未命中 / 无候选三条路径都恰好
        # 一次 Argon2 verify（§2.3.2 侧信道防护）。最终确认读 DB——另一进程写入的
        # 撤销在本进程下一次认证即生效。
        with self._lock:
            candidates = self._conn.execute(
                "SELECT key_fp, key_hash FROM principal_keys"
                " WHERE key_prefix = ? AND revoked = 0",
                (key_prefix(api_key),),
            ).fetchall()
        for key_fp, key_hash in candidates:
            if self._verify(key_hash, api_key):
                with self._lock:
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
        with self._lock:
            row = self._conn.execute(
                "SELECT revoked FROM principal_keys WHERE key_fp=?", (credential_id,)
            ).fetchone()
        return row is not None and bool(row[0])

    def get_role(self, actor: Scope) -> Role | None:
        identity = (actor.org, actor.user, actor.agent)
        with self._lock:
            role, = self._conn.execute(
                "SELECT COALESCE("
                "(SELECT registered_role FROM principal_roles WHERE org=? AND user=? AND agent=?),"
                "(SELECT role FROM principal_keys WHERE org=? AND user=? AND agent=?"
                " AND revoked=0 LIMIT 1))",
                (*identity, *identity),
            ).fetchone()
        return _stored_role(role) if role is not None else None

    def list_credentials(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key_fp, org, user, agent, role, revoked, created_at"
                " FROM principal_keys ORDER BY created_at, key_fp"
            ).fetchall()
        return [
            {
                "key_fp": key_fp,
                "actor": {"org": org, "user": user, "agent": agent},
                "role": _stored_role(role_name),
                "revoked": bool(revoked),
                "created_at": created_at,
            }
            for key_fp, org, user, agent, role_name, revoked, created_at in rows
        ]

    def health(self) -> None:
        with self._lock:
            self._conn.execute("SELECT key_fp FROM principal_keys LIMIT 1").fetchone()

    def close(self) -> None:
        with self._lock:
            self._conn.close()


@KeyStoreProducer.register(
    "sqlite", config_inspectors={"at_rest_locations": lambda config: {"path": config.get("path")}}
)
def _build(config):
    from jiuwen_memory.config.encryption import validate_at_rest_declaration

    validate_at_rest_declaration("key_store", config)
    path = KeyStoreProducer.cfg_get(config, "path", None)
    if not isinstance(path, str) or not path:
        raise ValidationError(
            "key_store 'sqlite' requires params.path (key 库文件路径；容器部署挂持久卷)"
        )
    hasher, mismatch_errors = build_hasher("sqlite")
    return SQLiteKeyStore(path=path, hasher=hasher, mismatch_errors=mismatch_errors)
