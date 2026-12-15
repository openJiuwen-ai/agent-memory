# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""从实例指定的环境变量读取网关附加请求头。"""

from __future__ import annotations

import json
import os
import re
from typing import TYPE_CHECKING

from jiuwen_memory.common.errors import ValidationError

if TYPE_CHECKING:
    from jiuwen_memory.config.context import ComponentConfig

AUTH_HEADERS = {"authorization", "x-api-key"}
_RESERVED = {
    "anthropic-version", "proxy-authorization",
    "host", "connection", "content-type", "content-length", "transfer-encoding",
}


def _header_object(pairs: list[tuple[str, object]]) -> dict[str, str]:
    # 在 JSON 解析器合并同名键前检查重复，HTTP 字段名不区分大小写。
    headers = {}
    for name, value in pairs:
        key = name.lower()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name) or key in _RESERVED or key in headers:
            raise ValidationError("Invalid, reserved or duplicate LLM header name")
        if (
            not isinstance(value, str) or value.strip() != value
            or not re.fullmatch(r"[ -~]+", value)
        ):
            raise ValidationError("Invalid LLM header value")
        headers[key] = value
    return headers


def read_llm_headers(config: ComponentConfig) -> dict[str, str]:
    """仅实例可选用附加凭证，不能从 globals 继承到其他网关。"""
    env = config.params.get("llm_headers_env")
    if env is None:
        return {}
    if not isinstance(env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env):
        raise ValidationError("llm_headers_env must name an environment variable")
    raw = os.environ.get(env)
    if not raw:
        raise ValidationError("Missing LLM headers environment variable")
    try:
        headers = json.loads(raw, object_pairs_hook=_header_object)
    except json.JSONDecodeError:
        raise ValidationError("LLM headers must be a JSON object") from None
    if not isinstance(headers, dict):
        raise ValidationError("LLM headers must be a JSON object")
    auth = AUTH_HEADERS.intersection(headers)
    if auth and (config.target != "anthropic" or len(auth) > 1):
        raise ValidationError("Unsupported or conflicting LLM authentication headers")
    if headers:
        url = config.get("llm_base_url")
        if not isinstance(url, str) or not url or re.search(r"[\s\x00-\x1f\x7f]", url):
            raise ValidationError(
                "LLM headers require an explicit HTTPS llm_base_url without whitespace or controls"
            )
    return headers


def same_gateway(left: str | None, right: str | None) -> bool:
    """SDK 自动补齐路径最后的斜杠，其他地址差异仍需重新绑定请求头。"""
    return bool(left and right and left.removesuffix("/") == right.removesuffix("/"))
