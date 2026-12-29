# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Internal JiuwenSwarm endpoint. Only AgentServer Pods may reach this listener."""

import hmac
import logging
import os
import sys
from dataclasses import replace
from time import monotonic
from urllib.parse import quote

from jiuwen_memory.api import (
    COLLECTIVE_MANAGER_ID,
    Scope,
    Surface,
    new_request_context,
    register_trusted_principal,
)
from jiuwen_memory.api.collective import (
    COLLECTIVE_MANAGEMENT_OPERATIONS,
    normalize_collective_coordinates,
)
from jiuwen_memory.common.errors import AuthenticationError, PermissionDeniedError
from jiuwen_memory.common.security.types import Credentials, Role
from jiuwen_memory_adapter.jiuwenswarm.recall_contract import WORK_PREFETCH_POLICY
from jiuwen_memory_entry.core.api_contract import parse_request
from jiuwen_memory_entry.http_server.__main__ import OFFLINE, HttpServer, load_config, load_layer
from jiuwen_memory_entry.http_server.recall_policy import WorkPrefetchPolicy

logger = logging.getLogger("agent_memory.http.recall_policy")

_MEMORY_VERBS = COLLECTIVE_MANAGEMENT_OPERATIONS | {
    "add", "batch_add", "search", "get", "list", "evolve", "read_md_file",
    "edit_md_file", "delete_md_file", "profile-summary-prefetch",
}


class AgentServerIdentity:
    """Resolve a USER from the trusted upstream, independently of the target in the body."""

    def __init__(self, trusted, verb: str, gateway_key: str):
        self.gateway_key = gateway_key
        self.trusted = trusted
        self.verb = verb

    def mode(self) -> str:
        return self.trusted.mode()

    def authenticate(self, credentials: Credentials):
        # Verify the service before adding a dynamic user to the trusted registry.
        if self.verb not in _MEMORY_VERBS or not self.gateway_key or not hmac.compare_digest(
            self.gateway_key.encode(), credentials.api_key.encode(),
        ):
            raise AuthenticationError("Invalid internal request")
        headers = credentials.headers
        org = headers.get("x-org-id", "").strip()
        user = headers.get("x-principal-id", "").strip()
        space = headers.get("x-space-id", "").strip()
        if headers.get("x-principal-type") != "user" or user == COLLECTIVE_MANAGER_ID:
            raise AuthenticationError("Expected an AgentServer user")
        if any(not part or part == "default" or len(part) > 256 for part in (org, user, space)):
            raise AuthenticationError("Missing or invalid upstream identity")
        # Registration is idempotent and cannot assign a role supplied by a caller.
        register_trusted_principal(self.trusted, Scope(org=org, user=user), role="user")
        auth = self.trusted.authenticate(credentials)
        if auth.role is not Role.USER or auth.delegation_id:
            raise AuthenticationError("Expected a direct user")
        return replace(auth, actor=replace(auth.actor, space=space))


def _check_coordinates(actor: Scope, coordinates: dict[str, str]) -> None:
    # Collective dimensions do not include the user axis of the document Scope.
    prefix = quote(actor.user, safe="") + ":"
    if not coordinates or any(
        kind not in ("project", "team") or not key.startswith(prefix) or key == prefix
        for kind, key in coordinates.items()
    ):
        raise PermissionDeniedError("Collective dimension outside user scope")


def _membership_context(security, verb, payload):
    """Limit host management to the authenticated user's agents inside this Bot."""
    actor = security.auth.actor
    args = parse_request(verb, payload)
    dimension = args.get("dimension")
    if (
        args.get("operator_scope") is not None or dimension is None
        or (dimension.org, dimension.space) != (actor.org, actor.space)
    ):
        raise PermissionDeniedError("Invalid membership dimension")
    _check_coordinates(actor, {dimension.kind: dimension.id})
    members = args.get("members", ())
    if any(m.role != "member" or m.status != "active" for m in members):
        raise PermissionDeniedError("Only ordinary active members are supported")
    for scope in [m.scope for m in members] + list(args.get("targets", ())):
        if (
            (scope.org, scope.space, scope.user) != (actor.org, actor.space, actor.user)
            or not scope.agent or scope.session
        ):
            raise PermissionDeniedError("Member outside user scope")
    # As in Local, only the host can select the restricted roster manager.
    admin = replace(
        security.auth, actor=Scope(org=actor.org, user=COLLECTIVE_MANAGER_ID), role=Role.ADMIN,
    )
    return new_request_context(
        admin, surface=Surface.INTERNAL, peer=security.peer, request_id=security.request_id,
    )


