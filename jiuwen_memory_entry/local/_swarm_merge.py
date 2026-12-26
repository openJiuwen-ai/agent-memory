# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SQLite snapshots and checks for the offline Swarm upgrade."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from jiuwen_memory_entry.local._swarm_inventory import _space_metadata, read_db
from jiuwen_memory_entry.local.discovery import ServiceUnavailable

SHADOW = "memory/.shadow/shadow.db"
DREAMING = "memory/.shadow/memory-dreaming.db"
DATABASES = {
    SHADOW: "data/shadow.db",
    "content.sqlite3": "data/kv.db",
    "audit.sqlite3": "data/audit.db",
    "memory/.shadow/members.db": "documents/memory/.shadow/members.db",
    DREAMING: "documents/" + DREAMING,
}


def snapshot(path: Path, dest: Path):
    if not path.is_file():
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    with read_db(path) as db, closing(sqlite3.connect(dest)) as out:
        db.backup(out)
        if out.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ServiceUnavailable("Failed Swarm database integrity check")


def checkpoint(path: Path):
    for candidate in (path, *(Path(str(path) + s) for s in ("-wal", "-journal", "-shm"))):
        if candidate.resolve() != candidate or candidate.is_symlink():
            raise ServiceUnavailable("Redirected Local database or journal")
        if candidate.exists() and (not candidate.is_file() or candidate.stat().st_nlink != 1):
            raise ServiceUnavailable("Unsafe Local database or journal")
    if not path.is_file():
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=1)) as db:
        if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise ServiceUnavailable("Swarm database is busy")
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-journal", "-shm")):
        raise ServiceUnavailable("Swarm database is still open")


def _merge_kv(old, new, owner, target, *, scheduler=False):
    for org, space, user, agent, session, key, value, expiry in old.execute(
        'SELECT org,space,"user",agent,session,key,value,expires_at FROM kv'
    ):
        if scheduler:
            if (org, space) != ("__kernel__", "dreaming") or not key.startswith("dreaming:"):
                raise ServiceUnavailable("Unknown scheduler entry")
        elif _space_metadata(org, space, user, agent, session, key):
            # Installation grants are provisioned by the Local runtime, never by old ACLs.
            continue
        elif (org, space, user) == (owner["org"], owner["space"], owner["user"]):
            org, space, user = target.org, target.space, target.user
            if key.startswith(("/memory/", "/messages/")):
                payload = json.loads(value)
                if isinstance(payload, dict) and "scope" in payload:
                    scope = payload["scope"]
                    if not isinstance(scope, list) or len(scope) != 5:
                        raise ServiceUnavailable("Unsupported historical KV scope")
                    scope[:3] = [org, space, user]
                    value = json.dumps(payload, ensure_ascii=False).encode()
        else:
            raise ServiceUnavailable("Cannot attribute historical KV entry")
        identity = (org, space, user, agent, session, key)
        found = new.execute(
            'SELECT value,expires_at FROM kv WHERE org=? AND space=? AND "user"=? '
            "AND agent=? AND session=? AND key=?",
            identity,
        ).fetchone()
        if found is None:
            new.execute(
                'INSERT INTO kv(org,space,"user",agent,session,key,value,expires_at) '
                "VALUES (?,?,?,?,?,?,?,?)",
                (*identity, value, expiry),
            )
        elif not scheduler and found != (value, expiry):
            raise ServiceUnavailable("Conflicting Swarm KV value")


def _merge_audit(old, new):
    if any(db.execute("PRAGMA user_version").fetchone()[0] for db in (old, new)):
        raise ServiceUnavailable("Cannot merge chained audits as ordinary audit events")
    columns = [row[1] for row in new.execute("PRAGMA table_info(audit_events)") if row[1] != "seq"]
    if not columns or not all(name.isidentifier() for name in columns):
        raise ServiceUnavailable("Unexpected audit schema")
    names = ",".join(columns)
    values = ",".join("?" for _ in columns)
    id_index = columns.index("id")
    for row in old.execute(f"SELECT {names} FROM audit_events ORDER BY seq"):
        # AuditEvent.id defaults to "" for authentication events. Even identical
        # anonymous rows are separate events. The staging plan makes retries safe.
        event_id = row[id_index]
        if event_id:
            prior = new.execute(
                f"SELECT {names} FROM audit_events WHERE id=?", (event_id,)
            ).fetchone()
            if prior is not None:
                if prior != row:
                    raise ServiceUnavailable("Conflicting Swarm audit event")
                continue
        new.execute(f"INSERT INTO audit_events ({names}) VALUES ({values})", row)


def merge_auxiliary(source, stage, owner, target):
    for relative in ("content.sqlite3", "audit.sqlite3", DREAMING):
        path = source / relative
        if not path.is_file():
            continue
        dest = stage / DATABASES[relative]
        if not dest.is_file():
            raise ServiceUnavailable("Swarm staging database was not initialized")
        with read_db(path) as old, closing(sqlite3.connect(dest)) as new, new:
            if relative == "audit.sqlite3":
                _merge_audit(old, new)
            else:
                _merge_kv(old, new, owner, target, scheduler=relative == DREAMING)


def verify_rows(stage: Path, home: Path):
    # Compare exact serialized units after the real watchdog's first reconciliation.
    # Local startup may append audit events or provision additional space keys.
    for name, table, columns in (
        (
            "data/shadow.db",
            "memory_unit",
            'unit_id,org,space,"user",agent,session,md_filename,project,category,lifecycle,content_hash,unit_json',
        ),
        ("documents/memory/.shadow/members.db", "kv", "*"),
        ("data/kv.db", "kv", "*"),
        ("data/audit.db", "audit_events", "*"),
    ):
        if not (stage / name).is_file():
            continue
        with read_db(home / name) as db:
            db.execute("ATTACH DATABASE ? AS expected", ((stage / name).as_uri() + "?mode=ro",))
            where = ""
            if name == "data/kv.db":
                where = """ WHERE NOT (key IN ('/space/info','/space/members')
                      AND org!='' AND space!='' AND "user"='' AND agent='' AND session='')"""
            if db.execute(
                f"SELECT {columns} FROM expected.{table}{where} "
                f"EXCEPT SELECT {columns} FROM main.{table} LIMIT 1"
            ).fetchone():
                raise ServiceUnavailable("Swarm migration did not preserve all Local records")
            if (
                table == "memory_unit"
                and db.execute("SELECT 1 FROM watchdog_pending_reconcile LIMIT 1").fetchone()
            ):
                raise ServiceUnavailable("Historical memory reconciliation is incomplete")
            if (
                table == "memory_unit"
                and db.execute(
                    "SELECT u.unit_id,f.content FROM expected.memory_unit u "
                    "JOIN expected.memory_fts f ON u.rowid=f.rowid EXCEPT "
                    "SELECT u.unit_id,f.content FROM main.memory_unit u "
                    "JOIN main.memory_fts f ON u.rowid=f.rowid LIMIT 1"
                ).fetchone()
            ):
                raise ServiceUnavailable("Local full-text index changed during migration")


def digest(path):
    if not path.exists():
        return None
    if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
        raise ServiceUnavailable("Unexpected migration file")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()
