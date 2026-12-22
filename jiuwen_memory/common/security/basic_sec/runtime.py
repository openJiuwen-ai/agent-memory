# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SecurityRuntime — 一次装配得到的安全能力集合（安全能力 F04 §SecurityRuntime）。

Runtime **只做三件事**：持有能力引用、执行启动期健康检查、暴露统一生命周期。
它不实现认证、限流、密码学或授权算法——所有判断都在各能力自己的实现里。图示::

    SecurityRuntime
    ├── authenticator
    ├── authorizer
    ├── cryptography_provider
    ├── audit_integrity_provider
    ├── rate_limiter
    ├── workload_guard
    └── binding_policy

``cryptography_provider`` 与 ``audit_integrity_provider`` 都可以是 ``None``：是否启用
由部署选型表达（安全能力 F04 §明文策略 / 审计完整性期未启用即普通审计）。不预留恒为
``None`` 的占位字段——一个永远为空的字段会诱导消费方写 ``if runtime.x:`` 这类
fail-open 分支；要么装配真实实现，要么干脆没有这个字段，``None`` 只在「配置了但
当前部署不启用」时出现。

``authorizer`` 是**必填**的，字段形态由上游接口固定，实装 PR 只填值、不改形状。PR2
默认装配真实 ``StandardAuthorizer``；``is_test_only()`` 为真的实现只用于测试，生产装配
与 Server 启动均拒绝它。

**运行期共享状态**（撤销缓存、分布式限流连接、key 缓存）通过 Factory 的**具名实例**
显式共享，不靠模块级单例——谁与谁共享哪个后端，从配置里就能读出来。

不同接入形态（HTTP / MCP / CLI）消费**同一个** Runtime 实例。

``SecurityRuntimeProducer``（配置顶层段 ``security`` 的注册式工厂及其 ``standard``
装配逻辑）随本实装 PR 落地。旧加密模块 :mod:`common.security.security` 的公开名称保留
一个发布周期的导入兼容；旧 YAML 在配置解析期迁移后，Producer 无冲突接管
``security`` 顶层段。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.security.basic_sec.authentication.base import Authenticator, AuthProducer
from jiuwen_memory.common.security.basic_sec.authentication.credential_registry import (
    CredentialStatusRegistry,
)
from jiuwen_memory.common.security.basic_sec.authorization._delegation_binding import (
    _bind_delegations,
)
from jiuwen_memory.common.security.basic_sec.authorization.base import (
    AuthorizationProducer,
    Authorizer,
)
from jiuwen_memory.common.security.basic_sec.capabilities import (
    SecurityResourceOwner,
    credential_sources,
    validate_authorization_capabilities,
)
from jiuwen_memory.common.security.basic_sec.protection.binding_policy import (
    BindingPolicy,
    BindingPolicyProducer,
)
from jiuwen_memory.common.security.basic_sec.protection.rate_limit import (
    RateLimiter,
    RateLimitProducer,
)
from jiuwen_memory.common.security.basic_sec.protection.workload_guard import (
    WorkloadGuard,
    WorkloadGuardProducer,
)
from jiuwen_memory.common.security.storage_sec.audit_integrity.base import (
    AuditIntegrityProducer,
    AuditIntegrityProvider,
)
from jiuwen_memory.common.security.storage_sec.cryptography.base import (
    CryptographyProducer,
    CryptographyProvider,
)

_LOG = logging.getLogger(__name__)


class SecurityRuntimeProducer(Factory):
    """SecurityRuntime 的注册式工厂。

    配置顶层段为 ``security``，其具名实例只**组合**其他能力的具名实例::

        security:
          default:
            target: standard
            params:
              authenticator: primary_auth
              cryptography: primary_crypto
              rate_limiter: ingress_limit
              workload_guard: security_budget
              binding_policy: server_binding
    """

    TOP_NAME = "security"

    # 旧 ``SecurityProducer`` 注册在同一顶层段 ``security`` 下的 target。正常配置解析会
    # 自动迁移旧 local；此守卫覆盖绕过解析器直接构造 ComponentConfig 的调用路径。
    _REMOVED_CRYPTO_TARGETS = frozenset({"local"})

    @classmethod
    def build(cls, target: str, params, ctx, *, name: str = ""):
        """拦截未经过兼容迁移的旧加密配置，给出明确迁移指引。

        只在 target 落在旧加密注册名上时拦截：这些名字在本 Producer 下永远不会有
        合法含义，误伤不了将来新增的 runtime target。
        """
        if target in cls._REMOVED_CRYPTO_TARGETS:
            raise ValidationError(
                f"配置段 security.{name or 'default'}.target={target!r} 是已删除的旧加密"
                f" provider 配置；顶层段 security 现由 SecurityRuntime 接管。存储加密的"
                f" target 名未变，只需把该段整体挪到 cryptography 下（并配套 key_provider"
                f" 段），即 cryptography.{name or 'default'}.target={target!r}。"
            )
        return super().build(target, params, ctx, name=name)


