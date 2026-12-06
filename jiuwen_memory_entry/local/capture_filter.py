# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""What a bound turn writes (F17 D9): strip recalled memory, truncate long answers.

Injected recall text must never be written back — otherwise every recall amplifies
into the next write. Host-injected system content and thinking traces never reach
this function; adapters only pass the user text, the final answer and tool notes.
"""

from __future__ import annotations

from collections.abc import Sequence

ANSWER_BYTE_LIMIT = 8192
TRUNCATION_MARKER = "\n[已截断]"

CONTEXT_OPEN = "<agent-memory-context>"
CONTEXT_CLOSE = "</agent-memory-context>"


def strip_context_blocks(text: str) -> str:
    """Remove every injected recall block and any orphan marker.

    An unclosed block runs to the end of the text. A stray close marker whose
    open marker is missing is dropped on its own, leaving the surrounding text.
    """
    kept: list[str] = []
    position = 0
    start = text.find(CONTEXT_OPEN, position)
    while start >= 0:
        end = text.find(CONTEXT_CLOSE, start + len(CONTEXT_OPEN))
        if end < 0:
            break
        kept.append(text[position:start])
        position = end + len(CONTEXT_CLOSE)
        start = text.find(CONTEXT_OPEN, position)
    remainder = "".join(kept) + text[position:]
    unclosed_at = remainder.find(CONTEXT_OPEN)
    if unclosed_at >= 0:
        remainder = remainder[:unclosed_at]
    return remainder.replace(CONTEXT_CLOSE, "").strip()


def strip_closed_context_blocks(text: str) -> str:
    """Remove only paired recall blocks, leaving every other character alone.

    Unlike :func:`strip_context_blocks` an unclosed open marker does not run to
    the end of the text: it and any stray close markers are kept verbatim, so a
    literal mention of a marker cannot swallow the lines after it. The result is
    not stripped.
    """
    kept: list[str] = []
    position = 0
    start = text.find(CONTEXT_OPEN, position)
    while start >= 0:
        end = text.find(CONTEXT_CLOSE, start + len(CONTEXT_OPEN))
        if end < 0:
            break
        kept.append(text[position:start])
        position = end + len(CONTEXT_CLOSE)
        start = text.find(CONTEXT_OPEN, position)
    return "".join(kept) + text[position:]


def _truncate_utf8(text: str, limit: int) -> str:
    """Cut at a character boundary so multi-byte characters are never split."""
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode("utf-8", errors="ignore").rstrip() + TRUNCATION_MARKER


def build_turn_content(
    user_text: str,
    assistant_text: str,
    *,
    injected: Sequence[str] = (),
    max_answer_bytes: int = ANSWER_BYTE_LIMIT,
) -> str:
    """One turn as ``user: …\\nassistant: …``, with recalled text removed."""
    cleaned = clean_answer(assistant_text, injected=injected, max_bytes=max_answer_bytes)
    return f"user: {user_text.strip()}\nassistant: {cleaned or '(empty answer)'}"


def clean_answer(
    assistant_text: str,
    *,
    injected: Sequence[str] = (),
    max_bytes: int = ANSWER_BYTE_LIMIT,
) -> str:
    """Remove injected recall and truncate before persisting a final answer."""
    cleaned = strip_context_blocks(assistant_text or "")
    for text in injected:
        if text:
            cleaned = cleaned.replace(text, "")
    return _truncate_utf8(cleaned.strip(), max_bytes)
