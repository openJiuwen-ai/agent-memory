# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""HTTP surface — a direct JSON transport over :class:`MemoryAPI`.

``HttpServer`` extends the base :class:`Server` for runtime assembly and adds
``POST /v1/<MemoryAPI method>`` plus ``GET /healthz``. Request fields and return
values are mechanically converted from the public API contract; this surface
does not use the legacy shared dispatch envelope. CLI uses the same API contract.

One assembled runtime is held for the server lifetime so state persists across
requests. Authentication supplies the sole non-JSON API argument, ``security``.

通过启动脚本运行，以便把仓库根与 ``jiuwen_memory_entry/core`` 放入 ``PYTHONPATH``::

    scripts/run-server.sh --auth-mode dev --port 8137
    scripts/run-server.sh [--auth-mode required|dev] [--host H] [--port P] [config.json ...]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from os import _exit as force_exit
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from openai import RateLimitError

from jiuwen_memory.api import VideoResourceError as VideoError
from jiuwen_memory.api import create_video_resources
from jiuwen_memory_entry.core.api_contract import (
    CONFIG_VERBS,
    error_trace,
    invoke_api,
    invoke_configuration,
    is_known_verb,
)
from jiuwen_memory_entry.core.dev_security import with_local_dev_security
from jiuwen_memory_entry.core.error_response import error_response
from jiuwen_memory_entry.core.import_support import import_required, import_required_attr
from jiuwen_memory_entry.http_server.human_view import handle_human_request
from jiuwen_memory_entry.local.http_agents import MCP_ROUTE
from jiuwen_memory_entry.portal.requests import (
    AGENT_IMPORT_VERB,
    BROWSER_VERBS,
    EXPERIENCE_VERBS,
    PROFILE_SUMMARY_VERBS,
    TASK_MEMORY_VERBS,
    invoke_agent_mcp,
    invoke_browser_api,
    portal_experience_space,
    portal_task_space,
)
from jiuwen_memory_entry.portal.sessions import (
    BROWSER_HEADER,
    SESSION_HEADER,
    BrowserSessions,
    bootstrap,
)
from jiuwen_memory_entry.portal.static import serve_portal_file
from jiuwen_memory_entry.portal.video_impl.video_http import handle_video_request

_PROFILE_PREFETCH_VERB = "profile-summary-prefetch"


def _supports_http_agents(owner) -> bool:
    return (
        owner is not None and bool(owner.org and owner.user) and not (owner.space or owner.session)
    )


# 共享应用核（server / profiles / handler / config_loader）住在 jiuwen_memory_entry/core；
# 加入 sys.path 后 flat-import 复用——本 surface 只做 HTTP 传输。
_CORE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "core")
if _CORE_DIR not in sys.path:
    sys.path.append(_CORE_DIR)

logger = logging.getLogger("agent-memory.server")
access_logger = logging.getLogger("agent-memory.server.access")

load_layer = import_required_attr("config_loader", "load_layer")
_profiles_module = import_required("profiles")
OFFLINE = _profiles_module.OFFLINE
load_config = _profiles_module.load_config
Server = import_required_attr("server", "Server")
_auth_middleware = import_required("auth_middleware")
authenticated = _auth_middleware.authenticated
credentials_from_headers = _auth_middleware.credentials_from_headers
_api_module = import_required("jiuwen_memory.api")
Surface = _api_module.Surface
AgentMemoryError = _api_module.AgentMemoryError
AuthenticationError = _api_module.AuthenticationError
PermissionDeniedError = _api_module.PermissionDeniedError
RateLimitedError = _api_module.RateLimitedError
ValidationError = _api_module.ValidationError

_StdThreadingHTTPServer = ThreadingHTTPServer

_MAX_BODY_BYTES = 4 * 1024 * 1024
_READ_TIMEOUT = 30
_SHUTDOWN_TIMEOUT = 32
_MAX_CONCURRENT_REQUESTS = 256
# socketserver.TCPServer defaults request_queue_size (the listen(2) backlog) to 5,
# which is far smaller than _MAX_CONCURRENT_REQUESTS and drops SYNs at high
# concurrency. Keep the kernel accept queue at least as deep as the worker budget.
_LISTEN_BACKLOG = 512
_AUTH_MODE_ENV = "JIUWEN_MEMORY_HTTP_AUTH_MODE"
_AUTH_MODES = frozenset({"required", "dev"})


def _loopback_peer(address: str) -> bool:
    try:
        return ip_address(address).is_loopback
    except ValueError:
        return False


def _portal_write_scope(value, actor):
    fields = {"space", "agent", "session"}
    if (
        not isinstance(value, dict) or set(value) != fields
        or any(not isinstance(item, str) for item in value.values())
    ):
        raise ValidationError("invalid Portal write scope")
    return _api_module.Scope(org=actor.org, user=actor.user, **value)


def parse_content_length(headers, *, max_body_bytes: int = _MAX_BODY_BYTES) -> tuple[int, int]:
    """只校验 Content-Length；返回 ``(HTTP status, length)``。"""
    raw_length = headers.get("Content-Length", "0")
    try:
        length = int(raw_length)
    except (TypeError, ValueError):
        return 400, 0
    if length < 0:
        return 400, 0
    if length > max_body_bytes:
        return 413, 0
    return 200, length


_parse_content_length = parse_content_length  # Compatibility for the Local service.


def _read_body(rfile, length: int) -> bytes:
    """按已校验长度读取请求体。"""
    return rfile.read(length) if length else b""


