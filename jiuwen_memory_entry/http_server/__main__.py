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
import json
import logging
import os
import signal
import sys
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import contextmanager
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from openai import RateLimitError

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
from jiuwen_memory_entry.core.openapi_contract import build_document
from jiuwen_memory_entry.http_server.human_view import handle_human_request
from jiuwen_memory_entry.portal.requests import (
    BROWSER_VERBS,
    EXPERIENCE_VERBS,
    invoke_browser_api,
    portal_experience_space,
)
from jiuwen_memory_entry.portal.sessions import (
    BROWSER_HEADER,
    SESSION_HEADER,
    BrowserSessions,
    bootstrap,
)
from jiuwen_memory_entry.portal.static import serve_portal_file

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
AuditEvent = _api_module.AuditEvent
Scope = _api_module.Scope
Role = _api_module.Role
fingerprint = _api_module.fingerprint

_StdThreadingHTTPServer = ThreadingHTTPServer

_MAX_BODY_BYTES = 4 * 1024 * 1024
_READ_TIMEOUT = 30
_MAX_CONCURRENT_REQUESTS = 256
_READYZ_CHECK_TIMEOUT = 2.0
_READYZ_CACHE_TTL = 5.0
_AUTH_MODE_ENV = "JIUWEN_MEMORY_HTTP_AUTH_MODE"
_AUTH_MODES = frozenset({"required", "dev"})


def _supports_key_listing(key_store) -> bool:
    return callable(getattr(key_store, "list_credentials", None))


class ReadinessShutdownTimeout(TimeoutError):
    """The current health check still owns shared runtime resources."""


class ReadinessProbe:
    """Bound observation time and run at most one dependency check per server."""

    def __init__(
        self, check: Callable[[], None], *,
        check_timeout: float = _READYZ_CHECK_TIMEOUT, cache_ttl: float = _READYZ_CACHE_TTL,
    ) -> None:
        self._check = check
        self._timeout = check_timeout
        self._cache_ttl = cache_ttl
        self._lock = threading.Lock()
        self._cached: tuple[float, bool] | None = None
        self._pending: Future[bool] | None = None
        self._stopped = False
        self._when_idle: Callable[[], None] | None = None

    def run(self) -> bool:
        with self._lock:
            if self._stopped:
                return False
            if self._cached is not None and time.monotonic() - self._cached[0] < self._cache_ttl:
                return self._cached[1]
            if self._pending is None:
                pending: Future[bool] = Future()
                worker = threading.Thread(target=self._evaluate, args=(pending,), daemon=True)
                worker.start()
                self._pending = pending
            pending = self._pending
        try:
            return pending.result(timeout=self._timeout)
        except TimeoutError:
            return False

    def _evaluate(self, pending: Future[bool]) -> None:
        ready = False
        try:
            started = time.monotonic()
            self._check()
            ready = time.monotonic() - started <= self._timeout
        except BaseException:
            # Health plugins run in a dedicated thread. SystemExit there is also an
            # unavailable result and must release the single-flight slot.
            pass
        finally:
            with self._lock:
                result = ready and not self._stopped
                self._cached = (time.monotonic(), result)
                self._pending = None
                when_idle = self._when_idle
                self._when_idle = None
                pending.set_result(result)
        if when_idle is not None:
            when_idle()

    def stop(self, *, wait: bool, when_idle: Callable[[], None]) -> bool:
        """Close admission. Return True when the caller can release the runtime."""
        with self._lock:
            self._stopped = True
            pending = self._pending
        if pending is not None and wait:
            try:
                pending.result(timeout=self._timeout)
            except TimeoutError:
                pass
        with self._lock:
            if self._pending is None:
                return True
            # A timeout cannot cancel the backend call. Hand cleanup to that worker
            # once, even across repeated or concurrent close attempts.
            if self._when_idle is None:
                self._when_idle = when_idle
        if wait:
            raise ReadinessShutdownTimeout(
                "readiness check is still using the runtime; cleanup is deferred"
            )
        return False


