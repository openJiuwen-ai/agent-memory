# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MCP 工具面：契约锁、安全注入与功能闭环（与 test_cli.py 同一验证口径）。

MCP 工具是手写的（不像 HTTP/CLI 从 MemoryAPI 反射生成），契约锁测试是防
「工具签名与 API 签名漂移」的唯一防线：参数名集合与契约**全量相等**（as_of 漂移
的教训——子集锁会放行静默缺失）、代表性 payload 形状全部与 ``api_contract``
对齐断言。功能闭环重点钉住本特性的核心语义：evolve→job_status 任务闭环（旧 7
工具时代的断链）与 consolidate→trace 血缘链。

工具为 async（FastMCP 在事件循环线程裸调工具函数，而同步 MemoryAPI 方法内部
经 asyncio.run 桥接协程，故执行体经 asyncio.to_thread 隔离）；测试用
asyncio.run 驱动，与真实 MCP 调用路径一致。
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import sys
import time
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("mcp.server.fastmcp")

# __main__ 在模块级把 sys.argv[1:] 当配置路径读取、按环境变量装配认证器；
# pytest 的 argv 与宿主环境不得影响导入结果，先钉住再导入。认证模式环境变量
# 同样只在导入期被读取一次（模块级 _build_server），导入完成（或失败）
# 后立即还原，不向同进程后续测试泄漏全局状态；测试依赖的 dev 认证器已随导入
# 固化为 mcp_main._SRV.security_runtime，还原不影响本文件行为。
_AUTH_MODE_ENV = "JIUWEN_MEMORY_MCP_AUTH_MODE"
_ORIG_AUTH_MODE = os.environ.get(_AUTH_MODE_ENV)
os.environ[_AUTH_MODE_ENV] = "dev"
_ARGV = sys.argv
sys.argv = ["mcp"]
try:
    from jiuwen_memory_entry.mcp_server import __main__ as mcp_main
    from jiuwen_memory_entry.mcp_server.__main__ import _build_server
finally:
    sys.argv = _ARGV
    if _ORIG_AUTH_MODE is None:
        os.environ.pop(_AUTH_MODE_ENV, None)
    else:
        os.environ[_AUTH_MODE_ENV] = _ORIG_AUTH_MODE

from pydantic import ValidationError as PydanticValidationError  # noqa: E402

from jiuwen_memory.api import (  # noqa: E402
    Credentials,
    Scope,
    Surface,
    ValidationError,
)
from jiuwen_memory_entry.core.api_contract import (  # noqa: E402
    api_method_names,
    is_known_verb,
    method_contract,
    parse_request,
)
from tests.unit.jiuwen_memory_entry.fixtures import (  # noqa: E402
    DEV_MANAGEMENT_CASES,
    fixed_dev_management_config,
    seed_dev_management_space,
)

try:  # mcp 版本差异防御：旧版无 ToolError 导出时降级为 RuntimeError
    from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402
except ImportError:  # pragma: no cover
    ToolError = RuntimeError  # type: ignore[assignment,misc]

pytestmark = pytest.mark.unit

SCOPE = {"org": "local", "user": "developer"}
MCP_EXCLUDED_VERBS = {"quarantine_source", "release_source"}
COLLECTIVE_DIMENSION = {"org": "local", "space": "team-a", "kind": "team", "id": "alpha"}


@pytest.mark.parametrize("fail_in_session", [False, True])
def test_stdio_lifespan_starts_and_closes_server(monkeypatch, fail_in_session) -> None:
    server = Mock(start_background=AsyncMock())
    monkeypatch.setattr(mcp_main, "_SRV", server)

    async def run_transport() -> None:
        server.start_background.assert_awaited_once_with()
        server.close.assert_not_called()
        if fail_in_session:
            raise RuntimeError("session failed")

    transport = AsyncMock(side_effect=run_transport)
    monkeypatch.setattr(mcp_main.FastMCP, "run_stdio_async", transport)

    if fail_in_session:
        with pytest.raises(RuntimeError, match="session failed"):
            asyncio.run(mcp_main.mcp.run_stdio_async())
    else:
        asyncio.run(mcp_main.mcp.run_stdio_async())
    transport.assert_awaited_once_with()
    server.close.assert_called_once_with()


@pytest.mark.parametrize("failed_step", ["restore", "transport"])
def test_main_closes_server_if_transport_lifespan_is_never_entered(
    monkeypatch, failed_step
) -> None:
    server = Mock()
    transport = Mock()
    monkeypatch.setattr(mcp_main, "_SRV", server)
    monkeypatch.setattr(mcp_main, "_TRANSPORT", "stdio")
    monkeypatch.setattr(mcp_main.mcp, "run", transport)
    error = RuntimeError(failed_step)
    if failed_step == "restore":
        server.restore_dreaming.side_effect = error
    else:
        transport.side_effect = error

    with pytest.raises(RuntimeError) as caught:
        mcp_main.main()
    assert caught.value is error, "main() must report the original error"
    server.close.assert_called_once_with(wait=True)


