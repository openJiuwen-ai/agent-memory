# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Edit one member of a JSON5 object while retaining the surrounding source text."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

import json5

_TRIVIA = re.compile(r"(?:[\s\ufeff]+|//[^\r\n\u2028\u2029]*|/\*[\s\S]*?\*/)*")
_KEY = re.compile(r""""(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'|[^\s:/{},]+""")


@dataclass(frozen=True)
class Member:
    key: int
    value: int
    end: int
    comma: int | None


def _members(text: str, opening: int) -> dict[str, Member]:
    members = {}
    pos = _TRIVIA.match(text, opening + 1).end()
    while text[pos] != "}":
        match = _KEY.match(text, pos)
        if match is None:
            raise ValueError("invalid JSONC object key")
        name = next(iter(json5.loads("{" + match[0] + ":null}")))
        colon = _TRIVIA.match(text, match.end()).end()
        start = _TRIVIA.match(text, colon + 1).end()
        _, error, end = json5.parse(text, start=start, consume_trailing=False)
        if error:
            raise ValueError(error)
        sep = _TRIVIA.match(text, end).end()
        comma = sep if text[sep] == "," else None
        members[name] = Member(pos, start, end, comma)
        pos = sep if comma is None else _TRIVIA.match(text, sep + 1).end()
    return members


def _remove(text: str, item: Member, members: dict[str, Member]) -> str:
    # Remove a separator separately so comments on either side survive.
    comma = item.comma
    if comma is None:
        comma = next((m.comma for m in reversed(members.values()) if m.key < item.key), None)
    if comma is not None:
        next_pos = comma + 1
        text = text[:comma] + text[next_pos:]
    shift = int(comma is not None and comma < item.key)
    start, end = item.key - shift, item.end - shift
    return text[:start] + text[end:]


def edit_server(
    text: str, original: dict, name: str, value: dict | None, *, remove_empty_parent=False
) -> str:
    """Return a validated replacement for adding, updating or removing one server."""
    servers = dict(original.get("mcpServers", {}))
    data = {**original, "mcpServers": servers}
    opening = _TRIVIA.match(text).end()
    parent = _members(text, opening).get("mcpServers")
    if parent:
        opening = parent.value
    members = _members(text, opening)
    key = name if parent else "mcpServers"
    item = members.get(key)
    if value is None:
        del servers[name]
        text = _remove(text, item, members)
        if remove_empty_parent and not servers:
            parent = _members(text, _TRIVIA.match(text).end())["mcpServers"]
            # New comments inside this object also belong to the user.
            start, end = parent.value + 1, parent.end - 1
            if not text[start:end].strip():
                del data["mcpServers"]
                text = _remove(text, parent, _members(text, _TRIVIA.match(text).end()))
    else:
        servers[name] = value
        rendered = json.dumps(value if parent else servers, ensure_ascii=False)
        if item:
            text = text[:item.value] + rendered + text[item.end:]
        else:
            pos = opening + 1
            field = json.dumps(key) + ": " + rendered
            text = text[:pos] + field + ("," if members else "") + text[pos:]
    if json5.loads(text, allow_duplicate_keys=False) != data:
        raise ValueError("could not safely update WorkBuddy configuration")
    return text
