# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Base surface-server — kernel assembly + the legacy verb dispatch.

:class:`Server` is the **base class** every protocol surface builds on: it holds
one assembled runtime (config + api + ingest lifecycle) and exposes :attr:`api`
plus :meth:`dispatch`. ``dispatch`` serves historical in-process callers of the
legacy envelope; HTTP, CLI and MCP all call the same-named ``MemoryAPI`` method
directly through ``api_contract.invoke_api``. A concrete
surface subclasses this class and adds its transport (see
:class:`jiuwen_memory_entry.http_server.__main__.HttpServer` for the HTTP/socket
surface); the CLI's ``InProcessClient`` uses the base directly.

The build uses :func:`api.assemble_server_runtime` to resolve configured components.
With the offline defaults, the runtime uses in-memory storage.

本模块是 Access 的 **composition root**：只通过 ``jiuwen_memory.api.assemble_server_runtime``
装配内核（传入 dict，不 import ``jiuwen_memory.config``）。公开面只保留 ``api``、
``dispatch()`` 和 surface lifecycle，不暴露 raw KV。

本模块仍按 flat import root 使用（``import server`` / ``import profiles``）。
内核依赖改为 ``jiuwen_memory.api``；本地脚本把仓库根与 ``jiuwen_memory_entry/core`` 放入
``PYTHONPATH``，这里仅在直接运行时把仓库根追加为兜底路径。
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable
from dataclasses import replace
from threading import Lock
from typing import Any

from profiles import Config

from jiuwen_memory.api import (
    AUTO_SECURITY_RUNTIME,
    COLLECTIVE_MANAGER_ID,
    CloseableSecurityCapability,
    Credentials,
    EvolveMode,
    HumanViewRuntime,
    MemoryRuntime,
    RequestSecurityContext,
    Scope,
    ServerRuntime,
    _prepare_document_dreaming,
    assemble_server_runtime,
    fixed_personal_owner,
)
from jiuwen_memory_entry.core.dispatch_request import DispatchRequest
from jiuwen_memory_entry.core.legacy_request_adapter import build_legacy_dispatch_request

_AUTO_SECURITY = AUTO_SECURITY_RUNTIME

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO not in sys.path:
    # 直接运行且未做 editable 安装/PYTHONPATH 配置时的兜底。导入优先级由 Docker
    # editable 安装或 scripts/run-*.sh 保证，避免运行时把路径强插到最前。
    sys.path.append(_REPO)


