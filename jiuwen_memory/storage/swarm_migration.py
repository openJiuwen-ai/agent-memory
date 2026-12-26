# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline import into a private copy of the Local stores. Never run ingestion or inference."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from jiuwen_memory.common.audit.audit_impl.sqlite_audit_logger import SqliteAuditLogger
from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.tokenizer.tokenizer_impl.jieba_tokenizer import JiebaTokenizer
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.common.type_def.memory_codec import dumps, loads
from jiuwen_memory.storage.collective_members import Dimension, KVBackedMemberStore, Member
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore
from jiuwen_memory.storage.markdown import MarkdownStore
from jiuwen_memory.storage.markdown_impl._md_blocks import collect_blocks_from_text, content_hash
from jiuwen_memory.storage.markdown_impl._md_path import (
    collective_document_target,
    project_from_md_path,
)
from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import SqliteDocumentShadowIndex
from jiuwen_memory.storage.watchdog_impl.local_watchdog import LocalWatchdog


def _members(source, destination, owner, target, contributions):
    """Keep Local decisions, including departures. Rebuild the reverse membership index."""
    if not source.is_file() and not contributions:
        return
    rosters = {}
    if source.is_file():
        with closing(sqlite3.connect(source)) as db:
            for org, space, user, agent, session, key, raw, expiry in db.execute(
                'SELECT org,space,"user",agent,session,key,value,expires_at FROM kv'
            ):
                if (org, space, user, agent, session, key, expiry) != (
                    owner.org,
                    owner.space,
                    "",
                    "",
                    "",
                    "/collective/members",
                    None,
                ):
                    raise ValidationError("Unsupported historical membership scope")
                for kind, groups in json.loads(raw)["rosters"].items():
                    for name, entries in groups.items():
                        group = rosters.setdefault((kind, name), {})
                        for author, member, role, state in entries:
                            if author != owner.user:
                                raise ValidationError("Unexpected historical collective member")
                            scope = replace(target, agent=member)
                            group[member] = Member(scope, role, state)
    for kind, name, agent in contributions:
        rosters.setdefault((kind, name), {}).setdefault(agent, Member(replace(target, agent=agent)))
    destination.parent.mkdir(parents=True, exist_ok=True)
    with closing(KVBackedMemberStore(SQLiteKVStore(str(destination)))) as store:
        for (kind, name), incoming in rosters.items():
            dim = Dimension(target.org, target.space, kind, name)

            store.merge_missing(dim, tuple(incoming.values()))
            actual = {(m.scope.user, m.scope.agent): m for m in store.members(dim)}
            for member in incoming.values():
                status = actual[member.scope.user, member.scope.agent].status
                if (dim in store.active_dimensions(member.scope)) != (status == "active"):
                    raise ValidationError("Incomplete collective membership migration")


def _remap(unit, owner, target):
    if (unit.scope.org, unit.scope.space, unit.scope.user) != (owner.org, owner.space, owner.user):
        raise ValidationError("Historical document owner mismatch")
    unit.scope = replace(unit.scope, org=target.org, space=target.space, user=target.user)
    meta = unit.system_metadata
    author = meta.get("author_principal")
    if author in (None, "", "user:" + owner.user):
        meta["author_principal"] = "user:" + target.user
    return unit


def _indexed(source, owner, target):
    path = source / "memory/.shadow/shadow.db"
    if not path.exists():
        return []
    units = []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ("protected_document", "watchdog_pending_reconcile", "watchdog_unowned_block"):
            if table in tables and db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                raise ValidationError("Resolve protected or pending Swarm documents first")
        for uid, name, digest, state, project, raw in db.execute(
            "SELECT unit_id,md_filename,content_hash,lifecycle,project,unit_json "
            "FROM memory_unit ORDER BY rowid"
        ):
            unit = loads(raw)
            if unit is None or unit.id != uid or unit.lifecycle.value != state:
                raise ValidationError(
                    "Historical unit identity or lifecycle disagrees with its index"
                )
            if (
                not unit.segments
                or content_hash(unit.segments[0].content) != digest
                or unit.system_metadata.get("md_filename", "") != name
            ):
                raise ValidationError("Historical unit disagrees with its index")
            unit.system_metadata.setdefault("project", project)
            units.append(_remap(unit, owner, target))
    return units


