# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SQLite :class:`~common.security.authentication.key_store.PrincipalKeyStore`——C4a 持久化。

与 ``memory`` 实现共享同一契约语义（issue 一次性明文、Argon2id 校验、撤销即时生效、
registered 角色优先且不被签发覆盖、ROOT 不可签发），差异仅在持久层：**进程重启后
已签发的 key 仍有效**（``memory`` 的已知限制「生产需要 SQLite 后端」在本实现闭环）。

**单写方约定**：同一 db 文件同一时刻只应由一个服务进程写入（HTTP 管理端点是唯一
签发口）。``resolve`` 的最终确认走 DB 复核，另一进程写入的撤销在本进程下一次认证
即生效；跨副本共享 key 面属于 HA 配方（redis target，后续特性，见方案草案 §10.1）。

文件加固（F04 §5.2 既有不变量的落盘版）：0600 创建、拒绝软链与非私有权限的既有
文件、父目录必须已存在。Argon2 哈希在锁外计算（~200ms），与 memory 实现同一并发
契约（P2-role：检查-确认-提交原子）。
"""

from __future__ import annotations

import os
import sqlite3
import stat
import threading
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from jiuwen_memory.common.errors import PermissionDeniedError, ValidationError
from jiuwen_memory.common.security.authentication.key_store import (
    KeyStoreProducer,
    PrincipalKeyStore,
    fingerprint,
    generate_api_key,
    key_prefix,
)
from jiuwen_memory.common.security.types import AuthContext, Role
from jiuwen_memory.common.type_def.scope import Scope

_TIME_COST = 4
_MEMORY_COST = 131072  # 128 MiB（与 memory 实现同一 OWASP 参数，security.md §2.3.1）
_PARALLELISM = 2
_HASH_LEN = 32
_SALT_LEN = 16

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
    role TEXT NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_principal_keys_prefix ON principal_keys(key_prefix);
CREATE TABLE IF NOT EXISTS principal_roles (
    org TEXT NOT NULL,
    user TEXT NOT NULL DEFAULT '',
    agent TEXT NOT NULL DEFAULT '',
    registered_role TEXT,
    effective_role TEXT,
    PRIMARY KEY (org, user, agent)
);
"""


def _open_db(path: str) -> sqlite3.Connection:
    """按 F04 §5.2 的落盘不变量打开/创建 key 库文件。"""
    target = os.path.abspath(path)
    parent = os.path.dirname(target)
    if not os.path.isdir(parent):
        raise ValidationError(f"key store parent directory does not exist: {parent}")
    if os.path.islink(target):
        raise ValidationError("key store path must not be a symlink")
    if os.path.exists(target):
        mode = stat.S_IMODE(os.lstat(target).st_mode)
        if mode & 0o077:
            raise ValidationError(
                f"key store file must be owner-only (0600), got {oct(mode)}"
            )
    conn = sqlite3.connect(target, check_same_thread=False)
    conn.executescript(_SCHEMA)
    conn.commit()
    os.chmod(target, 0o600)
    return conn


def _role_name(role: Role) -> str:
    return role.name


def _role_from_name(name: str) -> Role:
    return Role[name]


