# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Elasticsearch 客户端版本兼容层（F11：ES 7.10.x 存量集群接入）。

elasticsearch-py 7.x 与 8.x 是同名 PyPI 包的两个互斥大版本，同一环境只能
安装其一；本模块按装配期解析的 api 风格构造客户端：

- ``"8"``：elasticsearch-py 8.x 官方客户端直连（既有路径，行为不变）；
- ``"7"``：``Es7Client`` 低版本实现类——包装 elasticsearch-py 7.x 客户端，
  对外暴露与 8.x 客户端相同的方法签名，内部翻译为 7.x 的 body 风格调用。
  REST 协议本身两端一致，仅签名与认证参数名存在差异（见 D4 翻译表）。

风格解析（``resolve_api_style``）：配置 ``api_style`` 显式 ``7``/``8`` 直通；
``auto`` 经 httpx ``GET /`` 读服务端 ``version.number`` 判大版本（不经过任何
elasticsearch 客户端，避免 8.x 客户端对 7.10 的 product check 硬阻断造成
探测偏倚）。选定风格后 ``verify_client_major_version`` 校验已装客户端大版本，
不匹配即装配期 fail-fast 并给出安装指引——同一环境装错大版本无路可回退
（拒绝的 pymilvus 式运行时回退方案见 F11）。
"""

from __future__ import annotations

import json
import re
from typing import Any

from jiuwen_memory.common.errors import BackendError, ValidationError
from jiuwen_memory.common.log import get_logger

from ._support import wrap_backend

logger = get_logger(__name__)

#: 探测请求的独立超时（不随各后端 request_timeout 配置联动，装配期一次性开销）。
_PROBE_TIMEOUT_SECONDS = 10.0


def _parse_major(raw: Any) -> int | None:
    """解析 ``7`` / ``(7, 17, 9)`` / ``"7.17.9"`` / ``"7"`` 形态的大版本号。

    elasticsearch-py 7.x 的模块属性 ``__version__`` 是 tuple，8.x 是
    ``"8.13.4"`` 字符串，7.x 另有 ``__versionstr__``；无法解析返回 ``None``。
    """
    if isinstance(raw, tuple):
        first = raw[0] if raw else None
        return int(first) if isinstance(first, int) else None
    if raw is None:
        return None
    match = re.match(r"\s*(\d+)", str(raw))
    return int(match.group(1)) if match else None


def _installed_client_major_version() -> int | None:
    """当前环境已装 elasticsearch-py 的大版本；未安装返回 ``None``。"""
    try:
        import elasticsearch
    except ImportError:
        return None
    raw = getattr(elasticsearch, "__version__", None)
    if raw is None:
        raw = getattr(elasticsearch, "__versionstr__", None)
    return _parse_major(raw)


def verify_client_major_version(style: str, *, backend: str = "elasticsearch") -> None:
    """校验已装 elasticsearch-py 大版本与所选风格一致，不一致装配期报错。

    错误信息携带精确安装指引：连接 7.10.x 集群需 7.17.x 客户端，8.x 集群
    装默认解析的 8.x。装错大版本不存在静默回退路径（两个大版本互斥）。
    """
    installed = _installed_client_major_version()
    if installed is None:
        raise BackendError(
            f"{backend}: elasticsearch client not installed (pip install elasticsearch)"
        )
    expected = 7 if style == "7" else 8
    if installed != expected:
        hint = (
            'pip install "elasticsearch>=7.17,<8"'
            if expected == 7
            else 'pip install "elasticsearch>=8,<9"'
        )
        # 错配存在两种成因，文案同时覆盖：装错大版本（按指引重装）；或风格
        # 与集群不符（如 7.10 集群装了 7.17 客户端但 api_style 未配置——默认
        # 走 8）——此时应配置 api_style: 7/auto 而不是换客户端。
        raise BackendError(
            f"{backend}: api_style {style} 需要 elasticsearch-py {expected}.x "
            f"客户端，当前环境已安装 {installed}.x；请执行 {hint} 重装，"
            "或将 api_style 配置为与集群版本匹配的值（7/8/auto）"
        )


def _unauthorized_probe_error(url: str, status: int, has_credentials: bool) -> BackendError:
    """401/403 的专用报错：携带凭据与否给出对应指引（安全集群场景）。"""
    credential_hint = (
        "探测已携带配置的凭据仍被拒，请核对 username/password/api_key"
        if has_credentials
        else "未配置 username/password/api_key，探测请求未携带凭据"
    )
    return BackendError(
        f"ES 服务端版本探测被拒（GET {url} 返回 {status}）：集群可能启用 x-pack "
        f"安全，{credential_hint}；也可显式配置 api_style: 7/8 跳过探测"
    )


def probe_es_server_major(
    hosts: list[str] | str,
    *,
    ssl: Any = None,
    transport: Any = None,
    auth: tuple[str, str] | str | None = None,
) -> int:
    """按序探测各 host 的 ``GET /``，取首个可用节点的大版本（不依赖 ES 客户端库）。

    任何 elasticsearch-py 客户端都有 product check 偏倚（8.x 对 7.10 直接
    拒绝），探测必须用独立 HTTP 请求。``auth`` 接受 basic 凭据
    ``("user", "pass")`` 或 api_key 字符串（``"id:key"`` 形态），供启用
    x-pack 安全的集群通过探测；凭据被拒（401/403）立即报错并提示改用显式
    ``api_style`` 跳过探测（凭据问题对所有节点一致，不再轮询）。连接失败
    按序尝试下一个 host，全部失败才报错——与 elasticsearch-py 客户端的
    多 host 轮询语义对齐。``transport`` 仅供单测注入 ``httpx.MockTransport``，
    生产调用不传。
    """
    try:
        import httpx
    except ImportError as exc:
        raise BackendError(
            "api_style auto 探测需要 httpx（deploy 依赖已含；或 pip install httpx），"
            "也可显式配置 api_style: 7/8 跳过探测"
        ) from exc

    host_list = (
        list(hosts)
        if isinstance(hosts, (list, tuple))
        else [h.strip() for h in str(hosts).split(",") if h.strip()]
    )
    if not host_list:
        raise BackendError("api_style auto 探测缺少可用的 ES hosts")
    verify: Any = bool(ssl is not None and getattr(ssl, "verify", False))
    ca_cert = getattr(ssl, "ca_cert", None) if ssl is not None else None
    if verify and ca_cert:
        verify = ca_cert
    basic_auth: tuple[str, str] | None = None
    headers: dict[str, str] = {}
    if isinstance(auth, tuple):
        basic_auth = auth
    elif auth:
        # ES 的 api_key 认证头是 ``Authorization: ApiKey <token>``（与
        # elasticsearch-py 客户端 ``_get_api_key_header_val`` 同构）：字符串
        # 形态约定已是 base64 token、原样透传——不额外编码、不用自定义头。
        headers["Authorization"] = f"ApiKey {auth}"
    has_credentials = basic_auth is not None or bool(headers)
    failures: list[str] = []
    with wrap_backend("elasticsearch version probe"):
        for host in host_list:
            url = str(host).strip().rstrip("/") + "/"
            try:
                with httpx.Client(
                    verify=verify,
                    timeout=_PROBE_TIMEOUT_SECONDS,
                    transport=transport,
                    auth=basic_auth,
                ) as http:
                    response = http.get(url, headers=headers or None)
                    if response.status_code in (401, 403):
                        raise _unauthorized_probe_error(
                            url, response.status_code, has_credentials
                        )
                    response.raise_for_status()
                    payload = response.json()
            except BackendError:
                raise
            except Exception as exc:
                failures.append(f"{url}: {exc}")
                continue
            version = payload.get("version") or {} if isinstance(payload, dict) else {}
            major = _parse_major(version.get("number"))
            if major is not None:
                return major
            failures.append(f"{url}: 响应缺少可解析的 version.number")
    raise BackendError(
        "无法探测 ES 服务端版本（已按序尝试全部 hosts）："
        + "；".join(failures)
        + "。请核对 hosts 可达性，或显式配置 api_style: 7/8 跳过探测"
    )


def resolve_api_style(
    config_value: Any,
    *,
    hosts: list[str] | str,
    ssl: Any = None,
    auth: tuple[str, str] | str | None = None,
    backend: str = "elasticsearch",
) -> str:
    """api_style 配置 → ``"7"`` | ``"8"``；缺省 ``"8"``，``auto`` 才探测服务端。

    缺省走 ``"8"``（不探测、装配零网络依赖）——存量 8.x 用户不配置时行为与
    本特性之前完全一致，不引入"装配期 ES 必须可达"的新启动约束；连接 7.10.x
    集群需显式配置 ``api_style: "7"`` 或 ``"auto"``（7.10 用户本就需要显式安装
    7.17 客户端，配置不构成额外门槛）。``auto`` 探测失败抛 ``BackendError``，
    不静默选默认；探测到大版本小于 7（ES 6.x / OpenSearch 等兼容服务）同样
    显式报错，不静默路由。``auth`` 为探测请求携带的凭据（basic tuple 或
    api_key 字符串），供启用安全的集群通过探测。非法取值抛 ``ValidationError``。
    """
    style = str(config_value if config_value is not None else "").strip().lower()
    if style in {"7", "8"}:
        logger.info("%s: api_style 显式声明为 %s（跳过服务端探测）", backend, style)
        return style
    if style == "auto":
        major = probe_es_server_major(hosts, ssl=ssl, auth=auth)
        if major < 7:
            raise BackendError(
                f"{backend}: api_style auto 探测到 Elasticsearch 服务端大版本 "
                f"{major}，本特性支持 7.10.x ~ 8.x（ES 6.x 与 OpenSearch 等"
                "兼容服务不受支持）；请核对集群版本或显式配置 api_style: 7/8"
            )
        resolved = "7" if major < 8 else "8"
        logger.info(
            "%s: api_style auto 探测到服务端大版本 %s → 走 %s 路径", backend, major, resolved
        )
        return resolved
    if style:
        raise ValidationError(
            f"{backend}: 无效的 api_style 取值 {config_value!r}（可选 auto | 7 | 8）"
        )
    # 缺省（None/空串）默认 "8"：不探测、装配零网络依赖。
    logger.info("%s: api_style 未配置，默认走 8 路径（不探测；7.10.x 集群请显式配置）", backend)
    return "8"


def build_es_client(
    hosts: list[str] | str,
    *,
    style: str,
    auth: dict[str, Any],
    options: dict[str, Any],
    backend: str = "elasticsearch",
) -> Any:
    """按风格构造 ES 客户端：``8`` 官方直连，``7`` 包 ``Es7Client`` 适配层。

    认证参数按版本翻译：7.x 用 ``http_auth``，8.x 用 ``basic_auth``；
    ``api_key`` 字符串形态两版同形直接透传。其余 options（request_timeout /
    ca_certs / verify_certs 等）两版参数名一致，原样透传。
    """
    try:
        from elasticsearch import Elasticsearch
    except ImportError as exc:
        raise BackendError(
            f"{backend}: elasticsearch client not installed (pip install elasticsearch)"
        ) from exc
    opts = dict(options)
    if auth.get("api_key"):
        opts["api_key"] = auth["api_key"]
    elif auth.get("username"):
        if style == "7":
            opts["http_auth"] = (auth["username"], auth["password"])
        else:
            opts["basic_auth"] = (auth["username"], auth["password"])
    client = Elasticsearch(hosts, **opts)
    if style == "7":
        logger.info("%s: elasticsearch-py 7.x 客户端经 Es7Client 适配装配", backend)
        return Es7Client(client)
    return client


class _Es7Indices:
    """indices 命名空间的 7.x 翻译：create / put_mapping 进 body，其余透传。"""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def exists(self, *, index: str) -> bool:
        return self._inner.exists(index=index)

    def refresh(self, *, index: str) -> dict[str, Any]:
        return self._inner.refresh(index=index)

    def delete(
        self, *, index: str, ignore_unavailable: bool | None = None
    ) -> dict[str, Any]:
        return self._inner.delete(index=index, ignore_unavailable=ignore_unavailable)

    def get_mapping(self, *, index: str) -> dict[str, Any]:
        return self._inner.get_mapping(index=index)

    def get_settings(self, *, index: str) -> dict[str, Any]:
        return self._inner.get_settings(index=index)

    def analyze(self, *, index: str, field: str, text: str) -> dict[str, Any]:
        # 7.x 的 analyze 不接受 field/text 顶层参数（8.x 才提升），须进 body。
        return self._inner.analyze(index=index, body={"field": field, "text": text})

    def create(
        self,
        *,
        index: str,
        mappings: dict[str, Any] | None = None,
        settings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if mappings is not None:
            body["mappings"] = mappings
        if settings is not None:
            body["settings"] = settings
        return self._inner.create(index=index, body=body)

    def put_mapping(self, *, index: str, properties: dict[str, Any]) -> dict[str, Any]:
        return self._inner.put_mapping(index=index, body={"properties": properties})


class Es7Client:
    """elasticsearch-py 7.x 的 8.x 签名适配层（F11 D1/D4）。

    7.x 与 8.x 客户端互斥，Store 业务代码保持单份；本类对外暴露与 8.x 客户端
    相同的方法签名（``source`` / ``_source`` 两种参数名归一到 body 的
    ``_source``），内部翻译为 7.x 的 body 风格调用。``bulk`` 自行把操作列表
    组装为 NDJSON 字符串——7.x 客户端对 list body 的序列化行为跨补丁版本
    不一致，显式字符串完全确定。REST 协议本身两端一致，``indices`` 与
    ``ping`` 中无签名差异的方法直接转发。
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    @property
    def indices(self) -> _Es7Indices:
        return _Es7Indices(self._client.indices)

    def ping(self) -> bool:
        return self._client.ping()

    # --------------------------------------------------------------- 请求翻译
    def search(
        self,
        *,
        index: str,
        query: dict[str, Any] | None = None,
        size: int | None = None,
        source: list[str] | bool | None = None,
        _source: list[str] | bool | None = None,
        from_: int | None = None,
        track_total_hits: bool | None = None,
        sort: list[str] | None = None,
        routing: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if query is not None:
            body["query"] = query
        if size is not None:
            body["size"] = size
        merged_source = _source if _source is not None else source
        if merged_source is not None:
            body["_source"] = merged_source
        if from_ is not None:
            body["from"] = from_
        if track_total_hits is not None:
            body["track_total_hits"] = track_total_hits
        if sort is not None:
            body["sort"] = sort
        return self._client.search(index=index, body=body, routing=routing)

    def mget(
        self,
        *,
        index: str | None = None,
        ids: list[str] | None = None,
        source: list[str] | bool | None = None,
        _source: list[str] | bool | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if ids is not None:
            body["ids"] = ids
        kwargs: dict[str, Any] = {}
        merged_source = _source if _source is not None else source
        if merged_source is not None:
            # 7.10 的 _mget body 只认 docs/ids（顶层 _source 会 parsing_exception），
            # 布尔关断走 query 参数 _source，字段列表走 query 参数 _source_includes。
            if isinstance(merged_source, bool):
                kwargs["_source"] = merged_source
            else:
                kwargs["_source_includes"] = list(merged_source)
        return self._client.mget(index=index, body=body, **kwargs)

    def bulk(
        self,
        *,
        operations: list[dict[str, Any]] | None = None,
        body: list[dict[str, Any]] | str | None = None,
        refresh: str | None = None,
        routing: str | None = None,
    ) -> dict[str, Any]:
        ops = operations if operations is not None else body
        if ops is None:
            raise ValidationError("bulk 需要 operations（或 body）操作列表")
        ndjson = "".join(f"{json.dumps(op)}\n" for op in ops)
        return self._client.bulk(body=ndjson, refresh=refresh, routing=routing)
