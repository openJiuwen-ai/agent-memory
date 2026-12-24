# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""跨层共用的小工具：配置值归一、TLS 配置读取与校验、scope 命名空间渲染、异常归一。

出站客户端（LLM / Embedder / Reranker）连的是 HTTP API，与 storage 连托管实例的
情形不同：公网端点由公共 CA 签发，系统 CA 即可校验；私有部署多为自签，须显式给出
CA 路径。故 ``ssl_verify=true`` 时**不强制**要求证书——缺证书回落系统 CA，而
storage 侧缺证书直接报错（云厂商一律私有 CA，缺证书必然失败）。两处矩阵的差异见
docs/features/common/F05-model-service-ssl.md。

``SCOPE_DIMS`` / ``scope_segments`` / ``scope_namespace`` / ``scope_path_parts`` /
``scope_namespace_key`` / ``wrap_backend`` / ``read_ssl_config`` /
``reject_url_tls_params`` 原在 ``storage/_support.py``，因 ``common`` 不能反向依赖
``storage`` 而下沉至此（``common/lock`` 与各存储后端共用）；``storage/_support.py``
继续再导出，原有 import 路径不变。
"""

from __future__ import annotations

import hashlib
import math
import os
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, NamedTuple
from urllib.parse import SplitResult, parse_qs, urlparse, urlsplit

from jiuwen_memory.common.errors import AgentMemoryError, BackendError, ValidationError
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.common.type_def.scope import SCOPE_DIMS

logger = get_logger(__name__)

DEFAULT_OUTBOUND_TIMEOUT_SECONDS = 300.0
OUTBOUND_CONNECT_TIMEOUT_SECONDS = 5.0
DEFAULT_OUTBOUND_MAX_RETRIES = 0


def parse_model_url(value: str) -> SplitResult | None:
    """校验模型服务基址，先拒绝 urlsplit 会静默移除的空白和控制字符。"""
    if not isinstance(value, str) or any(
        ch.isspace() or not ch.isprintable() or ch in "\\?#" for ch in value
    ):
        return None
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        return None
    if url.scheme not in {"http", "https"} or not url.hostname or url.username is not None:
        return None
    if port == 0 or url.netloc.endswith(":"):
        return None
    return url


def fits_finite_float(value: object) -> bool:
    """Accept numeric configuration that can be used in floating-point calculations."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def as_bool(value: Any, *, default: bool) -> bool:
    """把配置值归一为布尔。

    配置经 ``${VAR:-false}`` 展开后是**字符串** ``"false"``，直接 ``if`` 判定为真，
    故必须显式归一。``None`` 表示未配置，取 ``default``。
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return bool(value)


class SslConfig(NamedTuple):
    """``ssl_verify`` 开关与 ``ssl_ca_cert`` 证书路径的读取结果。

    storage 侧从组件 ``params`` 读、出站客户端从全局配置按 ``<prefix>_`` 前缀读，
    结构一致，故共用本类型。
    """

    verify: bool
    ca_cert: str | None


class OutboundCallPolicy(NamedTuple):
    """出站客户端的有限等待策略。

    ``timeout`` 是单次请求的完整等待上限（秒）；``max_retries`` 是客户端库在本次
    调用内的自动重试次数。默认不重试，避免一次挂死读被 SDK 放大成多次长时间等待。
    """

    timeout: float
    max_retries: int


def read_outbound_call_policy(
    config: Any,
    prefix: str,
    *,
    default_timeout: float = DEFAULT_OUTBOUND_TIMEOUT_SECONDS,
    default_max_retries: int = DEFAULT_OUTBOUND_MAX_RETRIES,
) -> OutboundCallPolicy:
    """读取 ``<prefix>_timeout`` / ``<prefix>_max_retries`` 并做装配期校验。

    未配置时使用 300 秒和 0 次重试：既有部署从 SDK 的 600 秒隐式等待收敛为有限
    等待，慢模型必须显式声明自己的上限。``${VAR}`` 展开后的数字字符串也要能读。
    """
    raw_timeout = config.get(f"{prefix}_timeout", default_timeout)
    if isinstance(raw_timeout, bool):
        raise ValidationError(f"{prefix}_timeout must be a positive number; got {raw_timeout!r}")
    try:
        timeout = float(raw_timeout)
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            f"{prefix}_timeout must be a positive number; got {raw_timeout!r}"
        ) from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValidationError(
            f"{prefix}_timeout must be a finite positive number; got {raw_timeout!r}"
        )

    raw_retries = config.get(f"{prefix}_max_retries", default_max_retries)

    if isinstance(raw_retries, bool):
        raise ValidationError(
            f"{prefix}_max_retries must be a non-negative integer; got {raw_retries!r}"
        )
    try:
        retries_value = float(raw_retries)
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            f"{prefix}_max_retries must be a non-negative integer; got {raw_retries!r}"
        ) from exc
    if not math.isfinite(retries_value) or not retries_value.is_integer() or retries_value < 0:
        raise ValidationError(
            f"{prefix}_max_retries must be a non-negative integer; got {raw_retries!r}"
        )

    return OutboundCallPolicy(timeout=timeout, max_retries=int(retries_value))


def build_ssl_config(verify: Any, ca_cert: Any) -> SslConfig:
    """把两个原始配置值归一为 :class:`SslConfig`。

    两处取值方式不同（storage 走 ``Factory.cfg_get``、出站客户端走带前缀的
    ``config.get``），但归一规则一致：``${VAR:-false}`` 展开是字符串须过 ``as_bool``，
    ``${VAR:-}`` 展开是空串须归一为 ``None`` 而非空路径。
    """
    return SslConfig(
        verify=as_bool(verify, default=False),
        ca_cert=(ca_cert or "").strip() or None,
    )


def read_outbound_ssl(config: Any, prefix: str) -> SslConfig:
    """读某个出站客户端的 SSL 配置（全局命名空间下的 ``<prefix>_ssl_*``）。

    默认关闭：不配置时完全不干预客户端，行为与引入本参数前一致——``http://`` 明文
    直连（开发自测），``https://`` 仍走 SDK 默认的公共 CA 校验。开启后才接管信任锚。
    """
    return build_ssl_config(config.get(f"{prefix}_ssl_verify"), config.get(f"{prefix}_ssl_ca_cert"))


def require_tls_scheme(
    value: Any,
    *,
    expected: str,
    component: str,
    param: str,
    allow_empty: bool = False,
) -> None:
    """校验连接串已声明 TLS scheme，否则装配阶段报错。

    加密开关只存在于 scheme——若此处放行，证书参数会被传入却不生效，连接以明文建立
    而调用方以为已加密。静默失败比报错危险，故拦在装配期。（实测：redis-py 的
    ``ssl=True`` 不生效、仅 ``rediss://`` 会切到 SSLConnection；elasticsearch-py 8.x
    已移除 ``use_ssl``。）

    ``value`` 可为单个地址或地址列表（elasticsearch 的 ``hosts`` 支持多节点），列表
    逐个校验——整体转字符串会把合法的多节点配置一并判错。``allow_empty`` 供出站
    客户端使用：``base_url`` 未配置时回落 SDK 内置端点，官方 API 均为 https。
    """
    candidates = value if isinstance(value, (list, tuple)) else [value]
    for item in candidates:
        text = str(item or "").strip()
        if not text and allow_empty:
            continue
        if not text.startswith(f"{expected}://"):
            raise ValidationError(
                f"{component} has ssl_verify=true; {param} must use {expected}:// "
                f"scheme (current value {item!r})"
            )


def require_https(base_url: Any, *, component: str, param: str) -> None:
    """出站客户端的 scheme 校验：``base_url`` 必须是 https（未配置时放行）。"""
    require_tls_scheme(
        base_url,
        expected="https",
        component=component,
        param=f"{param}_base_url",
        allow_empty=True,
    )


def require_ca_file(ca_cert: str | None, *, component: str, param: str) -> None:
    """校验证书文件存在，否则装配阶段报错。

    httpx 在构造客户端时立即加载证书，路径写错只会抛出不带上下文的
    ``FileNotFoundError``；容器内路径与宿主机路径写混是常见配置错误，故在此
    先行拦截并指明是哪个组件的哪个参数。
    """
    if not ca_cert:
        return
    if not os.path.isfile(ca_cert):
        raise ValidationError(
            f"{component} 的 {param}_ssl_ca_cert 指向的文件不存在：{ca_cert}"
            f"（容器部署时须为容器内路径，并确认已挂载）"
        )


def outbound_verify(ca_cert: str | None) -> bool | str:
    """把 CA 证书路径翻译成 httpx/requests 的 ``verify`` 取值。

    有证书用路径覆盖信任锚，没有则 ``True`` 走系统 CA——公网端点由公共 CA 签发，
    这是正常状态，不视作配置缺失。入参接受原始配置值（可能是未归一的空串）。
    """
    return (ca_cert or "").strip() or True


def gateway_verify(config: Any, prefix: str, *, component: str) -> bool | str:
    """限定在显式支持受控测试的网关实例。全局 SSL 参数仍只控制 CA。"""
    skip = config.params.get("skip_tls_verify", False)
    if not isinstance(skip, bool):
        raise ValidationError("skip_tls_verify must be a YAML boolean")
    tls = read_outbound_ssl(config, prefix)
    if skip:
        address = config.get(f"{prefix}_base_url")
        if not isinstance(address, str) or not address.lower().startswith("https://"):
            raise ValidationError(f"skip_tls_verify requires an explicit HTTPS {prefix}_base_url")
        if tls.ca_cert:
            raise ValidationError(f"skip_tls_verify conflicts with {prefix}_ssl_ca_cert")
        warnings.warn(
            f"{component} skip_tls_verify=true disables certificate and hostname verification. "
            "Use only in a controlled test environment.",
            RuntimeWarning,
            stacklevel=2,
        )
        return False
    if tls.verify:
        require_ca_file(tls.ca_cert, component=component, param=prefix)
    return outbound_verify(tls.ca_cert if tls.verify else None)


def resolve_model_source(model_name_or_path: str, *, component: str) -> str:
    """Resolve a model path or repo id to a local directory without downloading."""
    if os.path.isdir(model_name_or_path):
        return model_name_or_path

    try:
        from huggingface_hub import snapshot_download
    except ImportError as exc:
        raise BackendError(
            f"{component}: resolving HuggingFace cache requires huggingface_hub. "
            "Install it with: pip install huggingface_hub"
        ) from exc

    try:
        return str(snapshot_download(repo_id=model_name_or_path, local_files_only=True))
    except Exception as exc:
        raise BackendError(
            f"{component}: model {model_name_or_path} is not available locally. "
            "Ensure the HuggingFace cache is complete or provide a local model directory."
        ) from exc


def resolve_effective_fp16(use_fp16: bool, *, component: str) -> bool:
    """无 CUDA 时将 ``use_fp16=True`` 强制降级为 fp32。

    fp16 是 CUDA tensor 优化，CPU-only 运行时（如 ``python:3.11-slim`` 容器）下
    ``FlagEmbedding`` 的设备转移逻辑（torch>=2.x meta device）会令权重停留在 meta
    占位状态，推理时报 ``Cannot copy out of meta tensor; no data!``，或触发 CPU
    Half 算子不兼容。无 CUDA 时无视配置强制降级 fp32。
    """
    if not use_fp16:
        return False
    try:
        import torch

        cuda_available = bool(torch.cuda.is_available())
    except Exception:  # noqa: BLE001
        cuda_available = False
    if not cuda_available:
        logger.warning(
            "%s: use_fp16=true ignored on CPU-only runtime "
            "(would trigger meta-tensor error); falling back to fp32.",
            component,
        )
        return False
    return True


def read_ssl_config(config: Any, *, backend: str) -> SslConfig:
    """读本组件 ``params`` 下的 ``ssl_verify`` / ``ssl_ca_cert``。

    ``ssl_verify`` 只管**是否校验服务端证书**，不负责开启加密——加密开关落在连接串
    上（``rediss://`` / ``https://`` / ``sslmode=``），各后端形式不同，见各 builder。

    默认关闭：不配置时行为与引入本参数前完全一致，现有明文部署不受影响。开启但未给
    证书即在**装配阶段**报错——云厂商多为自签 CA，缺证书时客户端会拿系统 CA 去校验并
    失败，那个报错指向证书链、看不出是配置漏项，故在此提前拦截。

    这是与出站 HTTP 客户端（:func:`read_outbound_ssl`）的唯一矩阵差异：后者缺证书
    回落系统 CA 而非报错。
    """
    ssl = build_ssl_config(
        Factory.cfg_get(config, "ssl_verify"), Factory.cfg_get(config, "ssl_ca_cert")
    )
    if ssl.verify and not ssl.ca_cert:
        raise ValidationError(f"{backend} 配置了 ssl_verify=true，必须同时提供 params.ssl_ca_cert")
    return ssl


def reject_url_tls_params(value: Any, *, backend: str, param: str) -> None:
    """``ssl_verify`` 为真时，连接串不得自带 ``ssl_*`` 查询参数。

    redis-py 的 ``from_url`` 让 URL query **覆盖** kwargs（实测），故连接串里的
    ``?ssl_cert_reqs=none`` / ``?ssl_check_hostname=false`` 会静默关掉校验，而配置
    仍声称 ssl_verify=true——调用方以为受保护、实际未校验对端身份，比明文更危险。
    显式回传 ``ssl_cert_reqs="required"`` 也压不住（同样被 URL 覆盖），只能拒绝。

    ``ssl_verify=false`` 时不调用本函数：那是把 TLS 完全交给连接串自理的逃生舱。
    """
    candidates = value if isinstance(value, (list, tuple)) else [value]
    for item in candidates:
        query = urlparse(str(item)).query
        conflicts = sorted(key for key in parse_qs(query) if key.startswith("ssl_"))
        if conflicts:
            raise ValidationError(
                f"{backend} 配置了 ssl_verify=true，params.{param} 不得再带 TLS 查询参数 "
                f"{conflicts}——URL 参数会覆盖此处设置并可能关闭校验；"
                f"请改用 ssl_verify / ssl_ca_cert，或置 ssl_verify=false 由 URL 全权负责"
            )


# -- scope 命名空间与后端异常归一 ------------------------------------------------ #


#: scope 命名空间版本。段渲染规则再变必须换版本：旧数据落在旧命名空间分量之下，
#: 新代码既不读取也不枚举，避免可逆转义把历史键解释成另一个 scope（issue #374 检视）。
#:
#: token 里的 ``/`` 是隔离的一部分，不是装饰：旧编码把五段里的 ``/`` 一律替换成 ``_``，
#: 故任何合法历史键的第一段都不含 ``/``。只用 ``v2`` 时 ``org="v2"`` 的历史键恰好长成
#: ``v2:<space>:...``，``scopes()`` 会把旧数据算到别的 scope 头上、新版本点读也可能命中
#: 旧键；带 ``/`` 后新旧键空间结构上不相交。
SCOPE_NAMESPACE_VERSION = "v2/"

_SCOPE_ESCAPES = str.maketrans({"%": "%25", "/": "%2F", ":": "%3A"})
_SCOPE_ESCAPE_MAX_WIDTH = max(len(item) for item in _SCOPE_ESCAPES.values())


def _scope_segment(dim: str, value: str) -> str:
    """渲染单个 scope 维度为命名空间分量；取值到段必须单射，不安全的取值一律拒绝。

    段直接拼进 KV key / FS 路径 / 图 namespace。``%`` / ``/`` / ``:`` 做可逆转义：把
    ``/``、``:`` 换成 ``_`` 会让 ``a/b`` 与 ``a_b`` 落到同一目录，跨 space 甚至跨 org
    共用物理路径（issue #374）。空维度占 ``_``，故真实取值 ``_`` 被拒绝。

    其余取值原样输出，但会被路径规则折叠的取值拒绝而非转义：``.`` / ``..`` 会被
    ``Path.resolve`` 折掉，反斜杠与 NUL 在 Windows 上按路径处理，首尾空白与尾随点在 Windows
    建目录时被剥掉——都会让两个不同的 scope 折叠成同一目录或越出 FS root。
    """
    segment = (value or "_").translate(_SCOPE_ESCAPES)
    # ``.`` / ``..`` 自身以点结尾，已被尾随点判据覆盖，不单列
    if (
        segment != segment.strip().rstrip(".")
        or value == "_"  # 与空维度占位 ``_`` 冲突
        or any(char in segment for char in ("\\", "\x00"))
    ):
        raise ValidationError(f"invalid scope segment {dim}={value!r}")
    return segment


def decode_scope_segment(segment: str) -> str:
    """``_scope_segment`` 的逆：把段还原成维度取值（占位 ``_`` 还原为空维度）。"""
    if segment == "_":
        return ""
    for escaped, raw in (("%2F", "/"), ("%3A", ":"), ("%25", "%")):
        segment = segment.replace(escaped, raw)
    return segment


def scope_segments(scope: Scope) -> list[str]:
    """把 scope 渲染为定长五段（空维度用 ``_`` 占位），供 kv/fs/lock 做命名空间隔离。

    定长且占位可避免不同 scope 折叠到同一命名空间（如 ``org`` 空与 ``user`` 空
    错位拼接）；各段单射（分隔符可逆转义，见 ``_scope_segment``），路径不安全的取值抛
    ``ValidationError``。
    """
    return [_scope_segment(dim, getattr(scope, dim)) for dim in SCOPE_DIMS]


def scope_namespace(scope: Scope) -> str:
    """拼接型后端（KV / 全文 / 向量 / 锁）的物理命名空间前缀：版本分量 + 定长五段。

    版本分量让新编码与历史有损编码落在互不相交的前缀下：升级后旧键既读不到，也不会被
    ``scopes()`` 枚举成错误归属（issue #374 检视）。
    """
    return f"{SCOPE_NAMESPACE_VERSION}:{':'.join(scope_segments(scope))}"


def scope_namespace_max_length(scope_field_max_length: int) -> int:
    """``scope_namespace`` 在每维取值不超上限时的最长输出：按最坏转义膨胀计算。

    转义把单个 ``%`` / ``/`` / ``:`` 变成 3 个字符，五段各按
    ``_SCOPE_ESCAPE_MAX_WIDTH × scope_field_max_length`` 预留，再加版本分量、冒号分隔与
    首个分隔符。建 VARCHAR 主键上限的后端必须按此预算，不能沿用旧编码的线性长度。
    """
    segment_len = max(1, _SCOPE_ESCAPE_MAX_WIDTH * scope_field_max_length)
    return (
        len(SCOPE_NAMESPACE_VERSION)
        + 1
        + len(SCOPE_DIMS) * segment_len
        + len(SCOPE_DIMS)
        - 1
    )


def scope_namespace_logical_id(physical_id: str) -> str:
    """``scope_namespace`` 的逆：剥离版本分量与五段 scope，还原逻辑 ID。

    ``:`` 可在逻辑 ID 内出现，故按已知段数切分而非取最后一段。旧有损编码的物理 ID
    （无版本分量，仍是五段 scope + 逻辑 ID）也能还原——这里只解释形状，不据此把记录算进
    当前版本；新旧版本由各后端的查询侧版本过滤隔离。认不出的形状原样返回，猜一个只会把
    记录算到别的 scope 头上。
    """
    prefix = f"{SCOPE_NAMESPACE_VERSION}:"
    if physical_id.startswith(prefix):
        parts = physical_id[len(prefix):].split(":", len(SCOPE_DIMS))
        return parts[-1] if len(parts) == len(SCOPE_DIMS) + 1 else physical_id
    if "/" in physical_id.split(":", 1)[0]:
        # 其他版本前缀（含 ``/``）与摘要型 ID 都不属于旧有损编码。
        return physical_id
    parts = physical_id.split(":", len(SCOPE_DIMS))
    return parts[-1] if len(parts) == len(SCOPE_DIMS) + 1 else physical_id


def scope_path_parts(scope: Scope) -> tuple[str, ...]:
    """路径型后端（本地 FS）的命名空间分量：版本目录 + 完整 scope 的 SHA-256 摘要。

    大小写不敏感的文件系统（Windows / macOS 默认）会把 ``Acme`` 与 ``acme`` 折成同一
    目录，Unicode 归一也会让不同码点同形折叠，段校验管不到这一点。只截取段前缀再拼
    8 位十六进制指纹时，截断前缀相同的不同 scope 仅靠 32 位指纹区分，可被构造碰撞并
    共用目录。这里改为对 :func:`scope_namespace`（版本 + 单射五段）取完整 SHA-256，
    目录名恒为 64 位十六进制（64 字节），既不截断也不依赖短指纹。代价是目录名不可反解，
    排障时需从逻辑 scope 重算摘要。
    """
    digest = hashlib.sha256(
        scope_namespace(scope).encode("utf-8", "surrogatepass")
    ).hexdigest()
    return (SCOPE_NAMESPACE_VERSION.removesuffix("/"), digest)


def scope_namespace_key(scope: Scope) -> str:
    """图 / 融合后端的整组命名空间：按段长前缀拼接 :func:`scope_path_parts`。

    分量来自完整 scope 摘要，不同 scope 的差异不会因短指纹截断而丢失；段长前缀进一步
    让拼接可无歧义解析（``"_".join`` 会让 ``(org="a_b", space="c")`` 与
    ``(org="a", space="b_c")`` 拼出同一个 namespace 并复用同一图实例）。
    """
    return "".join(f"{len(part)}-{part}" for part in scope_path_parts(scope))


@contextmanager
def wrap_backend(action: str) -> Iterator[None]:
    """把后端 I/O 中的非预期异常归一为 :class:`~common.errors.BackendError`。

    本系统的业务异常（``ConflictError`` / ``NotFoundError`` 等，均为
    :class:`~common.errors.AgentMemoryError` 子类）原样透传——它们是接口契约的一部分，
    由实现按语义主动抛出；其余一切（网络、IO、客户端库内部错误、依赖缺失等）
    统一包成 ``BackendError``，让调用方跨后端用同一套捕获。
    """
    try:
        yield
    except AgentMemoryError:
        raise
    except Exception as exc:  # 适配层刻意兜底所有后端异常
        raise BackendError(f"{action}: {exc}") from exc