def _key_actor(actor: dict) -> Scope:
    invalid = "actor requires org and exactly one user or agent"
    if actor.keys() - {"org", "user", "agent"}:
        raise ValidationError(invalid)
    if any(not isinstance(value, str) or value != value.strip() for value in actor.values()):
        raise ValidationError(invalid)
    if not actor.get("org") or bool(actor.get("user")) == bool(actor.get("agent")):
        raise ValidationError(invalid)
    return Scope(**actor)


def _portal_write_scope(value, actor):
    fields = {"space", "agent", "session"}
    if (
        not isinstance(value, dict) or set(value) != fields
        or any(not isinstance(item, str) for item in value.values())
    ):
        raise ValidationError("invalid Portal write scope")
    return _api_module.Scope(org=actor.org, user=actor.user, **value)


def _parse_content_length(headers, *, max_body_bytes: int = _MAX_BODY_BYTES) -> tuple[int, int]:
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

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(_MAX_CONCURRENT_REQUESTS)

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


class HttpServer(Server):
    """The HTTP/socket surface over same-named ``MemoryAPI`` calls."""

    max_body_bytes = _MAX_BODY_BYTES

    def __init__(self, config, runtime, security_runtime=None) -> None:
        super().__init__(config, runtime, security_runtime)
        self.portal_enabled = False
        http_settings = config.settings.get("http", {})
        if not isinstance(http_settings, dict):
            raise ValidationError("http configuration must be an object")
        if "portal_frame_origins" in http_settings:
            logger.warning("HTTP option http.portal_frame_origins is obsolete and ignored")
        self.portal_sessions = BrowserSessions()
        self._readiness_probe = ReadinessProbe(self._check_readiness)
        self._openapi_doc: dict[str, Any] | None = None

    def is_ready(self) -> bool:
        return self._readiness_probe.run()

    def _check_readiness(self) -> None:
        if self.authenticator is None:
            raise RuntimeError("HTTP authentication is unavailable")
        self.authenticator.health()
        self._runtime.check_storage_health()

    def openapi_document(self) -> dict[str, Any]:
        """OpenAPI 3.1 契约文档；进程内构建一次后缓存（F12）。"""
        if self._openapi_doc is None:
            key_store = self.key_management_store()
            self._openapi_doc = build_document(
                requirements=_api_module.CredentialRequirements.for_authenticator(
                    self.authenticator
                ),
                key_management=key_store is not None,
                key_listing=_supports_key_listing(key_store),
            )
        return self._openapi_doc

    def key_management_store(self):
        get_store = getattr(self.authenticator, "key_management_store", None)
        return get_store() if callable(get_store) else None

    def handle_admin_keys(
        self, handler, runtime, credentials, request_id, *, key_store, content_length: int
    ) -> None:
        """API Key management is restricted to the configured API Key issuer's ROOT."""
        revoke = handler.path.rstrip("/") == "/v1/admin/keys/revoke"
        action = "list_keys"
        if handler.command == "POST":
            action = "revoke_key" if revoke else "issue_key"
        try:
            auth_started = time.perf_counter()
            with authenticated(
                runtime.authenticator,
                credentials,
                audit=getattr(runtime, "audit", None) or self.audit,
                limiter=getattr(runtime, "rate_limiter", None),
                workload_guard=getattr(runtime, "workload_guard", None),
                surface=Surface.HTTP,
                request_id=request_id,
            ) as security:
                handler.record_authentication_time(auth_started)
                if security.auth.role is not Role.ROOT:
                    self._audit_key_op(runtime, security, action, decision="deny")
                    raise PermissionDeniedError(action)
                if handler.command == "GET":
                    self._audit_key_op(runtime, security, action)
                    listing = [
                        {
                            "key_fp": entry["key_fp"],
                            "actor": entry["actor"],
                            "role": entry["role"].value,
                            "revoked": entry["revoked"],
                            "created_at": entry.get("created_at"),
                        }
                        for entry in key_store.list_credentials()
                    ]
                    handler.send(200, {"keys": listing}, request_id=security.request_id)
                    return
                # POST：认证通过后才读体（与业务路径同一纪律）。
                raw = _read_body(handler.rfile, content_length)
                try:
                    payload = json.loads(raw) if raw else {}
                except (TypeError, ValueError) as json_error:
                    handler.send_api_error(
                        "BadRequest",
                        f"invalid JSON: {json_error}",
                        request_id=security.request_id,
                    )
                    return
                if not isinstance(payload, dict):
                    raise ValidationError("request body must be a JSON object")
                fields = {"key_fp"} if revoke else {"actor", "role"}
                if payload.keys() != fields:
                    raise ValidationError(
                        "request body must contain exactly: " + ", ".join(sorted(fields))
                    )
                if revoke:
                    key_fp = payload.get("key_fp")
                    if not (
                        isinstance(key_fp, str) and len(key_fp) == 64
                        and all(char in "0123456789abcdef" for char in key_fp)
                    ):
                        raise ValidationError("key_fp must be a SHA-256 hexadecimal fingerprint")
                    self._audit_key_op(runtime, security, action, detail={"target_fp": key_fp})
                    key_store.revoke(key_fp)
                    handler.send(
                        200,
                        {"key_fp": key_fp, "revoked": True},
                        request_id=security.request_id,
                    )
                    return
                actor_payload = payload.get("actor")
                role_value = payload.get("role")
                if not isinstance(actor_payload, dict) or not isinstance(role_value, str):
                    raise ValidationError("actor object and role string are required")
                try:
                    role = Role(role_value)
                except ValueError:
                    allowed = ", ".join(item.value for item in Role if item is not Role.ROOT)
                    raise ValidationError(f"role must be one of: {allowed}") from None
                target = _key_actor(actor_payload)
                if role is Role.ROOT:
                    self._audit_key_op(runtime, security, action, decision="deny", target=target)
                    raise PermissionDeniedError(action, message="cannot issue a ROOT key")
                guard = getattr(runtime, "workload_guard", None)
                if guard is not None and not guard.acquire():
                    raise RateLimitedError("key issuance capacity exceeded")
                try:
                    self._audit_key_op(
                        runtime, security, action, detail={"role": role.value}, target=target
                    )
                    key = key_store.issue(target, role)
                finally:
                    if guard is not None:
                        guard.release()
                key_fp = fingerprint(key)
                handler.send(
                    200,
                    {
                        "key": key,
                        "key_fp": key_fp,
                        "actor": {
                            "org": target.org, "user": target.user, "agent": target.agent,
                        },
                        "role": role.value,
                    },
                    request_id=security.request_id,
                )
        except AuthenticationError:
            handler.send_api_error("AuthenticationError", request_id=request_id)
        except RateLimitedError:
            handler.send_api_error("RateLimitedError", request_id=request_id)
        except (AgentMemoryError, RateLimitError) as api_error:
            handler.send_api_error(
                type(api_error),
                api_error,
                request_id=request_id,
                trace=error_trace(api_error),
            )
        except Exception as request_error:
            logger.error(
                "admin key request failed request_id=%s error_type=%s",
                request_id,
                type(request_error).__name__,
            )
            handler.send_api_error("InternalError", request_id=request_id)

    def _audit_key_op(
        self, runtime, security, action: str, *, decision: str = "allow",
        detail: dict[str, str] | None = None, target=None,
    ) -> None:
        """Record the authorization decision before disclosing or changing a key."""
        audit = getattr(runtime, "audit", None) or self.audit
        if audit is None:
            return
        mutation = decision == "allow" and action != "list_keys"
        if mutation and getattr(audit, "integrity_degraded", False):
            raise RuntimeError("protected audit is degraded")
        integrity = getattr(runtime, "audit_integrity_provider", None)
        if mutation and integrity is not None:
            integrity.health()
        try:
            audit.record(
                AuditEvent(
                    actor=security.auth.actor, target=target or Scope(), action=action,
                    decision=decision, layer="security",
                    detail={
                        "request_id": security.request_id,
                        "phase": "authorization",
                        **(detail or {}),
                    },
                )
            )
        except Exception:
            if getattr(audit, "integrity_protected", False):
                raise

    @property
    def configuration(self):
        return getattr(self._runtime, "configuration", None)

    def close(self, *, wait=True):
        self.portal_sessions.close()
        close_runtime = super().close
        if self._readiness_probe.stop(wait=wait, when_idle=lambda: close_runtime(wait=False)):
            close_runtime(wait=wait)

    @classmethod
    def build(cls, config, spaces=None, *, security_runtime=None):
        """Build the shared kernel and attach the HTTP security runtime."""
        from jiuwen_memory.api import (
            document_llm_instances,
            fixed_personal_owner,
            open_config_overlay,
        )

        memory_config = config.settings.get("memory_api")
        owner = fixed_personal_owner(memory_config) if security_runtime is None else None
        store = None
        if owner is not None:
            store = open_config_overlay(memory_config, config.config_paths)
        if store is not None:
            names = document_llm_instances(memory_config)

            def authorize(security, operation):
                if security.auth.actor != owner:
                    return False
                server.api.check_configuration_access(
                    owner, security=security, write=operation == "write"
                )
                return True

            server = cls.build_personal(
                config,
                store=store,
                llm_instances=names,
                authorize=authorize,
            )
            return server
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
    ):
        """可信宿主在同一 Runtime 装配 Portal 和可选配置管理。"""
        from jiuwen_memory.api import (
            assemble_managed_server_runtime,
            open_config_overlay,
        )

        kwargs = {} if security_runtime is None else {"security_runtime": security_runtime}
        if store is None:
            store = open_config_overlay(config.settings.get("memory_api"), config.config_paths)
        if store is None:
            server = super().build(config, **kwargs)
            server.portal_enabled = True
            return server
        runtime = assemble_managed_server_runtime(
            config.settings.get("memory_api"),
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
            server.portal_enabled = True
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

            def handle_one_request(self):
                self._request_started = time.perf_counter()
                self._auth_ms = None
                self._access_request_id = "-"
                super().handle_one_request()

            def record_authentication_time(self, started: float) -> None:
                self._auth_ms = int((time.perf_counter() - started) * 1000)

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
                    limiter=getattr(runtime, "rate_limiter", None),
                    workload_guard=getattr(runtime, "workload_guard", None),
                    surface=Surface.HTTP,
                ) as security:
                    yield security

            def handle_get(self) -> None:
                if self.path.startswith("/security/privacy") and handle_human_request(
                    self, srv.human_view, post=False
                ):
                    return
                request_id = uuid.uuid4().hex
                if srv.portal_enabled and (
                    self.path.rstrip("/") == "/portal" or self.path.startswith("/portal/assets/")
                ):
                    if not (
                        self._portal_origin_allowed(require_origin=False)
                        and serve_portal_file(self, self.path)
                    ):
                        self.send_api_error("NotFound", request_id=request_id)
                elif self.path.rstrip("/") == "/healthz":
                    body = {"status": "ok", "profile": srv.config.profile}
                    authenticator = srv.authenticator
                    if (authenticator is not None and authenticator.mode() == "trusted"
                            and getattr(srv.api, "_document_mode", False)):
                        body["collective_document"] = True
                    self.send(200, body, request_id=request_id)
                elif self.path.rstrip("/") == "/readyz":
                    # 无认证、零明细：只回就绪与否，不暴露检查项名称或失败原因（F11）。
                    if srv.is_ready():
                        self.send(200, {"status": "ready"}, request_id=request_id)
                    else:
                        self.send(503, {"status": "unavailable"}, request_id=request_id)
                elif self.path.rstrip("/") == "/v1/admin/keys":
                    # C4a key 管理面（GET 枚举）：不在 MemoryAPI 方法集，认证边界 + ROOT。
                    key_store = srv.key_management_store()
                    if not _supports_key_listing(key_store):
                        self.send_api_error("NotFound", request_id=request_id)
                        return
                    runtime = srv.security_runtime
                    if runtime is None:
                        self.send_api_error("SecurityUnavailable", request_id=request_id)
                        return
                    peer = self.client_address[0] if self.client_address else ""
                    credentials = credentials_from_headers(self.headers, peer_address=peer)
                    srv.handle_admin_keys(
                        handler=self,
                        runtime=runtime,
                        credentials=credentials,
                        request_id=request_id,
                        key_store=key_store,
                        content_length=0,
                    )
                elif self.path.rstrip("/") == "/openapi.json":
                    # 机器可读契约（F12）：无认证只读，由签名机械派生，进程内缓存。
                    self.send(200, srv.openapi_document(), request_id=request_id)
                else:
                    self.send_api_error("NotFound", self.path, request_id=request_id)

            def handle_post(self) -> None:
                if self.path.startswith("/security/privacy") and handle_human_request(
                    self, srv.human_view, post=True, primary_auth=self.human_primary_auth
                ):
                    return
                request_id = uuid.uuid4().hex
                is_portal = self.path.startswith("/portal/api/")
                admin_request = self.path.rstrip("/") in {"/v1/admin/keys", "/v1/admin/keys/revoke"}
                key_store = srv.key_management_store() if admin_request else None
                if admin_request and key_store is None:
                    self.send_api_error("NotFound", request_id=request_id)
                    return
                browser_request = self._uses_portal_session()
                if is_portal:
                    verb = self.path.removeprefix("/portal/api/").strip("/")
                    if verb != "bootstrap" and (verb != "launch" or browser_request):
                        self.send_api_error("NotFound", request_id=request_id)
                        return
                elif admin_request:
                    verb = None  # 路由细分（issue/revoke/list）在认证之后进行（C4a）
                elif self.path.startswith("/v1/"):
                    verb = self.path.removeprefix("/v1/").strip("/")
                    if browser_request and verb not in BROWSER_VERBS:
                        self.send_api_error("NotFound", request_id=request_id)
                        return
                    portal_experience = browser_request and verb in EXPERIENCE_VERBS
                    if not (is_known_verb(verb) or verb in CONFIG_VERBS or portal_experience):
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
                if admin_request and browser_request:
                    # 管理面不接受浏览器会话——凭据只能来自认证头（C4a）。
                    self.send_api_error("NotFound", request_id=request_id)
                    return
                if portal_request or admin_request or verb in CONFIG_VERBS:
                    if self.headers.get_content_type() != "application/json":
                        self.send_api_error("BadRequest", "JSON required", request_id=request_id)
                        return
                length_status, length = _parse_content_length(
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

                peer = self.client_address[0] if self.client_address else ""
                if is_portal and verb == "bootstrap":
                    if length > 512:
                        self.send_api_error("BadRequest", request_id=request_id)
                        return
                    try:
                        body, cookie = bootstrap(
                            srv.portal_sessions, json.loads(_read_body(self.rfile, length)),
                        )
                    except (ValueError, TypeError):
                        body, cookie = None, None
                    if body is None:
                        self.send_api_error("AuthenticationError", request_id=request_id)
                    else:
                        self.send(200, body, request_id=request_id, cookie=cookie)
                    return
                credentials = credentials_from_headers(self.headers, peer_address=peer)
                if admin_request:
                    srv.handle_admin_keys(
                        handler=self,
                        runtime=runtime,
                        credentials=credentials,
                        request_id=request_id,
                        key_store=key_store,
                        content_length=length,
                    )
                    return
                write_scope = experience_space = None
                if browser_request:
                    valid, access = srv.portal_sessions.lookup(
                        self.headers.get("Cookie"), token=self.headers.get(SESSION_HEADER),
                    )
                    if not valid:
                        self.send_api_error("AuthenticationError", request_id=request_id)
                        return
                    credentials, owner, write_scope, experience_space = access
                context_request_id = request_id
                auth_started = time.perf_counter()
                try:
                    with authenticated(
                        runtime.authenticator,
                        credentials,
                        audit=getattr(runtime, "audit", None) or srv.audit,
                        limiter=getattr(runtime, "rate_limiter", None),
                        workload_guard=getattr(runtime, "workload_guard", None),
                        surface=Surface.HTTP,
                        request_id=request_id,
                    ) as security:
                        self.record_authentication_time(auth_started)
                        context_request_id = security.request_id
                        from jiuwen_memory.api import (
                            COLLECTIVE_CONTEXT_HEADER,
                            COLLECTIVE_MANAGEMENT_OPERATIONS,
                            COLLECTIVE_MANAGER_ID,
                            bind_collective_context,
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
                            if (
                                not isinstance(payload, dict)
                                or payload.keys() - {"write_target", "experience_space"}
                            ):
                                raise ValidationError("invalid Portal launch fields")
                            owner = deepcopy(security.auth.actor)
                            if "write_target" in payload:
                                write_scope = _portal_write_scope(payload["write_target"], owner)
                            if "experience_space" in payload:
                                experience_space = portal_experience_space(
                                    payload["experience_space"]
                                )
                            token = srv.portal_sessions.issue(
                                (credentials, owner, write_scope, experience_space),
                                page_bound=experience_space is not None,
                            )
                            body = {
                                "portal_url": urlunsplit((
                                    "http", self.headers["Host"], "/portal/", "", f"access={token}",
                                )),
                            }
                        elif browser_request:
                            body = invoke_browser_api(
                                srv.api, verb, payload, configuration=srv.configuration,
                                security=security, write_scope=write_scope,
                                experience_space=experience_space,
                            )
                        elif verb in CONFIG_VERBS:
                            body = invoke_configuration(
                                srv.configuration, verb, payload, security,
                            )
                        else:
                            raw_collective = self.headers.get(COLLECTIVE_CONTEXT_HEADER)
                            if raw_collective is not None:
                                if not credentials.api_key:
                                    raise AuthenticationError(
                                        "Collective gateway credentials required"
                                    )
                                try:
                                    coordinates = json.loads(raw_collective)
                                except ValueError as exc:
                                    raise ValidationError("invalid collective context") from exc
                                security = bind_collective_context(security, coordinates)
                            body = invoke_api(srv.api, verb, payload, security)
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
                    if (
                        host.username
                        or host.password
                        or host.hostname
                        not in {
                            "localhost",
                            "127.0.0.1",
                            "::1",
                        }
                    ):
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
                management_route = (
                    path in {"/v1/admin/keys", "/v1/admin/keys/revoke"}
                    or path.removeprefix("/v1/") in CONFIG_VERBS
                )
                if portal_route or management_route or self._uses_portal_session():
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
                    "/healthz", "/readyz", "/openapi.json", "/v1/admin/keys",
                    "/v1/admin/keys/revoke", "/portal", "/portal/api/launch",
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

    def open_listener(self, host: str, port: int) -> ThreadingHTTPServer:
        """Check the configured binding policy and open a listener owned by the caller."""
        self._check_binding(host)
        # Embedded hosts may already supply a stdlib-compatible server factory.
        server_cls = (
            ThreadingHTTPServer
            if ThreadingHTTPServer is not _StdThreadingHTTPServer
            else _BoundedThreadingHTTPServer
        )
        return server_cls((host, port), self.handler_cls())

    def serve(
        self, host: str, port: int, *, stop_requested: Callable[[], bool] | None = None
    ) -> None:
        httpd = None
        try:
            # 同步宿主无事件循环：起 daemon 线程自持 loop 跑看门狗
            self._runtime.start()
            httpd = self.open_listener(host, port)
            self.restore_dreaming()
            # Standalone CLI joins admitted requests before closing shared kernel resources.
            httpd.daemon_threads = stop_requested is None
            logger.info(
                "agent-memory server (profile=%s) on http://%s:%s",
                self.config.profile,
                host,
                getattr(httpd, "server_port", port),
            )
            if stop_requested is None:
                httpd.serve_forever()
            else:
                httpd.timeout = 0.25
                while not stop_requested():
                    httpd.handle_request()
                logger.info("SIGTERM received; draining admitted HTTP requests")
        except KeyboardInterrupt:
            logger.info("agent-memory server stopped")
        finally:
            try:
                if httpd is not None:
                    httpd.server_close()
            finally:
                self.close(wait=True)


@contextmanager
def _cli_termination():
    stopping = False

    def request_stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    previous = signal.signal(signal.SIGTERM, request_stop)
    try:
        yield lambda: stopping
    finally:
        signal.signal(signal.SIGTERM, previous)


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
        from dataclasses import replace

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
            with _cli_termination() as stop_requested:
                srv.serve(args.host, args.port, stop_requested=stop_requested)
        else:
            srv.serve(args.host, args.port)
    except ReadinessShutdownTimeout as exc:
        logger.error("HTTP shutdown incomplete: %s", exc)
        return 1
    except (ValidationError, OSError) as exc:
        logger.error("HTTP server refused to start: %s", exc)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
