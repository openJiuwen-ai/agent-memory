# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read-only preflight for the personal HTTP library and the Local destination."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

import yaml

from jiuwen_memory_entry.local.discovery import ServiceUnavailable

EXPERIENCE = "memory/experience/EXPERIENCE.md"
EXPERIENCE_META = "memory/experience/.EXPERIENCE.meta.json"
PORTAL_DB = "memory/.shadow/portal-config.db"


@dataclass(frozen=True)
class LegacyInventory:
    owner: dict[str, str]
    indexed: int
    documents: dict[str, str]


@contextmanager
def read_db(path: Path):
    # immutable=1 would ignore committed rows still present in a WAL.
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            # Older SQLite versions reject the 0.2.2 json_extract expression indexes
            # with trusted_schema=OFF. Do not register functions or load extensions.
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            yield db
    except sqlite3.Error as exc:
        raise ServiceUnavailable(f"Cannot inspect Swarm memory database {path}") from exc


def _present(path: Path) -> bool:
    try:
        return path.stat().st_size > 0
    except FileNotFoundError:
        return False


def _documents(root: Path) -> dict[str, str]:
    documents = {}
    for path in root.rglob("*.md"):
        if path.name not in {"USER.md", "MEMORY.md", "EXPERIENCE.md"} and not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}[.]md",
            path.name,
        ):
            continue
        data = path.read_bytes()
        # Include empty files and headings in the manifest so cleanup accounts for them too.
        documents[path.relative_to(root).as_posix()] = hashlib.sha256(data).hexdigest()
    if EXPERIENCE in documents:
        metadata = root / EXPERIENCE_META
        if not metadata.is_file():
            raise ServiceUnavailable("Missing Swarm experience metadata")
        documents[EXPERIENCE_META] = hashlib.sha256(metadata.read_bytes()).hexdigest()
    return documents


def check_revocations(root: Path) -> None:
    pending = root / "pending-revocations.sqlite3"
    if _present(pending):
        with read_db(pending) as db:
            if db.execute("SELECT 1 FROM pending LIMIT 1").fetchone():
                raise ServiceUnavailable("Resolve pending Swarm membership changes before upgrade")


def _space_metadata(org: str, space: str, user: str, agent: str, session: str, key: str) -> bool:
    # KVSpaceManager writes these even before the first memory is created.
    if user or agent or session:
        return False
    if org and space:
        return key in ("/space/info", "/space/members")
    if org or space:
        return False
    return (
        re.fullmatch(
            r"/(?:spaces/by-id|index/principal/[A-Za-z0-9_-]+)/[A-Za-z0-9_-]+",
            key,
        )
        is not None
    )


def swarm_settings(workspace: Path) -> dict[str, str]:
    config = workspace / "config/config.yaml"
    if config.resolve() != config or not config.is_file():
        raise ServiceUnavailable("Cannot verify the Swarm workspace configuration")
    data = yaml.safe_load(config.read_text(encoding="utf-8-sig"))
    settings = data
    for key in ("memory", "builtin", "jiuwen"):
        settings = settings.get(key) if isinstance(settings, dict) else None
    if not isinstance(settings, dict):
        raise ServiceUnavailable("Missing Swarm personal memory settings")
    return settings


def configured_owner(workspace: Path) -> dict[str, str]:
    settings = swarm_settings(workspace)
    user = settings.get("user_id")
    if user == "${MEMORY_USER_ID:-__default__}":
        user = os.environ.get("MEMORY_USER_ID")
    if user in (None, "", "__default__"):
        user = "developer"
    owner = {
        "org": settings.get("identity_org") or "local",
        "user": user,
        # The managed HTTP server always forced an empty space, even for overrides.
        "space": "",
        "agent": settings.get("agent_id") or "main_agent",
    }
    if any(not isinstance(v, str) or "${" in v or v != v.strip() for v in owner.values()):
        raise ServiceUnavailable("Unresolved Swarm memory owner configuration")
    return owner


def _members(path: Path) -> set[tuple[str, str, str]]:
    owners = set()
    if _present(path):
        with read_db(path) as db:
            for org, space, raw in db.execute(
                "SELECT org, space, value FROM kv WHERE key='/collective/members'"
            ):
                try:
                    for roster in json.loads(raw)["rosters"].values():
                        for members in roster.values():
                            owners.update((org, space, user) for user, _, _, _ in members)
                except (AttributeError, KeyError, TypeError, ValueError) as exc:
                    raise ServiceUnavailable("Invalid Swarm HTTP membership snapshot") from exc
    return owners


def inspect_legacy(root: Path, workspace: Path) -> LegacyInventory | None:
    check_revocations(root)
    shadow = root / "memory/.shadow/shadow.db"
    kv = root / "content.sqlite3"
    owners = _members(root / "memory/.shadow/members.db")
    shared = set()
    indexed = 0
    if _present(shadow):
        with read_db(shadow) as db:
            for org, space, user, experience, count in db.execute(
                """SELECT org, space, "user", md_filename=? AND agent='' AND session=''
                          AS shared_experience, count(*)
                   FROM memory_unit GROUP BY org, space, "user", shared_experience""",
                (EXPERIENCE,),
            ):
                if experience and not user:
                    shared.add((org, space))
                else:
                    owners.add((org, space, user))
                indexed += count
            # The first watcher pass treats missing Markdown as a deletion. Refuse
            # to open an incomplete copy before that can supersede historical rows.
            for (name,) in db.execute(
                "SELECT DISTINCT md_filename FROM memory_unit "
                "WHERE lifecycle='active' AND md_filename != ''",
            ):
                path = root / name
                if not path.resolve().is_relative_to(root) or not _present(path):
                    raise ServiceUnavailable("Swarm HTTP index references missing Markdown")
    has_kv = False
    if _present(kv):
        with read_db(kv) as db:
            for org, space, user in db.execute('SELECT DISTINCT org, space, "user" FROM kv'):
                has_kv = True
                if user:
                    owners.add((org, space, user))
    documents = _documents(root)
    if not (documents or owners or has_kv or _present(root / PORTAL_DB)):
        return None
    owner = configured_owner(workspace)
    if shared - {(owner["org"], owner["space"])}:
        raise ServiceUnavailable("Unexpected Swarm experience space")
    if owners and owners != {(owner["org"], owner["space"], owner["user"])}:
        raise ServiceUnavailable("Ambiguous Swarm HTTP library owner; verify org, space and user")
    return LegacyInventory(owner, indexed, documents)
