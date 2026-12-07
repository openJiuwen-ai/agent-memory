# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Small file transaction helpers for multi-target host configuration merges."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from jiuwen_memory_entry.local.locks import file_lock


@dataclass(frozen=True)
class FileSnapshot:
    path: Path
    before: str | bytes | None
    after: str | bytes
    lock_path: Path | None = None


def read_text(path: Path) -> str | None:
    try:
        with path.open(encoding="utf-8", newline="") as stream:
            return stream.read()
    except FileNotFoundError:
        return None


def read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def create_directories(path: Path) -> tuple[Path, ...]:
    """Create ``path`` and return only the directories created by this call."""
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    path.mkdir(parents=True, exist_ok=True)
    return tuple(missing)


def remove_empty_directories(paths: tuple[Path, ...]) -> None:
    for path in paths:
        try:
            path.rmdir()
        except OSError:
            pass


def restore_snapshots(snapshots: list[FileSnapshot]) -> tuple[Path, ...]:
    """Restore files still containing the exact text written by this merge.

    Returns paths that were preserved because another process changed them after this
    merge wrote them.
    """
    skipped: list[Path] = []
    for snapshot in reversed(snapshots):
        path = snapshot.path
        lock_path = snapshot.lock_path or path.with_name(path.name + ".lock")
        with file_lock(
            lock_path,
            timeout=10.0,
            conflict_message=f"another process is modifying {path}",
        ):
            byte_snapshot = isinstance(snapshot.before, bytes) or isinstance(
                snapshot.after, bytes
            )
            current = read_bytes(path) if byte_snapshot else read_text(path)
            if current == snapshot.before:
                continue
            if current != snapshot.after:
                skipped.append(path)
                continue
            if snapshot.before is None:
                path.unlink(missing_ok=True)
                continue
            from jiuwen_memory_entry.local.hosts import atomic_host_bytes, atomic_host_text

            if isinstance(snapshot.before, bytes):
                atomic_host_bytes(path, snapshot.before)
            else:
                atomic_host_text(path, snapshot.before)
    return tuple(skipped)
