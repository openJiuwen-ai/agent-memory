# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Whole-file Markdown projection of a single user's Dreaming profile."""

import hashlib
import json
import os
import re
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile

from jiuwen_memory.common.errors import PermissionDeniedError, ValidationError
from jiuwen_memory.common.security.basic_sec.principal import AUTHOR_PRINCIPAL, author_match
from jiuwen_memory.common.time_utils import as_utc
from jiuwen_memory.common.type_def import (
    FanOutCandidate,
    FilterClause,
    FilterExpr,
    FilterOp,
    LifecycleState,
    MemoryUnit,
    PredicateCandidate,
    Scope,
    Segment,
)
from jiuwen_memory.common.type_def.memory_filter import (
    IS_CREDENTIAL_FILTER_FIELD,
    is_collective_diary,
    matches_memory_unit,
)
from jiuwen_memory.common.type_def.retrieval_filter import passes_lifecycle
from jiuwen_memory.storage.markdown_impl._md_path import collective_document_target

MEMORY_CLASS = "dreamed_user_profile"
BASENAME = "user_profile.md"
LONG_TERM_BASENAME = "memory_summary.md"
_CURSOR = re.compile(r"\A<!-- profile-cursor: ([0-9]+)(; scope=v2)? -->\n\n")
_SUMMARY_HEADER = re.compile(
    r"\A<!-- long-term-memory:[0-9a-f]{64}:[0-9a-f]{64} -->\n"
    r"<!-- long-term-sources:[A-Za-z0-9+/=]+ -->\n\n"
)
_PROFILE_TITLE = re.compile(
    r"\A(?:[ \t]*\r?\n)*[ \t]{0,3}#{1,6}[ \t]+用户画像[ \t]*#*[ \t]*(?:\r?\n|$)"
)
DIRECTORY = "memory/dreaming"
_LOCAL_OWNER = Scope(org="__default__", user="__default__")
_LOCAL_PATH = f"{DIRECTORY}/{BASENAME}"
_PATH = re.compile(rf"{DIRECTORY}/[0-9a-f]{{64}}/{re.escape(BASENAME)}")
_LEGACY_PATH = re.compile(rf"users/[0-9a-f]{{64}}/{DIRECTORY}/{re.escape(BASENAME)}")


def split_keywords(body: str) -> tuple[str, str]:
    """Read optional trailing metadata without requiring it for profile publication."""
    text, _, last = body.rstrip().rpartition("\n")
    if not re.match(r"^\s*<!--\s*keywords\b", last, re.IGNORECASE):
        return body, ""
    match = re.fullmatch(r"\s*<!--\s*keywords:\s*([^<>]+?)\s*-->", last, re.IGNORECASE)
    cleaned = text.rstrip() + "\n" if text.strip() else ""
    if not match:
        _, close, remainder = last.partition("-->")
        if close and remainder.strip():
            prefix = f"{text}\n" if text else ""
            return f"{prefix}{remainder}\n", ""
        return cleaned, ""
    terms = [term.strip() for term in match[1].split("|")]
    if len(terms) > 6 or any(not 2 <= len(term) <= 20 or term.isdecimal() for term in terms):
        return cleaned, ""
    return cleaned, " | ".join(dict.fromkeys(terms))


def profile_id(scope: Scope) -> str:
    if not all((scope.org, scope.user)) or any((scope.agent, scope.session)):
        raise ValidationError(
            "A profile requires an organization and user, with no agent or session"
        )
    coords = json.dumps([scope.org, scope.space, scope.user], ensure_ascii=False)
    return hashlib.sha256(coords.encode("utf-8")).hexdigest()


def relative_path(scope: Scope) -> str:
    if scope == _LOCAL_OWNER:
        return _LOCAL_PATH
    return f"{DIRECTORY}/{profile_id(scope)}/{BASENAME}"