# 工具名 → (MemoryAPI 方法名, 代表性最小合法 payload)。payload 同时锁「形状可过
# parse_request」——工具转发给 _invoke 的键名集合必须与这里给出的契约一致。
TOOL_CASES: dict[str, tuple[str, dict[str, Any]]] = {
    "memory_read_md_file": (
        "read_md_file",
        {"context": {"scope": SCOPE}, "md_filename": "USER.md", "line_range": [1, 2]},
    ),
    "memory_delete_md_file": (
        "delete_md_file", {"context": {"scope": SCOPE}, "md_filename": "USER.md",
                           "old_text": "", "item_id": "u1"},
    ),
    "memory_edit_md_file": (
        "edit_md_file",
        {
            "context": {"scope": SCOPE},
            "md_filename": "USER.md",
            "old_text": "old",
            "new_text": "new",
        },
    ),
    "memory_continuity_task": ("continuity_task", {"scope": {"org": "o", "space": "p"},
                                      "request": {"operation": "create", "request_id": "r"}}),
    "memory_continuity_relation": ("continuity_relation", {"scope": {"org": "o", "space": "p"},
        "expected_revision": 0, "relation": {"relation_id": "r", "relation_type": "supports",
        "source": {"scope": SCOPE, "unit_id": "a", "content_digest": "0" * 64},
        "target": {"scope": SCOPE, "unit_id": "b", "content_digest": "1" * 64}}}),
    "memory_continuity_recover": ("continuity_recover", {"scope": {"org": "o", "space": "p"}}),

    "memory_add": (
        "add",
        {
            "content": "hello",
            "scope": SCOPE,
            "source": "text",
            "assets": ["file:///a.png"],
            "occurred_at": "2026-06-17T10:00:00+00:00",
            "event_time": "2001-01-01T00:00:00+00:00",
            "system_metadata": {"infer": "true"},
            "user_metadata": {"project": "x"},
        },
    ),
    "memory_add_async": (
        "add_async",
        {
            "content": "hello",
            "scope": SCOPE,
            "source": "text",
            "occurred_at": "2026-06-17T10:00:00+00:00",
            "event_time": "2001-01-01T00:00:00+00:00",
            "system_metadata": {"infer": "true"},
            "user_metadata": {"project": "x"},
        },
    ),
    "memory_batch_add": (
        "batch_add",
        {
            "items": [{"content": "a"}],
            "scope": SCOPE,
            "source": "text",
            "stream_id": "s1",
            "occurred_at": "2026-06-17T10:00:00+00:00",
            "system_metadata": {"batch": "true"},
            "user_metadata": {"project": "x"},
        },
    ),
    "memory_batch_add_async": (
        "batch_add_async",
        {
            "items": [{"content": "a"}],
            "scope": SCOPE,
            "source": "text",
            "stream_id": "s1",
            "occurred_at": "2026-06-17T10:00:00+00:00",
            "system_metadata": {"batch": "true"},
            "user_metadata": {"project": "x"},
        },
    ),
    "memory_search": (
        "search",
        {
            "query": "hello",
            "context": {
                "scope": SCOPE,
                "extensions": {"query_context": ["用户：hello", "助手：hi"]},
            },
            "as_of": "2026-06-17T10:30:00+00:00",
            "filters": {"field": "tags", "op": "contains", "value": "a"},
            "disclosure": "l2",
        },
    ),
    "memory_list": (
        "list",
        {
            "scope": SCOPE,
            "memory_types": ["episodic"],
            "extensions": {"k": "v"},
            "filters": {"field": "tier", "op": "eq", "value": "episodic"},
        },
    ),
    "memory_get": ("get", {"unit_id": "u1", "scope": SCOPE, "as_of": "2026-06-17T10:30:00+00:00"}),
    "memory_update": (
        "update",
        {"unit_id": "u1", "scope": SCOPE, "patch": {"content": "x"}},
    ),
    "memory_batch_update": (
        "batch_update",
        {
            "selector": {"unit_ids": ["u1"], "scope": SCOPE},
            "patches": [{"tags": ["t"]}],
            "limit": None,
            "continue_on_error": True,
        },
    ),
    "memory_delete": ("delete", {"selector": {"unit_ids": ["u1"], "scope": SCOPE}}),
    "memory_evolve": (
        "evolve",
        {
            "scope": SCOPE,
            "mode": "extract",
            "channel": "background",
            "dreaming": None,
            "interval": 0,
            "hierarchy_options": None,
            "reuse_existing": False,
            "candidate": {"type": "predicate", "limit": 10},
        },
    ),
    "memory_check_write": (
        "check_write",
        {"scope": SCOPE, "tags": ["t"], "system_metadata": {"k": "v"}, "user_metadata": {"k": "v"}},
    ),
    "memory_submit_ingest": (
        "submit_ingest",
        {
            "content": "doc",
            "scope": SCOPE,
            "source": "text",
            "payload_id": "p1",
            "source_ref": "file:///tmp/a.pdf",
            "assets": ["file:///tmp/a.pdf"],
            "tags": ["doc"],
            "system_metadata": {"k": "v"},
            "user_metadata": {"k": "v"},
            "occurred_at": "2026-06-17T10:30:00+00:00",
        },
    ),
    "memory_job_status": ("job_status", {"job_id": "j1"}),
    "memory_job_cancel": ("job_cancel", {"job_id": "j1"}),
    "memory_admin_get": ("admin_get", {"key": "k"}),
    "memory_admin_set": ("admin_set", {"key": "k", "value": "v"}),
    "memory_admin_all": ("admin_all", {}),
    "memory_inspect": ("inspect", {"unit_ids": ["u1"], "scope": SCOPE}),
    "memory_trace": ("trace", {"unit_id": "u1", "scope": SCOPE}),
    "memory_audit": ("audit", {"filters": {}}),
    "memory_verify_audit": (
        "verify_audit",
        {"after_sequence": 0, "page_size": 100, "max_samples": 5, "anchor_policy": "if_configured"},
    ),
    "memory_grant": (
        "grant",
        {
            "grant": {
                "grantor": SCOPE,
                "grantee": {"org": "local", "agent": "helper"},
                "actions": ["read"],
            }
        },
    ),
    "memory_revoke": (
        "revoke",
        {
            "grant": {
                "grantor": SCOPE,
                "grantee": {"org": "local", "agent": "helper"},
                "actions": ["read"],
            }
        },
    ),
    "memory_create_space": (
        "create_space",
        {"spec": {"org": "local", "space": "team-a", "display_name": "Team A"}},
    ),
    "memory_get_space": ("get_space", {"org": "local", "space": "team-a"}),
    "memory_list_spaces": (
        "list_spaces",
        {"org": "local", "status": "active", "limit": 10, "cursor": None},
    ),
    "memory_update_space": (
        "update_space",
        {"org": "local", "space": "team-a", "patch": {"display_name": "Alpha"}},
    ),
    "memory_archive_space": ("archive_space", {"org": "local", "space": "team-a"}),
    "memory_delete_space": ("delete_space", {"org": "local", "space": "team-a", "mode": "purge"}),
    "memory_export_space": ("export_space", {"org": "local", "space": "team-a"}),
    "memory_space_usage": ("space_usage", {"org": "local", "space": "team-a"}),
    "memory_get_space_policy": ("get_space_policy", {"org": "local", "space": "team-a"}),
    "memory_set_space_policy": (
        "set_space_policy",
        {"org": "local", "space": "team-a", "policy": {}},
    ),
    "memory_list_space_members": ("list_space_members", {"org": "local", "space": "team-a"}),
    "memory_add_space_member": (
        "add_space_member",
        {"org": "local", "space": "team-a", "member": {"scope": SCOPE}},
    ),
    "memory_remove_space_member": (
        "remove_space_member",
        {"org": "local", "space": "team-a", "member": SCOPE},
    ),
    "memory_init_collective_dimension": (
        "init_collective_dimension",
        {"dimension": COLLECTIVE_DIMENSION, "members": [{"scope": SCOPE}]},
    ),
    "memory_add_collective_members": (
        "add_collective_members",
        {"dimension": COLLECTIVE_DIMENSION, "members": [{"scope": SCOPE}]},
    ),
    "memory_remove_collective_members": (
        "remove_collective_members",
        {"dimension": COLLECTIVE_DIMENSION, "targets": [SCOPE]},
    ),
    "memory_list_collective_members": (
        "list_collective_members",
        {"dimension": COLLECTIVE_DIMENSION, "status": "active"},
    ),
}


