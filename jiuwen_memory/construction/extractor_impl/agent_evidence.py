# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Ground ordinary agent memories in role-tagged source passages."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from jiuwen_memory.common.type_def import COORDS_KEY, MemoryUnit
from jiuwen_memory.construction.common import source_evidence
from jiuwen_memory.construction.dedup import is_credential_unit
from jiuwen_memory.construction.message_role import message_role_of

from .observation_time import evidence_event_date

_ASSISTANT_ROLES = {"assistant", "agent"}
_QUESTION = re.compile(r"？|\?(?=$|[\s”’\"'])")
_SENTENCE_END = re.compile(r"[。；;！!\n]|\.(?=\s|$)|" + _QUESTION.pattern)
_COMMAS = ("，", ",")
_END_PUNCTUATION = "。.!！"

_CN_LEAD = r"(?:(?:另外|顺便|好的|还要|我想|请你?|麻烦你?|劳驾|帮我)[，,、\s]*)*"
_EN_LEAD = r"(?:(?:please|kindly|(?:can|could)\s+you)[\s,]+)*"
_REMEMBER = re.compile(
    rf"(?:{_CN_LEAD}记住|{_EN_LEAD}remember\b(?:\s+that\b)?)[：:，,\s]*", re.IGNORECASE,
)
_PERSONAL_FACT = re.compile(
    r"(?:我的[^，。！？\n]+?(?:是|在)|我(?:不|没)?(?:住在|叫|喜欢|偏好|来自)|"
    r"my\s+(?:[\w'-]+\s+)+(?:is|are)\b|I\s+(?:am|live|like|prefer|work)\b)\s*\w",
    re.IGNORECASE,
)
_PERSONAL_ROUTINE = re.compile(
    r"我每(?:天|个?(?:周|星期)[一二三四五六日天]?)"
    r"(?:早上|上午|中午|下午|晚上)?都?不?(?:跑步|散步|游泳|健身|锻炼|阅读|读书)"
)
_MEMORY_OPERATION = re.compile(
    rf"{_CN_LEAD}(?:(?:使用|调用)\s*agent_memory_|"
    r"(?:把|将|更新|修改|编辑|删除|读取|查看|清空)(?:一下)?(?:我的?)?\s*(?:记忆(?!力)|USER\.md)|"
    r"(?:把|将)我的?[^，。！？\n]+(?:改成|改为|换成|更新为|修改为))"
    rf"|{_EN_LEAD}(?:(?:use|call)\s+agent_memory_|"
    r"(?:update|edit|change|delete|read|clear)\s+(?:(?:my|your|the)\s+)?(?:memories\b|memory\b|USER\.md))",
    re.IGNORECASE,
)


def is_memory_request(text: str) -> bool:
    """Match only leading commands, including those from untagged legacy sources."""
    return bool(_REMEMBER.match(text) or _MEMORY_OPERATION.match(text))


@dataclass(frozen=True)
class _Passage:
    quote: str
    span: tuple[int, int]
    before: str
    after: str
    question: bool


def _locate(
    source: MemoryUnit, raw: object, original: MemoryUnit, offset: int, *, credential: bool = False,
) -> _Passage | None:
    """Bind exactly one occurrence in the visible fragment to its original sentence."""
    quote = source_evidence(source, raw)
    core = quote.rstrip("，,。.!！")
    if not core or _QUESTION.search(quote):
        return None
    local = source.content.find(quote)
    if not credential and source.content.find(quote, local + 1) >= 0:
        return None
    text = original.content
    start = offset + local
    if not text.startswith(quote, start):
        return None
    # Keep the first quoted character visible to punctuation lookahead (e.g. a.b@host).
    sentence_start = 0
    for mark in _SENTENCE_END.finditer(text, 0, start + 1):
        if mark.end() <= start:
            sentence_start = mark.end()
    stop = start + len(core)
    end = _SENTENCE_END.search(text, stop)
    if original is not source and not credential:
        # Only bind clauses whose surrounding sentence was visible to this extraction call.
        if sentence_start < offset:
            return None
        boundary = offset + len(source.content)
        if boundary < len(text) and (end is None or end.start() > boundary):
            return None
    return _Passage(
        quote, (start, start + len(quote)), text[sentence_start:start].strip(),
        text[stop:end.start() if end else len(text)].strip(),
        bool(end and _QUESTION.fullmatch(end.group())),
    )


def _remember_fact(passage: _Passage) -> _Passage:
    """Remove only an exact request prefix, keeping the original fact's source offsets."""
    prefix = _REMEMBER.match(passage.quote)
    if not prefix and not _REMEMBER.fullmatch(passage.before):
        return passage
    offset = prefix.end() if prefix else 0
    fact = passage.quote[offset:]
    core = fact.rstrip(_END_PUNCTUATION)
    if any(comma in core for comma in _COMMAS):
        return passage
    if _SENTENCE_END.search(core):
        return passage
    if not (_PERSONAL_FACT.match(core) or _PERSONAL_ROUTINE.fullmatch(core)):
        return passage
    if not prefix:
        return replace(passage, before="")
    start, end = passage.span
    return replace(passage, quote=fact, span=(start + offset, end))


