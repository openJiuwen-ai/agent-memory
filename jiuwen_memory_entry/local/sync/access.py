"""Restricted, read-only access handed to sync readers."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from pathlib import Path

from jiuwen_memory_entry.local.sync.grant import SyncGrant

MAX_READ_BYTES = 2 * 1024 * 1024
MAX_SESSION_BYTES = 16 * 1024 * 1024
TRUNCATED_FILE_REASON = "file exceeds 2 MiB"


class AccessDenied(PermissionError):
    pass


class SourceAccess:
    def __init__(self, grant: SyncGrant, *, skip_truncated: bool = False) -> None:
        self.grant = grant
        self._skip_truncated = skip_truncated
        # Grants capture canonical roots at authorization. Resolve each candidate
        # against that boundary without following a replaced root into a new location.
        self.roots = tuple(Path(os.path.abspath(Path(item).expanduser())) for item in grant.roots)
        self.opened: list[str] = []
        self.skipped: list[tuple[str, str]] = []
        self.truncated: list[str] = []
        self.truncation_reasons: dict[str, str] = {}

    def _resolve(self, relative: str | Path) -> Path:
        candidate = Path(relative)
        if not candidate.is_absolute() and self.roots:
            candidates = [root / candidate for root in self.roots]
            candidate = next((item for item in candidates if item.exists()), candidates[0])
        resolved = candidate.resolve()
        if not any(
            resolved == root or root in resolved.parents for root in self.roots
        ):
            raise AccessDenied(f"path escapes sync roots: {relative}")
        return resolved

    def iterdir(self, relative: str | Path) -> list[Path]:
        try:
            directory = self._resolve(relative)
        except AccessDenied as exc:
            self.skipped.append((str(relative), str(exc)))
            return []
        if not directory.is_dir():
            return []
        return sorted(directory.iterdir())

    def open_bytes(self, relative: str | Path, *, kind: str) -> bytes:
        path = self._authorized(relative, kind)
        with path.open("rb") as stream:
            data = stream.read(MAX_READ_BYTES + 1)
        if len(data) > MAX_READ_BYTES:
            self.truncated.append(str(path))
            if self._skip_truncated:
                raise AccessDenied(TRUNCATED_FILE_REASON)
        self.opened.append(str(path))
        return data[:MAX_READ_BYTES]

    def _authorized(self, relative: str | Path, kind: str) -> Path:
        if kind not in self.grant.types:
            self.skipped.append((str(relative), f"type {kind!r} is not authorized"))
            raise AccessDenied(f"type {kind!r} is not authorized")
        try:
            return self._resolve(relative)
        except AccessDenied as exc:
            self.skipped.append((str(relative), str(exc)))
            raise

    def open_text(self, relative: str | Path, *, kind: str) -> str:
        data = self.open_bytes(relative, kind=kind)
        text = data.decode("utf-8", errors="replace").lstrip("\ufeff")
        return text.replace("\r\n", "\n").replace("\r", "\n")

    def session_lines(self, relative: str | Path, *, kind: str) -> Iterator[str]:
        """Read authorized JSONL records with separate event and session bounds.

        Readers stage each file until EOF so a rejected tail cannot publish a prefix.
        """
        path = self._authorized(relative, kind)
        if kind not in ("session_turn", "trajectory") or path.suffix != ".jsonl":
            raise AccessDenied("expected a conversation event stream")
        total = 0
        with path.open("rb") as stream:
            while line := stream.readline(MAX_READ_BYTES + 1):
                total += len(line)
                if len(line) > MAX_READ_BYTES or total > MAX_SESSION_BYTES:
                    self.truncated.append(str(path))
                    if total > MAX_SESSION_BYTES:
                        self.truncation_reasons[str(path)] = "session exceeds 16 MiB"
                    raise AccessDenied("conversation exceeds its read budget")
                yield line.decode("utf-8", errors="replace").lstrip("\ufeff")
        self.opened.append(str(path))

    def open_sqlite(self, relative: str | Path, *, kind: str) -> sqlite3.Connection:
        path = self._authorized(relative, kind)
        self.opened.append(str(path))
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=2.0)
        try:
            conn.execute("PRAGMA query_only = ON")
            conn.execute("BEGIN")
        except BaseException:
            conn.close()
            raise
        return conn