@pytest.fixture(name="kernel")
def _kernel(monkeypatch):
    """每测试一个全新 OFFLINE 内核（隔离演进任务与调度器状态）。

    工具经 ``_invoke`` 在调用时读模块级 ``_SRV``，monkeypatch 即可换芯。
    """
    config = mcp_main.with_local_dev_security(mcp_main.load_config([mcp_main.OFFLINE]))
    srv = mcp_main.Server.build(config)
    monkeypatch.setattr(mcp_main, "_SRV", srv)
    yield srv
    srv.close(wait=True)


def _wait_job_terminal(job_id: str, scope: dict[str, Any]) -> dict[str, Any]:
    info: dict[str, Any] = {}
    for _ in range(50):
        info = asyncio.run(mcp_main.memory_job_status(job_id=job_id, scope=scope))
        if info["status"] in ("succeeded", "failed", "cancelled"):
            return info
        time.sleep(0.1)
    raise AssertionError(f"job {job_id} not terminal: {info}")


# --- A. 契约锁：工具签名与 MemoryAPI 契约零漂移 -------------------------------- #


def test_mcp_tool_registry_covers_expected_verbs() -> None:
    registered = {name for name in dir(mcp_main) if name.startswith("memory_")}
    assert registered == set(TOOL_CASES), registered ^ set(TOOL_CASES)
    assert MCP_EXCLUDED_VERBS <= api_method_names()
    assert registered == {f"memory_{verb}" for verb in api_method_names() - MCP_EXCLUDED_VERBS}
    for _tool_name, (verb, _payload) in TOOL_CASES.items():
        assert is_known_verb(verb), verb


@pytest.mark.parametrize("verb", sorted(MCP_EXCLUDED_VERBS))
def test_source_governance_tools_cannot_be_called(verb: str) -> None:
    payload = {"scope": SCOPE, "source_key": "source-a"}
    if verb == "quarantine_source":
        payload["reason"] = "review"
    with pytest.raises(ToolError, match=f"Unknown tool: memory_{verb}"):
        asyncio.run(mcp_main.mcp.call_tool(f"memory_{verb}", payload))


def test_collective_membership_roundtrip_through_mcp(tmp_path, monkeypatch) -> None:
    settings = {
        "globals": {"write_document": True, "watch_document": False},
        "markdown_store": {"default": {"target": "local", "params": {"root": str(tmp_path)}}},
        "shadow_index": {"default": {"target": "sqlite"}},
    }
    settings.update(fixed_dev_management_config("root")["memory_api"])
    config = mcp_main.with_local_dev_security(
        mcp_main.load_config([mcp_main.OFFLINE, {"memory_api": settings}])
    )
    server = mcp_main.Server.build(config)
    monkeypatch.setattr(mcp_main, "_SRV", server)
    manager = {**SCOPE, "space": COLLECTIVE_DIMENSION["space"]}
    member = {**manager, "user": "reviewer"}

    async def roundtrip() -> None:
        async def call(verb, **fields):
            _, structured = await mcp_main.mcp.call_tool(
                f"memory_{verb}", {"dimension": COLLECTIVE_DIMENSION, **fields},
            )
            return structured["result"]

        await mcp_main.memory_create_space(spec={"org": manager["org"], "space": manager["space"]})
        roster = await call(
            "init_collective_dimension", members=[{"scope": manager, "role": "manager"}],
        )
        assert [(row["scope"]["user"], row["role"]) for row in roster] == [
            (manager["user"], "manager"),
        ]
        await call("add_collective_members", members=[{"scope": member}])
        active = await call("list_collective_members", status="active")
        assert {row["scope"]["user"] for row in active} == {manager["user"], member["user"]}
        assert await call("remove_collective_members", targets=[member]) == 1
        departed = await call("list_collective_members", status="departed")
        assert [(row["scope"]["user"], row["status"]) for row in departed] == [
            (member["user"], "departed"),
        ]

    try:
        asyncio.run(roundtrip())
    finally:
        server.close(wait=True)


def test_collective_initialization_requires_authority(kernel) -> None:
    with pytest.raises(RuntimeError, match="permission denied"):
        asyncio.run(
            mcp_main.memory_init_collective_dimension(COLLECTIVE_DIMENSION, [{"scope": SCOPE}]),
        )


def test_mcp_ingest_cancel_forwards_target_scope(monkeypatch) -> None:
    invoke = AsyncMock(return_value=None)
    monkeypatch.setattr(mcp_main, "_invoke", invoke)
    asyncio.run(mcp_main.memory_job_cancel(job_id="ing_test", scope=SCOPE))
    invoke.assert_awaited_once_with(
        "job_cancel", {"job_id": "ing_test", "scope": SCOPE}, context=None
    )


@pytest.mark.parametrize("tool_name", list(TOOL_CASES))
def test_tool_signature_matches_api_contract(tool_name: str) -> None:
    verb, _payload = TOOL_CASES[tool_name]
    tool_params = set(inspect.signature(getattr(mcp_main, tool_name)).parameters) - {"ctx"}
    contract = method_contract(verb)
    # MCP 暴露完整契约；operation_id 只对 HTTP/CLI 隐藏。
    api_params = set(contract.contract_parameters)
    # 全量相等锁：as_of 漂移的教训——此前的子集锁会放行可选参数静默缺失，
    # MCP 客户端经工具 schema 感知不到该参数。工具面与契约的任何参数差异
    # 都必须显式决策（改工具或改契约），不允许静默漂移。
    assert tool_params == api_params, (
        f"{tool_name} 参数与契约漂移——缺失: {sorted(api_params - tool_params)},"
        f" 多余: {sorted(tool_params - api_params)}"
    )


@pytest.mark.parametrize("tool_name", list(TOOL_CASES))
def test_tool_representative_payload_parses(tool_name: str) -> None:
    verb, payload = TOOL_CASES[tool_name]
    decoded = parse_request(verb, payload)
    assert isinstance(decoded, dict)  # admin_all/verify_audit 等无参工具合法为空
    for key in payload:
        assert key in decoded


# --- B. 旧协议字段与身份字段在契约边界被拒绝 ------------------------------------ #


