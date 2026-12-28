# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Browser-authorized host memory imports into the current HTTP Runtime."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import re
import sqlite3
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from dataclasses import field as dataclass_field
from functools import partial
from pathlib import Path

from jiuwen_memory.api import (
    BackendError,
    ConflictError,
    EgressInventory,
    NotFoundError,
    PermissionDeniedError,
    RequestSecurityContext,
    Scope,
    ValidationError,
)
from jiuwen_memory_entry.local.http_agents import AgentImportBusyError, AgentImportStorageError
from jiuwen_memory_entry.local.locks import (
    file_lock,
    initialize_private_directory,
    private_directory,
    source_sync_lock_path,
    verify_private_directory,
    verify_private_file,
)
from jiuwen_memory_entry.local.portal_catalog import ImportSource, SourceProbeError
from jiuwen_memory_entry.local.sync.access import SourceAccess
from jiuwen_memory_entry.local.sync.engine import SyncEngine
from jiuwen_memory_entry.local.sync.grant import SyncGrant, change_grant, new_grant
from jiuwen_memory_entry.local.sync.ledger import (
    PORTAL_LEDGER_NAMESPACE,
    SyncLedger,
    ledger_install_id,
)
from jiuwen_memory_entry.local.sync.model import SyncReport
from jiuwen_memory_entry.local.sync.plan import PlanChanged, SyncPlan
from jiuwen_memory_entry.local.sync.readers import READERS

logger = logging.getLogger(__name__)
_WINDOWS_STORAGE = sys.platform == "win32"

_PLAN_TTL = 600
_MAX_PLANS = 32
_MAX_QUEUED = 20
_TRUNCATED_SOURCES_KEY = "_truncated_sources"
_RETRY_GRANT_KEY = "_retry_grant_fingerprint"
_SOURCE_CHANGED = "Agent import source changed; reopen import options"
_SOURCE_PROBE_FAILED = "Agent import source probe failed"
_AUTHORIZATION_CHANGED = "Agent import authorization changed; preview again"
_READERS_CHANGED = "Agent import readers changed; preview again"
_EGRESS_CHANGED = "import data destinations changed"
_SOURCE_KEY = re.compile(r"[a-f0-9]{64}")
_PLAN_ID = re.compile(r"[a-f0-9]{32}")
_REQUEST_FIELDS = {
    "options": set(),
    "preview": {
        "source_id", "types", "root_ids", "retry_job_id", "reextract", "reimport_unconfirmed",
        "plan_id",
    },
    "apply": {"plan_id"},
    "status": {"job_id"},
}

_JOBS_TABLE = """
CREATE TABLE IF NOT EXISTS portal_import_job (
    id TEXT PRIMARY KEY, install_id TEXT NOT NULL, target TEXT NOT NULL,
    started_at REAL NOT NULL, state TEXT NOT NULL,
    manifest TEXT NOT NULL, summary TEXT NOT NULL
)
"""
_GRANT_TABLE = """
CREATE TABLE IF NOT EXISTS portal_import_grant (
    install_id TEXT NOT NULL, target TEXT NOT NULL, grant TEXT NOT NULL,
    PRIMARY KEY (install_id, target)
)
"""


def _storage_access_failed(exc):
    if isinstance(exc, OSError):
        return exc.errno in {errno.EACCES, errno.EPERM}
    code = getattr(exc, "sqlite_errorcode", None)
    return code is not None and code & 0xff in {sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN}


@dataclass(frozen=True)
class _Preview:
    plan: SyncPlan
    grant: SyncGrant
    replacements: frozenset[str]
    summary: dict
    egress: list[dict]
    truncated_sources: frozenset[str]
    retry_writes: dict[str, str] | None = None
    reimport_targets: dict[str, tuple[str, str]] | None = None
    reextract: str | None = None
    prior_grant: SyncGrant | None = None


@dataclass(frozen=True)
class _ImportSecurity:
    write: RequestSecurityContext
    management: RequestSecurityContext


@dataclass(frozen=True)
class _Retry:
    writes: dict[str, str]
    egress_fingerprint: str | None


def _fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _plan_changed_reason(exc: PlanChanged) -> str:
    # A diff can contain source paths and item identifiers. Only log known messages.
    if exc.diff in (_SOURCE_CHANGED, _AUTHORIZATION_CHANGED, _READERS_CHANGED, _EGRESS_CHANGED):
        return exc.diff
    if exc.diff == "import preview could not be verified":
        return "import read issues changed"
    if exc.diff is not None:
        return "import plan changed"
    return f"added={len(exc.added)} changed={len(exc.changed)} removed={len(exc.removed)}"


def _root_choices(sources: ImportSource) -> dict[str, str]:
    if sources.host != "workbuddy" or not sources.roots or not sources.types:
        return {}
    choices = {}
    for root in (*sources.roots, *sources.workbuddy_projects):
        choices[_fingerprint([sources.install_id, root])] = root
    return choices


def _covers_grant(sources: ImportSource, grant: SyncGrant) -> bool:
    """A partial scan can still confirm every root and type selected for this job."""
    choices = _root_choices(sources)
    available = choices.values() if choices else sources.roots
    return set(grant.roots).issubset(available) and grant.types.issubset(sources.types)


def _select_roots(payload: dict, choices: dict[str, str]) -> tuple[str, ...]:
    """Resolve only IDs from the same installation's current source inventory."""
    ids = payload["root_ids"]
    if not choices or not isinstance(ids, list) or not ids:
        raise ValidationError("select at least one available WorkBuddy source")
    if len(ids) > len(choices) or not all(isinstance(key, str) and key in choices for key in ids):
        raise ValidationError("invalid WorkBuddy source selection")
    selected = set(ids)
    if len(selected) != len(ids):
        raise ValidationError("duplicate WorkBuddy source selection")
    return tuple(path for key, path in choices.items() if key in selected)


def _summary(report: SyncReport) -> dict:
    return {
        "added": report.added,
        "updated": report.updated,
        "already_imported": report.already_imported,
        "previously_without_output": report.previously_without_output,
        "processed_sessions_with_output": report.processed_sessions_with_output,
        "skipped": report.skipped - report.already_imported - report.previously_without_output,
        "failed": len(report.failed),
        "unconfirmed": report.total_unconfirmed,
        "truncated": len(set(report.truncated)),
    }


@dataclass(frozen=True)
class _ImportTask:
    plan_id: str
    install_id: str
    target: str
    target_install_id: str | None
    run: Callable[[], None]
    done: threading.Event = dataclass_field(
        default_factory=threading.Event, compare=False, repr=False,
    )


@dataclass(frozen=True)
class _ImportClose:
    stopped: tuple[_ImportTask, ...]
    current: _ImportTask | None


class _StrictStorageLedger:
    """Map storage access failures without changing the shared ledger."""

    def __init__(self, ledger, guard):
        self._ledger = ledger
        self._guard = guard

    def __getattr__(self, name):
        value = getattr(self._ledger, name)
        if not callable(value):
            return value

        def guarded(*args, **kwargs):
            with self._guard():
                return value(*args, **kwargs)

        return guarded


