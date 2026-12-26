# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Migration is complete only after Local reconciliation and membership provisioning."""

import json
import shutil
import sqlite3
from contextlib import closing
from dataclasses import replace
from unittest.mock import Mock

import pytest
import yaml

from jiuwen_memory.api import Scope, ValidationError
from jiuwen_memory.common.audit.audit_impl.sqlite_audit_logger import SqliteAuditLogger
from jiuwen_memory.common.type_def import MemoryTier, MemoryUnit, Segment
from jiuwen_memory.common.type_def.audit import AuditEvent
from jiuwen_memory.common.type_def.memory_codec import loads
from jiuwen_memory.storage.collective_members import Dimension, KVBackedMemberStore, Member
from jiuwen_memory.storage.kv_impl.sqlite_kv_store import SQLiteKVStore
from jiuwen_memory.storage.markdown_impl.local_markdown_store import LocalMarkdownStore
from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import SqliteDocumentShadowIndex
from jiuwen_memory_entry.local import swarm_legacy_storage as migration
from jiuwen_memory_entry.local._swarm_inventory import read_db
from jiuwen_memory_entry.local.discovery import ServiceUnavailable
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.install import step_install_id

pytestmark = pytest.mark.unit
SHADOW = "memory/.shadow/shadow.db"
DREAMING = "memory/.shadow/memory-dreaming.db"
SCHEDULER = Scope(org="__kernel__", space="dreaming")


def test_empty_audit_ids_preserve_each_event_and_retry_only_once(workspace):
    home, root = workspace
    shared = AuditEvent(id="existing", action="list")
    auth = AuditEvent(action="authenticate", decision="allow")
    with closing(SqliteAuditLogger(str(home.data_dir / "audit.db"))) as local:
        local.record(AuditEvent(action="authenticate", decision="deny"))
        local.record(shared)
    with closing(SqliteAuditLogger(str(root / "audit.sqlite3"))) as old:
        old.record(auth)
        old.record(shared)
        old.record(auth)
    with migration.storage_session(home, "interrupted"):
        assert root.exists()
    with migration.storage_session(home, "retry") as session:
        session.commit(_service())
    with read_db(home.data_dir / "audit.db") as db:
        assert db.execute("SELECT id,decision FROM audit_events ORDER BY seq").fetchall() == [
            ("", "deny"),
            ("existing", ""),
            ("", "allow"),
            ("", "allow"),
        ]


def test_nonempty_conflicting_audit_ids_preserve_both_databases(workspace):
    home, root = workspace
    for path, action in ((home.data_dir / "audit.db", "list"), (root / "audit.sqlite3", "get")):
        with closing(SqliteAuditLogger(str(path))) as audit:
            audit.record(AuditEvent(id="shared-id", action=action))
    with pytest.raises(ServiceUnavailable, match="Conflicting Swarm audit event"):
        with migration.storage_session(home, "worker"):
            pytest.fail("conflicting audit IDs must prevent publication")
    with read_db(home.data_dir / "audit.db") as local, read_db(root / "audit.sqlite3") as old:
        assert local.execute("SELECT action FROM audit_events").fetchall() == [("list",)]
        assert old.execute("SELECT action FROM audit_events").fetchall() == [("get",)]


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    # Tokenizer performance is orthogonal to the storage and lifecycle checks.
    monkeypatch.setattr(
        "jiuwen_memory.storage.swarm_migration.JiebaTokenizer.tokenize",
        lambda _, text: text.split(),
    )
    tmp_path = tmp_path.resolve()
    home = MemoryHome(tmp_path / "memory/agent-memory")
    init_home(
        home, document_root=home.root / "documents", model=ModelSettings(), swarm_managed=True
    )
    (tmp_path / "config").mkdir()
    (tmp_path / "config/config.yaml").write_text("memory: {builtin: {jiuwen: {managed: true}}}")
    root = tmp_path / "profile/agent/memory/managed-http"
    root.mkdir(parents=True)
    (root / "USER.md").write_text("# Profile\nOriginal memory")
    return home, root


