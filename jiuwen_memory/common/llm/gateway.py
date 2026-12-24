# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""模型网关的 HTTPS 地址和请求头校验。"""

from __future__ import annotations

import json
import os
import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from jiuwen_memory.common.errors import ValidationError

if TYPE_CHECKING:
    from jiuwen_memory.config.context import ComponentConfig

_RESERVED = {
    "authorization",
    "x-api-key",
    "proxy-authorization",
    "anthropic-version",
    "host",
    "connection",
    "content-type",
    "content-length",
    "transfer-encoding",
    "keep-alive",
    "proxy-connection",
    "upgrade",
    "te",
    "trailer",
    "expect",
}


def gateway_url(value: str | None) -> str | None:
    """在加载 SDK 前校验地址。拒绝 urlsplit 会静默移除的空白和控制字符。"""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or re.search(r"[\s\x00-\x1f\x7f\\?#]", value):
        raise ValidationError("Invalid HTTPS llm_base_url")
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        raise ValidationError("Invalid HTTPS llm_base_url") from None
    if url.scheme != "https" or not url.hostname or url.username is not None:
        raise ValidationError("llm_base_url requires HTTPS and a host without credentials")
    if port == 0 or url.netloc.endswith(":"):
        raise ValidationError("Invalid HTTPS llm_base_url port")
    return url.geturl().rstrip("/")


def _header_object(pairs: list[tuple[str, object]]) -> dict[str, str]:
    """在 SDK 合并同名字段前检查，输出只使用小写字段名。"""
    headers = {}
    for name, value in pairs:
        key = name.lower()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name) or key in _RESERVED or key in headers:
            raise ValidationError("Invalid, reserved or duplicate LLM header name")
        if (
            not isinstance(value, str)
            or value.strip() != value
            or not re.fullmatch(r"[ -~]+", value)
        ):
            raise ValidationError("Invalid LLM header value")
        headers[key] = value
    return headers


def validate_sdk_headers(instance: dict[str, str]) -> bool:
    """SDK 会在构造每个客户端时读取环境，必须在原始行上检查重复字段。"""
    pairs = []
    for line in os.environ.get("ANTHROPIC_CUSTOM_HEADERS", "").split("\n"):
        if not line:
            continue
        name, separator, value = line.partition(":")
        if not separator:
            raise ValidationError("Invalid SDK header line")
        pairs.append((name, value.strip(" ")))
    sdk_headers = _header_object(pairs)
    if instance.keys() & sdk_headers.keys():
        raise ValidationError("Duplicate instance and SDK header names")
    return bool(sdk_headers)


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
    except (json.JSONDecodeError, RecursionError):
        raise ValidationError("LLM headers must be a JSON object") from None
    if not isinstance(headers, dict):
        raise ValidationError("LLM headers must be a JSON object")
    if headers and gateway_url(config.get("llm_base_url")) is None:
        raise ValidationError("LLM headers require an explicit HTTPS llm_base_url")
    return headers
