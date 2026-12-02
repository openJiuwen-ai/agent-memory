# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""authentication_impl 实现集：工厂 AuthProducer / KeyStoreProducer + 各实现。

import 各实现模块即触发其 ``@AuthProducer.register(...)`` /
``@KeyStoreProducer.register(...)`` 自注册；本包只对外暴露两个工厂。

key_store 先于 authenticator import：后者的 ``_build`` 通过
``KeyStoreProducer.dep(..., default="memory")`` 引用前者的注册名。注册发生在
import 期而装配发生在 build 期，顺序其实不影响正确性，但保持依赖方向可读。
"""

from jiuwen_memory.common._import_support import import_required
from jiuwen_memory.common.security.authentication.base import AuthProducer
from jiuwen_memory.common.security.authentication.key_store import KeyStoreProducer

import_required(".memory_key_store", __name__)
import_required(".mariadb_key_store", __name__)
import_required(".api_key_authenticator", __name__)
import_required(".dev_authenticator", __name__)
import_required(".trusted_authenticator", __name__)
import_required(".local_token_authenticator", __name__)

__all__ = ["AuthProducer", "KeyStoreProducer"]
