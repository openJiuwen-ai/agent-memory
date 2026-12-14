# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""配置层加载：读一层 YAML/JSON 文件并展开 ``${VAR}`` / ``${VAR:-默认值}``。

由 HTTP / MCP 两个 surface 共享——连接串与密钥经环境变量注入，配置文件本身不落密。
（CLI 直接传 JSON 层，不经此模块。）
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping

# ${VAR} 或 ${VAR:-默认值}
_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def expand_env(obj, env: Mapping[str, str] | None = None):
    """递归把字符串叶子里的 ``${VAR}`` / ``${VAR:-默认}`` 用环境变量展开。"""
    if env is None:
        env = os.environ
    if isinstance(obj, str):
        return _ENV_RE.sub(lambda m: env.get(m[1], m[2] or ""), obj)
    if isinstance(obj, dict):
        return {k: expand_env(v, env) for k, v in obj.items()}
    if isinstance(obj, list):
        return [expand_env(v, env) for v in obj]
    return obj


def load_layer(path: str, *, env: Mapping[str, str] | None = None) -> dict:
    """读一层配置文件：``.yml/.yaml`` 走 YAML，其余按 JSON；读后做环境变量展开。"""
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    if path.endswith((".yml", ".yaml")):
        import yaml  # 部署镜像已装 PyYAML（见 pyproject 的 deploy extra）

        data = yaml.safe_load(text) or {}
    else:
        data = json.loads(text) if text.strip() else {}
    return expand_env(data, env)
