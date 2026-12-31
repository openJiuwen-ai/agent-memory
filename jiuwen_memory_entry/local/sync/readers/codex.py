"""Codex memories: stage1 SQLite facts, memory Markdown, opt-in rollouts."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
from datetime import datetime
from pathlib import Path

from jiuwen_memory_entry.local.hosts.codex import codex_home
from jiuwen_memory_entry.local.sync.access import MAX_SESSION_BYTES, AccessDenied
from jiuwen_memory_entry.local.sync.model import ImportItem, SourceFile
from jiuwen_memory_entry.local.sync.readers import (
    _source,
    finish_scan,
    markdown_items,
    older_than,
)
from jiuwen_memory_entry.local.sync.readers.sessions import SessionTurns, jsonl_events

_MAX_EVENT_BYTES = MAX_SESSION_BYTES
_EVENT_TOO_LARGE = "session event exceeds 16 MiB"


def _memory_markdown(root: Path) -> list[Path]:
    legacy = sorted((root / "memories").glob("*.md"))
    consolidated = root / "memories_v2" / "memory_summary.md"
    return [path for path in [*legacy, consolidated] if path.is_file()]


def _event_time(event: dict) -> datetime | None:
    value = event.get("timestamp")
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.utcoffset() is not None else None


def _rollout_turns(
    lines: Iterable[str], *, session: SessionTurns | None = None,
) -> Iterable[tuple[str, str, datetime | None] | ImportItem]:
    pending = ""
    pending_at = None
    for event in jsonl_events(lines):
        if session is not None:
            yield from session.feed(event)
        if event.get("type") != "response_item":
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict) or payload.get("type") != "message":
            continue
        role = payload.get("role")
        if role not in {"user", "assistant"}:
            continue
        texts = [
            str(part.get("text", ""))
            for part in payload.get("content") or []
            if isinstance(part, dict) and part.get("type") in {"input_text", "output_text"}
        ]
        content = "\n".join(texts).strip()
        if not content:
            continue
        if role == "user":
            pending = content
            pending_at = _event_time(event)
        elif pending:
            # 完整轮次优先使用助手时间；助手时间无效时才回退用户时间。
            yield pending, content, _event_time(event) or pending_at
            pending = ""
            pending_at = None


def _rollout_lines(
    stream, on_oversized: Callable[[], None],
) -> Iterator[str]:
    while True:
        raw_line = stream.readline(_MAX_EVENT_BYTES + 1)
        if not raw_line:
            break
        if len(raw_line) > _MAX_EVENT_BYTES:
            on_oversized()
            break
        yield raw_line.decode("utf-8", errors="replace").lstrip("\ufeff")


class CodexReader:
    host = "codex"

    @staticmethod
    def default_root() -> Path | None:
        return codex_home()

    @staticmethod
    def discover(root: Path, *, sessions: bool) -> list[SourceFile]:
        files: list[SourceFile] = []
        db = root / "memories_1.sqlite"
        if db.is_file():
            files.append(_source(db, "fact"))
        for path in _memory_markdown(root):
            if path.stat().st_size:
                files.append(_source(path, "fact"))
        if sessions:
            for path in sorted((root / "sessions").rglob("rollout-*.jsonl")):
                if path.is_file():
                    files.append(_source(path, "session_turn"))
        return files

    def read(
        self, source: SourceFile, *, since: datetime | None = None
    ) -> Iterable[ImportItem]:
        if source.path.suffix == ".sqlite":
            return self._facts(source)
        if source.path.suffix == ".jsonl":
            if older_than(source.mtime, since):
                return []
            return self._rollout(source)
        return markdown_items(
            source.path, source.path.parent, host=self.host, kind="fact"
        )

    @staticmethod
    def _facts(source: SourceFile) -> list[ImportItem]:
        """Legacy path; scans use the restricted SQLite connection instead."""
        del source
        return []

    @staticmethod
    def _rollout(source: SourceFile) -> list[ImportItem]:
        text = source.path.read_text(encoding="utf-8", errors="replace")
        return [
            ImportItem(
                kind="session_turn", text=f"user: {user}\nassistant: {assistant}",
                source_key=f"codex:{source.path.name}#turn:{turn}",
                locator=f"{source.path.name}#{turn + 1}", occurred_at=occurred_at,
            )
            for turn, (user, assistant, occurred_at) in enumerate(_rollout_turns(text.splitlines()))
        ]


    def scan(self, access, *, types, since, limit):
        return _scan_codex(self, access, types=types, since=since, limit=limit)


def _scan_codex(self, access, *, types, since, limit):
    from jiuwen_memory_entry.local.sync.model import ItemId, RangeKey, ScanResult
    from jiuwen_memory_entry.local.sync.readers import scan_markdown

    result = ScanResult()
    count = 0
    for root in access.roots:
        db = root / "memories_1.sqlite"
        if db.is_file() and "fact" in types:
            key = RangeKey(str(root), "fact")
            result.complete.setdefault(key, True)
            try:
                with closing(access.open_sqlite(db, kind="fact")) as conn:
                    rows = conn.execute(
                        "SELECT thread_id, source_updated_at, raw_memory FROM stage1_outputs"
                    ).fetchall()
            except AccessDenied:
                result.complete[key] = False
                rows = []
            except (OSError, sqlite3.Error):
                result.complete[key] = False
                result.skipped.append((str(db), "sqlite busy or unsupported"))
                rows = []
            for thread_id, updated, raw in rows:
                if limit is not None and count >= limit:
                    result.complete[key] = False
                    break
                text = str(raw or "").strip()
                if not text:
                    continue
                when = None
                try:
                    when = datetime.fromisoformat(str(updated)) if updated else None
                except ValueError:
                    when = None
                if when is not None and older_than(when, since):
                    result.complete[key] = False
                    continue
                result.items.append(
                    ImportItem(
                        item_id=ItemId("fact", "codex:stage1_outputs", str(thread_id)),
                        text=text, occurred_at=when, locator="stage1_outputs",
                        root=str(root),
                    )
                )
                count += 1
        if "fact" in types:
            for path in _memory_markdown(root):
                key = RangeKey(str(root), "fact")
                result.complete.setdefault(key, True)
                if limit is not None and count >= limit:
                    result.complete[key] = False
                    break
                try:
                    items = scan_markdown(
                        access, path, result=result, host="codex", kind="fact",
                        collection=path.relative_to(root).as_posix(),
                    )
                except AccessDenied:
                    result.complete[key] = False
                    continue
                except OSError:
                    result.complete[key] = False
                    result.skipped.append((str(path), "memory file unreadable"))
                    continue
                available = items if limit is None else items[:limit - count]
                if len(available) < len(items):
                    result.complete[key] = False
                result.items.extend(available)
                count += len(available)
        if types & {"session_turn", "trajectory"}:
            kind = "session_turn" if "session_turn" in types else "trajectory"
            for path in sorted((root / "sessions").rglob("rollout-*.jsonl")):
                key = RangeKey(str(root), kind)
                result.complete.setdefault(key, True)
                if limit is not None and count >= limit:
                    result.complete[key] = False
                    continue
                oversized = False

                def mark_oversized():
                    nonlocal oversized
                    oversized = True

                try:
                    if older_than(path.stat().st_mtime, since):
                        result.complete[key] = False
                        continue
                    with access.open_binary(path, kind=kind) as stream:
                        items = _rollout_from_lines(
                            _rollout_lines(stream, mark_oversized),
                            path.name, root=str(root), types=types,
                            collection=path.relative_to(root).as_posix(),
                        )
                        for item in items:
                            if limit is not None and count >= limit:
                                result.complete[key] = False
                                break
                            result.items.append(item)
                            count += 1
                except AccessDenied:
                    result.complete[key] = False
                    continue
                except OSError:
                    result.complete[key] = False
                    result.skipped.append((str(path), "session file unreadable"))
                    continue
                if oversized:
                    result.complete[key] = False
                    result.skipped.append((str(path), _EVENT_TOO_LARGE))
                    access.truncated.append(str(path))
    return finish_scan(access, result)


def _rollout_from_lines(lines, name, root="", *, types=("session_turn",), collection=""):
    from jiuwen_memory_entry.local.sync.model import ItemId

    session = None
    if "trajectory" in types:
        session = SessionTurns("codex", collection, root, types)
    turn = 0
    for record in _rollout_turns(lines, session=session):
        if isinstance(record, ImportItem):
            yield record
        elif "session_turn" in types:
            user, assistant, occurred_at = record
            yield ImportItem(
                item_id=ItemId("session_turn", name, f"turn:{turn}"),
                text=f"user: {user}\nassistant: {assistant}", occurred_at=occurred_at,
                locator=f"{name}#{turn + 1}", root=root,
            )
            turn += 1