@pytest.mark.parametrize(
    "field", ["tenant_id", "item_id", "k", "hard", "identity", "actor", "security"]
)
def test_payload_rejects_legacy_and_identity_fields(field: str) -> None:
    payload = {"content": "x", "scope": SCOPE, field: "spoof"}
    with pytest.raises(ValidationError):
        parse_request("add", payload)


# --- C. 安全：失闭、Surface.MCP 注入、dev 固定身份 ------------------------------- #


def test_invoke_fails_closed_without_authenticator(kernel, monkeypatch) -> None:
    monkeypatch.setattr(kernel, "security_runtime", None)
    with pytest.raises(RuntimeError, match="authentication is not configured"):
        asyncio.run(mcp_main.memory_add(content="x", scope=SCOPE))


def test_authenticated_runs_with_mcp_surface_and_dev_identity(kernel, monkeypatch) -> None:
    captured: dict[str, Any] = {}
    real_authenticated = mcp_main.authenticated

    @contextlib.contextmanager
    def _capturing(authenticator, credentials, **kwargs):
        with real_authenticated(authenticator, credentials, **kwargs) as security:
            captured["kwargs"] = kwargs
            captured["security"] = security
            yield security

    monkeypatch.setattr(mcp_main, "authenticated", _capturing)
    asyncio.run(mcp_main.memory_add(content="hello", scope=SCOPE))

    assert captured["kwargs"]["surface"] == Surface.MCP
    assert captured["kwargs"]["request_id"]
    actor = captured["security"].auth.actor
    assert (actor.org, actor.user) == ("local", "developer")


# --- D. 功能闭环（任务闭环与血缘链是本特性的核心回归）--------------------------- #


def test_mcp_rejects_misplaced_kernel_config_before_assembly(monkeypatch) -> None:
    monkeypatch.setenv(_AUTH_MODE_ENV, "required")
    monkeypatch.setattr(sys, "argv", ["mcp", "config.yml"])
    monkeypatch.setattr(
        mcp_main, "load_layer", lambda _path: {"globals": {"write_document": True}}
    )
    monkeypatch.setattr(mcp_main.Server, "build", lambda *_: pytest.fail("must not assemble"))

    with pytest.raises(
        ValidationError, match=r"unexpected top-level service configuration keys 'globals'"
    ):
        _build_server()


def test_required_mode_assembles_configured_api_key_runtime(monkeypatch) -> None:
    # 白盒回归需验证私有装配真源/故障注入；不为测试扩充公共接口。
    # pylint: disable=protected-access
    key = "mcp-configured-root-test-key"
    config = mcp_main.load_config(
        [
            mcp_main.OFFLINE,
            {
                "memory_api": {
                    "security": {
                        "default": {
                            "target": "standard",
                            "params": {
                                "authenticator": {
                                    "target": "api_key",
                                    "params": {"root_api_key": key},
                                },
                            },
                        }
                    },
                }
            },
        ]
    )
    monkeypatch.setenv(_AUTH_MODE_ENV, "required")
    monkeypatch.setattr(sys, "argv", ["mcp"])
    monkeypatch.setattr(mcp_main, "load_config", lambda _layers: config)
    server = _build_server()
    try:
        assert server.authenticator.mode() == "api_key"
        assert server.authenticator.authenticate(Credentials(api_key=key)).actor.user == "root"
        assert server.rate_limiter is not None
        assert server.workload_guard is not None
        assert server.binding_policy is not None
        assert "permission" not in config.settings["memory_api"]
    finally:
        server.close()


def test_mcp_default_required_has_no_implicit_dev_fallback(monkeypatch) -> None:
    # 白盒回归需验证私有装配真源/故障注入；不为测试扩充公共接口。
    # pylint: disable=protected-access
    monkeypatch.delenv(_AUTH_MODE_ENV, raising=False)
    monkeypatch.setattr(sys, "argv", ["mcp"])
    server = _build_server()
    try:
        assert server.authenticator is None
    finally:
        server.close()


def test_verify_audit_parameters_reach_persistent_chain(tmp_path, monkeypatch) -> None:
    """上游完整工具参数经真实认证、API 与 SQLite provider 完成增量验证。"""
    # 只替换模块持有的 Server，使工具使用本测试的持久链；不替换授权或 provider。
    # pylint: disable=protected-access
    from tests.integration.test_audit_integrity_flow import _sqlite_cfg

    memory_config = _sqlite_cfg(str(tmp_path / "mcp.sqlite3"))._data
    # 完整性验证是 ROOT 管理动作，测试必须显式提权，不能依赖默认 DEV 身份。
    memory_config["security"]["default"]["params"]["authenticator"]["params"] = {"role": "root"}
    config = mcp_main.load_config([mcp_main.OFFLINE, {"memory_api": memory_config}])
    server = mcp_main.Server.build(config)
    monkeypatch.setattr(mcp_main, "_SRV", server)
    try:
        asyncio.run(mcp_main.memory_add(content="first", scope=SCOPE))
        asyncio.run(mcp_main.memory_add(content="second", scope=SCOPE))
        result = asyncio.run(
            mcp_main.memory_verify_audit(
                after_sequence=2, page_size=1, max_samples=0, anchor_policy="skip"
            )
        )
        assert result["status"] == "clean", result
        assert result["checked_count"] == result["high_water_mark"] - 1, result
        assert result["samples"] == [], "零样本预算必须经工具透传"
        assert result["anchor"]["checked"] is False
    finally:
        server.close()


def test_default_dev_cannot_verify_audit(kernel) -> None:
    """默认 USER 即使来自受控 MCP 认证边界，也没有 ROOT 审计验证权限。"""
    with pytest.raises(RuntimeError, match="permission denied"):
        asyncio.run(mcp_main.memory_verify_audit())


@pytest.mark.parametrize("role", [None, "admin", "root"], ids=["default-user", "admin", "root"])
def test_fixed_dev_management_tools_require_explicit_privileges(role, monkeypatch) -> None:
    config = mcp_main.with_local_dev_security(
        mcp_main.load_config([mcp_main.OFFLINE, fixed_dev_management_config(role)])
    )
    server = mcp_main.Server.build(config)
    monkeypatch.setattr(mcp_main, "_SRV", server)
    try:
        seed_dev_management_space(server.api)
        for method, payload, allowed_roles in DEV_MANAGEMENT_CASES:
            tool = getattr(mcp_main, f"memory_{method}")
            if role in allowed_roles:
                result = asyncio.run(tool(**payload))
                if method == "audit":
                    assert isinstance(result, list), result
                elif method == "create_space":
                    assert result["space"] == payload["spec"]["space"], result
                elif method == "verify_audit":
                    assert result["status"] == "unsupported", result
            else:
                with pytest.raises(RuntimeError, match="permission denied"):
                    asyncio.run(tool(**payload))
    finally:
        server.close(wait=True)


