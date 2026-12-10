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
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict, dataclass, replace

from jiuwen_memory.api import (
    ConflictError,
    EgressInventory,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from jiuwen_memory_entry.local.http_agents import AgentImportBusyError
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    Installation,
    _load_install,
    set_sync_grant,
)
from jiuwen_memory_entry.local.locks import private_directory
from jiuwen_memory_entry.local.scan import _same_instance, load_scan_grant, probe_all
from jiuwen_memory_entry.local.sync.access import SourceAccess
from jiuwen_memory_entry.local.sync.engine import SyncEngine
from jiuwen_memory_entry.local.sync.grant import SyncGrant, change_grant, new_grant
from jiuwen_memory_entry.local.sync.ledger import SyncLedger
from jiuwen_memory_entry.local.sync.model import SyncReport
from jiuwen_memory_entry.local.sync.plan import PlanChanged, SyncPlan
from jiuwen_memory_entry.local.sync.readers import READERS

logger = logging.getLogger(__name__)

_PLAN_TTL = 600
_MAX_PLANS = 32
_INSTALL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}")
_PLAN_ID = re.compile(r"[a-f0-9]{32}")
_REQUEST_FIELDS = {
    "options": set(),
    "preview": {"source_id", "types", "retry_job_id", "reextract"},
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


def _fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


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


class PortalAgentImports:
    def __init__(self, home, target, api, authorize, *, memory_settings=None, configuration=None):
        self._home = home
        self._http = target
        self._scope = target.memory_scope
        self._target = f"portal:{_fingerprint(asdict(self._scope))}"
        self._api = api
        self._authorize = authorize
        self._memory_settings = memory_settings
        self._configuration = configuration
        self._db = home.data_dir / "local_sync.db"
        self._lock = threading.Lock()
        self._plans: dict[str, _Preview] = {}
        self._active: str | None = None
        self._active_install: str | None = None
        self._closed = False
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="portal-import")
        if self._db.is_file():
            with closing(self._open_db()) as db, db:
                db.execute(_JOBS_TABLE)
                for job in db.execute(
                    "SELECT * FROM portal_import_job WHERE state='running'"
                ).fetchall():
                    self._save_result(db, job, "interrupted")

    def close(self):
        with self._lock:
            self._closed = True
        self._executor.shutdown(wait=True)

    def matches_scope(self, write_scope) -> bool:
        return write_scope is None or write_scope == self._scope

    def check_disconnect(self, install_id: str) -> None:
        with self._lock:
            if self._active_install == install_id:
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
            return {"job": job}
        if action == "apply":
            return self._apply(install_id, payload.get("plan_id"), security)
        install = self._installation(install_id)
        roots, types = self._sources(install)
        source_id = _fingerprint([install_id, roots, types])
        if action == "options":
            return {
                "source_id": source_id,
                "roots": list(roots),
                "types": list(types),
                "egress": self._egress(security),
                "job": self._job(install_id, include_changed=False),
            }
        if payload.get("source_id") != source_id:
            raise ConflictError(message="Agent import source changed; reopen import options")
        if "retry_job_id" in payload:
            job_id = payload["retry_job_id"]
            if (
                payload.keys() & {"types", "reextract"}
                or not isinstance(job_id, str) or not _PLAN_ID.fullmatch(job_id)
            ):
                raise ValidationError("expected an Agent import job ID for retry")
            return self._retry_preview(install, roots, types, job_id, security)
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

    def latest_jobs(self, install_ids) -> dict:
        ids = tuple(set(install_ids))
        if not ids or not self._db.is_file():
            return {}
        with closing(self._open_db()) as db:
            if not _jobs_exist(db):
                return {}
            marks = ",".join("?" for _ in ids)
            rows = db.execute(
                "SELECT * FROM (SELECT *, row_number() OVER "
                "(PARTITION BY install_id ORDER BY started_at DESC) AS position "
                f"FROM portal_import_job WHERE target=? AND install_id IN ({marks})) "
                "WHERE position=1",
                (self._target, *ids),
            ).fetchall()
            return {row["install_id"]: _job_result(db, row) for row in rows}

    def _installation(self, install_id):
        install = _load_install(self._home, install_id)
        message = "connected Agent installation not found"
        if install is None or install.state != STATE_CONNECTED or install.host not in READERS:
            raise NotFoundError(message=message)
        if not self._http.installation_active(self._home, install_id):
            raise NotFoundError(message=message)
        return install

    def _sources(self, install):
        scan = probe_all(replace(load_scan_grant(self._home), allowed=True))
        matches = [result for result in scan.results
                   if result.state == "found" and _same_instance(install, result)]
        if install.host == "dsh" and len(matches) > 1:
            # Only one profile owns the shared official DSH session directory.
            matches = [result for result in matches if result.memory_roots and result.importable]
        if len(matches) != 1:
            return (), ()
        return matches[0].memory_roots, matches[0].importable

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
        grant = SyncGrant.from_dict(install.sync)
        message = "Agent import authorization changed; preview again"
        if grant is None or grant.revoked:
            raise ConflictError(message=message)
        if (
            grant.target_space != self._target
            or grant.roots != roots or not grant.types.issubset(types)
        ):
            raise ConflictError(message=message)
        latest = self._job(install.install_id, include_changed=False)
        if (
            not latest or latest["job_id"] != job_id
            or latest["state"] not in {"partial", "interrupted"}
        ):
            raise ConflictError(message="Agent import result changed; preview again")
        with closing(self._open_db()) as db:
            job = db.execute("SELECT * FROM portal_import_job WHERE id=?", (job_id,)).fetchone()
            manifest = json.loads(job["manifest"])
            candidates = db.execute(
                "SELECT root, item_id, digest FROM sync_source "
                "WHERE install_id=? AND target_space=? AND grant_id=? AND grant_version=? "
                "AND state='retryable' AND last_seen>=?",
                (install.install_id, self._target, grant.grant_id,
                 grant.version, job["started_at"]),
            )
            retry_writes = {}
            prefix = f"{grant.grant_id}|{self._target}|"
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
            if self._active is not None:
                raise AgentImportBusyError()
        current = SyncGrant.from_dict(install.sync)
        if current is None or current.revoked or current.target_space != self._target:
            # The reader scope is pinned to the roots already checked by the source probe.
            grant = replace(new_grant([], types=set(types), target_space=self._target), roots=roots)
        elif reextract is not None and current.roots == roots and types <= current.types:
            grant = current
        elif (current.roots, current.types) != (roots, types):
            grant = change_grant(current, roots=roots, types=types)
        else:
            grant = current
        report = self._run(install, grant, security, retry_writes=retry_writes, reextract=reextract)
        summary = _summary(report)
        egress = self._egress(security)
        if report.failed:
            return {"plan_id": None, **summary}
        plan = SyncPlan(
            install_id=install.install_id, grant_id=grant.grant_id,
            grant_version=grant.version, target_space=self._target, writes=report.pending,
            read_issues=report.read_issues, pending_only=True,
        )
        with self._lock:
            if self._active is not None:
                raise AgentImportBusyError()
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
            )
        response = {"plan_id": plan.plan_id, "egress": egress, **summary}
        if retry_writes is not None:
            response["retry_requires_confirmation"] = prior_egress != _fingerprint(egress)
        return response

    def _apply(self, install_id, plan_id, security):
        if not isinstance(plan_id, str) or not _PLAN_ID.fullmatch(plan_id):
            raise ValidationError("invalid Agent import plan ID")
        with self._lock:
            previous = self._job(install_id, plan_id)
            if previous is not None:
                return {"job": previous}
            if self._active is not None:
                raise AgentImportBusyError()
            if self._closed:
                raise ConflictError(message="Agent import service is closing")
            preview = self._plans.get(plan_id)
            if (
                preview is None or preview.plan.install_id != install_id
                or time.time() - preview.plan.created_at > _PLAN_TTL
            ):
                raise ConflictError(message="Agent import plan expired; preview again")
            install = self._installation(install_id)
            if install != preview.installation:
                raise ConflictError(message="Agent import authorization changed; preview again")
            if preview.egress != self._egress(security):
                raise ConflictError(message="Agent import destinations changed; preview again")
            if SyncGrant.from_dict(install.sync) != preview.grant:
                install = set_sync_grant(self._home, install_id, preview.grant, expected=install)
            self._create_job(preview)
            self._active = plan_id
            self._active_install = install_id
            self._plans.pop(plan_id)
            try:
                self._executor.submit(self._execute, install, preview, security)
            except RuntimeError:
                self._active = None
                self._active_install = None
                self._finish_job(plan_id, "interrupted")
                raise
        return {"job": self._job(install_id, plan_id)}

    def _grant_matches(self, install):
        current = _load_install(self._home, install.install_id)
        return (
            current is not None and current.state == STATE_CONNECTED
            and current.host == install.host and current.instance == install.instance
            and current.sync == install.sync
            and self._http.installation_active(self._home, install.install_id)
        )

    def _run(self, install, grant, security, *, plan=None, retry_writes=None, reextract=None):
        reading = plan is None
        with closing(SyncLedger(self._db, read_only=reading)) as ledger:
            engine = SyncEngine(
                self._api, ledger, receipt_epoch=self._api.receipt_epoch, write_scope=self._scope,
                check_target_outputs=True, isolate_unconfirmed=True, retry_writes=retry_writes,
                reextract=reextract,
                lock_path=(None if reading else
                           self._home.installs_dir / install.install_id / "sync.lock"),
                grant_check=lambda _: not self._closed and self._grant_matches(install),
            )
            manual_grant = replace(
                grant, mirror_deletes=False,
                types=frozenset({"session_turn"}) if reextract is not None else grant.types,
            )
            return engine.run_scan(
                security, install, READERS[install.host](),
                SourceAccess(manual_grant, skip_truncated=True),
                manual_grant, dry_run=plan is None, plan=plan,
            )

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
                plan=preview.plan, retry_writes=preview.retry_writes, reextract=preview.reextract,
            )
            needs_review = report.failed or report.unconfirmed or report.blocked
            state = "partial" if needs_review else "complete"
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
        finally:
            with self._lock:
                self._active = None
                self._active_install = None

    def _open_db(self):
        db = sqlite3.connect(self._db)
        db.row_factory = sqlite3.Row
        return db

    def _create_job(self, preview):
        self._http.prepare_home(self._home)
        private_directory(self._home.data_dir)
        if not self._db.is_file():
            SyncLedger(self._db).close()
        manifest = {
            key: (digest, key in preview.replacements)
            for key, digest in preview.plan.writes.items()
        }
        summary = {
            **preview.summary, "added": 0, "updated": 0, "unprocessed": len(manifest),
            "egress_fingerprint": _fingerprint(preview.egress),
        }
        with closing(self._open_db()) as db, db:
            db.execute(_JOBS_TABLE)
            db.execute(
                "INSERT INTO portal_import_job VALUES (?, ?, ?, ?, 'running', ?, ?)",
                (preview.plan.plan_id, preview.plan.install_id, self._target, time.time(),
                 json.dumps(manifest), json.dumps(summary)),
            )

    def _finish_job(self, job_id, state, report=None):
        with closing(self._open_db()) as db, db:
            row = db.execute("SELECT * FROM portal_import_job WHERE id=?", (job_id,)).fetchone()
            return self._save_result(db, row, state, report)

    @staticmethod
    def _save_result(db, row, state, report=None):
        stored = json.loads(row["summary"])
        summary = stored if report is None else {
            **_summary(report), "egress_fingerprint": stored.get("egress_fingerprint"),
        }
        if state != "changed":
            counts = _progress(db, row, row["target"], row["install_id"])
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
            return _job_result(db, row) if row is not None else None