def _documents(source, documents, owner, target, units, index, root):
    known = set()
    for unit in units:
        name = unit.system_metadata.get("md_filename")
        if name and unit.lifecycle.value == "active":
            known.add((name, content_hash(unit.segments[0].content)))
    recovered = []
    for name, expected in documents.items():
        data = (source / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValidationError("Historical Markdown changed during migration")
        blocks = collect_blocks_from_text(data.decode("utf-8"))
        if blocks and not units:
            project = project_from_md_path(name)
            if (
                project.casefold() in {"teams", "team_memory", ".shadow"}
                or MarkdownStore.resolve_md_path(Path(name).name, project) != name
            ):
                raise ValidationError("Legacy document requires an explicit author")
            for _, body, _ in blocks:
                recovered.append(
                    LocalWatchdog.build_document_unit(
                        name, body, replace(target, agent=owner.agent), project=project
                    )
                )
        elif any((name, digest) not in known for digest, _, _ in blocks):
            raise ValidationError("Historical Markdown has unindexed or inactive content")
        for digest, _, _ in blocks:
            known.discard((name, digest))
        dest = root / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        current = dest.read_bytes() if dest.exists() else b""
        if index.protected_document(name) is not None:
            raise ValidationError("Cannot merge into a protected document")
        if not dest.exists() or data not in current:
            dest.write_bytes(current + (b"\n\n" if current else b"") + data)
    if known:
        raise ValidationError("Historical memory body is missing from Markdown")
    return recovered


def merge_documents(source: Path, shadow: Path, documents: dict, owner: dict, target: Scope):
    """Build the Local lexical index directly, preserving unit IDs, text and lifecycle."""
    owner = Scope(**owner)
    root = shadow.parent.parent / "documents"
    # Initialize only the Local schemas, never install triggers from old SQLite files.
    for old, dest in (
        ("content.sqlite3", shadow.parent / "kv.db"),
        ("memory/.shadow/memory-dreaming.db", root / "memory/.shadow/memory-dreaming.db"),
    ):
        if (source / old).is_file() and not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            with closing(SQLiteKVStore(str(dest))) as kv:
                kv.health()
    if (source / "audit.sqlite3").is_file() and not (shadow.parent / "audit.db").exists():
        with closing(SqliteAuditLogger(str(shadow.parent / "audit.db"))) as audit:
            audit.require_mode(chained=False)
    units = _indexed(source, owner, target)
    contributions = set()
    with closing(SqliteDocumentShadowIndex(str(shadow), tokenizer=JiebaTokenizer())) as index:
        index.health()
        recovered = _documents(source, documents, owner, target, units, index, root)
        units.extend(recovered)
        incoming = []
        with closing(sqlite3.connect(shadow)) as db:
            for unit in units:
                meta = unit.system_metadata
                destination = collective_document_target(meta.get("md_filename", ""))
                if (
                    destination
                    and destination[0] in ("team", "group", "project")
                    and unit.lifecycle.value == "active"
                ):
                    contributions.add((*destination, unit.scope.agent))
                prior = db.execute(
                    "SELECT unit_json FROM memory_unit WHERE unit_id=?", (unit.id,)
                ).fetchone()
                if prior:
                    if dumps(loads(prior[0])) != dumps(unit):
                        raise ValidationError("Conflicting Local and historical memory IDs")
                else:
                    incoming.append(unit)
        if incoming:
            index.insert_units(target, incoming)
    _members(
        source / "memory/.shadow/members.db",
        root / "memory/.shadow/members.db",
        owner,
        target,
        contributions,
    )
    with closing(sqlite3.connect(shadow)) as db:
        for unit in units:
            found = db.execute(
                "SELECT u.unit_json FROM memory_unit u JOIN memory_fts f ON f.rowid=u.rowid "
                "WHERE u.unit_id=?",
                (unit.id,),
            ).fetchone()
            if not found or dumps(loads(found[0])) != dumps(unit):
                raise ValidationError("Imported unit or its search index failed verification")
    return len(units)