class PortalImportActivity:
    """Serve one Portal-wide FIFO while keeping each target's jobs independent."""

    def __init__(self):
        self.lock = threading.RLock()
        self._changed = threading.Condition(self.lock)
        self._queue: deque[_ImportTask] = deque()
        self._current: _ImportTask | None = None
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="portal-import")
        self._closed = False
        self._drain_pending = False
        self.reload_pending = False
        self.restoring = False
        self._disconnecting: set[str] = set()

    def close(self):
        with self.lock:
            if self._closed:
                return
            self._closed = True
            self._changed.notify_all()
        self._executor.shutdown(wait=True, cancel_futures=True)

    def enqueue(self, task: _ImportTask):
        with self.lock:
            if (
                not self._accepts(task.install_id, task.target)
                or task.target_install_id in self._disconnecting
            ):
                raise AgentImportBusyError()
            if not self._drain_pending:
                # The drain takes this same lock. Publish the task only if submit succeeds.
                self._executor.submit(self._drain)
                self._drain_pending = True
            self._queue.append(task)
            self._changed.notify_all()

    def accepts(self, install_id: str, target: str) -> bool:
        with self.lock:
            return self._accepts(install_id, target)

    def _accepts(self, install_id: str, target: str) -> bool:
        if self._closed or self.reload_pending or len(self._queue) >= _MAX_QUEUED:
            return False
        return not self.has_target_job(install_id, target)

    def has_target_job(self, install_id: str, target: str) -> bool:
        with self.lock:
            tasks = (() if self._current is None else (self._current,)) + tuple(self._queue)
            return any(
                task.install_id == install_id and task.target == target for task in tasks
            )

    def has_job(self, job_id: str) -> bool:
        with self.lock:
            return (
                self._current is not None and self._current.plan_id == job_id
            ) or any(task.plan_id == job_id for task in self._queue)

    def queue_position(self, job_id: str, target: str) -> int | None:
        with self.lock:
            position = 1
            if self._current is not None and self._current.target == target:
                if self._current.plan_id == job_id:
                    return position
                position += 1
            for task in self._queue:
                if task.target != target:
                    continue
                if task.plan_id == job_id:
                    return position
                position += 1
        return None

    def busy(self) -> bool:
        with self.lock:
            return self._current is not None or bool(self._queue)

    def disconnecting(self, install_id: str | None) -> bool:
        with self.lock:
            return bool(install_id and install_id in self._disconnecting)

    def _target_busy(self, install_id: str) -> bool:
        tasks = (() if self._current is None else (self._current,)) + tuple(self._queue)
        return any(task.target_install_id == install_id for task in tasks)

    @contextmanager
    def before_disconnect(self, install_id: str):
        with self.lock:
            self._disconnecting.add(install_id)
        try:
            with self.lock:
                while self._target_busy(install_id):
                    self._changed.wait()
            yield
        finally:
            with self.lock:
                self._disconnecting.discard(install_id)
                self._changed.notify_all()

    def stop_target(self, target: str) -> tuple[list[_ImportTask], _ImportTask | None]:
        with self.lock:
            stopped = [task for task in self._queue if task.target == target]
            if stopped:
                self._queue = deque(task for task in self._queue if task.target != target)
            current = (
                self._current
                if self._current is not None and self._current.target == target
                else None
            )
            self._changed.notify_all()
            return stopped, current

    def prepare_close(self, managers):
        with self.lock:
            return [(manager, manager.prepare_close()) for manager in managers]

    @staticmethod
    def finish_close(prepared):
        for manager, close_state in prepared:
            manager.interrupt_queued(close_state)
        for manager, close_state in prepared:
            manager.wait_closed(close_state)

    def _drain(self):
        while True:
            with self.lock:
                if self._closed or not self._queue:
                    self._drain_pending = False
                    return
                task = self._queue.popleft()
                self._current = task
            try:
                task.run()
            except Exception:  # noqa: BLE001 - one failed task must not stop the FIFO
                logger.exception("Portal import task %s failed", task.plan_id)
            finally:
                with self.lock:
                    if self._current is task:
                        self._current = None
                    self._changed.notify_all()
                task.done.set()


