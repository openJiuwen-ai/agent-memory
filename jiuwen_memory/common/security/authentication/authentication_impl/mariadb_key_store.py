# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MariaDB-backed principal roles and Argon2id API keys."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from jiuwen_memory.common.errors import BackendError, ValidationError
from jiuwen_memory.common.security._mariadb_state import MariaDBState, mariadb_at_rest_locations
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

_PRINCIPALS = """
CREATE TABLE IF NOT EXISTS jw_gov_principals (
    principal_id CHAR(64) NOT NULL PRIMARY KEY,
    identity_json LONGTEXT NOT NULL,
    registered_role VARCHAR(16) NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin
"""
_KEYS = """
CREATE TABLE IF NOT EXISTS jw_gov_api_keys (
    key_fp VARCHAR(64) NOT NULL PRIMARY KEY,
    key_prefix VARCHAR(8) NOT NULL,
    key_hash VARCHAR(255) NOT NULL,
    principal_id CHAR(64) NOT NULL,
    bindings_json LONGTEXT NOT NULL,
    issued_role VARCHAR(16) NOT NULL,
    revoked BOOLEAN NOT NULL DEFAULT 0,
    created_at VARCHAR(40) NOT NULL,
    INDEX (key_prefix, revoked),
    INDEX (principal_id, revoked),
    FOREIGN KEY (principal_id) REFERENCES jw_gov_principals(principal_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin
"""