def _server_port(value: str) -> int:
    """argparse 端口类型：拒绝越界值，避免 socket 层抛裸 OverflowError。"""
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("port must be an integer") from None
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 0 and 65535")
    return port


class _BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """Bound worker creation while retaining stdlib server_close / worker join semantics."""

    request_queue_size = _LISTEN_BACKLOG

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(_MAX_CONCURRENT_REQUESTS)

    stop_requested: Callable[[], bool] | None = None

    def verify_request(self, request, client_address):
        # A stop signal may arrive while handle_request is waiting for a connection.
        return self.stop_requested is None or not self.stop_requested()

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                self._send_503(request)
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    @staticmethod
    def _send_503(request) -> None:
        body = b'{"error":"ServiceUnavailable","message":"too many connections"}'
        crlf = b"\r\n"
        request.sendall(
            b"HTTP/1.0 503 Service Unavailable"
            + crlf
            + b"Content-Length: "
            + str(len(body)).encode()
            + crlf
            + b"Content-Type: application/json"
            + crlf
            + b"Connection: close"
            + crlf
            + crlf
            + body
        )


class _IPv6ThreadingHTTPServer(_BoundedThreadingHTTPServer):
    """Serve literal IPv6 listener addresses with the same concurrency bound."""

    address_family = socket.AF_INET6


class DreamingRestoreError(RuntimeError):
    """The HTTP runtime started but its recurring tasks could not be restored."""


_cli_stop: ContextVar[Callable[[], bool] | None] = ContextVar("cli_stop", default=None)


