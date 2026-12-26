# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The resident local memory service process (F17 D2 / D5 / D7).

One process per data directory. It owns the single-writer Registry, serves the
existing ``/v1`` contract on loopback plus the ``/local/*`` management endpoints,
publishes a discovery file and stays resident while document watching is enabled.

Run as ``python -m jiuwen_memory_entry.local.service <data-dir>`` (started by
:mod:`jiuwen_memory_entry.local.discovery`, not by users directly).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import wait as wait_for_searches
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from os import _exit
from pathlib import Path

from jiuwen_memory_entry.local.client import SYNC_REQUEST_TIMEOUT, ServiceClient
from jiuwen_memory_entry.local.home import MemoryHome, resolve_home

_src = Path(__file__).resolve().parents[2]
if str(_src) not in sys.path:
    sys.path.append(str(_src))

from jiuwen_memory.api import (  # noqa: E402
    PERSONAL_OPERATOR_VIEW,
    SHARED_PROJECT_SEARCH_HEADER,
    AgentMemoryError,
    AuthenticationError,
    ConflictError,
    EvolveMode,
    LocalTokenStore,
    PermissionDeniedError,
    RateLimitedError,
    RequestSecurityContext,
    Role,
    Scope,
    SpaceMaintenancePort,
    Surface,
    ValidationError,
    bind_collective_context,
    collective_coordinates,
    merge_ranked_results,
    new_request_context,
    shared_project_filters,
    shared_project_scope,
)
from jiuwen_memory_entry.core.api_contract import invoke_api, parse_request  # noqa: E402
from jiuwen_memory_entry.core.auth_middleware import (  # noqa: E402
    authenticated,
    credentials_from_headers,
)
from jiuwen_memory_entry.core.document_writes import bind_document_write  # noqa: E402
from jiuwen_memory_entry.core.profiles import load_config  # noqa: E402
from jiuwen_memory_entry.http_server.__main__ import (  # noqa: E402
    HttpServer,
    _BoundedThreadingHTTPServer,
    _parse_content_length,
    _read_body,
)
from jiuwen_memory_entry.local import discovery  # noqa: E402
from jiuwen_memory_entry.local._swarm import (  # noqa: E402
    _publish_swarm,
    _worker_alive,
)
from jiuwen_memory_entry.local._swarm_connections import _suspend_clients  # noqa: E402
from jiuwen_memory_entry.local.discovery import (  # noqa: E402
    _SWARM_GENERATION,
    _SWARM_SESSION,
    _WORKER_CLIENT,
)
from jiuwen_memory_entry.local.hooks import (  # noqa: E402
    CaptureRequest,
    HookService,
    InstallPolicy,
    RecallExecutor,
    RecallRequest,
)
from jiuwen_memory_entry.local.hosts.registry import HOSTS, HostSpec  # noqa: E402
from jiuwen_memory_entry.local.install import (  # noqa: E402
    STATE_CONNECTED,
    _install_dir,
    _load_install,
    _read_record,
    covered_instances,
    effective_capture,
)
from jiuwen_memory_entry.local.locks import (  # noqa: E402
    _cleanup_window,
    file_lock,
    source_sync_lock_path,
)
from jiuwen_memory_entry.local.maintenance import claim_secret  # noqa: E402
from jiuwen_memory_entry.local.profile import project_profile_context  # noqa: E402
from jiuwen_memory_entry.local.scan import (  # noqa: E402
    SCAN_CHECK_EVERY,
    SCAN_FIRST_DELAY,
    last_scan_start,
    load_scan_grant,
    record_scan_start,
    scan_due,
)
from jiuwen_memory_entry.local.turns import TurnStore  # noqa: E402
from jiuwen_memory_entry.portal.sessions import BrowserSessions  # noqa: E402
from jiuwen_memory_entry.portal.task_memory import TASK_MEMORY_VERBS  # noqa: E402

logger = logging.getLogger("agent-memory.local")

LEASE_SECONDS = 60.0
IDLE_EXIT_SECONDS = 600.0
MAX_LOCAL_BODY_BYTES = 1024 * 1024
SCAN_LOG_FILE = "scan.log"
_AGENT_DRAIN_SECONDS = 10.0
_AGENT_CLEANUP_RETRY_SECONDS = 2.0
_SWARM_SHUTDOWN_SECONDS = 30.0
OPERATOR_MEMORY_VERBS = frozenset({"delete", "get", "list", "search", "update"})


def _mirror_profile_root(roots: Sequence[str], profile: str) -> str:
    """The granted root that owns ``profile``'s memory files.

    A root may be a host home (``.../.hermes``) or the memories directory itself
    (``.../.hermes/memories``); a named profile is matched by its ``profiles/<name>``
    position rather than by blindly taking the first root.
    """
    normalized = profile or "default"
    fallback = ""
    for raw in roots:
        base = Path(raw)
        if base.name == "memories":
            owner = base.parent.name if base.parent.parent.name == "profiles" else "default"
            if owner != normalized:
                continue
            candidate = base
        elif normalized == "default":
            candidate = base / "memories"
        else:
            candidate = base / "profiles" / normalized / "memories"
        if candidate.is_dir():
            return str(base)
        if not fallback:
            fallback = str(base)
    return fallback


def _installed_scene_project(record: dict | None, policy, actor) -> str | None:
    """Resolve the connected install's authorized scene project."""
    project = policy.fixed_project
    if not record or not project:
        return None
    if record.get("host") != policy.host or record.get("state") != "connected":
        return None
    if record.get("project") != project:
        return None
    if actor.space not in ("", project):
        return None
    return project


def _is_member_scope(scope: object, actor, project: str) -> bool:
    """A collective member acts as the requesting user, inside the installed project."""
    if not isinstance(scope, dict):
        return False
    if (scope.get("org"), scope.get("space")) != (actor.org, project):
        return False
    if scope.get("user", "") != actor.user or scope.get("session", ""):
        return False
    return bool(scope.get("agent"))


def _valid_turn_sources(sources: object) -> bool:
    """Turn sources are the role-tagged messages of a Swarm team turn (at most 64)."""
    if not isinstance(sources, list) or len(sources) > 64:
        return False
    for source in sources:
        if not isinstance(source, dict) or set(source) not in (
            {"id", "role", "text"}, {"id", "role", "text", "selection"},
        ):
            return False
        if any(not isinstance(source[key], str) for key in ("id", "role", "text")):
            return False
        if source["role"] not in {"user", "agent", "assistant"}:
            return False
    return True


def _operator_management_context(security):
    return new_request_context(
        replace(security.auth, role=Role.ROOT),
        surface=security.surface,
        peer=security.peer,
        request_id=security.request_id,
        attributes={**security.attributes, PERSONAL_OPERATOR_VIEW: "true"},
    )


class _LocalHttpServer(HttpServer):
    """The shared HTTP surface plus ``/local/*`` management routes."""

    def __init__(
        self,
        config,
        runtime,
        security_runtime,
        *,
        service: LocalService,
        portal_sessions,
        stopping: threading.Event | None = None,
    ) -> None:
        super().__init__(
            config, runtime, security_runtime, portal_sessions=portal_sessions
        )
        self.agent_connections = service.agent_connections
        self._service = service
        self._stopping = stopping
        self._experience_owners: set[tuple[str, str]] = set()
        self.classify_task_document = getattr(runtime, "classify_task_document", None)
        self.write_captured_task_document = getattr(runtime, "write_captured_task_document", None)
        self._search_recall_executor = RecallExecutor()

    def close(self, *, wait=True):
        self._search_recall_executor.close(wait=True)
        super().close(wait=wait)

    def invoke_memory_request(self, verb, payload, security, *, headers=None):
        """Run the bounded project-shared read for a trusted Local Work/Code client."""
        if (
            verb != "search"
            or headers is None
            or headers.get(SHARED_PROJECT_SEARCH_HEADER) != "1"
        ):
            return super().invoke_memory_request(verb, payload, security, headers=headers)
        arguments = parse_request("search", payload)
        context = arguments["context"]
        scope = context.scope
        collective = (
            isinstance(security, RequestSecurityContext)
            and collective_coordinates(security) is not None
        )
        if (
            context.extensions
            or collective
            or not self._service.shared_project_recall_allowed(security, scope)
        ):
            return super().invoke_memory_request(verb, payload, security, headers=headers)
        shared_scope = shared_project_scope(scope)
        shared_filters = shared_project_filters(
            payload.get("filters"), replace_project=True,
        )
        if shared_scope is None or shared_filters is None:
            return super().invoke_memory_request(verb, payload, security, headers=headers)
        shared_payload = deepcopy(payload)
        shared_payload["context"] = {**shared_payload["context"], "scope": asdict(shared_scope)}
        shared_payload["filters"] = shared_filters
        searches = self._search_recall_executor.try_submit_pair(
            lambda: invoke_api(self.api, "search", payload, security),
            lambda: invoke_api(self.api, "search", shared_payload, security),
        )
        if searches is None:
            raise RateLimitedError("local project-shared search capacity exhausted")
        private_future, shared_future = searches
        wait_for_searches(searches)
        private_error = None
        shared_error = None
        try:
            private = private_future.result()
        except PermissionDeniedError as exc:
            private = None
            private_error = exc
        try:
            shared = shared_future.result()
        except PermissionDeniedError as exc:
            shared = None
            shared_error = exc
        if private is None and shared is None:
            raise private_error or shared_error
        if private is None:
            logger.warning(
                "Project-shared recall fell back to shared scope after private scope was denied"
            )
            return shared
        if shared is None:
            return private
        top_k = min(int(arguments.get("top_k") or 10), 100)
        items = merge_ranked_results(
            [private.get("items", []), shared.get("items", [])], top_k, id_key="unit_id"
        )
        errors = [*private.get("errors", []), *shared.get("errors", [])]
        return {**private, "items": items, **({"errors": errors} if errors else {})}

    def browser_memory_context(self, verb, security, write_scope, task_memory_scope):
        """Bind target installations, then apply the local Operator management view."""
        from jiuwen_memory_entry.local.portal_agents import (
            OperatorBinding,
            operator_binding,
            operator_destination,
        )
        from jiuwen_memory_entry.portal.requests import PROFILE_SUMMARY_VERBS

        binding = operator_binding(
            self._service.home, security, self._service.token_db(), write_scope,
        )
        if (
            verb in TASK_MEMORY_VERBS
            and security.auth.role is Role.USER
            and isinstance(binding, OperatorBinding)
        ):
            expected = binding.task_scope
            if expected is not None and task_memory_scope != expected:
                raise PermissionDeniedError(message="task memory binding changed")
            return _operator_management_context(security), write_scope

        destination = operator_destination(
            self._service.home,
            security,
            self._service.token_db(),
            write_scope,
            binding=binding,
        )
        if destination is not None:
            security, write_scope = destination
        if verb in PROFILE_SUMMARY_VERBS:
            scoped = self._portal_profile_security(security, write_scope)
            if scoped is not security:
                write_scope = replace(write_scope, space=scoped.auth.actor.space) if (
                    write_scope is not None
                ) else scoped.auth.actor
            return scoped, write_scope
        if destination is not None:
            if verb == "video_resources":
                return security, replace(write_scope, agent=write_scope.agent or "main_agent")
            return destination

        if verb not in OPERATOR_MEMORY_VERBS:
            return security, write_scope
        if write_scope is not None:
            return security, write_scope
        if security.auth.role is not Role.USER:
            return security, write_scope
        if binding is None:
            return security, write_scope
        return _operator_management_context(security), None

    def portal_agent_import_binding(self, security, write_scope):
        return self._service.agent_import_binding(security, write_scope)

    def _portal_profile_security(self, security, write_scope):
        auth = security.auth
        if auth.auth_method != "local_token" or auth.delegation_id:
            return security
        try:
            policy = self._service.install_policy(security)
        except ValidationError:
            return security
        spec = HOSTS.get(policy.host)
        if spec is None or spec.hook_scene is None:
            return security
        project, _, _ = self.scene_install(security, policy=policy)
        if write_scope is not None and write_scope.space not in ("", project):
            raise PermissionDeniedError("Portal profile is outside the installed project")
        scoped = project_profile_context(security, project, surface=security.surface)
        if scoped is None:
            raise PermissionDeniedError("Portal profile requires the installed project owner")
        return scoped

    def portal_experience_default(self, security, write_scope):
        from jiuwen_memory_entry.local.portal_agents import is_operator

        space = super().portal_experience_default(security, write_scope)
        if space or not is_operator(security, self._service.token_db()):
            return space
        local = self._service.settings.get("local") or {}
        return local.get("default_space", "default")

    def portal_experience_dreaming(self, security, scope, *, run=False):
        """Resolve the space from an authenticated installation, never a browser selection."""
        from jiuwen_memory_adapter.jiuwenswarm.pipeline_profiles import (
            experience_consolidation_candidate,
        )
        from jiuwen_memory_entry.local.portal_agents import is_operator

        auth = security.auth
        if auth.auth_method != "local_token" or auth.delegation_id:
            raise PermissionDeniedError("Local experience owner required")
        if is_operator(security, self._service.token_db()):
            project = (self._service.settings.get("local") or {}).get("default_space", "default")
        else:
            project, _, _ = self.scene_install(security)
        owner = project_profile_context(security, project, surface=security.surface)
        if (
            owner is None or scope != Scope(org=auth.actor.org, space=project)
            or not self._experience_configured()
        ):
            raise PermissionDeniedError("Experience space is not bound to this installation")
        activity = self.api.experience_consolidation_activity(scope, security=owner)
        if run and not activity["active"]:
            self.api.evolve(
                scope, EvolveMode.EXPERIENCE_CONSOLIDATE, security=owner,
                candidate=experience_consolidation_candidate(),
            )
            activity = self.api.experience_consolidation_activity(scope, security=owner)
        # Derive the directory from this Local writer only. Job details stay path-free.
        memory = self.config.settings.get("memory_api") or {}
        builder = (memory.get("constructor") or {}).get("experience")
        if isinstance(builder, dict):
            files = (builder.get("params") or {}).get("skill_files") or {}
            if files.get("root"):
                directory = Path(files["root"]).resolve() / "distilled"
                return {**activity, "skill_directory": str(directory)}
        return activity

    def _experience_configured(self) -> bool:
        memory = self.config.settings.get("memory_api") or {}
        modes = memory.get("engine", {}).get("default", {})
        return (
            isinstance(modes, dict)
            and "experience_consolidate" in modes.get("params", {}).get("mode_evolvers", {})
        )

    def _register_experience_owner(self, security: RequestSecurityContext) -> None:
        from jiuwen_memory_adapter.jiuwenswarm.pipeline_profiles import (
            experience_consolidation_candidate,
        )

        if not self._experience_configured():
            return
        actor = security.auth.actor
        scope = Scope(org=actor.org, space=actor.space)
        key = (scope.org, scope.space)
        with self._profile_lock:
            if key in self._experience_owners:
                return
            self._experience_owners.add(key)
        try:
            self.api.ensure_experience_dreaming(
                scope, security=security, candidate=experience_consolidation_candidate(),
                interval=24 * 60 * 60, ready=self._service.experience_dreaming_ready,
            )
        except Exception as exc:
            with self._profile_lock:
                self._experience_owners.discard(key)
            logger.warning("Experience schedule registration failed: %s", type(exc).__name__)

    def portal_task_scope(self, security):
        from jiuwen_memory_entry.local.portal_agents import operator_binding

        auth = security.auth
        if auth.auth_method == "local_token" and not auth.delegation_id:
            binding = operator_binding(self._service.home, security, self._service.token_db())
            if binding is not None and binding.task_scope is not None:
                return binding.task_scope
            try:
                policy = self._service.install_policy(security)
            except ValidationError:
                return super().portal_task_scope(security)
            if (
                policy.fixed_project and policy.org == auth.actor.org
                and auth.actor.space in ("", policy.fixed_project)
            ):
                return Scope(org=policy.org, space=policy.fixed_project)
        return super().portal_task_scope(security)

    def handler_cls(self):
        base = super().handler_cls()
        srv = self
        service = self._service
        stopping = self._stopping

        class Handler(base):
            @staticmethod
            def _bind_direct_add(security, payload, headers):
                if headers.get("X-Jiuwen-Local-MCP") != "add":
                    return security
                # The header selects the shape, never the identity or destination.
                if security.auth.auth_method != "local_token" or security.auth.delegation_id:
                    raise PermissionDeniedError(message="an installation token is required")
                policy = service.install_policy(security)
                install = _load_install(service.home, policy.install_id)
                host = HOSTS.get(policy.host)
                if install is None or install.state != STATE_CONNECTED:
                    raise PermissionDeniedError(message="invalid MCP installation")
                if host is None or host.collective_memory or install.host != policy.host:
                    raise PermissionDeniedError(message="invalid MCP installation")
                if install.actor != security.auth.actor or install.actor.org != policy.org:
                    raise PermissionDeniedError(message="invalid MCP installation")
                if not install.project or install.project != policy.fixed_project:
                    raise PermissionDeniedError(message="invalid MCP installation")
                required = {"content", "scope", "system_metadata"}
                if not isinstance(payload, dict) or payload.keys() != required:
                    raise ValidationError("invalid installed MCP add")
                metadata = payload["system_metadata"]
                if isinstance(metadata, dict) and metadata.get("memory_type") == "experience":
                    expected = {"org": policy.org, "space": install.project}
                    for axis in ("user", "agent"):
                        if value := getattr(install.actor, axis):
                            expected[axis] = value
                    if payload["scope"] != expected or metadata.get("source_app") != install.host:
                        raise PermissionDeniedError(message="invalid MCP experience destination")
                    content = payload["content"]
                    digest = (
                        hashlib.sha256(content.encode()).hexdigest()
                        if isinstance(content, str) else None
                    )
                    fields = {
                        "memory_type", "infer", "source_app", "trajectory_id", "tool_call_count",
                    }
                    if metadata.keys() != fields or metadata["infer"] != "true":
                        raise ValidationError("invalid MCP experience metadata")
                    if not digest or metadata["trajectory_id"] != digest:
                        raise ValidationError("invalid MCP experience metadata")
                    from jiuwen_memory_entry.local.sync.readers.trajectory import trajectory_id

                    metadata["trajectory_id"] = trajectory_id(content)
                    return security
                if (
                    payload["scope"] != {"org": policy.org, "space": install.project}
                    or payload["system_metadata"] != {"source_app": install.host}
                ):
                    raise ValidationError("invalid installed MCP add")
                return bind_document_write(security, "agent")

            @staticmethod
            def _is_stopping() -> bool:
                return stopping is not None and stopping.is_set()

            def handle_one_request(self) -> None:
                # Keep the listener available for identity checks during shutdown.
                # These requests can only get a stopping response, never use the runtime.
                if self._is_stopping():
                    super().handle_one_request()
                    return
                service.touch()
                with service.in_flight():
                    super().handle_one_request()

            def handle_get(self) -> None:
                path = self.path.rstrip("/")
                if path == "/local/health":
                    return srv.local_health(self)
                if self._is_stopping():
                    return self.send(503, {"error": "Stopping"}, request_id=uuid.uuid4().hex)
                if path == "/local/status":
                    return srv.local_status(self)
                if path == "/local/egress":
                    return srv.local_egress(self)
                if service.reloading:
                    return self.send(
                        503, {"error": "Reloading"}, request_id=uuid.uuid4().hex
                    )
                super().handle_get()
                return None

            def handle_post(self) -> None:
                if self._is_stopping():
                    return self.send(503, {"error": "Stopping"}, request_id=uuid.uuid4().hex)
                path = self.path.rstrip("/")
                if path == "/local/lease":
                    return srv.local_lease(self)
                if path == "/local/reload":
                    return srv.local_reload(self)
                if path == "/local/egress":
                    return srv.local_egress(self)
                if path == "/local/recover-admin":
                    return srv.local_recover_admin(self)
                if path == "/local/ensure-membership":
                    return srv.local_ensure_membership(self)
                if path == "/local/op":
                    return srv.local_op(self)
                if path == "/local/swarm/collective":
                    return srv.local_swarm_collective(self)
                if path == "/local/swarm/model-defaults":
                    return srv.local_swarm_model_defaults(self)
                if path == "/local/sync":
                    return srv.local_sync(self)
                if path == "/local/sync/mirror":
                    return srv.local_sync_mirror(self)
                if path == "/local/sync/resolve":
                    return srv.local_sync_resolve(self)
                if path == "/local/sync/recover":
                    return srv.local_sync_recover(self)
                if path == "/local/sync/status":
                    return srv.local_sync_status(self)
                if path == "/local/sync/task":
                    return srv.local_sync_task(self)
                if path == "/local/sync/revoke":
                    return srv.local_sync_revoke(self)
                if path in {
                    "/local/hook/recall",
                    "/local/hook/capture",
                    "/local/hook/retry",
                    "/local/hook/bind-task",
                    "/local/hook/complete-task",
                }:
                    return srv.local_hook(self)
                if service.reloading:
                    return self.send(
                        503, {"error": "Reloading"}, request_id=uuid.uuid4().hex
                    )
                super().handle_post()
                return None

            def handle_delete(self) -> None:
                if self._is_stopping():
                    return self.send(503, {"error": "Stopping"}, request_id=uuid.uuid4().hex)
                if self.path.rstrip("/") == "/local/lease":
                    return srv.local_release(self)
                super().handle_unsupported()
                return None

        setattr(Handler, "do_GET", Handler.handle_get)
        setattr(Handler, "do_POST", Handler.handle_post)
        setattr(Handler, "do_DELETE", Handler.handle_delete)
        return Handler

    # -- public route facade for the nested handler (G.CLS.11) ----------------- #
    # ``Handler`` lives outside this class body, so it may only call public
    # methods; each entry delegates to the private implementation unchanged.

    def local_health(self, handler) -> None:
        self._local_health(handler)

    def local_status(self, handler) -> None:
        self._local_status(handler)

    def local_lease(self, handler) -> None:
        self._local_lease(handler)

    def local_release(self, handler) -> None:
        self._local_release(handler)

    def local_reload(self, handler) -> None:
        self._local_reload(handler)

    def local_ensure_membership(self, handler) -> None:
        self._local_ensure_membership(handler)

    def local_recover_admin(self, handler) -> None:
        self._local_recover_admin(handler)

    def local_op(self, handler) -> None:
        self._local_op(handler)

    def local_sync(self, handler) -> None:
        self._local_sync(handler)

    def local_sync_mirror(self, handler) -> None:
        self._local_sync_mirror(handler)

    def local_sync_resolve(self, handler) -> None:
        self._local_sync_resolve(handler)

    def local_sync_recover(self, handler) -> None:
        self._local_sync_recover(handler)

    def local_sync_status(self, handler) -> None:
        self._local_sync_status(handler)

    def local_sync_task(self, handler) -> None:
        self._local_sync_task(handler)

    def local_sync_revoke(self, handler) -> None:
        self._local_sync_revoke(handler)

    def local_egress(self, handler) -> None:
        self._local_egress(handler)

    def local_swarm_model_defaults(self, handler) -> None:
        self._local_swarm_model_defaults(handler)

    def local_hook(self, handler) -> None:
        self._local_hook(handler)

    def scene_install(
        self, security, *, collective: bool = False, policy: InstallPolicy | None = None,
    ) -> tuple[str, str, HostSpec]:
        auth = security.auth
        if auth.auth_method != "local_token" or auth.delegation_id:
            raise PermissionDeniedError("An active scene installation is required")
        try:
            policy = policy or self._service.install_policy(security)
        except ValidationError as exc:
            raise PermissionDeniedError("An active scene installation is required") from exc
        spec = HOSTS.get(policy.host)
        if spec is None or spec.hook_scene is None:
            raise PermissionDeniedError("This installation does not support the requested scene")
        if collective and not spec.collective_memory:
            raise PermissionDeniedError("This installation does not support the requested scene")
        record = _read_record(_install_dir(self._service.home, policy.install_id) / "install.json")
        project = _installed_scene_project(record, policy, auth.actor)
        if project is None:
            raise PermissionDeniedError("An active scene installation is required")
        return project, policy.install_id, spec

    def register_profile_owner(self, security: RequestSecurityContext) -> None:
        if self._profile_interval is None or not security.auth.actor.user:
            return
        if security.auth.auth_method == "local_token" and not security.auth.delegation_id:
            try:
                policy = self._service.install_policy(security)
            except ValidationError:
                policy = None
            spec = HOSTS.get(policy.host) if policy is not None else None
            if spec is not None and spec.hook_scene is not None:
                try:
                    project, _, _ = self.scene_install(security, policy=policy)
                except PermissionDeniedError:
                    return
                scoped = project_profile_context(security, project)
                if scoped is not None:
                    super().register_profile_owner(scoped)
                    self._register_experience_owner(scoped)
                return
        super().register_profile_owner(security)

    def bind_request_collective(self, security, credentials, coordinates, verb, payload):
        project, install_id, spec = self.scene_install(security, collective=True)
        request = payload if isinstance(payload, dict) else {}
        scope = request.get("scope")
        if verb in ("search", "read_md_file", "edit_md_file", "delete_md_file"):
            context = request.get("context")
            scope = context.get("scope") if isinstance(context, dict) else None
        actor = security.auth.actor
        if (
            verb not in (
                "add", "batch_add", "search", "read_md_file", "edit_md_file", "delete_md_file",
            )
            or not isinstance(scope, dict)
            or (scope.get("org"), scope.get("space")) != (actor.org, project)
        ):
            raise PermissionDeniedError("Collective request is outside the installed project")
        auth = replace(security.auth, actor=replace(actor, space=project))
        internal = new_request_context(
            auth,
            surface=Surface.INTERNAL,
            peer=security.peer,
            attributes=security.attributes,
            request_id=security.request_id,
        )
        agent_profile = False
        if spec.legacy_agent_profile:
            profile_user = spec.install_actor(install_id, actor.org).user
            agent_profile = actor == Scope(org=actor.org, agent=profile_user)
        return bind_collective_context(internal, coordinates, agent_profile=agent_profile)

    def local_swarm_collective(self, handler) -> None:
        from jiuwen_memory.api import (
            COLLECTIVE_MANAGEMENT_OPERATIONS,
            COLLECTIVE_MANAGER_ID,
        )

        request_id = self._request_id()
        try:
            with self._security(handler, request_id) as security:
                project, _, _ = self.scene_install(security, collective=True)
                actor = security.auth.actor
                space = self.api.get_space(actor.org, project, security=security)
                if not any(
                    (owner.org, owner.user, owner.agent) == (actor.org, actor.user, actor.agent)
                    for owner in space.owners
                ):
                    raise PermissionDeniedError("Collective management requires the project owner")
                body = self._json_body(handler)
                if body is None:
                    return
                verb = body.pop("verb", "")
                if (
                    not isinstance(verb, str)
                    or verb not in COLLECTIVE_MANAGEMENT_OPERATIONS
                    or "operator_scope" in body
                ):
                    raise ValidationError("Invalid collective operation")
                dimension = body.get("dimension")
                if dimension is not None or verb != "remove_collective_members":
                    if not isinstance(dimension, dict) or (
                        dimension.get("org"), dimension.get("space")
                    ) != (actor.org, project):
                        raise PermissionDeniedError(
                            "Collective dimension is outside the installed project"
                        )
                members = body.get("members", [])
                targets = body.get("targets", [])
                if not isinstance(members, list) or not isinstance(targets, list):
                    raise ValidationError("Invalid collective members")
                scopes = [
                    member.get("scope") if isinstance(member, dict) else None for member in members
                ]
                for scope in [*scopes, *targets]:
                    if not _is_member_scope(scope, actor, project):
                        raise PermissionDeniedError(
                            "Collective member is outside the installed project"
                        )
                admin_auth = replace(
                    security.auth, actor=Scope(org=actor.org, user=COLLECTIVE_MANAGER_ID),
                    role=Role.ADMIN,
                )
                admin = new_request_context(
                    admin_auth,
                    surface=Surface.INTERNAL,
                    peer=security.peer,
                    request_id=security.request_id,
                )
                handler.send(
                    200, invoke_api(self.api, verb, body, admin), request_id=security.request_id,
                )
        except AuthenticationError:
            handler.send(401, {"error": "AuthenticationError"}, request_id=request_id)
        except PermissionDeniedError:
            handler.send(403, {"error": "PermissionDeniedError"}, request_id=request_id)
        except AgentMemoryError as exc:
            handler.send(400, {"error": str(exc)}, request_id=request_id)

    # -- local endpoint helpers ------------------------------------------------ #

    def _request_id(self) -> str:
        return uuid.uuid4().hex

    @contextmanager
    def _security(self, handler, request_id: str):
        runtime = self.security_runtime
        if runtime is None:
            raise AuthenticationError("authentication unavailable")
        peer = handler.client_address[0] if handler.client_address else ""
        with authenticated(
            runtime.authenticator,
            credentials_from_headers(handler.headers, peer_address=peer),
            audit=getattr(runtime, "audit", None) or self.audit,
            limiter=getattr(runtime, "rate_limiter", None),
            workload_guard=getattr(runtime, "workload_guard", None),
            surface=Surface.HTTP,
            request_id=request_id,
        ) as security:
            yield security
            self.register_profile_owner(security)

    def _json_body(self, handler) -> dict | None:
        request_id = self._request_id()
        length_status, length = _parse_content_length(
            handler.headers, max_body_bytes=MAX_LOCAL_BODY_BYTES
        )
        if length_status == 413:
            handler.send(413, {"error": "PayloadTooLarge"}, request_id=request_id)
            return None
        if length_status == 400:
            handler.send(400, {"error": "BadRequest"}, request_id=request_id)
            return None
        raw = _read_body(handler.rfile, length)
        if not raw:
            return {}
        try:
            body = json.loads(raw)
        except ValueError:
            handler.send(400, {"error": "BadRequest"}, request_id=request_id)
            return None
        if not isinstance(body, dict):
            handler.send(400, {"error": "BadRequest"}, request_id=request_id)
            return None
        return body

    def _local_health(self, handler) -> None:
        """Unauthenticated liveness probe carrying the discovery nonce (Review Focus 1)."""
        stopping = self._stopping is not None and self._stopping.is_set()
        handler.send(
            503 if stopping else 200,
            {
                **({"error": "Stopping"} if stopping else {}),
                "home": self._service.home.canonical,
                "instance_nonce": self._service.nonce,
                "protocol": discovery.PROTOCOL_VERSION,
                "pid": os.getpid(),
            },
            request_id=self._request_id(),
        )

    def _local_status(self, handler) -> None:
        request_id = self._request_id()
        try:
            with self._security(handler, request_id) as security:
                try:
                    policy = self._service.install_policy(security)
                except ValidationError:
                    policy = None
                handler.send(
                    200,
                    {
                        "home": self._service.home.canonical,
                        "instance_nonce": self._service.nonce,
                        "protocol": discovery.PROTOCOL_VERSION,
                        "detached": self._service.detached,
                        "reloading": self._service.reloading,
                        "reload_deferred": self._service.reload_deferred(),
                        "reload_generation": self._service.reload_generation,
                        "actor": {
                            name: getattr(security.auth.actor, name)
                            for name in ("org", "space", "user", "agent", "session")
                        },
                        "project": (policy.fixed_project or "") if policy else "",
                        "connector_id": policy.connector_id if policy else "",
                        "collective_document": bool(getattr(self.api, "_document_mode", False)),
                    },
                    request_id=security.request_id or request_id,
                )
        except AuthenticationError:
            handler.send(401, {"error": "AuthenticationError"}, request_id=request_id)

    def _local_lease(self, handler) -> None:
        request_id = self._request_id()
        try:
            with self._security(handler, request_id) as security:
                body = self._json_body(handler)
                if body is None:
                    return
                client_id = str(body.get("client_id", "")).strip()
                if not client_id:
                    raise ValidationError("client_id is required")
                self._service.lease(client_id)
                handler.send(
                    200, {"expires_in": LEASE_SECONDS}, request_id=security.request_id
                )
        except AuthenticationError:
            handler.send(401, {"error": "AuthenticationError"}, request_id=request_id)
        except ValidationError as exc:
            handler.send(400, {"error": str(exc)}, request_id=request_id)

    def _local_release(self, handler) -> None:
        request_id = self._request_id()
        try:
            with self._security(handler, request_id) as security:
                body = self._json_body(handler)
                if body is None:
                    return
                self._service.release(str(body.get("client_id", "")).strip())
                handler.send(200, {"released": True}, request_id=security.request_id)
        except AuthenticationError:
            handler.send(401, {"error": "AuthenticationError"}, request_id=request_id)

    def _local_reload(self, handler) -> None:
        request_id = self._request_id()
        try:
            with self._security(handler, request_id) as security:
                target = self._service.request_reload()
                handler.send(
                    202,
                    {"reloading": True, "target_generation": target},
                    request_id=security.request_id,
                )
        except AuthenticationError:
            handler.send(401, {"error": "AuthenticationError"}, request_id=request_id)

    def _maintenance_secret_path(self, handler, body: dict, request_id: str):
        """Atomically claim a local maintenance authorization file."""
        try:
            path = claim_secret(
                self._service.home,
                str(body.get("secret_id", "")),
                str(body.get("secret", "")),
            )
        except ValidationError as exc:
            handler.send(400, {"error": str(exc)}, request_id=request_id)
            return None
        if path is None:
            handler.send(403, {"error": "Forbidden"}, request_id=request_id)
            return None
        return path

    @staticmethod
    def _maintenance_member(body: dict, space: str) -> Scope:
        scope_data = dict(body["member"]["scope"])
        scope_data["space"] = space
        scope_data["session"] = ""
        return Scope(**scope_data)

    def _local_ensure_membership(self, handler) -> None:
        """Local provisioning: create the space owner or add one contributor."""
        request_id = self._request_id()
        body = self._json_body(handler)
        if body is None:
            return
        path = self._maintenance_secret_path(handler, body, request_id)
        if path is None:
            return
        try:
            org = str(body["org"])
            space = str(body["space"])
            scope = self._maintenance_member(body, space)
            result = self._service.ensure_space_membership(org, space, scope)
            handler.send(200, result, request_id=request_id)
        except (KeyError, TypeError, ValidationError) as exc:
            handler.send(400, {"error": str(exc)}, request_id=request_id)
        except Exception as exc:  # noqa: BLE001 - report, never drop the connection
            logger.exception("ensure-membership failed")
            handler.send(
                500, {"error": f"{type(exc).__name__}: {exc}"}, request_id=request_id
            )
        finally:
            path.unlink(missing_ok=True)

    def _local_recover_admin(self, handler) -> None:
        """Local break-glass maintenance: explicitly grant one space manager."""
        request_id = self._request_id()
        body = self._json_body(handler)
        if body is None:
            return
        path = self._maintenance_secret_path(handler, body, request_id)
        if path is None:
            return
        try:
            org = str(body["org"])
            space = str(body["space"])
            scope = self._maintenance_member(body, space)
            self._service.recover_space_admin(org, space, scope)
            handler.send(
                200, {"state": "complete", "space": space}, request_id=request_id
            )
        except (KeyError, TypeError, ValidationError) as exc:
            handler.send(400, {"error": str(exc)}, request_id=request_id)
        except Exception as exc:  # noqa: BLE001 - report, never drop the connection
            logger.exception("recover-admin failed")
            handler.send(
                500, {"error": f"{type(exc).__name__}: {exc}"}, request_id=request_id
            )
        finally:
            path.unlink(missing_ok=True)

    def _local_op(self, handler) -> None:
        """Serve op show through the authenticated service so read permission applies."""
        request_id = self._request_id()
        try:
            with self._security(handler, request_id) as security:
                body = self._json_body(handler)
                if body is None:
                    return
                local_op_id = str(body.get("local_op_id", ""))
                policy = self._service.install_policy(security)
                operation = self._service.turn_store().get_operation_by_id(local_op_id)
                if operation is None or operation.install_id != policy.install_id:
                    handler.send(404, {"error": "NotFound"}, request_id=request_id)
                    return
                receipt = operation.receipt or {}
                visible = {
                    "local_op_id": operation.local_op_id,
                    "status": operation.status,
                }
                api = self._service.server.api
                refs = [
                    item for item in receipt.get("refs") or []
                    if isinstance(item, dict) and item.get("unit_id")
                ]
                readable = bool(refs)
                for item in refs:
                    try:
                        api.get(
                            str(item["unit_id"]),
                            Scope(**dict(item.get("scope") or {})),
                            security=security,
                        )
                    except Exception:  # noqa: BLE001 - permission gate, hide details
                        readable = False
                        break
                if readable:
                    visible.update(
                        {
                            "event_id": operation.event_id,
                            "kernel_operation_id": receipt.get("operation_id", ""),
                            "task_id": operation.task_id,
                            "binding_id": operation.binding_id,
                            "refs": [item["unit_id"] for item in refs],
                        }
                    )
                handler.send(200, visible, request_id=security.request_id)
        except AuthenticationError:
            handler.send(401, {"error": "AuthenticationError"}, request_id=request_id)
        except ValidationError as exc:
            handler.send(400, {"error": str(exc)}, request_id=request_id)
        except Exception as exc:  # noqa: BLE001 - never drop the connection
            logger.exception("op show failed")
            handler.send(
                500, {"error": f"{type(exc).__name__}: {exc}"}, request_id=request_id
            )

    def _local_sync(self, handler) -> None:
        from jiuwen_memory_entry.local.sync.tasks import SyncTaskError

        request_id = self._request_id()
        try:
            with self._security(handler, request_id) as security:
                body = self._json_body(handler)
                if body is None:
                    return
                from jiuwen_memory_entry.local.install import _load_install

                policy = self._service.install_policy(security)
                install = _load_install(self._service.home, policy.install_id)
                if install is None:
                    handler.send(404, {"error": "NotFound"}, request_id=request_id)
                    return
                from jiuwen_memory_entry.local.sync.grant import SyncGrant

                grant = SyncGrant.from_dict(install.sync or {})
                if grant is None or grant.revoked or not grant.roots:
                    handler.send(403, {"error": "SyncNotAllowed"}, request_id=request_id)
                    return
                dry_run = bool(body.get("dry_run", False))
                task_id = body.get("task_id")
                if not dry_run and task_id is not None:
                    existing = self._service.sync_tasks.existing(
                        task_id, install.install_id, str(body.get("plan_id") or ""),
                    )
                    if existing is not None:
                        handler.send(202, existing, request_id=security.request_id)
                        return
                forbidden = {"dir", "project", "sessions", "types", "mirror_deletes", "roots"}
                if forbidden & set(body):
                    handler.send(
                        400, {"error": "sync scope is fixed by the grant"}, request_id=request_id
                    )
                    return
                from jiuwen_memory_entry.local.sync.access import SourceAccess
                from jiuwen_memory_entry.local.sync.engine import SyncEngine
                from jiuwen_memory_entry.local.sync.ledger import SyncLedger
                from jiuwen_memory_entry.local.sync.plan import PLANS, PlanChanged, SyncPlan
                from jiuwen_memory_entry.local.sync.readers import READERS

                reader_factory = READERS.get(install.host)
                if reader_factory is None:
                    handler.send(
                        400, {"error": f"no reader for {install.host}"}, request_id=request_id
                    )
                    return
                project = grant.target_space or str(
                    (self._service.settings.get("local") or {}).get(
                        "default_space", "default"
                    )
                )

                plan = None
                if not body.get("dry_run") and not body.get("plan_id"):
                    handler.send(
                        400,
                        {"error": "sync apply requires a dry-run plan_id"},
                        request_id=request_id,
                    )
                    return
                if body.get("plan_id"):
                    plan = PLANS.get(str(body["plan_id"]))
                    if plan is None:
                        handler.send(
                            400,
                            {"error": "unknown or expired sync plan"},
                            request_id=request_id,
                        )
                        return
                    plan_matches = (
                        plan.install_id == install.install_id
                        and plan.grant_id == grant.grant_id
                        and plan.grant_version == grant.version
                        and plan.target_space == project
                    )
                    if not plan_matches:
                        handler.send(
                            400,
                            {"error": "sync plan no longer matches grant"},
                            request_id=request_id,
                        )
                        return
                since = None
                if body.get("since"):
                    from datetime import datetime

                    since = datetime.fromisoformat(str(body["since"]))
                limit = int(body["limit"]) if body.get("limit") else None
                if not dry_run and task_id is not None:
                    if self._service.reloading:
                        handler.send(503, {"error": "Reloading"}, request_id=request_id)
                        return
                    try:
                        self.register_profile_owner(security)
                        task = self._service.sync_tasks.submit(
                            task_id,
                            install.install_id,
                            plan.plan_id,
                            lambda progress: self._service.run_sync_task(
                                security, install, grant, plan, since=since, limit=limit,
                                progress_callback=progress,
                            ),
                        )
                    except SyncTaskError as exc:
                        handler.send(409, {"error": str(exc)}, request_id=request_id)
                        return
                    handler.send(202, task, request_id=security.request_id)
                    return
                ledger = SyncLedger(
                    self._service.home.data_dir / "local_sync.db", read_only=dry_run
                )
                try:
                    engine = SyncEngine(
                        self._service.api,
                        ledger,
                        lock_path=(
                            None if dry_run else self._service.sync_lock_path(install.install_id)
                        ),
                        receipt_epoch=self._service.api.receipt_epoch,
                        grant_check=self._service.sync_grant_check(install, grant),
                        isolate_unconfirmed=True,
                    )
                    reader = reader_factory()
                    if not hasattr(reader, "scan"):
                        handler.send(
                            400,
                            {"error": f"reader for {install.host} has no scan port"},
                            request_id=request_id,
                        )
                        return
                    try:
                        report = engine.run_scan(
                            security,
                            install,
                            reader,
                            SourceAccess(grant),
                            grant,
                            dry_run=dry_run,
                            since=since,
                            limit=limit,
                            plan=plan,
                            source_lock_path=self._service.sync_source_lock_path(install),
                        )
                    except PlanChanged as exc:
                        handler.send(
                            409, {"error": str(exc), "changed": True}, request_id=request_id
                        )
                        return
                finally:
                    ledger.close()
                if plan is not None:
                    PLANS.pop(plan.plan_id)
                if body.get("dry_run"):
                    plan = PLANS.put(
                        SyncPlan(
                            install_id=install.install_id,
                            grant_id=grant.grant_id,
                            grant_version=grant.version,
                            target_space=project,
                            writes=dict(report.writes),
                            deletes=frozenset(report.deletes),
                        )
                    )
                    report.plan_id = plan.plan_id
                handler.send(200, report.as_dict(), request_id=security.request_id)
        except (ConflictError, SyncTaskError) as exc:
            handler.send(409, {"error": str(exc)}, request_id=request_id)
        except AuthenticationError:
            handler.send(401, {"error": "AuthenticationError"}, request_id=request_id)
        except (ValueError, TypeError) as exc:
            handler.send(400, {"error": str(exc)}, request_id=request_id)
        except Exception as exc:  # noqa: BLE001 - never drop the connection
            logger.exception("sync failed")
            handler.send(
                500, {"error": f"{type(exc).__name__}: {exc}"}, request_id=request_id
            )


    def _local_sync_resolve(self, handler) -> None:
        request_id = self._request_id()
        try:
            with self._security(handler, request_id) as security:
                body = self._json_body(handler)
                if body is None:
                    return
                from jiuwen_memory_entry.local.install import _load_install
                from jiuwen_memory_entry.local.sync.engine import SyncEngine
                from jiuwen_memory_entry.local.sync.grant import SyncGrant
                from jiuwen_memory_entry.local.sync.ledger import SyncLedger

                policy = self._service.install_policy(security)
                install = _load_install(self._service.home, policy.install_id)
                grant = SyncGrant.from_dict(install.sync or {}) if install else None
                if install is None or grant is None:
                    handler.send(403, {"error": "SyncNotAllowed"}, request_id=request_id)
                    return
                action = str(body.get("action") or "")
                if action not in {"adopt", "abandon", "discard"}:
                    handler.send(400, {"error": "unknown resolve action"}, request_id=request_id)
                    return
                choice = body.get("replace_choice")
                if choice is not None and choice not in {"keep_old", "cleanup_old"}:
                    handler.send(400, {"error": "unknown replace_choice"}, request_id=request_id)
                    return
                ledger = SyncLedger(self._service.home.data_dir / "local_sync.db")
                try:
                    from jiuwen_memory_entry.local.sync.space import space_lock

                    engine = SyncEngine(
                        self._service.api, ledger, receipt_epoch=self._service.api.receipt_epoch
                    )
                    with space_lock(grant.target_space, self._service.home.data_dir):
                        changed = engine.resolve(
                            security,
                            str(body.get("op") or ""),
                            action,
                            replace_choice=choice,
                            space=grant.target_space,
                        )
                finally:
                    ledger.close()
                handler.send(200, {"changed": changed}, request_id=security.request_id)
        except ConflictError as exc:
            handler.send(409, {"error": str(exc)}, request_id=request_id)
        except AuthenticationError:
            handler.send(401, {"error": "AuthenticationError"}, request_id=request_id)
        except (ValueError, TypeError) as exc:
            handler.send(400, {"error": str(exc)}, request_id=request_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("sync resolve failed")
            handler.send(500, {"error": type(exc).__name__}, request_id=request_id)

    def _local_sync_recover(self, handler) -> None:
        request_id = self._request_id()
        try:
            with self._security(handler, request_id) as security:
                self._json_body(handler)

                from jiuwen_memory_entry.local.install import _load_install
                from jiuwen_memory_entry.local.sync.engine import SyncEngine
                from jiuwen_memory_entry.local.sync.grant import SyncGrant
                from jiuwen_memory_entry.local.sync.ledger import SyncLedger

                policy = self._service.install_policy(security)
                install = _load_install(self._service.home, policy.install_id)
                grant = SyncGrant.from_dict(install.sync or {}) if install else None
                if install is None or grant is None:
                    handler.send(403, {"error": "SyncNotAllowed"}, request_id=request_id)
                    return
                ledger = SyncLedger(self._service.home.data_dir / "local_sync.db")
                try:
                    engine = SyncEngine(
                        self._service.api,
                        ledger,
                        lock_path=self._service.sync_lock_path(install.install_id),
                        receipt_epoch=self._service.api.receipt_epoch,
                        grant_check=self._service.sync_grant_check(install, grant),
                        isolate_unconfirmed=True,
                    )
                    report = engine.recover_space(
                        security,
                        grant.target_space,
                        data_dir=self._service.home.data_dir,
                        install_id=install.install_id,
                        pending_prefix=f"{grant.grant_id}|{grant.target_space}|",
                    )
                finally:
                    ledger.close()
                handler.send(200, asdict(report), request_id=security.request_id)
        except ConflictError as exc:
            handler.send(409, {"error": str(exc)}, request_id=request_id)
        except AuthenticationError:
            handler.send(401, {"error": "AuthenticationError"}, request_id=request_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("sync recover failed")
            handler.send(500, {"error": type(exc).__name__}, request_id=request_id)


    def _local_sync_status(self, handler) -> None:
        request_id = self._request_id()
        try:
            with self._security(handler, request_id) as security:
                self._json_body(handler)
                from jiuwen_memory_entry.local.install import _load_install
                from jiuwen_memory_entry.local.sync.grant import SyncGrant
                from jiuwen_memory_entry.local.sync.ledger import SyncLedger

                policy = self._service.install_policy(security)
                install = _load_install(self._service.home, policy.install_id)
                grant = SyncGrant.from_dict(install.sync or {}) if install else None
                if install is None:
                    handler.send(404, {"error": "NotFound"}, request_id=request_id)
                    return
                ledger = SyncLedger(self._service.home.data_dir / "local_sync.db")
                current_keys: set[str] = set()
                if grant is not None and not grant.revoked:
                    from jiuwen_memory_entry.local.sync.access import SourceAccess
                    from jiuwen_memory_entry.local.sync.engine import SyncEngine
                    from jiuwen_memory_entry.local.sync.readers import READERS

                    reader_factory = READERS.get(install.host)
                    if reader_factory is not None:
                        reader = reader_factory()
                        if hasattr(reader, "scan"):
                            engine = SyncEngine(
                                self._service.api,
                                ledger,
                                receipt_epoch=self._service.api.receipt_epoch,
                            )
                            report = engine.run_scan(
                                security,
                                install,
                                reader,
                                SourceAccess(grant),
                                grant,
                                dry_run=True,
                            )
                            current_keys = set(report.writes)
                try:
                    space = grant.target_space if grant is not None else ""
                    prefix = f"{grant.grant_id}|{space}|" if grant is not None else ""
                    pending = [
                        row
                        for row in ledger.pending_for_space(space)
                        if prefix and row.source_key.startswith(prefix)
                    ] if space else []
                    sources = [
                        source for source in ledger.sources_for_install(install.install_id)
                        if source.target_space == space
                    ]
                    # Only disclose the presence of other installations' operations.
                    ops = ledger.unconfirmed_ops(space) if space else []
                    own_ops = {}
                    for source in sources:
                        if source.needs_confirmation:
                            own_ops.setdefault(source.op_id, []).append(source)
                    unconfirmed = [
                        {
                            "op": op,
                            "sources": [
                                {
                                    "item_id": source.item_id,
                                    "root": source.root,
                                    "state": source.state,
                                    "intent": source.intent,
                                    "refs": source.refs,
                                    "pending_refs": source.pending_refs,
                                }
                                for source in own_ops.get(op, ())
                            ],
                        }
                        for op in ops
                        if op in own_ops
                    ]
                finally:
                    ledger.close()

                def source_present(item_id: str) -> bool:
                    suffix = f"|{item_id}"
                    return any(key.endswith(suffix) for key in current_keys)

                source_ids = {source.item_id for source in sources}

                def key_is_known(key: str) -> bool:
                    return any(key.endswith(f"|{item_id}") for item_id in source_ids)

                handler.send(
                    200,
                    {
                        "grant": install.sync or {},
                        "unconfirmed": unconfirmed,
                        "other_install_unconfirmed": any(op not in own_ops for op in ops),
                        "pending_cleanups": len(pending),
                        "retained": sorted({row.unit_id for row in pending}),
                        "missing_from_source": [
                            source.item_id
                            for source in sources
                            if not source_present(source.item_id)
                        ],
                        "new_in_source": sorted(
                            key for key in current_keys if not key_is_known(key)
                        ),
                    },
                    request_id=security.request_id,
                )
        except AuthenticationError:
            handler.send(401, {"error": "AuthenticationError"}, request_id=request_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("sync status failed")
            handler.send(500, {"error": type(exc).__name__}, request_id=request_id)

    def _local_sync_task(self, handler) -> None:
        request_id = self._request_id()
        try:
            with self._security(handler, request_id) as security:
                body = self._json_body(handler)
                if body is None:
                    return
                if set(body) != {"task_id"} or not isinstance(body.get("task_id"), str):
                    handler.send(400, {"error": "task_id is required"}, request_id=request_id)
                    return
                policy = self._service.install_policy(security)
                task = self._service.sync_tasks.get(body["task_id"], policy.install_id)
                if task is None:
                    handler.send(404, {"error": "NotFound"}, request_id=request_id)
                    return
                handler.send(200, task, request_id=security.request_id)
        except AuthenticationError:
            handler.send(401, {"error": "AuthenticationError"}, request_id=request_id)
        except ValidationError as exc:
            handler.send(403, {"error": str(exc)}, request_id=request_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("sync task status failed")
            handler.send(500, {"error": type(exc).__name__}, request_id=request_id)

    def _local_sync_revoke(self, handler) -> None:
        request_id = self._request_id()
        try:
            with self._security(handler, request_id) as security:
                body = self._json_body(handler) or {}
                selection = str(body.get("delete") or "keep")
                if selection not in {"keep", "current", "all"}:
                    handler.send(
                        400,
                        {"error": "delete must be keep, current or all"},
                        request_id=request_id,
                    )
                    return
                from jiuwen_memory_entry.local.install import _load_install
                from jiuwen_memory_entry.local.sync.engine import SyncEngine
                from jiuwen_memory_entry.local.sync.grant import SyncGrant
                from jiuwen_memory_entry.local.sync.ledger import SyncLedger

                policy = self._service.install_policy(security)
                install = _load_install(self._service.home, policy.install_id)
                grant = SyncGrant.from_dict(install.sync or {}) if install else None
                if install is None or grant is None:
                    handler.send(403, {"error": "SyncNotAllowed"}, request_id=request_id)
                    return
                ledger = SyncLedger(self._service.home.data_dir / "local_sync.db")
                deleted: list[str] = []
                retained: list[str] = []
                try:
                    engine = SyncEngine(
                        self._service.api, ledger, receipt_epoch=self._service.api.receipt_epoch
                    )
                    recovery = engine.recover_space(
                        security,
                        grant.target_space,
                        data_dir=self._service.home.data_dir,
                        install_id=install.install_id,
                        pending_prefix=f"{grant.grant_id}|{grant.target_space}|",
                    )
                    blocked = bool(recovery.unconfirmed)
                    if selection == "keep":
                        sources = []
                    elif selection == "current":
                        sources = [
                            source for source in ledger.sources_for_grant(grant.grant_id)
                            if source.grant_version == grant.version
                        ]
                    else:
                        sources = ledger.sources_for_install(install.install_id)
                    from jiuwen_memory_entry.local.sync.space import space_lock

                    with space_lock(grant.target_space, self._service.home.data_dir):
                        for source in sources:
                            unit_ids = list(dict.fromkeys([*source.refs, *source.pending_refs]))
                            if blocked:
                                retained.extend(unit_ids)
                                continue
                            key = (
                                f"{source.grant_id}|{source.target_space}|"
                                f"{source.root}|{source.item_id}"
                            )
                            for unit_id in unit_ids:
                                ledger.release_refs(key, [unit_id])
                            part_deleted, part_retained = engine.delete_outputs(
                                security, unit_ids, space=source.target_space
                            )
                            deleted.extend(part_deleted)
                            retained.extend(part_retained)
                finally:
                    ledger.close()
                handler.send(
                    200,
                    {"deleted": deleted, "retained": retained},
                    request_id=security.request_id,
                )
        except ConflictError as exc:
            handler.send(409, {"error": str(exc)}, request_id=request_id)
        except AuthenticationError:
            handler.send(401, {"error": "AuthenticationError"}, request_id=request_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("sync revoke cleanup failed")
            handler.send(500, {"error": type(exc).__name__}, request_id=request_id)

    def _local_sync_mirror(self, handler) -> None:
        request_id = self._request_id()
        try:
            with self._security(handler, request_id) as security:
                body = self._json_body(handler)
                if body is None:
                    return
                from types import SimpleNamespace

                from jiuwen_memory_entry.local.capture_filter import (
                    strip_context_blocks,
                )
                from jiuwen_memory_entry.local.install import _load_install
                from jiuwen_memory_entry.local.sync.engine import SyncEngine
                from jiuwen_memory_entry.local.sync.grant import SyncGrant
                from jiuwen_memory_entry.local.sync.ledger import (
                    PendingCleanup,
                    SyncLedger,
                )
                from jiuwen_memory_entry.local.sync.model import (
                    ImportItem,
                    ItemId,
                    RangeKey,
                    ScanResult,
                )
                from jiuwen_memory_entry.local.sync.readers import normalized_digest
                from jiuwen_memory_entry.local.sync.space import space_lock

                policy = self._service.install_policy(security)
                install = _load_install(self._service.home, policy.install_id)
                grant = SyncGrant.from_dict(install.sync or {}) if install else None
                if install is None or grant is None or grant.revoked:
                    handler.send(403, {"error": "SyncNotAllowed"}, request_id=request_id)
                    return
                content = str(body.get("content") or "").strip()
                target = str(body.get("target") or "memory")
                profile = str(body.get("profile") or "default")
                if target not in {"user", "memory"}:
                    handler.send(400, {"error": "unknown mirror target"}, request_id=request_id)
                    return
                valid_profile = all(
                    (
                        profile,
                        "/" not in profile,
                        "\\" not in profile,
                        profile not in {".", ".."},
                    )
                )
                if not valid_profile:
                    handler.send(400, {"error": "invalid mirror profile"}, request_id=request_id)
                    return
                required_type = "profile" if target == "user" else "fact"
                if required_type not in grant.types:
                    handler.send(403, {"error": "SyncNotAllowed"}, request_id=request_id)
                    return
                action = str(body.get("action") or "add")
                if action not in {"add", "delete"}:
                    handler.send(400, {"error": "unknown mirror action"}, request_id=request_id)
                    return
                if not content:
                    handler.send(400, {"error": "missing content"}, request_id=request_id)
                    return
                if not grant.roots:
                    handler.send(403, {"error": "SyncNotAllowed"}, request_id=request_id)
                    return
                cleaned = strip_context_blocks(content)
                if not cleaned:
                    # A host may mirror text that is only the injected recall block;
                    # writing it back would amplify the same memory every turn.
                    handler.send(
                        200,
                        {"ignored": True, "reason": "injected context"},
                        request_id=request_id,
                    )
                    return
                content = cleaned

                def profile_root() -> str:
                    return _mirror_profile_root(grant.roots, profile)

                root = profile_root()
                if target == "memory":
                    item_id = ItemId(
                        "fact", f"{profile}:MEMORY", normalized_digest(content)
                    )
                else:
                    item_id = ItemId(
                        "profile", f"{profile}:USER", normalized_digest(content)
                    )
                source_key = (
                    f"{grant.grant_id}|{grant.target_space}|{root}|{item_id}"
                )
                item = ImportItem(
                    item_id=item_id,
                    text=content,
                    locator=str(item_id),
                    root=root,
                )
                ledger = SyncLedger(self._service.home.data_dir / "local_sync.db")
                try:

                    def current_grant() -> bool:
                        fresh = _load_install(self._service.home, install.install_id)
                        fresh_grant = (
                            SyncGrant.from_dict(fresh.sync or {}) if fresh else None
                        )
                        return bool(
                            fresh is not None
                            and fresh_grant is not None
                            and not fresh_grant.revoked
                            and fresh_grant.grant_id == grant.grant_id
                            and fresh_grant.version == grant.version
                            and fresh_grant.target_space == grant.target_space
                        )

                    def unconfirmed_conflict() -> None:
                        handler.send(
                            409,
                            {
                                "error": "unconfirmed sync operation requires recovery",
                                "conflict": True,
                            },
                            request_id=request_id,
                        )

                    if action == "delete":
                        with file_lock(
                            self._service.sync_lock_path(install.install_id),
                            timeout=0.05,
                            conflict_message="sync already running for this install",
                        ):
                            with space_lock(
                                grant.target_space, self._service.home.data_dir
                            ):
                                if not current_grant():
                                    handler.send(
                                        409,
                                        {"error": "sync grant changed"},
                                        request_id=request_id,
                                    )
                                    return
                                row = ledger.get(install.install_id, source_key)
                                source = ledger.get_source(
                                    install.install_id,
                                    root,
                                    str(item_id),
                                    grant.target_space,
                                )
                                # Forgetting the source would let a later scan repeat the write.
                                if source is not None and source.needs_confirmation:
                                    unconfirmed_conflict()
                                    return
                                unit_ids = list(row.unit_ids) if row else []
                                if source is not None:
                                    unit_ids.extend(source.refs)
                                    unit_ids.extend(source.pending_refs)
                                unit_ids = list(dict.fromkeys(unit_ids))
                                for unit_id in unit_ids:
                                    ledger.release_refs(source_key, [unit_id])
                                    ledger.put_pending(
                                        PendingCleanup(
                                            unit_id,
                                            grant.target_space,
                                            source_key,
                                            "mirror delete",
                                            "",
                                            time.time(),
                                        )
                                    )
                                engine = SyncEngine(
                                    self._service.api,
                                    ledger,
                                    receipt_epoch=self._service.api.receipt_epoch,
                                )
                                deleted, retained = engine.delete_outputs(
                                    security, unit_ids, space=grant.target_space
                                )
                                ledger.delete(install.install_id, source_key)
                                ledger.delete_source(
                                    install.install_id,
                                    root,
                                    str(item_id),
                                    grant.target_space,
                                )
                                handler.send(
                                    200,
                                    {"deleted": deleted, "retained": retained},
                                    request_id=request_id,
                                )
                                return

                    reader = SimpleNamespace(
                        scan=lambda access, *, types, since, limit: ScanResult(
                            items=[item],
                            complete={RangeKey(root, item.kind or "fact"): True},
                        )
                    )
                    access = SimpleNamespace(truncated=(), skipped=())
                    engine = SyncEngine(
                        self._service.api,
                        ledger,
                        lock_path=self._service.sync_lock_path(install.install_id),
                        receipt_epoch=self._service.api.receipt_epoch,
                        grant_check=lambda _grant: current_grant(),
                        isolate_unconfirmed=True,
                    )
                    with file_lock(
                        self._service.sync_lock_path(install.install_id),
                        timeout=0.05,
                        conflict_message="sync already running for this install",
                    ):
                        if not current_grant():
                            handler.send(
                                409,
                                {"error": "sync grant changed"},
                                request_id=request_id,
                            )
                            return
                        report = engine.run_scan(
                            security,
                            install,
                            reader,
                            access,
                            grant,
                            limit=1,
                            install_lock=False,
                            source_lock_path=self._service.sync_source_lock_path(install),
                        )
                    if report.total_unconfirmed:
                        unconfirmed_conflict()
                        return
                    if report.failed or report.truncated:
                        reason = (
                            report.failed[0][1]
                            if report.failed
                            else report.truncated[0]
                        )
                        handler.send(
                            409,
                            {"error": reason, "conflict": True},
                            request_id=request_id,
                        )
                        return
                    row = ledger.get(install.install_id, source_key)
                    unit_ids = list(row.unit_ids) if row is not None else []
                    if not unit_ids:
                        source = ledger.get_source(
                            install.install_id,
                            root,
                            str(item_id),
                            grant.target_space,
                        )
                        if source is not None:
                            unit_ids = list(source.refs)
                    if not unit_ids:
                        handler.send(
                            500,
                            {"error": "mirror write produced no unit"},
                            request_id=request_id,
                        )
                        return
                    handler.send(
                        200,
                        {"unit_ids": unit_ids},
                        request_id=security.request_id,
                    )
                finally:
                    ledger.close()
        except ConflictError as exc:
            handler.send(409, {"error": str(exc), "conflict": True}, request_id=request_id)
        except AuthenticationError:
            handler.send(401, {"error": "AuthenticationError"}, request_id=request_id)
        except (ValueError, TypeError) as exc:
            handler.send(400, {"error": str(exc)}, request_id=request_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("sync mirror failed")
            handler.send(500, {"error": type(exc).__name__}, request_id=request_id)

    def _local_egress(self, handler) -> None:
        request_id = self._request_id()
        try:
            with self._security(handler, request_id) as security:
                report = self._service.egress_report()
                handler.send(200, {"components": report}, request_id=security.request_id)
        except AuthenticationError:
            handler.send(401, {"error": "AuthenticationError"}, request_id=request_id)
        except AgentMemoryError as exc:
            handler.send(400, {"error": type(exc).__name__}, request_id=request_id)

    def _local_swarm_model_defaults(self, handler) -> None:
        """Apply Swarm's current default model through the managed config seam."""
        from functools import partial

        from jiuwen_memory_entry.local.swarm_model import MODEL_FIELDS, persist_swarm_default

        request_id = self._request_id()
        try:
            with self._security(handler, request_id) as security:
                body = self._json_body(handler)
                if body is None:
                    return
                if body.keys() != {"changes"} or not isinstance(body["changes"], dict):
                    raise ValidationError("model defaults require a changes mapping")
                changes = body["changes"]
                if changes.keys() != MODEL_FIELDS or any(
                    not isinstance(value, str) for value in changes.values()
                ):
                    raise ValidationError("invalid Swarm model defaults")
                configuration = self.configuration
                update_defaults = getattr(configuration, "update_defaults", None)
                if not callable(update_defaults):
                    raise ValidationError("model configuration management is unavailable")
                result = update_defaults(
                    changes, security=security,
                    persist=partial(persist_swarm_default, self._service.home),
                )
                handler.send(200, result, request_id=security.request_id)
        except AuthenticationError:
            handler.send(401, {"error": "AuthenticationError"}, request_id=request_id)
        except PermissionDeniedError:
            handler.send(403, {"error": "PermissionDeniedError"}, request_id=request_id)
        except AgentMemoryError as exc:
            handler.send(400, {"error": type(exc).__name__}, request_id=request_id)
        except Exception as exc:  # noqa: BLE001 - Keep model credentials out of diagnostics.
            logger.warning("Swarm model default update failed (%s)", type(exc).__name__)
            handler.send(500, {"error": "InternalError"}, request_id=request_id)

    def _local_hook(self, handler) -> None:
        from contextlib import ExitStack

        request_id = self._request_id()
        try:
            with self._security(handler, request_id) as security:
                body = self._json_body(handler)
                if body is None:
                    return
                request_model = body.pop("request_model", None)
                with ExitStack() as stack:
                    if request_model is not None:
                        if not handler.path.endswith("/capture") or not (
                            self._service.is_connected_swarm(security) and self.configuration
                        ):
                            raise PermissionDeniedError(
                                "request models require connected Swarm capture"
                            )
                        if not isinstance(request_model, dict):
                            raise ValidationError("invalid capture model")
                        try:
                            stack.enter_context(
                                self.configuration.request_model(request_model, security=security)
                            )
                        except (ValidationError, ValueError):
                            logger.warning("Swarm capture model unavailable; using service default")
                    status, payload = self._service.handle_hook(handler.path, body, security)
                handler.send(status, payload, request_id=security.request_id)
        except AuthenticationError:
            handler.send(401, {"error": "AuthenticationError"}, request_id=request_id)
        except PermissionDeniedError:
            handler.send(403, {"error": "PermissionDeniedError"}, request_id=request_id)
        except ValidationError as exc:
            handler.send(400, {"error": str(exc)}, request_id=request_id)
        except ConflictError as exc:
            handler.send(
                409, {"error": "ConflictError", "message": str(exc)}, request_id=request_id,
            )
        except Exception as exc:  # noqa: BLE001 - a hook must never reset the connection
            logger.exception("hook request failed: %s", type(exc).__name__)
            handler.send(
                500,
                {"error": "InternalError", "message": type(exc).__name__},
                request_id=request_id,
            )


def harden_private_paths(home: MemoryHome) -> None:
    """Make the data tree owner-only, including installs created by older versions.

    ``init_home`` writes 0700 directories for new installs, but an upgraded install keeps
    its previous modes. The service is the one place every installation passes through,
    so repair the tree here: the umask keeps future SQLite/WAL files private, and the
    explicit chmods fix what already exists.
    """
    if os.name != "nt":
        os.umask(0o077)
    for directory in (home.root, home.run_dir, home.installs_dir, home.data_dir):
        _restrict(directory, 0o700)
    if not home.data_dir.is_dir():
        return
    for path in home.data_dir.iterdir():
        if path.is_symlink() or not path.is_file():
            continue
        _restrict(path, 0o600)


def _restrict(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError as exc:  # a missing or read-only path must not stop startup
        logger.warning("cannot restrict %s: %s", path, exc)


def _preferred_port_path(home) -> Path:
    return home.run_dir / "preferred-port"


def read_preferred_port(home) -> int:
    try:
        port = int(_preferred_port_path(home).read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return 0
    return port if 0 < port < 65536 else 0


def write_preferred_port(home, port: int) -> None:
    path = _preferred_port_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(f"{port}\n", encoding="ascii")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


@dataclass(frozen=True)
class _LocalAgentImportTarget:
    """Adapt Local installation records to the Portal import manager."""

    scope: Scope
    token_db: str
    target_install_id: str
    child_runner: Callable | None = None

    @property
    def memory_scope(self) -> Scope:
        return self.scope

    @property
    def requires_private_import_storage(self) -> bool:
        return True

    @staticmethod
    def prepare_home(_home: MemoryHome) -> None:
        return None

    def installation_active(self, home: MemoryHome, security: RequestSecurityContext) -> bool:
        install_id = self.target_install_id
        install = _load_install(home, install_id)
        if install is None or install.state != STATE_CONNECTED:
            return False
        if (install.actor.org, install.project, install.actor.user) != (
            self.scope.org, self.scope.space, self.scope.user,
        ):
            return False
        token_path = home.installs_dir / install_id / "token"
        try:
            token = token_path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return False
        store = LocalTokenStore(self.token_db)
        try:
            auth = store.resolve(token) if token else None
            if auth is None or auth.actor != install.actor:
                return False
            return (
                (auth.credential_id, auth.actor, auth.role)
                == (security.auth.credential_id, security.auth.actor, security.auth.role)
                and store.install_for_digest(auth.credential_id) == install_id
            )
        finally:
            store.close()

    def source_roots(self, home: MemoryHome, source_key: str):
        from jiuwen_memory_entry.local.portal_catalog import ImportSource

        try:
            run = self.child_runner or subprocess.run
            completed = run(
                [
                    sys.executable, "-m", "jiuwen_memory_entry.local.portal_agents",
                    str(home.root), "sources", source_key,
                ],
                env=home.worker_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=60,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if completed.returncode:
            return None
        try:
            result = json.loads(completed.stdout)
        except (TypeError, ValueError):
            return None
        if not isinstance(result, dict) or result.get("install_id") != source_key:
            return None
        host = result.get("host")
        if not isinstance(host, str) or host not in HOSTS:
            return None
        roots, types = result.get("roots"), result.get("types")
        projects = result.get("workbuddy_projects", [])
        for values in (roots, types, projects):
            if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
                return None
        return ImportSource(source_key, host, tuple(roots), tuple(types), tuple(projects))


@dataclass(frozen=True)
class _PortalImportKey:
    """Identifies one target installation and its bounded import Scope."""

    install_id: str
    org: str
    space: str
    user: str
    agent: str
    session: str


class LocalService:
    """One resident service process for a data directory."""

    def __init__(
        self,
        home: MemoryHome,
        *,
        clock=time.monotonic,
        port: int = 0,
        space_maintenance: SpaceMaintenancePort | None = None,
    ) -> None:
        from jiuwen_memory_entry.local.portal_agents import PortalAgentConnections, is_operator
        from jiuwen_memory_entry.local.portal_imports import PortalImportActivity
        from jiuwen_memory_entry.local.sync.tasks import SyncTaskManager, SyncTaskStore

        self.home = home
        self._stop = threading.Event()
        self._swarm_generation = ""
        self._sync_tasks = SyncTaskManager(
            SyncTaskStore(home.data_dir / "local_sync_tasks.db"),
            stopping=lambda: bool(self._swarm_generation) and self._stop.is_set(),
        )
        self._portal_import_lock = threading.Lock()
        self._portal_import_activity = PortalImportActivity()
        self._portal_imports: dict[_PortalImportKey, object] = {}
        self._swarm_ready = False
        self._worker_check_failed = False
        self._listener = None
        self._swarm_suspended = False
        self._shutdown_deadline = 0.0
        self._worker_monitor: threading.Thread | None = None
        self._shutdown_stage = ""
        self._swarm_pending: list[str] = []
        self.agent_connections = PortalAgentConnections(
            home, lambda security, _operation: is_operator(security, self.token_db()),
            operator_homes=True, before_disconnect=self._portal_import_activity.before_disconnect,
            operator_token_db=self.token_db,
            stopping=self._stop, worker_generation=lambda: self._swarm_generation,
            activity=self._portal_import_activity, child_runner=self._run_agent_operation,
        )
        self.nonce = secrets.token_hex(16)
        self._portal_sessions = BrowserSessions()
        self.detached = os.environ.get("JIUWEN_MEMORY_DETACHED", "session")
        self._clock = clock
        self._port = port
        self._preferred_port = port or read_preferred_port(home)
        self._server: HttpServer | None = None
        self._space_maintenance = space_maintenance
        self._settings: dict = {}
        self._leases: dict[str, float] = {}
        self._lock = threading.Lock()
        self._in_flight = 0
        self._idle_since = clock()
        self._reloading = False
        # reload 请求代数：请求时递增；服务完成一次 reload、新 runtime 可服务后
        # 把 generation 推进到当前请求值，使 step_reload 不会在 reloading 翻转的
        # 窗口里提前返回。
        self._reload_requested = 0
        self._reload_generation = 0
        self._reload = threading.Event()
        self._recovery_stop: threading.Event | None = None
        self._recovery_thread: threading.Thread | None = None
        self._recall_executor: RecallExecutor | None = None
        self._profile_recall_executor: RecallExecutor | None = None
        self._summary_recall_executor: RecallExecutor | None = None
        self._space_recall_executor: RecallExecutor | None = None
        self._sync_stop: threading.Event | None = None
        self._sync_thread: threading.Thread | None = None
        self._sync_last: dict[str, float] = {}
        self._scan_stop: threading.Event | None = None
        self._scan_thread: threading.Thread | None = None
        self._scan_proc: subprocess.Popen | None = None
        self._agent_children: set[subprocess.Popen] = set()
        self._child_lock = threading.Lock()
        self._httpd: object | None = None
        self._turns: TurnStore | None = None

    # -- state helpers --------------------------------------------------------- #

    @property
    def api(self):
        return self._server.api if self._server is not None else None

    @property
    def server(self):
        return self._server

    @property
    def settings(self):
        return self._settings

    @property
    def preferred_port(self) -> int:
        return self._preferred_port

    def install_policy(self, security):
        return self._install_policy(security)

    def agent_import_binding(self, security, write_scope):
        """Bind history import to the target install selected by an Operator Portal."""
        from jiuwen_memory_entry.local.portal_agents import operator_destination

        try:
            destination = operator_destination(
                self.home, security, self.token_db(), write_scope,
            )
        except (AgentMemoryError, OSError, ValueError):
            return None
        if destination is None:
            return None
        target_security, target_scope = destination
        try:
            policy = self._install_policy(target_security)
        except (AgentMemoryError, OSError, ValueError):
            return None
        install = _load_install(self.home, policy.install_id)
        if (
            install is None
            or install.state != STATE_CONNECTED
            or target_security.auth.actor != install.actor
        ):
            return None
        imports = self._portal_import_manager(policy.install_id, target_scope)
        return imports, target_security, target_scope

    @staticmethod
    def _portal_import_key(install_id: str, target_scope: Scope) -> _PortalImportKey:
        return _PortalImportKey(
            install_id=install_id,
            org=target_scope.org,
            space=target_scope.space,
            user=target_scope.user,
            agent=target_scope.agent,
            session=target_scope.session,
        )

    def _portal_import_manager(self, install_id: str, target_scope: Scope):
        from jiuwen_memory_entry.local.portal_imports import PortalAgentImports

        key = self._portal_import_key(install_id, target_scope)
        with self._portal_import_lock:
            current = self._portal_imports.get(key)
            if current is not None:
                return current

            target = _LocalAgentImportTarget(
                target_scope, self.token_db(), install_id, self._run_agent_operation,
            )
            project = Scope(org=target_scope.org, space=target_scope.space)

            def authorize(current_security, operation):
                auth = getattr(current_security, "auth", None)
                if operation not in {"read", "write"}:
                    return False
                if auth is None:
                    return False
                if auth.auth_method != "local_token":
                    return False
                if auth.delegation_id:
                    return False
                try:
                    policy = self._install_policy(current_security)
                except (AgentMemoryError, OSError, ValueError):
                    return False
                return policy.install_id == install_id and target.installation_active(
                    self.home, current_security,
                )

            def readers(operator):
                return self._shared_space_readers(
                    project, _operator_management_context(operator),
                )

            configuration = self._server.configuration if self._server is not None else None
            imports = PortalAgentImports(
                self.home,
                target,
                self.api,
                authorize,
                memory_settings=self._settings.get("memory_api"),
                configuration=configuration,
                experience_enabled=isinstance(
                    ((self._settings.get("memory_api") or {}).get("globals") or {})
                    .get("experience"), dict,
                ),
                activity=self._portal_import_activity,
                shared_scope=project if self._supports_project_shared_memory() else None,
                readers=readers,
            )
            self._portal_imports[key] = imports
            return imports

    def _shared_space_readers(self, scope: Scope, security):
        from datetime import UTC, datetime

        members = self.api.list_space_members(
            scope.org, scope.space, security=security
        )
        now = datetime.now(UTC)
        rows = []
        for member in members:
            expires = member.expires_at
            if expires is not None and expires.tzinfo is None:
                expires = expires.replace(tzinfo=UTC)
            if expires is not None and expires <= now:
                continue
            role = getattr(member.content_role, "value", str(member.content_role))
            if role == "none":
                continue
            rows.append({
                "scope": asdict(member.scope),
                "content_role": role,
            })
        return sorted(
            rows,
            key=lambda row: (
                row["scope"]["org"],
                row["scope"]["space"],
                row["scope"]["user"],
                row["scope"]["agent"],
            ),
        )

    def _prepare_import_close(self):
        with self._portal_import_lock:
            managers = tuple(self._portal_imports.values())
            prepared = self._portal_import_activity.prepare_close(managers)
            self._portal_imports.clear()
            return prepared

    def recover_space_admin(self, org: str, space: str, actor: Scope) -> None:
        maintenance = self._space_maintenance
        if maintenance is None:
            raise ValidationError("space maintenance capability is not assembled")
        maintenance.recover_admin(org, space, actor)

    def ensure_space_membership(self, org: str, space: str, actor: Scope) -> dict:
        """Create the space owner or add the actor as a contributor."""
        maintenance = self._space_maintenance
        if maintenance is None:
            raise ValidationError("space maintenance capability is not assembled")
        return maintenance.ensure_membership(org, space, actor)

    def sync_lock_path(self, install_id: str) -> Path:
        return self.home.installs_dir / install_id / "sync.lock"

    def sync_source_lock_path(self, install) -> Path | None:
        """Return the execution lock shared with Portal imports of this history."""
        from jiuwen_memory_entry.local.portal_catalog import import_target

        keys = {
            import_target(ref) for ref in covered_instances(install) if ref.config_root
        }
        return source_sync_lock_path(self.home, keys.pop()) if len(keys) == 1 else None

    def sync_credentials_valid(self, security, install_id: str) -> bool:
        """Revalidate the accepted credential against the current token registry."""
        token = (self.home.installs_dir / install_id / "token").read_text(
            encoding="utf-8",
        ).strip()
        store = LocalTokenStore(self.token_db())
        try:
            current = store.resolve(token)
        finally:
            store.close()
        if current is None:
            return False
        if (
            current.credential_id != security.auth.credential_id
            or current.actor != security.auth.actor
            or current.role != security.auth.role
        ):
            return False
        return (
            current.auth_method == security.auth.auth_method == "local_token"
            and not security.auth.delegation_id
        )

    def sync_grant_check(self, install, grant, *, security=None):
        from jiuwen_memory_entry.local.install import _load_install
        from jiuwen_memory_entry.local.sync.grant import SyncGrant

        def check(_current=None) -> bool:
            if self._swarm_generation and self._stop.is_set():
                return False
            fresh = _load_install(self.home, install.install_id)
            fresh_grant = SyncGrant.from_dict(fresh.sync or {}) if fresh else None
            if fresh is None:
                return False
            if fresh.state != STATE_CONNECTED or fresh.actor != install.actor:
                return False
            if security is not None and not self.sync_credentials_valid(
                security, install.install_id,
            ):
                return False
            if fresh_grant is None or fresh_grant.revoked:
                return False
            return (
                fresh_grant.grant_id == grant.grant_id
                and fresh_grant.version == grant.version
                and fresh_grant.target_space == grant.target_space
            )

        return check

    @property
    def sync_tasks(self):
        return self._sync_tasks

    def run_sync_task(
        self, security, install, grant, plan, *, since=None, limit=None,
        progress_callback=None,
    ):
        """Run an accepted sync after revalidating its installation and grant."""
        from jiuwen_memory_entry.local.install import _load_install
        from jiuwen_memory_entry.local.sync.access import SourceAccess
        from jiuwen_memory_entry.local.sync.engine import SyncEngine
        from jiuwen_memory_entry.local.sync.grant import SyncGrant
        from jiuwen_memory_entry.local.sync.ledger import SyncLedger
        from jiuwen_memory_entry.local.sync.plan import PLANS
        from jiuwen_memory_entry.local.sync.readers import READERS

        consume_plan = True
        try:
            if not self.sync_credentials_valid(security, install.install_id):
                return {"failed": [["", "SyncAuthorizationChanged"]]}
            policy = self._install_policy(security)
            fresh = _load_install(self.home, install.install_id)
            fresh_grant = SyncGrant.from_dict(fresh.sync or {}) if fresh else None
            if policy.install_id != install.install_id or fresh is None:
                return {"failed": [["", "SyncAuthorizationChanged"]]}
            if fresh.state != STATE_CONNECTED or fresh.actor != install.actor:
                return {"failed": [["", "SyncAuthorizationChanged"]]}
            if fresh_grant is None or fresh_grant.revoked or fresh_grant != grant:
                return {"failed": [["", "SyncAuthorizationChanged"]]}
            current_plan = PLANS.get(plan.plan_id)
            if current_plan is None or current_plan != plan:
                return {"failed": [["", "SyncPlanExpired"]]}
            if self.api is None:
                raise RuntimeError("memory runtime is unavailable")
            ledger = SyncLedger(self.home.data_dir / "local_sync.db")
            try:
                engine = SyncEngine(
                    self.api,
                    ledger,
                    lock_path=self.sync_lock_path(install.install_id),
                    receipt_epoch=self.api.receipt_epoch,
                    grant_check=self.sync_grant_check(install, grant, security=security),
                    isolate_unconfirmed=True,
                )
                reader_factory = READERS.get(install.host)
                if reader_factory is None:
                    return {"failed": [["", "SyncReaderUnavailable"]]}
                report = engine.run_scan(
                    security,
                    install,
                    reader_factory(),
                    SourceAccess(grant),
                    grant,
                    since=since,
                    limit=limit,
                    plan=plan,
                    source_lock_path=self.sync_source_lock_path(install),
                    progress_callback=progress_callback,
                )
                return report.as_dict()
            finally:
                ledger.close()
        except ConflictError:
            consume_plan = False
            raise
        finally:
            if consume_plan:
                PLANS.pop(plan.plan_id)

    @property
    def reloading(self) -> bool:
        return self._reloading

    @property
    def reload_generation(self) -> int:
        return self._reload_generation

    def reload_deferred(self) -> bool:
        with self._portal_import_activity.lock:
            return bool(
                self._portal_import_activity.reload_pending
                and (self._portal_import_activity.busy() or self._portal_import_activity.restoring)
            )

    def touch(self) -> None:
        with self._lock:
            self._idle_since = self._clock()

    @contextmanager
    def in_flight(self) -> Iterator[None]:
        """Count one in-flight request for the lifetime of the ``with`` block."""
        with self._lock:
            self._in_flight += 1
        try:
            yield
        finally:
            with self._lock:
                self._in_flight = max(0, self._in_flight - 1)

    def lease(self, client_id: str) -> None:
        with self._lock:
            self._leases[client_id] = self._clock() + LEASE_SECONDS

    def release(self, client_id: str) -> None:
        with self._lock:
            self._leases.pop(client_id, None)

    def _live_leases(self) -> int:
        now = self._clock()
        with self._lock:
            expired = [key for key, expiry in self._leases.items() if expiry <= now]
            for key in expired:
                del self._leases[key]
            return len(self._leases)

    def request_reload(self) -> int:
        activity = self._portal_import_activity
        with activity.lock, self._lock:
            self._reload_requested += 1
            target = self._reload_requested
            activity.reload_pending = True
            self._reloading = not activity.busy() and not activity.restoring
            self._reload.set()
        return target

    def request_stop(self) -> None:
        if self._swarm_generation and not self._shutdown_deadline:
            self._shutdown_deadline = time.monotonic() + _SWARM_SHUTDOWN_SECONDS
        self._stop.set()

    def egress_report(self) -> list[dict]:
        from jiuwen_memory.api import EgressInventory

        return EgressInventory.from_settings(
            self._settings.get("memory_api") or {}
        ).as_list()

    def token_db(self) -> str:
        """Return the local token registry path used by request authentication."""
        params = (
            (self._settings.get("memory_api") or {})
            .get("authenticator", {})
            .get("default", {})
            .get("params", {})
        )
        return str(params.get("db_path") or (self.home.data_dir / "tokens.db"))

    def _install_policy(self, security) -> InstallPolicy:
        store = LocalTokenStore(self.token_db())
        try:
            install_id = store.install_for_digest(security.auth.credential_id)
        finally:
            store.close()
        if not install_id:
            raise ValidationError("the presented token is not registered to an install")
        record = _read_record(_install_dir(self.home, install_id) / "install.json")
        if not record:
            raise ValidationError("install record is missing")
        org = str((self._settings.get("local") or {}).get("org", "local"))
        project = str(record.get("project") or "")
        host = str(record.get("host", ""))
        return InstallPolicy(
            install_id=install_id,
            connector_id=str(record.get("connector_id", install_id)),
            capture=effective_capture(host, record.get("capture")),
            fixed_project=project or None,
            projects=(project,) if project else (),
            org=org,
            actor=security.auth.actor,
            host=host,
        )

    def turn_store(self) -> TurnStore:
        if self._turns is None:
            self._turns = TurnStore(self.home.data_dir / "local_turns.db")
        return self._turns

    def handle_hook(self, path: str, body: dict, security) -> tuple[int, dict]:
        server = self._server
        api = server.api if server is not None else None
        if api is None:
            raise ValidationError("service is not assembled")
        from jiuwen_memory_entry.local.portal_agents import ordinary_hook_destination

        policy = self._install_policy(security)
        spec = HOSTS.get(policy.host)
        scene_backend = spec.hook_scene() if spec and spec.hook_scene else None
        hook = HookService(
            api,
            self.turn_store(),
            policy,
            ordinary_destination=ordinary_hook_destination(
                self.home, self.token_db(), security, policy,
            ),
            experience_enabled=isinstance(
                ((self._settings.get("memory_api") or {}).get("globals") or {})
                .get("experience"), dict,
            ),
            executor=self._recall_executor,
            profile_executor=self._profile_recall_executor,
            summary_executor=self._summary_recall_executor,
            space_executor=self._space_recall_executor,
            bind_collective=getattr(server, "bind_request_collective", None),
            scene_backend=scene_backend,
            shared_project_recall_allowed=self.shared_project_recall_allowed,
            classify_task_document=getattr(server, "classify_task_document", None),
            write_captured_task_document=getattr(server, "write_captured_task_document", None),
        )
        if path.endswith("/retry"):
            return 200, self._capture_payload(
                hook.retry(security, str(body.get("local_op_id", "")))
            )
        if path.endswith(("/bind-task", "/complete-task")):
            if policy.host != "jiuwenswarm":
                raise PermissionDeniedError("a connected JiuwenSwarm installation is required")
            project, _, _ = server.scene_install(security, policy=policy)
            allowed_fields = {"host_session_id", "task_id", "turn_id"}
            completing = path.endswith("/complete-task")
            if completing:
                allowed_fields.add("reason")
            has_extra_fields = bool(body.keys() - allowed_fields)
            values_are_strings = all(isinstance(value, str) for value in body.values())
            if has_extra_fields or not values_are_strings:
                raise ValidationError("invalid Swarm task binding request")
            host_session_id = body.get("host_session_id", "")
            task_id = body.get("task_id", "")
            if not host_session_id.strip() or not task_id.strip():
                raise ValidationError("invalid Swarm task binding request")
            if completing:
                return 200, hook.complete_swarm_task(
                    security, project, host_session_id.strip(), task_id.strip(),
                    body.get("turn_id", "").strip(), body.get("reason", "").strip(),
                )
            return 200, hook.bind_swarm_task(
                security, project, host_session_id.strip(), task_id.strip(),
                body.get("turn_id", "").strip(),
            )
        host_session_id = str(body.get("host_session_id", "")).strip()
        turn_id = str(body.get("turn_id", "")).strip()
        prompt = body.get("prompt")
        if not host_session_id or not turn_id or not isinstance(prompt, str):
            raise ValidationError("host_session_id, turn_id and prompt are required")
        if path.endswith("/recall"):
            scene = None
            if "scene" in body:
                if scene_backend is None:
                    raise PermissionDeniedError("This installation does not support Hook scenes")
                project, _, _ = server.scene_install(security)
                if body.get("project") not in (None, "", project):
                    raise PermissionDeniedError("Hook scene is outside the installed project")
                scene = scene_backend.parse_scene(body["scene"])
            result = hook.recall(
                security,
                RecallRequest(
                    host_session_id=host_session_id,
                    turn_id=turn_id,
                    prompt=prompt,
                    project=body.get("project"),
                    duty=body.get("duty"),
                    top_k=body.get("top_k"),
                    scene=scene,
                ),
            )
            return 200, {
                "status": result.status,
                "view": result.view,
                "candidates": result.candidates,
                "notice": result.notice,
            }
        answer = body.get("answer")
        if not isinstance(answer, str):
            raise ValidationError("answer is required for capture")
        sources = body.get("sources")
        if sources is not None and not _valid_turn_sources(sources):
            raise ValidationError("invalid Hook turn sources")
        route = body.get("scene_route")
        if route is not None and (
            not isinstance(route, str) or not re.fullmatch("[0-9a-f]{64}", route)
        ):
            raise ValidationError("invalid Hook scene route")
        result = hook.capture(
            security,
            CaptureRequest(
                host_session_id=host_session_id,
                turn_id=turn_id,
                prompt=prompt,
                answer=answer,
                project=body.get("project"),
                sources=sources,
                scene_route=route,
                steps=body.get("steps"),
            ),
        )
        if result.status == "committed":
            register_profile = getattr(server, "register_profile_owner", None)
            if register_profile is not None:
                register_profile(security)
        return 200, self._capture_payload(result)

    @staticmethod
    def _capture_payload(result) -> dict:
        return {
            "status": result.status,
            "local_op_id": result.local_op_id,
            "refs": result.refs,
            "operation_id": result.operation_id,
            "reason": result.reason,
            "next_actions": result.next_actions,
        }

    # -- assembly and lifecycle ------------------------------------------------ #

    def _assemble(self) -> HttpServer:
        if not self.home.service_config.exists():
            raise ValidationError(
                f"service is not initialized: run `jiuwen-memory init` first ({self.home.root})"
            )
        from jiuwen_memory_entry.local.swarm_model import load_service_settings

        settings = load_service_settings(self.home)
        memory = settings.get("memory_api", {})
        pipeline = (memory.get("pipeline") or {}).get("default")
        writes_document = (memory.get("globals") or {}).get("write_document") is True
        keeps_metadata_target = pipeline is None or (
            isinstance(pipeline, dict) and pipeline.get("target") == "metadata"
        )
        if writes_document and keeps_metadata_target:
            for spec in HOSTS.values():
                if spec.document_pipelines is not None:
                    memory = spec.document_pipelines(memory)
            from jiuwen_memory_adapter.jiuwenswarm.pipeline_profiles import (
                configure_local_experience,
            )

            configure_local_experience(memory, self.home.data_dir, drafts_only=True)
            settings = {**settings, "memory_api": memory}
            self._settings = settings
            return self._assemble_document_server(settings)
        self._settings = settings
        return self._build_server(settings)

    def _assemble_document_server(self, settings):
        from jiuwen_memory.api import VideoAssemblyError
        from jiuwen_memory_entry.local.swarm_video import prepare_video

        memory = settings["memory_api"]
        try:
            video = prepare_video(self.home, memory)
        except VideoAssemblyError as exc:
            logger.warning("Local video unavailable at configuration: %s", exc)
            return self._build_server(settings)
        if video is not None and not video.degraded:
            try:
                video.validate_candidate(memory)
                return self._build_server({**settings, "memory_api": video.memory}, video)
            except VideoAssemblyError as exc:
                logger.warning(
                    "Local video unavailable at runtime: %s (%s)",
                    exc, type(exc.__cause__).__name__,
                )
                video.degraded = True
        return self._build_server(settings, video)

    def _build_server(self, settings, video=None) -> HttpServer:
        from functools import partial

        from jiuwen_memory.api import VideoAssemblyError

        config = HttpServer.resident_config(load_config([settings]))
        managed = video is not None and not video.degraded
        runtime = self._assemble_runtime(config, managed_video=managed)
        server = None
        try:
            server = _LocalHttpServer(
                config,
                runtime,
                runtime.security_runtime,
                service=self,
                portal_sessions=self._portal_sessions,
                stopping=self._stop,
            )
            if video is not None:
                try:
                    server.configure_video_models(
                        video.store, partial(video.authorize, self),
                        embedding_defaults=video.embedding_defaults,
                        embedding_guard=video.guard, recovery=video.degraded,
                    )
                except Exception as exc:
                    if managed:
                        raise VideoAssemblyError("video settings initialization failed") from exc
                    logger.warning(
                        "Local video unavailable at settings (%s); restore video-models.db "
                        "and its key from backup", type(exc).__name__,
                    )
        except BaseException:
            if server is None:
                runtime.close(wait=True)
            else:
                server.close(wait=True)
            raise
        self._space_maintenance = runtime.space_maintenance
        server.portal_enabled = True
        return server

    def _authorize_model_configuration(self, security, operation: str) -> bool:
        """Allow model settings to the local operator and connected JiuwenSwarm only."""
        if (
            operation not in {"read", "write"}
            or security.auth.auth_method != "local_token"
            or security.auth.delegation_id
        ):
            return False
        from jiuwen_memory_entry.local.portal_agents import is_operator

        if is_operator(security, self.token_db()):
            return True
        return self.is_connected_swarm(security)

    def is_connected_swarm(self, security) -> bool:
        """Validate the credential against a connected JiuwenSwarm installation."""
        try:
            policy = self._install_policy(security)
        except (AgentMemoryError, OSError, ValueError):
            return False
        if policy.host != "jiuwenswarm":
            return False
        record = _read_record(_install_dir(self.home, policy.install_id) / "install.json")
        return bool(record and record.get("state") == STATE_CONNECTED)

    def shared_project_recall_allowed(self, security, scope: Scope) -> bool:
        """Allow the extra shared read only when the assembly declares that capability."""
        if not self._supports_project_shared_memory():
            return False
        try:
            policy = self._install_policy(security)
        except (AgentMemoryError, OSError, ValueError):
            return False
        install = _load_install(self.home, policy.install_id)
        actor = security.auth.actor
        return bool(
            policy.host == "jiuwenswarm"
            and install is not None
            and install.state == STATE_CONNECTED
            and actor == install.actor
            and scope.org == actor.org
            and scope.space == install.project
            and scope.user == actor.user
        )

    def _supports_project_shared_memory(self) -> bool:
        api = self.api
        return api is not None and api.supports_project_shared_memory()

    def _assemble_runtime(self, config, *, managed_video=False):
        memory = config.settings.get("memory_api")
        from jiuwen_memory.api import (
            assemble_managed_server_runtime,
            assemble_server_runtime,
            document_llm_instances,
            open_file_overlay,
        )

        store = open_file_overlay(memory, [str(self.home.service_config.resolve())])
        if store is None:
            logger.warning(
                "model configuration management unavailable: "
                "service config has no persistent overlay"
            )
            return assemble_server_runtime(config=memory)
        instances = document_llm_instances(memory)
        if managed_video:
            instances = [name for name in instances if name != "video_vision"]
        return assemble_managed_server_runtime(
            config=memory,
            store=store,
            llm_instances=instances,
            authorize=self._authorize_model_configuration,
        )

    def bind_server(self, server: HttpServer):
        port = self._port or self._preferred_port
        try:
            httpd = _BoundedThreadingHTTPServer(
                ("127.0.0.1", port), server.handler_cls()
            )
        except OSError as exc:
            if port == 0:
                raise
            logger.warning(
                "cannot bind preferred local port %s (%s); selecting a new port", port, exc,
            )
            httpd = _BoundedThreadingHTTPServer(
                ("127.0.0.1", 0), server.handler_cls()
            )
        httpd.daemon_threads = True
        self._port = httpd.server_address[1]
        self._preferred_port = self._port
        try:
            write_preferred_port(self.home, self._port)
        except OSError as exc:
            logger.warning("cannot record preferred local port %s: %s", self._port, exc)
        return httpd

    def _publish(self) -> None:
        discovery.write_discovery(
            self.home,
            discovery.Discovery(
                pid=os.getpid(),
                port=self._port,
                protocol=discovery.PROTOCOL_VERSION,
                instance_nonce=self.nonce,
                home=self.home.canonical,
                started_at=time.time(),
                detached=self.detached,
            ),
        )

    def _resident(self) -> bool:
        globals_ = (self._settings.get("memory_api") or {}).get("globals") or {}
        write_document = globals_.get("write_document")
        watch_document = globals_.get("watch_document")
        if write_document and watch_document is not False:
            return True
        return bool(self._settings.get("dreaming"))

    async def experience_dreaming_ready(self) -> bool:
        """Defer scheduled experience work during a history import or runtime reload."""
        return not (
            self.reloading or self._portal_import_activity.reload_pending
            or self._portal_import_activity.busy()
        )

    def should_exit_idle(self) -> bool:
        """Return whether the service can stop after its idle timeout."""
        if self._swarm_generation:
            return False
        scan_worker = self._scan_proc
        if self.agent_connections.busy or (scan_worker is not None and scan_worker.poll() is None):
            return False
        if self._portal_import_activity.busy() or self._portal_import_activity.reload_pending:
            return False
        if self._resident():
            return False
        server = self._server
        if self._live_leases() or (
            server is not None and server.portal_sessions.has_active_sessions()
        ):
            return False
        scan_worker = self._scan_proc
        if scan_worker is not None and scan_worker.poll() is None:
            return False
        if self._in_flight:
            return False
        if self._sync_tasks.active:
            return False
        with self._lock:
            idle_for = self._clock() - self._idle_since
        return idle_for >= IDLE_EXIT_SECONDS

    def _should_exit_idle(self) -> bool:
        """Backward-compatible internal name for lifecycle checks."""
        return self.should_exit_idle()

    def _can_serve(self) -> bool:
        if self._stop.is_set():
            return False
        generation = self._swarm_generation
        if not generation:
            return True
        try:
            if _worker_alive(self.home, generation):
                return not self._stop.is_set()
        except (OSError, ValueError) as exc:
            logger.error("Worker ownership check failed (%s)", type(exc).__name__)
            self._worker_check_failed = True
            self._swarm_pending.append("worker_identity")
        self.request_stop()
        return False

    def _check_worker(self) -> None:
        if not self._can_serve() or not self._swarm_generation or self._swarm_ready:
            return
        if self.agent_connections.start_scan_schedule() and self._can_serve():
            _publish_swarm(self.home, self._swarm_generation, self.nonce, "ready")
            self._swarm_ready = True

    def _monitor_worker(self, finished: threading.Event) -> None:
        # A reload can block in the old runtime's close(). Keep both ownership
        # detection and the single shutdown deadline independent of that thread.
        while not self._stop.wait(0.1):
            if finished.is_set():
                return
            if not self._can_serve():
                break
        if not finished.wait(max(0.0, self._shutdown_deadline - time.monotonic())):
            self._shutdown_timeout()

    @contextmanager
    def _monitor_service_lifetime(self):
        # Only a dedicated -m child may exit the process, never an embedding host.
        if __name__ != "__main__" or not self._swarm_generation:
            yield
            return
        finished = threading.Event()
        self._worker_monitor = threading.Thread(
            target=self._monitor_worker, args=(finished,), name="swarm-worker-monitor", daemon=True,
        )
        self._worker_monitor.start()
        try:
            yield
        finally:
            finished.set()
            self._worker_monitor.join()

    def _shutdown_timeout(self) -> None:
        # A blocked model call cannot be cancelled safely from another thread.
        # Keep the runtime lock until process death. Startup reconciles unfinished work.
        try:
            pending = [*self._swarm_pending, "shutdown_timeout"]
            # Never take a task or import lock on the timeout thread.
            if self._shutdown_stage:
                pending.append(self._shutdown_stage)
            if not self._swarm_suspended:
                pending.append("client_cleanup")
            _publish_swarm(self.home, self._swarm_generation, self.nonce, "failed", pending=pending)
        finally:
            _exit(1)

    def _suspend_swarm(self) -> None:
        if self._swarm_suspended or not self._swarm_generation:
            return
        self.request_stop()
        deadline = time.monotonic() + _AGENT_DRAIN_SECONDS
        # Let writers leave their item boundary and release sync.lock before rollback.
        while True:
            scan = self._scan_proc
            agents = self.agent_connections.busy or (scan is not None and scan.poll() is None)
            writers = self._sync_tasks.active or self._portal_import_activity.busy()
            if not agents and not writers:
                break
            if time.monotonic() >= deadline:
                if agents:
                    self._swarm_pending.append("agent_operations")
                break
            time.sleep(0.05)
        # A late spawn either observes _stop or registers its handle under this lock.
        with self._child_lock:
            children = (self._scan_proc, *self._agent_children)
        for child in children:
            if child is not None and child.poll() is None:
                try:
                    self._reap_child(child)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    logger.error("Could not stop Agent subprocess (%s)", type(exc).__name__)
                    self._swarm_pending.append("agent_subprocess")
        try:
            # Leave time to close the runtime and publish the shutdown result.
            retry_until = min(
                time.monotonic() + _AGENT_CLEANUP_RETRY_SECONDS, self._shutdown_deadline - 1.0,
            )
            with _cleanup_window(retry_until):
                self._swarm_pending.extend(_suspend_clients(self.home))
        except Exception as exc:  # noqa: BLE001 - still release storage and the listening port
            logger.error("Swarm client cleanup incomplete (%s)", type(exc).__name__)
            self._swarm_pending.append("client_cleanup")
        self._swarm_suspended = True

    @staticmethod
    def _reap_child(child):
        """Only signal the exact subprocess launched by this service."""
        child.terminate()
        try:
            child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=2)

    def _spawn_child(self, command, *, scan, **options):
        with self._child_lock:
            if not self._can_serve():
                raise OSError("service is stopping")
            child = subprocess.Popen(command, **options)
            if scan:
                self._scan_proc = child
            else:
                self._agent_children.add(child)
            return child

    def _run_agent_operation(self, command, *, check, timeout, **options):
        if not self._swarm_generation:
            return subprocess.run(command, check=check, timeout=timeout, **options)
        child = self._spawn_child(command, scan=False, **options)
        output = None
        try:
            if options.get("stdout") == subprocess.PIPE:
                output, _ = child.communicate(timeout=timeout)
                code = child.returncode
            else:
                code = child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self._reap_child(child)
            raise
        finally:
            with self._child_lock:
                if child.poll() is not None:
                    self._agent_children.discard(child)
        if check and code:
            raise subprocess.CalledProcessError(code, command)
        return subprocess.CompletedProcess(command, code, stdout=output)

    def _serve_cycle(self, httpd) -> None:
        if not self._can_serve():
            return
        thread = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True
        )
        thread.start()
        self._listener = thread
        drained = False
        try:
            while not self._stop.is_set():
                if self._worker_monitor is None or not self._swarm_ready:
                    self._check_worker()
                if self._stop.is_set():
                    return
                with self._portal_import_activity.lock:
                    reload_ready = self._reload.is_set() and (
                        not self._portal_import_activity.busy()
                        and not self._portal_import_activity.restoring
                    )
                    if reload_ready:
                        self._reload.clear()
                        self._reloading = True
                if reload_ready:
                    self._drain()
                    drained = True
                    self._can_serve()
                    return
                if self.should_exit_idle():
                    logger.info("local service idle for %.0fs, exiting", IDLE_EXIT_SECONDS)
                    self.request_stop()
                    return
                time.sleep(0.1)
        finally:
            self._reloading = True
            if self._stop.is_set() and self._swarm_generation and not drained:
                self._shutdown_stage = "in_flight"
                self._drain()
                self._shutdown_stage = ""

    def _drain(self, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                pending = self._in_flight
            if not pending:
                return
            time.sleep(0.02)
        logger.warning("local service drain timed out with %s request(s) in flight", pending)
        if self._stop.is_set() and self._swarm_generation:
            self._swarm_pending.append("in_flight")

    def serve(self) -> int:
        """Run until stopped; returns a process exit code."""
        if not self.home.service_config.exists():
            logger.error("service is not initialized: %s", self.home.service_config)
            return 2
        # A standalone instance never adopts a Worker that appears after launch.
        generation = os.environ.pop(_SWARM_GENERATION, "")
        with file_lock(self.home.run_dir / "local-server.lock", timeout=0.1):
            ticket = self.home.run_dir / _SWARM_SESSION
            if generation:
                try:
                    alive = _worker_alive(self.home, generation)
                except (OSError, ValueError) as exc:
                    logger.error("Cannot identify Worker at startup (%s)", type(exc).__name__)
                    return 2
                if not alive:
                    return 2
                self._swarm_generation = generation
            elif ticket.exists():
                from jiuwen_memory_entry.local._swarm import _held

                if _held(self.home, "swarm-worker.lock"):
                    return 2
                ticket.unlink(missing_ok=True)
            code = None
            try:
                with self._monitor_service_lifetime():
                    # A crash can leave temporary credentials even on the next manual start.
                    _suspend_clients(self.home, before_start=True)
                    code = self._serve()
                return code
            finally:
                if generation:
                    state = "closed" if code == 0 else "failed"
                    try:
                        _publish_swarm(
                            self.home, generation, self.nonce, state, pending=self._swarm_pending,
                        )
                    except OSError as exc:
                        logger.error("Could not record Swarm exit (%s)", type(exc).__name__)
                    try:
                        ticket.unlink(missing_ok=True)
                    except OSError as exc:
                        logger.warning("Could not remove Swarm ticket (%s)", type(exc).__name__)

    def _serve(self) -> int:
        harden_private_paths(self.home)
        self._install_signals()
        try:
            while self._can_serve():
                server = self._assemble()
                self._server = server
                if not self._can_serve():
                    server.close(wait=True)
                    break
                httpd = self.bind_server(server)
                self._httpd = httpd
                if not self._can_serve():
                    self._close_cycle(httpd, server)
                    break
                try:
                    server.startup_stop_requested = self._stop.is_set
                    self._publish()
                    server.start()
                except BaseException:
                    self._close_cycle(httpd, server)
                    raise
                if not self._can_serve():
                    self._close_cycle(httpd, server)
                    break
                self._sync_tasks.start()
                # 新 runtime 已启动并可服务：把已完成代数推进到当前请求值，
                # 覆盖窗口内合并的多次 reload 请求。
                with self._portal_import_activity.lock:
                    self._reload_generation = self._reload_requested
                    self._portal_import_activity.reload_pending = self._reload.is_set()
                    self._reloading = False
                self._recall_executor = RecallExecutor()
                self._profile_recall_executor = RecallExecutor(max_workers=2)
                self._summary_recall_executor = RecallExecutor(max_workers=2)
                self._space_recall_executor = RecallExecutor(max_workers=2)
                self._start_recovery()
                self._start_sync_scheduler()
                self._start_scan_scheduler()
                try:
                    self._serve_cycle(httpd)
                finally:
                    self._close_cycle(httpd, server)
        finally:
            try:
                # Fallback for exceptional shutdown outside the normal _close_cycle path.
                self._suspend_swarm()
                self._portal_import_activity.finish_close(self._prepare_import_close())
                self._portal_import_activity.close()
                self._sync_tasks.close()
            finally:
                self._scan_proc = None
                discovery.clear_discovery(self.home, nonce=self.nonce)
                self._portal_sessions.close()
        return 1 if self._worker_check_failed else 0

    def _start_recovery(self) -> None:
        try:
            from jiuwen_memory_entry.local.recovery import OperationRecovery

            org = str((self._settings.get("local") or {}).get("org", "local"))
            api = self._server.api if self._server is not None else None

            def probe(operation):
                if api is None or not operation.request or not operation.task_id:
                    return None
                scope = Scope(org=org, space=str(operation.request.get("project", "")))
                return api.continuity_receipt_status(
                    scope, operation.task_id, operation.binding_id, operation.event_id
                )

            self._recovery_stop = threading.Event()
            _recovery, self._recovery_thread = OperationRecovery.start(
                self.home,
                lambda: discovery.live_discovery(self.home),
                self.turn_store(),
                self._recovery_stop,
                receipt_probe=probe,
            )
        except Exception as exc:  # noqa: BLE001 - recovery is best effort
            logger.warning("recovery loop unavailable: %s", type(exc).__name__)

    def _start_sync_scheduler(self) -> None:
        self._sync_stop = threading.Event()
        stop = self._sync_stop

        def run() -> None:
            while not stop.wait(5.0):
                found = discovery.live_discovery(self.home)
                if found is None:
                    continue
                for record in self.home.installs_dir.glob("*/install.json"):
                    if stop.is_set():
                        return
                    data = _read_record(record)
                    if data.get("swarm_pending"):
                        continue
                    sync = data.get("sync") if isinstance(data.get("sync"), dict) else {}
                    interval = int(sync.get("interval", 0) or 0)
                    if interval <= 0 or not sync.get("allowed"):
                        continue
                    install_id = str(data.get("install_id", record.parent.name))
                    last = self._sync_last.get(install_id, 0.0)
                    if time.time() - last < interval:
                        continue
                    token_path = self.home.installs_dir / install_id / "token"
                    try:
                        token = token_path.read_text(encoding="utf-8").strip()
                    except OSError:
                        continue
                    if stop.is_set():
                        return
                    try:
                        client = ServiceClient(found, token)
                        status, preview = client.post("/local/sync", {"dry_run": True})
                        if stop.is_set():
                            return
                        if status == 200 and preview.get("plan_id"):
                            # A lost response may have followed successful writes; do
                            # not retry such an unknown outcome on the next 5s tick.
                            try:
                                status, _report = client.post(
                                    "/local/sync", {"plan_id": preview["plan_id"]},
                                    timeout=SYNC_REQUEST_TIMEOUT,
                                )
                            except discovery.ServiceUnavailable:
                                self._sync_last[install_id] = time.time()
                                raise
                            if status == 200:
                                self._sync_last[install_id] = time.time()
                    except Exception:  # noqa: BLE001 - next interval retries
                        continue

        self._sync_thread = threading.Thread(target=run, daemon=True)
        self._sync_thread.start()

    def _stop_sync_scheduler(self) -> None:
        stop, thread = self._sync_stop, self._sync_thread
        self._sync_stop = None
        self._sync_thread = None
        if stop is not None:
            stop.set()
        if thread is not None:
            thread.join(timeout=5.0)
            if thread.is_alive():
                logger.warning("sync thread did not stop within 5s")
                if self._stop.is_set() and self._swarm_generation:
                    self._swarm_pending.append("sync_scheduler")

    def _start_scan_scheduler(self) -> None:
        """Start the periodic host scan (F17 D16).

        The first check waits :data:`SCAN_FIRST_DELAY` after the service cycle
        began; from then on one check runs every :data:`SCAN_CHECK_EVERY`.
        """
        self._scan_stop = threading.Event()
        stop = self._scan_stop

        def run() -> None:
            delay = SCAN_FIRST_DELAY
            while not stop.wait(delay):
                delay = SCAN_CHECK_EVERY
                try:
                    self._scan_tick(time.time())
                except Exception:  # noqa: BLE001 - reported; the next check tries again
                    logger.exception("periodic scan failed")

        self._scan_thread = threading.Thread(target=run, daemon=True)
        self._scan_thread.start()

    def _stop_scan_scheduler(self) -> None:
        stop, thread = self._scan_stop, self._scan_thread
        self._scan_stop = None
        self._scan_thread = None
        if stop is not None:
            stop.set()
        if thread is not None:
            thread.join(timeout=5.0)
            if thread.is_alive():
                logger.warning("scan thread did not stop within 5s")
                if self._stop.is_set() and self._swarm_generation:
                    self._swarm_pending.append("scan_scheduler")
        # The scan itself may have requested this reload. The next cycle keeps its handle.

    def _scan_tick(self, now: float) -> bool:
        """Run one periodic check; ``True`` when a scan was started.

        A scan is due when the last one was started at least
        :data:`SCAN_INTERVAL` before ``now``, or none is known. It only runs
        while the user allows scanning and auto-connect is on, and always as a
        separate process: ``connect`` asks this service to reload, and a reload
        stops and joins the thread the check runs on — each would wait for the
        other.
        """
        if self._stop.is_set() or (self._swarm_generation and self.agent_connections.busy):
            return False
        # 上一个扫描还在跑就不再启动；已结束则丢弃句柄完成回收。
        proc = self._scan_proc
        if proc is not None:
            if proc.poll() is None:
                return False
            self._scan_proc = None
        if not scan_due(last_scan_start(self.home), now):
            return False
        grant = load_scan_grant(self.home)
        if not grant.allowed or not grant.auto_connect:
            return False
        self.home.data_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.home.data_dir / SCAN_LOG_FILE
        env = self.home.worker_env()
        if self._swarm_generation:
            env[_WORKER_CLIENT] = self._swarm_generation
        log = open(log_path, "ab")
        try:
            if self._stop.is_set():
                return False
            self._spawn_child(
                [
                    sys.executable,
                    "-m",
                    "jiuwen_memory_entry.local.cli",
                    "scan",
                    "run",
                    "--background",
                    "--home",
                    str(self.home.root),
                ],
                scan=True, stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                env=env,
            )
        finally:
            # Popen 已复制文件描述符，父进程即可关闭自己的句柄。
            log.close()
        record_scan_start(self.home, now)
        return True

    # -- public seam for the scan scheduler (G.CLS.11) -------------------------- #
    # The scheduler is driven from outside this class body (tests), which may only
    # call public methods; each entry delegates to the private implementation
    # unchanged, same as the route facade above.

    def start_scan_scheduler(self) -> None:
        self._start_scan_scheduler()

    def stop_scan_scheduler(self) -> None:
        self._stop_scan_scheduler()

    def scan_tick(self, now: float) -> bool:
        return self._scan_tick(now)

    def stop_recovery(self) -> None:
        self._stop_recovery()

    def _stop_recovery(self) -> None:
        stop, thread = self._recovery_stop, self._recovery_thread
        self._recovery_stop = None
        self._recovery_thread = None
        if stop is None:
            return
        stop.set()
        if thread is not None:
            thread.join(timeout=10.0)
            if thread.is_alive():
                logger.warning("recovery thread did not stop within 10s")
                if self._stop.is_set() and self._swarm_generation:
                    self._swarm_pending.append("operation_recovery")

    def _close_cycle(self, httpd, server) -> None:
        try:
            if self._can_serve():
                self._stop_listener(httpd)
            self._stop_cycle_workers()
        finally:
            self._stop_listener(httpd)
            try:
                httpd.server_close()
            finally:
                self._shutdown_stage = "runtime_close"
                server.close(wait=True)
                self._shutdown_stage = ""
                self._httpd = None
                self._server = None
                self._space_maintenance = None

    def _stop_listener(self, httpd) -> None:
        if self._listener is not None:
            httpd.shutdown()
            self._listener.join(timeout=10.0)
            self._listener = None

    def _check_shutdown(self) -> None:
        if not self._swarm_suspended and not self._can_serve():
            self._suspend_swarm()

    def _stop_cycle_workers(self) -> None:
        # Stop the runtime's background workers before its API/TurnStore are closed.
        prepared = self._prepare_import_close()
        self._check_shutdown()
        self._shutdown_stage = "sync_tasks"
        self._sync_tasks.pause(on_wait=self._check_shutdown if self._swarm_generation else None)
        self._shutdown_stage = "portal_import"
        self._portal_import_activity.finish_close(prepared)
        # A synchronous HTTP write may still own the runtime after the initial drain.
        # Only the dedicated service has a process deadline bounding this final wait.
        if self._worker_monitor is not None and self._stop.is_set():
            self._shutdown_stage = "in_flight"
            while self._in_flight:
                time.sleep(0.02)
        self._shutdown_stage = ""
        self._stop_recovery()
        self._stop_sync_scheduler()
        self._stop_scan_scheduler()
        if self._recall_executor is not None:
            self._recall_executor.close()
            self._recall_executor = None
        if self._profile_recall_executor is not None:
            self._profile_recall_executor.close()
            self._profile_recall_executor = None
        if self._summary_recall_executor is not None:
            self._summary_recall_executor.close()
            self._summary_recall_executor = None
        if self._space_recall_executor is not None:
            self._space_recall_executor.close()
            self._space_recall_executor = None
        if self._turns is not None:
            self._turns.close()
            self._turns = None

    def _install_signals(self) -> None:
        for signum in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(signum, self._on_signal)
            except (ValueError, OSError):
                continue

    def _on_signal(self, _signum, _frame) -> None:
        self.request_stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Jiuwen Memory local service")
    parser.add_argument("home", nargs="?", help="data directory")
    args = parser.parse_args(argv)
    home = MemoryHome(Path(args.home).expanduser()) if args.home else resolve_home()
    if __name__ == "__main__":
        home = home.enter_background_directory()
    logging.basicConfig(level=logging.INFO)
    return LocalService(home).serve()


if __name__ == "__main__":
    sys.exit(main())
