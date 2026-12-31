# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""对话消息角色的构建层公共辅助（F16）。

全抽取路径（普通 / Agent / 动态 / Schema / 关键词）与中期连续性检测统一复用本模块：
- 读取角色：优先 ``system_metadata[MESSAGE_ROLE_KEY]``，只读兼容历史 ``"role"``；
- 有效消息筛选：普通抽取跳过 ``system``/``developer``，过程记忆跳过 ``system`` 保留 ``developer``；
- 角色行渲染：有角色渲染 ``[ROLE: {role}] {text}``，无角色原样返回；
- 保序键：统一按 ``(as_utc(t_ingest), unit.id)`` 消除 naive/aware 混排与同微秒抖动。
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from jiuwen_memory.common.errors import (
    AgentMemoryError,
    LLMServiceError,
    LLMTimeoutError,
    ValidationError,
)
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.time_utils import as_utc
from jiuwen_memory.common.type_def import MESSAGE_ROLE_KEY, MemoryUnit
from jiuwen_memory.common.type_def.memory import sanitize_message_role
from jiuwen_memory.construction.prompt_registry import PHASE_FORGET, PromptRegistry

logger = get_logger(__name__)
IGNORED_EXTRACT_ROLES = frozenset({"system", "developer"})
IGNORED_PROCEDURAL_ROLES = frozenset({"system"})

_EPOCH_MIN_UTC = datetime.min.replace(tzinfo=UTC)
_CLOSING_CONTENT_TAG_RE = re.compile(r"<\s*/\s*message_content\b", re.IGNORECASE)


def message_role_of(unit: MemoryUnit) -> str:
    """读取 unit 的发言人角色；优先 ``MESSAGE_ROLE_KEY``，只读兼容旧 ``"role"``。

    纵深防御：仅接受单行可打印值（常规 ≤64 字符，含脱敏占位符总长 ≤256），
    非法历史脏值静默忽略，绝不原样插进 Prompt。
    """
    metadata = unit.system_metadata
    if not metadata:
        return ""
    for key in (MESSAGE_ROLE_KEY, "role"):
        value = sanitize_message_role(metadata.get(key))
        if value:
            return value
    return ""


def has_message_role(units: Sequence[MemoryUnit]) -> bool:
    """判断给定单元序列中是否至少有一条携带非空消息角色。"""
    return any(bool(message_role_of(unit)) for unit in units)


def is_procedural_units(units: Sequence[MemoryUnit]) -> bool:
    """判断本轮单元是否走过程记忆抽取（任一单元 ``system_metadata["procedural"]=="true"``）。"""
    return any(
        str(unit.system_metadata.get("procedural", "")).strip().lower() == "true"
        for unit in units
    )


def filter_effective_units(
    units: Sequence[MemoryUnit], *, procedural: bool = False
) -> list[MemoryUnit]:
    """筛除不应进入记忆抽取的内置指令角色消息（按 ``casefold()`` 匹配）。

    - 普通抽取（``procedural=False``）：跳过 ``system`` / ``developer``；
    - 过程记忆（``procedural=True``）：仅跳过 ``system``，保留 ``developer``；
    - 其余标准角色与所有业务自定义角色全部原样保留。
    """
    ignored = IGNORED_PROCEDURAL_ROLES if procedural else IGNORED_EXTRACT_ROLES
    return [unit for unit in units if message_role_of(unit).casefold() not in ignored]


def format_role_line(unit: MemoryUnit, content: str | None = None) -> str:
    """渲染单行带角色文本；无角色时原样返回正文，保持无 role 路径字节不变。"""
    text = unit.content if content is None else content
    role = message_role_of(unit)
    return f"[ROLE: {role}] {text}" if role else text


def fence_role_content(content: str) -> str:
    """用 ``<message_content>`` 围栏隔离不可信正文并转义闭合标签，防止正文伪造外层角色。"""
    safe_body = _CLOSING_CONTENT_TAG_RE.sub(r"<\\/message_content", content)
    return f"<message_content>\n{safe_body}\n</message_content>"


def ingest_sort_key(unit: MemoryUnit) -> tuple[datetime, str]:
    """统一按 ``(as_utc(t_ingest), unit.id)`` 排序，防 naive/aware 混排与同刻抖动。"""
    ingested = unit.temporal.t_ingest
    return (as_utc(ingested) if ingested is not None else _EPOCH_MIN_UTC, unit.id)


class InvalidDialogueAction(ValidationError):
    """不能确定动作来源时拒绝本次响应，禁止执行部分动作。"""


def source_batches(units: list[MemoryUnit], size: int) -> deque[tuple[int, list[MemoryUnit]]]:
    """保留原始偏移，动作校验失败时只拆分当前子批。"""
    return deque((i, units[i:i + size]) for i in range(0, len(units), size))


ACTION_CORRECTION = (
    " Omit action and text on ordinary items. For authorized controls only, copy text "
    "verbatim: user forget subject or assistant acknowledge prefix confirming memory removal."
)


_QUOTES = {'"': '"', "'": "'", "“": "”", "‘": "’", "「": "」", "『": "』"}


