# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""安全能力的稳定入口，导出共享类型、受控请求上下文及运行时。

公共装配、写入、召回、存储和演进各自维护对应控制点。原有的加密兼容名称
继续复用同一组类型和工厂，不增加配置命名空间。
"""

from .basic_sec import _compat, bootstrap
from .basic_sec.capabilities import (
    CloseableSecurityCapability,
    CredentialSourcesCapability,
    DelegationSourcesCapability,
    EntryRoutingCapability,
    GrantManagementCapability,
    SecurityDependenciesCapability,
    SecurityLifecycleCapability,
    SecurityResourceOwner,
    SpaceFactsCapability,
)
from .basic_sec.request_context import internal_context, new_request_context
from .basic_sec.runtime import SecurityRuntime, SecurityRuntimeProducer
from .basic_sec.types import (
    AuthContext,
    Credentials,
    CryptoContext,
    RequestSecurityContext,
    Role,
    Surface,
)
from .key_source import KeySource
from .security import (
    AuthenticationFailedError,
    CorruptedCiphertextError,
    EncryptionError,
    InvalidMagicError,
    KeyMismatchError,
    SecurityContext,
    SecurityError,
    SecurityProducer,
    SecurityProvider,
)

__all__ = [
    "AuthContext",
    "CloseableSecurityCapability",
    "CredentialSourcesCapability",
    "DelegationSourcesCapability",
    "EntryRoutingCapability",
    "GrantManagementCapability",
    "SecurityDependenciesCapability",
    "SecurityResourceOwner",
    "SecurityLifecycleCapability",
    "SpaceFactsCapability",
    "AuthenticationFailedError",
    "CorruptedCiphertextError",
    "Credentials",
    "CryptoContext",
    "EncryptionError",
    "InvalidMagicError",
    "KeyMismatchError",
    "KeySource",
    "RequestSecurityContext",
    "Role",
    "SecurityContext",
    "SecurityError",
    "SecurityProducer",
    "SecurityProvider",
    "SecurityRuntime",
    "SecurityRuntimeProducer",
    "Surface",
    "internal_context",
    "new_request_context",
]

_compat.install_contract_aliases(__name__, bootstrap)
