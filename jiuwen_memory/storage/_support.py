# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""具体后端实现共用的小工具：scope 过滤派生，及从 common 再导出的公共件。

异常归一（``wrap_backend``）、scope 命名空间渲染（``scope_segments`` 及其版本化派生
``scope_namespace`` / ``scope_path_parts`` / ``scope_namespace_key``）与 SSL 配置
读取校验（``read_ssl_config`` / ``reject_url_tls_params``）已下沉到
``common/_support.py``——``common/lock`` 也要用，而 common 不能反向依赖 storage。
此处保留再导出，各后端 import 路径不变。
"""

from __future__ import annotations

import re
import time
from urllib.parse import urlsplit

from jiuwen_memory.common._import_support import import_required

# The names below are kept as the storage package's backward-compatible import surface.
# pylint: disable=unused-import
from jiuwen_memory.common._support import (  # noqa: F401
    SCOPE_DIMS,
    SCOPE_NAMESPACE_VERSION,
    SslConfig,
    as_bool,
    build_ssl_config,
    decode_scope_segment,
    read_ssl_config,
    reject_url_tls_params,
    require_tls_scheme,
    scope_namespace,
    scope_namespace_key,
    scope_namespace_logical_id,
    scope_namespace_max_length,
    scope_path_parts,
    scope_segments,
    wrap_backend,
)
from jiuwen_memory.common.errors import BackendError
from jiuwen_memory.common.log import get_logger

# pylint: enable=unused-import
from jiuwen_memory.common.type_def import Scope

logger = get_logger(__name__)


def preload_backend(module_name: str) -> None:
    """装配时加载已选后端，归一导入期间的普通异常；连接和索引仍惰性初始化。"""
    started = time.perf_counter()
    logger.info("backend dependency import started: %s", module_name)
    try:
        import_required(module_name)
    except Exception as exc:  # 三方模块初始化也可能抛 RuntimeError 等普通异常
        logger.error(
            "backend dependency import failed: %s elapsed=%.3fs",
            module_name, time.perf_counter() - started,
        )
        raise BackendError(
            f"{module_name} dependency failed to load; "
            f"install {module_name} and check its native dependencies"
        ) from exc
    logger.info(
        "backend dependency import completed: %s elapsed=%.3fs",
        module_name, time.perf_counter() - started,
    )

# 物理标识会被持久化进拓扑登记，任何凭据都不能出现在其中。
_SECRET_KEY_RE = re.compile(
    r"(?i)\b([a-z0-9_]*(?:passw(?:or)?d|pwd|secret|token)[a-z0-9_]*)\s*=\s*\S+"
)
_USERINFO_RE = re.compile(r"//[^/@\s]*@")


def sanitize_resource_id(raw: str) -> str:
    """把连接串规范化为**不含凭据**的物理资源标识（F09 D13）。

    ``postgresql://user:pass@host:5432/db`` → ``host:5432/db``；
    ``redis://:pass@host:6379/0`` → ``host:6379/0``。

    非 URL 形式（libpq ``key=value`` 串、半结构化 endpoint）无法靠 ``urlsplit``
    解析，此时走保守脱敏而不是原样返回——物理标识会写进持久化的拓扑登记，
    把 ``password=...`` 带进去等于把凭据落盘。
    """
    text = raw.strip()
    if "://" in text:
        try:
            parts = urlsplit(text)
        except ValueError:
            parts = None
        if parts is not None and parts.netloc:
            host = parts.hostname or ""
            netloc = host if parts.port is None else f"{host}:{parts.port}"
            return f"{netloc}{parts.path or ''}"
    return _USERINFO_RE.sub("//", _SECRET_KEY_RE.sub(r"\1=***", text))


def sanitize_resource_ids(values: list[str]) -> str:
    """多个连接串（如 ES hosts）的规范化拼接。"""
    return ",".join(sorted(sanitize_resource_id(value) for value in values))


def scope_dims(scope: Scope) -> list[tuple[str, str]]:
    """返回 scope 中**非空**的维度 ``(dim, value)`` 列表。

    用于检索型后端构造 scope 过滤：org>space>user/agent>session 的层级语义下，
    只对非空维度施加等值约束（空维度 = 不限定该层）。``space`` 例外：只要
    ``org`` 已给出，即便 ``space`` 为空也会下推 ``space == ""``，避免空
    space 请求跨到其他 space。从而 ``scope`` 越具体、
    检索范围越窄，实现原生的多租户隔离与层级包含。

    与 ``scope_segments`` 的区别：本函数是检索侧的过滤构造（只约束非空维度），
    前者是存储侧的命名空间渲染（定长五段、空维度占位），两者不可互换。
    """
    out: list[tuple[str, str]] = []
    for dim in SCOPE_DIMS:
        value = getattr(scope, dim)
        include_dimension = bool(value) or (dim == "space" and bool(scope.org))
        if include_dimension:
            out.append((dim, value))
    return out
