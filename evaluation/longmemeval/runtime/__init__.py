"""LongMemEval 并发调度和本地代理配置。"""

import json
import os
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from uuid import uuid4

_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _open_local(url: str, *, timeout: float):
    """本地代理健康探测禁用环境变量代理，避免被宿主 HTTP_PROXY 转发。"""
    return _LOCAL_OPENER.open(url, timeout=timeout)


def ordered_map(fn, items, concurrency: int, stage: str) -> list:
    """串行时在当前线程运行，并发时仍按输入顺序收集结果。"""
    if concurrency <= 0:
        raise ValueError(f"{stage} concurrency must be positive, got {concurrency}")
    if concurrency == 1:
        return [fn(item) for item in items]
    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix=stage) as pool:
        return list(pool.map(fn, items))


def env_int(name: str, default: int, *, minimum: int | None = None) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError as exc:
        raise ValueError(f"{name} 必须为整数") from exc
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} 不能小于 {minimum}")
    return value


@dataclass
class Proxy:
    """同一份配置决定代理启动参数、实际请求与断点身份。"""

    role: str
    port: int
    upstream: str
    model: str
    max_output_tokens: int = 0
    disable_thinking: bool = False
    dimension: int | None = None
    instance_id: str = field(default_factory=lambda: uuid4().hex, compare=False)

    def __post_init__(self) -> None:
        if not 1 <= self.port <= 65535:
            raise ValueError(f"{self.role} 代理端口须在 1 到 65535 之间")

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def check_health(self) -> None:
        """校验本轮代理身份，确认监听进程归属当前运行。"""
        with _open_local(f"http://127.0.0.1:{self.port}/health", timeout=1.0) as response:
            data = json.load(response)
            if (
                response.status != 200
                or not isinstance(data, dict)
                or data.get("instance_id") != self.instance_id
            ):
                raise ValueError(f"端口 {self.port} 的响应不属于本轮代理")

    def memory_identity(self, url: str) -> dict:
        address = url.strip().rstrip("/")
        identity = {
            "address": "127.0.0.1" if address == self.url else address,
            "role": self.role,
            "upstream": self.upstream,
            "model": self.model,
            "max_output_tokens": max(0, self.max_output_tokens),
            "disable_thinking": self.disable_thinking,
        }
        if self.role == "embed":
            identity["dimension"] = self.dimension
        return identity


def resolve_proxy(url: str | None, proxies: dict[int, Proxy]) -> Proxy | None:
    """去除首尾空白后仅匹配本轮代理地址与端口。"""
    url = (url or "").strip()
    if not proxies or not url.rstrip("/").endswith("/v1"):
        return None
    parsed = urlsplit(url if "://" in url else f"http://{url}")
    if parsed.scheme != "http" or parsed.path.rstrip("/") != "/v1":
        return None
    if parsed.username is not None or parsed.query or parsed.fragment:
        return None
    if parsed.hostname not in {"127.0.0.1", "localhost"}:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    return proxies.get(port)


def effective_max_tokens(requested: int, limit: int) -> int:
    """代理上限为非正数时保留原请求，未指定请求量时采用正上限。"""
    if limit <= 0:
        return requested
    return min(requested, limit) if requested else limit