class PortalAgentImports:
    def __init__(
        self, home, target, api, authorize, *, memory_settings=None, configuration=None,
        activity=None, shared_scope: Scope | None = None, readers=None,
    ):
        self._home = home
        self._http = target
        self._scope = target.memory_scope
        self._import_scope = shared_scope or self._scope
        self._shared_import = shared_scope is not None
        target_identity = {
            "scope": asdict(self._scope),
            "install_id": self._http.target_install_id,
        }
        self._target = f"portal:{_fingerprint(target_identity)}"
        self._api = api
        self._authorize = authorize
        self._memory_settings = memory_settings
        self._configuration = configuration
        self._db = home.data_dir / "portal-import" / "local_sync.db"
        self._ledger_db = (
            home.data_dir / "local_sync.db" if self._shared_import else self._db
        )
        self._ledger_namespace = PORTAL_LEDGER_NAMESPACE if self._shared_import else ""
        self._grant_target = (
            self._import_scope.space if self._shared_import else self._target
        )
        self._readers = readers
        self._activity = activity or PortalImportActivity()
        self._owns_activity = activity is None
        self._lock = self._activity.lock
        self._plans: dict[str, _Preview] = {}
        self._closed = False
        self._strict_storage = (
            _WINDOWS_STORAGE and self._http.requires_private_import_storage
        )
        self._recovery_blocked = False
        try:
            if self._strict_storage:
                self._check_storage(self._db)
            if self._db.is_file():
                self._recover_jobs()
        except AgentImportStorageError:
            self._recovery_blocked = True
        except (OSError, sqlite3.OperationalError) as exc:
            if not self._strict_storage or not _storage_access_failed(exc):
                raise
            logger.warning("Agent import recovery cannot access storage: %s", exc)
            self._recovery_blocked = True

    def _recover_jobs(self):
        if not self._db.is_file():
            return
        with closing(self._open_db()) as db, db:
            if self._strict_storage:
                if not _jobs_exist(db):
                    return
            else:
                db.execute(_JOBS_TABLE)
                db.execute(_GRANT_TABLE)
            for job in db.execute(
                "SELECT * FROM portal_import_job "
                "WHERE state IN ('queued', 'running') AND target=?",
                (self._target,),
            ).fetchall():
                if not self._activity.has_job(job["id"]):
                    self._save_result(db, job, "interrupted")

    def prepare_close(self) -> _ImportClose:
        with self._lock:
            if self._closed:
                return _ImportClose((), None)
            self._closed = True
            stopped, current = self._activity.stop_target(self._target)
            return _ImportClose(tuple(stopped), current)

    def interrupt_queued(self, close_state: _ImportClose):
        for task in close_state.stopped:
            try:
                self._finish_job(task.plan_id, "interrupted")
            except Exception:  # noqa: BLE001 - reload must still wait for the running task
                logger.exception("Could not interrupt queued Portal import %s", task.plan_id)

    def wait_closed(self, close_state: _ImportClose):
        if close_state.current is not None:
            close_state.current.done.wait()
        if self._owns_activity:
            self._activity.close()

    def close(self):
        close_state = self.prepare_close()
        try:
            self.interrupt_queued(close_state)
        finally:
            self.wait_closed(close_state)

    def matches_scope(self, write_scope) -> bool:
        return write_scope is None or write_scope == self._scope

    def _reader_rows(self, security) -> list[dict]:
        if not self._shared_import or self._readers is None:
            return []
        rows = self._readers(security.management)
        return rows if isinstance(rows, list) else []

    @staticmethod
    def _reader_snapshot(rows: list[dict]) -> tuple[str, ...]:
        return tuple(_fingerprint(row) for row in rows)

    @contextmanager
    def _storage_guard(self):
        if not self._strict_storage:
            yield
            return
        try:
            yield
        except (OSError, sqlite3.OperationalError) as exc:
            if not _storage_access_failed(exc):
                raise
            self._storage_error(exc)

    def _visible_members(self, security) -> tuple[str, ...]:
        return self._reader_snapshot(self._reader_rows(security))

    def _target_info(self) -> dict | None:
        if not self._shared_import:
            return None
        return {"org": self._import_scope.org, "space": self._import_scope.space}

    def _ledger_grant(self, install_id, grant):
        if not self._shared_import:
            return grant
        stable_id = _fingerprint(
            [
                "portal-shared",
                self._import_scope.org,
                install_id,
                self._grant_target,
            ]
        )[:32]
        return replace(grant, grant_id=stable_id, version=1)

    def request(self, payload, write_security, write_scope, *, management_security=None):
        if not self.matches_scope(write_scope):
            raise PermissionDeniedError(message="Portal is bound to a different memory scope")
        if not isinstance(payload, dict):
            raise ValidationError("expected an Agent import request")
        action = payload.get("action")
        if not isinstance(action, str) or action not in _REQUEST_FIELDS:
            raise ValidationError("unknown Agent import action")
        if payload.keys() - ({"action", "source_key"} | _REQUEST_FIELDS[action]):
            raise ValidationError("unexpected Agent import fields")
        operation = "read" if action in {"options", "status"} else "write"
        if not self._authorize(write_security, operation):
            raise PermissionDeniedError(message="Agent import access denied")
        security = _ImportSecurity(write_security, management_security or write_security)
        key = payload.get("source_key", "")
        if not isinstance(key, str) or not _SOURCE_KEY.fullmatch(key):
            raise ValidationError("expected a history source key")
        if action == "status":
            job_id = payload.get("job_id")
            if job_id is not None and (
                not isinstance(job_id, str) or not _PLAN_ID.fullmatch(job_id)
            ):
                raise ValidationError("invalid Agent import job ID")
            job = self._job(key, job_id)
            if job_id is not None and job is None:
                raise NotFoundError(message="Agent import job not found")
            return {"job": self._job_view(job)}
        if action == "apply":
            return self._apply(key, payload.get("plan_id"), security)
        if action == "options":
            sources = self._http.source_roots(self._home, key)
        else:
            try:
                sources = self._http.source_roots(self._home, key, raise_on_failure=True)
            except SourceProbeError as exc:
                raise BackendError(_SOURCE_PROBE_FAILED) from exc
        if sources is None:
            if action == "options":
                unconfirmed_count = 0
                try:
                    job = self._job(key)
                except AgentImportStorageError:
                    job = None
                    unconfirmed_count = None
                return {
                    "roots": [], "types": [], "job": self._job_view(job),
                    "unconfirmed_count": unconfirmed_count,
                }
            raise ConflictError(message=_SOURCE_CHANGED)
        roots, types = sources.roots, sources.types
        choices = _root_choices(sources)
        source_id = _fingerprint([key, roots, types, choices])
        if action == "options":
            return self._options(sources, security, source_id, choices)
        if payload.get("source_id") != source_id:
            if sources.incomplete:
                raise BackendError(_SOURCE_PROBE_FAILED)
            raise ConflictError(message=_SOURCE_CHANGED)
        if "reimport_unconfirmed" in payload or "plan_id" in payload:
            if payload.get("reimport_unconfirmed") is not True or payload.keys() & {
                "types", "root_ids", "reextract", "retry_job_id",
            }:
                raise ValidationError("invalid unconfirmed import selection")
            return self._unconfirmed_preview(sources, payload, security)
        if "retry_job_id" in payload:
            job_id = payload["retry_job_id"]
            if (
                payload.keys() & {"types", "reextract", "root_ids"}
                or not isinstance(job_id, str) or not _PLAN_ID.fullmatch(job_id)
            ):
                raise ValidationError("expected an Agent import job ID for retry")
            return self._retry_preview(sources, job_id, security)
        if "root_ids" in payload:
            roots = _select_roots(payload, choices)
        if "reextract" in payload:
            mode = payload["reextract"]
            has_sessions = bool(roots) and "session_turn" in types
            if (
                "types" in payload or mode not in ("without_output", "with_output")
                or not has_sessions
            ):
                raise ValidationError("expected an available conversation re-extraction mode")
            return self._preview(
                sources, roots, frozenset({"session_turn"}), security, reextract=mode,
            )
        requested = payload.get("types")
        valid_selection = (
            isinstance(requested, list) and bool(requested)
            and all(isinstance(kind, str) and kind in types for kind in requested)
        )
        if not valid_selection or not roots:
            raise ValidationError("select supported Agent memory types")
        return self._preview(sources, roots, frozenset(requested), security)

    def job_snapshot(self, source_keys, *, limit=20) -> tuple[dict, list[dict]]:
        ids = tuple(set(source_keys))
        if not ids:
            return {}, []
        try:
            if self._strict_storage:
                self._check_job_storage()
            if not self._db.is_file():
                return {}, []
            with self._storage_guard(), closing(self._open_db()) as db:
                if not _jobs_exist(db):
                    return {}, []
                marks = ",".join("?" for _ in ids)
                rows = db.execute(
                    "WITH ranked AS ("
                    "SELECT *, "
                    "row_number() OVER (PARTITION BY install_id ORDER BY started_at DESC) "
                    "AS latest_position, "
                    "row_number() OVER ("
                    "PARTITION BY CASE WHEN state IN ('queued', 'running') THEN 0 ELSE 1 END "
                    "ORDER BY CASE WHEN state='queued' THEN started_at END ASC, started_at DESC"
                    ") AS history_position "
                    f"FROM portal_import_job WHERE target=? AND install_id IN ({marks})"
                    ") SELECT * FROM ranked "
                    "WHERE latest_position=1 OR state IN ('queued', 'running') "
                    "OR history_position<=? "
                    "ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END, "
                    "CASE WHEN state='queued' THEN started_at END ASC, started_at DESC",
                    (self._target, *ids, limit),
                ).fetchall()
                jobs = {}
                for row in rows:
                    jobs[row["id"]] = self._job_view(self._job_result(row))
                latest = {
                    row["install_id"]: dict(jobs[row["id"]])
                    for row in rows if row["latest_position"] == 1
                }
                recent = [
                    jobs[row["id"]]
                    for row in rows
                    if row["state"] in {"queued", "running"} or row["history_position"] <= limit
                ]
                return latest, recent
        except AgentImportStorageError:
            if not self._strict_storage:
                raise
            return {}, []

    def latest_jobs(self, source_keys) -> dict:
        return self.job_snapshot(source_keys)[0]

    def recent_jobs(self, source_keys, *, limit=20) -> list[dict]:
        return self.job_snapshot(source_keys, limit=limit)[1]

    def _options(self, sources, security, source_id, choices):
        unconfirmed_count = None
        job = None
        try:
            job = self._job(sources.install_id, include_changed=False)
            unconfirmed_count = self._unconfirmed_count(sources.install_id)
        except AgentImportStorageError:
            pass  # Keep any readable job even when its separate ledger is unavailable.
        options = {
            "source_id": source_id,
            "roots": list(sources.roots),
            "types": list(sources.types),
            "egress": self._egress(security),
            "job": self._job_view(job),
            "unconfirmed_count": unconfirmed_count,
        }
        if choices:
            options["root_choices"] = [
                {"id": key, "path": path, "project": path != sources.roots[0]}
                for key, path in choices.items()
            ]
        if self._shared_import:
            options.update(
                target=self._target_info(),
                readers=self._reader_rows(security),
                profile_warning="profile" in sources.types,
            )
        return options

    def _egress(self, security):
        settings = deepcopy(self._memory_settings or {})
        if self._configuration is not None:
            fields = self._configuration.read(security=security.management)["fields"]
            for field in fields:
                if not field.get("effective_known"):
                    continue
                path = field["key"].split(".")
                if path[0] != "llm":
                    continue
                if path[-1] not in {"llm_base_url", "target"}:
                    continue
                llms = settings.setdefault("llm", {})
                spec = llms.setdefault(path[1], {})
                if isinstance(spec, str):
                    llms[path[1]] = spec = {"target": spec}
                if path[-1] == "target":
                    spec["target"] = field["effective"]
                else:
                    spec.setdefault("params", {})["llm_base_url"] = field["effective"]
        return [
            {"component": row.component, "destination": row.destination}
            for row in EgressInventory.from_settings(settings).rows
            if row.sends
        ]

    def _unconfirmed_count(self, install_id):
        grant = self._load_grant(install_id)
        if not grant or grant.revoked or grant.target_space != self._grant_target:
            return 0
        return len(self._unconfirmed_sources(install_id, grant))

    def _unconfirmed_sources(self, install_id, grant):
        """Current scope only. A newer job can have skipped every one of these rows."""
        ledger_grant = self._ledger_grant(install_id, grant)
        self._check_storage(self._ledger_db)
        if not self._ledger_db.is_file():
            return {}
        with self._storage_guard(), closing(
            SyncLedger(self._ledger_db, read_only=True, namespace=self._ledger_namespace)
        ) as ledger:
            rows = ledger.unconfirmed_sources(
                install_id, self._grant_target, ledger_grant.grant_id,
            )
        return {
            row.source_key: row for row in rows
            if row.root in grant.roots and row.item_id.partition("|")[0] in grant.types
        }

    def _confirmed_grant(self, install, security):
        grant = self._load_grant(install.install_id)
        if grant is None or grant.revoked or grant.target_space != self._grant_target:
            raise ConflictError(message=_AUTHORIZATION_CHANGED)
        if not _covers_grant(install, grant):
            if install.incomplete:
                raise BackendError(_SOURCE_PROBE_FAILED)
            raise ConflictError(message=_AUTHORIZATION_CHANGED)
        # Only WorkBuddy allows retrying a confirmed subset of the available roots.
        if install.host != "workbuddy" and grant.roots != install.roots:
            raise ConflictError(message=_AUTHORIZATION_CHANGED)
        if (
            self._shared_import
            and grant.visible_snapshot != self._visible_members(security)
        ):
            raise ConflictError(message=_READERS_CHANGED)
        return grant

    def _unconfirmed_preview(self, sources, payload, security):
        if "plan_id" in payload:
            # Reuse the exact scope the user just authorized for an ordinary preview.
            plan_id = payload["plan_id"]
            if not isinstance(plan_id, str) or not _PLAN_ID.fullmatch(plan_id):
                raise ValidationError("invalid Agent import plan ID")
            with self._lock:
                selection = self._plans.get(plan_id)
                self._check_pending(sources.install_id, selection)
            if (
                selection.reextract or selection.retry_writes is not None
                or selection.reimport_targets is not None
            ):
                raise ConflictError(message=_AUTHORIZATION_CHANGED)
            grant = selection.grant
            if not _covers_grant(sources, grant):
                if sources.incomplete:
                    raise BackendError(_SOURCE_PROBE_FAILED)
                raise ConflictError(message=_SOURCE_CHANGED)
            prior = selection.prior_grant
        else:
            grant = self._confirmed_grant(sources, security)
            prior = grant
        return self._preview(
            sources, grant.roots, grant.types, security, reimport=True,
            authorization=(prior, grant),
        )

    def _retry_preview(self, install, job_id, security):
        grant = self._confirmed_grant(install, security)
        latest = self._job(install.install_id, include_changed=False)
        if (
            not latest or latest["job_id"] != job_id
            or latest["state"] not in {"partial", "interrupted"}
        ):
            raise ConflictError(message="Agent import result changed; preview again")
        with self._storage_guard(), closing(self._open_db()) as job_db:
            job = job_db.execute(
                "SELECT * FROM portal_import_job WHERE id=?", (job_id,)
            ).fetchone()
        manifest = json.loads(job["manifest"])
        summary = json.loads(job["summary"])
        if self._shared_import and summary.get(_RETRY_GRANT_KEY) != _fingerprint(grant.as_dict()):
            raise ConflictError(message=_AUTHORIZATION_CHANGED)
        ledger_grant = self._ledger_grant(install.install_id, grant)
        if self._strict_storage:
            self._check_storage(self._ledger_db)
        if not self._ledger_db.is_file():
            raise ConflictError(message="Agent import result changed; preview again")
        retry_writes = {}
        prefix = f"{ledger_grant.grant_id}|{self._grant_target}|"
        with self._storage_guard(), closing(self._open_ledger_db()) as db:
            candidates = db.execute(
                "SELECT root, item_id, digest FROM sync_source "
                "WHERE install_id=? AND target_space=? AND grant_id=? AND grant_version=? "
                "AND state='retryable' AND last_seen>=?",
                (ledger_install_id(self._ledger_namespace, install.install_id),
                 self._grant_target, ledger_grant.grant_id,
                 ledger_grant.version, job["started_at"]),
            )
            for row in candidates:
                key = f"{prefix}{row['root']}|{row['item_id']}"
                if key in manifest and manifest[key][0] == row["digest"]:
                    retry_writes[key] = row["digest"]
        return self._preview(
            install, grant.roots, grant.types, security,
            authorization=(grant, grant),
            retry=_Retry(retry_writes, summary.get("egress_fingerprint")),
        )

    def _preview(
        self, install, roots, types, security, *, retry: _Retry | None = None, reextract=None,
        reimport=False, authorization: tuple[SyncGrant | None, SyncGrant] | None = None,
    ):
        with self._lock:
            if self._closed:
                raise ConflictError(message="Agent import service is closing")
        if self._strict_storage:
            self._check_job_storage()
        current = self._load_grant(install.install_id)
        reader_rows = self._reader_rows(security) if self._shared_import else []
        readers = self._reader_snapshot(reader_rows)
        if authorization is not None:
            prior, grant = authorization
            if current != prior:
                raise ConflictError(message=_AUTHORIZATION_CHANGED)
            if self._shared_import and readers != grant.visible_snapshot:
                raise ConflictError(message=_READERS_CHANGED)
        elif current is None or current.revoked or current.target_space != self._grant_target:
            # The reader scope is pinned to the roots already checked by the source probe.
            grant = replace(
                new_grant(
                    [], types=set(types), target_space=self._grant_target,
                    visible_snapshot=list(readers) if self._shared_import else None,
                ),
                roots=roots,
            )
        else:
            changes = {}
            if reextract is None and (current.roots, current.types) != (roots, types):
                changes.update(roots=roots, types=set(types))
            elif reextract is not None and not (
                current.roots == roots and types <= current.types
            ):
                changes.update(roots=roots, types=set(types))
            if self._shared_import and current.visible_snapshot != readers:
                changes["visible_snapshot"] = list(readers)
            grant = change_grant(current, **changes) if changes else current
        retry_writes = retry.writes if retry is not None else None
        targets = None
        if reimport:
            candidates = self._unconfirmed_sources(install.install_id, grant)
            targets = {
                key: (row.op_id, row.digest) for key, row in candidates.items()
            }
        report, _ = self._run(
            install, grant, security, expected_grant=current,
            retry_writes=retry_writes, reextract=reextract, reimport_targets=targets,
        )
        summary = _summary(report)
        egress = self._egress(security)
        recheck_authorization = retry is not None or reimport
        if recheck_authorization and (
            any(code == "SyncAuthorizationChanged" for _, code in report.failed)
            or self._grant_conflict(
                install, current, security, reader_grant=grant, operation="read",
            ) is not None
        ):
            raise ConflictError(message=_AUTHORIZATION_CHANGED)
        if report.failed:
            return {"plan_id": None, **summary}
        if targets is not None:
            # An unavailable source cannot be authorized merely by reappearing in the FIFO.
            targets = {key: targets[key] for key in report.pending}
            summary.update(
                reimport_unconfirmed=True,
                unconfirmed_changed=sum(
                    digest != targets[key][1] for key, digest in report.pending.items()
                ),
                unconfirmed_kinds=sorted({
                    candidates[key].item_id.partition("|")[0] for key in targets
                }),
                unconfirmed_unavailable=len(candidates) - len(targets),
            )
        response = {
            "egress": egress, "target": self._target_info(), "readers": reader_rows,
            **summary,
        }
        if targets is not None and not targets:
            return {"plan_id": None, **response}
        ledger_grant = self._ledger_grant(install.install_id, grant)
        plan = SyncPlan(
            install_id=install.install_id,
            grant_id=ledger_grant.grant_id,
            grant_version=ledger_grant.version,
            target_space=self._grant_target, writes=report.pending,
            read_issues=report.read_issues, pending_only=True,
        )
        with self._lock:
            if self._closed:
                raise ConflictError(message="Agent import service is closing")
            cutoff = time.time() - _PLAN_TTL
            self._plans = {key: value for key, value in self._plans.items()
                           if value.plan.created_at >= cutoff}
            if len(self._plans) >= _MAX_PLANS:
                self._plans.pop(next(iter(self._plans)))
            self._plans[plan.plan_id] = _Preview(
                plan, grant, frozenset(report.replacements), summary, egress,
                frozenset(report.truncated_sources),
                retry_writes=retry_writes, reextract=reextract, reimport_targets=targets,
                prior_grant=current,
            )
        response["plan_id"] = plan.plan_id
        if retry is not None:
            response["retry_requires_confirmation"] = (
                retry.egress_fingerprint != _fingerprint(egress)
            )
        return response

    def _check_pending(self, source_key, preview):
        if self._activity.has_target_job(source_key, self._target):
            raise AgentImportBusyError()
        if self._closed or self._activity.reload_pending:
            raise ConflictError(message="Agent import service is closing")
        target_install_id = self._http.target_install_id
        if self._activity.disconnecting(target_install_id):
            raise ConflictError(message="Agent import destination is disconnecting")
        if (
            preview is None or preview.plan.install_id != source_key
            or time.time() - preview.plan.created_at > _PLAN_TTL
        ):
            raise ConflictError(message="Agent import plan expired; preview again")

    def _apply(self, source_key, plan_id, security):
        if not isinstance(plan_id, str) or not _PLAN_ID.fullmatch(plan_id):
            raise ValidationError("invalid Agent import plan ID")
        # Resolve the source outside the activity lock: Local probes use a subprocess.
        with self._lock:
            previous = self._job(source_key, plan_id)
            if previous is not None:
                return {"job": self._job_view(previous)}
            preview = self._plans.get(plan_id)
            self._check_pending(source_key, preview)
        probe_error = None
        try:
            sources = self._http.source_roots(self._home, source_key, raise_on_failure=True)
        except SourceProbeError as exc:
            # A concurrent confirmation may have created this job while the probe ran.
            sources = None
            probe_error = exc
        with self._lock:
            previous = self._job(source_key, plan_id)
            if previous is not None:
                return {"job": self._job_view(previous)}
            self._check_pending(source_key, preview)
            if self._plans.get(plan_id) is not preview:
                raise ConflictError(message="Agent import plan expired; preview again")
            if probe_error is not None:
                raise BackendError(_SOURCE_PROBE_FAILED) from probe_error
            if sources is None:
                raise ConflictError(message=_SOURCE_CHANGED)
            if not _covers_grant(sources, preview.grant):
                if sources.incomplete:
                    raise BackendError(_SOURCE_PROBE_FAILED)
                raise ConflictError(message=_SOURCE_CHANGED)
            if not self._authorize(security.write, "write"):
                raise PermissionDeniedError(message="Agent import access denied")
            self._start_import(sources, preview, security)
        return {"job": self._job_view(self._job(source_key, plan_id))}

    def _job_view(self, job):
        if job is None:
            return None
        # A terminal result can be committed before the worker releases its FIFO slot.
        position = None
        if job["state"] in {"queued", "running"}:
            position = self._activity.queue_position(job["job_id"], self._target)
        return {**job, "queue_position": position}

    def _start_import(self, install, preview, security):
        install_id = install.install_id
        plan_id = preview.plan.plan_id
        if preview.egress != self._egress(security):
            raise ConflictError(message="Agent import destinations changed; preview again")
        target_install_id = self._http.target_install_id or None
        with self._lock:
            self._check_pending(install_id, preview)
            if (
                self._shared_import
                and preview.grant.visible_snapshot != self._visible_members(security)
            ):
                raise ConflictError(message=_READERS_CHANGED)
            if not self._activity.accepts(install_id, self._target):
                raise AgentImportBusyError()
            if self._strict_storage:
                self._create_job_with_grant(install_id, preview)
            else:
                self._create_job(preview, state="queued")
                try:
                    self._save_grant(install_id, preview.grant, expected=preview.prior_grant)
                except Exception:
                    self._finish_job(plan_id, "interrupted")
                    raise
            try:
                self._activity.enqueue(_ImportTask(
                    plan_id=plan_id,
                    install_id=install_id,
                    target=self._target,
                    target_install_id=target_install_id,
                    run=partial(self._execute_queued, install, preview, security),
                ))
            except (RuntimeError, AgentImportBusyError):
                self._finish_job(plan_id, "interrupted")
                raise
            self._plans.pop(plan_id)

    def _grant_conflict(
        self, install, expected_grant, security, *, reader_grant, operation,
    ) -> str | None:
        stored_ok = self._load_grant(install.install_id) == expected_grant
        authorized = self._authorize(security.write, operation)
        readers_ok = not self._shared_import
        if not readers_ok:
            readers_ok = (
                reader_grant is not None
                and reader_grant.visible_snapshot == self._visible_members(security)
            )
        if stored_ok and authorized and readers_ok:
            return None
        logger.debug(
            "Agent import grant rejected: stored=%s authorized=%s readers=%s",
            stored_ok, authorized, readers_ok,
        )
        return _READERS_CHANGED if not readers_ok else _AUTHORIZATION_CHANGED

    def _run(
        self, install: ImportSource, grant, security, *, expected_grant=None, plan=None,
        retry_writes=None, reextract=None, reimport_targets=None,
    ):
        reading = plan is None
        stopped_by_close = False
        grant_storage_error = None
        if self._strict_storage:
            self._check_storage(self._ledger_db)

        def grant_check(_current):
            nonlocal grant_storage_error, stopped_by_close
            if self._closed:
                stopped_by_close = True
                return False

            try:
                return self._grant_conflict(
                    install, expected_grant, security, reader_grant=grant,
                    operation="read" if reading else "write",
                ) is None
            except AgentImportStorageError as exc:
                if reading:
                    grant_storage_error = exc
                raise

        ledger_grant = self._ledger_grant(install.install_id, grant)
        with ExitStack() as stack:
            target_install_id = self._http.target_install_id
            if not reading and target_install_id:
                stack.enter_context(file_lock(
                    self._home.installs_dir / target_install_id / "sync.lock",
                    timeout=0.05,
                    conflict_message="an import or sync is running for this Agent",
                ))
            with self._storage_guard():
                stored_ledger = SyncLedger(
                    self._ledger_db,
                    read_only=reading,
                    namespace=self._ledger_namespace,
                )
            with closing(stored_ledger) as ledger:
                engine_ledger = (
                    _StrictStorageLedger(ledger, self._storage_guard)
                    if self._strict_storage else ledger
                )
                engine = SyncEngine(
                    self._api, engine_ledger, receipt_epoch=self._api.receipt_epoch,
                    write_scope=self._import_scope,
                    check_target_outputs=True, isolate_unconfirmed=True,
                    retry_writes=retry_writes, reextract=reextract,
                    reimport_targets=reimport_targets,
                    lock_path=(None if reading else
                               self._db.parent / f"{install.install_id}.lock"),
                    grant_check=grant_check,
                )
                manual_grant = replace(
                    ledger_grant, mirror_deletes=False,
                    types=(
                        frozenset({"session_turn"})
                        if reextract is not None else ledger_grant.types
                    ),
                )
                report = engine.run_scan(
                    security.write, install, READERS[install.host](),
                    SourceAccess(manual_grant, skip_truncated=True),
                    manual_grant, dry_run=reading, plan=plan,
                    source_lock_path=(
                        None if reading else source_sync_lock_path(self._home, install.install_id)
                    ),
                )
                if grant_storage_error is not None:
                    raise grant_storage_error
                return report, stopped_by_close

    def _execute_queued(self, install, preview, security):
        job_id = preview.plan.plan_id
        if self._closed:
            self._finish_job(job_id, "interrupted")
            return
        try:
            if not self._authorize(security.write, "write"):
                self._finish_job(job_id, "interrupted")
                return
            conflict = self._grant_conflict(
                install,
                preview.grant,
                security,
                reader_grant=preview.grant,
                operation="write",
            )
            if conflict is not None:
                raise PlanChanged(conflict)
            sources = self._http.source_roots(
                self._home, install.install_id, raise_on_failure=True,
            )
            if self._closed:
                self._finish_job(job_id, "interrupted")
                return
            if sources is None:
                raise PlanChanged(_SOURCE_CHANGED)
            if not _covers_grant(sources, preview.grant):
                if sources.incomplete:
                    raise SourceProbeError("source probe failed: incomplete source scan")
                raise PlanChanged(_SOURCE_CHANGED)
            if preview.egress != self._egress(security):
                raise PlanChanged(_EGRESS_CHANGED)
            self._mark_job_running(job_id)
        except PlanChanged as exc:
            self._finish_changed_job(job_id, install.host, exc)
            return
        except Exception as exc:  # noqa: BLE001 - queued work must not block the remaining FIFO
            reason = str(exc) if isinstance(exc, SourceProbeError) else type(exc).__name__
            logger.warning(
                "Queued Agent import %s (%s) interrupted: %s", job_id, install.host, reason,
            )
            self._finish_job(job_id, "interrupted")
            return
        self._execute(install, preview, security)

    def _finish_changed_job(self, job_id, host, exc):
        logger.warning("Agent import %s (%s) changed: %s", job_id, host, _plan_changed_reason(exc))
        self._finish_job(job_id, "changed")

    def _execute(self, install, preview, security):
        job_id = preview.plan.plan_id
        try:
            if not self._authorize(security.write, "write"):
                self._finish_job(job_id, "interrupted")
                return
            if preview.egress != self._egress(security):
                raise PlanChanged(_EGRESS_CHANGED)
            report, stopped_by_close = self._run(
                install, preview.grant, security,
                expected_grant=preview.grant, plan=preview.plan,
                retry_writes=preview.retry_writes, reextract=preview.reextract,
                reimport_targets=preview.reimport_targets,
            )
            if stopped_by_close:
                self._finish_stopped_job(job_id, report)
                return
            authorization_changed = any(
                code == "SyncAuthorizationChanged" for _, code in report.failed
            )
            needs_review = report.failed or report.total_unconfirmed
            state = (
                "changed" if authorization_changed
                else "partial" if needs_review
                else "complete"
            )
            summary = self._finish_job(job_id, state, report)
            logger.info(
                "Agent import %s (%s) %s: created=%d without_output=%d failed=%d unconfirmed=%d",
                job_id, install.host, state, summary["created_memories"], summary["without_output"],
                summary["failed"], summary["unconfirmed"],
            )
        except PlanChanged as exc:
            self._finish_changed_job(job_id, install.host, exc)
        except Exception as exc:  # noqa: BLE001 - a persisted job remains readable after failure
            logger.warning("Agent import %s interrupted (%s)", job_id, type(exc).__name__)
            self._finish_job(job_id, "interrupted")

    def _open_db(self):
        if self._strict_storage:
            self._check_storage(self._db)
            if not self._db.is_file():
                self._storage_error(FileNotFoundError(self._db))
            with self._storage_guard():
                db = sqlite3.connect(self._db.absolute().as_uri() + "?mode=rw", uri=True)
        else:
            db = sqlite3.connect(self._db)
        db.row_factory = sqlite3.Row
        return db

    def _open_ledger_db(self):
        if self._strict_storage:
            self._check_storage(self._ledger_db)
        with self._storage_guard():
            db = sqlite3.connect(self._ledger_db.absolute().as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        return db

    def _job_record(self, preview, state):
        manifest = {}
        for key, digest in preview.plan.writes.items():
            entry = [digest, key in preview.replacements]
            if preview.reimport_targets is not None:
                entry.append(preview.reimport_targets[key][0])
            manifest[key] = entry
        summary = {
            **preview.summary, "added": 0, "updated": 0, "unprocessed": len(manifest),
            "egress_fingerprint": _fingerprint(preview.egress),
            _TRUNCATED_SOURCES_KEY: sorted(preview.truncated_sources),
            "_ledger_target": self._grant_target,
            "_ledger_namespace": self._ledger_namespace,
        }
        if self._shared_import:
            summary[_RETRY_GRANT_KEY] = _fingerprint(preview.grant.as_dict())
        return preview.plan.plan_id, preview.plan.install_id, state, manifest, summary

    def _insert_job(self, db, preview, state):
        job_id, install_id, state, manifest, summary = self._job_record(preview, state)
        db.execute(
            "INSERT INTO portal_import_job VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                job_id, install_id, self._target, time.time(), state,
                json.dumps(manifest), json.dumps(summary),
            ),
        )

    def _create_job(self, preview, *, state):
        self._prepare_storage()
        with self._storage_guard(), closing(self._open_db()) as db, db:
            if not self._strict_storage:
                db.execute(_JOBS_TABLE)
            self._insert_job(db, preview, state)

    def _create_job_with_grant(self, install_id, preview):
        self._prepare_storage()
        with self._storage_guard(), closing(self._open_db()) as db, db:
            self._insert_job(db, preview, "queued")
            self._store_grant(
                db, install_id, preview.grant, expected=preview.prior_grant,
            )

    def _prepare_storage(self):
        if not self._strict_storage:
            self._prepare_default_storage()
            return
        try:
            for directory in (self._home.root, self._home.data_dir, self._db.parent):
                if verify_private_directory(directory, optional=True) is None:
                    initialize_private_directory(directory)
                    verify_private_directory(directory)
        except (OSError, PermissionDeniedError) as exc:
            self._storage_error(exc)
        self._check_job_storage()
        self._check_storage(self._ledger_db)
        if not self._ledger_db.is_file():
            with self._storage_guard():
                SyncLedger(self._ledger_db).close()
            self._check_storage(self._ledger_db)
        if not self._db.is_file():
            with self._storage_guard(), closing(sqlite3.connect(self._db)) as db, db:
                db.execute(_JOBS_TABLE)
                db.execute(_GRANT_TABLE)
            self._check_storage(self._db)
        with self._storage_guard(), closing(self._open_db()) as db, db:
            db.execute(_JOBS_TABLE)
            db.execute(_GRANT_TABLE)

    def _prepare_default_storage(self):
        self._http.prepare_home(self._home)
        self._home.data_dir.mkdir(parents=True, exist_ok=True)
        private_directory(self._db.parent)
        if not self._ledger_db.is_file():
            SyncLedger(self._ledger_db).close()
        with closing(self._open_db()) as db, db:
            db.execute(_JOBS_TABLE)
            db.execute(_GRANT_TABLE)

    def _check_storage(self, database):
        if not self._strict_storage:
            return
        try:
            directories = [self._home.root, self._home.data_dir]
            if database.parent != self._home.data_dir:
                directories.append(database.parent)
            for path in directories:
                verify_private_directory(path, optional=True)
            verify_private_file(database, optional=True)
            for suffix in ("wal", "shm", "journal"):
                verify_private_file(Path(f"{database}-{suffix}"), optional=True)
        except (OSError, PermissionDeniedError) as exc:
            self._storage_error(exc)

    def _check_job_storage(self):
        if self._recovery_blocked:
            raise AgentImportStorageError()
        self._check_storage(self._db)

    @staticmethod
    def _storage_error(exc):
        logger.warning("Agent import storage is unavailable: %s", exc)
        raise AgentImportStorageError() from exc

    def _load_grant(self, install_id):
        if self._strict_storage:
            if self._recovery_blocked:
                raise AgentImportStorageError()
            if not self._db.is_file():
                self._check_storage(self._db)
                return None
        if not self._db.is_file():
            return None
        with self._storage_guard(), closing(self._open_db()) as db, db:
            if not _table_exists(db, "portal_import_grant"):
                return None
            row = db.execute(
                "SELECT grant FROM portal_import_grant WHERE install_id=? AND target=?",
                (install_id, self._target),
            ).fetchone()
        return None if row is None else SyncGrant.from_dict(json.loads(row["grant"]))

    def _save_grant(self, install_id, grant, *, expected):
        if not self._strict_storage:
            self._prepare_storage()
        with self._storage_guard(), closing(self._open_db()) as db, db:
            if not self._strict_storage:
                db.execute(_GRANT_TABLE)
            self._store_grant(db, install_id, grant, expected=expected)

    def _store_grant(self, db, install_id, grant, *, expected):
        row = db.execute(
            "SELECT grant FROM portal_import_grant WHERE install_id=? AND target=?",
            (install_id, self._target),
        ).fetchone()
        current = None if row is None else SyncGrant.from_dict(json.loads(row["grant"]))
        if current != expected:
            raise ConflictError(message="Agent import authorization changed; preview again")
        db.execute(
            "INSERT INTO portal_import_grant VALUES (?, ?, ?) "
            "ON CONFLICT(install_id, target) DO UPDATE SET grant=excluded.grant",
            (install_id, self._target, json.dumps(grant.as_dict())),
        )

    def _finish_job(self, job_id, state, report=None):
        try:
            with closing(self._open_db()) as db, db:
                row = db.execute("SELECT * FROM portal_import_job WHERE id=?", (job_id,)).fetchone()
                return self._save_result(db, row, state, report)
        except AgentImportStorageError:
            self._recovery_blocked = True
            raise
        except (OSError, sqlite3.OperationalError) as exc:
            if not self._strict_storage or not _storage_access_failed(exc):
                raise
            self._recovery_blocked = True
            return self._storage_error(exc)

    def _mark_job_running(self, job_id):
        with closing(self._open_db()) as db, db:
            updated = db.execute(
                "UPDATE portal_import_job SET state='running', started_at=? "
                "WHERE id=? AND state='queued'",
                (time.time(), job_id),
            )
            if updated.rowcount != 1:
                raise ConflictError(message="Agent import job is no longer queued")

    def _finish_stopped_job(self, job_id, report):
        try:
            with closing(self._open_db()) as db, db:
                row = db.execute("SELECT * FROM portal_import_job WHERE id=?", (job_id,)).fetchone()
                return self._save_stopped_result(db, row, report)
        except AgentImportStorageError:
            self._recovery_blocked = True
            raise
        except (OSError, sqlite3.OperationalError) as exc:
            if not self._strict_storage or not _storage_access_failed(exc):
                raise
            self._recovery_blocked = True
            return self._storage_error(exc)

    def _save_result(self, db, row, state, report=None):
        stored = json.loads(row["summary"])
        summary = stored if report is None else {
            **_summary(report),
            "egress_fingerprint": stored.get("egress_fingerprint"),
            "_ledger_target": stored.get("_ledger_target"),
            "_ledger_namespace": stored.get("_ledger_namespace"),
        }
        if report is not None and self._shared_import and _RETRY_GRANT_KEY in stored:
            summary[_RETRY_GRANT_KEY] = stored[_RETRY_GRANT_KEY]
        if (state != "changed" or report is not None) and row["state"] != "queued":
            counts = self._progress(row, stored)
            if report is None:
                counts["unconfirmed"] += summary["unconfirmed"]
            else:
                counts["failed"] = max(counts["failed"], summary["failed"])
                counts["unconfirmed"] = max(
                    counts["unconfirmed"] + report.blocked, summary["unconfirmed"]
                )
            summary.update(counts)
        return self._store_result(db, row, state, summary)

    def _save_stopped_result(self, db, row, report):
        stored = json.loads(row["summary"])
        truncated_sources = (
            set(stored.get(_TRUNCATED_SOURCES_KEY, ())) | set(report.truncated_sources)
        )
        summary = {
            **stored,
            _TRUNCATED_SOURCES_KEY: sorted(truncated_sources),
            "truncated": len(truncated_sources),
        }
        counts = self._progress(row, stored)
        counts["unconfirmed"] += max(stored["unconfirmed"], report.blocked)
        summary.update(counts)
        return self._store_result(db, row, "interrupted", summary)

    def _store_result(self, db, row, state, summary):
        # Untouched unknowns predate started_at and are not outcomes of this batch.
        try:
            summary["unconfirmed_count"] = self._unconfirmed_count(row["install_id"])
        except AgentImportStorageError:
            summary["unconfirmed_count"] = None
        db.execute(
            "UPDATE portal_import_job SET state=?, summary=? WHERE id=?",
            (state, json.dumps(summary), row["id"]),
        )
        return summary

    def _job(self, install_id, job_id=None, *, include_changed=True):
        if self._strict_storage:
            self._check_job_storage()
        if not self._db.is_file():
            return None
        with self._storage_guard(), closing(self._open_db()) as db:
            if not _jobs_exist(db):
                return None
            row = db.execute(
                "SELECT * FROM portal_import_job WHERE install_id=? AND target=? "
                "AND (? IS NULL OR id=?) AND (? OR state != 'changed') "
                "ORDER BY started_at DESC LIMIT 1",
                (install_id, self._target, job_id, job_id, include_changed),
            ).fetchone()
            return self._job_result(row) if row is not None else None

    def _job_result(self, row):
        summary = json.loads(row["summary"])
        summary.pop("egress_fingerprint", None)
        summary.pop(_TRUNCATED_SOURCES_KEY, None)
        summary.pop(_RETRY_GRANT_KEY, None)
        summary.pop("_ledger_target", None)
        summary.pop("_ledger_namespace", None)
        if row["state"] == "running":
            counts = self._progress(row, json.loads(row["summary"]), running=True)
            counts["unconfirmed"] += summary["unconfirmed"]
            summary.update(counts)
        return {
            "job_id": row["id"],
            "install_id": row["install_id"],
            "state": row["state"],
            "started_at": row["started_at"],
            **summary,
        }

    def _progress(self, job, summary, *, running=False):
        manifest = json.loads(job["manifest"])
        ledger_target = summary.get("_ledger_target") or job["target"]
        namespace = summary.get("_ledger_namespace") or ""
        install_id = ledger_install_id(namespace, job["install_id"])
        if self._strict_storage:
            self._check_storage(self._ledger_db)
        if not self._ledger_db.is_file():
            return {
                "added": 0,
                "updated": 0,
                "failed": 0,
                "unconfirmed": 0,
                "unprocessed": len(manifest),
                "without_output": 0,
                "processed": 0,
                "retryable": 0,
                "created_memories": 0,
            }
        with self._storage_guard(), closing(self._open_ledger_db()) as db:
            committed_rows = db.execute(
                "SELECT source_key, digest, unit_ids FROM sync_ledger "
                "WHERE install_id=? AND state='ok' AND seen_at>=?",
                (install_id, job["started_at"]),
            )
            committed = {
                row["source_key"]: (row["digest"], bool(json.loads(row["unit_ids"])))
                for row in committed_rows
            }
            attempted_rows = db.execute(
                "SELECT grant_id, root, item_id, digest, op_id, "
                "CASE WHEN intent='empty_extract' THEN intent ELSE state END AS outcome "
                "FROM sync_source "
                "WHERE install_id=? AND target_space=? AND last_seen>=? "
                "AND state IN ('writing', 'unconfirmed', 'retryable', 'ok', 'cleanup_pending')",
                (install_id, ledger_target, job["started_at"]),
            )
            attempted = {}
            for row in attempted_rows:
                key = f"{row['grant_id']}|{ledger_target}|{row['root']}|{row['item_id']}"
                attempted[key] = (row["digest"], row["outcome"], row["op_id"])
            counts = {
                "added": 0,
                "updated": 0,
                "failed": 0,
                "unconfirmed": 0,
                "unprocessed": 0,
                "without_output": 0,
            }
            completed = set()
            for key, (digest, replacement, *original_op) in manifest.items():
                attempt_digest, state, op_id = attempted.get(key, ("", "", ""))
                committed_digest, has_outputs = committed.get(key, (None, False))
                if attempt_digest == digest and state in {"writing", "unconfirmed", "retryable"}:
                    # A legacy scan row can predate completion of the reference transaction.
                    outcome = "unprocessed" if running and state == "writing" else (
                        "failed" if state == "retryable" else "unconfirmed"
                    )
                    counts[outcome] += 1
                elif original_op and original_op[0] == op_id and committed_digest == digest:
                    counts["recovered"] = counts.get("recovered", 0) + 1
                elif attempt_digest == digest and state == "empty_extract":
                    counts["without_output"] += 1
                elif committed_digest == digest:
                    if has_outputs:
                        counts["updated" if replacement else "added"] += 1
                        completed.add(key)
                    else:
                        counts["without_output"] += 1
                else:
                    counts["unprocessed"] += 1
            created = set()
            if completed:
                for row in db.execute(
                    "SELECT s.grant_id, s.root, s.item_id, o.unit_id "
                    "FROM sync_source AS s JOIN sync_output AS o "
                    "ON o.created_by_op=s.op_id AND o.target_space=s.target_space "
                    "WHERE s.install_id=? AND s.target_space=? AND s.last_seen>=? "
                    "AND o.origin='sync'",
                    (install_id, ledger_target, job["started_at"]),
                ):
                    key = (
                        f"{row['grant_id']}|{ledger_target}|{row['root']}|{row['item_id']}"
                    )
                    if key in completed:
                        created.add(row["unit_id"])
            return {
                **counts,
                "processed": len(manifest) - counts["unprocessed"],
                "retryable": counts["failed"],
                "created_memories": len(created),
            }


def _jobs_exist(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='portal_import_job'").fetchone()


def _table_exists(db, name):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,),
    ).fetchone()