class EnterpriseHttpServer(HttpServer):
    """Use the standard trusted gateway and keep host policy at the EE boundary."""

    @classmethod
    def build(cls, config, spaces=None, *, security_runtime=None):
        policy = WorkPrefetchPolicy.from_http_settings(config.settings.get("http", {}))
        server = super().build(config, spaces, security_runtime=security_runtime)
        server.work_prefetch = policy
        logger.info(
            "Loaded policy=%s prefetch_top_k=%d source=%s",
            WORK_PREFETCH_POLICY, policy.top_k, policy.source,
        )
        return server

    def request_authenticator(self, verb):
        return AgentServerIdentity(self.authenticator, verb, self.gateway_key)

    def bind_request_collective(self, security, credentials, coordinates, verb, payload):
        if verb in COLLECTIVE_MANAGEMENT_OPERATIONS:
            raise PermissionDeniedError("Membership requests cannot bind document coordinates")
        coordinates = normalize_collective_coordinates(coordinates)
        _check_coordinates(security.auth.actor, coordinates)
        bound = super().bind_request_collective(security, credentials, coordinates, verb, payload)
        if verb != "add" or set(coordinates) != {"project", "team"}:
            return bound
        metadata = payload.get("system_metadata") if isinstance(payload, dict) else None
        if not isinstance(metadata, dict) or metadata.get("record_kind") != "personal_daily":
            return bound
        # Only this gateway knows how it namespaces collective dimensions. The ordinary
        # project is derived from the verified binding, never from tool arguments.
        prefix = quote(bound.auth.actor.user, safe="") + ":"
        project = coordinates["project"].removeprefix(prefix)
        if (
            project in {".", ".."} or project.strip() != project
            or any(c in project for c in "/\\\0")
        ):
            raise PermissionDeniedError("Invalid project binding")
        return new_request_context(
            bound.auth, surface=bound.surface, peer=bound.peer, request_id=bound.request_id,
            attributes={**bound.attributes, "collective.ordinary_project": project},
        )

    def invoke_memory_request(self, verb, payload, security, *, headers=None):
        if verb in COLLECTIVE_MANAGEMENT_OPERATIONS:
            security = _membership_context(security, verb, payload)
        if verb != "search" or not self.work_prefetch.matches(headers, payload):
            return super().invoke_memory_request(verb, payload, security, headers=headers)

        policy = self.work_prefetch
        started = monotonic()
        logger.info(
            "request_id=%s policy=%s request_top_k=%d effective_top_k=%d source=%s",
            security.request_id, WORK_PREFETCH_POLICY, payload["top_k"],
            policy.top_k, policy.source,
        )
        result = super().invoke_memory_request(
            verb, {**payload, "top_k": policy.top_k}, security, headers=headers,
        )
        logger.info(
            "request_id=%s effective_top_k=%d returned_count=%d elapsed_ms=%.1f",
            security.request_id, policy.top_k, len(result["items"]), (monotonic() - started) * 1000,
        )
        return result


def main(config_path: str) -> None:
    os.umask(0o077)
    layer = load_layer(config_path)
    authenticator = layer["memory_api"]["security"]["default"]["params"]["authenticator"]
    key = os.environ.get("JIUWEN_MEMORY_API_KEY", "").strip()
    if os.environ.get("JIUWEN_MEMORY_EE_INTERNAL") != "true" or not key:
        raise ValueError("Internal EE memory requires an AgentServer gateway key")
    if authenticator["target"] != "trusted":
        raise ValueError("Internal EE memory requires trusted authentication")
    # The Secret never enters the node override, rendered config or data volume.
    authenticator["params"] = {"gateway_key": key, "key_store": {"target": "memory"}}
    config = load_config([OFFLINE, layer])
    server = EnterpriseHttpServer.build(replace(config, config_paths=(config_path,)))
    server.gateway_key = key
    server.portal_enabled = False
    server.serve("0.0.0.0", 8137)


if __name__ == "__main__":
    main(sys.argv[1])