def _service():
    service = Mock()
    service.ensure_space_membership.return_value = {"state": "complete", "space": "default"}
    return service


def _write(root, shadow, scope, uid, text):
    unit = MemoryUnit(
        id=uid,
        scope=scope,
        tier=MemoryTier.SEMANTIC,
        segments=[Segment(content=text)],
        tags=["unchanged"],
        source_ref="source-" + uid,
        system_metadata={"memory_class": "user_profile"},
    )
    LocalMarkdownStore(root=str(root)).write(scope, [unit])
    with closing(
        SqliteDocumentShadowIndex(str(shadow), tokenizer=Mock(tokenize=str.split))
    ) as index:
        index.insert_units(scope, [unit])
    return unit


def _units(home):
    with read_db(home.data_dir / "shadow.db") as db:
        return {
            uid: loads(raw) for uid, raw in db.execute("SELECT unit_id,unit_json FROM memory_unit")
        }


def test_populated_stores_merge_without_inference_or_lost_members(workspace):
    home, root = workspace
    install = step_install_id(home, "jiuwenswarm", org="local", project="default", capture=None)
    target = replace(install.actor, space="default", agent="main_agent")
    owner = Scope(org="local", user="developer", agent="main_agent")
    (root / "USER.md").unlink()
    original = _write(root, root / SHADOW, owner, "old", "Unmodified 0.2.2 text")
    _write(
        home.root / "documents", home.data_dir / "shadow.db", target, "new", "Current Local text"
    )
    for directory, scope, key in ((root, owner, "old"), (home.root / "documents", target, "new")):
        path = directory / "memory/.shadow/members.db"
        with closing(KVBackedMemberStore(SQLiteKVStore(str(path)))) as store:
            store.initialize(
                Dimension(scope.org, scope.space, "team", key), [Member(scope)], host_managed=True
            )
    with closing(SQLiteKVStore(str(root / "content.sqlite3"))) as kv:
        kv.insert(owner, "/original", b"source")
    with closing(SQLiteKVStore(str(home.data_dir / "kv.db"))) as kv:
        kv.insert(target, "/local", b"existing")
        kv.insert(Scope(org="local", space="default"), "/space/members", b"existing grants")
    marker = home.run_dir / "swarm-merge-required.json"
    marker.write_text("{}")
    service = _service()
    with migration.storage_session(home, "first") as session:
        assert root.exists()
        session.commit(service)
        session.commit(service)
    service.ensure_space_membership.assert_called_once_with(
        "local", "default", replace(target, agent="")
    )
    assert not marker.exists() and not root.exists()
    assert not (home.data_dir / "swarm-upgrade").exists()
    units = _units(home)
    assert set(units) == {"new", "old"}
    assert units["new"].content == "Current Local text"
    old = units["old"]
    assert old.scope == target and old.content == original.content
    assert (
        old.tags == original.tags
        and old.source_ref == original.source_ref
        and old.temporal == original.temporal
    )
    with closing(SQLiteKVStore(str(home.data_dir / "kv.db"))) as kv:
        assert kv.get(target, "/original") == b"source"
        assert kv.get(target, "/local") == b"existing"
        assert kv.get(Scope(org="local", space="default"), "/space/members") == b"existing grants"
    with closing(
        KVBackedMemberStore(SQLiteKVStore(str(home.root / "documents/memory/.shadow/members.db")))
    ) as store:
        assert {dim.id for dim in store.active_dimensions(target)} == {"old", "new"}
    with migration.storage_session(home, "restart") as session:
        assert session is None
    assert (home.root / "documents/USER.md").read_text().count(original.content) == 1


