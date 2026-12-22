# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""审计完整性实现包（PR3）。

``chained_hmac`` 是当前唯一注册 target：版本化规范化 + HMAC-SHA256 链式证明。
仅在加载具体实现模块时注册，单独导入包不改变注册表。
"""

import sys
from pathlib import Path

# A legacy package import must leave the provider unloaded until its leaf is requested.
_parent = __name__.rpartition(".")[0]
if sys.modules[_parent].__name__ != _parent:
    __path__[:] = [str(Path(__file__).parent.parent / "_compat")]
