# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Durable status and bounded background execution for local sync tasks."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import closing
from pathlib import Path

from jiuwen_memory.api import ConflictError
from jiuwen_memory_entry.local.sync.plan import PlanChanged

logger = logging.getLogger(__name__)

_TASK_ID = re.compile(r"[a-f0-9]{32}")
_MAX_ACTIVE = 2
_TASK_RETENTION_SECONDS = 30 * 24 * 60 * 60


class SyncTaskError(Exception):
    """A sync task could not be accepted or queried."""


class _SyncInterrupted(Exception):
    """The managed service stopped between two items."""


class SyncTaskStore:
    """SQLite-backed task state; task results survive a client or service restart."""

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS local_sync_task (
                    id TEXT PRIMARY KEY,
                    install_id TEXT NOT NULL,
                    plan_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    progress TEXT NOT NULL DEFAULT '{}',
                    result TEXT NOT NULL DEFAULT '{}',
                    error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS local_sync_task_install_state "
                "ON local_sync_task(install_id, state)"
            )
            now = time.time()
            db.execute(
                "UPDATE local_sync_task SET state='interrupted', "
                "progress='{\"phase\":\"interrupted\"}', "
                "error='service restarted before task completed', updated_at=? "
                "WHERE state IN ('queued', 'running')",
                (now,),
            )
            db.execute(
                "DELETE FROM local_sync_task WHERE state NOT IN ('queued', 'running') "
                "AND updated_at < ?",
                (now - _TASK_RETENTION_SECONDS,),
            )
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            logger.debug("Could not tighten sync task database permissions", exc_info=True)

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=30.0)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _view(row):
        if row is None:
            return None
        try:
            result = json.loads(row["result"])
        except (TypeError, ValueError):
            result = {}
        try:
            progress = json.loads(row["progress"])
        except (TypeError, ValueError):
            progress = {}
        return {
            "task_id": row["id"],
            "plan_id": row["plan_id"],
            "state": row["state"],
            "progress": progress,
            "result": result,
            "error": row["error"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def get(self, task_id: str, install_id: str):
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM local_sync_task WHERE id=? AND install_id=?",
                (task_id, install_id),
            ).fetchone()
        return self._view(row)

    @staticmethod
    def _check_identity(row, install_id: str, plan_id: str) -> None:
        if row["install_id"] != install_id or row["plan_id"] != plan_id:
            raise SyncTaskError("task id is already in use")

    def existing(self, task_id: str, install_id: str, plan_id: str):
        """Validate a replay even after its frozen plan has been consumed."""
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM local_sync_task WHERE id=?", (task_id,),
            ).fetchone()
        if row is not None:
            self._check_identity(row, install_id, plan_id)
        return self._view(row)

    def create(self, task_id: str, install_id: str, plan_id: str):
        now = time.time()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM local_sync_task WHERE id=?", (task_id,)
            ).fetchone()
            if row is not None:
                self._check_identity(row, install_id, plan_id)
                return self._view(row), False
            active_install = db.execute(
                "SELECT id FROM local_sync_task WHERE install_id=? "
                "AND state IN ('queued', 'running') LIMIT 1",
                (install_id,),
            ).fetchone()
            if active_install is not None:
                raise SyncTaskError(
                    f"sync task {active_install['id']} is already active for this install"
                )
            active_count = db.execute(
                "SELECT COUNT(*) FROM local_sync_task WHERE state IN ('queued', 'running')"
            ).fetchone()[0]
            if int(active_count) >= _MAX_ACTIVE:
                raise SyncTaskError("sync task capacity is full; retry when a task completes")
            db.execute(
                "INSERT INTO local_sync_task "
                "(id, install_id, plan_id, state, progress, result, error, created_at, updated_at) "
                "VALUES (?, ?, ?, 'queued', '{\"phase\":\"queued\"}', '{}', '', ?, ?)",
                (task_id, install_id, plan_id, now, now),
            )
            row = db.execute(
                "SELECT * FROM local_sync_task WHERE id=?", (task_id,)
            ).fetchone()
            db.commit()
        return self._view(row), True

    def update_state(
        self, task_id: str, state: str, *, result=None, error="", progress=None,
    ) -> None:
        serialized = json.dumps(result or {}, ensure_ascii=False, separators=(",", ":"))
        progress_json = json.dumps(
            progress or {"phase": state}, ensure_ascii=False, separators=(",", ":")
        )
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE local_sync_task SET state=?, progress=?, result=?, error=?, "
                "updated_at=? WHERE id=?",
                (state, progress_json, serialized, error, time.time(), task_id),
            )

    def update_progress(self, task_id: str, completed: int, total: int) -> None:
        progress = json.dumps(
            {"phase": "processing_sources", "completed": completed, "total": total},
            separators=(",", ":"),
        )
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE local_sync_task SET progress=?, updated_at=? WHERE id=? "
                "AND state='running'",
                (progress, time.time(), task_id),
            )


