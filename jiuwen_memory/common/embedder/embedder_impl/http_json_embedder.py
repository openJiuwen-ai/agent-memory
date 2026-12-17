# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""通用 HTTPS JSON 单文本向量接口。一次批调用共用一个端点快照。"""

from __future__ import annotations

import json
import math
import re
import ssl
import warnings
from http.client import HTTPException, HTTPSConnection
from typing import TYPE_CHECKING, Any
from urllib.parse import SplitResult, urlsplit
from uuid import uuid4

from jiuwen_memory.common._support import (
    OUTBOUND_CONNECT_TIMEOUT_SECONDS,
    outbound_verify,
    read_outbound_call_policy,
    read_outbound_ssl,
    require_ca_file,
    require_https,
)
from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.egress import declare
from jiuwen_memory.common.embedder.base import Embedder, EmbedderProducer
from jiuwen_memory.common.errors import BackendError, HealthCheckError, ValidationError
from jiuwen_memory.config.binding import BoundEndpoint, resolve_endpoint
from jiuwen_memory.config.keys import NS_EMBEDDER, resolve_instance_namespace

if TYPE_CHECKING:
    from jiuwen_memory.config.context import ComponentConfig

_MAX_RESPONSE_BYTES = 2 * 1024 * 1024


def _header(value: str, name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValidationError(f"Invalid HTTP JSON embedding {name}")
    if not value.isascii() or not value.isprintable():
        raise ValidationError(f"Invalid HTTP JSON embedding {name}")
    return value


# 只允许声明字段映射。请求体不执行表达式，HTTP 传输层自行生成连接和长度头。
_RESERVED_HEADERS = {
    "host",
    "content-length",
    "transfer-encoding",
    "content-type",
    "connection",
    "proxy-authorization",
    "proxy-connection",
    "upgrade",
    "expect",
    "trailer",
    "te",
}


def _mapping(value: Any, name: str) -> dict:
    if not isinstance(value, dict) or any(not isinstance(k, str) or not k.strip() for k in value):
        raise ValidationError(f"Invalid HTTP JSON {name} mapping")
    return dict(value)


def _header_name(name: str) -> str:
    if (
        not isinstance(name, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]+", name)
        or name.lower() in _RESERVED_HEADERS
    ):
        raise ValidationError("Invalid or reserved HTTP JSON header name")
    return name


def _path_part(key: Any) -> bool:
    if isinstance(key, str):
        return bool(key)
    return isinstance(key, int) and not isinstance(key, bool) and key >= 0


def _path(value: Any) -> tuple:
    if not isinstance(value, list) or not all(_path_part(k) for k in value):
        raise ValidationError("Expected a list of JSON keys or non-negative indices")
    return tuple(value)


def _lookup(value: Any, path: tuple) -> Any:
    for part in path:
        if not isinstance(value, dict if isinstance(part, str) else list):
            raise ValueError
        value = value[part]
    return value


def _body_scalar(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, (int, bool))


class _Protocol:
    """实例级协议映射。密钥和模型由调用时的端点快照提供。"""

    def __init__(self, params: dict) -> None:
        self.key_header = _header_name(params.get("api_key_header", "X-API-Key"))
        self.headers = {"Content-Type": "application/json"}
        seen = {self.key_header.lower()}
        for name, value in _mapping(params.get("headers", {}), "headers").items():
            if _header_name(name).lower() in seen or name.lower() == "authorization":
                raise ValidationError("Duplicate or reserved HTTP JSON header")
            seen.add(name.lower())
            self.headers[name] = _header(value, "header value")

        self.fields = _mapping(params.get("fields", {"text": "text"}), "fields")
        self.body = _mapping(params.get("body", {}), "body")
        if "text" not in self.fields or self.fields.keys() - {"text", "model", "request_id"}:
            raise ValidationError("fields requires text and optionally model and request_id")
        names = list(self.fields.values())
        if (
            not all(isinstance(key, str) and key.strip() for key in names)
            or len(set(names)) != len(names)
            or self.body.keys() & set(names)
        ):
            raise ValidationError("Invalid or conflicting HTTP JSON body fields")
        if not all(_body_scalar(value) for value in self.body.values()):
            raise ValidationError("Expected non-empty scalar HTTP JSON body values")

        self.status_path = None
        if "success" in params:
            check = _mapping(params["success"], "success")
            if check.keys() != {"path", "equals"} or not isinstance(
                check["equals"], (int, str, bool)
            ):
                raise ValidationError("success requires path and a scalar equals value")
            self.status_path = _path(check["path"])
            self.expected = check["equals"]

        response = _mapping(params.get("response", {}), "response")
        flags = {"decode_json_string", "unwrap_single_row"}
        if response.keys() - flags - {"path"} or any(
            not isinstance(response.get(flag, False), bool) for flag in flags
        ):
            raise ValidationError("Invalid HTTP JSON response options")
        self.path = _path(response.get("path", []))
        self.decode = response.get("decode_json_string", False)
        self.unwrap = response.get("unwrap_single_row", False)

    def encode(self, text: str, model: str) -> bytes:
        body = {**self.body, self.fields["text"]: text}
        if "model" in self.fields:
            body[self.fields["model"]] = model
        if "request_id" in self.fields:
            body[self.fields["request_id"]] = str(uuid4())
        return json.dumps(body, ensure_ascii=False).encode("utf-8")

    def vector(self, payload: bytes, dimension: int) -> list[float]:
        try:
            result = json.loads(payload)
            if self.status_path is not None:
                status = _lookup(result, self.status_path)
                if type(status) is not type(self.expected) or status != self.expected:
                    raise BackendError("HTTP JSON embedding gateway rejected the request")
            values = _lookup(result, self.path)
            if self.decode and isinstance(values, str):
                values = json.loads(values)
            if not isinstance(values, list) or not values:
                raise ValueError
            if self.unwrap and len(values) == 1 and isinstance(values[0], list):
                values = values[0]
            if not all(
                isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
                for x in values
            ):
                raise ValueError
            if len(values) != dimension:
                raise BackendError(
                    f"Embedding dimension mismatch: expected {dimension}, got {len(values)}"
                )
            return [float(x) for x in values]
        except (KeyError, IndexError, TypeError, ValueError, OverflowError, RecursionError):
            raise BackendError("Invalid HTTP JSON embedding response") from None


def _tls_context(config: ComponentConfig) -> ssl.SSLContext:
    # 仅接受当前实例的显式布尔值。共享的 embedder_ssl_verify 仍只控制自定义 CA。
    skip = config.params.get("skip_tls_verify", False)
    if not isinstance(skip, bool):
        raise ValidationError("skip_tls_verify must be a YAML boolean")
    tls = read_outbound_ssl(config, "embedder")
    if skip:
        if tls.ca_cert:
            raise ValidationError("skip_tls_verify conflicts with embedder_ssl_ca_cert")
        warnings.warn(
            "http_json skip_tls_verify=true disables server certificate and hostname "
            "verification. Use only in a controlled test environment.",
            RuntimeWarning,
            stacklevel=2,
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    if tls.verify:
        require_ca_file(tls.ca_cert, component="HTTP JSON embedder", param="embedder")
    ca = outbound_verify(tls.ca_cert if tls.verify else None)
    return ssl.create_default_context(cafile=ca if isinstance(ca, str) else None)


def _gateway_url(address: str) -> SplitResult:
    try:
        # urlsplit 会忽略部分控制字符，在解析前校验原始地址。
        if any(ch.isspace() or not ch.isprintable() for ch in address):
            raise ValueError
        url = urlsplit(address)
        if url.scheme != "https" or not url.hostname or url.port == 0:
            raise ValueError
        if url.username is not None or url.query or url.fragment:
            raise ValueError
        if not url.path.isascii() or url.path in ("", "/"):
            raise ValueError
        return url
    except ValueError:
        raise ValidationError("HTTP JSON requires a full HTTPS embedder_base_url") from None


class HttpJsonEmbedder(Embedder):
    def __init__(self, config: ComponentConfig) -> None:
        from jiuwen_memory.config.config_source import ConfigSourceProducer

        self._source = ConfigSourceProducer.get_cached("default")
        self._namespace = resolve_instance_namespace(NS_EMBEDDER, config.name, config.params)
        self._model = config.get("embedder_model") or ""
        self._key = config.get("embedder_api_key") or ""
        self._url = config.get("embedder_base_url")
        if self._url is not None and not isinstance(self._url, str):
            raise ValidationError("HTTP JSON requires a full HTTPS embedder_base_url")
        self._protocol = _Protocol(config.params)
        dim = config.get("embedder_dim")
        if isinstance(dim, str) and re.fullmatch(r"[0-9]{1,9}", dim):
            dim = int(dim)
        if not isinstance(dim, int) or isinstance(dim, bool) or dim < 1:
            raise ValidationError("HTTP JSON requires a positive integer embedder_dim")
        self._dim = dim
        self._policy = read_outbound_call_policy(config, "embedder")
        self._gateway = self._endpoint()[1]
        self._tls = _tls_context(config)

    def _endpoint(self) -> tuple[BoundEndpoint, SplitResult]:
        ep = resolve_endpoint(
            self._source,
            namespace=self._namespace,
            fallback_model=self._model,
            fallback_api_key=self._key,
            fallback_base_url=self._url,
        )
        if "model" in self._protocol.fields and (
            not isinstance(ep.model, str) or not ep.model.strip()
        ):
            raise ValidationError("Missing HTTP JSON embedder_model")
        url = _gateway_url(ep.base_url or "")
        require_https(ep.base_url, component="HTTP JSON embedder", param="embedder")
        _header(ep.api_key, "api_key")
        return ep, url

    def plugin_type(self) -> PluginType:
        return PluginType.EMBEDDER

    def dimension(self) -> int:
        return self._dim

    def health(self) -> None:
        try:
            self.embed_query("health check")
        except (BackendError, ValidationError) as exc:
            raise HealthCheckError("HTTP JSON embedding health check failed") from exc

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        ep, url = self._endpoint()
        if url != self._gateway:
            raise ValidationError("Reconfigure HTTP JSON credentials before changing the gateway")
        headers = {**self._protocol.headers, self._protocol.key_header: ep.api_key}
        return [self._post(url, headers, self._protocol.encode(text, ep.model)) for text in texts]

    def _post(self, url: SplitResult, headers: dict[str, str], body: bytes) -> list[float]:
        # 仅重试建连，避免在网关已处理后重复提交同一条文本。
        timeout = self._policy.timeout
        retries = self._policy.max_retries
        while True:
            conn = HTTPSConnection(
                url.hostname,
                url.port,
                context=self._tls,
                timeout=min(timeout, OUTBOUND_CONNECT_TIMEOUT_SECONDS),
            )
            try:
                try:
                    conn.connect()
                except ssl.SSLCertVerificationError:
                    raise BackendError(
                        "HTTP JSON embedding TLS certificate verification failed. "
                        "Check the gateway hostname, chain and embedder_ssl_ca_cert"
                    ) from None
                except OSError:
                    if retries:
                        retries -= 1
                        continue
                    raise
                conn.sock.settimeout(timeout)
                conn.request("POST", url.path, body, headers)
                response = conn.getresponse()
                if response.status != 200:
                    raise BackendError(f"HTTP JSON embedding HTTP {response.status}")
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
                if len(raw) > _MAX_RESPONSE_BYTES:
                    raise BackendError("HTTP JSON embedding response too large")
                return self._protocol.vector(raw, self._dim)
            except TimeoutError:
                raise BackendError("HTTP JSON embedding request timed out") from None
            except (HTTPException, OSError, ValueError):
                raise BackendError("HTTP JSON embedding request failed") from None
            finally:
                conn.close()


@EmbedderProducer.register("http_json")
def _build(config: ComponentConfig) -> HttpJsonEmbedder:
    return HttpJsonEmbedder(config)


declare(
    "embedder",
    "http_json",
    remote=True,
    sends={"query", "document"},
    endpoint_param="embedder_base_url",
    note="embeddings receive text chunks",
)
