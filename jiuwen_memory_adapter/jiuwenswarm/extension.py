"""memoryVault management page registered in Swarm's Gateway."""

import asyncio
import os
import sqlite3
import sys
from contextlib import AsyncExitStack
from urllib.parse import urlsplit

import yaml
from agent_gateway.auth.service import ModelAuthRequired, live_session
from agent_gateway.enterprise import is_enterprise
from agent_gateway.extensions.sdk import ApplicationPluginExtension, FrontendContribution

from jiuwen_memory_adapter.jiuwenswarm.security_control import (
    StateConflict,
    SwarmProtectionStore,
)
from jiuwen_memory_adapter.jiuwenswarm.security_install import (
    load_memory_config,
    read_installation,
    swarm_infra_dir,
)

_GET = "plugin.memoryvault.get"
_SET = "plugin.memoryvault.set"
_SET_POLICY = "plugin.memoryvault.policy.set"
_SET_CREDENTIAL_WRITE = "plugin.memoryvault.credential_write_compatibility.set"


def _same_origin(ws, configured):
    headers = getattr(ws, "headers", None)
    if headers is None:
        # The WebChannel also supports an HTTP RPC outbound; this app uses browser WS only.
        headers = getattr(getattr(ws, "request", None), "headers", {})
    value = headers.get("origin", "")
    if not isinstance(value, str):
        return False
    try:
        origin = urlsplit(value)
    except ValueError:
        return False
    if origin.scheme not in {"http", "https"} or not origin.netloc:
        return False
    return value == configured if configured else origin.netloc == headers.get("host", "")


def _configured_write_redaction(path):
    if not path:
        return None
    try:
        config = load_memory_config(path)
    except (OSError, RecursionError, TypeError, ValueError, yaml.YAMLError):
        return None
    settings = config.get("globals", {}) if isinstance(config, dict) else None
    if not isinstance(settings, dict):
        return None
    enabled = settings.get("privacy_enabled", False)
    return enabled if isinstance(enabled, bool) else None


class MemoryVaultApplication(ApplicationPluginExtension):
    plugin_id = "memoryvault"

    async def initialize(self, config):
        self._store = None
        infra = swarm_infra_dir()
        try:
            settings = read_installation(infra)
        except (OSError, RecursionError, ValueError) as exc:
            config.logger.warning("memoryVault installation unavailable (%s)", type(exc).__name__)
            return
        self._memory_config = settings.get("memory_config")
        owner = settings.get("owner") or os.getenv("MEMORYVAULT_SWARM_OWNER_ID", "").strip()
        self._owner = owner if not is_enterprise() else ""
        self._origin = settings.get("origin") or (
            os.getenv("MEMORYVAULT_SWARM_WEB_ORIGIN", "").rstrip("/")
        )
        self._store = await asyncio.to_thread(
            SwarmProtectionStore, infra / "memoryvault" / "control.sqlite3",
        ) if self._owner else None

    async def shutdown(self):
        self._store = None

    def frontend_asset_root(self):
        root = self._get_extension_dir()
        return root / "frontend" if root is not None else None

    def frontend_contributions(self):
        return (FrontendContribution(
            id="memoryvault-settings", nav_key="app:memoryvault", title="mV",
            entrypoint="index.html", position=100,
        ),) if not is_enterprise() else ()

    def bind_web_channel(self, channel, services):
        async def authorize(ws):
            if self._store is None or not _same_origin(ws, self._origin):
                return False
            session_id = getattr(ws, "_jiuwen_auth_session", None)
            if not isinstance(session_id, str) or not session_id:
                return False
            try:
                session = await asyncio.to_thread(live_session, session_id, False)
            except ModelAuthRequired:
                return False
            return getattr(session, "user_id", None) == self._owner

        def handler(update_setting=None, field="enabled"):
            async def dispatch(ws, req_id, params, _session_id):
                try:
                    if not await authorize(ws):
                        code = "FORBIDDEN"
                        error = "请从 Swarm 使用实例所有者账号登录。"
                    else:
                        if update_setting is not None:
                            if (
                                not isinstance(params, dict)
                                or set(params) != {field, "revision"}
                            ):
                                raise ValueError("invalid settings fields")
                            result = await asyncio.to_thread(
                                update_setting, self._store, params[field], params["revision"],
                            )
                        else:
                            result = await asyncio.to_thread(self._store.public)
                        configured = await asyncio.to_thread(
                            _configured_write_redaction, self._memory_config,
                        )
                        result["memory_write_redaction"] = {
                            "configured": configured,
                            # A live Worker only publishes after opening the privacy-enabled SDK.
                            "effective": True if result["configuration"] is not None else None,
                        }
                        await channel.send_response(ws, req_id, ok=True, payload=result)
                        return
                except StateConflict:
                    code, error = "STATE_CONFLICT", "设置已变化，请刷新后重试。"
                except ValueError:
                    code, error = "BAD_REQUEST", "保护设置无效。"
                except (OSError, sqlite3.Error):
                    code, error = "UNAVAILABLE", "暂时无法读取保护状态。"
                await channel.send_response(ws, req_id, ok=False, code=code, error=error)

            return dispatch

        channel.register_method(_GET, handler(), local_only=True)
        channel.register_method(
            _SET, handler(SwarmProtectionStore.set_enabled), local_only=True,
        )
        channel.register_method(
            _SET_POLICY, handler(SwarmProtectionStore.set_policy, "policy"), local_only=True,
        )
        channel.register_method(
            _SET_CREDENTIAL_WRITE,
            handler(SwarmProtectionStore.set_credential_write_compatibility),
            local_only=True,
        )


class MemoryVaultWorker(ApplicationPluginExtension):
    plugin_id = "memoryvault"
    _close = None

    async def initialize(self, config):
        from jiuwen_memory_adapter.jiuwenswarm.security_worker import (
            MemoryConfigurationError,
            guard_unavailable_worker,
            start_installed_worker,
        )
        from jiuwen_memory_adapter.jiuwenswarm.security_write import (
            install_swarm_sdk_write_compatibility,
        )

        infra = swarm_infra_dir()
        state_path = infra / "memoryvault" / "control.sqlite3"
        async with AsyncExitStack() as stack:
            try:
                settings = read_installation(infra)
                store = await asyncio.to_thread(SwarmProtectionStore, state_path)
                compatibility = await asyncio.to_thread(store.credential_write_compatibility)
                if compatibility["enabled"]:
                    stack.callback(install_swarm_sdk_write_compatibility())
                stack.push_async_callback(await start_installed_worker(settings))
            except Exception as exc:
                reason = (
                    str(exc) if isinstance(exc, MemoryConfigurationError) else type(exc).__name__
                )
                config.logger.warning("memoryVault Worker setup failed (%s)", reason)
                stack.push_async_callback(guard_unavailable_worker(state_path))
            else:
                config.logger.info("memoryVault protection mounted in resident Swarm Worker")
            self._close = stack.pop_all().aclose

    async def shutdown(self):
        if self._close is not None:
            await self._close()
            self._close = None


async def register_extensions(registry):
    if "jiuwenswarm.server.worker.runtime_bootstrap" in sys.modules:
        if is_enterprise():
            return []
        return [MemoryVaultWorker()]
    plugin = MemoryVaultApplication()
    registry.register_application_plugin(plugin)
    return [plugin]