def _bind_previous_library(home, root, required=()):
    inv = migration.inspect_legacy(root, home.root.parent.parent)
    binding = {
        "root": str(root),
        "type": "swarm_managed_http",
        "layout_version": 1,
        "owner": inv.owner,
    }
    config = yaml.safe_load(home.service_config.read_bytes())
    config["local"]["legacy_storage"] = binding
    for kind, relative in {
        "markdown_store": "",
        "kv_store": "content.sqlite3",
        "audit": "audit.sqlite3",
        "shadow_index": SHADOW,
    }.items():
        field = "root" if kind == "markdown_store" else "db_path"
        config["memory_api"][kind]["default"]["params"][field] = str(root / relative)
    home.service_config.write_text(yaml.safe_dump(config))
    backup = home.data_dir / "swarm-backups/before-test/managed-http"
    shutil.copytree(root, backup)
    receipt = home.root / "swarm-legacy.json"
    receipt.write_text(
        json.dumps(
            {
                "home": home.canonical,
                "binding": binding,
                "required": list(required),
                "snapshot": "before-test",
                "documents": inv.documents,
            }
        )
    )
    return receipt, backup


def test_fresh_home_initializes_all_auxiliary_stores(workspace):
    home, root = workspace
    owner = Scope(org="local", user="developer")
    with closing(SQLiteKVStore(str(root / "content.sqlite3"))) as kv:
        kv.insert(owner, "/original", b"source")
    with closing(SQLiteKVStore(str(root / DREAMING))) as kv:
        kv.insert(SCHEDULER, "dreaming:task", b"job")
    with closing(SqliteAuditLogger(str(root / "audit.sqlite3"))) as audit:
        audit.record(AuditEvent(id="old", action="list"))
    scheduler = home.root / "documents" / DREAMING
    for path in (scheduler, home.data_dir / "kv.db", home.data_dir / "audit.db"):
        assert not path.exists()
    with migration.storage_session(home, "first") as session:
        target = session.target
        session.commit(_service())
    with closing(SQLiteKVStore(str(scheduler))) as kv:
        assert kv.get(SCHEDULER, "dreaming:task") == b"job"
    with closing(SQLiteKVStore(str(home.data_dir / "kv.db"))) as kv:
        assert kv.get(target, "/original") == b"source"
    with read_db(home.data_dir / "audit.db") as db:
        assert db.execute("SELECT id FROM audit_events").fetchall() == [("old",)]
    assert not root.exists()


@pytest.mark.parametrize("required", [(), (DREAMING,)])
def test_migrate_previous_binding_and_remove_only_verified_snapshot(workspace, required):
    home, root = workspace
    with closing(SQLiteKVStore(str(root / DREAMING))) as kv:
        kv.insert(SCHEDULER, "dreaming:task", b"job")
    receipt, backup = _bind_previous_library(home, root, required)
    with migration.storage_session(home, "first") as session:
        assert "legacy_storage" not in yaml.safe_load(home.service_config.read_bytes())["local"]
        session.commit(_service())
    assert not receipt.exists() and not root.exists() and not backup.exists()
    assert str(root) not in home.service_config.read_text()
    assert [u.content for u in _units(home).values()] == ["Original memory"]


def test_merge_preserves_local_membership_and_historical_departures(workspace):
    home, root = workspace
    install = step_install_id(home, "jiuwenswarm", org="local", project="default", capture=None)
    target = replace(install.actor, space="default")
    old = Scope(org="local", user="developer")
    local_path = home.root / "documents/memory/.shadow/members.db"
    local_dim = Dimension(target.org, target.space, "team", "shared")
    old_dim = Dimension(old.org, old.space, "team", "shared")
    with closing(KVBackedMemberStore(SQLiteKVStore(str(local_path)))) as store:
        local = [Member(replace(target, agent=a)) for a in ("left", "current")]
        store.initialize(local_dim, local, host_managed=True)
        store.depart(local_dim, [local[0].scope])
    with closing(
        KVBackedMemberStore(SQLiteKVStore(str(root / "memory/.shadow/members.db")))
    ) as store:
        historical = [
            Member(replace(old, agent=a), "manager") for a in ("left", "current", "former")
        ]
        store.initialize(old_dim, historical, host_managed=True)
        store.depart(old_dim, [historical[-1].scope])
    with migration.storage_session(home, "worker") as session:
        session.commit(_service())
    with closing(KVBackedMemberStore(SQLiteKVStore(str(local_path)))) as store:
        assert {m.scope.agent: (m.role, m.status) for m in store.members(local_dim)} == {
            "left": ("member", "departed"),
            "current": ("member", "active"),
            "former": ("manager", "departed"),
        }