def test_default_dev_retains_owned_space_governance(monkeypatch) -> None:
    """USER 不是禁止所有空间治理；真实归属权仍可授权，角色迁移不能取代两轴判定。"""
    config = mcp_main.with_local_dev_security(
        mcp_main.load_config([mcp_main.OFFLINE, fixed_dev_management_config(None)])
    )
    server = mcp_main.Server.build(config)
    monkeypatch.setattr(mcp_main, "_SRV", server)
    try:
        seed_dev_management_space(server.api, owner=Scope(org="local", user="developer"))
        assert server.authenticator.authenticate(Credentials()).role.value == "user"
        result = asyncio.run(
            mcp_main.memory_set_space_policy(org="local", space="managed", policy={})
        )
        assert result["principal_path"] == "user_agent", result
        assert (
            asyncio.run(
                mcp_main.memory_add_space_member(
                    org="local",
                    space="managed",
                    member={"scope": {"org": "local", "user": "guest"}},
                )
            )
            is None
        )
        assert (
            asyncio.run(
                mcp_main.memory_remove_space_member(
                    org="local", space="managed", member={"org": "local", "user": "guest"}
                )
            )
            is None
        )
    finally:
        server.close(wait=True)


@pytest.mark.parametrize("host,expected_status", [("127.0.0.1", 0), ("0.0.0.0", 2)])
def test_mcp_dev_binding_has_no_environment_bypass(
    kernel, monkeypatch, host, expected_status
) -> None:
    # 白盒回归需验证私有装配真源/故障注入；不为测试扩充公共接口。
    # pylint: disable=protected-access
    monkeypatch.setenv("JIUWEN_MEMORY_MCP_ALLOW_DEV_NON_LOOPBACK", "true")
    monkeypatch.setenv("MCP_HOST", host)
    monkeypatch.setattr(mcp_main, "_TRANSPORT", "http")
    run_calls = []
    restore_calls = []
    monkeypatch.setattr(kernel, "restore_dreaming", lambda: restore_calls.append(True))
    monkeypatch.setattr(mcp_main.mcp, "run", lambda **kwargs: run_calls.append(kwargs))

    assert mcp_main.main() == expected_status
    assert run_calls == ([{"transport": "streamable-http"}] if expected_status == 0 else [])
    assert restore_calls == ([True] if expected_status == 0 else [])


@pytest.mark.parametrize(
    ("dreaming", "job_id"),
    [(None, "job-now"), (True, "job-periodic"), (False, None)],
)
def test_evolve_dreaming_preserves_authenticated_context(
    kernel, monkeypatch, dreaming, job_id
) -> None:
    captured = {}

    def evolve(scope, mode, **kwargs):
        captured.update(scope=scope, mode=mode, **kwargs)
        return job_id

    monkeypatch.setattr(kernel.api, "evolve", evolve)
    candidate = {"type": "predicate", "limit": 10}
    interval = 60 if dreaming is True else 0
    result = asyncio.run(
        mcp_main.memory_evolve(
            scope=SCOPE,
            mode="extract",
            dreaming=dreaming,
            interval=interval,
            candidate=candidate,
        )
    )

    assert result == job_id
    assert captured["dreaming"] is dreaming
    assert captured["interval"] == interval
    assert captured["candidate"] == candidate
    assert captured["scope"].org == SCOPE["org"]
    assert captured["security"].surface is Surface.MCP
    assert captured["security"].actor.user == "developer"


def test_add_returns_original_unit_without_envelope(kernel) -> None:
    units = asyncio.run(mcp_main.memory_add(content="hello coffee", scope=SCOPE))
    assert isinstance(units, list) and units
    unit = units[0]
    assert unit["segments"][0]["content"] == "hello coffee"
    assert "content" not in unit and "item_id" not in unit


def test_update_supersedes_keeps_lineage(kernel) -> None:
    units = asyncio.run(mcp_main.memory_add(content="v1", scope=SCOPE))
    old_id = units[0]["id"]
    updated = asyncio.run(
        mcp_main.memory_update(unit_id=old_id, scope=SCOPE, patch={"content": "v2"})
    )
    assert updated["id"] != old_id
    assert updated["supersedes"] == old_id


def test_batch_add_outcomes_align_with_input(kernel) -> None:
    result = asyncio.run(
        mcp_main.memory_batch_add(
            items=[{"content": "a"}, {"content": "b"}, {"content": "c"}], scope=SCOPE
        )
    )
    outcomes = result["outcomes"]
    assert [outcome["index"] for outcome in outcomes] == [0, 1, 2]
    assert all(outcome["units"] for outcome in outcomes)


def test_evolve_job_status_and_cancel_loop(kernel) -> None:
    asyncio.run(mcp_main.memory_add(content="hello", scope=SCOPE))
    job_id = asyncio.run(mcp_main.memory_evolve(scope=SCOPE, mode="extract"))
    assert isinstance(job_id, str) and job_id
    info = _wait_job_terminal(job_id, SCOPE)
    assert info["status"] == "succeeded", info
    asyncio.run(mcp_main.memory_job_cancel(job_id=job_id))  # 幂等：已完成任务不报错


def test_inspect_includes_superseded_history(kernel) -> None:
    old_id = asyncio.run(mcp_main.memory_add(content="v1", scope=SCOPE))[0]["id"]
    new_id = asyncio.run(
        mcp_main.memory_update(unit_id=old_id, scope=SCOPE, patch={"content": "v2"})
    )["id"]
    inspected = asyncio.run(mcp_main.memory_inspect(unit_ids=[old_id, new_id], scope=SCOPE))
    assert {u["id"] for u in inspected} == {old_id, new_id}


def test_consolidate_produces_derived_unit_with_provenance_chain(kernel) -> None:
    source_ids = [
        asyncio.run(mcp_main.memory_add(content=f"fact {i}", scope=SCOPE))[0]["id"]
        for i in range(2)
    ]
    job_id = asyncio.run(mcp_main.memory_evolve(scope=SCOPE, mode="consolidate"))
    assert _wait_job_terminal(job_id, SCOPE)["status"] == "succeeded"
    listed = asyncio.run(mcp_main.memory_list(scope=SCOPE))
    derived = [u for u in listed["items"] if u.get("provenance")]
    assert derived, "consolidate 未产出带 provenance 的派生单元"
    chain = asyncio.run(mcp_main.memory_trace(unit_id=derived[0]["id"], scope=SCOPE))
    chain_ids = {u["id"] for u in chain}
    assert chain_ids >= {derived[0]["id"], *source_ids}