def _acknowledgement_prefix(content: str, text: str) -> str:
    """仅折叠空白和外层引号，返回可从原文直接切除的前缀。"""
    content, text = content.lstrip(), text.strip()
    if _QUOTES.get(text[:1]) == text[-1:]:
        text = text[1:-1].strip()
    if not text:
        raise InvalidDialogueAction("Empty acknowledgement")
    pattern = r"\s+".join(re.escape(word) for word in text.split())
    match = re.match(pattern, content)
    closing = _QUOTES.get(content[:1])
    if not match and closing:
        pattern = rf"{re.escape(content[0])}\s*{pattern}\s*{re.escape(closing)}"
        match = re.match(pattern, content)
    if not match:
        raise InvalidDialogueAction("Unverified acknowledgement prefix")
    return match.group()


@dataclass
class DialogueActions:
    """一次写入内允许识别动作的原文。来源、角色和原文片段都由本地校验。"""

    sources: dict[str, MemoryUnit]
    subjects: dict[str, str] = field(default_factory=dict)
    acknowledgements: dict[str, str] = field(default_factory=dict)
    failures: dict[str, AgentMemoryError] = field(default_factory=dict)
    on_fallback: Callable[[int], None] | None = None

    def isolate_invalid(
        self, start: int, units: list[MemoryUnit], exc: InvalidDialogueAction,
        pending: deque[tuple[int, list[MemoryUnit]]],
    ) -> None:
        """合批写入在提交前逐条隔离，单来源已经用完纠错机会，直接反馈原错误。"""
        # 超长消息的分片可能在同一子批的短消息已登记动作后才失败。
        self._discard_actions(units)
        if self.on_fallback is None:
            raise exc
        if len(units) == 1:
            self.failures[units[0].id] = exc
            return
        self.on_fallback(len(units))
        for i in reversed(range(len(units))):
            pending.appendleft((start + i, [units[i]]))

    def record_failure(
        self, units: Iterable[MemoryUnit], exc: Exception, *, during_extraction: bool = False,
    ) -> None:
        """按本轮真实来源反馈子批错误，撤销该子批失败前暂存的动作。"""
        if isinstance(exc, (LLMServiceError, LLMTimeoutError)):
            error = exc
        elif isinstance(exc, TimeoutError):
            error = LLMTimeoutError("Dialogue processing timed out")
        else:
            error = LLMServiceError(response_error=isinstance(exc, ValueError))
        if during_extraction:
            error.during_extraction = True
        self._discard_actions(units, failure=error)

    def _discard_actions(
        self, units: Iterable[MemoryUnit], *, failure: AgentMemoryError | None = None,
    ) -> None:
        for unit in units:
            # 只有授权来源可撤销动作，失败回执覆盖调用方传入的全部来源。
            if self.sources.get(unit.id) is unit:
                self.subjects.pop(unit.id, None)
                self.acknowledgements.pop(unit.id, None)
            if failure is not None:
                self.failures[unit.id] = failure

    def prompt(self, references: dict[str, MemoryUnit], registry: PromptRegistry) -> str:
        roles = ", ".join(
            f"{key}={message_role_of(unit).casefold()}"
            for key, unit in references.items() if self.sources.get(unit.id) is unit
        )
        if not roles:
            return ""
        template = registry.get_or_default(PHASE_FORGET, "actions")
        # 只替换来源占位符，保留模板中 JSON 对象的花括号。
        return "\n" + template.replace("{roles}", roles)

    def separate(
        self, items: list, references: dict[str, MemoryUnit],
        *, build: Callable[[list, Collection[str]], list] | None = None,
    ) -> list:
        """整批动作及普通候选都校验成功后才登记动作，失败响应不影响纠错。"""
        ordinary = []
        seen = set()
        subjects, acknowledgements = {}, {}
        for item in items:
            if not isinstance(item, dict) or "action" not in item:
                ordinary.append(item)
                continue
            action = item["action"]
            text = item.get("text")
            if action is None or (
                isinstance(action, str) and action.strip().casefold() in ("", "none")
            ):
                if text is not None and (not isinstance(text, str) or text.strip()):
                    raise InvalidDialogueAction("Empty dialogue action with nonempty text")
                logger.warning("Ignoring empty action on ordinary dialogue item")
                item = item.copy()
                del item["action"]
                item.pop("text", None)
                ordinary.append(item)
                continue
            source = references.get(str(item.get("source_id")))
            invalid_source = (
                source is None or self.sources.get(source.id) is not source or source.id in seen
            )
            if invalid_source or not isinstance(text, str) or not text.strip():
                raise InvalidDialogueAction("Invalid dialogue action source or text")
            seen.add(source.id)
            role = message_role_of(source).casefold()
            if role == "user" and action == "forget" and text in source.content:
                subjects[source.id] = text
            elif role == "assistant" and action == "acknowledge":
                acknowledgements[source.id] = _acknowledgement_prefix(source.content, text)
            else:
                raise InvalidDialogueAction("Unverified dialogue action")
        for existing, proposed in (
            (self.subjects, subjects), (self.acknowledgements, acknowledgements),
        ):
            if any(existing.get(uid, text) != text for uid, text in proposed.items()):
                raise InvalidDialogueAction("Inconsistent dialogue actions")
        result = build(ordinary, subjects.keys()) if build else ordinary
        self.subjects.update(subjects)
        self.acknowledgements.update(acknowledgements)
        return result

    def remainder(self, source: MemoryUnit) -> str:
        prefix = self.acknowledgements[source.id]
        return source.content.lstrip().removeprefix(prefix).lstrip()