def test_keep_snapshot_with_unique_dreaming_data(workspace):
    home, root = workspace
    with closing(SQLiteKVStore(str(root / DREAMING))) as kv:
        kv.insert(SCHEDULER, "dreaming:task", b"job")
    _, backup = _bind_previous_library(home, root)
    with closing(SQLiteKVStore(str(backup / DREAMING))) as kv:
        kv.insert(SCHEDULER, "dreaming:unique", b"only in backup")
    with migration.storage_session(home, "first") as session:
        session.commit(_service())
    with closing(SQLiteKVStore(str(backup / DREAMING))) as kv:
        assert kv.get(SCHEDULER, "dreaming:unique") == b"only in backup"


@pytest.mark.parametrize(
    "invalid", ["{", "[]", "{}", "binding", "required", "documents", "snapshot"]
)
def test_invalid_receipt_keeps_original_and_backup(workspace, invalid):
    home, root = workspace
    receipt, backup = _bind_previous_library(home, root)
    data = json.loads(receipt.read_bytes())
    if invalid in data:
        data[invalid] = None
        invalid = json.dumps(data)
    receipt.write_text(invalid)
    with pytest.raises(ServiceUnavailable, match="receipt"):
        with migration.storage_session(home, "first"):
            pytest.fail("a malformed binding receipt must stop migration")
    assert receipt.exists() and (root / "USER.md").is_file() and (backup / "USER.md").is_file()


@pytest.mark.parametrize(
    "invalid", [None, "{", "[]", "{}", "before", "after", "previous", "missing_doc"]
)
def test_invalid_plan_preserves_staged_data(workspace, invalid):
    home, root = workspace
    with migration.storage_session(home, "first"):
        pass
    stage = home.data_dir / "swarm-upgrade"
    plan = stage / "plan.json"
    data = json.loads(plan.read_bytes())
    if invalid is None:
        plan.unlink()
    elif invalid == "missing_doc":
        del data["after"]["documents/USER.md"]
        plan.write_text(json.dumps(data))
    elif invalid in data:
        data[invalid] = []
        plan.write_text(json.dumps(data))
    else:
        plan.write_text(invalid)
    with pytest.raises(ServiceUnavailable, match="plan"):
        with migration.storage_session(home, "retry"):
            pytest.fail("a malformed plan must not trigger another import")
    assert (stage / "data/shadow.db").is_file() and root.exists()


def test_restart_after_cleanup_left_empty_directory(workspace):
    home, root = workspace
    with migration.storage_session(home, "first") as session:
        session.commit(_service())
    stage = home.data_dir / "swarm-upgrade"
    stage.mkdir()
    with migration.storage_session(home, "restart") as session:
        assert session is None
    assert not stage.exists() and not root.exists() and len(_units(home)) == 1


def test_retries_published_migration_after_missing_grant(workspace):
    home, root = workspace
    with migration.storage_session(home, "first") as session:
        service = _service()
        service.ensure_space_membership.return_value = {"state": "failed"}
        with pytest.raises(ServiceUnavailable, match="provision"):
            session.commit(service)
        assert root.exists()
        ids = set(_units(home))
    with migration.storage_session(home, "retry") as session:
        session.commit(_service())
    assert set(_units(home)) == ids and not root.exists()
    assert (home.root / "documents/USER.md").read_text().count("Original memory") == 1