class SyncTaskManager:
    """Bounded worker pool tied to one LocalService runtime cycle."""

    def __init__(self, store: SyncTaskStore, *, stopping: Callable[[], bool] | None = None):
        self.store = store
        self._stopping = stopping
        self._lock = threading.RLock()
        self._executor: ThreadPoolExecutor | None = None
        self._futures: dict[str, Future] = {}
        self.start()

    def start(self) -> None:
        with self._lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=_MAX_ACTIVE, thread_name_prefix="local-sync"
                )

    @property
    def active(self) -> bool:
        with self._lock:
            return bool(self._futures)

    def submit(
        self,
        task_id: str,
        install_id: str,
        plan_id: str,
        run: Callable[[Callable[[int, int], None]], dict],
    ):
        if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
            raise SyncTaskError("invalid task id")
        with self._lock:
            if self._executor is None:
                raise SyncTaskError("sync task service is restarting")
            task, created = self.store.create(task_id, install_id, plan_id)
            if not created:
                return task
            try:
                future = self._executor.submit(self._run, task_id, run)
            except RuntimeError as exc:
                self.store.update_state(
                    task_id, "interrupted", error="service is restarting"
                )
                raise SyncTaskError("sync task service is restarting") from exc
            self._futures[task_id] = future
            future.add_done_callback(lambda done: self._forget(task_id, done))
        return task

    def _run(
        self, task_id: str,
        run: Callable[[Callable[[int, int], None]], dict],
    ) -> None:
        completed_count = 0
        total = 0
        last_progress_at = 0.0
        try:
            self.store.update_state(
                task_id,
                "running",
                progress={"phase": "scanning"},
            )

            def report_progress(done: int, count: int) -> None:
                nonlocal completed_count, last_progress_at, total
                total = max(0, count)
                completed_count = max(completed_count, min(max(0, done), total))
                if done < count and self._stopping and self._stopping():
                    raise _SyncInterrupted()
                now = time.monotonic()
                if done < count and now - last_progress_at < 0.5:
                    return
                self.store.update_progress(task_id, completed_count, total)
                last_progress_at = now

            if self._stopping and self._stopping():
                raise _SyncInterrupted()
            result = run(report_progress)
            if self._stopping and self._stopping():
                failures = result.get("failed", [])
                if any(reason == "SyncAuthorizationChanged" for _, reason in failures):
                    raise _SyncInterrupted()
            failed = (
                bool(result.get("failed"))
                or bool(result.get("unconfirmed"))
                or any("unconfirmed" in item for item in result.get("truncated", []))
            )
            state = "partial" if failed else "completed"
            self.store.update_state(
                task_id,
                state,
                result=result,
                progress={
                    "phase": state,
                    "completed": total if state == "completed" else completed_count,
                    "total": total,
                },
            )
        except _SyncInterrupted:
            self.store.update_state(
                task_id, "interrupted", error="service stopped during sync",
                progress={"phase": "interrupted", "completed": completed_count, "total": total},
            )
        except Exception as exc:  # noqa: BLE001 - persist task outcome for later polling
            logger.exception("Local sync task %s failed", task_id)
            result = {"failed": [["", type(exc).__name__]]}
            if isinstance(exc, ConflictError):
                result.update(retryable=True, message=str(exc))
            elif isinstance(exc, PlanChanged):
                result.update(retryable=False, changed=True, message=str(exc))
            self.store.update_state(
                task_id,
                "failed",
                result=result,
                error=type(exc).__name__,
                progress={
                    "phase": "failed",
                    "completed": completed_count,
                    "total": total,
                },
            )

    def _forget(self, task_id: str, future: Future) -> None:
        with self._lock:
            if self._futures.get(task_id) is future:
                self._futures.pop(task_id, None)

    def existing(self, task_id: str, install_id: str, plan_id: str):
        if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
            raise SyncTaskError("invalid task id")
        return self.store.existing(task_id, install_id, plan_id)

    def get(self, task_id: str, install_id: str):
        if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
            return None
        return self.store.get(task_id, install_id)

    def pause(self, *, on_wait: Callable[[], None] | None = None) -> None:
        """Stop accepting work, interrupt queued jobs, and drain running jobs."""
        with self._lock:
            executor = self._executor
            if executor is None:
                return
            self._executor = None
            futures = tuple(self._futures.items())
            cancelled = [
                task_id for task_id, future in futures if future.cancel()
            ]
        for task_id in cancelled:
            self.store.update_state(
                task_id, "interrupted", error="service restarted before task started"
            )
        if on_wait:
            # A Worker can disappear while a reload is waiting on a running model call.
            running = {future for _, future in futures if not future.done()}
            while running:
                on_wait()
                _, running = wait(running, timeout=0.1)
        executor.shutdown(wait=True, cancel_futures=True)

    def close(self) -> None:
        self.pause()
