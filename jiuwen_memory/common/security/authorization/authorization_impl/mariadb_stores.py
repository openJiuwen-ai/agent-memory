# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Transactional MariaDB grant and delegation stores."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import UTC, datetime

from jiuwen_memory.common.errors import BackendError
from jiuwen_memory.common.security._mariadb_state import MariaDBState, mariadb_at_rest_locations
from jiuwen_memory.common.security.authorization._stored_scope import stored_scope
from jiuwen_memory.common.security.authorization.store import (
    DelegationStore,
    DelegationStoreProducer,
    GrantStore,
    GrantStoreProducer,
)
from jiuwen_memory.common.security.types import Action, Delegation, Grant
from jiuwen_memory.common.time_utils import as_utc
from jiuwen_memory.common.type_def.scope import Scope

_GRANTS = """
CREATE TABLE IF NOT EXISTS jw_gov_grants (
    grant_id VARCHAR(512) NOT NULL PRIMARY KEY,
    grantor_org LONGTEXT NOT NULL,
    grantee_org LONGTEXT NOT NULL,
    grantor_scope LONGTEXT NOT NULL,
    grantee_scope LONGTEXT NOT NULL,
    actions TEXT NOT NULL,
    expires_at DATETIME(6) NULL,
    revoked_at DATETIME(6) NULL,
    KEY active_grants (grantee_org(80), grantor_org(80), revoked_at, expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin
"""
_DELEGATIONS = """
CREATE TABLE IF NOT EXISTS jw_gov_delegations (
    delegation_id VARCHAR(512) NOT NULL PRIMARY KEY,
    details LONGTEXT NOT NULL,
    revoked_at DATETIME(6) NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin
"""
_INSERT_GRANT = """
INSERT INTO jw_gov_grants
    (grant_id, grantor_org, grantee_org, grantor_scope, grantee_scope, actions, expires_at,
     revoked_at)
VALUES (%(grant_id)s, %(grantor_org)s, %(grantee_org)s, %(grantor_scope)s, %(grantee_scope)s,
        %(actions)s, %(expires_at)s, %(revoked_at)s)
"""
# Read the original tombstone for every assignment, including on servers evaluating
# assignments left-to-right. A replay must never change a revoked record.
_UPDATE_LIVE_GRANT = """
ON DUPLICATE KEY UPDATE
    grantor_org=IF(revoked_at IS NULL, VALUES(grantor_org), grantor_org),
    grantee_org=IF(revoked_at IS NULL, VALUES(grantee_org), grantee_org),
    grantor_scope=IF(revoked_at IS NULL, VALUES(grantor_scope), grantor_scope),
    grantee_scope=IF(revoked_at IS NULL, VALUES(grantee_scope), grantee_scope),
    actions=IF(revoked_at IS NULL, VALUES(actions), actions),
    expires_at=IF(revoked_at IS NULL, VALUES(expires_at), expires_at),
    revoked_at=COALESCE(revoked_at, VALUES(revoked_at))
"""


def _utc_value(value: datetime | None) -> datetime | None:
    return as_utc(value).replace(tzinfo=None) if value is not None else None


def _check_id(value: str) -> None:
    # Refuse truncation even when a deployment uses a permissive SQL mode.
    if len(value) > 512:
        raise BackendError("MariaDB governance record ID exceeds 512 characters")


def _grant_values(grant: Grant) -> dict[str, str | datetime | None]:
    _check_id(grant.grant_id)
    return {
        "grant_id": grant.grant_id,
        "grantor_org": grant.grantor.org,
        "grantee_org": grant.grantee.org,
        "grantor_scope": json.dumps(asdict(grant.grantor)),
        "grantee_scope": json.dumps(asdict(grant.grantee)),
        "actions": ",".join(sorted(action.value for action in grant.actions)),
        "expires_at": _utc_value(grant.expires_at),
        "revoked_at": _utc_value(datetime.now(UTC)) if grant.revoked else None,
    }


def _grant(row: dict) -> Grant:
    # Ignore action names unknown to this release, just like the SQLite store.
    names = row["actions"].split(",")
    return Grant(
        grant_id=row["grant_id"],
        grantor=stored_scope(json.loads(row["grantor_scope"])),
        grantee=stored_scope(json.loads(row["grantee_scope"])),
        actions=frozenset(action for action in Action if action.value in names),
        expires_at=as_utc(row["expires_at"]) if row["expires_at"] is not None else None,
        revoked=row["revoked_at"] is not None,
    )


