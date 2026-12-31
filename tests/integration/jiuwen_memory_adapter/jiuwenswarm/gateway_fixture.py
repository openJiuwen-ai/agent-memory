"""Isolate an installed Swarm Gateway and resident Worker for browser-to-tool tests."""

import asyncio
import json
import logging
import socket
import sys
from contextlib import asynccontextmanager
from time import time
from types import SimpleNamespace
from urllib.parse import urljoin

import pytest
import uvicorn
from agent_gateway.auth import service
from agent_gateway.auth.account_kit import Credential, LoginOutcome
from agent_gateway.auth.session_store import AuthSessionStore
from agent_gateway.channel_manager.base import RobotMessageRouter
from agent_gateway.channel_manager.web.web_channel_app import build_web_channel_app
from agent_gateway.channel_manager.web.web_connect import WebChannel, WebChannelConfig
from agent_gateway.common import paths
from agent_gateway.extensions import manager
from agent_gateway.extensions.registry import ExtensionRegistry
from openjiuwen.core.runner.callback.framework import AsyncCallbackFramework
from playwright.async_api import async_playwright, expect

from jiuwen_memory_adapter.jiuwenswarm.extension import MemoryVaultWorker
from jiuwen_memory_adapter.jiuwenswarm.security_install import install


def configure_gateway(root, monkeypatch, user):
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(root))
    monkeypatch.setenv("AGENT_GATEWAY_DATA_DIR", str(root))
    monkeypatch.setattr(paths, "_workspace_base_dir", root)
    monkeypatch.setattr(paths, "_config_dir", root / "config")
    monkeypatch.setattr(manager, "get_config", lambda: {
        "extensions": {"include_package_extensions": False},
    })
    monkeypatch.setenv("LOGIN_AUTH_SIMULATE", "true")
    config = root / "config"
    config.mkdir(exist_ok=True, parents=True)
    (config / "config.yaml").write_text("config_version: 0.2.12", encoding="utf-8")
    auth = AuthSessionStore(persist=False)
    monkeypatch.setattr(service, "_service", service.AuthService(flow=object(), store=auth))
    credential = Credential("local-fixture", "", time() + 900)
    return auth.create(LoginOutcome(credential, user, "Owner"))


async def edit_profile(vault, mode, owner):
    """Use Work and Code's real Markdown tools before the Worker opens its own SDK."""
    from jiuwen_memory.api import Scope
    from jiuwen_memory_adapter.jiuwenswarm.agent_memory_provider import _InProcessClient, _Scope
    from jiuwen_memory_adapter.jiuwenswarm.coding_memory import CodingMemoryScene
    from jiuwen_memory_adapter.jiuwenswarm.memory_scene import MemorySceneContext
    from jiuwen_memory_adapter.jiuwenswarm.work_memory import WorkMemoryScene
    from tests.integration.security.test_memory_privacy import security

    writer = await asyncio.to_thread(
        _InProcessClient, str(vault.path), manage_configuration=False,
        security_provider=lambda: security(Scope(org="local", user=owner.user_id)),
    )
    try:
        scope = _Scope(org="local", user=owner.user_id)
        ctx = MemorySceneContext(writer, scope, str, lambda: False, False, "")
        scene, tool = (
            (CodingMemoryScene("demo"), "agent_memory_coding_memory_edit")
            if mode == "code" else (WorkMemoryScene(), "agent_memory_edit_md_file")
        )
        result = json.loads(await scene.handle_tool_call(ctx, tool, {
            "md_filename": "USER.md", "old_text": "native profile placeholder",
            "new_text": "native profile 13900139006",
        }))
        if not result["success"] or result["count"] != 1:
            pytest.fail("原生工具未成功修改指定的画像")
        if "13900139006" in str(result) or "[JW-PRIVATE:" not in str(result):
            pytest.fail("工具返回的画像没有正确脱敏")
        profile, = (vault.path.parent / "protected" / "documents").rglob("USER.md")
        text = profile.read_text(encoding="utf-8")
        if "native profile" not in text or "13900139006" in text:
            pytest.fail("画像未正确脱敏落盘")
    finally:
        await writer.close()


