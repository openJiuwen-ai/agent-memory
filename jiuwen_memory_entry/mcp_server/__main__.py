# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MCP surface 入口——基于 FastMCP，把记忆动词暴露为 MCP 工具。

每个工具都是对 ``MemoryAPI`` 同名方法的薄封装（经 ``jiuwen_memory_entry/core/api_contract``
共享契约校验与调用，与 HTTP/CLI 同源），本适配器只做协议翻译、零业务逻辑。内核进程内
装配一次、跨工具调用持有状态。

认证：``JIUWEN_MEMORY_MCP_AUTH_MODE``（required | dev，默认 required，失闭）。dev 模式使用
固定 local/developer USER 测试身份，ROOT 须显式配置；仅供本地测试且只允许回环绑定。凭据经
``transport_security`` 按传输归一：stdio 读 ``AGENT_MEMORY_API_KEY``；Streamable HTTP
逐请求读 ``Authorization`` header 与 socket peer（工具的 ``ctx: Context`` 参数由 FastMCP
注入，不进模型可见 Schema）。

启动::

    pip install -e .
    scripts/run-mcp.sh [config.yml ...]                       # stdio（默认）
    MCP_TRANSPORT=http MCP_PORT=8138 scripts/run-mcp.sh       # Streamable HTTP
