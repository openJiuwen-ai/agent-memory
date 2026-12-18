# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Provision EE tenant keys locally before AgentServer receives its first session."""

import hashlib
import json
import logging
import os
import re
import socketserver
import sys
import threading
from dataclasses import replace
from pathlib import Path
from tempfile import NamedTemporaryFile

from jiuwen_memory.api import Scope, Surface, new_request_context
from jiuwen_memory.api.collective import COLLECTIVE_MANAGEMENT_OPERATIONS
from jiuwen_memory.common.errors import PermissionDeniedError
from jiuwen_memory.common.security.authentication.authentication_impl.memory_key_store import (
    InMemoryKeyStore,
)
from jiuwen_memory.common.security.authentication.key_store import fingerprint
from jiuwen_memory.common.security.types import RequestSecurityContext, Role
from jiuwen_memory_entry.http_server.__main__ import OFFLINE, HttpServer, load_config, load_layer

ROOT = Path("/run/memory-keys")
KEYS = ROOT / "tenants"
REGISTRY = ROOT / "registry"
SOCKET = ROOT / "issuer/issue.sock"


def tenant_scope(parts: list[str]) -> Scope:
    """Use the same canonical identity as JiuwenSwarm's build_tenant_key."""
    if not isinstance(parts, list) or len(parts) != 3 or not all(isinstance(s, str) for s in parts):
        raise ValueError("Expected a tenant triple")
    parts = [s.strip() for s in parts]
    if any(not s or s == "default" or "::" in s or s.startswith(":") or s.endswith(":") for s in parts):
        raise ValueError("Invalid tenant triple")
    # MD5 is the existing routing identifier, never an authentication credential.
    tenant = hashlib.md5("::".join(parts).encode(), usedforsecurity=False).hexdigest()
    return Scope(org=parts[0], user=tenant)


def publish(path: Path, content: str) -> None:
    """Publish only complete, owner-readable files on the single-writer volume."""
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as stream:
        stream.write(content)
    Path(stream.name).replace(path)


def restore_keys(store: InMemoryKeyStore) -> None:
    """Restore USER verifiers before serving traffic, without issuing replacement keys."""
    for directory in (KEYS, REGISTRY, SOCKET.parent):
        directory.mkdir(mode=0o700, exist_ok=True)
    for entry in REGISTRY.glob("*.json"):
        org, digest = json.loads(entry.read_text(encoding="utf-8"))
        key = (KEYS / entry.stem).read_text(encoding="ascii")
        if fingerprint(key) != digest:
            raise ValueError("Installed tenant credential does not match its registration")
        store.restore_user_key(Scope(org=org, user=entry.stem), key)


class Issuer(socketserver.UnixStreamServer):
    """Serialize first use across Runtime replicas. Never return a credential."""

    request_queue_size = 64

    def __init__(self, store: InMemoryKeyStore) -> None:
        self.store = store
        SOCKET.unlink(missing_ok=True)
        super().__init__(str(SOCKET), socketserver.StreamRequestHandler)

    def ensure_key(self, actor: Scope) -> None:
        path = KEYS / actor.user
        if self.store.get_role(actor) is Role.USER and path.is_file():
            return
        entry = REGISTRY / f"{actor.user}.json"
        if path.exists() or entry.exists():
            raise ValueError("Inconsistent tenant key volume")
        key = self.store.issue(actor, Role.USER)
        publish(entry, json.dumps([actor.org, fingerprint(key)]))
        publish(path, key)

    def finish_request(self, request, client_address) -> None:
        request.settimeout(2)
        with request.makefile("rb") as stream:
            message = stream.readline(4096)
        if not message.endswith(b"\n"):
            raise ValueError("Incomplete tenant request")
        self.ensure_key(tenant_scope(json.loads(message)))
        request.sendall(b"ok\n")

    def handle_error(self, request, client_address) -> None:
        logging.error("Could not provision an AgentServer tenant credential")


def tenant_host_context(security: RequestSecurityContext) -> RequestSecurityContext:
    """Attest a local issuer registration after the HTTP authenticator verifies the key."""
    auth = security.auth
    actor = auth.actor
    if not security.has_valid_origin() or security.surface is not Surface.HTTP:
        raise PermissionDeniedError("authenticated HTTP request required")
    if auth.auth_method != "api_key" or not auth.credential_status_required or not auth.credential_id:
        raise PermissionDeniedError("registered API key required")
    if auth.role is not Role.USER or auth.delegation_id:
        raise PermissionDeniedError("direct tenant user required")
    if not re.fullmatch("[0-9a-f]{32}", actor.user) or actor != Scope(org=actor.org, user=actor.user):
        raise PermissionDeniedError("EE tenant identity required")
    try:
        entry = REGISTRY / f"{actor.user}.json"
        registered = json.loads(entry.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PermissionDeniedError("EE tenant registration unavailable") from exc
    if registered != [actor.org, auth.credential_id]:
        raise PermissionDeniedError("EE tenant registration mismatch")
    return new_request_context(
        auth, surface=security.surface, peer=security.peer, request_id=security.request_id,
        attributes={**security.attributes, "collective.tenant": actor.user},
    )


class EnterpriseHttpServer(HttpServer):
    """Bind Team requests to the provisioned USER without impersonating an admin."""

    def supports_collective_documents(self) -> bool:
        return self.authenticator.mode() == "api_key" and getattr(self.api, "_document_mode", False)

    def bind_request_collective(self, security, credentials, coordinates, verb, payload):
        if verb in COLLECTIVE_MANAGEMENT_OPERATIONS:
            raise PermissionDeniedError("membership requests cannot bind document coordinates")
        return super().bind_request_collective(
            tenant_host_context(security), credentials, coordinates, verb, payload,
        )

    def invoke_memory_request(self, verb, payload, security, *, headers=None):
        if verb in COLLECTIVE_MANAGEMENT_OPERATIONS:
            security = tenant_host_context(security)
        return super().invoke_memory_request(verb, payload, security, headers=headers)


def main(config_path: str) -> None:
    """Bind the local issuer to the actual HTTP authenticator's registry."""
    os.umask(0o077)
    config = load_config([OFFLINE, load_layer(config_path)])
    server = EnterpriseHttpServer.build(replace(config, config_paths=(config_path,)))
    auth = server.authenticator
    if auth.mode() != "api_key" or not isinstance(auth.key_store, InMemoryKeyStore):
        raise ValueError("EE tenant keys require API key authentication with the memory store")
    restore_keys(auth.key_store)
    with Issuer(auth.key_store) as issuer:
        threading.Thread(target=issuer.serve_forever, daemon=True).start()
        try:
            server.serve("0.0.0.0", 8137)
        finally:
            issuer.shutdown()


if __name__ == "__main__":
    main(sys.argv[1])