class Server:
    """Assembled runtime + shared dispatch; base for all protocol surfaces."""

    def __init__(
        self, config: Config, runtime: MemoryRuntime, security_runtime: Any = None
    ) -> None:
        self.config = config
        self._runtime = runtime
        self.security_runtime = security_runtime
        self._uses_configured_security = True
        self._profile_interval: int | None = None
        self._profile_owners: set[tuple[str, str, str]] = set()
        self._profile_lock = Lock()
        self.startup_stop_requested: Callable[[], bool] | None = None

    @staticmethod
    def resident_config(config: Config) -> Config:
        """Select the document scheduler only for long-lived standalone hosts."""
        memory = config.settings.get("memory_api")
        if not memory:
            return config
        prepared, _, _ = _prepare_document_dreaming(
            memory, resident=True, allow_default_index=True,
        )
        if prepared is memory:
            return config
        return replace(config, settings={**config.settings, "memory_api": prepared})

    def register_profile_owner(self, security: RequestSecurityContext) -> None:
        if self._profile_interval is None:
            return
        actor = security.auth.actor
        if not actor.org or not actor.user or actor.user == COLLECTIVE_MANAGER_ID:
            return
        owner = Scope(org=actor.org, space=actor.space, user=actor.user)
        key = (owner.org, owner.space, owner.user)
        with self._profile_lock:
            if key in self._profile_owners:
                return
            self._profile_owners.add(key)
        try:
            self.api.evolve(
                owner, EvolveMode.MEMORY_CONSOLIDATE, dreaming=True,
                security=security, interval=self._profile_interval, reuse_existing=True,
            )
        except Exception as exc:
            with self._profile_lock:
                self._profile_owners.discard(key)
            logging.getLogger(__name__).warning(
                "Profile schedule registration failed; will retry: %s", type(exc).__name__,
            )

    @property
    def api(self):
        return self._runtime.api

    @property
    def human_view(self):
        return self._runtime.human_view if isinstance(self._runtime, HumanViewRuntime) else None

    async def start_background(self) -> None:
        """异步面宿主调用：起看门狗等后台组件（绑当前 loop，F07 §12.10）。"""
        await self._runtime.start_background()

    def start(self) -> None:
        """同步面宿主调用：daemon 线程自持 loop 起后台组件（F07 §12.10）。"""
        self._runtime.start()

    @property
    def audit(self):
        """返回供认证边界记录入口事件的共享审计器。"""
        if isinstance(self._runtime, ServerRuntime):
            return self._runtime.audit
        return None

    @property
    def authenticator(self):
        return getattr(self.security_runtime, "authenticator", None)

    @property
    def rate_limiter(self):
        return getattr(self.security_runtime, "rate_limiter", None)

    @property
    def workload_guard(self):
        guard = getattr(self.security_runtime, "workload_guard", None)
        authenticator = self.authenticator
        if authenticator is None or not authenticator.requires_concurrency_guard():
            return None
        return guard

    @property
    def binding_policy(self):
        return getattr(self.security_runtime, "binding_policy", None)

    @classmethod
    def build(
        cls,
        config: Config,
        spaces: Any = None,
        *,
        security_runtime: Any = _AUTO_SECURITY,
        log_kv_backend: bool = False,
    ) -> Server:
        """Assemble a runtime from ``config`` and return a ``cls`` instance.

        ``config.settings`` 是合并后的完整配置字典，含 profiles 层自有的 ``profile`` /
        ``policies`` 等顶层键；其中 ``memory_api`` 段（若有）才是交给内核的**两级命名空间**
        装配配置，由 :func:`api.assemble_server_runtime` 合并覆盖到内置默认之上。须**只取该段**
        交装配 —— 整包传入会让 ``profile`` / ``policies`` 撞上新配置解析期的顶层段名
        校验而报错。无该段时（纯 ``OFFLINE`` 档）``config=None`` 回落进程内默认实现。
        """
        memory_api = config.settings.get("memory_api")
        runtime = assemble_server_runtime(
            policies=config.policies or None,
            config=memory_api,
            security_runtime=security_runtime,
            log_kv_backend=log_kv_backend,
        )
        try:
            server = cls(config, runtime, runtime.security_runtime)
            server._uses_configured_security = security_runtime is _AUTO_SECURITY
            return server
        except BaseException as assembly_error:
            try:
                runtime.close(wait=True)
            except BaseException as cleanup_error:
                raise assembly_error from cleanup_error
            raise

    def dispatch(
        self,
        verb: str | DispatchRequest,
        payload: dict[str, Any] | None = None,
        *,
        security: RequestSecurityContext,
    ) -> tuple[int, dict[str, Any]]:
        """Route a legacy request through the shared handler.

        ``security`` is an adapter-produced trusted context, **required**. This
        compatibility path serves historical in-process callers; HTTP, CLI and MCP
        call ``api`` directly. Callers without a trusted identity source must not
        use this path—route through HTTP/API-Key instead.
        """
        from handler import dispatch as _dispatch

        if isinstance(verb, DispatchRequest):
            status, body = _dispatch(self, verb)
            return status, dict(body)
        if security is None:
            from jiuwen_memory.api import ValidationError

            raise ValidationError("dispatch requires an explicit trusted security context")
        request = build_legacy_dispatch_request(verb, payload or {}, security=security)
        status, body = _dispatch(self, request)
        return status, dict(body)

    def close(self, *, wait: bool = True) -> None:
        """关闭公开装配句柄；旧手工构造路径单独关闭额外的安全组合。"""
        try:
            self._runtime.close(wait=wait)
        finally:
            assembled_security = (
                self._runtime.security_runtime if isinstance(self._runtime, ServerRuntime) else None
            )
            if self.security_runtime is not assembled_security and isinstance(
                self.security_runtime, CloseableSecurityCapability
            ):
                self.security_runtime.close()

    def restore_dreaming(self) -> None:
        """重启恢复注册态 dreaming 任务（dreaming F13 D8）——**长命 surface** 启动时调用。

        短命进程（CLI 命令、一次性脚本）不得调用：恢复会取实例锁并把注册表
        全部任务装配进本进程调度器，短命进程退出会让全部定时任务停摆。
        单实例仅对租约竞争有界重试。主备模式可以待命启动。
        ``restore_dreaming`` 不属于 MemoryAPI 公共契约（任意主体可触发的恢复
        会把部署模型决定权让渡给调用方），经 getattr 探测。
        """
        restore = getattr(self.api, "restore_dreaming", None)
        if callable(restore):
            if self.startup_stop_requested is None:
                restore()
            else:
                restore(stop_requested=self.startup_stop_requested)
                if self.startup_stop_requested():
                    return
        memory = self.config.settings.get("memory_api") or {}
        _, _, self._profile_interval = _prepare_document_dreaming(
            memory, allow_default_index=True,
        )
        if self._profile_interval is not None and self._uses_configured_security:
            owner = fixed_personal_owner(memory)
            if owner is not None:
                security = self._runtime.authenticate(Credentials())
                if security.auth.actor == owner:
                    self.register_profile_owner(security)


def default_spaces() -> dict[str, Any]:
    """Default scope/namespace registry (none needed for the in-memory build)."""
    return {}


def build(config: Config, spaces: Any = None) -> Server:
    """Module-level assembly shim for callers using the flat import root."""
    return Server.build(config, spaces)