class SQLiteKeyStore(PrincipalKeyStore):
    """SQLite 持久化注册表 + Argon2id 校验；语义镜像 ``InMemoryKeyStore``。"""

    def __init__(
        self, path: str, hasher: Any, mismatch_errors: tuple[type[BaseException], ...]
    ) -> None:
        self._path = path
        self._hasher = hasher
        self._mismatch_errors = mismatch_errors
        self._conn = _open_db(path)
        self._lock = threading.RLock()
        self._dummy_hash: str = hasher.hash(_DUMMY_KEY)

    # -- 内部 ------------------------------------------------------------ #

    @staticmethod
    def _role_key(actor: Scope) -> tuple[str, str, str]:
        """principal 级角色索引键：(org, user, agent)——不含 space / session（§3.1）。"""
        return (actor.org, actor.user, actor.agent)

    def _verify(self, stored_hash: str, provided: str) -> bool:
        try:
            return bool(self._hasher.verify(stored_hash, provided))
        except self._mismatch_errors:
            return False

    def _load_record(self, key_fp: str, *, allow_revoked: bool = False):
        row = self._conn.execute(
            "SELECT key_hash, org, user, agent, role, revoked FROM principal_keys "
            "WHERE key_fp = ?",
            (key_fp,),
        ).fetchone()
        if row is None:
            return None
        key_hash, org, user, agent, role_name, revoked = row
        if revoked and not allow_revoked:
            return None
        return {
            "key_hash": key_hash,
            "actor": Scope(org=org, user=user, agent=agent),
            "role": _role_from_name(role_name),
            "revoked": bool(revoked),
        }

    def _effective_role(self, role_key: tuple[str, str, str]) -> Role | None:
        """读 principal_roles 行的 effective_role；无行返回 None。

        与 memory 实现的 ``_roles`` 字典同义：registered 优先，issue 只能落到
        无 registered 的行上。
        """
        row = self._conn.execute(
            "SELECT registered_role, effective_role FROM principal_roles "
            "WHERE org = ? AND user = ? AND agent = ?",
            role_key,
        ).fetchone()
        if row is None:
            return None
        registered_role, effective_role = row
        return _role_from_name(registered_role or effective_role) if (
            registered_role or effective_role
        ) else None

    def _recompute_effective_role(self, role_key: tuple[str, str, str]) -> None:
        """撤销后按剩余有效 key 重算 effective_role（审计验收 P2-role 同款）。"""
        remaining = self._conn.execute(
            "SELECT role FROM principal_keys "
            "WHERE org = ? AND user = ? AND agent = ? AND revoked = 0 LIMIT 1",
            role_key,
        ).fetchone()
        registered = self._conn.execute(
            "SELECT registered_role FROM principal_roles "
            "WHERE org = ? AND user = ? AND agent = ?",
            role_key,
        ).fetchone()
        if remaining is not None:
            self._conn.execute(
                "UPDATE principal_roles SET effective_role = ? "
                "WHERE org = ? AND user = ? AND agent = ?",
                (remaining[0], *role_key),
            )
        elif registered is not None and registered[0] is not None:
            self._conn.execute(
                "UPDATE principal_roles SET effective_role = ? "
                "WHERE org = ? AND user = ? AND agent = ?",
                (registered[0], *role_key),
            )
        else:
            self._conn.execute(
                "DELETE FROM principal_roles WHERE org = ? AND user = ? AND agent = ?",
                role_key,
            )

    # -- 契约 ------------------------------------------------------------ #

    def register_principal(self, actor: Scope, role: Role) -> None:
        from jiuwen_memory.common.security.authentication.key_store import (
            validate_principal_registration,
        )

        validate_principal_registration(actor, role)
        actor = replace(actor)
        role_key = self._role_key(actor)
        with self._lock:
            existing = self._effective_role(role_key)
            if existing is not None and existing is not role:
                raise ValidationError("principal already has a different role")
            self._conn.execute(
                "INSERT INTO principal_roles (org, user, agent, registered_role, effective_role)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(org, user, agent) DO UPDATE SET registered_role = ?",
                (*role_key, _role_name(role), _role_name(role), _role_name(role)),
            )
            self._conn.commit()

    def issue(self, actor: Scope, role: Role) -> str:
        if not isinstance(role, Role):
            raise ValidationError(f"issue requires a Role, got {type(role).__name__}")
        if role is Role.ROOT:
            # §3.2「明确禁止」：ROOT 只能来自配置声明的 Root API Key。
            raise PermissionDeniedError("issue", message="cannot issue a ROOT key")
        if bool(actor.user) == bool(actor.agent):
            raise ValidationError("principal scope must set exactly one of user / agent")
        if not actor.org:
            raise ValidationError("principal scope must set org")

        api_key = generate_api_key()
        key_fp = fingerprint(api_key)
        key_hash = self._hasher.hash(api_key)  # 昂贵，锁外算
        created_at = datetime.now(UTC).isoformat()
        role_key = self._role_key(actor)
        with self._lock:
            existing = self._effective_role(role_key)
            if existing is not None and existing is not role:
                raise ValidationError(
                    f"principal 已持有 role={existing.value}，签发不同 role={role.value} 前须先 "
                    f"revoke 其全部 key"
                )
            self._conn.execute(
                "INSERT INTO principal_keys"
                " (key_fp, key_prefix, key_hash, org, user, agent, role, revoked, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)",
                (
                    key_fp,
                    key_prefix(api_key),
                    key_hash,
                    actor.org,
                    actor.user,
                    actor.agent,
                    _role_name(role),
                    created_at,
                ),
            )
            if existing is None:
                self._conn.execute(
                    "INSERT INTO principal_roles (org, user, agent, registered_role,"
                    " effective_role) VALUES (?, ?, ?, NULL, ?)"
                    " ON CONFLICT(org, user, agent) DO UPDATE SET effective_role = ?",
                    (*role_key, _role_name(role), _role_name(role)),
                )
            self._conn.commit()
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
        verified_any = False
        for key_fp, key_hash in candidates:
            verified_any = True
            if self._verify(key_hash, api_key):
                with self._lock:
                    current = self._load_record(key_fp)
                    if current is None:
                        continue
                    return AuthContext(
                        actor=replace(current["actor"]),
                        role=current["role"],
                        credential_type=_CREDENTIAL,
                        credential_id=key_fp,
                    )
        if not verified_any:
            self._verify(self._dummy_hash, api_key)
        return None

    def revoke(self, key_fp: str) -> None:
        with self._lock:
            record = self._load_record(key_fp, allow_revoked=True)
            if record is None:
                return  # 幂等
            self._conn.execute(
                "UPDATE principal_keys SET revoked = 1 WHERE key_fp = ?", (key_fp,)
            )
            self._recompute_effective_role(self._role_key(record["actor"]))
            self._conn.commit()

    def is_revoked(self, credential_id: str) -> bool:
        if not credential_id:
            return False
        with self._lock:
            record = self._load_record(credential_id, allow_revoked=True)
            return record is not None and record["revoked"]

    def get_role(self, actor: Scope) -> Role | None:
        with self._lock:
            return self._effective_role(self._role_key(actor))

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
                "role": _role_from_name(role_name),
                "revoked": bool(revoked),
                "created_at": created_at,
            }
            for key_fp, org, user, agent, role_name, revoked, created_at in rows
        ]

    def health(self) -> None:
        self._conn.execute("SELECT 1").fetchone()
        return None