def _standalone(passage: _Passage, mask: bytearray | None) -> bool:
    """Check clause boundaries in the original, including across fragment cuts."""
    left, right = passage.before, passage.after
    if passage.question and not right.startswith(_COMMAS):
        return False
    start, end = passage.span
    left_ok = not left or left.endswith(_COMMAS) or (mask and start and mask[start - 1])
    right_ok = not right or right.startswith(_COMMAS) or (mask and end < len(mask) and mask[end])
    return bool(left_ok and right_ok)


def source_project(source: MemoryUnit) -> str:
    """Use only the project bound to this source, including its transient coordinates."""
    metadata = source.system_metadata
    project = metadata.get("project")
    if not isinstance(project, str) or not project.strip():
        coords = metadata.get(COORDS_KEY)
        project = coords.get("project") if isinstance(coords, dict) else ""
    return project.strip() if isinstance(project, str) else ""


def usable_previous(source: MemoryUnit, previous: MemoryUnit | None) -> MemoryUnit | None:
    """Apply the same boundary before including context in a prompt or accepting evidence."""
    if previous is None or is_credential_unit(previous):
        return None
    if previous.scope != source.scope or source_project(previous) != source_project(source):
        return None
    return previous


def _confirmation(
    passage: _Passage, item: dict, source: MemoryUnit, previous: MemoryUnit | None,
) -> str:
    """Bind the entire user reply to the complete final sentence of the adjacent proposal."""
    if previous is None or message_role_of(previous).casefold() not in _ASSISTANT_ROLES:
        return ""
    if passage.quote.rstrip(_END_PUNCTUATION) != source.content.strip().rstrip(_END_PUNCTUATION):
        return ""
    confirmed = source_evidence(previous, item.get("confirmed")).rstrip(_END_PUNCTUATION)
    proposal = _locate(previous, confirmed, previous, 0)
    if proposal is None:
        return ""
    if proposal.before or proposal.after or proposal.question:
        return ""
    last = previous.content.strip().rstrip(_END_PUNCTUATION)
    if _SENTENCE_END.search(confirmed) or not last.endswith(confirmed):
        return ""
    return f"{confirmed} → {passage.quote}"


def _delivery(
    passage: _Passage, item: dict, previous: MemoryUnit | None,
) -> str:
    """Require an independent assistant sentence and the entire matching tool receipt."""
    if (
        item.get("memory_class") != "daily_memory" or item.get("tier") != "episodic"
        or item.get("target") not in ("event", "artifact")
    ):
        return ""
    if previous is None or message_role_of(previous).casefold() != "tool":
        return ""
    if passage.before or passage.after or passage.question:
        return ""
    text = passage.quote.rstrip(_END_PUNCTUATION)
    if _SENTENCE_END.search(text) or text != previous.content.strip().rstrip(_END_PUNCTUATION):
        return ""
    if re.search(r"[\u4e00-\u9fff]", text):
        return "助手" + text.removeprefix("助手").removeprefix("我")
    return f"Assistant: {text}"


def ground_agent_item(
    item: dict, source: MemoryUnit, previous: MemoryUnit | None, *,
    original: MemoryUnit | None = None, offset: int = 0,
    mask: bytearray | None = None, credential: bool = False,
) -> tuple[dict, tuple[int, int]] | None:
    """Render supported text and retain its source span only for in-memory validation."""
    role = message_role_of(source).casefold()
    if role == "tool":
        return None
    if role != "user" and role not in _ASSISTANT_ROLES:
        if item.get("evidence_type") is not None or item.get("confirmed") not in (None, ""):
            return None
        return item, (0, 0)

    original = original or source
    passage = _locate(source, item.get("evidence"), original, offset, credential=credential)
    if passage is None:
        return None
    previous = usable_previous(original, previous)
    quote = passage.quote
    kind = item.get("evidence_type")
    if kind != "user_confirmation" and item.get("confirmed") not in (None, ""):
        return None
    if kind == "user_statement" and role == "user":
        if credential and passage.question:
            return None
        if not credential:
            passage = _remember_fact(passage)
            if not _standalone(passage, mask):
                return None
            quote = passage.quote
        body = quote
        if not credential and quote.startswith("我"):
            if item["content"].strip() == "用户" + quote[1:]:
                body = item["content"].strip()
    elif kind == "user_confirmation" and role == "user":
        if credential or item.get("memory_class") not in ("daily_memory", "long_term_memory"):
            return None
        body = _confirmation(passage, item, original, previous)
    elif kind == "assistant_delivery" and role in _ASSISTANT_ROLES:
        if credential or is_credential_unit(original):
            return None
        body = _delivery(passage, item, previous)
    else:
        return None
    if not body:
        return None
    title = item.get("title")
    tags = item.get("tags") if isinstance(item.get("tags"), list) else []
    return {
        **item, "content": body, "evidence": quote,
        "event_date": "" if credential else evidence_event_date(original, quote),
        "title": title if isinstance(title, str) and title in body else "",
        "tags": [t for t in tags if isinstance(t, str) and t in body],
    }, passage.span