@dataclass(frozen=True)
class SecurityRuntime:
    """已装配的安全能力集合。

    ``cryptography_provider`` 可以是 ``None``：是否加密持久化数据由存储适配器的选型
    表达（安全能力 F04 §明文策略），未启用存储加密的部署本就不需要这项能力。其余五项**必须
    非 None**——它们是每个请求都要经过的路径，缺一项就意味着某条边界没人把守。

    ``audit_integrity_provider`` 同样可以是 ``None``：未启用审计完整性时，审计子系统
    退化为普通 AuditLogger（只 record/query，不带链式 proof）。一旦装配了 provider，
    Runtime 的健康检查就覆盖它——健康检查的 provider 必须是实际写审计链的那个。provider
    通过公开 security_dependencies 声明链 Store 和密钥依赖；它持有的 ChainedAuditStore
    与 AuditLogger 是同一具名实例，由显式共享的所有者按对象身份去重关闭。

    ``authorizer`` 在这里只是**装配与健康检查**的归口。真正调用它的是 ``MemoryAPI``
    这个唯一 PEP，且由内核装配注入（见 ``api.memory_api_impl.assembly``）——Runtime
    不代为转发，避免出现第二条能绕开 PEP 的授权入口。PR2 起 PEP 直接消费这一实例，旧
    ``PermissionManager`` 不再进入生产判定路径。
    """

    authenticator: Authenticator
    authorizer: Authorizer
    rate_limiter: RateLimiter
    workload_guard: WorkloadGuard
    binding_policy: BindingPolicy
    cryptography_provider: CryptographyProvider | None = None
    audit_integrity_provider: AuditIntegrityProvider | None = None
    _resources: SecurityResourceOwner = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        resources = tuple(capability for _, capability in self._capabilities())
        object.__setattr__(self, "_resources", SecurityResourceOwner(resources))

    def health(self) -> None:
        """启动期健康检查：任一能力不健康即抛出，不返回 bool。

        返回 ``bool`` 会诱导调用方写 ``if not runtime.health(): log.warning(...)``
        然后继续启动。健康检查失败必须拒绝启动（安全能力 F04 §默认拒绝）。

        异常消息只带**能力名**——能力名来自配置、不是秘密；具体原因由各实现自己
        决定暴露多少（安全能力 F04 §装配不变量 8：不得泄露 key、token 或主体是否存在）。
        """
        if self._resources.is_closed():
            raise ValidationError("security Runtime has already been closed")
        for name, capability in self._capabilities():
            try:
                capability.health()
            except Exception as exc:
                raise ValidationError(f"security capability {name!r} is unhealthy") from exc
        validate_authorization_capabilities(self.authorizer)
        registry = CredentialStatusRegistry()
        for kind, issuer, store in credential_sources(self.authenticator):
            registry.register(kind, issuer, store)
        registry.health()

    def close(self) -> None:
        """关闭持有连接的能力。没有 ``close`` 的能力跳过。

        先执行共享使用者停止屏障；无法确认停止则保留依赖。屏障成功后逐个捕获、
        记录并最终传播关闭异常，不让首个资源失败跳过其余安全清理。
        """
        self._resources.close()

    def security_resource_owner(self) -> SecurityResourceOwner:
        return self._resources

    def _capabilities(self) -> list[tuple[str, Any]]:
        pairs = [
            ("authenticator", self.authenticator),
            ("authorizer", self.authorizer),
            ("rate_limiter", self.rate_limiter),
            ("workload_guard", self.workload_guard),
            ("binding_policy", self.binding_policy),
        ]
        if self.cryptography_provider is not None:
            pairs.append(("cryptography", self.cryptography_provider))
        if self.audit_integrity_provider is not None:
            pairs.append(("audit_integrity", self.audit_integrity_provider))
        return pairs


def _fixed_personal_owner(config):
    """只传递认证插件显式声明的固定个人主体，不按 target 名推断身份。"""
    from jiuwen_memory.config.context import ComponentConfig

    auth = config.params.get("authenticator")
    try:
        if isinstance(auth, str):
            spec = config.ctx.lookup(AuthProducer.TOP_NAME, auth)
            auth_config = ComponentConfig(
                params=dict(spec.params), ctx=config.ctx, target=spec.target, name=auth,
            )
        elif isinstance(auth, dict) and auth.get("target"):
            auth_config = ComponentConfig(
                params=dict(auth.get("params") or {}), ctx=config.ctx,
                target=str(auth["target"]), name=str(auth.get("name") or ""),
            )
        else:
            return None
        return AuthProducer.inspect_config(auth_config.target, "fixed_personal_owner", auth_config)
    except ValidationError:
        return None


