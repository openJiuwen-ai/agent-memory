"""Hermes memory files and profile-local SQLite conversation history."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing
from datetime import UTC, datetime
from itertools import groupby, islice
from operator import itemgetter
from pathlib import Path

from jiuwen_memory_entry.local.hosts.hermes import hermes_home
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
    finish_scan,
    markdown_items,
    older_than,
)
from jiuwen_memory_entry.local.sync.readers.sessions import (
    session_items,
)
from jiuwen_memory_entry.local.trajectory import chat_events


def _session_rows(conn: sqlite3.Connection, *, tools=False) -> sqlite3.Cursor:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
    time_column = "timestamp" if "timestamp" in columns else "created_at"
    if not {"session_id", "role", "content", time_column} <= columns:
        raise ValueError("unsupported Hermes session schema")
    filters = ["role IN ('user', 'assistant')", "session_id <> ''"]
    projection = ""
    if tools:
        if not {"tool_calls", "tool_call_id"} <= columns:
            return conn.execute("SELECT 1 WHERE 0")
        filters[0] = "role IN ('user', 'assistant', 'tool')"
        projection = ", tool_calls, tool_call_id"
    if "observed" in columns:
        filters.append("COALESCE(observed, 0) = 0")
    if "_compressed_summary" in columns:
        filters.append("COALESCE(_compressed_summary, 0) = 0")
    if {"active", "compacted"} <= columns:
        filters.append("(COALESCE(active, 1) = 1 OR compacted = 1)")
    # The interpolated timestamp column and predicates come from constants above.
    return conn.execute(
        f"SELECT session_id, rowid, role, content, {time_column}{projection} FROM messages "
        f"WHERE {' AND '.join(filters)} ORDER BY session_id, {time_column}, rowid"
    )


def _turns(rows: sqlite3.Cursor) -> Iterator[tuple[int, str, str, float | None]]:
    for _, messages in groupby(rows, key=itemgetter(0)):
        user_id = 0
        questions: list[str] = []
        answer = ""
        answered_at = None
        for _, row_id, role, content, sent_at in messages:
            if not isinstance(content, str) or not content.strip():
                continue
            text = content.strip()
            if role == "user":
                if answer:
                    yield user_id, "\n".join(questions), answer, answered_at
                    questions.clear()
                    answer = ""
                if not questions:
                    user_id = row_id
                questions.append(text)
            elif questions:
                answer = text
                answered_at = sent_at
        if answer:
            yield user_id, "\n".join(questions), answer, answered_at


def _session_items(
    rows: sqlite3.Cursor, root: Path, since: datetime | None,
) -> Iterator[ImportItem]:
    cutoff = since.astimezone(UTC) if since else None
    for user_id, question, answer, timestamp in _turns(rows):
        occurred_at = (
            datetime.fromtimestamp(float(timestamp), UTC) if timestamp is not None else None
        )
        if cutoff is not None and occurred_at is not None and occurred_at < cutoff:
            continue
        yield ImportItem(
            item_id=ItemId("session_turn", "hermes:state.db", f"user:{user_id}"),
            text=f"user: {question}\nassistant: {answer}",
            occurred_at=occurred_at,
            locator=f"state.db#user:{user_id}",
            root=str(root),
        )


def _trajectories(conn, root, since):
    for session, rows in groupby(_session_rows(conn, tools=True), key=itemgetter(0)):
        def messages(rows):
            for _, _, role, content, timestamp, calls, call_id in rows:
                if since and (timestamp is None or float(timestamp) < since.timestamp()):
                    # Preserve absolute turn numbers across incremental scans without
                    # importing any pre-cutoff text or tool calls.
                    if role == "user":
                        yield {"role": "user", "content": ""}
                    continue
                yield {"role": role, "content": content, "tool_calls": calls,
                       "tool_call_id": call_id}

        yield from session_items(chat_events(messages(rows)), "hermes",
                                 f"hermes:{session}", str(root), {"trajectory"})


class HermesReader:
    host = "hermes"

    @staticmethod
    def default_root() -> Path | None:
        return hermes_home()

    @staticmethod
    def discover(root: Path, *, sessions: bool) -> list[SourceFile]:
        files: list[SourceFile] = []
        for directory in [root / "memories", *sorted((root / "profiles").glob("*/memories"))]:
            if not directory.is_dir():
                continue
            for name, kind in (("MEMORY.md", "fact"), ("USER.md", "profile")):
                path = directory / name
                if path.is_file() and path.stat().st_size:
                    files.append(_source(path, kind))
        if sessions:
            db = root / "state.db"
            if db.is_file():
                files.append(_source(db, "session_turn"))
        return files

    def read(
        self, source: SourceFile, *, since: datetime | None = None
    ) -> Iterable[ImportItem]:
        if source.path.name == "state.db":
            return self._sessions(source, since)
        kind = "profile" if source.path.name == "USER.md" else "fact"
        return markdown_items(
            source.path,
            self.default_root() or source.path.parent,
            host=self.host,
            kind=kind,
        )

    @staticmethod
    def _sessions(source: SourceFile, since: datetime | None) -> list[ImportItem]:
        """Legacy path; scans use the restricted SQLite connection instead."""
        del source, since
        return []

    @staticmethod
    def scan(access, *, types, since, limit):
        return _scan_hermes(access, types=types, since=since, limit=limit)


def _scan_hermes(access, *, types, since, limit):
    from jiuwen_memory_entry.local.sync.readers import scan_markdown

    result = ScanResult()
    count = 0
    for root in access.roots:
        memories_only = root.name == "memories"
        directories = []
        if root.name != "state.db" and {"fact", "profile"} & types:
            directories = (
                [root]
                if memories_only
                else [root / "memories", *sorted((root / "profiles").glob("*/memories"))]
            )
        for directory in directories:
            profile = (
                directory.parent.name
                if directory.parent.parent.name == "profiles"
                else "default"
            )
            for name, kind in (("MEMORY.md", "fact"), ("USER.md", "profile")):
                if kind not in types:
                    continue
                path = directory / name
                if not path.is_file():
                    continue
                key = RangeKey(str(root), kind)
                result.complete.setdefault(key, True)
                if limit is not None and count >= limit:
                    result.complete[key] = False
                    continue
                try:
                    if older_than(path.stat().st_mtime, since):
                        result.complete[key] = False
                        continue
                    items = scan_markdown(
                        access,
                        path,
                        result=result,
                        host="hermes",
                        kind=kind,
                        collection=f"{profile}:{'MEMORY' if kind == 'fact' else 'USER'}",
                    )
                except AccessDenied:
                    result.complete[key] = False
                    continue
                except OSError:
                    result.complete[key] = False
                    result.skipped.append((str(path), "memory file unreadable"))
                    continue
                for item in items:
                    if limit is not None and count >= limit:
                        result.complete[key] = False
                        break
                    result.items.append(item)
                    count += 1
        if types & {"session_turn", "trajectory"} and not memories_only:
            db = root if root.name == "state.db" else root / "state.db"
            kind = "session_turn" if "session_turn" in types else "trajectory"
            key = RangeKey(str(root), kind)
            if db.is_file():
                result.complete[key] = since is None and limit is None
                try:
                    remaining = None if limit is None else max(0, limit - count)
                    with closing(access.open_sqlite(db, kind=kind)) as conn:
                        items = []
                        if "session_turn" in types:
                            turns = _session_items(_session_rows(conn), root, since)
                            items.extend(islice(turns, remaining))
                        if "trajectory" in types:
                            room = None if remaining is None else remaining - len(items)
                            items.extend(islice(_trajectories(conn, root, since), room))
                except AccessDenied:
                    result.complete[key] = False
                except (OSError, sqlite3.Error, ValueError, OverflowError, TypeError) as exc:
                    result.complete[key] = False
                    result.skipped.append(
                        (str(db), f"Hermes session read failed: {type(exc).__name__}")
                    )
                else:
                    result.items.extend(items)
                    count += len(items)
    return finish_scan(access, result)
