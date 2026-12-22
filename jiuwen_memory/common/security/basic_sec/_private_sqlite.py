# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""File and lock policy for single-instance SQLite credential deployments."""

from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from jiuwen_memory.common.errors import ValidationError

# Only the assembly roots set this value. It is neither a deployment setting nor a hot override.
sqlite_open_mode: ContextVar[str] = ContextVar("sqlite_open_mode", default="default")


def _check_directory(path: Path) -> None:
    parent = path.parent.stat()
    if parent.st_uid not in (0, os.geteuid()) or parent.st_mode & 0o022:
        raise ValidationError("SQLite maintenance requires a service- or root-controlled directory")
    if path.parent.resolve() != path.parent:
        raise ValidationError("SQLite maintenance requires a directory without symbolic links")


def _private_file(path: Path, *, create: bool, tighten: bool = False) -> int:
    if not hasattr(os, "O_NOFOLLOW"):
        raise ValidationError("SQLite credential maintenance requires POSIX private files")
    fd = os.open(
        path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_CREAT if create else 0), 0o600,
    )
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
            raise ValidationError("SQLite file must be an owner-controlled regular file")
        if stat.S_IMODE(info.st_mode) != 0o600:
            if not tighten or info.st_mode & 0o022:
                raise ValidationError("SQLite file must be owner-only (0600)")
            os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def credential_lease(key_path: str, *, initialize: bool):
    """Fail immediately on contention. Retain the inode across process restarts."""
    import fcntl

    target = Path(os.path.abspath(key_path + ".maintenance.lock"))
    _check_directory(target)
    fd = _private_file(target, create=initialize)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValidationError(
                "SQLite credential initialization or maintenance is busy"
            ) from None
        token = sqlite_open_mode.set("initialize" if initialize else "existing")
        try:
            yield
        finally:
            sqlite_open_mode.reset(token)
    finally:
        os.close(fd)


def open_private_sqlite(
    path: str, *, initialize: bool, legacy_audit: bool = False,
) -> sqlite3.Connection:
    target = Path(os.path.abspath(path))
    _check_directory(target)
    os.close(_private_file(target, create=initialize, tighten=initialize and legacy_audit))
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = Path(str(target) + suffix)
        try:
            info = sidecar.lstat()
        except FileNotFoundError:
            continue
        # The writer may unlink its rollback journal as it commits. Validate the metadata
        # in one operation instead of inspecting a journal descriptor after it was unlinked.
        if not info.st_nlink:
            continue
        private = info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o600
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not private:
            raise ValidationError("SQLite sidecar must be an owner-only regular file")
    # SQLite may create its own private sidecars. Do not change the established journal mode.
    return sqlite3.connect(f"{target.as_uri()}?mode=rw", uri=True, check_same_thread=False)