class HttpServer(Server):
    """The HTTP/socket surface over same-named ``MemoryAPI`` calls."""

    max_body_bytes = _MAX_BODY_BYTES

    def __init__(
        self, config, runtime, security_runtime=None, *, portal_sessions=None
    ) -> None:
        super().__init__(config, runtime, security_runtime)
        self.portal_enabled = False
        http_settings = config.settings.get("http", {})
        if not isinstance(http_settings, dict):
            raise ValidationError("http configuration must be an object")
        if "portal_frame_origins" in http_settings:
            logger.warning("HTTP option http.portal_frame_origins is obsolete and ignored")
        self._owns_portal_sessions = portal_sessions is None
        self.portal_sessions = portal_sessions or BrowserSessions()
        self.agent_connections = None
        self.agent_imports = None
        self._http_agent_owner = None
        self._http_agent_write_scope = None
        self._portal_task_space = portal_task_space(http_settings.get("portal_task_space"))
        self._agent_lock = threading.Lock()
        video_settings = http_settings.get("portal_video")
        self.video_library = self.api.video_resources
        if self.video_library is None and video_settings:
            self.video_library = create_video_resources(video_settings)

    def agent_portal_write_scope(self, owner):
        """Return the configured Agent write scope for its bound Portal owner."""
        return self._http_agent_write_scope if owner == self._http_agent_owner else None

    def portal_agent_import_binding(self, security, write_scope):
        """Return the import manager and the identity it may use for this Portal."""
        imports = self.agent_imports
        if imports is None or not imports.matches_scope(write_scope):
            return None
        return imports, security, write_scope

    def invoke_memory_request(self, verb, payload, security, *, headers=None):
        """Dispatch one authenticated public API request."""
        return invoke_api(self.api, verb, payload, security)
    portal_experience_dreaming = None

    def portal_experience_default(self, security, write_scope):
        return _profiles_module.experience_space(
            self.config.settings.get("memory_api"), (write_scope or security.auth.actor).space,
        ) or None

    def portal_task_scope(self, security):
        actor = security.auth.actor
        space = self._portal_task_space
        if space and actor.space in ("", space):
            return _api_module.Scope(org=actor.org, space=space)
        return None

    def browser_memory_context(self, verb, security, write_scope, task_memory_scope):
        return security, write_scope

    def agent_manager(self, address):
        """Return the Agent manager for this server's listening address, if configured."""
        owner = self._http_agent_owner
        if owner is None:
            return self.agent_connections
        host, port = address[:2]
        if host == "0.0.0.0":
            host = "127.0.0.1"
        if not _loopback_peer(host):
            return None
        with self._agent_lock:
            if self.agent_connections is None:
                from jiuwen_memory_entry.local.home import MemoryHome, resolve_home
                from jiuwen_memory_entry.local.http_agents import HttpAgentTarget
                from jiuwen_memory_entry.local.portal_agents import PortalAgentConnections
                from jiuwen_memory_entry.local.portal_imports import PortalAgentImports

                source = [str(Path(path).resolve()) for path in self.config.config_paths]
                if source and host == "127.0.0.1":
                    # Keep the existing installation directory for file-backed IPv4 instances.
                    identity = [owner.org, owner.user, port, source]
                else:
                    identity = [asdict(owner), host, port, source]
                namespace = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:24]
                override = self.config.settings.get("http", {}).get("local_agent_home")
                root = Path(override) if override else resolve_home().root
                home = MemoryHome(root / "http-agents" / namespace)
                target = HttpAgentTarget(port, owner, host, self._http_agent_write_scope)
                imports = PortalAgentImports(
                    home, target, self.api, self._authorize_http_agents,
                    memory_settings=self.config.settings.get("memory_api"),
                    configuration=self.configuration,
                )
                connections = PortalAgentConnections(
                    home, self._authorize_http_agents, http=target,
                )
                self.agent_connections, self.agent_imports = connections, imports
                connections.start_scan_schedule()
            target = self.agent_connections.http
            if (target.host, target.port) == (host, port):
                return self.agent_connections
        return None

    def ensure_personal_experience(self, owner, space):
        """Provision the host-derived experience space for its owner only."""
        self._runtime.space_maintenance.ensure_membership(owner.org, space, owner, owner_only=True)

    def enable_http_agents(self, owner, authorize):
        """Bind Agent management to the fixed personal owner of this server."""
        write_target = self.config.settings.get("http", {}).get("agent_write_target")
        if not _supports_http_agents(owner):
            if write_target is not None:
                raise ValidationError("http.agent_write_target requires a fixed personal owner")
            return

        self._http_agent_owner = owner
        self._http_agent_write_scope = (
            _portal_write_scope(write_target, owner) if write_target is not None else None
        )

        def authorize_agents(security, operation):
            if security.auth.actor != owner or security.auth.delegation_id:
                return False
            try:
                return authorize(security, operation)
            except PermissionDeniedError:
                return False

        self._authorize_http_agents = authorize_agents

    @property
    def configuration(self):
        return getattr(self._runtime, "configuration", None)

    def start(self) -> None:
        """Start an embedded HTTP runtime and restore its durable tasks before serving."""
        super().start()
        try:
            self.restore_dreaming()
        except RuntimeError as exc:
            raise DreamingRestoreError(str(exc)) from exc

    def request_protection(self):
        runtime = self.security_runtime
        return {
            "limiter": getattr(runtime, "rate_limiter", None),
            "workload_guard": getattr(runtime, "workload_guard", None),
        }

    def request_authenticator(self, verb):
        """Select the configured authenticator before consuming any request body."""
        return self.authenticator

    def authorize_direct_memory_request(self, security, verb):
        """Allow the deployment to restrict direct data-plane access by installation."""

    def bind_request_collective(self, security, credentials, coordinates, verb, payload):
        from jiuwen_memory.api import bind_collective_context

        if not credentials.api_key:
            raise AuthenticationError("Collective gateway credentials required")
        return bind_collective_context(security, coordinates)

    def close(self, *, wait=True):
        if self.agent_imports is not None:
            self.agent_imports.close()
        if self._http_agent_owner is not None and self.agent_connections is not None:
            self.agent_connections.stop_scan_schedule()
        if self._owns_portal_sessions:
            self.portal_sessions.close()
        if self.video_library is not None and self.video_library is not self.api.video_resources:
            self.video_library.close()
        super().close(wait=wait)

    def configure_video_models(
        self, store, authorize, *, embedding_defaults=None, embedding_guard=None, recovery=False,
        require_pair=False,
    ):
        """Trusted host injection; recovery only publishes settings, never ingestion."""
        from jiuwen_memory_entry.portal.video_impl.video_models import VideoModels

        if self.video_library is None and not recovery:
            raise ValidationError("video resources must be configured before model settings")
        models = VideoModels(
            store, authorize, embedding_defaults=embedding_defaults,
            model_updates=getattr(self.video_library, "model_updates", None),
            embedding_guard=embedding_guard, recovery=recovery, require_pair=require_pair,
        )
        if recovery:
            self.video_settings_recovery = models
        else:
            self.video_library.models = models

    @classmethod
    def build(cls, config, spaces=None, *, security_runtime=None):
        """Build the shared kernel and attach the HTTP security runtime."""
        from jiuwen_memory.api import (
            document_llm_instances,
            fixed_personal_owner,
        )

        memory_config = config.settings.get("memory_api")
        owner = fixed_personal_owner(memory_config) if security_runtime is None else None
        if owner is not None:
            def authorize(security, operation):
                if security.auth.actor != owner:
                    return False
                server.api.check_configuration_access(
                    owner, security=security, write=operation == "write"
                )
                return True

            server = cls.build_personal(
                config,
                llm_instances=document_llm_instances(memory_config),
                authorize=authorize,
            )
            return server
        http_settings = config.settings.get("http", {})
        if isinstance(http_settings, dict):
            for key in ("local_agent_home", "agent_write_target"):
                if http_settings.get(key) is not None:
                    raise ValidationError(f"http.{key} requires a fixed personal owner")
        config = cls.resident_config(config)
        if security_runtime is None:
            server = super().build(config, spaces)
        else:
            server = super().build(config, spaces, security_runtime=security_runtime)
        server.portal_enabled = True
        return server

    @classmethod
    def build_personal(
        cls,
        config,
        *,
        llm_instances,
        authorize,
        store=None,
        url_allowed=None,
        locked_keys=frozenset(),
        security_runtime=None,
        agent_owner=None,
    ):
        """可信宿主在同一 Runtime 装配 Portal 和可选配置管理。"""
        from jiuwen_memory.api import (
            assemble_managed_server_runtime,
            fixed_personal_owner,
            open_config_overlay,
        )

        config = cls.resident_config(config)
        http_settings = config.settings.get("http", {})
        if not isinstance(http_settings, dict):
            raise ValidationError("http configuration must be an object")
        memory_config = config.settings.get("memory_api")
        owner = agent_owner
        if owner is None and security_runtime is None:
            owner = fixed_personal_owner(memory_config)
        override = http_settings.get("local_agent_home")
        if override is not None:
            valid_home = isinstance(override, str) and Path(override).is_absolute()
            if not (_supports_http_agents(owner) and valid_home):
                raise ValidationError(
                    "http.local_agent_home requires a fixed personal owner and an absolute path"
                )
        personal_experience = None
        if http_settings.get("agent_write_target") is not None:
            if not _supports_http_agents(owner):
                raise ValidationError("http.agent_write_target requires a fixed personal owner")
            target = _portal_write_scope(http_settings["agent_write_target"], owner)
            # Swarm's managed HTTP host supplies a document baseline without SDK profiles.
            engine = (memory_config or {}).get("engine", {}).get("default")
            globals_config = (memory_config or {}).get("globals") or {}
            document_agent = isinstance(engine, dict) and engine.get("target") == "agent"
            config_pipeline = (memory_config or {}).get("pipeline")
            use_defaults = "experience" not in globals_config and not config_pipeline
            if document_agent and globals_config.get("write_document") and use_defaults:
                from jiuwen_memory_adapter.jiuwenswarm.pipeline_profiles import (
                    configure_document_pipelines,
                    configure_local_experience,
                )
                from jiuwen_memory_entry.local.home import resolve_home

                memory_config = configure_document_pipelines(memory_config)
                home = Path(override) if override else resolve_home().root
                if not target.space:
                    # Only provision a host-derived personal space, never a requested one.
                    identity = json.dumps([owner.org, owner.user]).encode()
                    personal_experience = "experience-" + hashlib.sha256(identity).hexdigest()[:24]
                    if security_runtime is None:
                        memory_config.setdefault("authorizer", {
                            "default": {
                                "target": "space_aware", "params": {"delegate": "standard"},
                            },
                            "standard": {"target": "standard", "params": {
                                "grant_store": "default", "delegation_store": "default",
                            }},
                        })
                    else:
                        security_runtime = _api_module.personal_space_runtime(security_runtime)
                configure_local_experience(
                    memory_config, home / "http-agents", space=target.space or personal_experience,
                )
                config = replace(config, settings={**config.settings, "memory_api": memory_config})
        kwargs = {} if security_runtime is None else {"security_runtime": security_runtime}
        if store is None:
            store = open_config_overlay(memory_config, config.config_paths)
        if store is None:
            server = super().build(config, **kwargs)
            if personal_experience:
                try:
                    server.ensure_personal_experience(owner, personal_experience)
                except Exception:
                    server.close()
                    raise
            server.portal_enabled = True
            server.enable_http_agents(owner, authorize)
            return server
        runtime = assemble_managed_server_runtime(
            memory_config,
            store=store,
            llm_instances=llm_instances,
            authorize=authorize,
            url_allowed=url_allowed,
            locked_keys=locked_keys,
            policies=config.policies or None,
            **kwargs,
        )
        try:
            server = cls(config, runtime, runtime.security_runtime)
            if personal_experience:
                server.ensure_personal_experience(owner, personal_experience)
            server._uses_configured_security = security_runtime is None
            server.portal_enabled = True
            server.enable_http_agents(owner, authorize)
            return server
        except BaseException as error:
            try:
                runtime.close(wait=True)
            except BaseException as cleanup_error:
                raise error from cleanup_error
            raise

    def handler_cls(self):
        srv = self

        class Handler(BaseHTTPRequestHandler):
            timeout = _READ_TIMEOUT

            @staticmethod
            def _bind_direct_add(security, payload, headers):
                """Only Local has an installed MCP bridge on the ordinary add endpoint."""
                return security

            def handle_one_request(self):
                self._request_started = time.perf_counter()
                self.authentication_in_progress = False
                self._auth_ms = None
                self._access_request_id = "-"
                super().handle_one_request()

            def record_authentication_time(self, started: float) -> None:
                self._auth_ms = int((time.perf_counter() - started) * 1000)

            @contextmanager
            def portal_video_context(self, request_id, *, writing):
                if not srv.portal_enabled or not self._portal_origin_allowed(
                    require_origin=writing,
                ):
                    raise VideoError(404, "video route not found")
                valid, access = srv.portal_sessions.lookup(
                    self.headers.get("Cookie"),
                    token=self.headers.get(SESSION_HEADER),
                )
                if not valid or srv.security_runtime is None:
                    raise AuthenticationError("Portal session unavailable")
                credentials, owner, write_scope, _experience_space, task_scope = access
                runtime = srv.security_runtime
                with authenticated(
                    runtime.authenticator,
                    credentials,
                    audit=getattr(runtime, "audit", None) or srv.audit,
                    **srv.request_protection(),
                    surface=Surface.HTTP,
                    request_id=request_id,
                ) as security:
                    actor = security.auth.actor
                    if actor != owner or not actor.org or not actor.user:
                        raise AuthenticationError("Portal session identity changed")
                    # Local Swarm opens an operator session bound to an installation.
                    # Resolve its current principal just as for ordinary Portal writes.
                    security, write_scope = srv.browser_memory_context(
                        "video_resources", security, write_scope, task_scope,
                    )
                    actor = security.auth.actor
                    scope = write_scope or actor
                    if (scope.org, scope.user) != (actor.org, actor.user):
                        raise AuthenticationError("Portal video scope mismatch")
                    yield security, scope

            @contextmanager
            def human_primary_auth(self):
                runtime = srv.security_runtime
                if runtime is None:
                    raise AuthenticationError("primary authentication unavailable")
                peer = self.client_address[0] if self.client_address else ""
                with authenticated(
                    runtime.authenticator,
                    credentials_from_headers(self.headers, peer_address=peer),
                    audit=getattr(runtime, "audit", None) or srv.audit,
                    **srv.request_protection(),
                    surface=Surface.HTTP,
                ) as security:
                    yield security

            def handle_get(self) -> None:
                if handle_video_request(self, srv):
                    return
                if self.path.startswith("/security/privacy") and handle_human_request(
                    self, srv.human_view, post=False
                ):
                    return
                request_id = uuid.uuid4().hex
                static_path = self.path.partition("?")[0]
                portal_path = (
                    static_path.rstrip("/") == "/portal"
                    or static_path.startswith("/portal/assets/")
                    or static_path in {
                        "/portal/video.js",
                        "/portal/video.css",
                        "/portal/video-preview.js",
                        "/portal/video-select.js",
                        "/portal/task_memory.js",
                        "/portal/task_memory.css",
                    }
                )
                if srv.portal_enabled and portal_path:
                    if not (
                        self._portal_origin_allowed(require_origin=False)
                        and serve_portal_file(self, static_path)
                    ):
                        self.send_api_error("NotFound", request_id=request_id)
                elif self.path.rstrip("/") == "/healthz":
                    body = {"status": "ok", "profile": srv.config.profile}
                    if srv.api.supports_video_ingest():
                        body["video_ingest"] = True
                    models = getattr(srv.video_library, "models", None)
                    updates = getattr(models, "model_updates", None)
                    if updates is not None and updates.available:
                        body["video_model_updates"] = True
                    authenticator = srv.authenticator
                    if authenticator is not None and authenticator.mode() == "trusted":
                        if getattr(srv.api, "_document_mode", False):
                            body["collective_document"] = True
                        elif getattr(srv.api, "_collective_members", None) is not None and callable(
                            getattr(srv.api, "_collective_extractor", None)
                        ):
                            body["collective_index"] = True
                    self.send(200, body, request_id=request_id)
                else:
                    self.send_api_error("NotFound", self.path, request_id=request_id)

            def handle_post(self) -> None:
                if handle_video_request(self, srv):
                    return
                if self.path.startswith("/security/privacy") and handle_human_request(
                    self, srv.human_view, post=True, primary_auth=self.human_primary_auth
                ):
                    return
                request_id = uuid.uuid4().hex
                is_portal = self.path.startswith("/portal/api/")
                agent_mcp = self.path.startswith(MCP_ROUTE)
                browser_request = self._uses_portal_session()
                manager = None
                peer = self.client_address[0] if self.client_address else ""
                if agent_mcp:
                    verb = self.path.removeprefix(MCP_ROUTE)
                    if not browser_request and _loopback_peer(peer) and verb in {
                        "status", "add", "search", "submit_experience",
                    }:
                        manager = srv.agent_manager(self.server.server_address)
                    if manager is None or manager.http is None:
                        self.send_api_error("NotFound", request_id=request_id)
                        return
                elif is_portal:
                    verb = self.path.removeprefix("/portal/api/").strip("/")
                    if verb != "bootstrap" and (verb != "launch" or browser_request):
                        self.send_api_error("NotFound", request_id=request_id)
                        return
                elif self.path.startswith("/v1/"):
                    verb = self.path.removeprefix("/v1/").strip("/")
                    if browser_request and verb not in BROWSER_VERBS:
                        self.send_api_error("NotFound", request_id=request_id)
                        return
                    browser_only = EXPERIENCE_VERBS | PROFILE_SUMMARY_VERBS | TASK_MEMORY_VERBS | {
                        "agent_connections", AGENT_IMPORT_VERB,
                    }
                    portal_verb = browser_request and verb in browser_only
                    standard_verb = is_known_verb(verb) or verb in CONFIG_VERBS
                    if not (standard_verb or portal_verb or verb == _PROFILE_PREFETCH_VERB):
                        self.send_api_error("UnknownVerb", verb, request_id=request_id)
                        return
                else:
                    self.send_api_error("NotFound", self.path, request_id=request_id)
                    return
                portal_request = is_portal or browser_request
                if portal_request and (
                    not srv.portal_enabled or not self._portal_origin_allowed(require_origin=True)
                ):
                    self.send_api_error("NotFound", request_id=request_id)
                    return
                if (
                    portal_request
                    or agent_mcp
                    or verb in CONFIG_VERBS | {_PROFILE_PREFETCH_VERB}
                ):
                    if self.headers.get_content_type() != "application/json":
                        self.send_api_error("BadRequest", "JSON required", request_id=request_id)
                        return
                length_status, length = parse_content_length(
                    self.headers, max_body_bytes=srv.max_body_bytes
                )
                if length_status == 400:
                    self.send_api_error(
                        "BadRequest", "invalid Content-Length", request_id=request_id
                    )
                    return
                if length_status == 413:
                    self.send_api_error("PayloadTooLarge", request_id=request_id)
                    return
                runtime = srv.security_runtime
                if runtime is None:
                    self.send_api_error("SecurityUnavailable", request_id=request_id)
                    return

                if is_portal and verb == "bootstrap":
                    if length > 512:
                        self.send_api_error("BadRequest", request_id=request_id)
                        return
                    try:
                        body, cookie = bootstrap(
                            srv.portal_sessions,
                            json.loads(_read_body(self.rfile, length)),
                        )
                    except (ValueError, TypeError):
                        body, cookie = None, None
                    if body is None:
                        self.send_api_error("AuthenticationError", request_id=request_id)
                    else:
                        self.send(200, body, request_id=request_id, cookie=cookie)
                    return
                credentials = credentials_from_headers(self.headers, peer_address=peer)
                write_scope = experience_space = task_memory_scope = None
                if browser_request:
                    valid, access = srv.portal_sessions.lookup(
                        self.headers.get("Cookie"),
                        token=self.headers.get(SESSION_HEADER),
                    )
                    if not valid:
                        self.send_api_error("AuthenticationError", request_id=request_id)
                        return
                    credentials, owner, write_scope, experience_space, task_memory_scope = access
                authenticator = srv.request_authenticator(verb)
                if agent_mcp:
                    from types import SimpleNamespace

                    source_app = ""

                    def authenticate_agent(material):
                        nonlocal source_app
                        auth, source_app = manager.http.authenticate_installation(
                            manager.home, material, check_only=verb == "status",
                        )
                        return auth

                    authenticator = SimpleNamespace(
                        mode=lambda: "local_token",
                        authenticate=authenticate_agent,
                    )
                context_request_id = request_id
                auth_started = time.perf_counter()
                try:
                    self.authentication_in_progress = True
                    with authenticated(
                        authenticator,
                        credentials,
                        audit=getattr(runtime, "audit", None) or srv.audit,
                        **srv.request_protection(),
                        surface=Surface.HTTP,
                        request_id=request_id,
                    ) as security:
                        self.authentication_in_progress = False
                        self.record_authentication_time(auth_started)
                        context_request_id = security.request_id
                        from jiuwen_memory.api import (
                            COLLECTIVE_CONTEXT_HEADER,
                            COLLECTIVE_MANAGEMENT_OPERATIONS,
                            COLLECTIVE_MANAGER_ID,
                            Context,
                        )

                        if browser_request and security.auth.actor != owner:
                            raise AuthenticationError("Portal session identity changed")
                        if security.auth.actor.user == COLLECTIVE_MANAGER_ID:
                            if (
                                browser_request
                                or is_portal
                                or verb not in COLLECTIVE_MANAGEMENT_OPERATIONS
                            ):
                                raise PermissionDeniedError(
                                    "principal is restricted to collective membership management"
                                )
                        # 凭据和入口保护通过后才读取请求体，慢上传不能绕过认证占用内存。
                        raw = _read_body(self.rfile, length)
                        try:
                            payload = json.loads(raw) if raw else None
                        except (TypeError, ValueError) as json_error:
                            self.send_api_error(
                                "BadRequest",
                                f"invalid JSON: {json_error}",
                                request_id=security.request_id,
                            )
                            return
                        if is_portal:
                            if not isinstance(payload, dict) or payload.keys() - {
                                "write_target",
                                "experience_space",
                            }:
                                raise ValidationError("invalid Portal launch fields")
                            owner = deepcopy(security.auth.actor)
                            if "write_target" in payload:
                                write_scope = _portal_write_scope(payload["write_target"], owner)
                            else:
                                write_scope = srv.agent_portal_write_scope(owner)
                            experience_space = srv.portal_experience_default(security, write_scope)
                            if "experience_space" in payload:
                                experience_space = portal_experience_space(
                                    payload["experience_space"]
                                )
                            task_scope = srv.portal_task_scope(security)
                            token = srv.portal_sessions.issue(
                                (
                                    credentials, owner, write_scope, experience_space,
                                    task_scope,
                                ),
                                page_bound=task_scope is not None,
                                experience_bound=experience_space is not None,
                            )
                            body = {
                                "portal_url": urlunsplit(
                                    (
                                        "http",
                                        self.headers["Host"],
                                        "/portal/",
                                        "",
                                        f"access={token}",
                                    )
                                ),
                            }
                        elif agent_mcp:
                            body = invoke_agent_mcp(
                                srv.api, verb, payload, security, source_app=source_app,
                                write_scope=manager.http.write_scope,
                                experience_space=srv.portal_experience_default(
                                    security, manager.http.write_scope,
                                ),
                            )
                        elif browser_request:
                            local_browser = _loopback_peer(peer) and _loopback_peer(
                                credentials.peer_address
                            )
                            if verb in {"agent_connections", AGENT_IMPORT_VERB}:
                                if not local_browser:
                                    raise PermissionDeniedError(message="local browser required")
                                manager = srv.agent_manager(self.server.server_address)
                            elif local_browser and verb in {
                                "experience_skill", "experience_skill_install",
                            }:
                                # Authorize the local operator before binding the memory view
                                # to its target installation. A reader token cannot write files.
                                local = srv.agent_connections
                                if local is not None and local.http is None and local.authorize(
                                    security, "write",
                                ):
                                    manager = local
                            if verb == AGENT_IMPORT_VERB:
                                binding = srv.portal_agent_import_binding(
                                    security, write_scope,
                                )
                                if manager is None or binding is None:
                                    raise PermissionDeniedError(
                                        message="Agent import is unavailable",
                                    )
                                imports, import_security, import_scope = binding
                                body = imports.request(
                                    payload, import_security, import_scope,
                                    management_security=security,
                                )
                            else:
                                if verb != "agent_connections":
                                    security, write_scope = srv.browser_memory_context(
                                        verb,
                                        security,
                                        write_scope,
                                        task_memory_scope,
                                    )
                                body = invoke_browser_api(
                                    srv.api, verb, payload, configuration=srv.configuration,
                                    security=security, write_scope=write_scope,
                                    experience_space=experience_space,
                                    experience_dreaming=srv.portal_experience_dreaming,
                                    agent_connections=manager,
                                    task_memory_scope=task_memory_scope,
                                )
                                binding = (
                                    srv.portal_agent_import_binding(security, write_scope)
                                    if verb == "agent_connections" and manager
                                    else None
                                )
                                if binding is not None and body["availability"] == "ready":
                                    imports, _, _ = binding
                                    body["history_import"] = True
                                    source_keys = [
                                        client["import_target"]
                                        for client in body["clients"]
                                        if client.get("import_target")
                                    ]
                                    (
                                        body["import_jobs"],
                                        body["import_tasks"],
                                    ) = imports.job_snapshot(source_keys)
                        elif verb == _PROFILE_PREFETCH_VERB:
                            if payload != {}:
                                raise ValidationError("profile prefetch requires an empty object")
                            scope = replace(security.auth.actor, agent="", session="")
                            snapshot = srv.api.read_md_file(
                                Context(scope=scope), "user_profile.md",
                                whole_document=True, security=security,
                            )
                            body = {"body": snapshot["body"]}
                        elif verb in CONFIG_VERBS:
                            body = invoke_configuration(
                                srv.configuration,
                                verb,
                                payload,
                                security,
                            )
                        else:
                            raw_collective = self.headers.get(COLLECTIVE_CONTEXT_HEADER)
                            if raw_collective is not None:
                                try:
                                    coordinates = json.loads(raw_collective)
                                except ValueError as exc:
                                    raise ValidationError("invalid collective context") from exc
                                security = srv.bind_request_collective(
                                    security, credentials, coordinates, verb, payload,
                                )
                            elif verb == "add":
                                security = self._bind_direct_add(security, payload, self.headers)
                            srv.authorize_direct_memory_request(security, verb)
                            body = srv.invoke_memory_request(
                                verb, payload, security, headers=self.headers
                            )
                        if verb != _PROFILE_PREFETCH_VERB:
                            srv.register_profile_owner(security)
                        self.send(200, body, request_id=security.request_id)
                except AuthenticationError:
                    self.send_api_error("AuthenticationError", request_id=request_id)
                except RateLimitedError:
                    self.send_api_error("RateLimitedError", request_id=request_id)
                except (AgentMemoryError, RateLimitError) as api_error:
                    self.send_api_error(
                        type(api_error),
                        api_error,
                        request_id=context_request_id,
                        trace=error_trace(api_error),
                    )
                except Exception as request_error:
                    logger.error(
                        "HTTP request failed request_id=%s error_type=%s",
                        context_request_id,
                        type(request_error).__name__,
                    )
                    self.send_api_error("InternalError", request_id=context_request_id)

            def _uses_portal_session(self) -> bool:
                return (
                    self.headers.get(BROWSER_HEADER) is not None
                    or self.headers.get(SESSION_HEADER) is not None
                    or (
                        not (self.headers.get("Authorization") or self.headers.get("X-API-Key"))
                        and srv.portal_sessions.has_cookie(self.headers.get("Cookie"))
                    )
                )

            def _portal_origin_allowed(self, *, require_origin: bool) -> bool:
                # 仅通过本机访问；限制 Host 可抵御浏览器 DNS 重绑定。
                raw_host = self.headers.get("Host", "")
                try:
                    host = urlsplit("http://" + raw_host)
                    if host.username is not None or host.password is not None:
                        return False
                    if host.hostname != "localhost" and not _loopback_peer(host.hostname or ""):
                        return False
                    if host.port != self.server.server_address[1]:
                        return False
                    origin = self.headers.get("Origin")
                    if not origin:
                        return not require_origin
                    return origin == "http://" + raw_host
                except ValueError:
                    return False

            def handle_unsupported(self) -> None:
                if handle_video_request(self, srv):
                    return
                request_id = uuid.uuid4().hex
                self.send_api_error("MethodNotAllowed", self.command, request_id=request_id)

            def send_error(self, code, message=None, explain=None):  # noqa: ANN001
                if code == 501:
                    self.handle_unsupported()
                    return
                super().send_error(code, message, explain)

            def log_message(  # pyright: ignore[reportIncompatibleMethodOverride]
                self, message_format, *args
            ) -> None:  # quiet by default
                pass

            def send_api_error(
                self,
                error: object,
                detail: object = "",
                *,
                request_id: str,
                trace: dict[str, Any] | None = None,
            ) -> None:
                status, body, retry_after = error_response(error, detail)
                body["request_id"] = request_id
                if trace:
                    body["trace"] = trace
                self.send(status, body, request_id=request_id, retry_after=retry_after)

            def send(
                self,
                status: int,
                body: Any,
                *,
                request_id: str,
                retry_after: int | None = None,
                cookie: str | None = None,
            ) -> None:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self._access_request_id = request_id
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("X-Request-ID", request_id)
                path = self.path.rstrip("/")
                portal_route = path == "/portal" or self.path.startswith("/portal/api/")
                verb = path.removeprefix("/v1/")
                private_route = path.startswith("/local/hook/") or verb in CONFIG_VERBS or verb in {
                    _PROFILE_PREFETCH_VERB,
                    "read_md_file",
                    "edit_md_file",
                    "delete_md_file",
                }
                if portal_route or self._uses_portal_session() or private_route:
                    self.send_header("Cache-Control", "no-store")
                if cookie is not None:
                    self.send_header("Set-Cookie", cookie)
                if retry_after is not None:
                    self.send_header("Retry-After", str(retry_after))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)

            def log_request(self, code="-", size="-"):
                # Only log recognized route names. Arbitrary URLs may carry credentials.
                path = getattr(self, "path", "").rstrip("/")
                name = path.removeprefix("/v1/")
                if path.startswith("/v1/") and (is_known_verb(name) or name in CONFIG_VERBS):
                    route = path
                elif path in {
                    "/healthz", "/portal", "/portal/api/launch",
                    "/portal/api/bootstrap",
                }:
                    route = path
                else:
                    route = "other"
                access_logger.info(
                    "route=%s status=%s request_id=%s auth_ms=%s response_start_ms=%d",
                    route, code, self._access_request_id, self._auth_ms,
                    (time.perf_counter() - self._request_started) * 1000,
                )

        setattr(Handler, "do_GET", Handler.handle_get)
        setattr(Handler, "do_POST", Handler.handle_post)
        for method in ("PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "CONNECT", "TRACE"):
            setattr(Handler, f"do_{method}", Handler.handle_unsupported)
        return Handler

    # PR1 兼容名；既有嵌入式调用与资源保护测试仍通过该入口取 Handler。
    def _handler_cls(self):
        return self.handler_cls()

    def _check_binding(self, host: str) -> None:
        runtime = self.security_runtime
        if runtime is None:
            return
        authenticator = runtime.authenticator
        requirement = getattr(authenticator, "requires_loopback_binding", None)
        requires_loopback = bool(requirement()) if callable(requirement) else False
        policy = getattr(runtime, "binding_policy", None)
        if policy is None:
            raise ValidationError("security runtime is missing a binding policy")
        policy.check(host, requires_loopback=requires_loopback)

    def _open_listener(self, host: str, port: int) -> ThreadingHTTPServer:
        """Open the listener after the caller checks the configured binding policy."""
        # 上游嵌入测试会替换标准 server factory；正常运行始终使用有界实现。
        if ThreadingHTTPServer is not _StdThreadingHTTPServer:
            server_cls = ThreadingHTTPServer
        elif ":" in host:
            server_cls = _IPv6ThreadingHTTPServer
        else:
            server_cls = _BoundedThreadingHTTPServer
        return server_cls((host, port), self.handler_cls())

    def serve(self, host: str, port: int) -> None:
        httpd = None
        try:
            # 同步宿主无事件循环：起 daemon 线程自持 loop 跑看门狗
            self._check_binding(host)
            stop_requested = _cli_stop.get()
            self.startup_stop_requested = stop_requested
            self.start()
            if stop_requested is not None and stop_requested():
                return
            httpd = self._open_listener(host, port)
            if not isinstance(httpd, _BoundedThreadingHTTPServer):
                stop_requested = None
            # Standalone CLI joins admitted requests before closing shared kernel resources.
            httpd.daemon_threads = stop_requested is None
            if self._http_agent_owner is not None:
                self.agent_manager(httpd.server_address)
            logger.info(
                "agent-memory server (profile=%s) on http://%s:%s",
                self.config.profile,
                f"[{host}]" if ":" in host else host,
                getattr(httpd, "server_port", port),
            )
            if stop_requested is None:
                httpd.serve_forever()
            else:
                httpd.stop_requested = stop_requested
                httpd.timeout = 0.25
                while not stop_requested():
                    httpd.handle_request()
                logger.info("Stop requested; draining admitted HTTP requests")
        except KeyboardInterrupt:
            logger.info("agent-memory server stopped")
        finally:
            try:
                if httpd is not None:
                    httpd.server_close()
            finally:
                self.close(wait=True)


@contextmanager
def bind_stop_check(check: Callable[[], bool]):
    """Use a host-owned stop signal for the current HTTP listener."""
    token = _cli_stop.set(check)
    try:
        yield
    finally:
        _cli_stop.reset(token)


@contextmanager
def cli_termination():
    stopping = False
    watchdog = threading.Timer(_SHUTDOWN_TIMEOUT, force_exit, args=(1,))
    watchdog.daemon = True

    def request_stop(_signum, _frame):
        nonlocal stopping
        if not stopping:
            stopping = True
            watchdog.start()

    previous_term = signal.signal(signal.SIGTERM, request_stop)
    previous_int = signal.signal(signal.SIGINT, request_stop)
    try:
        with bind_stop_check(lambda: stopping):
            yield
    finally:
        watchdog.cancel()
        signal.signal(signal.SIGINT, previous_int)
        signal.signal(signal.SIGTERM, previous_term)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(name)s %(levelname)s %(message)s",
    )
    parser = argparse.ArgumentParser(prog="agent-memory-server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=_server_port, default=8137)
    parser.add_argument(
        "--auth-mode",
        choices=sorted(_AUTH_MODES),
        default=os.getenv(_AUTH_MODE_ENV, "required"),
        help=f"HTTP authentication mode (default: ${_AUTH_MODE_ENV} or required)",
    )
    parser.add_argument("config", nargs="*", help="JSON/YAML config layers stacked on OFFLINE")
    args = parser.parse_args(argv)
    if args.auth_mode not in _AUTH_MODES:
        parser.error(f"invalid {_AUTH_MODE_ENV}: {args.auth_mode!r}")
    layers = [OFFLINE]
    try:
        for path in args.config:
            layers.append(load_layer(path))
        config = load_config(layers)
        config = replace(config, config_paths=tuple(args.config))
        if args.auth_mode == "dev":
            http_settings = config.settings.get("http", {})
            if not isinstance(http_settings, dict):
                raise ValidationError("http configuration must be an object")
            if "dev_identities" in http_settings and http_settings["dev_identities"] is None:
                raise ValidationError("http.dev_identities must not be null")
            config = with_local_dev_security(config, identities=http_settings.get("dev_identities"))
            logger.warning(
                "development authentication is enabled; identities are for local testing only "
                "and this mode must not be used in production"
            )
        srv = HttpServer.build(config)
        if threading.current_thread() is threading.main_thread():
            with cli_termination():
                srv.serve(args.host, args.port)
        else:
            srv.serve(args.host, args.port)
    except (ValidationError, OSError) as exc:
        logger.error("HTTP server refused to start: %s", exc)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