@KeyStoreProducer.register("sqlite")
def _build(config):
    """装配 SQLiteKeyStore。argon2 依赖语义与 ``memory`` builder 一致：fail-closed。"""
    try:
        from argon2 import PasswordHasher
        from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
    except ImportError as exc:
        try:
            import argon2  # noqa: F401
        except ImportError:
            raise ValidationError(
                "key_store 'sqlite' 需要 argon2-cffi：pip install 'JiuwenMemory[security]'。"
                "不回退到明文比对--那会让 key 变成磁盘上的裸明文。"
            ) from exc
        raise ValidationError(
            "key_store 'sqlite' 需要 argon2-cffi>=23.1（当前版本过旧，缺少"
            " InvalidHashError）：升级 pip install 'JiuwenMemory[security]' --upgrade。"
            "不回退到明文比对。"
        ) from exc

    path = KeyStoreProducer.cfg_get(config, "path", None)
    if not isinstance(path, str) or not path:
        raise ValidationError(
            "key_store 'sqlite' requires params.path (key 库文件路径；容器部署挂持久卷)"
        )
    hasher = PasswordHasher(
        time_cost=_TIME_COST,
        memory_cost=_MEMORY_COST,
        parallelism=_PARALLELISM,
        hash_len=_HASH_LEN,
        salt_len=_SALT_LEN,
    )
    return SQLiteKeyStore(
        path=path,
        hasher=hasher,
        mismatch_errors=(VerifyMismatchError, InvalidHashError, VerificationError),
    )