def test_changed_source_or_destination_prevents_deletion(workspace):
    home, root = workspace
    with migration.storage_session(home, "first") as session:
        (root / "USER.md").write_text("new external content")
        with pytest.raises(ServiceUnavailable, match="changed"):
            session.commit(_service())
        assert (root / "USER.md").read_text() == "new external content"
        (root / "USER.md").write_text("# Profile\nOriginal memory")
        with closing(sqlite3.connect(home.data_dir / "shadow.db")) as db, db:
            db.execute("DELETE FROM memory_unit")
        with pytest.raises(ServiceUnavailable, match="preserve"):
            session.commit(_service())
        assert root.exists()


def test_conflicting_ids_preserve_both_stores(workspace):
    home, root = workspace
    (root / "USER.md").unlink()
    _write(root, root / SHADOW, Scope(org="local", user="developer"), "same", "Old")
    _write(
        home.root / "documents",
        home.data_dir / "shadow.db",
        Scope(org="local", user="local"),
        "same",
        "Current",
    )
    with pytest.raises(ValidationError, match="Conflicting"):
        with migration.storage_session(home, "test"):
            pytest.fail("must detect the conflict before startup")
    assert _units(home)["same"].content == "Current"
    assert "Old" in (root / "USER.md").read_text()


def test_unknown_files_are_never_deleted(workspace):
    home, root = workspace
    (root / "personal.txt").write_text("mine")
    with pytest.raises(ServiceUnavailable, match="Unrecognized"):
        with migration.storage_session(home, "test"):
            pytest.fail("unrecognized file")
    assert (root / "personal.txt").read_text() == "mine"


def test_interrupted_publication_resumes_from_verified_stage(workspace, monkeypatch):
    home, root = workspace
    replace_file = migration.os.replace

    def interrupt(source, destination):
        if destination == home.root / "documents/USER.md":
            raise OSError("interrupted publish")
        return replace_file(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(migration.os, "replace", interrupt)
        with pytest.raises(OSError, match="interrupted publish"):
            with migration.storage_session(home, "test"):
                pytest.fail("must not serve during publication")
    ids = set(_units(home))
    assert len(ids) == 1 and root.exists()
    with migration.storage_session(home, "retry") as session:
        session.commit(_service())
    assert set(_units(home)) == ids and not root.exists()


def test_interrupted_cleanup_rechecks_destination(workspace, monkeypatch):
    home, root = workspace
    with migration.storage_session(home, "test") as session, monkeypatch.context() as patch:
        patch.setattr(migration, "_remove_checked", Mock(side_effect=OSError("busy")))
        with pytest.raises(OSError, match="busy"):
            session.commit(_service())
    retired = root.with_name(".managed-http-migrated")
    assert retired.exists()
    doc = home.root / "documents/USER.md"
    original = doc.read_bytes()
    doc.write_bytes(b"changed")
    with pytest.raises(ServiceUnavailable, match="before cleanup"):
        with migration.storage_session(home, "retry"):
            pytest.fail("must recheck before cleanup")
    assert retired.exists()
    doc.write_bytes(original)
    with migration.storage_session(home, "final") as session:
        assert session is None
    assert not retired.exists() and len(_units(home)) == 1


def test_reserved_install_matches_the_subsequent_swarm_connection(workspace):
    from jiuwen_memory_entry.local.hosts.registry import HOSTS
    from jiuwen_memory_entry.local.install import InstanceRef

    home, _ = workspace
    with migration.storage_session(home, "worker") as session:
        target = session.target
        session.commit(_service())
    install = step_install_id(
        home,
        "jiuwenswarm",
        org="local",
        project="default",
        capture=None,
        instance=InstanceRef("jiuwenswarm", **HOSTS["jiuwenswarm"].instance()),
    )
    assert target == replace(install.actor, space=install.project)
