"""Shared ledger reference isolation between CLI and Portal imports."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from jiuwen_memory_entry.local.sync.ledger import (
    PORTAL_LEDGER_NAMESPACE,
    OutputRow,
    PendingCleanup,
    SourceRow,
    SyncLedger,
)

pytestmark = pytest.mark.unit


def test_portal_namespace_shares_references_without_merging_source_rows(tmp_path):
    path = tmp_path / "local_sync.db"
    with (
        closing(SyncLedger(path)) as cli,
        closing(SyncLedger(path, namespace=PORTAL_LEDGER_NAMESPACE)) as portal,
    ):
        cli.put_source(
            SourceRow(
                "codex-1", "root", "fact|1", "default", "digest-cli",
                op_id="cli-op", grant_id="shared-grant", state="ok",
            )
        )
        portal.put_source(
            SourceRow(
                "codex-1", "root", "fact|1", "default", "digest-portal",
                op_id="portal-op", grant_id="shared-grant", state="ok",
            )
        )
        cli.put_output(OutputRow("unit-1", "default", "sync", "cli-op", "digest"))
        cli.add_refs("cli-key", ["unit-1"])
        portal.add_refs("portal-key", ["unit-1"])

        cli_rows = cli.sources_for_space("default")
        portal_rows = portal.sources_for_space("default")
        assert [(row.install_id, row.digest) for row in cli_rows] == [
            ("codex-1", "digest-cli")
        ]
        assert [(row.install_id, row.digest) for row in portal_rows] == [
            ("codex-1", "digest-portal")
        ]
        assert [row.digest for row in cli.sources_for_grant("shared-grant")] == [
            "digest-cli"
        ]
        assert [row.digest for row in portal.sources_for_grant("shared-grant")] == [
            "digest-portal"
        ]
        assert cli.get_output("unit-1").refcount == 2
        cli.release_refs("cli-key", ["unit-1"])
        assert cli.get_output("unit-1").refcount == 1

        portal.put_source(
            SourceRow(
                "codex-1", "root", "fact|1", "default", "digest-portal",
                op_id="portal-pending", grant_id="shared-grant", state="writing",
            )
        )
        assert portal.unconfirmed_ops("default") == ["portal-pending"]
        assert portal.sources_by_op("cli-op") == []


def test_namespace_scopes_recovery_but_preserves_shared_cleanup_safety(tmp_path):
    path = tmp_path / "local_sync.db"
    with (
        closing(SyncLedger(path)) as cli,
        closing(SyncLedger(path, namespace=PORTAL_LEDGER_NAMESPACE)) as portal,
    ):
        cli.put_source(SourceRow(
            "cli-source", "root", "fact|1", "default", "cli-digest",
            op_id="cli-op", state="writing",
        ))
        portal.put_source(SourceRow(
            "portal-source", "root", "fact|1", "default", "portal-digest",
            op_id="portal-op", state="writing",
        ))
        cli.put_pending(PendingCleanup("cli-unit", "default", "cli-key", "cleanup"))
        portal.put_pending(
            PendingCleanup("portal-unit", "default", "portal-key", "cleanup")
        )

        assert cli.unconfirmed_ops("default") == ["cli-op"]
        assert portal.unconfirmed_ops("default") == ["portal-op"]
        assert cli.has_unconfirmed_ops("default")
        assert portal.has_unconfirmed_ops("default")
        assert [row.unit_id for row in cli.pending_for_space("default")] == ["cli-unit"]
        assert [row.unit_id for row in portal.pending_for_space("default")] == [
            "portal-unit"
        ]

        cli.put_source(SourceRow(
            "cli-source", "root", "fact|2", "default", "cli-digest",
            op_id="shared-op", state="ok",
        ))
        portal.put_source(SourceRow(
            "portal-source", "root", "fact|2", "default", "portal-digest",
            op_id="shared-op", state="ok",
        ))
        cli.put_output(OutputRow("cli-output", "default", "sync", "shared-op", "digest"))
        portal.put_output(
            OutputRow("portal-output", "default", "sync", "shared-op", "digest")
        )
        assert [row.unit_id for row in cli.outputs_by_op("shared-op")] == ["cli-output"]
        assert [row.unit_id for row in portal.outputs_by_op("shared-op")] == [
            "portal-output"
        ]


def _seed_legacy_pending(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE sync_pending ("
            "unit_id TEXT NOT NULL, target_space TEXT NOT NULL, source_key TEXT NOT NULL, "
            "reason TEXT NOT NULL, blocked_by_op TEXT NOT NULL DEFAULT '', "
            "created_at REAL NOT NULL, PRIMARY KEY (unit_id, target_space, source_key))"
        )
        db.execute(
            "INSERT INTO sync_pending VALUES ('legacy-unit', 'default', 'legacy-key', "
            "'cleanup', '', 1.0)"
        )


def test_legacy_pending_rows_are_owned_by_the_default_namespace(tmp_path):
    path = tmp_path / "local_sync.db"
    _seed_legacy_pending(path)
    with closing(SyncLedger(path)) as cli:
        assert [row.unit_id for row in cli.pending_for_space("default")] == ["legacy-unit"]
    with closing(SyncLedger(path, namespace=PORTAL_LEDGER_NAMESPACE)) as portal:
        assert portal.pending_for_space("default") == []


@pytest.mark.parametrize("statement", [
    "CREATE TABLE IF NOT EXISTS sync_pending",
    "INSERT INTO sync_pending",
    "DROP TABLE sync_pending_legacy",
])
def test_failed_pending_migration_rolls_back_before_reopen(tmp_path, monkeypatch, statement):
    path = tmp_path / "local_sync.db"
    _seed_legacy_pending(path)
    connect = sqlite3.connect

    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if sql.lstrip().startswith(statement):
                raise sqlite3.OperationalError("injected migration failure")
            return super().execute(sql, parameters)

    with monkeypatch.context() as patches:
        patches.setattr(sqlite3, "connect", lambda *args, **kwargs: connect(
            *args, **kwargs, factory=FailingConnection,
        ))
        with pytest.raises(sqlite3.OperationalError, match="injected migration failure"):
            SyncLedger(path)

    with closing(connect(path)) as db:
        assert [row[1] for row in db.execute("PRAGMA table_info(sync_pending)")] == [
            "unit_id", "target_space", "source_key", "reason", "blocked_by_op", "created_at",
        ]
        assert db.execute("SELECT unit_id FROM sync_pending").fetchall() == [("legacy-unit",)]
        assert not db.execute("PRAGMA table_info(sync_pending_legacy)").fetchall()

    with closing(SyncLedger(path)) as cli:
        assert cli.pending_for_space("default") == [
            PendingCleanup("legacy-unit", "default", "legacy-key", "cleanup", "", 1.0),
        ]


def test_concurrent_ledger_open_migrates_pending_rows_once(tmp_path):
    path = tmp_path / "local_sync.db"
    _seed_legacy_pending(path)
    start = Barrier(2, timeout=5)
    portal_pending = PendingCleanup("legacy-unit", "default", "legacy-key", "portal")

    def open_ledger(namespace):
        start.wait()
        with closing(SyncLedger(path, namespace=namespace)) as ledger:
            if namespace:
                ledger.put_pending(portal_pending)
            return [row.reason for row in ledger.pending_for_space("default")]

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(open_ledger, ("", PORTAL_LEDGER_NAMESPACE))) == [
            ["cleanup"], ["portal"],
        ]
    with closing(SyncLedger(path)) as cli:
        assert [row.reason for row in cli.pending_for_space("default")] == ["cleanup"]
    with closing(SyncLedger(path, namespace=PORTAL_LEDGER_NAMESPACE)) as portal:
        assert portal.pending_for_space("default") == [portal_pending]


def test_unpublished_partial_pending_migration_fails_without_touching_records(tmp_path):
    path = tmp_path / "local_sync.db"
    _seed_legacy_pending(path)
    with closing(sqlite3.connect(path)) as db:
        db.execute("ALTER TABLE sync_pending RENAME TO sync_pending_legacy")

    with pytest.raises(sqlite3.DatabaseError, match="incomplete sync_pending migration"):
        SyncLedger(path)

    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT unit_id FROM sync_pending_legacy").fetchall() == [
            ("legacy-unit",)
        ]
        assert not db.execute("PRAGMA table_info(sync_pending)").fetchall()
