# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SQLite PrincipalKeyStore 验收：持久化、撤销、角色语义、文件加固、管理枚举。

语义必须与进程内 ``memory`` 实现逐条一致（同一 PrincipalKeyStore 契约）：
issue 一次性明文 / Argon2id 校验 / 撤销即时生效 / registered 角色优先且不被
签发覆盖 / ROOT 不可签发。差异仅在持久层：重启后 key 仍有效。
"""

from __future__ import annotations

import os
import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from threading import Barrier, Event

import pytest

from jiuwen_memory.common.bootstrap import register_plugins
from jiuwen_memory.common.errors import BackendError, PermissionDeniedError, ValidationError
from jiuwen_memory.common.security.basic_sec.authentication.authentication_impl import (
    sqlite_key_store,
)
from jiuwen_memory.common.security.basic_sec.authentication.key_store import (
    KeyStoreProducer,
    PrincipalRegistrationCapability,
    fingerprint,
)
from jiuwen_memory.common.security.basic_sec.types import Role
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


@pytest.fixture(params=["memory", "sqlite"])
def principal_store(tmp_path, request):
    register_plugins()
    if request.param == "memory":
        yield KeyStoreProducer.build("memory", {}, AssemblyContext())
    else:
        with closing(_build_sqlite(tmp_path)) as store:
            yield store


def test_issue_resolve_roundtrip(principal_store) -> None:
    store = principal_store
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
    actor = Scope(org="demo", user="alice", space="project", session="session-1")
    key = first.issue(actor, Role.USER)
    first.close()
    second = KeyStoreProducer.build("sqlite", {"path": str(path)}, AssemblyContext())
    auth = second.resolve(key)
    assert auth is not None and auth.actor == actor
    assert second.get_role(ALICE) is Role.USER
    second.close()


def test_pre_release_credentials_with_unrecorded_scope_require_reissuance(tmp_path):
    store = _build_sqlite(tmp_path)
    old = store.issue(ALICE, Role.USER)
    store.close()
    connection = sqlite3.connect(tmp_path / "keys.db")
    try:
        with connection:
            connection.execute("ALTER TABLE principal_keys DROP COLUMN space")
            connection.execute("ALTER TABLE principal_keys DROP COLUMN session")
    finally:
        connection.close()
    store = _build_sqlite(tmp_path)
    try:
        assert store.is_revoked(fingerprint(old))
        assert store.resolve(old) is None
        replacement = store.issue(ALICE, Role.USER)
        assert store.resolve(replacement).actor == ALICE
    finally:
        store.close()


@pytest.mark.parametrize("damaged_role", ["UNKNOWN", "ROOT"])
def test_invalid_stored_role_blocks_readers_but_allows_revocation(tmp_path, damaged_role):
    store = _build_sqlite(tmp_path)
    try:
        key = store.issue(ALICE, Role.USER)
        fp = fingerprint(key)
        connection = sqlite3.connect(tmp_path / "keys.db")
        try:
            with connection:
                connection.execute(
                    "UPDATE principal_keys SET role = ? WHERE key_fp = ?", (damaged_role, fp)
                )
        finally:
            connection.close()
        with pytest.raises(BackendError, match="invalid role"):
            store.resolve(key)
        with pytest.raises(BackendError, match="invalid role"):
            store.get_role(ALICE)
        with pytest.raises(BackendError, match="invalid role"):
            store.list_credentials()

        store.revoke(fp)
        assert store.is_revoked(fp)
        assert store.resolve(key) is None
        assert store.get_role(ALICE) is None
        with pytest.raises(BackendError, match="invalid role"):
            store.list_credentials()
    finally:
        store.close()


def test_revoke_is_immediate_and_idempotent(principal_store) -> None:
    store = principal_store
    key = store.issue(ALICE, Role.USER)
    fp = fingerprint(key)
    store.revoke(fp)
    store.revoke(fp)  # 幂等
    assert store.is_revoked(fp) is True
    assert store.resolve(key) is None


def test_key_only_role_can_change_after_last_revocation(tmp_path) -> None:
    store = _build_sqlite(tmp_path)
    try:
        tokens = [store.issue(ALICE, Role.USER) for _ in range(2)]
        store.revoke(fingerprint(tokens[0]))
        assert store.get_role(ALICE) is Role.USER
        store.revoke(fingerprint(tokens[1]))
        assert store.get_role(ALICE) is None
        store.issue(ALICE, Role.ADMIN)
        assert store.get_role(ALICE) is Role.ADMIN
    finally:
        store.close()


def test_registered_role_survives_full_revocation(principal_store) -> None:
    store = principal_store
    assert isinstance(store, PrincipalRegistrationCapability)
    store.register_principal(ALICE, Role.ADMIN)
    key = store.issue(ALICE, Role.ADMIN)
    store.revoke(fingerprint(key))
    assert store.get_role(ALICE) is Role.ADMIN, "显式登记的角色不随最后一把 key 撤销消失"


def test_registered_role_cannot_be_overridden_by_issue(principal_store) -> None:
    store = principal_store
    store.register_principal(ALICE, Role.ADMIN)
    with pytest.raises(ValidationError):
        store.issue(ALICE, Role.USER)


def test_second_issue_with_different_role_rejected(principal_store) -> None:
    store = principal_store
    store.issue(ALICE, Role.USER)
    with pytest.raises(ValidationError):
        store.issue(ALICE, Role.ADMIN)


def test_issue_rejects_root(principal_store) -> None:
    store = principal_store
    with pytest.raises(PermissionDeniedError):
        store.issue(ALICE, Role.ROOT)


def test_issue_rejects_non_role_type(principal_store) -> None:
    """坏输入必须在签发期失败，而不是签出每请求 500 的坏 key。"""
    with pytest.raises(ValidationError):
        principal_store.issue(ALICE, "user")  # type: ignore[arg-type]


def test_issue_requires_exactly_one_principal(principal_store) -> None:
    store = principal_store
    with pytest.raises(ValidationError):
        store.issue(Scope(org="demo"), Role.USER)  # 无主体
    with pytest.raises(ValidationError):
        store.issue(Scope(org="demo", user="a", agent="b"), Role.USER)  # 双主体


# -- 文件加固（F04 §5.2 既有不变量的落盘版） ---------------------------------- #


def test_db_file_created_private(tmp_path) -> None:
    with closing(_build_sqlite(tmp_path)):
        pass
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
    with closing(_build_sqlite(tmp_path)) as store:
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
    with closing(_build_sqlite(tmp_path)) as store:
        assert store.health() is None


@pytest.mark.parametrize("damage", [
    "DROP TABLE principal_roles",
    "ALTER TABLE principal_roles RENAME COLUMN registered_role TO damaged",
    "ALTER TABLE principal_keys RENAME COLUMN session TO damaged",
])
def test_health_requires_both_complete_tables(tmp_path, damage):
    with (
        closing(_build_sqlite(tmp_path)) as store,
        closing(sqlite3.connect(tmp_path / "keys.db")) as db,
    ):
        db.execute(damage)
        with pytest.raises(BackendError):
            store.health()


def test_database_contention_maps_errors_and_rolls_back(tmp_path, monkeypatch):
    monkeypatch.setattr(sqlite3, "connect", partial(sqlite3.connect, timeout=0.1))
    with (
        closing(_build_sqlite(tmp_path)) as store,
        closing(sqlite3.connect(tmp_path / "keys.db")) as db,
    ):
        key = store.issue(ALICE, Role.USER)
        fp = fingerprint(key)
        db.execute("BEGIN EXCLUSIVE")
        for action, args in [
            (store.resolve, (key,)), (store.get_role, (ALICE,)),
            (store.issue, (ALICE, Role.USER)), (store.revoke, (fp,)),
        ]:
            with pytest.raises(BackendError) as failed:
                action(*args)
            assert isinstance(failed.value.__cause__, sqlite3.Error)
        db.rollback()
        db.execute("BEGIN")
        db.execute("SELECT * FROM principal_keys").fetchall()
        with pytest.raises(BackendError) as failed_commit:
            store.revoke(fp)
        assert isinstance(failed_commit.value.__cause__, sqlite3.OperationalError)
        db.rollback()
        assert not store.is_revoked(fp)
        query = "SELECT revoked FROM principal_keys WHERE key_fp=?"
        assert db.execute(query, (fp,)).fetchone() == (0,)
        store.revoke(fp)
        assert store.is_revoked(fp)
        assert db.execute(query, (fp,)).fetchone() == (1,)


class _GatedHasher:
    def __init__(self):
        self.started = Event()
        self.release = Event()

    @staticmethod
    def hash(value):
        return fingerprint(value)

    def verify(self, stored, provided):
        self.started.set()
        assert self.release.wait(5)
        return stored == fingerprint(provided)


def test_revoke_during_verify_invalidates_candidate(tmp_path):
    hasher = _GatedHasher()
    path = str(tmp_path / "keys.db")
    with (
        closing(sqlite_key_store.SQLiteKeyStore(path, hasher, ())) as reader,
        closing(sqlite_key_store.SQLiteKeyStore(path, hasher, ())) as writer,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        key = writer.issue(ALICE, Role.USER)
        result = pool.submit(reader.resolve, key)
        try:
            assert hasher.started.wait(5)
            writer.revoke(fingerprint(key))
        finally:
            hasher.release.set()
        assert result.result(timeout=5) is None


@pytest.mark.parametrize("registered", [False, True])
def test_conflicting_role_issuance_is_serialized(tmp_path, registered):
    path = str(tmp_path / "keys.db")
    start = Barrier(2, timeout=5)

    def issue(store, role):
        start.wait()
        try:
            return store.issue(ALICE, role)
        except ValidationError:
            return None

    with (
        closing(sqlite_key_store.SQLiteKeyStore(path, _GatedHasher(), ())) as first,
        closing(sqlite_key_store.SQLiteKeyStore(path, _GatedHasher(), ())) as second,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        if registered:
            first.register_principal(ALICE, Role.ADMIN)
        user = pool.submit(issue, first, Role.USER)
        admin = pool.submit(issue, second, Role.ADMIN)
        results = [user.result(timeout=10), admin.result(timeout=10)]
        assert results.count(None) == 1
        expected = Role.ADMIN if results[1] else Role.USER
        if registered:
            assert expected is Role.ADMIN
        assert first.get_role(ALICE) is expected
        assert [row["role"] for row in second.list_credentials()] == [expected]
