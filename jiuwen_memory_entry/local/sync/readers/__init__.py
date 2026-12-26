"""Read-only host memory readers. Host differences stay in these plugins."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import Protocol

from jiuwen_memory_entry.local.capture_filter import strip_closed_context_blocks
from jiuwen_memory_entry.local.sync.access import (
    MAX_READ_BYTES,
    TRUNCATED_FILE_REASON,
    AccessDenied,
)
from jiuwen_memory_entry.local.sync.model import (
    ImportItem,
    ItemId,
    RangeKey,
    ScanResult,
    SourceFile,
)


class SourceReader(Protocol):
    host: str

    def default_root(self) -> Path | None:
        ...

    def discover(self, root: Path, *, sessions: bool) -> list[SourceFile]:
        ...

    def read(
        self, source: SourceFile, *, since: datetime | None = None
    ) -> Iterable[ImportItem]:
        ...

    def scan(
        self,
        access,
        *,
        types: frozenset[str],
        since: datetime | None,
        limit: int | None,
    ) -> ScanResult:
        ...


def older_than(moment: float | datetime, since: datetime | None) -> bool:
    """moment 是否早于增量截止时间 since。

    naive since 按本地墙钟比较（沿用 CLI 语义）：`datetime.timestamp()` 在 Windows 上对
    1970 年前的日期会抛 OSError，naive 截止时间不能走它。带时区的 since 按真实时刻比较，
    否则夏令时回拨会把先后顺序比反。
    """
    if since is None:
        return False
    if since.tzinfo is not None:
        when = moment if isinstance(moment, datetime) else datetime.fromtimestamp(
            moment, tz=since.tzinfo
        )
        if when.tzinfo is None:
            when = when.astimezone()
        return when < since
    wall = moment if isinstance(moment, datetime) else datetime.fromtimestamp(moment)
    if wall.tzinfo is not None:
        wall = wall.astimezone().replace(tzinfo=None)
    return wall < since


def dialogue_items(texts: Iterable[str], host: str, collection: str, root: str = ""):
    """Keep the original read() keys and zero-based scan IDs for numbered dialogues."""
    for turn, text in enumerate(texts):
        yield ImportItem(
            item_id=ItemId("session_turn", collection, f"turn:{turn}") if root else None,
            kind="session_turn", source_key=f"{host}:{collection}#turn:{turn}",
            text=text, locator=f"{collection}#{turn + 1}", root=root,
        )


def jsonl_events(lines):
    for raw_line in lines:
        try:
            event = json.loads(raw_line)
        except (ValueError, RecursionError):
            yield {}
            continue
        if isinstance(event, dict):
            yield event


def scan_jsonl_sessions(access, root, paths, *, result, types, since, limit, read, load=None):
    """Check grants and limits once per JSONL file, keeping only fully read files."""
    kind = "session_turn" if "session_turn" in types else "trajectory"
    key = RangeKey(str(root), kind)
    load = load or access.session_lines
    for path in sorted(paths):
        result.complete.setdefault(key, True)
        if limit is not None and len(result.items) >= limit:
            result.complete[key] = False
            break
        try:
            if older_than(path.stat().st_mtime, since):
                result.complete[key] = False
                continue
            try:
                source = load(path, kind=kind)
            except ValueError as exc:
                result.complete[key] = False
                result.skipped.append((str(path), str(exc)))
                continue
            # A relative path keeps identically named sessions in different directories apart.
            items = list(read(
                source, collection=path.relative_to(root).as_posix(), root=str(root), types=types,
            ))
        except AccessDenied:
            result.complete[key] = False
            continue
        except OSError:
            result.complete[key] = False
            result.skipped.append((str(path), "session file unreadable"))
            continue
        if limit is not None and len(items) > limit - len(result.items):
            result.complete[key] = False
            items = items[:limit - len(result.items)]
        result.items.extend(items)


def finish_scan(access, result: ScanResult) -> ScanResult:
    if access.truncated:
        for key in result.complete:
            result.complete[key] = False
    issues = [*result.skipped, *access.skipped]
    reasons = getattr(access, "truncation_reasons", {})
    issues.extend((path, reasons.get(path, TRUNCATED_FILE_REASON)) for path in access.truncated)
    result.skipped = list(dict.fromkeys(issues))
    return result


def read_text(path: Path, *, max_bytes: int = MAX_READ_BYTES) -> tuple[str, bool]:
    data = path.read_bytes()
    raw = data[:max_bytes]
    return raw.decode("utf-8", errors="replace").lstrip("\ufeff"), len(data) > max_bytes


def _entry_key(host: str, relative: str, text: str, index: int) -> str:
    prefix = re.sub(r"\s+", " ", text.strip())[:32]
    digest = hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:16]
    return f"{host}:{relative}#{digest}:{index}"


def split_markdown(text: str, *, bare_headings: set[str] | None = None) -> list[str]:
    chunks: list[str] = []
    current: list[str] = []
    has_content = False
    legacy_heading = False

    def finish_chunk() -> None:
        if has_content:
            chunks.append("\n".join(current).strip())
        elif bare_headings is not None and legacy_heading and current[0]:
            bare_headings.add(current[0])

    for line in text.splitlines():
        if re.match(r"^#{1,6}\s+", line):
            finish_chunk()
            current = [line.lstrip("# ").strip()]
            has_content = False
            legacy_heading = line.startswith(("# ", "## "))
        elif line.startswith("- "):
            finish_chunk()
            current = [line[2:].strip()]
            has_content = bool(current[0])
            legacy_heading = False
        else:
            current.append(line)
            has_content = has_content or bool(line.strip())
    finish_chunk()
    return chunks


def normalized_digest(text: str) -> str:
    normalized = text.replace("\r\n", "\n").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _item_root(access, path) -> str:
    resolved = Path(path).resolve()
    for root in getattr(access, "roots", ()):
        if resolved == root or root in resolved.parents:
            return str(root)
    return ""


def scan_markdown(
    access, path, *, host: str, kind: str, collection: str, whole_file: bool = False,
    result: ScanResult | None = None,
    prepare: Callable[[str], str] | None = None,
    occurred_at: datetime | None = None,
    source_root: Path | None = None,
) -> list[ImportItem]:
    # 先在整段文本上去掉成对的召回注入块，避免标记与召回条目被拆到不同 chunk，
    # 使逐条 strip_context_blocks 失效；只删成对块，未闭合标记不吞掉其后条目。
    # engine 中的逐条 strip_context_blocks 保留作双保险。
    text = strip_closed_context_blocks(access.open_text(path, kind=kind))
    if prepare is not None:
        text = prepare(text)
    root = str(source_root) if source_root is not None else _item_root(access, path)
    if whole_file:
        return [
            ImportItem(
                item_id=ItemId(kind, collection, "file"),
                text=text,
                locator=collection,
                occurred_at=occurred_at,
                root=root,
            )
        ]
    items = []
    bare_headings: set[str] = set()
    for index, chunk in enumerate(split_markdown(text, bare_headings=bare_headings)):
        digest = normalized_digest(chunk)
        items.append(
            ImportItem(
                item_id=ItemId(kind, collection, digest),
                text=chunk,
                locator=f"{collection}#{index + 1}",
                occurred_at=occurred_at,
                root=root,
            )
        )
    # These source headings still exist, so legacy output IDs must not be mirror-deleted.
    if result is not None:
        for heading in bare_headings:
            result.retained_items.add((root, ItemId(kind, collection, normalized_digest(heading))))
    return items


def markdown_items(
    path: Path,
    root: Path,
    *,
    host: str,
    kind: str,
    occurred_at: datetime | None = None,
    claimed_author: str | None = None,
    prepare: Callable[[str], str] | None = None,
) -> list[ImportItem]:
    text, _truncated = read_text(path)
    # 拆分前先剔除成对召回注入块，保证标记与召回条目不会被当成独立记忆导入；
    # 未闭合标记原样保留，其后的条目不会被当成源端已删除。
    text = strip_closed_context_blocks(text)
    if prepare is not None:
        text = prepare(text)
    relative = path.relative_to(root).as_posix()
    chunks = split_markdown(text)
    items: list[ImportItem] = []
    for index, chunk in enumerate(chunks):
        items.append(
            ImportItem(
                kind=kind,  # type: ignore[arg-type]
                text=chunk,
                source_key=_entry_key(host, relative, chunk, index),
                occurred_at=occurred_at,
                claimed_author=claimed_author,
                locator=f"{relative}#{index + 1}",
            )
        )
    return items


def _source(path: Path, kind_hint: str) -> SourceFile:
    try:
        stat = path.stat()
    except OSError:
        stat = None
    return SourceFile(
        path=path,
        kind_hint=kind_hint,
        size=stat.st_size if stat else 0,
        mtime=stat.st_mtime if stat else 0.0,
    )


READERS: dict[str, Callable[[], SourceReader]] = {}


def _register() -> None:
    from jiuwen_memory_entry.local.sync.readers.codex import CodexReader
    from jiuwen_memory_entry.local.sync.readers.dsh import DshReader
    from jiuwen_memory_entry.local.sync.readers.hermes import HermesReader
    from jiuwen_memory_entry.local.sync.readers.workbuddy import WorkBuddyReader

    READERS.update(
        {
            "codex": CodexReader,
            "dsh": DshReader,
            "hermes": HermesReader,
            "workbuddy": WorkBuddyReader,
        }
    )


_register()