def test_search_returns_original_result_shape(kernel) -> None:
    asyncio.run(mcp_main.memory_add(content="hello coffee", scope=SCOPE))
    result = asyncio.run(mcp_main.memory_search(query="coffee", context={"scope": SCOPE}, top_k=5))
    assert isinstance(result, dict)
    # 契约：RetrievalResult 的字段机械展开（角色记忆 F11 6.2.6 给 search 增加了职责视图可选字段）。
    assert set(result) == {
        "items", "errors", "trajectory", "paths", "gaps", "view_meta"
    }
    assert result["paths"] == [] and result["view_meta"] is None
    assert "hits" not in result


def test_get_as_of_returns_version_valid_at_that_time(kernel) -> None:
    # 镜像 tests/unit/control/test_engine_get_as_of.py 的版本链回溯语义；
    # as_of 取返回单元自身的 temporal.t_valid——与内核时间戳同时钟域，免时区换算。
    old = asyncio.run(mcp_main.memory_add(content="v1", scope=SCOPE))[0]
    time.sleep(0.05)
    new_id = asyncio.run(
        mcp_main.memory_update(unit_id=old["id"], scope=SCOPE, patch={"content": "v2"})
    )["id"]
    as_of = old["temporal"]["t_valid"]

    current = asyncio.run(mcp_main.memory_get(unit_id=new_id, scope=SCOPE))
    assert current["segments"][0]["content"] == "v2"
    historical = asyncio.run(mcp_main.memory_get(unit_id=old["id"], scope=SCOPE, as_of=as_of))
    assert historical["id"] == old["id"], "as_of 回溯应命中当时有效的旧版本"
    assert historical["segments"][0]["content"] == "v1"
    # get 沿 supersedes 链双向回溯——新 id 配旧时刻同样命中旧版本
    via_new_id = asyncio.run(mcp_main.memory_get(unit_id=new_id, scope=SCOPE, as_of=as_of))
    assert via_new_id["id"] == old["id"]
    # 早于链起点：整条链无有效版本 → NotFound
    before_chain = (datetime.fromisoformat(as_of) - timedelta(seconds=1)).isoformat()
    with pytest.raises(RuntimeError, match="NotFoundError"):
        asyncio.run(mcp_main.memory_get(unit_id=new_id, scope=SCOPE, as_of=before_chain))


def test_search_as_of_excludes_units_not_yet_valid(kernel) -> None:
    added = asyncio.run(mcp_main.memory_add(content="hello coffee", scope=SCOPE))[0]
    before_write = (
        datetime.fromisoformat(added["temporal"]["t_valid"]) - timedelta(seconds=1)
    ).isoformat()

    past = asyncio.run(
        mcp_main.memory_search(query="coffee", context={"scope": SCOPE}, as_of=before_write)
    )
    assert past["items"] == [], "as_of 早于写入时间（t_valid）不应召回"
    present = asyncio.run(mcp_main.memory_search(query="coffee", context={"scope": SCOPE}))
    assert present["items"], "缺省 as_of 应召回当前有效记忆"


def test_list_memory_types_filters_results(kernel) -> None:
    asyncio.run(mcp_main.memory_add(content="hello coffee", scope=SCOPE))
    matched = asyncio.run(mcp_main.memory_list(scope=SCOPE, memory_types=["episodic"]))
    assert matched["items"], "episodic 类型应命中（OFFLINE 缺省 tier）"
    other = asyncio.run(mcp_main.memory_list(scope=SCOPE, memory_types=["core"]))
    assert other["items"] == [] and other["count"] == 0, "core 类型不应命中"


def test_list_tool_allows_omitted_scope_for_personal_mode(kernel) -> None:
    added = asyncio.run(mcp_main.memory_add(content="hello coffee", scope=SCOPE))[0]
    blocks = asyncio.run(mcp_main.mcp.call_tool("memory_list", {"extensions": {"personal": {}}}))
    result = json.loads(blocks[0].text)
    assert [item["id"] for item in result["items"]] == [added["id"]]
    with pytest.raises(ToolError, match="missing required field.*scope"):
        asyncio.run(mcp_main.mcp.call_tool("memory_list", {}))


def test_search_filters_narrow_results(kernel) -> None:
    asyncio.run(mcp_main.memory_add(content="hello coffee", scope=SCOPE, tags=["brew"]))
    asyncio.run(mcp_main.memory_add(content="hello tea", scope=SCOPE, tags=["leaf"]))
    filtered = asyncio.run(
        mcp_main.memory_search(
            query="hello",
            context={"scope": SCOPE},
            filters={"field": "tags", "op": "contains", "value": "leaf"},
        )
    )
    contents = {item.get("content", "") for item in filtered["items"]}
    assert contents == {"hello tea"}, f"filters 应收敛到带 leaf 标签的记忆: {contents}"


def test_delete_requires_real_criterion_besides_scope(kernel) -> None:
    # scope 只是范围限定符、不是选择条件——单独给它必须被拒绝
    with pytest.raises(RuntimeError, match="unit_ids, tags, before, or filters"):
        asyncio.run(mcp_main.memory_delete(selector={"scope": SCOPE, "mode": "forget"}))


def test_delete_space_rejects_archive_mode(kernel) -> None:
    # 检视回归：delete_space 当前仅支持 purge，mode=archive 在 API 边界被拒
    # （space_ops 在鉴权前校验）；归档的正确入口是 memory_archive_space
    with pytest.raises(RuntimeError, match="DeleteMode.PURGE only"):
        asyncio.run(mcp_main.memory_delete_space(org="local", space="no-such", mode="archive"))


# --- E. 模型可见 Schema：全量工具、ctx 不进 schema -------------------------------- #


