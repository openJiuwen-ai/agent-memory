# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Private entry point for the single-instance Compose credential tool."""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime

from jiuwen_memory.api._credential_config import credential_components
from jiuwen_memory.api.memory_api_impl.assembly import _deployment_flags, _merge_kernel_config
from jiuwen_memory.common.audit.audit_impl.sqlite_audit_logger import SqliteAuditLogger
from jiuwen_memory.common.audit.base import AuditProducer
from jiuwen_memory.common.audit.protected_audit_logger import ProtectedAuditLogger
from jiuwen_memory.common.bootstrap import register_plugins
from jiuwen_memory.common.errors import AuthenticationError, ValidationError
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.security.basic_sec._assembly_lifecycle import _assembly_lifecycle
from jiuwen_memory.common.security.basic_sec._private_sqlite import credential_lease
from jiuwen_memory.common.security.basic_sec.authentication.authentication_impl import (
    api_key_authenticator,
    sqlite_key_store,
)
from jiuwen_memory.common.security.basic_sec.authentication.base import AuthProducer
from jiuwen_memory.common.security.basic_sec.authentication.key_store import (
    fingerprint,
    generate_api_key,
    validate_principal_registration,
)
from jiuwen_memory.common.security.basic_sec.capabilities import SecurityResourceOwner
from jiuwen_memory.common.security.basic_sec.runtime import (
    _optional_audit_integrity,
    _optional_cryptography,
)
from jiuwen_memory.common.security.basic_sec.types import Credentials, Role
from jiuwen_memory.common.security.storage_sec.audit_integrity.base import AuditIntegrityStatus
from jiuwen_memory.common.security.storage_sec.cryptography.base import CryptographyProducer
from jiuwen_memory.common.type_def import AuditEvent, Scope
from jiuwen_memory.config import Config
from jiuwen_memory.config.context import ComponentConfig
from jiuwen_memory.config.defaults import default_context
from jiuwen_memory.config.encryption import EncryptionPolicy, _validate_at_rest_declaration


class MaintenanceExit(Exception):
    """Redacted process error that may carry the fingerprint needed for reconciliation."""

    def __init__(self, status: str, key_fp: str = "") -> None:
        self.report = {"status": status, **({"key_fp": key_fp} if key_fp else {})}
        super().__init__(status)


@contextmanager
def _ports(memory_api):
    register_plugins()
    config = Config.from_dict(memory_api)
    ctx = _merge_kernel_config(
        default_context(), config.context(known_top_names=Factory.known_top_names())
    )
    deployment = _deployment_flags(ctx)
    selected = credential_components(ctx)
    if deployment.get("multi_instance", False) is not False or selected is None:
        raise ValidationError("maintenance requires a single instance with a shared SQLite issuer")
    security, path = selected
    audit_spec = ctx.lookup("audit", "default")
    audit_path = audit_spec.params.get("db_path")
    if (
        audit_spec.target != "sqlite" or audit_spec.new_instance
        or audit_path in (None, "", ":memory:")
    ):
        raise ValidationError("maintenance requires a shared, persistent SQLite audit")
    with credential_lease(path, initialize=False):
        with _assembly_lifecycle(ctx) as lifecycle:
            _validate_at_rest_declaration(
                "audit", ComponentConfig(audit_spec.params, ctx, audit_spec.target, "default")
            )
            audit_store = AuditProducer.build_named("default", ctx)
            if not isinstance(audit_store, SqliteAuditLogger):
                raise ValidationError("maintenance requires SQLite audit")
            integrity = _optional_audit_integrity(security)
            if integrity is None and ctx.namespaces.get("audit_integrity"):
                raise ValidationError("configured audit integrity must be referenced")
            audit_store.require_mode(chained=integrity is not None)
            audit = (
                ProtectedAuditLogger(integrity, audit_store)
                if integrity is not None
                else audit_store
            )
            crypto = _optional_cryptography(security)
            if crypto is not None:
                crypto.health()
            encryption = EncryptionPolicy.from_context(ctx)
            storage_crypto = None
            if encryption.enabled:
                storage_crypto = CryptographyProducer.build_named(encryption.cryptography, ctx)
                if storage_crypto is not crypto:
                    storage_crypto.health()
            authenticator = AuthProducer.dep(security, "authenticator")
            if not isinstance(authenticator, api_key_authenticator.ApiKeyAuthenticator):
                raise ValidationError("maintenance requires the built-in API-key authenticator")
            store = authenticator.key_store
            if not isinstance(store, sqlite_key_store.SQLiteKeyStore):
                raise ValidationError("maintenance requires the built-in SQLite credential store")
            authenticator.health()
            owner = SecurityResourceOwner(
                (authenticator, audit_store, integrity, crypto, storage_crypto)
            )
            lifecycle.bind(owner)
        try:
            yield authenticator, store, audit, integrity, audit_store, security
        finally:
            owner.close()