def candidates(scope: Scope) -> FanOutCandidate:
    profile_id(scope)
    return FanOutCandidate(
        require_empty=frozenset({"space"}) if not scope.space else frozenset(),
        child=PredicateCandidate(filters=[
            FilterClause("system_metadata.memory_class", FilterOp.NE, MEMORY_CLASS),
            FilterClause("system_metadata.memory_type", FilterOp.NOT_IN, ["experience", "skill"]),
            FilterClause(IS_CREDENTIAL_FILTER_FIELD, FilterOp.NE, "true"),
        ]),
    )


def accepts_input(unit: MemoryUnit) -> bool:
    """Use owner evidence across contexts, subject to per-unit read authorization."""
    metadata = unit.system_metadata
    author = metadata.get(AUTHOR_PRINCIPAL)
    if author is not None and not author_match(unit.scope, author):
        return False
    if is_collective_diary(metadata):
        return False
    destination = metadata.get("collective_destination")
    if destination == "user_profile":
        return (
            metadata.get("memory_class") == "user_profile"
            and metadata.get("shareable") is True
            and not unit.scope.agent
            and not unit.scope.session
        )
    return destination in (None, "", "project", "team", "agent")


def _matches_input(unit: MemoryUnit, filters: FilterExpr) -> bool:
    return (
        unit.system_metadata.get("middle") != "true"
        and not unit.system_metadata.get("continuity_event")
        and unit.system_metadata.get("continuity_kind") != "relation"
        and accepts_input(unit)
        and matches_memory_unit(unit, filters)
    )


def eligible(unit: MemoryUnit, filters: FilterExpr) -> bool:
    return passes_lifecycle(unit, None) and _matches_input(unit, filters)


def withdrawn(unit: MemoryUnit) -> bool:
    if unit.lifecycle is LifecycleState.SUPERSEDED:
        return True
    end = unit.temporal.t_invalid
    if unit.lifecycle is not LifecycleState.ACTIVE or end is None:
        return False
    start = unit.temporal.t_valid
    return (start is None or as_utc(start) < as_utc(end)) and as_utc(end) <= datetime.now(UTC)


def is_profile_change(unit: MemoryUnit, filters: FilterExpr) -> bool:
    if withdrawn(unit):
        return _matches_input(unit, filters)
    return eligible(unit, filters)


def is_profile_path(path: str) -> bool:
    relative = path.replace("\\", "/")
    return relative == _LOCAL_PATH or bool(
        _PATH.fullmatch(relative) or _LEGACY_PATH.fullmatch(relative)
    )


def is_derived_document(path: str) -> bool:
    """Keep generated summaries outside the document indexing pipeline."""
    name = PurePosixPath(path.replace("\\", "/")).name
    # Older Dreaming output is superseded by memory_summary.md on regeneration.
    return is_profile_path(path) or name in {LONG_TERM_BASENAME, "long_term_memory.md"}


def long_term_path(document: str) -> str:
    """Resolve a derived summary alongside its canonical MEMORY.md."""
    source = PurePosixPath(document)
    parts = source.parts
    collective = collective_document_target(document)
    personal = len(parts) in (2, 3) and parts[0] == "memory" and (
        len(parts) == 2 or parts[1] not in ("..", "team_memory", "teams", "daily_memory")
    )
    canonical = source.as_posix() == document and "\\" not in document
    supported_collective = collective and collective[0] in ("project", "team", "agent")
    if not canonical or source.name != "MEMORY.md" or not (personal or supported_collective):
        raise ValidationError("Invalid long-term memory source document")
    return source.with_name(LONG_TERM_BASENAME).as_posix()


def absolute_path(root: str, relative: str, *, document: str | None = None) -> Path:
    directory = Path(root).resolve()
    path = directory / relative
    valid = is_profile_path(relative) if document is None else relative == long_term_path(document)
    if not valid or path.resolve() != path or not path.is_relative_to(directory):
        raise ValidationError("Invalid profile document path")
    return path


def read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None


