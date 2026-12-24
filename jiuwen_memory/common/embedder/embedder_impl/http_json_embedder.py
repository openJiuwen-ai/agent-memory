# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""通用 HTTPS JSON 单文本向量接口。一次批调用共用一个端点快照。"""

from __future__ import annotations

import json
import math
import re
import socket
import ssl
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from contextlib import closing, suppress
from http.client import HTTPException, HTTPSConnection
from threading import BoundedSemaphore
from time import monotonic
from typing import TYPE_CHECKING, Any
from urllib.parse import SplitResult, urlsplit
from uuid import uuid4

from jiuwen_memory.common._support import (
    OUTBOUND_CONNECT_TIMEOUT_SECONDS,
    gateway_verify,
    read_outbound_call_policy,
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
_MAX_REQUEST_DEPTH = 8
_MAX_IN_FLIGHT = 8


def _header(value: str, name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValidationError(f"Invalid HTTP JSON embedding {name}")
    if not value.isascii() or not value.isprintable():
        raise ValidationError(f"Invalid HTTP JSON embedding {name}")
    return value


# 请求模板不执行表达式，HTTP 传输层自行生成连接和长度头。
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


def _prepare_template(node: Any, variables: set[str], depth: int = 0) -> Any:
    """装配时校验并复制模板，避免调用方后续改动配置绕过校验。"""
    if depth > _MAX_REQUEST_DEPTH:
        raise ValidationError(f"request_template exceeds {_MAX_REQUEST_DEPTH} levels")
    if isinstance(node, dict):
        if "$var" in node:
            name = node["$var"]
            if (
                len(node) != 1
                or not isinstance(name, str)
                or name not in ("text", "model", "request_id")
            ):
                raise ValidationError("Expected a single $var: text, model or request_id")
            variables.add(name)
            return {"$var": name}
        if not all(isinstance(key, str) for key in node):
            raise ValidationError("request_template requires string keys")
        return {key: _prepare_template(v, variables, depth + 1) for key, v in node.items()}
    if isinstance(node, list):
        return [_prepare_template(item, variables, depth + 1) for item in node]
    if node is None or isinstance(node, (str, int)):
        return node
    if isinstance(node, float) and math.isfinite(node):
        return node
    raise ValidationError("request_template requires JSON values and finite numbers")


def _render_template(node: Any, context: dict[str, str]) -> Any:
    """只替换完整的变量节点，输入文本不再作为模板解释。"""
    if isinstance(node, dict):
        if "$var" in node:
            return context[node["$var"]]
        return {key: _render_template(value, context) for key, value in node.items()}
    if isinstance(node, list):
        return [_render_template(item, context) for item in node]
    return node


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

        if "fields" in params or "body" in params:
            raise ValidationError("Replace fields and body with request_template")
        self.variables: set[str] = set()
        self.request_template = _prepare_template(
            params.get("request_template", {"text": {"$var": "text"}}), self.variables
        )
        if "text" not in self.variables:
            raise ValidationError("request_template requires a $var: text node")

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
        context = {"text": text, "model": model}
        if "request_id" in self.variables:
            context["request_id"] = str(uuid4())
        body = _render_template(self.request_template, context)
        return json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")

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
    verify = gateway_verify(config, "embedder", component="http_json")
    if verify is False:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    return ssl.create_default_context(cafile=verify if isinstance(verify, str) else None)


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


class _RequestDeadline:
    """每条文本独立计时。socket 超时无法限制 DNS 等待或持续有数据的慢响应。"""

    def __init__(self, timeout: float) -> None:
        self.end = monotonic() + timeout
        self.sock: ssl.SSLSocket | None = None

    def remaining(self) -> float:
        left = self.end - monotonic()
        if left <= 0:
            raise TimeoutError
        return left

    def wait(self, result: Future[bytes]) -> bytes:
        try:
            raw = result.result(timeout=self.remaining())
            self.remaining()
            return raw
        except TimeoutError:
            # HTTPResponse 可能已接管连接，保留原 socket 以中断正在阻塞的读写。
            if self.sock is not None:
                with suppress(OSError):
                    self.sock.shutdown(socket.SHUT_RDWR)
            raise


class HttpJsonEmbedder(Embedder):
    def __init__(self, config: ComponentConfig) -> None:
        from jiuwen_memory.config.config_source import ConfigSourceProducer

        self._source = ConfigSourceProducer.get_cached("default")
        self._namespace = resolve_instance_namespace(NS_EMBEDDER, config.name, config.params)
        self._model = config.get("embedder_model") or ""
        self._key = config.get("embedder_api_key") or ""
        self._url = config.get("embedder_base_url")
        if not isinstance(self._url, str):
            raise ValidationError("HTTP JSON requires a full HTTPS embedder_base_url")
        self._protocol = _Protocol(config.params)
        dim = config.get("embedder_dim")
        if isinstance(dim, str) and re.fullmatch(r"[0-9]{1,9}", dim):
            dim = int(dim)
        if not isinstance(dim, int) or isinstance(dim, bool) or dim < 1:
            raise ValidationError("HTTP JSON requires a positive integer embedder_dim")
        self._dim = dim
        self._policy = read_outbound_call_policy(config, "embedder")
        # 按出站清单声明的地址绑定凭据，首次装配也不能信任动态覆盖的地址。
        self._gateway = _gateway_url(self._url)
        self._endpoint()
        self._tls = _tls_context(config)
        self._slots = BoundedSemaphore(_MAX_IN_FLIGHT)
        self._pool = ThreadPoolExecutor(
            max_workers=_MAX_IN_FLIGHT, thread_name_prefix="http-json-embedder"
        )

    def close(self) -> None:
        # 已进入系统 DNS 的线程无法强制取消，避免关闭 Runtime 时无限等待。
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _submit(
        self, headers: dict[str, str], body: bytes, deadline: _RequestDeadline
    ) -> Future[bytes]:
        # 线程池的队列默认无界。名额覆盖排队和执行，调用方超时不提前归还。
        if not self._slots.acquire(blocking=False):
            raise BackendError("HTTP JSON embedding request capacity exhausted")
        try:
            result = self._pool.submit(self._exchange, headers, body, deadline)
        except RuntimeError:
            self._slots.release()
            raise BackendError("HTTP JSON embedding worker pool unavailable") from None
        result.add_done_callback(lambda _: self._slots.release())
        return result

    def _endpoint(self) -> BoundEndpoint:
        ep = resolve_endpoint(
            self._source,
            namespace=self._namespace,
            fallback_model=self._model,
            fallback_api_key=self._key,
            fallback_base_url=self._url,
        )
        if "model" in self._protocol.variables and (
            not isinstance(ep.model, str) or not ep.model.strip()
        ):
            raise ValidationError("Missing HTTP JSON embedder_model")
        if ep.base_url != self._url:
            raise ValidationError("Reconfigure HTTP JSON credentials before changing the gateway")
        _header(ep.api_key, "api_key")
        return ep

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
        ep = self._endpoint()
        headers = {**self._protocol.headers, self._protocol.key_header: ep.api_key}
        return [self._post(headers, self._protocol.encode(text, ep.model)) for text in texts]

    def _post(self, headers: dict[str, str], body: bytes) -> list[float]:
        deadline = _RequestDeadline(self._policy.timeout)
        try:
            raw = deadline.wait(self._submit(headers, body, deadline))
        except CancelledError:
            raise BackendError("HTTP JSON embedding request cancelled") from None
        except TimeoutError:
            raise BackendError("HTTP JSON embedding request timed out") from None
        except ssl.SSLCertVerificationError:
            raise BackendError(
                "HTTP JSON embedding TLS certificate verification failed. "
                "Check the gateway hostname, chain and embedder_ssl_ca_cert"
            ) from None
        except (HTTPException, OSError, ValueError):
            raise BackendError("HTTP JSON embedding request failed") from None
        return self._protocol.vector(raw, self._dim)

    def _exchange(self, headers: dict[str, str], body: bytes, deadline: _RequestDeadline) -> bytes:
        # 仅重试建连，避免在网关已处理后重复提交同一条文本。
        retries = self._policy.max_retries
        while True:
            conn = HTTPSConnection(
                self._gateway.hostname,
                self._gateway.port,
                context=self._tls,
                timeout=min(deadline.remaining(), OUTBOUND_CONNECT_TIMEOUT_SECONDS),
            )
            with closing(conn):
                try:
                    conn.connect()
                except ssl.SSLCertVerificationError:
                    raise
                except OSError:
                    if not retries:
                        raise
                    retries -= 1
                    continue
                sock = deadline.sock = conn.sock
                sock.settimeout(deadline.remaining())
                conn.request("POST", self._gateway.path, body, headers)
                sock.settimeout(deadline.remaining())
                with closing(conn.getresponse()) as response:
                    if response.status != 200:
                        raise BackendError(f"HTTP JSON embedding HTTP {response.status}")
                    sock.settimeout(deadline.remaining())
                    raw = response.read(_MAX_RESPONSE_BYTES + 1)
                    if len(raw) > _MAX_RESPONSE_BYTES:
                        raise BackendError("HTTP JSON embedding response too large")
                    return raw


def _vector_identity(config):
    from jiuwen_memory.config.active import resolve_bound_value
    from jiuwen_memory.config.config_source import ConfigSourceProducer

    model = resolve_bound_value(
        ConfigSourceProducer.get_cached(ctx=config.ctx),
        namespace=resolve_instance_namespace(NS_EMBEDDER, config.name, config.params),
        field="model",
        fallback=config.get("embedder_model") or "",
    )
    return model, config.get("embedder_dim", 64)


@EmbedderProducer.register("http_json", config_inspectors={"vector_identity": _vector_identity})
def _build(config: ComponentConfig) -> HttpJsonEmbedder:
    embedder = HttpJsonEmbedder(config)
    if config.ctx.register_close is not None:
        config.ctx.register_close(embedder.close)
    return embedder


declare(
    "embedder",
    "http_json",
    remote=True,
    sends={"query", "document"},
    endpoint_param="embedder_base_url",
    note="embeddings receive text chunks",
)