async def _configure(page, mode):
    await expect(page.locator("#write-redaction")).to_have_text("已配置开启，写入端生效状态未确认")
    await expect(page.locator("#status")).to_have_attribute("data-state", "enabled", timeout=20000)
    await expect(page.get_by_text("仅主 Agent 可从记忆中读取原文")).to_be_visible()
    await expect(page.get_by_text("改发复检通过的脱敏内容")).to_be_visible()
    master = page.get_by_label("允许 Agent 读取敏感原文", exact=True)
    s2 = page.get_by_label("S2 个人隐私", exact=True)
    s3 = page.get_by_label("S3 高敏信息", exact=True)
    use = page.get_by_label("凭据使用", exact=True)
    await expect(use).to_be_checked()
    await expect(master).to_be_checked()
    await expect(s2).to_be_checked()
    await expect(s3).not_to_be_checked()
    for outlet in ("模型请求", "工具调用", "回复用户", "子 Agent 通信"):
        allow = page.get_by_label(outlet + "允许使用", exact=True)
        await allow.uncheck()
        for grade in ("S2", "S3"):
            select = page.get_by_label(f"{outlet} {grade} 处理策略", exact=True)
            await expect(select).to_be_disabled()
            await expect(select).to_have_value("continue")
        await allow.check()
        for grade in ("S2", "S3"):
            select = page.get_by_label(f"{outlet} {grade} 处理策略", exact=True)
            await select.select_option("ask" if mode == "work" else "continue")
    await s3.check()
    await master.uncheck()
    for box in (s2, s3):
        await expect(box).not_to_be_checked()
        await expect(box).to_be_disabled()
    if mode == "code":
        await master.check()
        await s2.check()
    await expect(use).to_be_checked()
    await page.locator("#policy-save").click()
    await expect(page.locator("#policy-feedback")).to_have_text("策略已保存")
    await expect(page.locator("#status")).to_have_attribute("data-state", "enabled", timeout=15000)
    await page.reload()
    await expect(use).to_be_checked()
    await expect(page.get_by_label("模型请求 S2 处理策略")).to_have_value(
        "ask" if mode == "work" else "continue"
    )
    await expect(s3).not_to_be_checked()
    await expect(s2).to_be_checked(checked=mode == "code")


async def _browser(origin, owner, mode):
    async with async_playwright() as driver:
        browser = await driver.chromium.launch(
            headless=True, channel="msedge" if sys.platform == "win32" else None,
        )
        try:
            context = await browser.new_context()
            await context.add_cookies([{
                "name": "jiuwenswarm_auth", "value": owner.session_id, "url": origin,
                "httpOnly": True,
            }])
            response = await context.request.get(urljoin(origin, "/api/application-plugins"))
            entry, = (await response.json())["plugins"]
            if entry["plugin_id"] != "memoryvault":
                pytest.fail("Gateway 没有加载 memoryVault")
            page = await context.new_page()
            await page.goto(urljoin(origin, entry["entry_url"]))
            await _configure(page, mode)
        finally:
            await browser.close()


@asynccontextmanager
async def installed_application(vault, root, owner, mode):
    logger = logging.getLogger(__name__)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        install(
            root, owner=owner.user_id, origin=origin, memory_config=vault.path, mcp=["local"],
        )
        registry = ExtensionRegistry(AsyncCallbackFramework(), {}, logger)
        await manager.ExtensionManager(registry).load_all_extensions()
        channel = WebChannel(WebChannelConfig(enabled=True), RobotMessageRouter())
        channel.on_message(lambda _: False)
        registry.bind_application_plugins(channel)
        server = uvicorn.Server(uvicorn.Config(
            build_web_channel_app(channel), log_config=None, access_log=False,
        ))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        worker = MemoryVaultWorker()
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("local gateway failed")
                    await asyncio.sleep(0.01)
            await worker.initialize(SimpleNamespace(logger=logger))
            await _browser(origin, owner, mode)
            _, _, policy = await asyncio.to_thread(vault.store.snapshot)
            if policy.read_s2 is not (mode == "code") or policy.read_s3:
                pytest.fail("Worker 的 S2 / S3 读取授权与页面设置不一致")
            if not policy.credential_use:
                pytest.fail("Worker 未启用凭据使用")
            yield
        finally:
            server.should_exit = True
            await worker.shutdown()
            await task