def _jobs_exist(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='portal_import_job'").fetchone()


def _job_result(db, row):
    summary = json.loads(row["summary"])
    summary.pop("egress_fingerprint", None)
    if row["state"] == "running":
        counts = _progress(db, row, row["target"], row["install_id"], running=True)
        counts["unconfirmed"] += summary["unconfirmed"]
        summary.update(counts)
    return {
        "job_id": row["id"], "state": row["state"], "started_at": row["started_at"], **summary,
    }


def _progress(db, job, target, install_id, *, running=False):
    manifest = json.loads(job["manifest"])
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
        (install_id, target, job["started_at"]),
    )
    attempted = {}
    for row in attempted_rows:
        key = f"{row['grant_id']}|{target}|{row['root']}|{row['item_id']}"
        attempted[key] = (row["digest"], row["outcome"])
    counts = dict(added=0, updated=0, failed=0, unconfirmed=0, unprocessed=0, without_output=0)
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
            "SELECT s.grant_id, s.root, s.item_id, o.unit_id FROM sync_source AS s "
            "JOIN sync_output AS o ON o.created_by_op=s.op_id AND o.target_space=s.target_space "
            "WHERE s.install_id=? AND s.target_space=? AND s.last_seen>=? AND o.origin='sync'",
            (install_id, target, job["started_at"]),
        ):
            if f"{row['grant_id']}|{target}|{row['root']}|{row['item_id']}" in completed:
                created.add(row["unit_id"])
    return {
        **counts,
        "processed": len(manifest) - counts["unprocessed"],
        "retryable": counts["failed"],
        "created_memories": len(created),
    }