def test_list_tools_schema_excludes_ctx() -> None:
    tools = asyncio.run(mcp_main.mcp.list_tools())
    assert {t.name for t in tools} == set(TOOL_CASES)
    missing = object()
    for tool in tools:
        props = (tool.inputSchema or {}).get("properties", {})
        assert "ctx" not in props, f"ctx leaked into {tool.name}: {list(props)}"
        case = TOOL_CASES.get(tool.name, missing)
        assert case is not missing, f"{tool.name} has no contract case"
        verb, _payload = case
        parameters = method_contract(verb).contract_parameters
        assert set(props) == set(parameters), f"{tool.name} schema fields drifted"
        required = set()
        for name, parameter in parameters.items():
            if parameter.default is inspect.Parameter.empty:
                required.add(name)
        assert set(tool.inputSchema.get("required", [])) == required, (
            f"{tool.name} required schema fields drifted"
        )
        for name, parameter in parameters.items():
            if parameter.default is inspect.Parameter.empty:
                continue
            prop = props.get(name, missing)
            assert prop is not missing, f"{tool.name}.{name} schema property missing"
            default = prop.get("default", missing)
            assert default is not missing, f"{tool.name}.{name} schema default missing"
            assert default == parameter.default, f"{tool.name}.{name} schema default drifted"


def test_submit_ingest_schema_preserves_flat_required_and_optional_arguments() -> None:
    tools = asyncio.run(mcp_main.mcp.list_tools())
    tool = next(tool for tool in tools if tool.name == "memory_submit_ingest")
    schema = tool.inputSchema or {}
    expected = {"content", "scope", "source", "payload_id", "source_ref"}
    optional = {"assets", "tags", "system_metadata", "user_metadata", "occurred_at", "event_time"}
    assert set(schema.get("properties", {})) == expected | optional
    assert set(schema.get("required", [])) == expected


# --- F. 协议编组层：FastMCP.call_tool 真实调用路径 ------------------------------- #


@pytest.mark.parametrize(
    "tool_name,payload",
    [
        ("memory_get", {"unit_id": "plaintext-id", "scope": SCOPE}),
        ("memory_list", {"scope": SCOPE}),
    ],
)
def test_plaintext_read_is_mcp_protocol_error(tmp_path, monkeypatch, tool_name, payload) -> None:
    """SDK client/server dispatch must report a tool error before output-schema validation."""
    from mcp.shared.memory import create_connected_server_and_client_session

    from jiuwen_memory.api import MemoryUnit, Segment
    from jiuwen_memory.common.type_def import memory_key
    from jiuwen_memory.common.type_def.memory_codec import dumps
    from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore

    scope = Scope(**SCOPE)
    unit = MemoryUnit(id="plaintext-id", scope=scope, segments=[Segment(content="old plaintext")])
    raw = dumps(unit)
    path = str(tmp_path / "memory.db")
    store = SQLiteKVStore(path)
    try:
        store.insert(scope, memory_key(unit.id), raw)
        config = mcp_main.with_local_dev_security(
            mcp_main.load_config(
                [
                    mcp_main.OFFLINE,
                    {
                        "memory_api": {
                            "globals": {"storage_encryption_enabled": True},
                            "kv_store": {
                                "default": {"target": "sqlite", "params": {"db_path": path}}
                            },
                            "key_provider": {
                                "default": {"target": "local", "params": {"key_hex": "11" * 32}}
                            },
                            "cryptography": {
                                "default": {
                                    "target": "local", "params": {"key_provider": "default"}
                                }
                            },
                        }
                    },
                ]
            )
        )
        server = mcp_main.Server.build(config)
        monkeypatch.setattr(mcp_main, "_SRV", server)
        try:
            async def call():
                async with create_connected_server_and_client_session(
                    mcp_main.mcp, read_timeout_seconds=timedelta(seconds=10)
                ) as client:
                    return await client.call_tool(tool_name, payload)

            result = asyncio.run(call())
            assert result.isError is True
            assert result.structuredContent is None
            message = " ".join(block.text for block in result.content if block.type == "text")
            assert "explicit migration or clearing" in message
            assert "output validation" not in message.lower()
            assert "old plaintext" not in message
            assert store.get(scope, memory_key(unit.id)) == raw
        finally:
            server.close(wait=True)
    finally:
        store.close()


@pytest.mark.parametrize(
    ("line_range", "whole_document"), [(None, False), ([1, 2], False), (None, True)],
)
def test_read_md_file_call_tool_decodes_json_range(
    kernel, monkeypatch, line_range, whole_document,
) -> None:
    captured = {}
    snapshot = {"body": "summary", "revision": "rev-1"}

    def read_md_file(context, md_filename, *, security, line_range=None, whole_document=False):
        captured.update(
            context=context, md_filename=md_filename, security=security,
            line_range=line_range, whole_document=whole_document,
        )
        return snapshot if whole_document else []

    monkeypatch.setattr(kernel.api, "read_md_file", read_md_file)
    filename = "user_profile.md" if whole_document else "USER.md"
    payload = {"context": {"scope": SCOPE}, "md_filename": filename}
    if line_range is not None:
        payload["line_range"] = line_range
    if whole_document:
        payload["whole_document"] = True
    _, structured = asyncio.run(mcp_main.mcp.call_tool("memory_read_md_file", payload))
    assert structured == {"result": snapshot if whole_document else []}
    assert captured["context"].scope == Scope(**SCOPE)
    assert captured["md_filename"] == filename
    assert captured["line_range"] == (tuple(line_range) if line_range else None)
    assert captured["whole_document"] is whole_document
    assert captured["security"].surface is Surface.MCP


@pytest.mark.parametrize("line_range", [[1, 2, 3], [1, "invalid"]])
def test_read_md_file_call_tool_rejects_invalid_range(kernel, monkeypatch, line_range) -> None:
    def unexpected_read(*args, **kwargs):
        pytest.fail("invalid range must be rejected before API dispatch")

    monkeypatch.setattr(kernel.api, "read_md_file", unexpected_read)
    with pytest.raises(ToolError, match="line_range"):
        asyncio.run(
            mcp_main.mcp.call_tool(
                "memory_read_md_file",
                {"context": {"scope": SCOPE}, "md_filename": "USER.md", "line_range": line_range},
            )
        )


@pytest.mark.parametrize("revision", [None, "rev-1"])
def test_edit_md_file_call_tool_forwards_text_and_errors(kernel, monkeypatch, revision) -> None:
    captured = {}
    snapshot = {"body": "new", "revision": "rev-2"}

    def edit_md_file(context, md_filename, old_text, new_text, *, security, revision=None):
        captured.update(
            context=context,
            md_filename=md_filename,
            old_text=old_text,
            new_text=new_text,
            security=security,
            revision=revision,
        )
        return snapshot if revision is not None else []

    monkeypatch.setattr(kernel.api, "edit_md_file", edit_md_file)
    payload = dict(TOOL_CASES["memory_edit_md_file"][1])
    if revision is not None:
        payload.update(md_filename="user_profile.md", old_text="", revision=revision)
    _, structured = asyncio.run(mcp_main.mcp.call_tool("memory_edit_md_file", payload))
    assert structured == {"result": snapshot if revision is not None else []}
    assert captured["context"].scope == Scope(**SCOPE)
    assert captured["md_filename"] == payload["md_filename"]
    assert (captured["old_text"], captured["new_text"]) == (payload["old_text"], "new")
    assert captured["revision"] == revision
    assert captured["security"].surface is Surface.MCP

    def reject(*args, **kwargs):
        raise ValidationError("old_text must be unique")

    monkeypatch.setattr(kernel.api, "edit_md_file", reject)
    with pytest.raises(ToolError, match="old_text must be unique"):
        asyncio.run(mcp_main.mcp.call_tool("memory_edit_md_file", payload))


