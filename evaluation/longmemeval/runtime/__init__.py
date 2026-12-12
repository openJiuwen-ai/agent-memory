"""LongMemEval 使用的 SSH 同款本地代理。"""

from dataclasses import dataclass
from ipaddress import ip_address
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Proxy:
    """同一份配置决定代理启动参数、实际请求与断点身份。"""

    role: str
    port: int
    upstream: str
    model: str
    max_output_tokens: int = 0
    disable_thinking: bool = False
    dimension: int | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def memory_identity(self) -> dict:
        # 内核各调用可覆盖 llm_max_tokens，不能仅用 YAML 默认值推算实际请求上限。
        identity = {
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
    """仅识别本轮启动的 HTTP 回环代理，直连地址不参与映射。"""
    if not proxies or not url or not url.rstrip("/").endswith("/v1"):
        return None
    parsed = urlsplit(url if "://" in url else f"http://{url}")
    if parsed.scheme != "http" or parsed.path.rstrip("/") != "/v1":
        return None
    if parsed.username is not None or parsed.query or parsed.fragment:
        return None
    host = (parsed.hostname or "").rstrip(".")
    if host == "localhost":
        return proxies.get(parsed.port)
    try:
        address = ip_address(host)
    except ValueError:
        return None
    return proxies.get(parsed.port) if address.is_loopback else None


def effective_max_tokens(requested: int, limit: int) -> int:
    """代理上限为非正数时保留原请求，未指定请求量时采用正上限。"""
    if limit <= 0:
        return requested
    return min(requested, limit) if requested else limit
