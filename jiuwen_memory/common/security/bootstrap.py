# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""安全能力的统一注册入口（安全能力 F04 §装配不变量 2：注册在装配前统一完成）。

各实现包不互相 import；注册顺序由本模块单点管理。import 实现包即触发其
``@<X>Producer.register(...)`` 自注册，本函数只负责按固定顺序把它们 import 进来。

**必须在配置解析之前调用**：``authenticator`` / ``cryptography`` / ``security`` 等顶层
段名要先进 ``Factory.known_top_names()``，否则解析期会把它们当未知段拒掉。
"""

from __future__ import annotations

from jiuwen_memory.common._import_support import import_required

_REGISTERED = False


def register_security() -> None:
    """import 全部安全实现包，完成自注册（幂等；import 已缓存，重复调用近乎零成本）。"""
    global _REGISTERED
    if _REGISTERED:
        return
    import_required("jiuwen_memory.common.security.runtime")  # SecurityRuntimeProducer + standard
    import_required("jiuwen_memory.common.security.authentication.authentication_impl")
    # PR2 的 Standard/Routing/SpaceAware Authorizer 与 Store 实现在此注册；
    # allow_all 仍保留为显式测试替身，但生产装配会拒绝 test-only capability。
    import_required("jiuwen_memory.common.security.authorization.authorization_impl")
    # PR3 的 chained_hmac 审计完整性实现在此注册（chained_hmac 的 builder 又经
    # AuditProducer/KeyProviderProducer 引用审计后端与审计 key，二者由 common/plugins
    # 与 cryptography_impl 的注册覆盖）。
    import_required("jiuwen_memory.common.security.audit_integrity.audit_integrity_impl")
    import_required("jiuwen_memory.common.security.protection.protection_impl")
    import_required("jiuwen_memory.common.security.cryptography.cryptography_impl")
    import_required("jiuwen_memory.common.security.privacy.privacy_impl")
    import_required("jiuwen_memory.common.security.memory_guard.memory_guard_impl")
    import_required("jiuwen_memory.common.security.human_authentication.human_authentication_impl")
    _REGISTERED = True