def test_fastmcp_call_tool_marshals_arguments(kernel) -> None:
    # call_tool(convert_result=True) 的返回形态随工具返回注解分两路：
    # -> list[dict]（如 memory_add）带 structured 输出，返回 (blocks, {"result": ...})；
    # -> dict（如 memory_get）无 structured 输出，直接返回 [TextContent(结果 JSON)]。
    # occurred_at 走 call_tool 锁两件事：pydantic 编组层按 str 放行 ISO 字符串；
    # 且按 t_message F07 语义落 temporal.t_message——t_event 由 Extractor 从内容提取，恒 None。
    occurred_at = "2026-06-17T10:00:00+00:00"
    blocks, structured = asyncio.run(
        mcp_main.mcp.call_tool(
            "memory_add",
            {"content": "marshalled", "scope": SCOPE, "occurred_at": occurred_at},
        )
    )
    units = structured["result"]
    assert units[0]["segments"][0]["content"] == "marshalled"
    assert json.loads(blocks[0].text)["id"] == units[0]["id"]
    assert units[0]["temporal"]["t_message"] == occurred_at, (
        "occurred_at 应落 temporal.t_message（t_message F07 消息时间语义）"
    )
    assert units[0]["temporal"]["t_event"] is None, "t_event 由内容提取，不经 occurred_at 下传"
    got = asyncio.run(
        mcp_main.mcp.call_tool(
            "memory_get",
            {"unit_id": units[0]["id"], "scope": SCOPE, "as_of": units[0]["temporal"]["t_valid"]},
        )
    )
    assert json.loads(got[0].text)["id"] == units[0]["id"]
    # search 的 as_of 也走 call_tool：锁 str 注解——若改回 datetime | None，
    # pydantic 会把 ISO 字符串收成 datetime 对象、在共享契约边界被拒，此调用即红
    found = asyncio.run(
        mcp_main.mcp.call_tool(
            "memory_search",
            {
                "query": "marshalled",
                "context": {"scope": SCOPE},
                "as_of": units[0]["temporal"]["t_valid"],
            },
        )
    )
    search_result = json.loads(found[0].text)
    assert any(item["unit_id"] == units[0]["id"] for item in search_result["items"]), (
        "call_tool 路径的 as_of 字符串应正常过编组层并召回"
    )


# --- F. 严格参数边界：契约外字段在工具边界被拒绝 --------------------------------- #


@pytest.mark.parametrize("tool_name", list(TOOL_CASES))
def test_tool_arg_model_rejects_extra_fields(tool_name: str) -> None:
    """收紧后的 arg_model 拒绝契约外字段（extra=forbid），与 parse_request 同口径。

    回归：FastMCP 的 ``ArgModelBase`` 未配置 ``extra``，pydantic 默认 ignore——
    客户端传入 ``security`` 等契约外字段会在进入工具函数前被静默丢弃，与
    HTTP/CLI 路径 ``parse_request``（未知字段 400）的严格性不一致。
    """
    verb, payload = TOOL_CASES[tool_name]
    tool = mcp_main.mcp._tool_manager.get_tool(  # pylint: disable=protected-access,huawei-protected-access
        tool_name
    )
    assert tool is not None, tool_name
    with pytest.raises(PydanticValidationError, match="security"):
        tool.fn_metadata.arg_model.model_validate({**payload, "security": {"actor": "spoof"}})


def test_tool_run_rejects_extra_fields_before_dispatch(monkeypatch) -> None:
    """完整 tool.run 路径：额外字段在校验层被拒，不触达业务派发。

    FastMCP 的 ``Tool.run`` 会把底层异常包成 :class:`ToolError`，此处断言
    异常链根因是 pydantic 的 extra 字段拒绝，且 ``_invoke`` 从未被调用。
    """
    tool = mcp_main.mcp._tool_manager.get_tool(  # pylint: disable=protected-access,huawei-protected-access
        "memory_add"
    )
    assert tool is not None
    monkeypatch.setattr(
        mcp_main, "_invoke", lambda *args, **kwargs: pytest.fail("不应触达 _invoke")
    )
    with pytest.raises(ToolError, match="Extra inputs are not permitted"):
        asyncio.run(
            tool.run(
                {"content": "x", "scope": SCOPE, "security": {"actor": "spoof"}},
                context=None,
            )
        )


@pytest.mark.parametrize(
    "overrides,depth,rollup",
    [
        ({}, 1, True),
        ({"expand_depth": 0}, 0, True),
        ({"rollup": False}, 1, False),
    ],
)
def test_search_forwards_tree_defaults_and_explicit_zero_false(
    kernel,
    monkeypatch,
    overrides,
    depth,
    rollup,
):
    from jiuwen_memory.api import HierarchyKind, HierarchyRole, RetrievalResult

    captured = {}

    def search(query, context, **kwargs):
        captured.update(kwargs)
        return RetrievalResult()

    monkeypatch.setattr(kernel.api, "search", search)
    asyncio.run(mcp_main.memory_search(query="evidence", context={"scope": SCOPE}, **overrides))
    assert captured["hierarchy_kind"] is HierarchyKind.TIME
    assert captured["hierarchy_role"] is HierarchyRole.TIME_SPAN
    assert captured["expand_depth"] == depth and captured["rollup"] is rollup


def test_lifespan_is_an_async_context_manager() -> None:
    """FastMCP 用 ``async with lifespan(app)`` 包裹会话；裸 async generator 会 TypeError。

    SDK 的 ``FastMCP.run()` 在启动时执行 ``async with lifespan(app)``，
    ``@asynccontextmanager`` 装饰后返回的对象才实现 ``__aenter__/__aexit__``。
    """
    lifespan = mcp_main.lifespan(None)
    assert isinstance(lifespan, contextlib.AbstractAsyncContextManager)
