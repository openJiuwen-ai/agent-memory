# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Access 层可用的安全能力装配辅助。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from jiuwen_memory.common.bootstrap import register_plugins
from jiuwen_memory.common.errors import UnsupportedCapabilityError, ValidationError
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.security._assembly_lifecycle import _assembly_lifecycle
from jiuwen_memory.common.security.authentication.authentication_impl.dev_authenticator import (
    DevAuthenticator,
)
from jiuwen_memory.common.security.authentication.base import Authenticator
from jiuwen_memory.common.security.authentication.key_store import (
    PrincipalRegistrationCapability,
    validate_principal_registration,
)
from jiuwen_memory.common.security.runtime import SecurityRuntime, SecurityRuntimeProducer
from jiuwen_memory.common.security.types import Role
from jiuwen_memory.common.type_def.scope import Scope
from jiuwen_memory.config import Config
from jiuwen_memory.config.context import AssemblyContext, ComponentConfig
from jiuwen_memory.config.defaults import default_context


def build_dev_authenticator(*, identities: Mapping[str, Any] | None = None) -> Authenticator:
    """构造默认 USER 固定身份或服务端预设身份认证器，仅供本地开发测试。"""
    return DevAuthenticator(identities=identities)


def build_configured_security_runtime(
    config: Mapping[str, Any] | None,
) -> SecurityRuntime | None:
    """从 ``memory_api`` 配置装配安全运行时；未声明 ``security`` 时返回 ``None``。

    Access 只传普通 mapping，不接触内核 Factory/Config。多具名实例没有 ``default``
    时仅允许唯一实例，避免生产认证模式因字典顺序被隐式选中。
    每次调用建立独立上下文和关闭根，不查找已有 SDK 实例；SDK 使用
    assemble_runtime 返回句柄的 authenticate，跨装配共享须显式注入。
    """
    register_plugins()
    parsed = Config.from_dict(config)
    ctx = default_context().merged(parsed.context(known_top_names=Factory.known_top_names()))
    with _assembly_lifecycle(ctx) as lifecycle:
        runtime = _build_security_runtime(ctx)
        if runtime is not None:
            lifecycle.bind(runtime.security_resource_owner())
        return runtime


def personal_space_runtime(runtime: SecurityRuntime) -> SecurityRuntime:
    """Reuse host security stores for a personal Portal with an owned experience space."""
    from jiuwen_memory.common.security.authorization.authorization_impl import (
        space_aware_authorizer,
        standard_authorizer,
    )

    # Keep custom authorization policies, including subclasses, under host control.
    authorizer_type = type(runtime.authorizer)
    if authorizer_type is standard_authorizer.StandardAuthorizer:
        aware = space_aware_authorizer.SpaceAwareAuthorizer(runtime.authorizer)
        return replace(runtime, authorizer=aware)
    return runtime


def fixed_personal_owner(config: Mapping[str, Any] | None):
    """返回安全插件显式声明的固定主体；未知或多身份实现返回 None。"""
    from jiuwen_memory.api.memory_api_impl.assembly import _register_all

    _register_all()
    ctx = default_context().merged(
        Config.from_dict(config).context(known_top_names=Factory.known_top_names())
    )
    try:
        name = _security_runtime_name(ctx)
        if name is None:
            return None
        spec = ctx.lookup(SecurityRuntimeProducer.TOP_NAME, name)
        component = ComponentConfig(
            params=dict(spec.params), ctx=ctx, target=spec.target, name=name,
        )
        owner = SecurityRuntimeProducer.inspect_config(
            spec.target, "fixed_personal_owner", component
        )
    except ValidationError:
        return None
    return owner if isinstance(owner, Scope) and owner.org and owner.user else None


def _security_runtime_name(ctx: AssemblyContext) -> str | None:
    names = sorted(ctx.namespaces.get(SecurityRuntimeProducer.TOP_NAME, {}))
    if not names:
        return None
    if "default" in names:
        return "default"
    if len(names) == 1:
        return names[0]
    raise ValidationError(
        f"security 定义了多个具名实例 {names!r}，但未定义 'default'；"
        "安全组件选择存在歧义，拒绝启动。"
    )


def _build_security_runtime(ctx: AssemblyContext) -> SecurityRuntime | None:
    """在内核的同一装配上下文选择运行时，不重置共享实例缓存。"""
    name = _security_runtime_name(ctx)
    if name is None:
        return None
    runtime = SecurityRuntimeProducer.build_named(name, ctx)
    if runtime.security_resource_owner().is_closed():
        raise ValidationError("selected security Runtime has already been closed")
    runtime.health()
    return runtime


def register_trusted_principal(
    authenticator: Authenticator,
    actor: Scope,
    *,
    role: str = "user",
) -> None:
    """在开始接收请求前，由受信部署代码初始化 Trusted 的实际主体注册表。

    role 只接受 user/admin；同主体同角色幂等，角色冲突拒绝，不产生主体 API Key。
    这不是管理请求的鉴权入口：宿主负责限制调用者，不能直接暴露为 HTTP/CLI/MCP。
    第三方认证器/Store 未声明初始化能力时明确报 UnsupportedCapabilityError。
    """
    try:
        assigned_role = Role(role)
    except (TypeError, ValueError) as exc:
        raise ValidationError("principal role must be user or admin") from exc
    validate_principal_registration(actor, assigned_role)
    if (
        not isinstance(authenticator, Authenticator)
        or not isinstance(
            authenticator,
            PrincipalRegistrationCapability,
        )
        or not callable(authenticator.register_principal)
    ):
        raise UnsupportedCapabilityError(
            capability="principal_registration",
            value="register_trusted_principal",
            component="authenticator",
        )
    authenticator.register_principal(actor, assigned_role)
