# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""安全能力的统一注册入口（安全能力 F04 §装配不变量 2：注册在装配前统一完成）。

按固定顺序导入各实现包，由具体实现模块触发 ``@<X>Producer.register(...)``。
审计链实现由公共插件入口加载审计后端时引入，单独导入其实现包不会提前注册。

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
    import_required("jiuwen_memory.common.security.basic_sec.runtime")
    import_required("jiuwen_memory.common.security.basic_sec.authentication.authentication_impl")
    # PR2 的 Standard/Routing/SpaceAware Authorizer 与 Store 实现在此注册；
    # allow_all 仍保留为显式测试替身，但生产装配会拒绝 test-only capability。
    import_required("jiuwen_memory.common.security.basic_sec.authorization.authorization_impl")
    # 保留实现包原有的加载顺序。common/bootstrap.py 通过 audit_impl 加载 chained_hmac。
    import_required("jiuwen_memory.common.security.storage_sec.audit_integrity.audit_integrity_impl")
    import_required("jiuwen_memory.common.security.basic_sec.protection.protection_impl")
    import_required("jiuwen_memory.common.security.storage_sec.cryptography.cryptography_impl")
    import_required("jiuwen_memory.common.security.basic_sec.privacy.privacy_impl")
    import_required(
        "jiuwen_memory.common.security.read_sec.human_authentication.human_authentication_impl"
    )
    _REGISTERED = True
