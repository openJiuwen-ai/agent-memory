"""Codex memories: stage1 SQLite facts, memory Markdown, opt-in rollouts."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from contextlib import closing
from datetime import datetime
from pathlib import Path

from jiuwen_memory_entry.local.hosts.codex import codex_home
from jiuwen_memory_entry.local.sync.access import AccessDenied
from jiuwen_memory_entry.local.sync.model import (
    ImportItem,
    ItemId,
    RangeKey,
    ScanResult,
    SourceFile,
)
from jiuwen_memory_entry.local.sync.readers import (
    _source,
    dialogue_items,
    finish_scan,
    jsonl_events,
    markdown_items,
    older_than,
    scan_jsonl_sessions,
    scan_markdown,
)


def _memory_markdown(root: Path) -> list[Path]:
    legacy = sorted((root / "memories").glob("*.md"))
    consolidated = root / "memories_v2" / "memory_summary.md"
    return [path for path in [*legacy, consolidated] if path.is_file()]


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
            text = source.path.read_text(encoding="utf-8", errors="replace")
            turns = _dialogues(jsonl_events(text.splitlines()))
            return list(dialogue_items(turns, self.host, source.path.name))
        return markdown_items(
            source.path, source.path.parent, host=self.host, kind="fact"
        )

    @staticmethod
    def _facts(source: SourceFile) -> list[ImportItem]:
        """Legacy path; scans use the restricted SQLite connection instead."""
        del source
        return []

    def scan(self, access, *, types, since, limit):
        return _scan_codex(access, types=types, since=since, limit=limit)


def _scan_codex(access, *, types, since, limit):
    result = ScanResult()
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
                if limit is not None and len(result.items) >= limit:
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
        if "fact" in types:
            for path in _memory_markdown(root):
                key = RangeKey(str(root), "fact")
                result.complete.setdefault(key, True)
                if limit is not None and len(result.items) >= limit:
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
                available = items if limit is None else items[:limit - len(result.items)]
                if len(available) < len(items):
                    result.complete[key] = False
                result.items.extend(available)
        if types & {"session_turn", "trajectory"}:
            scan_jsonl_sessions(
                access, root, (root / "sessions").rglob("rollout-*.jsonl"), result=result,
                types=types, since=since, limit=limit, read=_session_items,
            )
    return finish_scan(access, result)


def _session_items(lines, *, collection, root, types):
    from .trajectory import session_items

    events = jsonl_events(lines)
    if "session_turn" in types:
        if "trajectory" in types:
            events = list(events)
        yield from dialogue_items(_dialogues(events), "codex", Path(collection).name, root)
    if "trajectory" in types:
        yield from session_items(events, "codex", collection, root, types)


def _dialogues(events):
    pending = ""
    for event in events:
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
        elif pending:
            yield f"user: {pending}\nassistant: {content}"
            pending = ""
