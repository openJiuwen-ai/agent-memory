# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""File locks and private directories shared by the local service and the Portal.

The platform-specific primitives live next to the Portal IPC transport
(``portal/_posix_ipc`` / ``portal/_windows_ipc``); this module owns the
cross-platform contract: a non-blocking lock with a bounded wait, a context
manager, and the private-directory check. The Windows Local import storage
helpers reject calls on other platforms before delegating.
"""

from __future__ import annotations

import errno
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path

if sys.platform == "win32":
    from jiuwen_memory_entry.portal import _windows_ipc as _ipc
else:
    from jiuwen_memory_entry.portal import _posix_ipc as _ipc


_CLEANUP_DEADLINE: ContextVar[float | None] = ContextVar("cleanup_deadline", default=None)


@contextmanager
def _cleanup_window(deadline: float) -> Iterator[None]:
    """Limit waits in nested host writers to one Swarm shutdown budget."""
    token = _CLEANUP_DEADLINE.set(deadline)
    try:
        yield
    finally:
        _CLEANUP_DEADLINE.reset(token)


def _cleanup_wait() -> float:
    deadline = _CLEANUP_DEADLINE.get()
    return max(0.0, deadline - time.monotonic()) if deadline is not None else 0.0


def _busy_file(error: OSError) -> bool:
    winerror = getattr(error, "winerror", None)
    return error.errno in {errno.EBUSY, errno.EAGAIN} or winerror in {32, 33}


def _retryable_contention(error: Exception) -> bool:
    if not isinstance(error, OSError) or not _cleanup_wait():
        return False
    # Windows can report access denied for a blocked replace or unlink during cleanup.
    return _busy_file(error) or getattr(error, "winerror", None) == 5


def _retry_busy_file(operation):
    """Re-read ownership under the file lock before retrying a failed write."""
    @wraps(operation)
    def attempt(*args, **kwargs):
        while True:
            try:
                return operation(*args, **kwargs)
            except OSError as exc:
                if not _retryable_contention(exc):
                    raise
                time.sleep(min(0.05, _cleanup_wait()))

    return attempt


def private_directory(path: Path) -> Path:
    """Create (or verify) a directory readable only by the current user."""
    return _ipc.private_directory(path)


def _require_windows_private_storage() -> None:
    if sys.platform != "win32":
        raise NotImplementedError(
            "Windows Local import storage helpers are only supported on Windows"
        )


def initialize_private_directory(path: Path) -> Path:
    """On Windows, create a private directory without changing an existing one."""
    _require_windows_private_storage()
    return _ipc.initialize_private_directory(path)


def verify_private_directory(path: Path, *, optional: bool = False) -> Path | None:
    """On Windows, verify a private directory without modifying it."""
    _require_windows_private_storage()
    return _ipc.verify_private_directory(path, optional=optional)


def verify_private_file(path: Path, *, optional: bool = False) -> Path | None:
    """On Windows, verify a private file without modifying it; optionally accept a missing path."""
    _require_windows_private_storage()
    return _ipc.verify_private_file(path, optional=optional)


def acquire_file_lock(path: Path, *, timeout: float, conflict_message: str) -> int:
    """Take an exclusive lock on ``path``, waiting at most ``timeout`` seconds."""
    descriptor = _ipc.open_lock(path)
    try:
        deadline = time.monotonic() + timeout
        cleanup_deadline = _CLEANUP_DEADLINE.get()
        if cleanup_deadline is not None:
            deadline = min(deadline, cleanup_deadline)
        while True:
            try:
                _ipc.lock(descriptor)
                return descriptor
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    # Lazy import keeps this helper importable from short-lived host
                    # hooks without pulling the kernel; only the conflict path pays.
                    from jiuwen_memory.api import ConflictError

                    raise ConflictError(message=conflict_message) from None
                time.sleep(min(0.025, remaining))
    except BaseException:
        os.close(descriptor)
        raise


@contextmanager
def file_lock(
    path: Path, *, timeout: float = 0, conflict_message: str = "lock is already held"
) -> Iterator[int]:
    """Exclusive lock held for the duration of the ``with`` block."""
    descriptor = acquire_file_lock(
        path, timeout=timeout, conflict_message=conflict_message
    )
    try:
        yield descriptor
    finally:
        release_file_lock(descriptor)


def release_file_lock(descriptor: int) -> None:
    """Release a descriptor returned by :func:`acquire_file_lock`."""
    _ipc.close_lock(descriptor)


def source_sync_lock_path(home, source_key: str) -> Path:
    """One execution lock for every importer of the same host history."""
    return private_directory(home.data_dir / "source-sync") / f"{source_key}.lock"
