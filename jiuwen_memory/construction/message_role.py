# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""对话消息角色的构建层公共辅助（F16）。

全抽取路径（普通 / Agent / 动态 / Schema / 关键词）与中期连续性检测统一复用本模块：
- 读取角色：优先 ``system_metadata[MESSAGE_ROLE_KEY]``，只读兼容历史 ``"role"``；
- 有效消息筛选：普通抽取跳过 ``system``/``developer``，过程记忆跳过 ``system`` 保留 ``developer``；
- 角色行渲染：有角色渲染 ``[ROLE: {role}] {text}``，无角色原样返回；
- 保序键：统一按 ``(as_utc(t_ingest), unit.id)`` 消除 naive/aware 混排与同微秒抖动。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from jiuwen_memory.common.errors import (
    AgentMemoryError,
    ConflictError,
    LLMServiceError,
    LLMTimeoutError,
    ValidationError,
)
from jiuwen_memory.common.ingest_cancellation import IngestCancelled
from jiuwen_memory.common.time_utils import as_utc
from jiuwen_memory.common.type_def import MESSAGE_ROLE_KEY, ChatMessage, MemoryUnit
from jiuwen_memory.common.type_def.memory import sanitize_message_role
from jiuwen_memory.common.type_def.scope import ScopedUnitKey, scoped_unit_key
from jiuwen_memory.construction.common import strip_batch_reference_shell
from jiuwen_memory.construction.prompt_registry import PHASE_FORGET, PromptRegistry

if TYPE_CHECKING:
    from jiuwen_memory.storage.kv import KVStore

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
    """错误只记录固定分类、长度和位置，禁止记录模型返回的正文。"""

    def __init__(self, reason: str, *, source: MemoryUnit | None = None, text: str = "") -> None:
        self.reason = reason
        details = ""
        if source is not None:
            details = (
                f" source_length={len(source.content)} text_length={len(text)}"
                f" offset={source.content.find(text)}"
            )
        super().__init__(f"Unverified dialogue action: {reason}{details}")


def conversation_key(source: MemoryUnit) -> ScopedUnitKey:
    """Scope 已含会话时以它为准，旧入口另以系统元数据区分同一 Scope 下的会话。"""
    session = "" if source.scope.session else str(source.system_metadata.get("session_id") or "")
    return scoped_unit_key(source.scope, session)


@dataclass(frozen=True)
class DialogueRecheck:
    """仅复核没有关联请求的助手来源。不得用第二次响应修改其它来源或发起动作。"""

    system: str
    registry: PromptRegistry
    call: Callable[[list[ChatMessage]], str]

    def __call__(self, refs: dict[str, MemoryUnit]) -> list[dict]:
        rule = self.registry.get_or_default(PHASE_FORGET, "recheck")
        rule = rule.replace("{sources}", json.dumps(sorted(refs)))
        # 不重发同批用户原文、遗忘对象或历史上下文，保留原来源编号。
        payload = [
            {
                "source_id": key,
                "role": "assistant",
                "content": unit.content,
                "observation_date": str(unit.system_metadata.get("observation_date") or ""),
            }
            for key, unit in refs.items()
        ]
        response = self.call([
            ChatMessage(role="system", content=self.system + "\n" + rule),
            ChatMessage(role="user", content=json.dumps(payload, ensure_ascii=False)),
        ])
        try:
            items = json.loads(response)
        except (ValueError, TypeError):
            raise InvalidDialogueAction("invalid_recheck") from None
        if not isinstance(items, list) or any(
            not isinstance(item, dict) or "action" in item
            or str(item.get("source_id")) not in refs for item in items
        ):
            raise InvalidDialogueAction("unresolved_acknowledgement")
        return items


