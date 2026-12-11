"""WorkBuddy memory files (USER.md and dated daily logs)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from jiuwen_memory_entry.local.hosts.workbuddy import detect_workbuddy
from jiuwen_memory_entry.local.sync.access import AccessDenied
from jiuwen_memory_entry.local.sync.model import ImportItem, SourceFile
from jiuwen_memory_entry.local.sync.readers import (
    _source,
    finish_scan,
    markdown_items,
    naive_local,
)

EXCLUDED = {"SOUL.md", "IDENTITY.md", "AGENTS.md", "models.json", "mcp.json"}


def _memory_dirs(root: Path) -> tuple[Path, ...]:
    """Memory directories under a source root.

    A project source root is already ``<project>/.workbuddy/memory``; scanning it
    directly keeps the project's own ``USER.md`` out while still reading its logs.
    """
    if root.name == "memory" and root.parent.name == ".workbuddy":
        return (root,)
    return (root / ".workbuddy" / "memory", root / "memory", root / "memories")


class WorkBuddyReader:
    host = "workbuddy"

    @staticmethod
    def default_root() -> Path | None:
        layout = detect_workbuddy()
        return layout.home if layout else None

    @staticmethod
    def discover(root: Path, *, sessions: bool) -> list[SourceFile]:
        files: list[SourceFile] = []
        user = root / "USER.md"
        if user.is_file() and user.name not in EXCLUDED and user.stat().st_size:
            files.append(_source(user, "profile"))
        for directory in _memory_dirs(root):
            if not directory.is_dir():
                continue
            for path in sorted(directory.rglob("*.md")):
                if path.name in EXCLUDED or not path.stat().st_size:
                    continue
                files.append(_source(path, "daily_log"))
        return files

    def read(
        self, source: SourceFile, *, since: datetime | None = None
    ) -> Iterable[ImportItem]:
        kind = "profile" if source.path.name == "USER.md" else "daily_log"
        occurred = None
        match = re.search(r"(\d{4}-\d{2}-\d{2})", source.path.name)
        if match:
            try:
                occurred = datetime.fromisoformat(match.group(1))
            except ValueError:
                occurred = None
        return markdown_items(
            source.path,
            source.path.parent,
            host=self.host,
            kind=kind,
            occurred_at=occurred,
        )


    def scan(self, access, *, types, since, limit):
        return _scan_workbuddy(self, access, types=types, since=since, limit=limit)


def _scan_workbuddy(self, access, *, types, since, limit):
    from jiuwen_memory_entry.local.sync.model import ItemId, RangeKey, ScanResult
    from jiuwen_memory_entry.local.sync.readers import scan_markdown

    result = ScanResult()
    count = 0
    since = naive_local(since)
    for root in access.roots:
        user = root / "USER.md"
        if "profile" in types and user.is_file():
            key = RangeKey(str(root), "profile")
            result.complete.setdefault(key, True)
            try:
                if since is not None and datetime.fromtimestamp(user.stat().st_mtime) < since:
                    result.complete[key] = False
                elif limit is not None and count >= limit:
                    result.complete[key] = False
                else:
                    result.items.append(
                        ImportItem(
                            item_id=ItemId("profile", user.relative_to(root).as_posix(), "file"),
                            text=access.open_text(user, kind="profile"),
                            locator="USER.md",
                            root=str(root),
                        )
                    )
                    count += 1
            except AccessDenied:
                result.complete[key] = False
            except OSError:
                result.complete[key] = False
                result.skipped.append((str(user), "profile file unreadable"))
        if "daily_log" not in types:
            continue
        for directory in _memory_dirs(root):
            if not directory.is_dir():
                continue
            for path in sorted(directory.rglob("*.md")):
                if path.name in EXCLUDED:
                    continue
                key = RangeKey(str(root), "daily_log")
                try:
                    stat = path.stat()
                    if not stat.st_size:
                        continue
                    result.complete.setdefault(key, True)
                    if since is not None and datetime.fromtimestamp(stat.st_mtime) < since:
                        result.complete[key] = False
                        continue
                    if limit is not None and count >= limit:
                        result.complete[key] = False
                        continue
                    items = scan_markdown(
                        access, path, result=result, host="workbuddy", kind="daily_log",
                        collection=path.relative_to(root).as_posix(),
                    )
                except AccessDenied:
                    result.complete[key] = False
                    continue
                except OSError:
                    result.complete[key] = False
                    result.skipped.append((str(path), "daily log unreadable"))
                    continue
                for item in items:
                    if limit is not None and count >= limit:
                        result.complete[key] = False
                        break
                    result.items.append(item)
                    count += 1
    return finish_scan(access, result)