@SecurityRuntimeProducer.register(
    "standard", config_inspectors={"fixed_personal_owner": _fixed_personal_owner}
)
def _build(config) -> SecurityRuntime:
    """组合具名安全能力。

    ``authenticator`` **必填且无默认**：没有默认值，缺失就抛 ValidationError。给它
    一个默认会让「忘了配认证」静默变成某种可用配置——安全能力 F04 §装配不变量 6 拒绝的正是
    这种隐式选择。开发部署要 dev 认证，就在配置里写出来。

    其余四项的默认取**保守侧**：``token_bucket`` 而非 ``unlimited``、有限并发预算而非
    无限、强制 loopback 校验而非放行。没配等于没读过文档，此时给出的默认必须是拦住
    请求的那个，不是放行的那个。

    唯一的例外是 ``rate_limiter``：只监听 loopback 的部署没有远端攻击面，默认限流只会
    卡住本地压测与调试脚本。这个分岔由 ``Authenticator.requires_loopback_binding()``
    这个 **capability** 决定，不看 target 名（安全能力 F04 §依据 capability 做安全决策）。

    ``authorizer`` 未显式配置时解析同一装配上下文中的具名 ``default``；没有该命名空间时
    使用内置 ``StandardAuthorizer``。内核 PEP 与 Runtime 必须持有同一实例；test-only
    authorizer 在生产装配与 Server 启动时拒绝。
    """
    authenticator = AuthProducer.dep(config, "authenticator")
    runtime_name = config.name or "default"
    authenticator.bind_instance_name(f"runtime:{runtime_name}")
    rate_limiter_default = (
        "unlimited" if authenticator.requires_loopback_binding() else "token_bucket"
    )
    authorizer = _shared_authorizer(config)
    required = config.ctx.globals.get("require_grant_management", False)
    if not isinstance(required, bool):
        raise ValidationError("require_grant_management must be bool")
    validate_authorization_capabilities(authorizer, required=required)
    authenticator = _bind_delegations(authenticator, authorizer, config)
    return SecurityRuntime(
        authenticator=authenticator,
        authorizer=authorizer,
        rate_limiter=RateLimitProducer.dep(config, "rate_limiter", default=rate_limiter_default),
        workload_guard=WorkloadGuardProducer.dep(config, "workload_guard", default="semaphore"),
        binding_policy=BindingPolicyProducer.dep(config, "binding_policy", default="loopback"),
        cryptography_provider=_optional_cryptography(config),
        audit_integrity_provider=_optional_audit_integrity(config),
    )


def _shared_authorizer(config) -> Authorizer:
    """Resolve the named PDP instance shared with the MemoryAPI PEP."""
    if Factory.cfg_get(config, "authorizer") is not None:
        return AuthorizationProducer.dep(config, "authorizer")
    ctx = config.ctx
    if not ctx.namespaces.get(AuthorizationProducer.TOP_NAME):
        from jiuwen_memory.config.defaults import default_context

        ctx = default_context()
    return AuthorizationProducer.build_named("default", ctx)


def _optional_cryptography(config) -> CryptographyProvider | None:
    """只在显式配置了 ``cryptography`` 时装配——没有默认实现。

    默认装一个加密 provider 会凭空造出一把没人管理生命周期的根密钥；不配就是不用，
    要用就得把 KeyProvider 一起配出来。
    """
    if Factory.cfg_get(config, "cryptography") is None:
        return None
    return CryptographyProducer.dep(config, "cryptography")


def _optional_audit_integrity(config) -> AuditIntegrityProvider | None:
    """只在显式配置了 ``audit_integrity`` 时装配——没有默认实现。

    不配就是普通审计（record/query，无链式 proof）；要启用审计完整性就得把 provider
    和它依赖的具名 audit 后端（同时实现 ChainedAuditStore）、具名 audit key provider
    一起配出来。capability 不足、key 不可用、后端不支持 CAS 等装配期失败由 provider
    自己的 builder 抛出（安全能力 F04 §装配不变量 5）。

    仅测试实现（如非持久进程内链）声明 ``is_test_only()``，生产装配拒绝——判据是
    capability 而非 target 名（与 kernel 装配的 test-only authorizer 拒绝一致，
    S08 不变量 7）。确需在测试中使用时显式配置 ``allow_test_only_security: true``。
    """
    if Factory.cfg_get(config, "audit_integrity") is None:
        return None
    provider = AuditIntegrityProducer.dep(config, "audit_integrity")
    if not isinstance(provider, AuditIntegrityProvider):
        raise ValidationError("security params.audit_integrity 必须是 AuditIntegrityProvider 实现")
    if provider.is_test_only() and not Factory.cfg_get(config, "allow_test_only_security"):
        raise ValidationError(
            "当前 audit_integrity provider 是仅测试实现（非持久链）；生产装配拒绝启动。"
            "确需在测试中使用时显式配置 allow_test_only_security: true"
        )
    return provider