@dataclass
class DialogueActions:
    """一次写入内允许识别动作的原文。来源、角色和原文片段都由本地校验。"""

    sources: dict[str, MemoryUnit]
    subjects: dict[str, str] = field(default_factory=dict)
    acknowledgements: dict[str, str] = field(default_factory=dict)
    failures: dict[str, AgentMemoryError] = field(default_factory=dict)
    previous: dict[str, str | None] = field(default_factory=dict)
    pending: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        # 子批及动态策略可缩小来源表，仍按输入次序（而非模型响应次序）关联。
        if self.previous:
            return
        last: dict[ScopedUnitKey, str] = {}
        for uid, unit in self.sources.items():
            key = conversation_key(unit)
            self.previous[uid] = last.get(key)
            last[key] = uid

    def follows_forget(self, uid: str, subjects: dict[str, str] | None = None) -> bool:
        prev = self.previous.get(uid)
        if prev is None:
            return uid in self.pending
        return prev in self.subjects or (subjects is not None and prev in subjects)

    def record_failure(self, units: Iterable[MemoryUnit], exc: Exception) -> None:
        """按本轮真实来源反馈子批错误，撤销该子批失败前暂存的动作。"""
        if isinstance(exc, (LLMServiceError, LLMTimeoutError)):
            error = exc
        elif isinstance(exc, TimeoutError):
            error = LLMTimeoutError("Dialogue processing timed out")
        else:
            error = LLMServiceError(response_error=isinstance(exc, ValueError))
        for unit in units:
            if self.sources.get(unit.id) is not unit:
                continue
            self.subjects.pop(unit.id, None)
            self.acknowledgements.pop(unit.id, None)
            self.failures[unit.id] = error

    def prompt(self, references: dict[str, MemoryUnit], registry: PromptRegistry) -> str:
        roles = ", ".join(
            f"{key}={message_role_of(unit).casefold()}"
            for key, unit in references.items() if self.sources.get(unit.id) is unit
        )
        if not roles:
            return ""
        template = registry.get_or_default(PHASE_FORGET, "actions")
        # 只替换来源和关联占位符，保留 JSON 对象的花括号。
        labels = {u.id: key for key, u in references.items() if self.sources.get(u.id) is u}
        links = []
        for uid, label in labels.items():
            if message_role_of(self.sources[uid]).casefold() != "assistant":
                continue
            prev = self.previous[uid]
            if self.follows_forget(uid):
                links.append(f"{label}=pending")
            elif prev in labels and message_role_of(self.sources[prev]).casefold() == "user":
                links.append(f"{label}=if-forget-{labels[prev]}")
        return "\n" + template.replace("{roles}", roles).replace(
            "{links}", ", ".join(links) or "none",
        )

    def separate(
        self, items: list, references: dict[str, MemoryUnit], *,
        recheck: DialogueRecheck | None = None,
    ) -> list:
        """先校验整批控制项，再返回普通项。历史上下文、截断和分片不能成为指令。"""
        ordinary = []
        seen = set()
        subjects, replies = {}, {}
        for item in items:
            if not isinstance(item, dict) or "action" not in item:
                ordinary.append(item)
                continue
            ref = str(item.get("source_id"))
            source = references.get(ref)
            text = item.get("text")
            if source is None or self.sources.get(source.id) is not source or source.id in seen:
                raise InvalidDialogueAction("invalid_source")
            if not isinstance(text, str) or not text.strip():
                raise InvalidDialogueAction("invalid_text")
            seen.add(source.id)
            role = message_role_of(source).casefold()
            if item["action"] not in ("forget", "acknowledge"):
                raise InvalidDialogueAction("unsupported_action")
            if role == "user" and item["action"] == "forget":
                if text not in source.content:
                    raise InvalidDialogueAction("text_not_in_source", source=source, text=text)
                subjects[source.id] = text
            elif role == "assistant" and item["action"] == "acknowledge":
                replies[ref] = text
            else:
                raise InvalidDialogueAction("role_mismatch")

        acknowledgements = {}
        unlinked = {}
        rejected = {}
        for ref, text in replies.items():
            source = references[ref]
            if self.previous[source.id] in self.failures:
                rejected[ref] = InvalidDialogueAction("unresolved_previous_turn")
            elif not self.follows_forget(source.id, subjects):
                unlinked[ref] = source
            elif not source.content.lstrip().startswith(text):
                rejected[ref] = InvalidDialogueAction(
                    "acknowledgement_prefix_mismatch", source=source, text=text,
                )
            else:
                acknowledgements[source.id] = text
        for existing, proposed in (
            (self.subjects, subjects), (self.acknowledgements, acknowledgements),
        ):
            if any(existing.get(uid, text) != text for uid, text in proposed.items()):
                raise InvalidDialogueAction("inconsistent_actions")
        if unlinked or rejected:
            excluded = unlinked.keys() | rejected.keys()
            retained = []
            for item in ordinary:
                if isinstance(item, dict):
                    ref = strip_batch_reference_shell(str(item.get("source_id")))
                    if ref in excluded:
                        continue
                retained.append(item)
            ordinary = retained
            for ref, error in rejected.items():
                self.failures[references[ref].id] = error
            if unlinked:
                ordinary.extend(self._recheck(unlinked, recheck))
        self.subjects.update(subjects)
        self.acknowledgements.update(acknowledgements)
        return ordinary

    def _recheck(
        self, unlinked: dict[str, MemoryUnit], recheck: DialogueRecheck | None,
    ) -> list:
        try:
            if recheck is None:
                raise InvalidDialogueAction("missing_forget_context")
            return recheck(unlinked)
        except IngestCancelled:
            raise
        except InvalidDialogueAction as exc:
            for unit in unlinked.values():
                self.failures[unit.id] = exc
        except Exception as exc:
            self.record_failure(unlinked.values(), exc)
        return []

    def remainder(self, source: MemoryUnit) -> str:
        prefix = self.acknowledgements[source.id]
        return source.content.lstrip().removeprefix(prefix).lstrip()


@dataclass(frozen=True)
class PendingAcknowledgements:
    """按 Scope 和会话保留待确认标记。只存常量，不存请求正文或记忆 ID。"""

    store: KVStore

    @staticmethod
    def _key(source: MemoryUnit) -> str:
        session = conversation_key(source).unit_id
        return "/dialogue/pending-ack/" + hashlib.sha256(session.encode()).hexdigest()

    def load(self, dialogue: DialogueActions) -> None:
        for uid, source in dialogue.sources.items():
            if dialogue.previous[uid] is not None:
                continue
            if self.store.exists(source.scope, self._key(source)):
                dialogue.pending.add(uid)

    def remember(self, source: MemoryUnit) -> None:
        try:
            self.store.insert(source.scope, self._key(source), b"1")
        except ConflictError:
            # 连续的遗忘请求只需要一个标记。
            pass

    def consume(self, source: MemoryUnit) -> None:
        self.store.delete(source.scope, self._key(source))
