# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""模型网关的 HTTPS 地址和 SDK 进程级请求头校验。"""

from __future__ import annotations

import os
import re
from urllib.parse import urlsplit

from jiuwen_memory.common.errors import ValidationError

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


def validate_sdk_headers() -> bool:
    """SDK 会在构造每个客户端时读取环境，必须在原始行上检查重复字段。"""
    pairs = []
    for line in os.environ.get("ANTHROPIC_CUSTOM_HEADERS", "").split("\n"):
        if not line:
            continue
        name, separator, value = line.partition(":")
        if not separator:
            raise ValidationError("Invalid SDK header line")
        pairs.append((name, value.strip(" ")))
    return bool(_header_object(pairs))
