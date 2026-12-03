# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""API_KEY 认证：框架自校验 API Key（安全能力 F04 §Authentication）。

两步：先常时间比对配置声明的 Root API Key，未命中再查主体注册表。
Root Key **不入注册表**——它是部署级凭据，不属于任何 org。
"""

from __future__ import annotations

import hmac
import logging
from dataclasses import replace
from datetime import UTC, datetime

from jiuwen_memory.common.errors import AuthenticationError, ValidationError
from jiuwen_memory.common.security.authentication.base import (
    Authenticator,
    AuthProducer,
    CredentialRequirements,
)
from jiuwen_memory.common.security.authentication.key_store import (
    KeyStoreProducer,
    PrincipalKeyStore,
    fingerprint,
)
from jiuwen_memory.common.security.types import AuthContext, Credentials, Role, reveal_secret
from jiuwen_memory.common.type_def.scope import Scope

_LOG = logging.getLogger(__name__)

_METHOD = "api_key"  # 开放字符串而非封闭枚举（安全能力 F04 拒绝以模式名驱动核心分支）
_ROOT_CREDENTIAL = "root_api_key"

_FAILED = "authentication failed"

# Root Key 对应的主体。**不是空 ``Scope()``**：ROOT 由 ``role`` 表达，actor 只表达
# 「是谁」（安全能力 F04 §授权不变量 1）。它是部署级凭据、不属于任何 org，主体落在保留的
# ``system`` org 下；该 ``role`` 由 PR2 ``Authorizer`` 消费，不依赖 actor 形状表达特权。
_ROOT_ACTOR = Scope(org="system", user="root")


class ApiKeyAuthenticator(Authenticator):
    """Root Key 常时间比对 + 主体注册表查询。"""

    def __init__(
        self, key_store: PrincipalKeyStore, root_api_key: str = "", name: str = "default",
        *, enable_key_management: bool = False,
    ) -> None:
        self._key_store = key_store
        self._enable_key_management = enable_key_management is True
        self._root_key = root_api_key
        # Root Key 指纹装配期算一次：认证路径上不再碰明文，也避免每请求做一次
        # sha256。指纹不可逆，进 AuthContext 与审计都是安全的。
        self._root_key_fp = fingerprint(root_api_key) if root_api_key else ""
        self._name = name

    @property
    def key_store(self) -> PrincipalKeyStore:
        """本认证器持有的主体注册表（供 PEP 的 CredentialStatusRegistry 注册共享）。"""
        return self._key_store

    def key_management_store(self) -> PrincipalKeyStore | None:
        """Return the issuer store only when this deployment enables HTTP key management."""
        return self._key_store if self._enable_key_management else None

    def credential_requirements(self) -> CredentialRequirements:
        return CredentialRequirements(api_key=True)

    def authenticate(self, credentials: Credentials) -> AuthContext:
        api_key = credentials.api_key
        if not api_key:
            raise AuthenticationError(_FAILED)

        # Step 1: Root API Key。
        # encode 成 bytes 再比：compare_digest 的 str 版要求两边都是 ASCII-only，
        # 攻击者提交的非 ASCII key 会让它抛 TypeError（→ 500 而非 401），
        # 且泄露「你提交了非 ASCII」。str.encode 对任何 str 都成功，且
        # compare_digest 对长度不等的输入仍不早退。
        if self._root_key and hmac.compare_digest(
            self._root_key.encode("utf-8"), api_key.encode("utf-8")
        ):
            return AuthContext(
                # ``_ROOT_ACTOR`` 是模块级共享对象，且 ``Scope`` 为可变 dataclass。
                # 认证结论可能被上层改写 ``actor`` 字段，直接复用会让一次请求的改写
                # 永久污染后续所有认证请求（NEW-SEC-01）。``replace`` 每次生成独立
                # 副本，字段值不变、只断开共享。
                actor=replace(_ROOT_ACTOR),
                role=Role.ROOT,
                credential_type=_ROOT_CREDENTIAL,
                credential_id=self._root_key_fp,
                auth_method=_METHOD,
                credential_issuer=self._name,
                authenticated_at=datetime.now(UTC),
            )

        # Step 2: 主体注册表（内部已做常时间比对与 dummy pad）。
        # 先校验 key_store 实现了 is_revoked：第三方 PrincipalKeyStore 漏实现时，在
        # 认证期就失败，而非让 PEP 在首个授权请求才发现 NotImplementedError（500）--
        # 安全能力 F04 §装配不变量「不健康能力启动期拒绝」在认证边界这一侧的落地。
        if type(self._key_store).is_revoked is PrincipalKeyStore.is_revoked:
            raise ValidationError(
                "api_key 认证要求 key_store 实现 is_revoked 以支持凭据在线撤销复核"
            )
        identity = self._key_store.resolve(api_key)
        if identity is None:
            raise AuthenticationError(_FAILED)
        # 注册表只知道「凭据是什么」（credential_type / credential_id），认证方法名
        # 由认证实现补齐——同一个 key_store 可被别的认证实现复用。
        return replace(
            identity,
            auth_method=_METHOD,
            credential_issuer=self._name,
            credential_status_required=True,
            authenticated_at=datetime.now(UTC),
        )

    def mode(self) -> str:
        return _METHOD

    def requires_loopback_binding(self) -> bool:
        return False

    def bind_instance_name(self, name: str) -> None:
        """匿名内联实例由 SecurityRuntime 绑定稳定 issuer。"""
        if not self._name or self._name == "default":
            self._name = name

    def credential_sources(self):
        """返回签发真源，供仓库内部 composition root 调和撤销注册表。"""
        # 与 authenticate() 产出的 credential_type/credential_issuer 同值：Registry 按
        # 这对路由键复核撤销，注册的 Store 就是本认证器签发主体 key 的同一实例。
        return (("api_key", self._name, self._key_store),)

    def security_dependencies(self) -> tuple[object, ...]:
        return (self._key_store,)

    def health(self) -> None:
        self._key_store.health()


@AuthProducer.register("api_key")
def _build(config):
    root_key = reveal_secret(config.get("root_api_key", "")).strip()
    enabled = config.params.get("enable_key_management", False)
    if not isinstance(enabled, bool):
        raise ValidationError("enable_key_management must be a boolean")
    if enabled and not root_key:
        raise ValidationError("enable_key_management requires a non-empty root_api_key")
    if not root_key:
        # 引导问题：没有 root key 就没人能签发第一把主体 key。
        # 只警告不阻断——root key 已轮换掉、只留主体 key 的部署是合法的。
        _LOG.warning(
            "api_key 认证模式未配置 root_api_key：无法签发首把主体 key。"
            "若这是有意的（root key 已轮换），可忽略本警告。"
        )
    key_store = KeyStoreProducer.dep(config, "key_store", default="memory")
    return ApiKeyAuthenticator(
        key_store=key_store, root_api_key=root_key, name=config.name, enable_key_management=enabled
    )
