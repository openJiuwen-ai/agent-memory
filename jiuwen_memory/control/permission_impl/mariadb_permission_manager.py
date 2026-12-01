# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MariaDB state for the legacy PermissionManager interface."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict

from jiuwen_memory.common.security._mariadb_state import MariaDBState, mariadb_at_rest_locations
from jiuwen_memory.common.security.authorization._stored_scope import stored_scope
from jiuwen_memory.common.time_utils import as_utc
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.control.base import ControlOperatorType
from jiuwen_memory.control.permission import PermissionManager, PermissionProducer
from jiuwen_memory.control.types import Action, Grant, PermissionContext

from .sqlite_permission_manager import scope_covers

_PERMISSIONS = """
CREATE TABLE IF NOT EXISTS jw_gov_permissions (
    permission_key BINARY(32) NOT NULL PRIMARY KEY,
    grantor_org LONGTEXT NOT NULL,
    grantee_org LONGTEXT NOT NULL,
    grantor_scope LONGTEXT NOT NULL,
    grantee_scope LONGTEXT NOT NULL,
    action_name VARCHAR(80) NOT NULL,
    expires_at DATETIME(6) NULL,
    revoked_at DATETIME(6) NULL,
    KEY active_permissions (grantee_org(80), grantor_org(80), action_name, revoked_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin
"""


def _scope(scope: Scope) -> str:
    return json.dumps(asdict(scope), sort_keys=True, separators=(",", ":"))


def _permission_key(grantor: str, grantee: str, action: Action) -> bytes:
    # JSON strings escape embedded NULs. Each grantor/grantee/action tuple has
    # one stable key for locking across processes and across grant/revoke calls.
    value = "\x00".join((grantor, grantee, action.value))
    return hashlib.sha256(value.encode("utf-8")).digest()


class MariaDBPermissionManager(PermissionManager):
    def __init__(self, state: MariaDBState) -> None:
        self._state = state
        state.initialize(_PERMISSIONS)
        state.require_primary_key("jw_gov_permissions", "permission_key")

    def operator_type(self) -> ControlOperatorType:
        return ControlOperatorType.PERMISSION

    def health(self) -> None:
        self._state.health()

    def grant(self, grant: Grant) -> None:
        grantor, grantee = _scope(grant.grantor), _scope(grant.grantee)
        expires_at = as_utc(grant.expires_at).replace(tzinfo=None) if grant.expires_at else None
        with self._state.transaction() as cursor:
            # Stable lock order for grants with overlapping action sets.
            for action in sorted(grant.actions, key=lambda item: item.value):
                cursor.execute(
                    "INSERT INTO jw_gov_permissions "
                    "(permission_key, grantor_org, grantee_org, grantor_scope, grantee_scope, "
                    "action_name, expires_at) VALUES (%s, %s, %s, %s, %s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE expires_at=IF("
                    "revoked_at IS NOT NULL OR expires_at <= UTC_TIMESTAMP(6), "
                    "VALUES(expires_at), expires_at), revoked_at=NULL",
                    (
                        _permission_key(grantor, grantee, action),
                        grant.grantor.org,
                        grant.grantee.org,
                        grantor,
                        grantee,
                        action.value,
                        expires_at,
                    ),
                )

    def revoke(self, grant: Grant) -> None:
        grantor, grantee = _scope(grant.grantor), _scope(grant.grantee)
        with self._state.transaction() as cursor:
            for action in sorted(grant.actions, key=lambda item: item.value):
                cursor.execute(
                    "UPDATE jw_gov_permissions SET revoked_at=UTC_TIMESTAMP(6) "
                    "WHERE permission_key=%s AND revoked_at IS NULL",
                    (_permission_key(grantor, grantee, action),),
                )

    def check(
        self, actor: Scope, target: Scope, action: Action, context: PermissionContext | None = None
    ) -> bool:
        if scope_covers(actor, target, context):
            return True
        if actor.org != target.org:
            return False
        return self.grant_matches(actor, target, action, context)

    def grant_matches(
        self, actor: Scope, target: Scope, action: Action, context: PermissionContext | None = None
    ) -> bool:
        with self._state.transaction() as cursor:
            cursor.execute(
                "SELECT grantor_scope, grantee_scope FROM jw_gov_permissions "
                "WHERE grantee_org=%s AND grantor_org=%s AND action_name=%s "
                "AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > UTC_TIMESTAMP(6))",
                (actor.org, target.org, action.value),
            )
            return any(
                scope_covers(stored_scope(json.loads(row["grantee_scope"])), actor, context)
                and scope_covers(stored_scope(json.loads(row["grantor_scope"])), target, context)
                for row in cursor.fetchall()
            )


@PermissionProducer.register(
    "mariadb", config_inspectors={"at_rest_locations": mariadb_at_rest_locations}
)
def _build(config) -> MariaDBPermissionManager:
    return MariaDBPermissionManager(MariaDBState.from_config(config, "permission"))