def _identity(actor: Scope) -> tuple[str, str]:
    # The digest bounds the index size while the original fields retain arbitrary
    # lengths. Always compare the canonical identity after a digest lookup.
    identity = json.dumps(
        {"org": actor.org, "user": actor.user, "agent": actor.agent},
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(identity.encode()).hexdigest(), identity


def _stored_role(name: str) -> Role:
    role = Role.__members__.get(name)
    if role not in (Role.USER, Role.ADMIN):
        raise BackendError("invalid role in principal key store")
    return role


def _scope_fields(raw: str, required: set[str]) -> dict[str, str]:
    def decode(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs) or fields.keys() != required:
            raise ValueError("unexpected scope fields")
        return fields

    fields = json.loads(raw, object_pairs_hook=decode)
    if not isinstance(fields, dict):
        raise ValueError("expected a scope object")
    return fields


def _stored_credential(row) -> AuthContext:
    role = _stored_role(row["issued_role"])
    try:
        actor = Scope(
            **_scope_fields(row["identity_json"], {"org", "user", "agent"}),
            **_scope_fields(row["bindings_json"], {"space", "session"}),
        )
        validate_key_issuance(actor, role)
        principal_id, _ = _identity(actor)
    except (TypeError, ValueError, RecursionError, ValidationError):
        raise BackendError("invalid stored credential scope") from None
    if principal_id != row["principal_id"]:
        raise BackendError("principal registry identity mismatch")
    key_fp = row["key_fp"]
    if not isinstance(key_fp, str) or not re.fullmatch(r"[0-9a-f]{64}", key_fp):
        raise BackendError("invalid stored credential fingerprint")
    return AuthContext(actor=actor, role=role, credential_type="api_key", credential_id=key_fp)


def _get_role(cursor, principal_id: str, identity: str) -> Role | None:
    cursor.execute(
        "SELECT p.identity_json, COALESCE(p.registered_role, "
        "(SELECT k.issued_role FROM jw_gov_api_keys k WHERE k.principal_id=p.principal_id "
        " AND k.revoked=0 LIMIT 1)) AS effective_role "
        "FROM jw_gov_principals p WHERE p.principal_id=%s",
        (principal_id,),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    if row["identity_json"] != identity:
        raise BackendError("principal registry identity mismatch")
    return _stored_role(row["effective_role"]) if row["effective_role"] is not None else None


def _lock_role(cursor, principal_id: str, identity: str, role: Role) -> None:
    # Materialize and exclusively lock the principal even on its first write.
    # Writers for other principals can issue/register concurrently.
    cursor.execute(
        "INSERT INTO jw_gov_principals (principal_id,identity_json) VALUES (%s,%s) "
        "ON DUPLICATE KEY UPDATE principal_id=VALUES(principal_id)",
        (principal_id, identity),
    )
    existing = _get_role(cursor, principal_id, identity)
    if existing is not None and existing is not role:
        raise ValidationError("principal already has a different role")


class MariaDBKeyStore(PrincipalKeyStore):
    def __init__(
        self, state: MariaDBState, hasher: Any, mismatch_errors: tuple[type[BaseException], ...]
    ) -> None:
        self._state = state
        self._hasher = hasher
        self._mismatch_errors = mismatch_errors
        self._dummy_hash = hasher.hash("dummy-key-for-timing-pad")
        state.initialize(_PRINCIPALS, _KEYS)
        state.require_primary_key("jw_gov_principals", "principal_id")
        state.require_primary_key("jw_gov_api_keys", "key_fp")

    def _verify(self, stored_hash: str, provided: str) -> bool:
        try:
            return bool(self._hasher.verify(stored_hash, provided))
        except self._mismatch_errors:
            return False

    def register_principal(self, actor: Scope, role: Role) -> None:
        validate_principal_registration(actor, role)
        principal_id, identity = _identity(actor)
        with self._state.transaction() as cursor:
            _lock_role(cursor, principal_id, identity, role)
            cursor.execute(
                "UPDATE jw_gov_principals SET registered_role=%s WHERE principal_id=%s",
                (role.name, principal_id),
            )

    def issue(self, actor: Scope, role: Role) -> str:
        validate_key_issuance(actor, role)
        actor = replace(actor)
        principal_id, identity = _identity(actor)
        api_key = generate_api_key()
        key_hash = self._hasher.hash(api_key)
        bindings = json.dumps({"space": actor.space, "session": actor.session}, ensure_ascii=False)
        with self._state.transaction() as cursor:
            _lock_role(cursor, principal_id, identity, role)
            cursor.execute(
                "INSERT INTO jw_gov_api_keys "
                "(key_fp,key_prefix,key_hash,principal_id,bindings_json,issued_role,created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (
                    fingerprint(api_key),
                    key_prefix(api_key),
                    key_hash,
                    principal_id,
                    bindings,
                    role.name,
                    datetime.now(UTC).isoformat(),
                ),
            )
        return api_key

    def resolve(self, api_key: str) -> AuthContext | None:
        with self._state.transaction() as cursor:
            cursor.execute(
                "SELECT key_fp,key_hash FROM jw_gov_api_keys WHERE key_prefix=%s AND revoked=0",
                (key_prefix(api_key),),
            )
            candidates = cursor.fetchall()
        if not candidates:
            self._verify(self._dummy_hash, api_key)
        for candidate in candidates:
            if self._verify(candidate["key_hash"], api_key):
                if candidate["key_fp"] != fingerprint(api_key):
                    raise BackendError("credential fingerprint does not match verified key")
                # A revocation committed while Argon2 ran must be visible here.
                with self._state.transaction() as cursor:
                    cursor.execute(
                        "SELECT k.key_fp,k.principal_id,p.identity_json,"
                        "k.bindings_json,k.issued_role "
                        "FROM jw_gov_api_keys k JOIN jw_gov_principals p "
                        "ON p.principal_id=k.principal_id WHERE k.key_fp=%s AND k.revoked=0",
                        (candidate["key_fp"],),
                    )
                    row = cursor.fetchone()
                if row is not None:
                    return _stored_credential(row)
        return None

    def revoke(self, key_fp: str) -> None:
        with self._state.transaction() as cursor:
            cursor.execute("UPDATE jw_gov_api_keys SET revoked=1 WHERE key_fp=%s", (key_fp,))

    def is_revoked(self, credential_id: str) -> bool:
        with self._state.transaction() as cursor:
            cursor.execute("SELECT revoked FROM jw_gov_api_keys WHERE key_fp=%s", (credential_id,))
            row = cursor.fetchone()
        return row is not None and bool(row["revoked"])

    def get_role(self, actor: Scope) -> Role | None:
        with self._state.transaction() as cursor:
            return _get_role(cursor, *_identity(actor))

    def list_credentials(self) -> list[dict[str, Any]]:
        with self._state.transaction() as cursor:
            cursor.execute(
                "SELECT k.key_fp,k.principal_id,p.identity_json,k.bindings_json,k.issued_role, "
                "k.revoked,k.created_at "
                "FROM jw_gov_api_keys k JOIN jw_gov_principals p ON p.principal_id=k.principal_id "
                "ORDER BY k.created_at,k.key_fp"
            )
            credentials = []
            for row in cursor.fetchall():
                auth = _stored_credential(row)
                credentials.append(
                    {
                        "key_fp": auth.credential_id,
                        "actor": {
                            "org": auth.actor.org,
                            "user": auth.actor.user,
                            "agent": auth.actor.agent,
                        },
                        "role": auth.role,
                        "revoked": bool(row["revoked"]),
                        "created_at": row["created_at"],
                    }
                )
            return credentials

    def health(self) -> None:
        with self._state.transaction() as cursor:
            cursor.execute(
                "SELECT k.key_fp FROM jw_gov_api_keys k JOIN jw_gov_principals p "
                "ON p.principal_id=k.principal_id LIMIT 1"
            )
            cursor.fetchone()


@KeyStoreProducer.register(
    "mariadb", config_inspectors={"at_rest_locations": mariadb_at_rest_locations}
)
def _build(config):
    hasher, mismatch_errors = build_hasher("mariadb")
    return MariaDBKeyStore(MariaDBState.from_config(config, "key_store"), hasher, mismatch_errors)
