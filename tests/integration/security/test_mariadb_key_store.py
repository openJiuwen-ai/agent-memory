# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MariaDB principal-key contract on distinct connections and factory instances."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier
from uuid import uuid4

import pytest

from jiuwen_memory.common.errors import BackendError, PermissionDeniedError, ValidationError
from jiuwen_memory.common.security.authentication.key_store import KeyStoreProducer, fingerprint
from jiuwen_memory.common.security.bootstrap import register_security
from jiuwen_memory.common.security.types import Role
from jiuwen_memory.common.type_def.scope import Scope
from jiuwen_memory.config.context import AssemblyContext

pytestmark = pytest.mark.integration


@pytest.fixture
def stores(mariadb_governance_dsn):
    register_security()
    return [
        KeyStoreProducer.build("mariadb", {"dsn": mariadb_governance_dsn}, AssemblyContext())
        for _ in range(2)
    ]


def test_bound_keys_and_roles_are_persistent(stores):
    issuer, peer = stores
    actor = Scope(org=uuid4().hex, user="用户", space="a,b", session="session")
    registered = Scope(org=actor.org, user=actor.user)
    key = issuer.issue(actor, Role.USER)
    key_fp = fingerprint(key)
    peer.health()
    auth = peer.resolve(key)
    assert auth is not None and auth.actor == actor
    assert auth.role is Role.USER and auth.credential_id == key_fp
    assert peer.get_role(registered) is Role.USER
    (row,) = [item for item in peer.list_credentials() if item["key_fp"] == key_fp]
    assert set(row) == {"key_fp", "actor", "role", "revoked", "created_at"}
    assert row["actor"] == {"org": actor.org, "user": "用户", "agent": ""}
    assert row["role"] is Role.USER and row["revoked"] is False and row["created_at"]
    with pytest.raises(ValidationError):
        peer.issue(registered, Role.ADMIN)

    peer.revoke(key_fp)
    peer.revoke(key_fp)
    assert issuer.is_revoked(key_fp) and issuer.resolve(key) is None
    assert issuer.get_role(registered) is None
    peer.register_principal(registered, Role.ADMIN)
    peer.register_principal(registered, Role.ADMIN)
    admin_key = issuer.issue(actor, Role.ADMIN)
    issuer.revoke(fingerprint(admin_key))
    assert peer.get_role(registered) is Role.ADMIN
    with pytest.raises(ValidationError):
        issuer.register_principal(registered, Role.USER)
    with pytest.raises(PermissionDeniedError):
        issuer.issue(registered, Role.ROOT)


def test_concurrent_first_issuance_and_registration_choose_one_role(stores, monkeypatch):
    from jiuwen_memory.common.security._mariadb_state import MariaDBState

    actor = Scope(org=uuid4().hex, agent="agent")
    barrier = Barrier(2)
    transaction = MariaDBState.transaction

    @contextmanager
    def open_together(state):
        with transaction(state) as cursor:
            barrier.wait(timeout=15)
            yield cursor

    def attempt(action, role):
        try:
            action(actor, role)
        except ValidationError:
            return None
        return role

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as executor:
        patch.setattr(MariaDBState, "transaction", open_together)
        issue = executor.submit(attempt, stores[0].issue, Role.USER)
        register = executor.submit(attempt, stores[1].register_principal, Role.ADMIN)
        results = [issue.result(timeout=30), register.result(timeout=30)]
    assert results.count(None) == 1
    assert stores[0].get_role(actor) is next(role for role in results if role is not None)


def test_revocation_during_password_verification_is_observed(stores, monkeypatch):
    issuer, peer = stores
    key = issuer.issue(Scope(org=uuid4().hex, user="alice"), Role.USER)
    from argon2 import PasswordHasher

    verify = PasswordHasher.verify

    def revoke_after_verify(hasher, stored_hash, provided):
        valid = verify(hasher, stored_hash, provided)
        peer.revoke(fingerprint(key))
        return valid

    monkeypatch.setattr(PasswordHasher, "verify", revoke_after_verify)
    assert issuer.resolve(key) is None


@pytest.mark.parametrize("malformed", ["principals", "api_keys"])
def test_rejects_preexisting_table_without_expected_primary_key(mariadb_governance_dsn, malformed):
    from jiuwen_memory.common.security._mariadb_state import MariaDBState
    from jiuwen_memory.common.security.authentication.authentication_impl.mariadb_key_store import (
        _KEYS,
        _PRINCIPALS,
    )

    state = MariaDBState(mariadb_governance_dsn)
    # A unique secondary index satisfies the foreign key but is not the declared PK.
    principals = (
        _PRINCIPALS.replace("PRIMARY KEY", "UNIQUE") if malformed == "principals" else _PRINCIPALS
    )
    keys = _KEYS.replace("PRIMARY KEY", "UNIQUE") if malformed == "api_keys" else _KEYS
    state.initialize(principals, keys)
    with pytest.raises(BackendError, match="incompatible primary key"):
        KeyStoreProducer.build("mariadb", {"dsn": mariadb_governance_dsn}, AssemblyContext())


@pytest.mark.parametrize(
    ("table", "column", "damaged"),
    [
        ("jw_gov_api_keys", "bindings_json", '{"space":"room"}'),
        ("jw_gov_api_keys", "bindings_json", '{"session":"chat"}'),
        ("jw_gov_api_keys", "bindings_json", '{"space":"room","session":42}'),
        ("jw_gov_api_keys", "bindings_json", '{"space":"room","session":" chat "}'),
        ("jw_gov_api_keys", "bindings_json", '{"space":"room","session":"chat","extra":""}'),
        ("jw_gov_api_keys", "bindings_json", '{"space":"room","session":"chat","session":""}'),
        ("jw_gov_api_keys", "bindings_json", '["room","chat"]'),
        ("jw_gov_api_keys", "bindings_json", "{"),
        ("jw_gov_principals", "identity_json", '{"org":"demo","user":"alice"}'),
        ("jw_gov_principals", "identity_json", '{"org":"demo","user":"alice","agent":"bot"}'),
        ("jw_gov_principals", "identity_json", '{"org":"demo","user":"bob","agent":""}'),
        ("jw_gov_api_keys", "key_fp", "malformed"),
    ],
)
def test_damaged_credentials_fail_closed(stores, mariadb_governance_dsn, table, column, damaged):
    from jiuwen_memory.common.security._mariadb_state import MariaDBState

    issuer, peer = stores
    key = issuer.issue(Scope(org="demo", user="alice", space="room", session="chat"), Role.USER)
    with MariaDBState(mariadb_governance_dsn).transaction() as cursor:
        # The fixture database contains just this credential and its principal.
        cursor.execute(f"UPDATE {table} SET {column}=%s", (damaged,))

    with pytest.raises(BackendError):
        peer.resolve(key)
    with pytest.raises(BackendError):
        peer.list_credentials()


def test_verified_plaintext_must_match_credential_fingerprint(stores, mariadb_governance_dsn):
    from jiuwen_memory.common.security._mariadb_state import MariaDBState

    issuer, peer = stores
    key = issuer.issue(Scope(org="demo", user="alice"), Role.USER)
    other_fp = fingerprint("different-key")
    with MariaDBState(mariadb_governance_dsn).transaction() as cursor:
        cursor.execute("UPDATE jw_gov_api_keys SET key_fp=%s", (other_fp,))
    with pytest.raises(BackendError):
        peer.resolve(key)
