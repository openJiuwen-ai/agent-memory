# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Browser-authorized host memory imports into the current HTTP Runtime."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from dataclasses import field as dataclass_field
from functools import partial

from jiuwen_memory.api import (
    ConflictError,
    EgressInventory,
    NotFoundError,
    PermissionDeniedError,
    Scope,
    ValidationError,
)
from jiuwen_memory_entry.local.http_agents import AgentImportBusyError
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    Installation,
    _load_install,
    install_instance_ref,
)
from jiuwen_memory_entry.local.locks import file_lock, private_directory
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

_PLAN_TTL = 600
_MAX_PLANS = 32
_MAX_QUEUED = 20
_SOURCE_CHANGED = "Agent import source changed; reopen import options"
_INSTALL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}")
_PLAN_ID = re.compile(r"[a-f0-9]{32}")
_REQUEST_FIELDS = {
    "options": set(),
    "preview": {"source_id", "types", "root_ids", "retry_job_id", "reextract"},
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


@dataclass(frozen=True)
class _Preview:
    plan: SyncPlan
    grant: SyncGrant
    replacements: frozenset[str]
    summary: dict
    egress: list[dict]
    retry_writes: dict[str, str] | None = None
    reextract: str | None = None
    installation: Installation | None = None
    prior_grant: SyncGrant | None = None


def _fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _root_choices(install, sources) -> dict[str, str]:
    if install.host != "workbuddy" or not sources.roots or not sources.types:
        return {}
    choices = {}
    for root in (*sources.roots, *sources.workbuddy_projects):
        choices[_fingerprint([install.install_id, root])] = root
    return choices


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
        "unconfirmed": report.unconfirmed + report.blocked,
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


class PortalImportActivity:
    """Serve one Portal-wide FIFO while keeping each target's jobs independent."""

    def __init__(self):
        self.lock = threading.RLock()
        self._queue: deque[_ImportTask] = deque()
        self._current: _ImportTask | None = None
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="portal-import")
        self._closed = False
        self._drain_pending = False

    def close(self):
        with self.lock:
            if self._closed:
                return
            self._closed = True
        self._executor.shutdown(wait=True, cancel_futures=True)

    def enqueue(self, task: _ImportTask):
        with self.lock:
            if not self._accepts(task.install_id, task.target):
                raise AgentImportBusyError()
            self._queue.append(task)
            submit = not self._drain_pending
            if submit:
                self._drain_pending = True
        if submit:
            self._executor.submit(self._drain)

    def accepts(self, install_id: str, target: str) -> bool:
        with self.lock:
            return self._accepts(install_id, target)

    def _accepts(self, install_id: str, target: str) -> bool:
        if self._closed or len(self._queue) >= _MAX_QUEUED:
            return False
        tasks = (() if self._current is None else (self._current,)) + tuple(self._queue)
        return not any(
            task.install_id == install_id and task.target == target
            for task in tasks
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

    def check_install(self, install_id: str) -> bool:
        with self.lock:
            tasks = (() if self._current is None else (self._current,)) + tuple(self._queue)
            return any(
                install_id in {task.install_id, task.target_install_id}
                for task in tasks
            )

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
                task.done.set()


class PortalAgentImports:
    def __init__(
        self, home, target, api, authorize, *, memory_settings=None, configuration=None,
        activity=None, shared_scope: Scope | None = None, write_security=None,
        preview_security=None, readers=None,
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
        self._write_security = write_security
        self._preview_security = preview_security
        self._readers = readers
        self._activity = activity or PortalImportActivity()
        self._owns_activity = activity is None
        self._lock = self._activity.lock
        self._plans: dict[str, _Preview] = {}
        self._closed = False
        if self._db.is_file():
            with closing(self._open_db()) as db, db:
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
        rows = self._readers(security)
        return rows if isinstance(rows, list) else []

    @staticmethod
    def _reader_snapshot(rows: list[dict]) -> tuple[str, ...]:
        return tuple(_fingerprint(row) for row in rows)

    def _visible_members(self, security) -> tuple[str, ...]:
        return self._reader_snapshot(self._reader_rows(security))

    def _target_info(self) -> dict | None:
        if not self._shared_import:
            return None
        return {"org": self._import_scope.org, "space": self._import_scope.space}

    def _ledger_grant(self, install, grant):
        if not self._shared_import:
            return grant
        stable_id = _fingerprint(
            [
                "portal-shared",
                self._import_scope.org,
                install.install_id,
                self._grant_target,
            ]
        )[:32]
        return replace(grant, grant_id=stable_id, version=1)

    def check_disconnect(self, install_id: str) -> None:
        if self._activity.check_install(install_id):
            raise AgentImportBusyError()

    def request(self, payload, security, write_scope):
        if not self.matches_scope(write_scope):
            raise PermissionDeniedError(message="Portal is bound to a different memory scope")
        if not isinstance(payload, dict):
            raise ValidationError("expected an Agent import request")
        action = payload.get("action")
        if not isinstance(action, str) or action not in _REQUEST_FIELDS:
            raise ValidationError("unknown Agent import action")
        if payload.keys() - ({"action", "install_id"} | _REQUEST_FIELDS[action]):
            raise ValidationError("unexpected Agent import fields")
        operation = "read" if action in {"options", "status"} else "write"
        if not self._authorize(security, operation):
            raise PermissionDeniedError(message="Agent import access denied")
        install_id = payload.get("install_id", "")
        if not isinstance(install_id, str) or not _INSTALL_ID.fullmatch(install_id):
            raise ValidationError("expected an Agent installation ID")
        if action == "status":
            job_id = payload.get("job_id")
            if job_id is not None and (
                not isinstance(job_id, str) or not _PLAN_ID.fullmatch(job_id)
            ):
                raise ValidationError("invalid Agent import job ID")
            job = self._job(install_id, job_id)
            if job_id is not None and job is None:
                raise NotFoundError(message="Agent import job not found")
            return {"job": self._job_view(job)}
        if action == "apply":
            return self._apply(install_id, payload.get("plan_id"), security)
        install = self._installation(install_id)
        sources = self._http.source_roots(self._home, install)
        target = install_id
        if install.host == "dsh" and sources.roots:
            target = sources.dsh_owner(self._home, install, self._http.installation_active)
            if not target:
                raise ConflictError(message=_SOURCE_CHANGED)
        roots, types = sources.roots, sources.types
        choices = _root_choices(install, sources)
        inventory = [target, roots, types]
        if choices:
            inventory.append(choices)
        source_id = _fingerprint(inventory)
        if action == "options":
            return self._options(install, sources, target, security, source_id, choices)
        if target != install_id:
            raise ConflictError(message=_SOURCE_CHANGED)
        if payload.get("source_id") != source_id:
            raise ConflictError(message=_SOURCE_CHANGED)
        if "retry_job_id" in payload:
            job_id = payload["retry_job_id"]
            if (
                payload.keys() & {"types", "reextract", "root_ids"}
                or not isinstance(job_id, str) or not _PLAN_ID.fullmatch(job_id)
            ):
                raise ValidationError("expected an Agent import job ID for retry")
            available = tuple(choices.values()) if choices else roots
            return self._retry_preview(install, available, types, job_id, security)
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
                install, roots, frozenset({"session_turn"}), security, reextract=mode,
            )
        requested = payload.get("types")
        valid_selection = (
            isinstance(requested, list) and bool(requested)
            and all(isinstance(kind, str) and kind in types for kind in requested)
        )
        if not valid_selection or not roots:
            raise ValidationError("select supported Agent memory types")
        return self._preview(install, roots, frozenset(requested), security)

    def job_snapshot(self, install_ids, *, limit=20) -> tuple[dict, list[dict]]:
        ids = tuple(set(install_ids))
        if not ids or not self._db.is_file():
            return {}, []
        with closing(self._open_db()) as db:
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
                job = self._job_result(row)
                job["queue_position"] = self._activity.queue_position(job["job_id"], self._target)
                jobs[row["id"]] = job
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

    def latest_jobs(self, install_ids) -> dict:
        return self.job_snapshot(install_ids)[0]

    def recent_jobs(self, install_ids, *, limit=20) -> list[dict]:
        return self.job_snapshot(install_ids, limit=limit)[1]

    def _installation(self, install_id):
        install = _load_install(self._home, install_id)
        message = "connected Agent installation not found"
        if install is None or install.state != STATE_CONNECTED or install.host not in READERS:
            raise NotFoundError(message=message)
        if not self._http.installation_active(self._home, install_id):
            raise NotFoundError(message=message)
        if self._shared_import and (
            install.actor.org != self._import_scope.org
            or install.project != self._import_scope.space
        ):
            raise PermissionDeniedError(message="source installation is outside the import project")
        return install

    def _options(self, install, sources, target, security, source_id, choices):
        # Only options may switch to the live owner. Preview and apply pin that ID.
        if target != install.install_id:
            owner = self._installation(target)
            root = install_instance_ref(install).config_root
            if owner.host != "dsh" or install_instance_ref(owner).config_root != root:
                raise ConflictError(message=_SOURCE_CHANGED)
        options = {
            "source_id": source_id,
            "roots": list(sources.roots),
            "types": list(sources.types),
            "egress": self._egress(security),
            "job": self._job(target, include_changed=False),
        }
        if install.host == "dsh" and sources.roots:
            options["import_target"] = target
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
            fields = self._configuration.read(security=security)["fields"]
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

    def _retry_preview(self, install, roots, types, job_id, security):
        grant = self._load_grant(install.install_id)
        message = "Agent import authorization changed; preview again"
        if grant is None or grant.revoked:
            raise ConflictError(message=message)
        if install.host == "workbuddy" and set(grant.roots).issubset(roots):
            # Retry only the confirmed subset, even if more projects appeared.
            roots = grant.roots
        if (
            grant.target_space != self._grant_target
            or grant.roots != roots or not grant.types.issubset(types)
        ):
            raise ConflictError(message=message)
        if (
            self._shared_import
            and grant.visible_snapshot != self._visible_members(security)
        ):
            raise ConflictError(message="Agent import readers changed; preview again")
        latest = self._job(install.install_id, include_changed=False)
        if (
            not latest or latest["job_id"] != job_id
            or latest["state"] not in {"partial", "interrupted"}
        ):
            raise ConflictError(message="Agent import result changed; preview again")
        with closing(self._open_db()) as job_db:
            job = job_db.execute(
                "SELECT * FROM portal_import_job WHERE id=?", (job_id,)
            ).fetchone()
        manifest = json.loads(job["manifest"])
        ledger_grant = self._ledger_grant(install, grant)
        if not self._ledger_db.is_file():
            raise ConflictError(message="Agent import result changed; preview again")
        retry_writes = {}
        prefix = f"{ledger_grant.grant_id}|{self._grant_target}|"
        with closing(self._open_ledger_db()) as db:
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
            prior_egress = json.loads(job["summary"]).get("egress_fingerprint")
        return self._preview(
            install, roots, grant.types, security,
            retry_writes=retry_writes, prior_egress=prior_egress,
        )

    def _preview(
        self, install, roots, types, security,
        *, retry_writes=None, prior_egress=None, reextract=None,
    ):
        with self._lock:
            if self._closed:
                raise ConflictError(message="Agent import service is closing")
        current = self._load_grant(install.install_id)
        reader_rows = self._reader_rows(security) if self._shared_import else []
        readers = self._reader_snapshot(reader_rows)
        if current is None or current.revoked or current.target_space != self._grant_target:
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
        report = self._run(
            install, grant, security, expected_grant=current,
            retry_writes=retry_writes, reextract=reextract,
        )
        summary = _summary(report)
        egress = self._egress(security)
        if report.failed:
            return {"plan_id": None, **summary}
        plan = SyncPlan(
            install_id=install.install_id,
            grant_id=self._ledger_grant(install, grant).grant_id,
            grant_version=self._ledger_grant(install, grant).version,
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
                retry_writes=retry_writes, reextract=reextract, installation=install,
                prior_grant=current,
            )
        response = {
            "plan_id": plan.plan_id,
            "egress": egress,
            "target": self._target_info(),
            "readers": reader_rows,
            **summary,
        }
        if retry_writes is not None:
            response["retry_requires_confirmation"] = prior_egress != _fingerprint(egress)
        return response

    def _pending_install(self, install_id, preview):
        if self._closed:
            raise ConflictError(message="Agent import service is closing")
        if (
            preview is None or preview.plan.install_id != install_id
            or time.time() - preview.plan.created_at > _PLAN_TTL
        ):
            raise ConflictError(message="Agent import plan expired; preview again")
        install = self._installation(install_id)
        if not self._same_source(install, preview.installation):
            raise ConflictError(message="Agent import authorization changed; preview again")
        return install

    def _apply(self, install_id, plan_id, security):
        if not isinstance(plan_id, str) or not _PLAN_ID.fullmatch(plan_id):
            raise ValidationError("invalid Agent import plan ID")
        # A Local probe waits for a subprocess. Never hold the shared activity
        # lock across it, and don't probe for a replayed or expired plan.
        with self._lock:
            previous = self._job(install_id, plan_id)
            if previous is not None:
                return {"job": self._job_view(previous)}
            preview = self._plans.get(plan_id)
            install = self._pending_install(install_id, preview)
            recheck = install.host in {"dsh", "workbuddy"}
            if not recheck:
                self._start_import(install, preview, security)
        if recheck:
            return self._confirm_sources(install, preview, security)
        return {"job": self._job_view(self._job(install_id, plan_id))}

    def _confirm_sources(self, install, preview, security):
        install_id = install.install_id
        plan_id = preview.plan.plan_id
        sources = self._http.source_roots(self._home, install)
        with self._lock:
            previous = self._job(install_id, plan_id)
            if previous is not None:
                return {"job": self._job_view(previous)}
            if self._plans.get(plan_id) is not preview:
                raise ConflictError(message="Agent import plan expired; preview again")
            install = self._pending_install(install_id, preview)
            if install.host == "dsh":
                owner = sources.dsh_owner(self._home, install, self._http.installation_active)
                if owner != install_id or sources.roots != preview.grant.roots:
                    raise ConflictError(message=_SOURCE_CHANGED)
            else:
                choices = _root_choices(install, sources)
                roots_available = set(preview.grant.roots).issubset(choices.values())
                if not roots_available or not preview.grant.types.issubset(sources.types):
                    raise ConflictError(message=_SOURCE_CHANGED)
            self._start_import(install, preview, security)
        return {"job": self._job_view(self._job(install_id, plan_id))}

    def _job_view(self, job):
        if job is None:
            return None
        return {
            **job,
            "queue_position": self._activity.queue_position(job["job_id"], self._target),
        }

    def _start_import(self, install, preview, security):
        install_id = install.install_id
        plan_id = preview.plan.plan_id
        if preview.egress != self._egress(security):
            raise ConflictError(message="Agent import destinations changed; preview again")
        if (
            self._shared_import
            and preview.grant.visible_snapshot != self._visible_members(security)
        ):
            raise ConflictError(message="Agent import readers changed; preview again")
        if not self._activity.accepts(install_id, self._target):
            raise AgentImportBusyError()
        self._create_job(preview, state="queued")
        try:
            self._save_grant(install_id, preview.grant, expected=preview.prior_grant)
        except Exception:
            self._finish_job(plan_id, "interrupted")
            raise
        self._plans.pop(plan_id)
        try:
            self._activity.enqueue(_ImportTask(
                plan_id=plan_id,
                install_id=install_id,
                target=self._target,
                target_install_id=self._http.target_install_id or None,
                run=partial(self._execute_queued, install, preview, security),
            ))
        except RuntimeError:
            self._finish_job(plan_id, "interrupted")
            raise

    @staticmethod
    def _same_source(current, install):
        if current is None or current.state != STATE_CONNECTED:
            return False
        if current.host != install.host or current.instance != install.instance:
            return False
        return current.actor == install.actor

    def _grant_matches(self, install, expected_grant, security, *, reader_grant):
        current = _load_install(self._home, install.install_id)
        source_ok = self._same_source(current, install)
        project_ok = (
            not self._shared_import
            or (
                current is not None
                and current.project == self._import_scope.space
            )
        )
        stored_ok = self._load_grant(install.install_id) == expected_grant
        installation_ok = self._http.installation_active(self._home, install.install_id)
        readers_ok = not self._shared_import
        if not readers_ok:
            readers_ok = (
                reader_grant is not None
                and reader_grant.visible_snapshot == self._visible_members(security)
            )
        matched = (
            source_ok and project_ok and stored_ok and installation_ok and readers_ok
        )
        if not matched:
            logger.debug(
                "Agent import grant rejected: source=%s project=%s stored=%s "
                "installation=%s readers=%s",
                source_ok, project_ok, stored_ok, installation_ok, readers_ok,
            )
        return matched

    def _run(
        self, install, grant, security, *, expected_grant=None, plan=None,
        retry_writes=None, reextract=None,
    ):
        reading = plan is None
        ledger_grant = self._ledger_grant(install, grant)
        authorization_security = security
        if self._shared_import and reading and self._preview_security is not None:
            security = self._preview_security(security)
        elif self._shared_import and not reading and self._write_security is not None:
            security = self._write_security(install.install_id, security)
        with ExitStack() as stack:
            target_install_id = self._http.target_install_id
            if (
                not reading and target_install_id
                and target_install_id != install.install_id
            ):
                stack.enter_context(file_lock(
                    self._home.installs_dir / target_install_id / "sync.lock",
                    timeout=0.05,
                    conflict_message="an import or sync is running for this Agent",
                ))
            with closing(
                SyncLedger(
                    self._ledger_db,
                    read_only=reading,
                    namespace=self._ledger_namespace,
                )
            ) as ledger:
                engine = SyncEngine(
                    self._api, ledger, receipt_epoch=self._api.receipt_epoch,
                    write_scope=self._import_scope,
                    check_target_outputs=True, isolate_unconfirmed=True,
                    retry_writes=retry_writes, reextract=reextract,
                    lock_path=(None if reading else
                               self._home.installs_dir / install.install_id / "sync.lock"),
                    grant_check=lambda _current: (
                        not self._closed
                        and self._grant_matches(
                            install,
                            expected_grant,
                            authorization_security,
                            reader_grant=grant,
                        )
                    ),
                )
                manual_grant = replace(
                    ledger_grant, mirror_deletes=False,
                    types=(
                        frozenset({"session_turn"})
                        if reextract is not None else ledger_grant.types
                    ),
                )
                return engine.run_scan(
                    security, install, READERS[install.host](),
                    SourceAccess(manual_grant, skip_truncated=True),
                    manual_grant, dry_run=reading, plan=plan,
                )

    def _execute_queued(self, install, preview, security):
        job_id = preview.plan.plan_id
        if self._closed:
            self._finish_job(job_id, "interrupted")
            return
        try:
            if not self._authorize(security, "write"):
                self._finish_job(job_id, "interrupted")
                return
            current = self._installation(install.install_id)
            if not self._same_source(current, preview.installation):
                raise PlanChanged("import installation changed while queued")
            if not self._grant_matches(
                install,
                preview.grant,
                security,
                reader_grant=preview.grant,
            ):
                raise PlanChanged("import authorization changed while queued")
            if install.host in {"dsh", "workbuddy"}:
                sources = self._http.source_roots(self._home, install)
                if install.host == "dsh":
                    owner = sources.dsh_owner(
                        self._home, install, self._http.installation_active,
                    )
                    if owner != install.install_id or sources.roots != preview.grant.roots:
                        raise PlanChanged(_SOURCE_CHANGED)
                else:
                    choices = _root_choices(install, sources)
                    roots_available = set(preview.grant.roots).issubset(choices.values())
                    if not roots_available or not preview.grant.types.issubset(sources.types):
                        raise PlanChanged(_SOURCE_CHANGED)
            if preview.egress != self._egress(security):
                raise PlanChanged("import data destinations changed")
            self._mark_job_running(job_id)
        except PlanChanged:
            self._finish_job(job_id, "changed")
            return
        except Exception as exc:  # noqa: BLE001 - queued work must not block the remaining FIFO
            logger.warning(
                "Queued Agent import %s interrupted (%s: %s)",
                job_id, type(exc).__name__, exc,
            )
            self._finish_job(job_id, "interrupted")
            return
        self._execute(install, preview, security)

    def _execute(self, install, preview, security):
        job_id = preview.plan.plan_id
        try:
            if not self._authorize(security, "write"):
                self._finish_job(job_id, "interrupted")
                return
            if preview.egress != self._egress(security):
                raise PlanChanged("import data destinations changed")
            report = self._run(
                install, preview.grant, security,
                expected_grant=preview.grant, plan=preview.plan,
                retry_writes=preview.retry_writes, reextract=preview.reextract,
            )
            authorization_changed = any(
                code == "SyncAuthorizationChanged" for _, code in report.failed
            )
            needs_review = report.failed or report.unconfirmed or report.blocked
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
        except PlanChanged:
            self._finish_job(job_id, "changed")
        except Exception as exc:  # noqa: BLE001 - a persisted job remains readable after failure
            logger.warning("Agent import %s interrupted (%s)", job_id, type(exc).__name__)
            self._finish_job(job_id, "interrupted")

    def _open_db(self):
        db = sqlite3.connect(self._db)
        db.row_factory = sqlite3.Row
        return db

    def _open_ledger_db(self):
        if self._ledger_db == self._db:
            return self._open_db()
        db = sqlite3.connect(self._ledger_db.absolute().as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        return db

    def _create_job(self, preview, *, state):
        self._prepare_storage()
        manifest = {
            key: (digest, key in preview.replacements)
            for key, digest in preview.plan.writes.items()
        }
        summary = {
            **preview.summary, "added": 0, "updated": 0, "unprocessed": len(manifest),
            "egress_fingerprint": _fingerprint(preview.egress),
            "_ledger_target": self._grant_target,
            "_ledger_namespace": self._ledger_namespace,
        }
        with closing(self._open_db()) as db, db:
            db.execute(_JOBS_TABLE)
            db.execute(
                "INSERT INTO portal_import_job VALUES (?, ?, ?, ?, ?, ?, ?)",
                (preview.plan.plan_id, preview.plan.install_id, self._target, time.time(), state,
                 json.dumps(manifest), json.dumps(summary)),
            )

    def _prepare_storage(self):
        self._http.prepare_home(self._home)
        self._home.data_dir.mkdir(parents=True, exist_ok=True)
        private_directory(self._db.parent)
        if self._shared_import:
            private_directory(self._ledger_db.parent)
            if not self._ledger_db.is_file():
                SyncLedger(self._ledger_db).close()
        else:
            if not self._db.is_file():
                SyncLedger(self._db).close()
        with closing(self._open_db()) as db, db:
            db.execute(_JOBS_TABLE)
            db.execute(_GRANT_TABLE)

    def _load_grant(self, install_id):
        if not self._db.is_file():
            return None
        with closing(self._open_db()) as db, db:
            db.execute(_GRANT_TABLE)
            row = db.execute(
                "SELECT grant FROM portal_import_grant WHERE install_id=? AND target=?",
                (install_id, self._target),
            ).fetchone()
        return None if row is None else SyncGrant.from_dict(json.loads(row["grant"]))

    def _save_grant(self, install_id, grant, *, expected):
        self._prepare_storage()
        with closing(self._open_db()) as db, db:
            db.execute(_GRANT_TABLE)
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
        with closing(self._open_db()) as db, db:
            row = db.execute("SELECT * FROM portal_import_job WHERE id=?", (job_id,)).fetchone()
            return self._save_result(db, row, state, report)

    def _mark_job_running(self, job_id):
        with closing(self._open_db()) as db, db:
            updated = db.execute(
                "UPDATE portal_import_job SET state='running', started_at=? "
                "WHERE id=? AND state='queued'",
                (time.time(), job_id),
            )
            if updated.rowcount != 1:
                raise ConflictError(message="Agent import job is no longer queued")

    def _save_result(self, db, row, state, report=None):
        stored = json.loads(row["summary"])
        summary = stored if report is None else {
            **_summary(report),
            "egress_fingerprint": stored.get("egress_fingerprint"),
            "_ledger_target": stored.get("_ledger_target"),
            "_ledger_namespace": stored.get("_ledger_namespace"),
        }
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
        db.execute(
            "UPDATE portal_import_job SET state=?, summary=? WHERE id=?",
            (state, json.dumps(summary), row["id"]),
        )
        return summary

    def _job(self, install_id, job_id=None, *, include_changed=True):
        if not self._db.is_file():
            return None
        with closing(self._open_db()) as db:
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
        with closing(self._open_ledger_db()) as db:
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
                "SELECT grant_id, root, item_id, digest, "
                "CASE WHEN intent='empty_extract' THEN intent ELSE state END AS outcome "
                "FROM sync_source "
                "WHERE install_id=? AND target_space=? AND last_seen>=? "
                "AND (state IN ('writing', 'unconfirmed', 'retryable') "
                "OR (state='ok' AND intent='empty_extract'))",
                (install_id, ledger_target, job["started_at"]),
            )
            attempted = {}
            for row in attempted_rows:
                key = f"{row['grant_id']}|{ledger_target}|{row['root']}|{row['item_id']}"
                attempted[key] = (row["digest"], row["outcome"])
            counts = {
                "added": 0,
                "updated": 0,
                "failed": 0,
                "unconfirmed": 0,
                "unprocessed": 0,
                "without_output": 0,
            }
            completed = set()
            for key, (digest, replacement) in manifest.items():
                attempt_digest, state = attempted.get(key, ("", ""))
                committed_digest, has_outputs = committed.get(key, (None, False))
                if attempt_digest == digest and state == "empty_extract":
                    counts["without_output"] += 1
                elif committed_digest == digest:
                    if has_outputs:
                        counts["updated" if replacement else "added"] += 1
                        completed.add(key)
                    else:
                        counts["without_output"] += 1
                elif attempt_digest == digest:
                    outcome = "unprocessed" if running and state == "writing" else (
                        "failed" if state == "retryable" else "unconfirmed"
                    )
                    counts[outcome] += 1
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
