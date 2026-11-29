# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SQLite PrincipalKeyStore 验收（C4a）：持久化、撤销、角色语义、文件加固、管理枚举。

语义必须与进程内 ``memory`` 实现逐条一致（同一 PrincipalKeyStore 契约）：
issue 一次性明文 / Argon2id 校验 / 撤销即时生效 / registered 角色优先且不被
签发覆盖 / ROOT 不可签发。差异仅在持久层：重启后 key 仍有效。
"""

from __future__ import annotations

import os
import stat

import pytest

from jiuwen_memory.common.bootstrap import register_plugins
from jiuwen_memory.common.errors import PermissionDeniedError, ValidationError
from jiuwen_memory.common.security.authentication.key_store import (
    KeyStoreProducer,
    PrincipalRegistrationCapability,
    fingerprint,
)
from jiuwen_memory.common.security.types import Role
from jiuwen_memory.common.type_def.scope import Scope
from jiuwen_memory.config.context import AssemblyContext

pytestmark = pytest.mark.unit

ALICE = Scope(org="demo", user="alice")


def _build_sqlite(tmp_path, name="keys.db"):
    register_plugins()
    return KeyStoreProducer.build(
        "sqlite", {"path": str(tmp_path / name)}, AssemblyContext()
    )


# -- 契约语义（与 memory 实现一致） ------------------------------------------- #


def test_issue_resolve_roundtrip(tmp_path) -> None:
    store = _build_sqlite(tmp_path)
    key = store.issue(ALICE, Role.USER)
    auth = store.resolve(key)
    assert auth is not None
    assert auth.actor == ALICE
    assert auth.role is Role.USER
    assert auth.credential_type == "api_key"
    assert auth.credential_id == fingerprint(key)


def test_keys_survive_restart(tmp_path) -> None:
    """与 memory 的决定性差异：进程重启（新实例打开同一文件）后 key 仍有效。"""
    path = tmp_path / "keys.db"
    register_plugins()
    first = KeyStoreProducer.build("sqlite", {"path": str(path)}, AssemblyContext())
    key = first.issue(ALICE, Role.USER)
    del first
    second = KeyStoreProducer.build("sqlite", {"path": str(path)}, AssemblyContext())
    auth = second.resolve(key)
    assert auth is not None and auth.actor == ALICE
    assert second.get_role(ALICE) is Role.USER


def test_revoke_is_immediate_and_idempotent(tmp_path) -> None:
    store = _build_sqlite(tmp_path)
    key = store.issue(ALICE, Role.USER)
    fp = fingerprint(key)
    store.revoke(fp)
    store.revoke(fp)  # 幂等
    assert store.is_revoked(fp) is True
    assert store.resolve(key) is None


def test_registered_role_survives_full_revocation(tmp_path) -> None:
    store = _build_sqlite(tmp_path)
    assert isinstance(store, PrincipalRegistrationCapability)
    store.register_principal(ALICE, Role.ADMIN)
    key = store.issue(ALICE, Role.ADMIN)
    store.revoke(fingerprint(key))
    assert store.get_role(ALICE) is Role.ADMIN, "显式登记的角色不随最后一把 key 撤销消失"


def test_registered_role_cannot_be_overridden_by_issue(tmp_path) -> None:
    store = _build_sqlite(tmp_path)
    store.register_principal(ALICE, Role.ADMIN)
    with pytest.raises(ValidationError):
        store.issue(ALICE, Role.USER)


def test_second_issue_with_different_role_rejected(tmp_path) -> None:
    store = _build_sqlite(tmp_path)
    store.issue(ALICE, Role.USER)
    with pytest.raises(ValidationError):
        store.issue(ALICE, Role.ADMIN)


def test_issue_rejects_root(tmp_path) -> None:
    store = _build_sqlite(tmp_path)
    with pytest.raises(PermissionDeniedError):
        store.issue(ALICE, Role.ROOT)


@pytest.mark.parametrize("target", ["memory", "sqlite"])
def test_issue_rejects_non_role_type(tmp_path, target) -> None:
    """坏输入必须在签发期失败，而不是签出每请求 500 的坏 key（C4a 加固）。"""
    register_plugins()
    if target == "memory":
        store = KeyStoreProducer.build("memory", {}, AssemblyContext())
    else:
        store = _build_sqlite(tmp_path)
    with pytest.raises(ValidationError):
        store.issue(ALICE, "user")  # type: ignore[arg-type]


def test_issue_requires_exactly_one_principal(tmp_path) -> None:
    store = _build_sqlite(tmp_path)
    with pytest.raises(ValidationError):
        store.issue(Scope(org="demo"), Role.USER)  # 无主体
    with pytest.raises(ValidationError):
        store.issue(Scope(org="demo", user="a", agent="b"), Role.USER)  # 双主体


# -- 文件加固（F04 §5.2 既有不变量的落盘版） ---------------------------------- #


def test_db_file_created_private(tmp_path) -> None:
    _build_sqlite(tmp_path)
    mode = stat.S_IMODE(os.stat(tmp_path / "keys.db").st_mode)
    assert mode & 0o077 == 0, f"key 库文件必须仅属主可读写，实际 {oct(mode)}"


def test_refuses_symlink_target(tmp_path) -> None:
    target = tmp_path / "elsewhere.db"
    target.write_bytes(b"")
    link = tmp_path / "keys.db"
    link.symlink_to(target)
    with pytest.raises(ValidationError):
        _build_sqlite(tmp_path)


def test_refuses_world_readable_existing_file(tmp_path) -> None:
    path = tmp_path / "keys.db"
    path.write_bytes(b"")
    os.chmod(path, 0o644)
    with pytest.raises(ValidationError):
        _build_sqlite(tmp_path)


def test_missing_parent_directory_rejected(tmp_path) -> None:
    register_plugins()
    with pytest.raises(ValidationError):
        KeyStoreProducer.build(
            "sqlite", {"path": str(tmp_path / "no-such-dir" / "keys.db")}, AssemblyContext()
        )


# -- 管理面枚举（PrincipalKeyListing 能力，不回明文/哈希） --------------------- #


def test_list_credentials_without_secrets(tmp_path) -> None:
    store = _build_sqlite(tmp_path)
    key = store.issue(ALICE, Role.USER)
    entries = store.list_credentials()
    assert len(entries) == 1
    entry = entries[0]
    assert entry["key_fp"] == fingerprint(key)
    assert entry["role"] is Role.USER
    assert entry["revoked"] is False
    assert entry["created_at"]
    assert "key" not in entry and "key_hash" not in entry, "枚举不得回明文或哈希"
    store.revoke(entry["key_fp"])
    assert store.list_credentials()[0]["revoked"] is True


def test_health_ok(tmp_path) -> None:
    store = _build_sqlite(tmp_path)
    assert store.health() is None