"""

import asyncio
import logging
import os
import sys
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from importlib import import_module
from typing import Any

from jiuwen_memory_entry.core.dev_security import with_local_dev_security
from jiuwen_memory_entry.core.import_support import import_required, import_required_attr

# 本文件不用 ``from __future__ import annotations``：FastMCP 依赖运行时注解对象识别
# Context 参数并把它从工具 Schema 中排除，字符串化注解会破坏该机制。

# 复用 jiuwen_memory_entry/core 共享件（契约 invoke_api / 认证中间件 / 内核装配），
# 与 CLI 相同的 flat-import；启动脚本通过 PYTHONPATH 保证优先级，这里 append 仅兜底。
_BOOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO = os.path.dirname(_BOOT)
for _p in (os.path.join(_BOOT, "core"), _REPO):
    if _p not in sys.path:
        sys.path.append(_p)

logger = logging.getLogger("agent-memory.mcp")


load_layer = import_required_attr("config_loader", "load_layer")
_profiles_module = import_required("profiles")
OFFLINE = _profiles_module.OFFLINE
load_config = _profiles_module.load_config
Server = import_required_attr("server", "Server")

_api = import_required("jiuwen_memory.api")
Surface = _api.Surface
AgentMemoryError = _api.AgentMemoryError
ValidationError = _api.ValidationError
invoke_api = import_required_attr("jiuwen_memory_entry.core.api_contract", "invoke_api")
authenticated = import_required_attr("jiuwen_memory_entry.core.auth_middleware", "authenticated")
credentials_for_transport = import_required_attr(
    "jiuwen_memory_entry.mcp_server.transport_security", "credentials_for_transport"
)

try:
    _fastmcp = import_module("mcp.server.fastmcp")
    FastMCP = _fastmcp.FastMCP
    Context = _fastmcp.Context
except ImportError as exc:  # pragma: no cover
    logger.warning("required import failed: %s: %s", "mcp.server.fastmcp", exc)
    raise RuntimeError(
        "当前 Python 环境缺少 MCP SDK，请在该环境中重新安装 JiuwenMemory"
    ) from exc

_AUTH_MODE_ENV = "JIUWEN_MEMORY_MCP_AUTH_MODE"
_AUTH_MODES = frozenset({"required", "dev"})
_TRANSPORT = os.environ.get("MCP_TRANSPORT", "stdio").strip().lower()


def _build_server():
    """按显式模式装配完整 Runtime；未配置认证能力时保持失闭。"""
    mode = os.environ.get(_AUTH_MODE_ENV, "required").strip().lower()
    if mode not in _AUTH_MODES:
        raise ValidationError(f"invalid {_AUTH_MODE_ENV}: {mode!r}")
    config = load_config([OFFLINE] + [load_layer(p) for p in sys.argv[1:]])
    if mode == "dev":
        config = with_local_dev_security(config)
        logger.warning("development authentication is enabled; do not use in production")
    return Server.build(Server.resident_config(config))


# 认证、绑定策略、资源保护始终从同一个 Runtime 取得。
_SRV = _build_server()


@asynccontextmanager
async def _lifespan(_app: Any) -> AsyncIterator[None]:
    """传输宿主生命周期：在宿主 loop 启动后台组件，停止接收会话后关闭内核。"""
    server = _SRV
    try:
        await server.start_background()
        yield
    finally:
        server.close()


class _RuntimeFastMCP(FastMCP):
    """共享内核随传输宿主启停，不能随 HTTP 客户端会话关闭。"""

    async def run_stdio_async(self) -> None:
        async with _lifespan(self):
            await super().run_stdio_async()

    def streamable_http_app(self) -> Any:
        app = super().streamable_http_app()
        transport_lifespan = app.router.lifespan_context

        @asynccontextmanager
        async def application_lifespan(application: Any) -> AsyncIterator[Any]:
            # 先启动内核；退出时先让 SDK 停止全部会话，再关闭共享内核。
            async with _lifespan(self), transport_lifespan(application) as state:
                yield state

        app.router.lifespan_context = application_lifespan
        return app


mcp = _RuntimeFastMCP(
    "agent-memory",
    host=os.environ.get("MCP_HOST", "127.0.0.1"),
    port=int(os.environ.get("MCP_PORT", "8138")),
)


def _invoke_blocking(verb: str, payload: dict, *, context: Any = None):
    """同步执行体：认证 → 共享契约调用；失败抛错，让 MCP 客户端看到原因。

    必须在**无事件循环的线程**里跑——同步 ``MemoryAPI`` 方法在 api 层内部用
    ``asyncio.run`` 桥接协程（S02「同步/异步桥接」），遇运行中的 loop 即抛
    "cannot be called from a running event loop"。
    """
    request_id = uuid.uuid4().hex
    if _SRV.authenticator is None:
        raise RuntimeError(
            f"MCP authentication is not configured; set {_AUTH_MODE_ENV}=dev for local testing"
        )
    try:
        credentials = credentials_for_transport(_TRANSPORT, context=context)
    except ValidationError as validation_error:
        raise RuntimeError(str(validation_error)) from validation_error
    try:
        with authenticated(
            _SRV.authenticator,
            credentials,
            audit=_SRV.audit,
            limiter=_SRV.rate_limiter if _TRANSPORT != "stdio" else None,
            workload_guard=_SRV.workload_guard,
            surface=Surface.MCP,
            request_id=request_id,
        ) as security:
            # Agent tool surface: 暴露完整契约，含 HTTP/CLI 隐藏的 operation_id。
            result = invoke_api(_SRV.api, verb, payload, security, allow_internal=True)
            _SRV.register_profile_owner(security)
            return result
    except AgentMemoryError as api_error:
        raise RuntimeError(f"{type(api_error).__name__}: {api_error}") from api_error


async def _invoke(verb: str, payload: dict, *, context: Any = None):
    """工具统一入口：执行体放工作线程，结果经 await 回到事件循环。

    FastMCP 在事件循环线程**裸调**工具函数（func_metadata 对同步 fn 不做
    to_thread），而同步 MemoryAPI 方法内部自带 ``asyncio.run`` 桥——两者相遇
    必炸。``asyncio.to_thread`` 把两套 loop 隔离开：工作线程无运行中循环，
    内部桥接照常工作。认证上下文的工作线程内 set/reset 同线程配对。
    """
    return await asyncio.to_thread(_invoke_blocking, verb, payload, context=context)


def _check_binding(host: str) -> None:
    """网络入口统一采用 Runtime 绑定策略，DEV 不提供非回环旁路。"""
    if _SRV.authenticator is None:
        return
    policy = _SRV.binding_policy
    if policy is None:
        raise ValidationError("security runtime is missing a binding policy")
    policy.check(host, requires_loopback=_SRV.authenticator.requires_loopback_binding())


# --- 工具：记忆生命周期（与 MemoryAPI 同名方法对应；参数名与签名零漂移，经
#     api_contract.parse_request 严格校验。docstring 面向模型撰写——模型凭它
#     决定何时调用、如何填参。）--- #
# G.FNM.03：公开工具参数必须与 MemoryAPI 扁平契约一致，不能用参数袋压缩签名。
# 超过阈值的工具仅在各自定义处豁免参数数量规则；ctx 是框架注入，不进公开 Schema。


@mcp.tool()
async def memory_continuity_task(
    scope: dict, request: _api.TaskRequest, ctx: Context = None
) -> dict:
    """登记跨产品任务。operation: create/get/find/bind/unbind/attach/close。
    变更须带稳定 request_id、expected_revision。非创建者只能自绑定自己的 connector；
    非创建者 bind/unbind/close 不能夹带 background 或标题修改；close 还须携带本人有效 binding_id。
    绑定归属、回执与绑定状态在提交时按同一任务记录判定；新 close 要求 connector
    当前启用且覆盖项目。同 request_id 相同内容可重放，不同内容返回冲突。
    绑定不授予源记忆权限，不需要交接确认。
    """
    return await _invoke(
        "continuity_task", {"scope": scope, "request": asdict(request)}, context=ctx
    )


@mcp.tool()
async def memory_continuity_relation(
    scope: dict,
    relation: _api.RelationRecord,
    expected_revision: int,
    ctx: Context = None,
) -> dict:
    """登记或复核关系。先保存两端记忆取得引用，再提交 source/target、relation_type、
    relation_id/revision、evidence_refs、conditions、status。supports/contradicts/
    possible_cause_of/verification_method_for/verifies/requires；抽取结果默认 candidate。
    复核用新 revision，撤回用 revoked；不得把 confirmed 理解成外部事实已经成立。
    """
    return await _invoke(
        "continuity_relation",
        {"scope": scope, "relation": asdict(relation), "expected_revision": expected_revision},
        context=ctx,
    )


@mcp.tool()
async def memory_continuity_recover(
    scope: dict, recovery: _api.ContinuityRecovery | None = None, ctx: Context = None
) -> dict:
    """从关系真源重建图投影；不重新抽取旧正文，不宣称关系覆盖完整。"""
    return await _invoke(
        "continuity_recover",
        {"scope": scope, "recovery": asdict(recovery) if recovery else None},
        context=ctx,
    )


@mcp.tool()
async def memory_add(  # pylint: disable=too-many-arguments,huawei-too-many-arguments
    content: str,
    scope: dict,
    tags: list[str] | None = None,
    source: str = "text",
    assets: list[str] | None = None,
    occurred_at: str | None = None,
    event_time: str | None = None,
    system_metadata: dict | None = None,
    user_metadata: dict | None = None,
    continuity: dict | None = None,
    operation_id: str | None = None,
    ctx: Context = None,
) -> list[dict]:
    """
    写入一条记忆。

    content: 记忆内容（自然语言文本）。
    scope: 归属坐标 {"org","user","agent","session","space"}，五维均可给空字符串；
        记忆写入该坐标名下，检索时同坐标可见，如 {"org":"acme","user":"alice"}。
    tags: 可选标签列表。
    source: 来源模态 text/image/audio/video/code/document（默认 text）。
    assets: 可选原模态资产引用列表（如 ["file:///pic.png"]）。
    occurred_at: 可选 ISO 8601 时间点——消息/对话发生时间（写入 temporal.t_message），
        缺省不填（null）。
    event_time: 可选含时区 ISO 8601 事件时间（写入 t_event），优先于正文日期抽取。
    system_metadata: 可选系统元数据对象（值限标量）；infer/procedural 等调用级
        开关经它下推。
    user_metadata: 可选用户元数据对象（值限标量）；供过滤，检索时用
        user_metadata.<key> 字段名。
    operation_id: 可选幂等键；相同键重放返回同一批写入结果。
    返回写入的记忆单元列表（含 id，供后续 get/update/delete 引用）。
    """
    return await _invoke(
        "add",
        {
            "content": content,
            "scope": scope,
            "tags": tags,
            "source": source,
            "assets": assets,
            "occurred_at": occurred_at,
            "event_time": event_time,
            "system_metadata": system_metadata,
            "user_metadata": user_metadata,
            "continuity": continuity,
            "operation_id": operation_id,
        },
        context=ctx,
    )


@mcp.tool()
async def memory_search(  # pylint: disable=too-many-arguments,huawei-too-many-arguments
    query: str,
    context: dict,
    top_k: int = 10,
    as_of: str | None = None,
    filters: dict | None = None,
    disclosure: str = "l0",
    with_trajectory: bool = False,
    ctx: Context = None,
    *,
    hierarchy_kind: str | None = "time",
    hierarchy_role: str | None = "time_span",
    span_start: str | None = None,
    span_end: str | None = None,
    expand_depth: int = 1,
    rollup: bool = True,
    task_id: str = "",
    anchor: dict | None = None,
    duty: str | list[str] | None = None,
    view_budget: dict | None = None,
) -> dict:
    """
    按「语义 + 关键词」双路混合检索记忆。

    query: 查询文本。
    context: 检索上下文 {"scope": {...同 memory_add 的归属坐标...}, "extensions": {}}；
        其中 scope 决定在哪个范围内召回；context.extensions.query_context 可传入
        字符串数组，作为上下文感知改写的最近对话片段。部署启用逻辑分片时，
        context.extensions.shards 可传分片名数组，只检索这些分片；未配置的分片名报错。
    top_k: 返回条数上限。
    as_of: 可选 ISO 8601 时间点（如 "2026-06-17T10:30:00+00:00"）——valid-time
        回溯，只召回该时刻有效的记忆版本；缺省检索当前状态。
    filters: 可选结构化过滤（JSON 对象 DSL）。单条谓词形如
        {"field":"user_metadata.project","op":"eq","value":"x"}；组逻辑形如
        {"logic":"and","children":[{...},{...}]}。字段可用 tags/tier/source/
        lifecycle/t_event/t_valid/t_invalid 及 user_metadata.<key>/
        system_metadata.<key>；算子 eq/ne/in/not_in/gt/gte/lt/lte/contains。
    disclosure: 披露主层级——l0 摘要 / l1 片段 / l2 全文 / adaptive 按预算自动。
        注意三层字段（abstract/overview/content）恒同时返回，本参数只决定 level
        标记的主层级，不会从返回里去掉全文。
    with_trajectory: true 时附带检索轨迹（各通道召回与融合得分）。
    hierarchy_kind/hierarchy_role: 树类型与目标层级，默认 time/time_span。
    span_start/span_end: 可选成对 ISO 8601 结构时间区间。
    expand_depth: 子树展开深度，默认 1，0 不展开。
    rollup: 是否将子节点分数上卷，默认 true。关闭 hierarchy.enabled 时忽略所有树参数。
    """
    return await _invoke(
        "search",
        {
            "query": query,
            "context": context,
            "top_k": top_k,
            "as_of": as_of,
            "filters": filters,
            "disclosure": disclosure,
            "with_trajectory": with_trajectory,
            "hierarchy_kind": hierarchy_kind,
            "hierarchy_role": hierarchy_role,
            "span_start": span_start,
            "span_end": span_end,
            "expand_depth": expand_depth,
            "rollup": rollup,
            "task_id": task_id,
            "anchor": anchor,
            "duty": duty,
            "view_budget": view_budget,
        },
        context=ctx,
    )


@mcp.tool()
async def memory_list(  # pylint: disable=too-many-arguments,huawei-too-many-arguments
    scope: dict | None = None,
    offset: int = 0,
    limit: int = 100,
    memory_types: list[str] | None = None,
    extensions: dict | None = None,
    filters: dict | None = None,
    ctx: Context = None,
) -> dict:
    """
    分页列出指定范围内的记忆，或汇总当前用户有权读取的个人记忆。

    scope: 按指定范围查询时必填。使用个人模式时省略此参数。
    memory_types: 可选记忆类型过滤（如 ["episodic","semantic"]）。
    extensions: 可选扩展。个人模式传 {"personal": {}}；部署启用逻辑分片时
        extensions.shards 可传分片名数组，只列出这些分片。
    filters: 普通查询的可选结构化过滤，DSL 同 memory_search 的 filters。
    个人模式不与 memory_types 或 filters 混用。items 为当前页，count 为分页前匹配总数。
    """
    return await _invoke(
        "list",
        {
            "scope": scope,
            "offset": offset,
            "limit": limit,
            "memory_types": memory_types,
            "extensions": extensions,
            "filters": filters,
        },
        context=ctx,
    )


# as_of 用 str 而非 datetime 注解：FastMCP 会把 datetime 注解的入参 coerce 成
# datetime 对象，而共享契约 parse_request 的 _decode 只接受 ISO 8601 字符串（JSON
# 边界无 datetime 类型）——对象在契约边界即被拒。str 让 ISO 字符串原样进 payload、
# 由契约层 fromisoformat 解码，与 HTTP 路径完全一致。
@mcp.tool()
async def memory_get(
    unit_id: str, scope: dict, as_of: str | None = None, ctx: Context = None
) -> dict:
    """
    按 id 读取单条记忆单元。unit_id 来自 memory_add 的返回或 memory_list 的 items。

    as_of: 可选 ISO 8601 时间点（如 "2026-06-17T10:30:00+00:00"）——沿 supersedes
        版本链回溯，返回该时刻有效的历史版本；缺省读当前版本。
    """
    return await _invoke("get", {"unit_id": unit_id, "scope": scope, "as_of": as_of}, context=ctx)


@mcp.tool()
async def memory_update(unit_id: str, scope: dict, patch: dict, ctx: Context = None) -> dict:
    """
    修正一条记忆。patch 仅非 null 字段生效，形如
    {"content": "修正后内容", "tags": ["标签"], "mode": "supersede"}。
    mode: "supersede"（默认，非破坏式——生成新 id 新版本、旧版保留血缘）或
    "overwrite"（原地覆写同 id）。注意 supersede 返回的 id 可能与传入的不同。
    """
    return await _invoke(
        "update", {"unit_id": unit_id, "scope": scope, "patch": patch}, context=ctx
    )


@mcp.tool()
async def memory_batch_update(  # pylint: disable=huawei-too-many-arguments
    selector: dict,
    patches: list[dict],
    limit: int | None = None,
    continue_on_error: bool = True,
    ctx: Context = None,
) -> dict:
    """
    批量更新多条记忆。patches 长度决定模式：
    len==1 为统一 patch（所有候选应用同一个 patch，适合批量改 tags/tier/metadata）；
    len>1 为逐条对应（必须给 selector.unit_ids 且数量一致，每条独立 patch）。

    selector: 目标选择，形如 {"unit_ids":["id1","id2"]} 或 {"scope":{...},"tags":["t"]}，
        必须给出 unit_ids/tags/before/after/filters 之一（scope 只是限定范围，
        单独给它不算选择条件），各条件取「与」。
    patches: 修正内容数组，每项形如 {"tags":["新标签"], "tier":"semantic"}，
        仅非 null 字段生效。mode 可选 "supersede"（默认）或 "overwrite"。
    limit: 最多更新 N 条（正整数，两种模式均生效；逐条模式下不得小于 patches 数量）。
    continue_on_error: true（默认）时单条失败不中断整批。
    返回 {"outcomes": [...]}，每项含 index / unit_id / updated_unit（成功）
    或 error / error_type（失败）。
    """
    return await _invoke(
        "batch_update",
        {
            "selector": selector,
            "patches": patches,
            "limit": limit,
            "continue_on_error": continue_on_error,
        },
        context=ctx,
    )


@mcp.tool()
async def memory_delete(selector: dict, ctx: Context = None) -> list[str]:
    """
    按选择器删除记忆。selector 必须给出 unit_ids / tags / before / filters 之一
    （scope 只是限定范围，单独给它不算选择条件），各条件取「与」，形如
    {"unit_ids": ["mu_..."], "scope": {...}, "tags": ["过期"],
     "before": "2026-01-01T00:00:00", "mode": "forget"}。
    mode: "forget"（默认，遗忘可恢复）/"archive"（归档）/"downweight"（降权）/
    "purge"（物理删除，不可恢复）。返回命中的记忆单元 id 列表。
    """
    return await _invoke("delete", {"selector": selector}, context=ctx)


# G.FNM.03：参数与公开 MCP/MemoryAPI 的扁平 evolve 契约逐项对齐。改成参数对象会
# 改变既有工具 schema 和调用报文，因此在此入口做单点豁免，不放宽其他函数。
@mcp.tool()
async def memory_evolve(  # pylint: disable=too-many-arguments,huawei-too-many-arguments
    scope: dict,
    mode: str,
    channel: str = "background",
    dreaming: bool | None = None,
    interval: int = 0,
    candidate: dict | None = None,
    ctx: Context = None,
    *,
    hierarchy_options: dict | None = None,
    reuse_existing: bool = False,
) -> str | None:
    """
    触发记忆演进，返回后台任务 id（job_id）；注销时返回 None。

    mode: 必填——extract 抽取派生 / associate 建立关联 / consolidate 巩固升华 /
        experience_consolidate 经验整理与技能沉淀 / forget 清理过期 / hierarchy 显式建树。
    channel: background（默认，离线重计算）/ hot（在线低时延轻量更新）。
    dreaming: 缺省立即执行；true 注册定时；false 幂等注销。
    interval: 定时周期（秒），dreaming=true 时必须大于 0。
    candidate: 可选候选源 dict DSL。
    hierarchy_options: hierarchy 模式的建树选项，含 kind/leaf_role/parent_roles/
        tree_home_scope/span_start/span_end。树开关关闭时忽略并成功跳过。
    reuse_existing: 是否复用完整旧树，默认 false；仅树开关开启的 hierarchy 模式生效。
    """
    return await _invoke(
        "evolve",
        {
            "scope": scope,
            "mode": mode,
            "channel": channel,
            "dreaming": dreaming,
            "interval": interval,
            "candidate": candidate,
            "hierarchy_options": hierarchy_options,
            "reuse_existing": reuse_existing,
        },
        context=ctx,
    )


@mcp.tool()
async def memory_batch_add(  # pylint: disable=too-many-arguments,huawei-too-many-arguments
    items: list[dict],
    scope: dict | None = None,
    tags: list[str] | None = None,
    source: str = "text",
    stream_id: str = "",
    occurred_at: str | None = None,
    system_metadata: dict | None = None,
    user_metadata: dict | None = None,
    continue_on_error: bool = True,
    event_time: str | None = None,
    operation_id: str | None = None,
    ctx: Context = None,
) -> dict:
    """
    批量写入多条记忆（一次调用，结果按输入顺序逐项对齐）。

    items: 写入条目数组，每项形如 {"content": "记忆内容"}；content 必填，
        也可逐项给 scope/tags/source/assets/system_metadata/user_metadata/
        occurred_at/event_time/stream_id 覆盖批级缺省值。
    scope: 批级缺省归属坐标——item 里不给 scope 的条目沿用它，形如
        {"org":"acme","user":"alice"}。
    tags: 批级缺省标签。
    source: 批级缺省来源模态（默认 text，取值同 memory_add 的 source）。
    stream_id: 批级缺省流标识（同一条消息流的写入共享它）。
    occurred_at: 批级缺省消息/对话发生时间（ISO 8601，写入 temporal.t_message），
        缺省不填（null）。
    event_time: 批级缺省事件时间（含时区 ISO 8601，写入 t_event），优先于正文日期抽取。
    system_metadata / user_metadata: 批级缺省元数据对象（值限标量）。
    continue_on_error: true（默认）时单条失败不中断整批。
    operation_id: 可选幂等键，整批视为一次写入；相同键且各项正文一致的重放返回
        首次结果、不重写，正文不一致返回冲突。批内含接续项时不能给。
    返回 {"outcomes": [...]}，每项含 index（与输入顺序对齐）与 units（成功）
    或 error/error_type（该条失败原因）。
    """
    return await _invoke(
        "batch_add",
        {
            "items": items,
            "scope": scope,
            "tags": tags,
            "source": source,
            "stream_id": stream_id,
            "occurred_at": occurred_at,
            "system_metadata": system_metadata,
            "user_metadata": user_metadata,
            "continue_on_error": continue_on_error,
            "event_time": event_time,
            "operation_id": operation_id,
        },
        context=ctx,
    )


@mcp.tool()
async def memory_job_status(job_id: str, scope: dict | None = None, ctx: Context = None) -> dict:
    """
    查询后台任务状态——memory_evolve 返回的 job_id 用它查进度。

    返回 {"id","channel","mode","scope","status","detail"}；
    status: pending / running / succeeded / failed / cancelled。
    """
    return await _invoke("job_status", {"job_id": job_id, "scope": scope}, context=ctx)


@mcp.tool()
async def memory_job_cancel(job_id: str, ctx: Context = None, scope: dict | None = None) -> None:
    """取消后台任务（终态幂等）；摄入任务须提供 scope，运行中协作取消且不回滚写入。"""
    return await _invoke("job_cancel", {"job_id": job_id, "scope": scope}, context=ctx)


@mcp.tool()
async def memory_inspect(unit_ids: list[str], scope: dict, ctx: Context = None) -> list[dict]:
    """治理检视：按 id 批量读取记忆单元的完整信息（含已失效的历史版本）。"""
    return await _invoke("inspect", {"unit_ids": unit_ids, "scope": scope}, context=ctx)


@mcp.tool()
async def memory_trace(unit_id: str, scope: dict, ctx: Context = None) -> list[dict]:
    """
    血缘回溯：沿 provenance 追溯一条记忆的演进来源链——派生记忆（evolve 抽取/
    巩固的产出）回指它由哪些源记忆演进而来。传入派生单元的 id，
    返回 [该单元, 各来源单元...]；非派生单元只返回自身。
    """
    return await _invoke("trace", {"unit_id": unit_id, "scope": scope}, context=ctx)


# --- 工具：异步写入变体（api 层同步/异步双入口的 async 侧）---------------------- #


@mcp.tool()
async def memory_add_async(  # pylint: disable=too-many-arguments,huawei-too-many-arguments
    content: str,
    scope: dict,
    tags: list[str] | None = None,
    source: str = "text",
    assets: list[str] | None = None,
    occurred_at: str | None = None,
    event_time: str | None = None,
    system_metadata: dict | None = None,
    user_metadata: dict | None = None,
    continuity: dict | None = None,
    operation_id: str | None = None,
    ctx: Context = None,
) -> list[dict]:
    """
    异步写入一条记忆（语义同 memory_add，直通引擎协程，等待完成并返回结果）。

    content: 记忆内容。scope: 归属坐标 {"org","user",...}。tags: 可选标签。
    其余参数语义同 memory_add（source/assets/occurred_at/event_time/system_metadata/
    user_metadata）。
    """
    return await _invoke(
        "add_async",
        {
            "content": content,
            "scope": scope,
            "tags": tags,
            "source": source,
            "assets": assets,
            "occurred_at": occurred_at,
            "event_time": event_time,
            "system_metadata": system_metadata,
            "user_metadata": user_metadata,
            "continuity": continuity,
            "operation_id": operation_id,
        },
        context=ctx,
    )


@mcp.tool()
async def memory_batch_add_async(  # pylint: disable=too-many-arguments,huawei-too-many-arguments
    items: list[dict],
    scope: dict | None = None,
    tags: list[str] | None = None,
    source: str = "text",
    stream_id: str = "",
    occurred_at: str | None = None,
    system_metadata: dict | None = None,
    user_metadata: dict | None = None,
    continue_on_error: bool = True,
    event_time: str | None = None,
    operation_id: str | None = None,
    ctx: Context = None,
) -> dict:
    """
    异步批量写入（语义同 memory_batch_add，直通引擎协程）。

    参数语义同 memory_batch_add。
    """
    return await _invoke(
        "batch_add_async",
        {
            "items": items,
            "scope": scope,
            "tags": tags,
            "source": source,
            "stream_id": stream_id,
            "occurred_at": occurred_at,
            "system_metadata": system_metadata,
            "user_metadata": user_metadata,
            "continue_on_error": continue_on_error,
            "event_time": event_time,
            "operation_id": operation_id,
        },
        context=ctx,
    )


# --- 工具：写入预检与长耗时摄入 -------------------------------------------------- #


@mcp.tool()
async def memory_check_write(
    scope: dict,
    tags: list[str] | None = None,
    system_metadata: dict | None = None,
    user_metadata: dict | None = None,
    ctx: Context = None,
) -> None:
    """
    写入预检：校验当前身份对 scope 的 WRITE 权限，不落盘。
    用于长耗时任务入队前确认权限，避免无权限请求占用队列。
    tags/system_metadata/user_metadata 形状同 memory_add，与正式写入共用同一
    判权上下文（权限路由可按它们取值）。
    """
    return await _invoke(
        "check_write",
        {
            "scope": scope,
            "tags": tags,
            "system_metadata": system_metadata,
            "user_metadata": user_metadata,
        },
        context=ctx,
    )


# G.FNM.03（单工具入参数阈值 5）：本工具业务参数 9 个，超出阈值——工具集与
# MemoryAPI 契约全量对齐（F03 决策 1）优先于参数数量指标，保持扁平协议不改公开
# 请求形状；模型侧靠 docstring 的参数说明与 JSON 形状示例消化参数量。不采用
# dataclass 参数袋压参：那会把公开请求从扁平 {"content", "scope", ...} 改成嵌套
# {"args": {...}}，破坏既有 MCP 调用方（S09 第 14 条兼容要求）。
@mcp.tool()
async def memory_submit_ingest(  # pylint: disable=too-many-arguments,huawei-too-many-arguments
    content: str,
    scope: dict,
    source: str,
    payload_id: str,
    source_ref: str,
    assets: list[str] | None = None,
    tags: list[str] | None = None,
    system_metadata: dict | None = None,
    user_metadata: dict | None = None,
    occurred_at: str | None = None,
    event_time: str | None = None,
    ctx: Context = None,
) -> dict:
    """
    提交长耗时摄入任务（文档/视频等多模态内容），返回任务信息。

    content: 原始内容文本。scope: 归属坐标。source: 模态（text/document/audio/video）。
    payload_id: 原文缓存标识。source_ref: 源资产引用（如 file:///...）。
    assets: 可选资产引用列表。tags: 可选标签。
    system_metadata / user_metadata: 可选元数据对象（值限标量）。
    occurred_at: 可选 ISO 8601 消息发生时间，后台写入时原样传递。
    event_time: 可选含时区 ISO 8601 事件时间（写入 t_event），入队前校验。
    后台 add 会再鉴权一次；用 memory_job_status 查任务进度。
    """
    return await _invoke(
        "submit_ingest",
        {
            "content": content,
            "scope": scope,
            "source": source,
            "payload_id": payload_id,
            "source_ref": source_ref,
            "assets": assets,
            "tags": tags,
            "system_metadata": system_metadata,
            "user_metadata": user_metadata,
            "occurred_at": occurred_at,
            "event_time": event_time,
        },
        context=ctx,
    )


# --- 工具：管理面（根策略，ADMINISTER_SYSTEM 鉴权，需 ROOT）--------------------- #


@mcp.tool()
async def memory_admin_get(key: str, ctx: Context = None) -> str:
    """读取一项运行时策略的当前值（根管理面 ADMINISTER_SYSTEM，需 ROOT）。"""
    return await _invoke("admin_get", {"key": key}, context=ctx)


@mcp.tool()
async def memory_admin_set(key: str, value: str, ctx: Context = None) -> None:
    """
    调整一项运行时策略（启停索引、检索/演进开关等；未知键抛错）。
    根管理面 ADMINISTER_SYSTEM，需 ROOT，落审计。
    """
    return await _invoke("admin_set", {"key": key, "value": value}, context=ctx)


@mcp.tool()
async def memory_admin_all(ctx: Context = None) -> dict:
    """列出全部运行时策略及当前值（根管理面 ADMINISTER_SYSTEM，需 ROOT）。"""
    return await _invoke("admin_all", {}, context=ctx)


# --- 工具：治理面（审计查询与链校验）---------------------------------------------- #


@mcp.tool()
async def memory_audit(filters: dict, limit: int = 100, ctx: Context = None) -> list[dict]:
    """
    审计查询：按条件检索审计留痕（谁在何时对哪条记忆做了什么操作）。

    系统根资源的 READ_AUDIT，需 ROOT；默认 DEV USER 和组织 ADMIN 均不放行。
    filters: 形如 {"action": "add", "actor_user": "developer",
    "occurred_after": "2026-01-01T00:00:00"}；支持 action/layer/decision/
    target_id/actor_*/target_*/occurred_after/occurred_before。limit: 返回条数上限。
    """
    return await _invoke("audit", {"filters": filters, "limit": limit}, context=ctx)


@mcp.tool()
async def memory_verify_audit(
    after_sequence: int = 0,
    page_size: int = 1000,
    max_samples: int = 20,
    anchor_policy: str = "if_configured",
    ctx: Context = None,
) -> dict:
    """
    审计链完整性验证：校验审计事件链是否被篡改。

    VERIFY_AUDIT 需 ROOT，默认 DEV USER 无权调用。授权通过后，未装配审计完整性
    provider 的部署返回 unsupported 状态（不报错）。
    after_sequence: 从该序号之后增量验证（0 表示全量）。
    page_size / max_samples: 验证分页与抽样预算（受服务端可信上限约束）。
    anchor_policy: 锚点策略 if_configured（默认，部署配了才校验）。
    """
    return await _invoke(
        "verify_audit",
        {
            "after_sequence": after_sequence,
            "page_size": page_size,
            "max_samples": max_samples,
            "anchor_policy": anchor_policy,
        },
        context=ctx,
    )


# --- 工具：跨 scope 授权（SHARE/REVOKE_SHARE 鉴权）------------------------------- #


@mcp.tool()
async def memory_grant(grant: dict, ctx: Context = None) -> dict:
    """
    新增一条跨 scope 授权：A 把自己资源的某些动作开放给 B。

    grant: 形如 {"grantor": {"org":"local","user":"developer"},
    "grantee": {"org":"local","agent":"helper"}, "actions": ["read"]}。
    actions 取值: read/write/update/delete/share/revoke_share/manage_principal/
    manage_space/manage_policy/read_audit/verify_audit/administer_system。
    返回携带 grant_id 的授权对象（供 revoke 精确撤销）。
    """
    return await _invoke("grant", {"grant": grant}, context=ctx)


@mcp.tool()
async def memory_revoke(grant: dict, ctx: Context = None) -> None:
    """回收一条授权（幂等）。grant 形状同 memory_grant。"""
    return await _invoke("revoke", {"grant": grant}, context=ctx)


# --- 工具：Space 管理（管理面，MANAGE_SPACE 鉴权）-------------------------------- #


@mcp.tool()
async def memory_create_space(spec: dict, ctx: Context = None) -> dict:
    """
    创建 space（多租户隔离的逻辑空间）。

    spec: {"org":"local","space":"team-a","display_name":"Team A"}；
    可选 principal_path（"user_agent"/"agent_user"）、policy、metadata、owner。
    返回 SpaceInfo（含状态与策略）。
    """
    return await _invoke("create_space", {"spec": spec}, context=ctx)


@mcp.tool()
async def memory_get_space(org: str, space: str, ctx: Context = None) -> dict:
    """读取单个 space 的基础信息与策略。"""
    return await _invoke("get_space", {"org": org, "space": space}, context=ctx)


@mcp.tool()
async def memory_list_spaces(
    org: str,
    status: str | None = None,
    limit: int = 100,
    cursor: str | None = None,
    ctx: Context = None,
) -> list[dict]:
    """
    列出 org 下当前身份可见的全部 spaces。

    status: 可选状态过滤（active/frozen/deleting/archived）。limit: 分页上限。
    cursor: 分页游标（首页缺省）。
    """
    return await _invoke(
        "list_spaces",
        {"org": org, "status": status, "limit": limit, "cursor": cursor},
        context=ctx,
    )


@mcp.tool()
async def memory_update_space(org: str, space: str, patch: dict, ctx: Context = None) -> dict:
    """
    修改 space：patch 仅非 null 字段生效，形如
    {"display_name":"Alpha"} 或 {"status":"frozen"}。
    """
    return await _invoke("update_space", {"org": org, "space": space, "patch": patch}, context=ctx)


@mcp.tool()
async def memory_archive_space(org: str, space: str, ctx: Context = None) -> dict:
    """归档 space：保留读取、导出与审计能力，停止新写入。"""
    return await _invoke("archive_space", {"org": org, "space": space}, context=ctx)


@mcp.tool()
async def memory_delete_space(
    org: str, space: str, mode: str = "purge", ctx: Context = None
) -> dict:
    """
    删除 space（物理删除真源与可重建索引，不可恢复，仅留审计记录）。
    mode: 当前仅接受 purge（默认）——传 archive 会被直接拒绝；归档请改用
        memory_archive_space（保留读取、导出与审计能力，停止新写入）。
    """
    return await _invoke("delete_space", {"org": org, "space": space, "mode": mode}, context=ctx)


@mcp.tool()
async def memory_export_space(
    org: str, space: str, include_audit: bool = True, ctx: Context = None
) -> str:
    """提交 space 导出（含记忆与可选审计），返回 export id。"""
    return await _invoke(
        "export_space",
        {"org": org, "space": space, "include_audit": include_audit},
        context=ctx,
    )


@mcp.tool()
async def memory_space_usage(org: str, space: str, ctx: Context = None) -> dict:
    """查询 space 级用量（记忆数/消息数/索引数/存储字节/审计数）。"""
    return await _invoke("space_usage", {"org": org, "space": space}, context=ctx)


@mcp.tool()
async def memory_get_space_policy(org: str, space: str, ctx: Context = None) -> dict:
    """读取 space 级策略（主体路径/隔离策略/保留期/配额等）。"""
    return await _invoke("get_space_policy", {"org": org, "space": space}, context=ctx)


@mcp.tool()
async def memory_set_space_policy(org: str, space: str, policy: dict, ctx: Context = None) -> dict:
    """
    替换 space 级策略。policy 形如
    {"require_space": true, "principal_path": "user_agent"}。
    """
    return await _invoke(
        "set_space_policy",
        {"org": org, "space": space, "policy": policy},
        context=ctx,
    )


@mcp.tool()
async def memory_list_space_members(org: str, space: str, ctx: Context = None) -> list[dict]:
    """列出 space 成员及其两轴角色（content_role 内容轴 / governance_role 治理轴）。"""
    return await _invoke("list_space_members", {"org": org, "space": space}, context=ctx)


@mcp.tool()
async def memory_add_space_member(org: str, space: str, member: dict, ctx: Context = None) -> None:
    """
    添加或更新 space 成员。member 形如
    {"scope": {"org":"local","user":"bob"}, "content_role": "contributor",
     "governance_role": "none"}；
    content_role 内容轴：none 无内容权限；viewer 只读；contributor 可读可写、
        改删限本人所写；editor 可改删空间内任一条目。
    governance_role 治理轴：none 无治理权限；manager 管成员与策略；
        owner 另可删空间。
    member.scope 的 user/agent 至多一维非空。
    """
    return await _invoke(
        "add_space_member",
        {"org": org, "space": space, "member": member},
        context=ctx,
    )


@mcp.tool()
async def memory_remove_space_member(
    org: str, space: str, member: dict, ctx: Context = None
) -> None:
    """
    移除 space 成员。member 为要移除的主体坐标，
    如 {"org":"local","user":"bob"}。
    """
    return await _invoke(
        "remove_space_member",
        {"org": org, "space": space, "member": member},
        context=ctx,
    )


# --- 工具：群体记忆成员治理 --- #


@mcp.tool()
async def memory_init_collective_dimension(
    dimension: dict, members: list[dict], operator_scope: dict | None = None, ctx: Context = None,
) -> list[dict]:
    """
    初始化群体记忆成员名册。dimension 含 org、space、kind（project/team/group）、id；
    members 每项含 scope，可选 role。需要对该维度的初始化权限。
    """
    return await _invoke(
        "init_collective_dimension",
        {"dimension": dimension, "members": members, "operator_scope": operator_scope},
        context=ctx,
    )


@mcp.tool()
async def memory_add_collective_members(
    dimension: dict, members: list[dict], operator_scope: dict | None = None, ctx: Context = None,
) -> list[dict]:
    """向已存在的群体记忆维度添加成员或恢复成员资格，需要成员治理权限。"""
    return await _invoke(
        "add_collective_members",
        {"dimension": dimension, "members": members, "operator_scope": operator_scope},
        context=ctx,
    )


@mcp.tool()
async def memory_remove_collective_members(
    dimension: dict | None, targets: list[dict], operator_scope: dict | None = None,
    ctx: Context = None,
) -> int:
    """
    撤销 targets 中主体的成员资格，保留历史贡献。组织管理员可传 dimension=null，
    从团队及群组中移除已退出组织的专家。
    """
    return await _invoke(
        "remove_collective_members",
        {"dimension": dimension, "targets": targets, "operator_scope": operator_scope},
        context=ctx,
    )


@mcp.tool()
async def memory_list_collective_members(
    dimension: dict, status: str | None = None, operator_scope: dict | None = None,
    ctx: Context = None,
) -> list[dict]:
    """列出当前身份可见的群体成员；status 可筛选 active 或 departed。"""
    return await _invoke(
        "list_collective_members",
        {"dimension": dimension, "status": status, "operator_scope": operator_scope},
        context=ctx,
    )


# --- 工具：md 文件级读写 --- #


@mcp.tool()
async def memory_read_md_file(
    context: dict,
    md_filename: str,
    line_range: list[int] | None = None,
    whole_document: bool = False,
    ctx: Context = None,
) -> list[dict] | dict[str, str]:
    """读取 markdown 文件，返回命中的记忆单元列表。仅文档模式支持。

    context: {"scope": {...}, "extensions": {"coords": {"project": "..."}}}。
    md_filename: 文件 basename，如 USER.md、MEMORY.md 或 YYYY-MM-DD.md。
    line_range: 可选 [start, end]，恰好 2 个整数，1-based 闭区间；
        省略时读取整文件，越界自动 clamp。
    whole_document 为 true 时读取本人的 user_profile.md，返回全文和修订版本。
    """
    # 保留 JSON 数组，由共享契约解码为 tuple；提前转换会被 _decode 拒绝。
    return await _invoke(
        "read_md_file",
        {
            "context": context,
            "md_filename": md_filename,
            "line_range": line_range,
            "whole_document": whole_document,
        },
        context=ctx,
    )


@mcp.tool()
async def memory_edit_md_file(
    context: dict,
    md_filename: str,
    old_text: str,
    new_text: str,
    revision: str | None = None,
    ctx: Context = None,
) -> list[dict] | dict[str, str]:
    """替换 markdown 文件内唯一匹配的文本，返回受影响的新记忆单元列表。

    仅文档模式支持，需具备 WRITE 权限。

    context: {"scope": {...}, "extensions": {"coords": {"project": "..."}}}。
    md_filename: 文件 basename，如 USER.md、MEMORY.md 或 YYYY-MM-DD.md。
    old_text: 必须在文件内唯一；不存在或多次匹配时返回错误。
    new_text: 替换后的文本。
    传 revision 时按版本更新本人的 user_profile.md 全文，old_text 传空字符串。
    """
    return await _invoke(
        "edit_md_file",
        {
            "context": context,
            "md_filename": md_filename,
            "old_text": old_text,
            "new_text": new_text,
            "revision": revision,
        },
        context=ctx,
    )


@mcp.tool()
async def memory_delete_md_file(
    context: dict,
    md_filename: str,
    old_text: str = "",
    item_id: str = "",
    ctx: Context = None,
) -> list[str]:
    """删除 markdown 文件中的一个完整记忆块（标题随块删除），返回被删除的 unit_id。

    仅文档模式支持，需具备 DELETE 权限。

    context: {"scope": {...}, "extensions": {"coords": {"project": "..."}}}。
    md_filename: 文件 basename，如 USER.md、MEMORY.md 或 YYYY-MM-DD.md。
    old_text: 须恰好出现在一个记忆块内；未命中或命中多个块时返回错误。
    item_id: read_md_file 返回的 unit_id，用于在内容重复的块中指定要删除的那一个。
    """
    return await _invoke(
        "delete_md_file",
        {
            "context": context,
            "md_filename": md_filename,
            "old_text": old_text,
            "item_id": item_id,
        },
        context=ctx,
    )


def _tighten_tool_arg_models() -> None:
    """把每个工具的参数模型收紧为 extra=forbid，与 HTTP/CLI 严格契约对齐。

    FastMCP 的 ``ArgModelBase`` 未配置 ``extra``，pydantic 默认 ignore：客户端传入
    ``security`` 等契约外字段会在进入工具函数**之前**被静默丢弃——工具面与
    ``api_contract.parse_request``（未知字段 400 拒绝）的严格性不一致，模型侧
    感知不到自己填了无效参数。子类化覆盖 ``model_config``，不改 SDK 源码；
    字段集合与 JSON Schema 不变，仅拒绝契约外字段。
    """
    from pydantic import ConfigDict

    for tool in mcp._tool_manager.list_tools():  # pylint: disable=protected-access,huawei-protected-access
        base = tool.fn_metadata.arg_model
        strict = type(
            base.__name__,
            (base,),
            {"model_config": ConfigDict(arbitrary_types_allowed=True, extra="forbid")},
        )
        # 收紧前后字段集合必须一致——只改 extra 行为，不增删参数。
        # G.TES.01：业务代码不用 assert，优化字节码下被剥离会导致守卫失效。
        if set(strict.model_json_schema()["properties"]) != set(
            base.model_json_schema()["properties"]
        ):
            raise RuntimeError(f"tightened arg model of {tool.name} changed the tool field set")
        tool.fn_metadata.arg_model = strict


_tighten_tool_arg_models()


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="[%(asctime)s] %(name)s %(levelname)s %(message)s"
    )
    try:
        if os.environ.get("AUTOSWARM_CALL_ID"):
            logger.error("AutoSwarm manages memory through its Hooks")
            return 2
        use_http = _TRANSPORT in ("http", "streamable-http")
        if use_http:
            try:
                _check_binding(os.environ.get("MCP_HOST", "127.0.0.1"))
            except ValidationError as bind_error:
                logger.error("MCP server refused to start: %s", bind_error)
                return 2
        _SRV.restore_dreaming()
        if use_http:
            mcp.run(transport="streamable-http")  # host/port 已在 FastMCP(...) 设好
        else:
            mcp.run()  # stdio（默认）——Claude Desktop / Claude Code 直接挂载
        return 0
    finally:
        # 绑定检查、恢复任务或传输启动可能在进入 _lifespan 前退出，由入口兜底关闭。
        # 正常退出时 _lifespan 已完成关闭，Runtime 可安全重复关闭。
        _SRV.close(wait=True)


if __name__ == "__main__":
    sys.exit(main())
