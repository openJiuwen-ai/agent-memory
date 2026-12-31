# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""跨层共用异常类型：接口错误契约的一部分（横切，所有层共享）。

各层接口的 docstring 以「报冲突 / 报缺失 / 不存在时抛出异常 / 报错拒绝」
描述失败语义，这些语义统一由本模块的异常承载：调用方可**跨后端、跨层**
用同一套异常捕获，而不依赖任何具体实现自带的异常（如某向量库的报错）。
异常即接口的一部分——实现负责抛出对应类型，调用方据类型分流处理。

层级：所有异常继承 :class:`AgentMemoryError`（命名避开 Python 内置的
``MemoryError``），调用方可用它一把兜底；各子类对应一类可区分处理的失败。
"""

from __future__ import annotations

import re
from collections.abc import Iterable

_ERROR_CREDENTIAL_RE = re.compile(r"//[^:/@\s]*:[^@\s]+@")
_ERROR_AUTH_HEADER_RE = re.compile(
    r"(?i)(\bauthorization\b['\"]?\s*[:=]\s*['\"]?(?:bearer|basic)\s+)[^'\",\s;&]+"
)
_ERROR_AUTH_VALUE_RE = re.compile(
    r"(?i)(\bauthorization\b['\"]?\s*[:=]\s*['\"]?)(?!(?:bearer|basic)\s+)[^'\",\s;&]+"
)
_ERROR_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|token|api[\s_-]?key|secret)\b(?:\\?['\"])?"
    r"(?:\s+\w+){0,3}\s*[:=]\s*[^,;&]+"
)
_ERROR_CREDENTIAL_VALUE_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    r"sk-[A-Za-z0-9_-]{8,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r"|xox[baprs]-[0-9A-Za-z-]{10,}"
    r"|gsk_[A-Za-z0-9]{16,}"
    r"|hf_[A-Za-z0-9]{16,}"
    r"|eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r")(?![A-Za-z0-9_-])"
)


def _sanitize_error_text(text: str, *, limit: int) -> str:
    text = " ".join(text.split())
    text = _ERROR_CREDENTIAL_RE.sub("//<redacted>:<redacted>@", text)
    text = _ERROR_AUTH_HEADER_RE.sub(lambda match: f"{match.group(1)}<redacted>", text)
    text = _ERROR_AUTH_VALUE_RE.sub(lambda match: f"{match.group(1)}<redacted>", text)
    text = _ERROR_SECRET_RE.sub(lambda match: f"{match.group(1)}=<redacted>", text)
    text = _ERROR_CREDENTIAL_VALUE_RE.sub("<redacted>", text)
    return text[:limit]


def safe_error_message(exc: Exception, *, limit: int = 200) -> str:
    """规范化并脱敏可进入日志或结构化错误的异常文本。"""
    return _sanitize_error_text(str(exc), limit=limit)


_PROVIDER_CODE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,47}")
_PROVIDER_ECHO_WINDOW = 8
_PROVIDER_ECHO_TOKEN_RE = re.compile(r"[a-z0-9_]{4,}", re.IGNORECASE)
_PROVIDER_ECHO_CJK_RUN_RE = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]+"
)
_PROVIDER_ECHO_CJK_WINDOW = 4
_PROVIDER_ECHO_SEPARATOR_RE = re.compile(r"[\s._-]+")


def _normalized_error_fragment(value: str) -> str:
    return " ".join(value.split()).casefold()


def _cjk_windows(normalized_text: str) -> set[str]:
    windows: set[str] = set()
    for run in _PROVIDER_ECHO_CJK_RUN_RE.findall(normalized_text):
        windows.update(
            run[index:index + _PROVIDER_ECHO_CJK_WINDOW]
            for index in range(len(run) - _PROVIDER_ECHO_CJK_WINDOW + 1)
        )
    return windows


def _mask_echoed_tokens(reason: str, request_tokens: set[str]) -> str:
    def replace(match: re.Match[str]) -> str:
        token = match.group(0)
        return "<redacted>" if token.casefold() in request_tokens else token

    return _PROVIDER_ECHO_TOKEN_RE.sub(replace, reason)


def _filter_echoed_reason(reason: str, request_texts: Iterable[str]) -> str:
    """整段/连续片段复述请求正文时整段丢弃；仅词元重合时遮蔽命中词元并保留其余诊断。"""
    normalized_reason = _normalized_error_fragment(reason)
    if not normalized_reason:
        return ""
    normalized_texts = [
        _normalized_error_fragment(text) for text in request_texts
    ]
    normalized_texts = [text for text in normalized_texts if text]
    if any(normalized_reason in text for text in normalized_texts):
        return ""
    compact_reason = _PROVIDER_ECHO_SEPARATOR_RE.sub("", normalized_reason)
    if compact_reason and any(
        compact_reason in _PROVIDER_ECHO_SEPARATOR_RE.sub("", text)
        for text in normalized_texts
    ):
        return ""
    if any(
        len(text) < _PROVIDER_ECHO_WINDOW and text in normalized_reason
        for text in normalized_texts
    ):
        return ""
    windows = {
        normalized_reason[index:index + _PROVIDER_ECHO_WINDOW]
        for index in range(len(normalized_reason) - _PROVIDER_ECHO_WINDOW + 1)
    }
    windows = {window for window in windows if window.strip()}
    if any(window in text for text in normalized_texts for window in windows):
        return ""
    reason_cjk = _cjk_windows(normalized_reason)
    if reason_cjk and any(
        reason_cjk & _cjk_windows(text) for text in normalized_texts
    ):
        return ""
    request_tokens: set[str] = set()
    for text in normalized_texts:
        request_tokens.update(_PROVIDER_ECHO_TOKEN_RE.findall(text))
    return _mask_echoed_tokens(reason, request_tokens)


def _provider_error_identifier(
    value: object, request_texts: Iterable[str]
) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value)
    if _PROVIDER_CODE_RE.fullmatch(text) is None:
        return None
    if _ERROR_CREDENTIAL_VALUE_RE.search(text) is not None:
        return None
    return text if _filter_echoed_reason(text, request_texts) == text else None


def _provider_error_fields(payload: object) -> dict[str, object]:
    if not isinstance(payload, dict):
        return {}
    error = payload.get("error")
    if isinstance(error, dict):
        return error
    if isinstance(error, str) and "code" not in payload:
        return {**payload, "code": error}
    return payload


# 诊断类别只输出固定枚举；供应商自由文本只参与分类，不复制到日志。
# shortcut: 原因分类仅覆盖常见英文错误码与固定短语，未命中时回落状态码或 unknown，
# 出现已确认的新供应商错误文案时补充映射并同步契约与测试。
_OUTBOUND_SPECIFIC_DIAGNOSIS_PHRASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "model_not_found",
        (
            "model not found",
            "model does not exist",
            "model not exist",
            "no such model",
            "unknown model",
            "invalid model",
        ),
    ),
    (
        "quota_exceeded",
        (
            "quota exceeded",
            "exceeded your current quota",
            "insufficient quota",
            "insufficient balance",
            "balance insufficient",
        ),
    ),
    (
        "rate_limited",
        (
            "rate limit",
            "rate limited",
            "too many requests",
        ),
    ),
    (
        "auth_failed",
        (
            "invalid api key",
            "incorrect api key",
            "api key invalid",
            "authentication failed",
            "authentication error",
            "invalid authentication",
            "unauthorized",
        ),
    ),
)
_OUTBOUND_INVALID_REQUEST_PHRASES = (
    "invalid request",
    "invalid input",
    "invalid parameter",
    "invalid argument",
    "bad request",
)
_OUTBOUND_STATUS_DIAGNOSIS = {
    400: "invalid_request",
    401: "auth_failed",
    403: "auth_failed",
    422: "invalid_request",
    429: "rate_limited",
}


def safe_outbound_error(exc: BaseException, *, request_texts: Iterable[str] = ()) -> str:
    """压缩出站模型异常为可安全写入日志的受控诊断。

    输出异常类型、HTTP 状态码与固定枚举的诊断类别；响应中的 code/type/message/detail
    只用于选择诊断类别，绝不复制到输出。message/detail 参与分类前先过滤请求正文回显；
    code/type 仅通过格式与回显校验时附带输出。
    """
    type_name = type(exc).__name__
    response = getattr(exc, "response", None)
    status_code = getattr(exc, "status_code", None)
    if type(status_code) is not int:
        status_code = getattr(response, "status_code", None)
    if type(status_code) is not int or not 100 <= status_code <= 599:
        return type_name
    payload = getattr(exc, "body", None)
    if not isinstance(payload, dict) and response is not None:
        try:
            payload = response.json()
        except Exception:
            payload = None
    fields = _provider_error_fields(payload)
    request_texts = tuple(request_texts)
    normalized_fields: dict[str, str] = {}
    for name in ("code", "type", "message", "detail"):
        value = fields.get(name)
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            normalized_fields[name] = ""
            continue
        text = str(value)[:512]
        if name in ("message", "detail"):
            text = _filter_echoed_reason(text, request_texts)
        normalized_fields[name] = " ".join(
            re.sub(r"[^a-z0-9]+", " ", text.casefold()).split()
        )
    identifiers = f" {normalized_fields['code']} {normalized_fields['type']} "
    explanations = f" {normalized_fields['message']} {normalized_fields['detail']} "
    diagnosis = ""
    for source in (identifiers, explanations):
        for label, phrases in _OUTBOUND_SPECIFIC_DIAGNOSIS_PHRASES:
            if any(f" {phrase} " in source for phrase in phrases):
                diagnosis = label
                break
        if diagnosis:
            break
    if not diagnosis and any(
        f" {phrase} " in identifiers or f" {phrase} " in explanations
        for phrase in _OUTBOUND_INVALID_REQUEST_PHRASES
    ):
        diagnosis = "invalid_request"
    if not diagnosis:
        if status_code >= 500:
            diagnosis = "upstream_error"
        else:
            diagnosis = _OUTBOUND_STATUS_DIAGNOSIS.get(status_code, "unknown")
    parts = [type_name, f"HTTP {status_code}", f"diagnosis={diagnosis}"]
    code = _provider_error_identifier(fields.get("code"), request_texts)
    error_type = _provider_error_identifier(fields.get("type"), request_texts)
    if code is not None:
        parts.append(f"code={code}")
    if error_type is not None:
        parts.append(f"type={error_type}")
    return " ".join(parts)


class AgentMemoryError(Exception):
    """所有记忆系统异常的根类（便于调用方统一兜底）。"""


class NotFoundError(AgentMemoryError):
    """
    目标实体/记录/键不存在：对应各接口的「报缺失」「不存在时抛出异常」
    （get/update/inspect/trace 等点定位失败）。
    """

    def __init__(self, entity: str = "", key: str = "", message: str = "") -> None:
        self.entity = entity  # 实体类型：memory_unit / document / node / key ...
        self.key = key  # 缺失的 id / 键
        super().__init__(message or f"{entity or 'entity'} not found: {key!r}")


class ConflictError(AgentMemoryError):
    """目标已存在、与现有记录冲突：对应各 Store ``insert`` 的「id 已存在时报冲突」。"""

    def __init__(self, entity: str = "", key: str = "", message: str = "") -> None:
        self.entity = entity  # 实体类型
        self.key = key  # 冲突的 id / 键
        super().__init__(message or f"{entity or 'entity'} already exists: {key!r}")


class PermissionDeniedError(AgentMemoryError):
    """
    actor 无权对 target scope 执行该 action：API 层鉴权
    （``PermissionManager.check``）未通过时抛出。
    """

    def __init__(self, action: str = "", message: str = "") -> None:
        self.action = action  # 被拒的动作：read / write / update / delete / share ...
        super().__init__(message or f"permission denied: {action or 'action'}")


class ModelDisabled(PermissionDeniedError):
    """The managed host has disabled the model."""


class AutoExtractionDisabled(PermissionDeniedError):
    """The managed host has disabled automatic extraction."""


class AuthenticationError(AgentMemoryError):
    """
    凭据缺失、格式非法或校验不通过：认证能力（``jiuwen_memory/common/security/authentication/``）产出。

    与 :class:`PermissionDeniedError` 的区别是「不知道你是谁」（401）对
    「知道你是谁但不许做」（403）——两者必须可分，否则 HTTP 层无法映射
    正确状态码，调用方也无法区分「该带凭据」与「该申请授权」。

    对外错误消息一律笼统，不区分「主体不存在」与「凭据错误」：区分了就
    成为主体枚举的侧信道。具体原因写进审计事件的 ``detail``。
    """


class RateLimitedError(AgentMemoryError):
    """
    调用方超出速率、认证预算或 SDK 执行容量上限。

    与 :class:`AuthenticationError` 必须可分（429 对 401）：HTTP 入口限流发生在认证
    **之前**，此时还不知道凭据对不对——把它报成 401 会让「你被限流了」和
    「你的 key 错了」混在一起，运维排障时无法区分，客户端也不知道该重试
    还是该换凭据。

    SDK 共享池在执行队列满时也使用此异常，表示操作尚未准入、未执行，可以稍后重试；
    已准入操作的等待超时不属于本异常，不能据此推断操作未发生。

    对外消息同样笼统：不透露桶容量、剩余令牌、已计数的请求数——那些都能
    用来反推限流参数并贴着阈值发请求。
    """


class ValidationError(AgentMemoryError):
    """
    入参非法或不满足约束：如 ``DeleteSelector`` 未给任何条件、参数越界、
    向量维度与索引不一致等。
    """


class SpaceUnavailableError(ValidationError):
    """The requested space does not exist or is not active."""


class VideoAssemblyError(ValidationError):
    """A video component failed during startup, before any request was accepted."""


class MissingShardPlacementError(ValidationError):
    """写入目标没有生效的分片归属（记忆已删除或从未写入分片 KV）。

    单独成类，便于后台构建（如 ASSOCIATE）只跳过这一种可预期的数据缺失，
    不吞掉后端自身抛出的配置 / 数据 :class:`ValidationError`。
    """

    def __init__(self, node_ids: list[str] | None = None, message: str = "") -> None:
        self.node_ids = list(node_ids or [])
        super().__init__(
            message
            or f"no active shard placement for graph node(s) {self.node_ids[:5]}; "
            "the memory was never written to the sharded KV or has been deleted"
        )


class PolicyError(AgentMemoryError):
    """
    运行时策略操作被拒：键未知，或试图修改不可变配置
    （``admin_set`` / ``PolicyManager.set`` 的「不可变配置报错拒绝」）。
    """


class HealthCheckError(AgentMemoryError):
    """``health()`` 存活探测失败：底层后端/插件不可用或未就绪。"""


class LLMTimeoutError(AgentMemoryError):
    """LLM 调用超时。模型适配器不在本次调用内重试。

    LLM 契约的统一超时类型（见 common/llm/base.py 的 chat 契约）：各适配器
    必须把自家 SDK 的超时异常转换为本类型后抛出；构建层据此统一做"超时不
    重试"，不再感知具体 SDK 异常（BUG2026092802777：超时叠加重试 = N×timeout）。

    ``during_extraction`` 由构建层在候选抽取阶段设置，表示此次抽取尚未提交派生记忆。
    """

    def __init__(self, *args: object, during_extraction: bool = False) -> None:
        super().__init__(*args)
        self.during_extraction = during_extraction


class LLMServiceError(AgentMemoryError):
    """模型服务调用失败；只携带可公开的原因和上游状态，不携带响应正文。

    ``during_extraction`` 表示候选抽取阶段失败，本次抽取没有提交派生记忆。
    """

    def __init__(
        self,
        status_code: int | None = None,
        *,
        response_error: bool = False,
        empty_response: bool = False,
        empty_content: bool = False,
        during_extraction: bool = False,
        output_limit_exceeded: bool = False,
        max_output_tokens: int | None = None,
    ):
        self.upstream_status = status_code
        self.output_limit_exceeded = output_limit_exceeded
        self.max_output_tokens = max_output_tokens
        self.during_extraction = during_extraction
        self.empty_response = empty_response
        # 仅标记有 choice 但正文为空；缺失 choices 不允许业务层当作空结果。
        self.empty_content = empty_response and empty_content
        self.retryable = False
        if empty_response:
            message = "Memory model service returned an empty response."
            self.retryable = True
        elif response_error:
            message = "Memory model service returned an invalid response."
        elif status_code is None:
            message = "Unable to connect to the memory model service."
            self.retryable = True
        else:
            self.retryable = status_code in (408, 409, 429) or 500 <= status_code < 600
            if status_code in (401, 403):
                message = f"Memory model authentication failed (upstream HTTP {status_code})."
            elif status_code == 429:
                message = "Memory model service rate limit exceeded (upstream HTTP 429)."
            else:
                message = f"Memory model request failed (upstream HTTP {status_code})."
        super().__init__(message)

    def exhaust_empty_response_retries(self) -> None:
        """空响应预算耗尽后保留原异常链，并向调用方报告已停止自动重试。"""
        self.retryable = False
        self.args = (
            "Memory model service returned an empty response; automatic retries have ended.",
        )


class BackendError(AgentMemoryError):
    """
    底层存储/插件后端的非预期失败（网络、IO、远端报错等），区别于上述
    可预期的业务异常。
    """


class TaskMemoryBudgetError(BackendError):
    """A bounded task-memory read cannot complete within its limits."""


class UnsupportedCapabilityError(AgentMemoryError):
    """组件不支持调用方请求的某项能力。"""

    def __init__(
        self,
        capability: str,
        value: str,
        component: str,
        message: str = "",
    ) -> None:
        """记录不受支持的能力、请求值和组件名。"""
        self.capability = capability
        self.value = value
        self.component = component
        super().__init__(
            message
            or f"{component or 'component'!r} does not support "
            f"{capability or 'capability'} {value!r}"
        )


class RelocationInProgressError(ConflictError):
    """记忆正在搬迁（逻辑分片 F09 D16）：写入被拒绝，可重试；映射为 HTTP 409。

    重试语义与 :class:`ConflictError` 一致（继承它），但单独成类便于调用方区分
    「正在搬迁」和「同 id 已存在」，也避免把搬迁窗口当成永久冲突。
    """

    def __init__(self, unit_id: str = "", message: str = "") -> None:
        super().__init__(
            entity="memory_relocation",
            key=unit_id,
            message=message or f"memory {unit_id!r} is being relocated; retry later",
        )
        self.unit_id = unit_id


class UnsupportedStorageCapabilityError(AgentMemoryError):
    """Storage 未声明调用方请求的底层端口能力。"""


class StorageRetrievalError(AgentMemoryError):
    """所有选中召回入口均失败。"""

    def __init__(self, errors: list[object]) -> None:
        self.errors = errors
        super().__init__(f"all selected retrieval sources failed: {len(errors)} error(s)")


class PartialFailureError(AgentMemoryError):
    """多步骤操作部分成功：不得报告为完整成功，调用方应按 retry_action 重试。"""

    def __init__(
        self,
        *,
        completed: tuple[str, ...],
        failed: str,
        retry_action: str,
        message: str = "",
    ) -> None:
        self.completed = completed
        self.failed = failed
        self.retry_action = retry_action
        super().__init__(
            message
            or (
                f"{failed} failed after {', '.join(completed)}; "
                f"retry {retry_action}"
            )
        )


class WriteIncompleteError(PartialFailureError):
    """写入未完成（unknown / partial）：调用方不得当作成功，按 retry_action 处理。

    覆盖两类来源，单条与批量入口抛同一个类型：

    - 接续写入：``operation_id`` 是事件幂等键，``refs`` 是已确认保存的 MemoryRef；
    - 索引批量提交结果未知/部分提交：``operation_id`` 为空，``refs`` 为空，携带受影响的
      unit 说明。

    HTTP 映射 409；``status`` 为 unknown 或 partial，``retry_action`` 为
    ``retry_original_write``（partial）或 ``recover_then_retry``（unknown）；
    恢复核对发现冲突或后端无精确查询能力时分别为 ``recovery_conflict`` /
    ``recovery_unavailable``。
    """

    def __init__(
        self,
        *,
        operation_id: str,
        status: str,
        retry_action: str,
        refs: tuple = (),
        message: str = "",
    ) -> None:
        if status not in {"unknown", "partial"}:
            raise ValueError("continuity write status must be 'unknown' or 'partial'")
        self.operation_id = operation_id
        self.status = status
        self.refs = tuple(refs)
        super().__init__(
            completed=(),
            failed=operation_id,
            retry_action=retry_action,
            message=message
            or f"continuity write {status} for {operation_id}; retry {retry_action}",
        )


# 可归因到单条、「需要先修正内容再提交」的失败：批量入口把它们记为逐项 rejected，
# 而不是中断整批。状态可原样重试的异常（RelocationInProgressError、BackendError、
# RateLimitedError 等）不在此列——它们不是数据问题，必须继续向上抛，否则会把系统性
# 故障误报成单条数据问题。
ITEM_LEVEL_ERRORS: tuple[type[AgentMemoryError], ...] = (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)


def is_item_level_error(exc: BaseException) -> bool:
    """该异常能否归因到单条并降级为逐项 rejected。"""
    if isinstance(exc, RelocationInProgressError):
        return False
    return isinstance(exc, ITEM_LEVEL_ERRORS)