def read_or_move_legacy(root: str, scope: Scope, *, before_move: Callable[[], None]) -> str | None:
    """Read the current profile, moving the previous layout when necessary."""
    path = absolute_path(root, relative_path(scope))
    text = read(path)
    if text is not None:
        return text
    owner_id = profile_id(scope)
    older_paths = [f"users/{owner_id}/{DIRECTORY}/{BASENAME}"]
    if scope == _LOCAL_OWNER:
        older_paths.insert(0, f"{DIRECTORY}/{owner_id}/{BASENAME}")
    for relative in older_paths:
        legacy = absolute_path(root, relative)
        text = read(legacy)
        if text is not None:
            try:
                before_move()
            except PermissionDeniedError:
                return text
            path.parent.mkdir(parents=True, exist_ok=True)
            legacy.rename(path)
            return text
    return None


def replace_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        staged = Path(temporary.name)
        try:
            temporary.write(content.encode("utf-8"))
            temporary.flush()
            os.fsync(temporary.fileno())
        except BaseException:
            temporary.close()
            staged.unlink(missing_ok=True)
            raise
    try:
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def _legacy_summary_headers(path: Path) -> dict[str, str]:
    legacy = path.with_name(f".{path.stem}.meta.json")
    if legacy.resolve() != legacy:
        return {}
    try:
        entries = json.loads(read(legacy) or "{}")
    except ValueError:
        return {}
    if not isinstance(entries, dict):
        return {}
    headers = {}
    for digest, header in entries.items():
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            continue
        if isinstance(header, str) and _SUMMARY_HEADER.fullmatch(header):
            headers[digest] = header
    return headers


def read_summary(path: Path, load_headers: Callable[[], dict[str, str]]) -> str | None:
    """Recover a snapshot with its source proof, including legacy formats."""
    body = read(path)
    if body is None or _SUMMARY_HEADER.match(body):
        return body
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    header = load_headers().get(digest) or _legacy_summary_headers(path).get(digest)
    return header + body if isinstance(header, str) and _SUMMARY_HEADER.fullmatch(header) else body


def split_summary(text: str) -> tuple[str, str]:
    """Protect only the body. Cursor and revision evidence are not model text."""
    match = _CURSOR.match(text) or _SUMMARY_HEADER.match(text)
    return (match[0], text[match.end():]) if match else ("", text)


def summary_unit(scope: Scope, relative: str, body: str) -> MemoryUnit:
    identifier = "dreaming-" + hashlib.sha256(relative.encode()).hexdigest()
    return MemoryUnit(id=identifier, scope=scope, segments=[Segment(content=body)])


def replace_summary(
    path: Path, text: str, previous: str | None, save_headers: Callable[[dict[str, str]], None],
) -> None:
    """Stage both recoverable metadata versions before replacing plain Markdown."""
    header = _SUMMARY_HEADER.match(text)
    if header is None:
        replace_text(path, text)
        return
    entries = {}
    for snapshot in (previous, text):
        if snapshot is None:
            continue
        match = _SUMMARY_HEADER.match(snapshot)
        if match is not None:
            body = snapshot[match.end():]
            entries[hashlib.sha256(body.encode("utf-8")).hexdigest()] = match[0]
    save_headers(entries)
    replace_text(path, text[header.end():])
    with suppress(OSError):
        if _legacy_summary_headers(path):
            path.with_name(f".{path.stem}.meta.json").unlink(missing_ok=True)


def _without_profile_title(body: str) -> str:
    match = _PROFILE_TITLE.match(body)
    if match is None:
        return body
    content = body[match.end():].lstrip("\r\n")
    visible = re.sub(r"<!--.*?-->", "", content, flags=re.DOTALL)
    if all(
        not line.strip() or re.fullmatch(r"#{1,6}(?:[ \t]+.*)?", line.strip())
        for line in visible.splitlines()
    ):
        return ""
    return content


def unpack(text: str | None) -> tuple[str, int]:
    if text is None:
        return "", 0
    match = _CURSOR.match(text)
    body, cursor = (text[match.end():], int(match[1])) if match else (text, 0)
    return _without_profile_title(body), cursor


def uses_wide_inputs(text: str | None) -> bool:
    match = _CURSOR.match(text or "")
    return bool(match and match.group(2))


def pack(body: str, cursor: int, *, wide_inputs: bool = True) -> str:
    version = "; scope=v2" if wide_inputs else ""
    return f"<!-- profile-cursor: {cursor}{version} -->\n\n{_without_profile_title(body)}"
