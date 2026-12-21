# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""注册引导：import 各共享组件实现包，触发其 ``@Producer.register`` 自注册。

工厂句柄定义在各组件的接口模块。多数插件使用 ``common.<plugin>.base``，
安全能力按控制域和能力分包，锁使用 ``common.lock.lock``。消费方只依赖接口层。
本函数先加载审计后端，再调用安全域的统一注册入口。具体实现模块在导入时注册。
"""

from __future__ import annotations

from jiuwen_memory.common._import_support import import_optional, import_required

_REGISTERED = False


def register_plugins() -> None:
    """import 各共享插件实现包，完成自注册（幂等；import 已缓存，重复调用近乎零成本）。"""
    global _REGISTERED
    if _REGISTERED:
        return
    import_optional("jiuwen_memory.common.tokenizer.tokenizer_impl")
    import_optional("jiuwen_memory.common.normalizer.normalizer_impl")
    import_optional("jiuwen_memory.common.embedder.embedder_impl")
    import_optional("jiuwen_memory.common.chunker.chunker_impl")
    import_optional("jiuwen_memory.common.feature_extractor.feature_extractor_impl")
    import_optional("jiuwen_memory.common.reranker.reranker_impl")
    import_optional("jiuwen_memory.common.llm.llm_impl")
    import_optional("jiuwen_memory.common.audit.audit_impl")
    import_required("jiuwen_memory.common.security.basic_sec.bootstrap").register_security()
    import_optional("jiuwen_memory.common.lock.lock_impl")
    import_optional("jiuwen_memory.common.trace.trace_impl")
    _REGISTERED = True