class MariaDBGrantStore(GrantStore):
    def __init__(self, state: MariaDBState) -> None:
        self._state = state
        state.initialize(_GRANTS)
        state.require_primary_key("jw_gov_grants", "grant_id")

    def health(self) -> None:
        self._state.health()

    def add(self, grant: Grant) -> None:
        with self._state.transaction() as cursor:
            cursor.execute(_INSERT_GRANT + _UPDATE_LIVE_GRANT, _grant_values(grant))

    def create_grant(self, grant: Grant) -> None:
        # The upsert takes an exclusive lock on the ID in both branches. Inspect the
        # winning record without ever replacing it, including after an ambiguous commit.
        with self._state.transaction() as cursor:
            cursor.execute(
                _INSERT_GRANT + "ON DUPLICATE KEY UPDATE grant_id=grant_id",
                _grant_values(grant),
            )
            cursor.execute(
                "SELECT * FROM jw_gov_grants WHERE grant_id=%s FOR UPDATE", (grant.grant_id,)
            )
            existing = _grant(cursor.fetchone())
            if grant.expires_at is not None:
                grant = replace(grant, expires_at=as_utc(grant.expires_at))
            if existing != grant:
                raise BackendError("grant creation ID conflict; existing record unchanged")

    def get_grant(self, grant_id: str) -> Grant | None:
        with self._state.transaction() as cursor:
            cursor.execute("SELECT * FROM jw_gov_grants WHERE grant_id=%s", (grant_id,))
            row = cursor.fetchone()
        return _grant(row) if row is not None else None

    def revoke_if_grantor(self, grant_id: str, expected_grantor: Scope) -> None:
        with self._state.transaction() as cursor:
            cursor.execute(
                "SELECT grantor_scope FROM jw_gov_grants WHERE grant_id=%s FOR UPDATE",
                (grant_id,),
            )
            row = cursor.fetchone()
            if row is None:
                return
            if stored_scope(json.loads(row["grantor_scope"])) != expected_grantor:
                raise BackendError("grant changed during revocation; retry required")
            self._mark_revoked(cursor, grant_id)

    @staticmethod
    def _mark_revoked(cursor, grant_id: str) -> None:
        cursor.execute(
            "UPDATE jw_gov_grants SET revoked_at=UTC_TIMESTAMP(6) "
            "WHERE grant_id=%s AND revoked_at IS NULL",
            (grant_id,),
        )

    def revoke(self, grant_id: str) -> None:
        with self._state.transaction() as cursor:
            self._mark_revoked(cursor, grant_id)

    def find_active(
        self, *, grantee: Scope, grantor_org: str, action: Action, now: datetime
    ) -> list[Grant]:
        with self._state.transaction() as cursor:
            cursor.execute(
                "SELECT * FROM jw_gov_grants WHERE grantee_org=%s AND grantor_org=%s "
                "AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > %s) "
                "AND FIND_IN_SET(%s, actions) > 0",
                (grantee.org, grantor_org, _utc_value(now), action.value),
            )
            return [_grant(row) for row in cursor.fetchall()]


class MariaDBDelegationStore(DelegationStore):
    def __init__(self, state: MariaDBState) -> None:
        self._state = state
        state.initialize(_DELEGATIONS)
        state.require_primary_key("jw_gov_delegations", "delegation_id")

    def health(self) -> None:
        self._state.health()

    def add(self, delegation: Delegation) -> None:
        _check_id(delegation.delegation_id)
        details = {
            "delegator": asdict(delegation.delegator),
            "delegate": asdict(delegation.delegate),
            "actions": sorted(action.value for action in delegation.actions),
            "expires_at": as_utc(delegation.expires_at).isoformat(),
            "not_before": as_utc(delegation.not_before).isoformat()
            if delegation.not_before
            else None,
            "allowed_spaces": sorted(delegation.allowed_spaces),
            "bound_credential_id": delegation.bound_credential_id,
            "bound_session": delegation.bound_session,
        }
        with self._state.transaction() as cursor:
            cursor.execute(
                "INSERT INTO jw_gov_delegations (delegation_id, details, revoked_at) "
                "VALUES (%s, %s, %s) ON DUPLICATE KEY UPDATE "
                "details=IF(revoked_at IS NULL, VALUES(details), details), "
                "revoked_at=COALESCE(revoked_at, VALUES(revoked_at))",
                (
                    delegation.delegation_id,
                    json.dumps(details),
                    _utc_value(datetime.now(UTC)) if delegation.revoked else None,
                ),
            )

    def revoke(self, delegation_id: str) -> None:
        with self._state.transaction() as cursor:
            cursor.execute(
                "UPDATE jw_gov_delegations SET revoked_at=UTC_TIMESTAMP(6) "
                "WHERE delegation_id=%s AND revoked_at IS NULL",
                (delegation_id,),
            )

    def get(self, delegation_id: str) -> Delegation | None:
        if not delegation_id:
            return None
        with self._state.transaction() as cursor:
            cursor.execute(
                "SELECT details, revoked_at FROM jw_gov_delegations WHERE delegation_id=%s",
                (delegation_id,),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        details = json.loads(row["details"])
        for name in ("actions", "allowed_spaces"):
            if not isinstance(details[name], list) or any(
                not isinstance(item, str) for item in details[name]
            ):
                raise BackendError(f"invalid stored delegation {name}")
        for name in ("bound_credential_id", "bound_session"):
            if not isinstance(details[name], str):
                raise BackendError(f"invalid stored delegation {name}")
        return Delegation(
            delegation_id=delegation_id,
            delegator=stored_scope(details["delegator"]),
            delegate=stored_scope(details["delegate"]),
            actions=frozenset(action for action in Action if action.value in details["actions"]),
            expires_at=datetime.fromisoformat(details["expires_at"]),
            not_before=datetime.fromisoformat(details["not_before"])
            if details["not_before"]
            else None,
            allowed_spaces=frozenset(details["allowed_spaces"]),
            bound_credential_id=details["bound_credential_id"],
            bound_session=details["bound_session"],
            revoked=row["revoked_at"] is not None,
        )


@GrantStoreProducer.register(
    "mariadb", config_inspectors={"at_rest_locations": mariadb_at_rest_locations}
)
def _build_grant_store(config) -> MariaDBGrantStore:
    return MariaDBGrantStore(MariaDBState.from_config(config, "grant_store"))


@DelegationStoreProducer.register(
    "mariadb", config_inspectors={"at_rest_locations": mariadb_at_rest_locations}
)
def _build_delegation_store(config) -> MariaDBDelegationStore:
    return MariaDBDelegationStore(MariaDBState.from_config(config, "delegation_store"))