def _run(memory_api, args, root: str) -> dict:
    with _ports(memory_api) as (authenticator, store, audit, integrity, audit_store, security):
        if integrity is not None:
            integrity.health()
            head = audit_store.read_head()
            key = integrity.active_key_ref()
            if head.sequence and (head.key_id, head.key_epoch) != (key.key_id, key.epoch):
                raise MaintenanceExit("audit_key_epoch_mismatch")
            if integrity.verify().status is not AuditIntegrityStatus.CLEAN:
                raise MaintenanceExit("audit_integrity_failed")
        try:
            auth = authenticator.authenticate(Credentials(api_key=root))
        except AuthenticationError:
            auth = None
        subject = Scope(org=args.org, user=args.user or "", agent=args.agent or "") if (
            args.operation != "revoke"
        ) else Scope()
        if args.operation == "issue":
            subject.space, subject.session = args.space, args.session
        # The serving authenticator refuses ROOT credentials explicitly bound to a delegation.
        # Use that same ceiling without loading or creating delegation records in this process.
        delegation_bindings = security.get("delegation_bindings") or {}
        allowed = (
            auth is not None and auth.role is Role.ROOT
            and auth.credential_id not in delegation_bindings
            and getattr(args, "role", None) != "root"
        )
        details = {"request_id": uuid.uuid4().hex}
        if args.operation == "issue":
            details["target_role"] = args.role
        action = {"issue": "issue_key", "list": "list_keys", "revoke": "revoke_key"}[args.operation]
        key_fp = getattr(args, "key_fp", "")
        if args.operation == "revoke" and not re.fullmatch(r"[0-9a-f]{64}", key_fp):
            key_fp = ""
        actor = auth.actor if auth is not None else Scope()
        try:
            audit.record(AuditEvent(
                actor=actor, target=subject if allowed else Scope(), action=action,
                target_id=key_fp, occurred_at=datetime.now(UTC), layer="security",
                decision="allow" if allowed else "deny",
                detail={**details, "phase": "authorization",
                        "credential_id": auth.credential_id if auth is not None else ""},
            ))
        except Exception:
            raise MaintenanceExit("authorization_audit_failed") from None
        if not allowed:
            raise MaintenanceExit("permission_denied")

        failure = None
        try:
            if args.operation == "issue":
                key = generate_api_key()
                key_fp = fingerprint(key)
                store.persist_issued_key(subject, Role(args.role), key)
                result = {"key": key, "key_fp": key_fp}
            elif args.operation == "list":
                validate_principal_registration(subject, Role.USER)
                result = {"keys": store.list_credentials(subject)}
            elif not key_fp:
                failure = MaintenanceExit("invalid_key_fingerprint")
            else:
                store.revoke(key_fp)
                result = {"key_fp": key_fp, "revoked": store.is_revoked(key_fp)}
        except ValidationError:
            failure = MaintenanceExit("invalid_credential_operation")
        except Exception:
            failure = MaintenanceExit(
                "commit_status_unknown" if key_fp else "credential_read_failed", key_fp,
            )

        try:
            audit.record(AuditEvent(
                actor=actor, target=subject, action=action, target_id=key_fp,
                occurred_at=datetime.now(UTC), layer="security", decision="allow",
                detail={**details, "phase": "outcome",
                        "status": failure.report["status"] if failure else "completed"},
            ))
        except Exception:
            if failure:
                # Preserve the reconciliation fingerprint even if both stores fail.
                failure.report["outcome_audit_failed"] = True
                raise failure from None
            status = {
                "issue": "committed_audit_outcome_failed_needs_revoke",
                "list": "enumeration_audit_outcome_failed",
                "revoke": "revoked_audit_outcome_failed" if result.get("revoked") else
                          "key_absent_audit_outcome_failed",
            }[args.operation]
            raise MaintenanceExit(status, key_fp) from None
        if failure:
            raise failure
        return result


def main(argv: list[str] | None = None) -> int:
    # Config, authentication and extension failures may contain third-party diagnostics. Only
    # explicit, redacted reports cross this process boundary.
    logging.disable(logging.CRITICAL)
    from jiuwen_memory_entry.core.config_loader import load_layer
    from jiuwen_memory_entry.core.profiles import OFFLINE, load_config

    parser = argparse.ArgumentParser(prog="credential-maintenance")
    parser.add_argument("--config", action="append", required=True)
    ops = parser.add_subparsers(dest="operation", required=True)
    for name in ("issue", "list"):
        sub = ops.add_parser(name)
        sub.add_argument("--org", required=True)
        target = sub.add_mutually_exclusive_group(required=True)
        target.add_argument("--user")
        target.add_argument("--agent")
        if name == "issue":
            sub.add_argument("--role", choices=("user", "admin", "root"), required=True)
            sub.add_argument("--space", default="")
            sub.add_argument("--session", default="")
    ops.add_parser("revoke").add_argument("key_fp")
    args = parser.parse_args(argv)
    root = sys.stdin.readline().rstrip("\r\n")
    try:
        config = load_config([OFFLINE, *(load_layer(path) for path in args.config)])
        result = _run(config.settings.get("memory_api"), args, root)
    except MaintenanceExit as exc:
        json.dump(exc.report, sys.stderr)
        return 1
    except Exception as exc:
        json.dump({
            "status": "maintenance_unavailable", "error_type": type(exc).__name__,
        }, sys.stderr)
        return 1
    json.dump(result, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
