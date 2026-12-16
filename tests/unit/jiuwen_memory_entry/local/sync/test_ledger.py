"""Shared ledger reference isolation between CLI and Portal imports."""

from __future__ import annotations

from contextlib import closing

import pytest

from jiuwen_memory_entry.local.sync.ledger import (
    PORTAL_LEDGER_NAMESPACE,
    OutputRow,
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
