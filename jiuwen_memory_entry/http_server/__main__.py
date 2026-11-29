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
from contextlib import contextmanager
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from openai import RateLimitError

from jiuwen_memory.common.security.authentication.key_store import fingerprint
from jiuwen_memory.common.security.types import Role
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
from jiuwen_memory_entry.portal.requests import BROWSER_VERBS, invoke_browser_api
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

_StdThreadingHTTPServer = ThreadingHTTPServer

_MAX_BODY_BYTES = 4 * 1024 * 1024
_READ_TIMEOUT = 30
_MAX_CONCURRENT_REQUESTS = 256
_MAX_CONCURRENT_CONNECTIONS = 1024
_DRAIN_JOIN_SECONDS = 20.0
_HARD_EXIT_SECONDS = 25.0
_READYZ_CHECK_TIMEOUT = 2.0
_READYZ_CACHE_TTL = 5.0
_AUTH_MODE_ENV = "JIUWEN_MEMORY_HTTP_AUTH_MODE"
_AUTH_MODES = frozenset({"required", "dev"})


class _ReadinessProbe:
    """/readyz 聚合器：每项检查独立超时 + 结果短 TTL 缓存，只回布尔零明细（F11）。

    ``provider`` 每次评估返回 ``(名称, 检查 callable)`` 列表——检查内部异常与超时一律
    记为不就绪，异常消息与检查名都不进入对外响应（延续 healthz 配置名暴露的遗留教训）。
    TTL 缓存防止后端抖动在每个抓取周期被放大成全副本就绪翻转。
    """

    def __init__(
        self,
        provider: Callable[[], list[tuple[str, Callable[[], None]]]],
        *,
        check_timeout: float = _READYZ_CHECK_TIMEOUT,
        cache_ttl: float = _READYZ_CACHE_TTL,
    ) -> None:
        self._provider = provider
        self._check_timeout = check_timeout
        self._cache_ttl = cache_ttl
        self._lock = threading.Lock()
        self._cached: tuple[float, bool] | None = None

    def run(self) -> bool:
        with self._lock:
            if self._cached is not None and time.monotonic() - self._cached[0] < self._cache_ttl:
                return self._cached[1]
        ok = self._run_checks()
        with self._lock:
            self._cached = (time.monotonic(), ok)
        return ok

    def _run_checks(self) -> bool:
        ok = True
        for _name, check in self._provider():
            result: list[bool] = []

            def _target():
                try:
                    check()
                    result.append(True)
                except Exception:
                    result.append(False)

            worker = threading.Thread(target=_target, daemon=True)
            worker.start()
            worker.join(self._check_timeout)
            if not result or not result[0]:
                ok = False
        return ok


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
    """两层并发保护（F11）：

    - **连接层**（``process_request``）：``_conn_slots`` 限制并发连接数，超额在创建
      线程前就拒掉——防线程无界。
    - **请求层**（handler 经 ``_slots``）：限制**在飞请求**数，额度在响应完成后立即
      释放——keep-alive 下空闲连接不再把额度钉死（每连接一线程 + 连接池常态持有的
      容量模型修正）。超额请求收到可重试的 503 并关闭连接。
    在飞请求线程登记在 ``_in_flight``，供 SIGTERM 受限期排空 join。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(_MAX_CONCURRENT_REQUESTS)
        self._conn_slots = threading.BoundedSemaphore(_MAX_CONCURRENT_CONNECTIONS)
        self._in_flight: set[threading.Thread] = set()
        self._in_flight_lock = threading.Lock()

    def process_request(self, request, client_address):
        if not self._conn_slots.acquire(blocking=False):
            try:
                self._send_503(request)
            except OSError:
                pass
            self.shutdown_request(request)
            return

        def _run():
            try:
                self.finish_request(request, client_address)
            except Exception:
                self.handle_error(request, client_address)
            finally:
                self.shutdown_request(request)
                self._conn_slots.release()
                with self._in_flight_lock:
                    self._in_flight.discard(worker)

        worker = threading.Thread(target=_run, daemon=self.daemon_threads)
        with self._in_flight_lock:
            self._in_flight.add(worker)
        worker.start()

    def in_flight_threads(self) -> list[threading.Thread]:
        with self._in_flight_lock:
            return list(self._in_flight)

    @staticmethod
    def _send_503(request) -> None:
        body = b'{"error":"ServiceUnavailable","message":"too many connections"}'
        crlf = b"\r\n"
        request.sendall(
            b"HTTP/1.1 503 Service Unavailable"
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
        # 晚绑定 provider：宿主/测试可在探针首跑前替换 _readyz_checks。
        self._readiness_probe = _ReadinessProbe(lambda: self._readyz_checks())
        self._openapi_doc: dict[str, Any] | None = None

    def _readyz_checks(self) -> list[tuple[str, Callable[[], None]]]:
        """聚合就绪检查项：认证器与存储端口各自已有的 ``health()``（F11）。

        未装配安全 runtime 或存储管理器时对应检查缺席——readyz 只反映实际装配面，
        缺项不豁免其他项。未配置认证的部署在这里如实返回不就绪（compose healthcheck
        因此能发现「起来了但服务不了」的部署）。
        """
        checks: list[tuple[str, Callable[[], None]]] = []
        authenticator = getattr(self.security_runtime, "authenticator", None)
        if authenticator is not None and callable(getattr(authenticator, "health", None)):
            checks.append(("authenticator", authenticator.health))
        runtime = getattr(self._runtime, "_runtime", None)
        storage = getattr(getattr(runtime, "_kernel", None), "storage", None)
        if storage is not None and callable(getattr(storage, "health", None)):
            checks.append(("storage", storage.health))
        return checks

    def openapi_document(self) -> dict[str, Any]:
        """OpenAPI 3.1 契约文档；进程内构建一次后缓存（F12）。"""
        if self._openapi_doc is None:
            self._openapi_doc = build_document()
        return self._openapi_doc

    def _drain_after_accept_stop(
        self, httpd, *, join_deadline: float = _DRAIN_JOIN_SECONDS
    ) -> None:
        """SIGTERM 四阶段排空（F11）：accept 循环已停 → 关监听 → 受限 join 在飞 →
        ``close(wait=False)`` 快速收尾。

        超过 ``join_deadline`` 仍未结束的在飞请求线程不再等待——其响应可被丢弃
        （客户端收到连接关闭后可重试）；后台任务不丢：ingest 状态持久于 KV，
        周期任务重启后经 ``restore_dreaming`` 重装配。整体硬退出由 ``serve()`` 的
        计时器兜底（SIGTERM 起算，不随排空进度延长）。
        """
        try:
            httpd.server_close()
        except Exception:
            logger.exception("closing listener during drain failed")
        deadline = time.monotonic() + join_deadline
        tracker = getattr(httpd, "in_flight_threads", None)
        if callable(tracker):
            for thread in tracker():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    logger.warning(
                        "drain deadline reached; abandoning remaining in-flight requests"
                    )
                    break
                thread.join(remaining)
        try:
            self.close(wait=False)
        except Exception:
            logger.exception("kernel close during drain failed")

    def _handle_admin_keys(
        self, handler, runtime, credentials, request_id, *, content_length: int
    ) -> None:
        """C4a：/v1/admin/keys 管理面（POST 签发/吊销，GET 枚举）。**仅 ROOT**。

        不属于 MemoryAPI 方法集（公开 API 面不变，S02 不动）。凭据签发是部署级
        系统根资源操作：走认证边界 + ROOT 角色门槛（F04「系统根资源…要求 ROOT」），
        签发/吊销/枚举全量入审计；ADMIN 分权待 MANAGE_PRINCIPAL 网络入口专项评审，
        本期不开放。ROOT 角色自带 api_key 认证器的根 key；trusted 模式下注册为
        ROOT 的主体同样可达（角色来自服务端注册表，不从 header 读）。
        """
        key_store = getattr(runtime.authenticator, "key_store", None)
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
                handler._auth_ms = int((time.perf_counter() - auth_started) * 1000)
                actor = security.auth.actor
                handler._access_actor = "{}/{}".format(
                    actor.org, actor.user or actor.agent or "-",
                )
                if security.auth.role is not Role.ROOT:
                    raise PermissionDeniedError("key management requires ROOT")
                if key_store is None or not callable(getattr(key_store, "issue", None)):
                    raise ValidationError(
                        "key management is not configured for this authenticator"
                    )
                if handler.command == "GET":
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
                    self._audit_key_op(runtime, security, "list_keys", {})
                    handler.send(200, {"keys": listing}, request_id=security.request_id)
                    return
                # POST：认证通过后才读体（与业务路径同一纪律）。
                raw = _read_body(handler.rfile, content_length)
                try:
                    payload = json.loads(raw) if raw else {}
                except (TypeError, ValueError) as json_error:
                    handler._send_error(
                        "BadRequest",
                        f"invalid JSON: {json_error}",
                        request_id=security.request_id,
                    )
                    return
                if not isinstance(payload, dict):
                    raise ValidationError("request body must be a JSON object")
                if handler.path.rstrip("/") == "/v1/admin/keys/revoke":
                    key_fp = payload.get("key_fp")
                    if not isinstance(key_fp, str) or not key_fp:
                        raise ValidationError("key_fp is required")
                    key_store.revoke(key_fp)
                    self._audit_key_op(runtime, security, "revoke_key", {"target_fp": key_fp})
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
                target = Scope(
                    org=str(actor_payload.get("org", "")),
                    user=str(actor_payload.get("user", "")),
                    agent=str(actor_payload.get("agent", "")),
                )
                key = key_store.issue(target, role)
                key_fp = fingerprint(key)
                self._audit_key_op(
                    runtime,
                    security,
                    "issue_key",
                    {
                        "target_fp": key_fp,
                        "target_actor": {
                            "org": target.org, "user": target.user, "agent": target.agent,
                        },
                        "role": role.value,
                    },
                )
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
            handler._send_error("AuthenticationError", request_id=request_id)
        except RateLimitedError:
            handler._send_error("RateLimitedError", request_id=request_id)
        except (AgentMemoryError, RateLimitError) as api_error:
            handler._send_error(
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
            handler._send_error("InternalError", request_id=request_id)

    def _audit_key_op(self, runtime, security, action: str, detail: dict[str, Any]) -> None:
        """管理动作入审计；受保护审计 fail-closed，普通审计尽力而为（同认证事件契约）。"""
        audit = getattr(runtime, "audit", None) or self.audit
        if audit is None:
            return
        protected = getattr(audit, "integrity_protected", False)
        try:
            audit.record(
                AuditEvent(
                    actor=security.auth.actor,
                    action=action,
                    decision="allow",
                    layer="security",
                    detail={"request_id": security.request_id, **detail},
                )
            )
        except Exception:
            if protected:
                raise

    @property
    def configuration(self):
        return getattr(self._runtime, "configuration", None)

    def close(self, *, wait=True):
        self.portal_sessions.close()
        super().close(wait=wait)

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
            # HTTP/1.1 keep-alive：所有响应路径都带 Content-Length（send 与裸 503），
            # HEAD 不写体；槽位按在飞请求计，空闲连接不占额度（F11）。
            protocol_version = "HTTP/1.1"

            def _begin_request(self) -> None:
                self._request_started = time.perf_counter()
                self._access_actor = "-"
                self._auth_ms = None

            def _admit(self, handle) -> None:  # noqa: ANN001
                server = self.server
                slots = getattr(server, "_slots", None)
                if slots is not None and not slots.acquire(blocking=False):
                    self.close_connection = True
                    self.send(
                        503,
                        {
                            "error": "ServiceUnavailable",
                            "message": "too many in-flight requests",
                            "retryable": True,
                        },
                        request_id=uuid.uuid4().hex,
                        retry_after=1,
                    )
                    return
                try:
                    handle()
                finally:
                    if slots is not None:
                        slots.release()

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
                        self._send_error("NotFound", request_id=request_id)
                elif self.path.rstrip("/") == "/healthz":
                    body = {"status": "ok", "profile": srv.config.profile}
                    authenticator = srv.authenticator
                    if (authenticator is not None and authenticator.mode() == "trusted"
                            and getattr(srv.api, "_document_mode", False)):
                        body["collective_document"] = True
                    self.send(200, body, request_id=request_id)
                elif self.path.rstrip("/") == "/readyz":
                    # 无认证、零明细：只回就绪与否，不暴露检查项名称或失败原因（F11）。
                    if srv._readiness_probe.run():
                        self.send(200, {"status": "ready"}, request_id=request_id)
                    else:
                        self.send(503, {"status": "unavailable"}, request_id=request_id)
                elif self.path.rstrip("/") == "/v1/admin/keys":
                    # C4a key 管理面（GET 枚举）：不在 MemoryAPI 方法集，认证边界 + ROOT。
                    runtime = srv.security_runtime
                    if runtime is None:
                        self._send_error("SecurityUnavailable", request_id=request_id)
                        return
                    peer = self.client_address[0] if self.client_address else ""
                    credentials = credentials_from_headers(self.headers, peer_address=peer)
                    srv._handle_admin_keys(
                        handler=self,
                        runtime=runtime,
                        credentials=credentials,
                        request_id=request_id,
                        content_length=0,
                    )
                elif self.path.rstrip("/") == "/openapi.json":
                    # 机器可读契约（F12）：无认证只读，由签名机械派生，进程内缓存。
                    self.send(200, srv.openapi_document(), request_id=request_id)
                else:
                    self._send_error("NotFound", self.path, request_id=request_id)

            def handle_post(self) -> None:
                if self.path.startswith("/security/privacy") and handle_human_request(
                    self, srv.human_view, post=True, primary_auth=self.human_primary_auth
                ):
                    return
                request_id = uuid.uuid4().hex
                is_portal = self.path.startswith("/portal/api/")
                browser_request = self._uses_portal_session()
                admin_request = self.path.startswith("/v1/admin/keys")
                if is_portal:
                    verb = self.path.removeprefix("/portal/api/").strip("/")
                    if verb != "bootstrap" and (verb != "launch" or browser_request):
                        self._send_error("NotFound", request_id=request_id)
                        return
                elif admin_request:
                    verb = None  # 路由细分（issue/revoke/list）在认证之后进行（C4a）
                elif self.path.startswith("/v1/"):
                    verb = self.path.removeprefix("/v1/").strip("/")
                    if browser_request and verb not in BROWSER_VERBS:
                        self._send_error("NotFound", request_id=request_id)
                        return
                    if not is_known_verb(verb) and verb not in CONFIG_VERBS:
                        self._send_error("UnknownVerb", verb, request_id=request_id)
                        return
                else:
                    self._send_error("NotFound", self.path, request_id=request_id)
                    return
                portal_request = is_portal or browser_request
                if portal_request and (
                    not srv.portal_enabled or not self._portal_origin_allowed(require_origin=True)
                ):
                    self._send_error("NotFound", request_id=request_id)
                    return
                if admin_request and browser_request:
                    # 管理面不接受浏览器会话——凭据只能来自认证头（C4a）。
                    self._send_error("NotFound", request_id=request_id)
                    return
                if portal_request or admin_request or verb in CONFIG_VERBS:
                    if self.headers.get_content_type() != "application/json":
                        self._send_error("BadRequest", "JSON required", request_id=request_id)
                        return
                length_status, length = _parse_content_length(
                    self.headers, max_body_bytes=srv.max_body_bytes
                )
                if length_status == 400:
                    self._send_error("BadRequest", "invalid Content-Length", request_id=request_id)
                    return
                if length_status == 413:
                    self._send_error("PayloadTooLarge", request_id=request_id)
                    return
                runtime = srv.security_runtime
                if runtime is None:
                    self._send_error("SecurityUnavailable", request_id=request_id)
                    return

                peer = self.client_address[0] if self.client_address else ""
                if is_portal and verb == "bootstrap":
                    if length > 512:
                        self._send_error("BadRequest", request_id=request_id)
                        return
                    try:
                        body, cookie = bootstrap(
                            srv.portal_sessions, json.loads(_read_body(self.rfile, length)),
                        )
                    except (ValueError, TypeError):
                        body, cookie = None, None
                    if body is None:
                        self._send_error("AuthenticationError", request_id=request_id)
                    else:
                        self.send(200, body, request_id=request_id, cookie=cookie)
                    return
                credentials = credentials_from_headers(self.headers, peer_address=peer)
                if admin_request:
                    srv._handle_admin_keys(
                        handler=self,
                        runtime=runtime,
                        credentials=credentials,
                        request_id=request_id,
                        content_length=length,
                    )
                    return
                write_scope = None
                if browser_request:
                    valid, access = srv.portal_sessions.lookup(
                        self.headers.get("Cookie"), token=self.headers.get(SESSION_HEADER),
                    )
                    if not valid:
                        self._send_error("AuthenticationError", request_id=request_id)
                        return
                    credentials, owner, write_scope = access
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
                        self._auth_ms = int((time.perf_counter() - auth_started) * 1000)
                        actor = security.auth.actor
                        self._access_actor = "{}/{}".format(
                            actor.org, actor.user or actor.agent or "-",
                        )
                        context_request_id = security.request_id
                        from jiuwen_memory.api import (
                            COLLECTIVE_CONTEXT_HEADER,
                            COLLECTIVE_MANAGEMENT_OPERATIONS,
                            COLLECTIVE_MANAGER_ID,
                            PermissionDeniedError,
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
                            self._send_error(
                                "BadRequest",
                                f"invalid JSON: {json_error}",
                                request_id=security.request_id,
                            )
                            return
                        if is_portal:
                            if not isinstance(payload, dict) or payload.keys() - {"write_target"}:
                                raise ValidationError("invalid Portal launch fields")
                            owner = deepcopy(security.auth.actor)
                            if "write_target" in payload:
                                write_scope = _portal_write_scope(payload["write_target"], owner)
                            token = srv.portal_sessions.issue((credentials, owner, write_scope))
                            body = {
                                "portal_url": urlunsplit((
                                    "http", self.headers["Host"], "/portal/", "", f"access={token}",
                                )),
                            }
                        elif browser_request:
                            body = invoke_browser_api(
                                srv.api, verb, payload, configuration=srv.configuration,
                                security=security, write_scope=write_scope,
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
                    self._send_error("AuthenticationError", request_id=request_id)
                except RateLimitedError:
                    self._send_error("RateLimitedError", request_id=request_id)
                except (AgentMemoryError, RateLimitError) as api_error:
                    self._send_error(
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
                    self._send_error("InternalError", request_id=context_request_id)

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
                self._send_error("MethodNotAllowed", self.command, request_id=request_id)

            def send_error(self, code, message=None, explain=None):  # noqa: ANN001
                if code == 501:
                    self.handle_unsupported()
                    return
                super().send_error(code, message, explain)

            def log_message(  # pyright: ignore[reportIncompatibleMethodOverride]
                self, message_format, *args
            ) -> None:  # quiet by default
                pass

            def _send_error(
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
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("X-Request-ID", request_id)
                path = self.path.rstrip("/")
                portal_route = path == "/portal" or self.path.startswith("/portal/api/")
                config_route = path.removeprefix("/v1/") in CONFIG_VERBS
                if portal_route or self._uses_portal_session() or config_route:
                    self.send_header("Cache-Control", "no-store")
                if cookie is not None:
                    self.send_header("Set-Cookie", cookie)
                if retry_after is not None:
                    self.send_header("Retry-After", str(retry_after))
                self.end_headers()
                # HTTP/1.1 HEAD 响应绝不能写体（Content-Length 照发）——否则下一请求帧失步。
                if self.command != "HEAD":
                    self.wfile.write(data)
                self._log_access(status, request_id)

            def _log_access(self, status: int, request_id: str) -> None:
                started = getattr(self, "_request_started", None)
                if started is None:
                    return
                auth_ms = getattr(self, "_auth_ms", None)
                access_logger.info(
                    "verb=%s path=%s status=%s request_id=%s actor=%s auth_ms=%s "
                    "total_ms=%s peer=%s",
                    self.command,
                    self.path,
                    status,
                    request_id,
                    getattr(self, "_access_actor", "-"),
                    auth_ms,
                    int((time.perf_counter() - started) * 1000),
                    self.client_address[0] if self.client_address else "-",
                )

        def _dispatch(handle_name: str):
            def runner(self) -> None:  # noqa: ANN001
                self._begin_request()
                self._admit(getattr(self, handle_name))

            return runner

        setattr(Handler, "do_GET", _dispatch("handle_get"))
        setattr(Handler, "do_POST", _dispatch("handle_post"))
        for method in ("PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "CONNECT", "TRACE"):
            setattr(Handler, f"do_{method}", _dispatch("handle_unsupported"))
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

    def serve(self, host: str, port: int) -> None:
        httpd = None
        sigterm = threading.Event()
        hard_timer: threading.Timer | None = None
        previous_sigterm = None
        try:
            # 同步宿主无事件循环：起 daemon 线程自持 loop 跑看门狗
            self._runtime.start()
            self._check_binding(host)
            self.restore_dreaming()
            # 上游嵌入测试会替换标准 server factory；正常运行始终使用有界实现。
            server_cls = (
                ThreadingHTTPServer
                if ThreadingHTTPServer is not _StdThreadingHTTPServer
                else _BoundedThreadingHTTPServer
            )
            httpd = server_cls((host, port), self.handler_cls())
            httpd.daemon_threads = True
            logger.info(
                "agent-memory server (profile=%s) on http://%s:%s",
                self.config.profile,
                host,
                port,
            )
            previous_sigterm = signal.getsignal(signal.SIGTERM)
            hard_timer = threading.Timer(_HARD_EXIT_SECONDS, os._exit, args=(0,))
            hard_timer.daemon = True

            def _on_sigterm(signum, frame) -> None:  # noqa: ANN001
                if sigterm.is_set():
                    return
                sigterm.set()
                hard_timer.start()
                logger.info(
                    "SIGTERM received; draining (join deadline %.0fs, hard exit %.0fs)",
                    _DRAIN_JOIN_SECONDS,
                    _HARD_EXIT_SECONDS,
                )
                # BaseServer.shutdown() 会阻塞等待 serve_forever 退出；本处理器恰在
                # 主线程里中断了 serve_forever——同线程调用即自死锁，必须换线程。
                threading.Thread(target=httpd.shutdown, daemon=True).start()

            try:
                signal.signal(signal.SIGTERM, _on_sigterm)
            except (OSError, ValueError):
                logger.warning(
                    "SIGTERM graceful shutdown unavailable in this context; "
                    "default immediate termination applies"
                )
            httpd.serve_forever()
        except KeyboardInterrupt:
            logger.info("agent-memory server interrupted (SIGINT)")
        finally:
            try:
                if httpd is not None and sigterm.is_set():
                    # SIGTERM：受限期排空，不沿用 SIGINT 的全量等待语义。
                    self._drain_after_accept_stop(httpd)
                    logger.info("agent-memory server stopped (graceful)")
                else:
                    # SIGINT / 启动失败 / 外部 shutdown：保持既有语义——即便
                    # server_close 或启动失败，runtime.close(wait=True) 也必须执行。
                    try:
                        if httpd is not None:
                            httpd.server_close()
                    finally:
                        self.close(wait=True)
                    if httpd is not None:
                        logger.info("agent-memory server stopped")
            finally:
                if hard_timer is not None:
                    hard_timer.cancel()
                if previous_sigterm is not None:
                    try:
                        signal.signal(signal.SIGTERM, previous_sigterm)
                    except (OSError, ValueError):
                        pass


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
        srv.serve(args.host, args.port)
    except (ValidationError, OSError) as exc:
        logger.error("HTTP server refused to start: %s", exc)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
