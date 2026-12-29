"""Space locks, source recovery, and manual resolution."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import ConflictError, Scope
from jiuwen_memory.common.security import internal_context
from jiuwen_memory_entry.local.sync.engine import SyncEngine
from jiuwen_memory_entry.local.sync.grant import change_grant, new_grant, revoke
from jiuwen_memory_entry.local.sync.ledger import OutputRow, PendingCleanup, SourceRow, SyncLedger
from jiuwen_memory_entry.local.sync.model import (
    ImportItem,
    ItemId,
    RangeKey,
    ScanResult,
)
from jiuwen_memory_entry.local.sync.space import space_lock
from tests.support.scoped_authenticator import ScopedAuthenticator

pytestmark = pytest.mark.unit


class API:
    def __init__(self) -> None:
        self.units: dict[str, object] = {}
        self.deleted: list[str] = []

    def add(self, text, scope, **kwargs):
        unit = SimpleNamespace(
            id=f"u{len(self.units) + 1}",
            text=text,
            content=text,
            system_metadata={"sync_created_by": kwargs["operation_id"]},
        )
        self.units[unit.id] = unit
        return [unit]

    def get(self, unit_id, scope, **kwargs):
        return self.units.get(unit_id)

    @staticmethod
    def supports_conditional_delete():
        return True

    def delete(self, selector, *, security):
        self.deleted.extend(selector.unit_ids)
        return list(selector.unit_ids)

    @staticmethod
    def supports_operation_receipt():
        return True

    @staticmethod
    def operation_receipt(*args, **kwargs):
        return None

    @staticmethod
    def receipt_evicted(*args, **kwargs):
        return False


def _security():
    return internal_context(ScopedAuthenticator(Scope(org="acme", user="owner")))


class Reader:
    def __init__(self, item: ImportItem, root: str) -> None:
        self._item = item
        self._root = root

    def scan(self, access, *, types, since, limit):
        return ScanResult(
            items=[self._item],
            complete={RangeKey(self._root, "fact"): True},
        )


class Access:
    truncated = ()
    skipped = ()


def _install():
    return SimpleNamespace(
        install_id="install",
        host="hermes",
        actor=Scope(org="acme", user="owner"),
    )


def _sync_item(tmp_path, api):
    ledger = SyncLedger(tmp_path / "l.db")
    engine = SyncEngine(api, ledger)
    security = _security()
    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="space")
    item = ImportItem(item_id=ItemId("fact", "c", "x"), text="hello", root=str(tmp_path))
    engine.run_scan(security, _install(), Reader(item, str(tmp_path)), Access(), grant)
    source = ledger.get_source("install", str(tmp_path), "fact|c|x", "space")
    assert source is not None
    key = f"{grant.grant_id}|space|{tmp_path}|fact|c|x"
    return ledger, engine, security, source, key


def test_space_lock_hashes_space_name(tmp_path):
    with space_lock("space-a", tmp_path):
        locks = list((tmp_path / "locks").glob("space-*.lock"))
        assert len(locks) == 1


def test_run_scan_records_output_and_resolve_abandons(tmp_path):
    ledger, engine, security, source, _key = _sync_item(tmp_path, API())
    output = ledger.get_output("u1")
    assert output is not None and output.origin == "sync"
    assert source.state == "ok"
    with pytest.raises(ConflictError):
        engine.resolve(security, source.op_id, "abandon")
    ledger.update_source_state(source, "unconfirmed")
    engine.resolve(security, source.op_id, "abandon")
    assert ledger.sources_by_op(source.op_id)[0].state == "abandoned"
    assert ledger.get_output("u1").protected is True
    ledger.close()


def test_recover_space_deletes_pending_after_no_unconfirmed(tmp_path):
    api = API()
    ledger, engine, security, source, key = _sync_item(tmp_path, api)
    ledger.release_refs(key, ["u1"])
    ledger.put_pending(PendingCleanup("u1", "space", key, "discard"))
    report = engine.recover_space(security, "space", data_dir=tmp_path)
    assert "u1" in report.deleted
    assert api.deleted == ["u1"]
    ledger.close()


class NoGetAPI(API):
    def get(self, unit_id, scope, **kwargs):
        return None


class FailingDeleteAPI(API):
    def delete(self, selector, *, security):
        raise RuntimeError("delete rejected")


def _written_source(tmp_path, api):
    ledger, engine, security, source, key = _sync_item(tmp_path, api)
    ledger.release_refs(key, list(source.refs))
    return ledger, engine, security


def test_delete_outputs_completes_when_unit_is_already_gone(tmp_path):
    api = NoGetAPI()
    ledger, engine, security = _written_source(tmp_path, api)
    source = ledger.sources_for_install("install")[0]
    key = f"{source.grant_id}|{source.target_space}|{source.root}|{source.item_id}"
    ledger.put_pending(PendingCleanup("u1", "space", key, "discard"))
    # An unreadable unit is already absent: cleanup is complete, so no ordinary
    # delete is issued and the pending row is cleared instead of protected.
    deleted, retained = engine.delete_outputs(security, ["u1"], space="space")
    assert deleted == ["u1"]
    assert retained == []
    assert api.deleted == []
    assert ledger.pending_for_space("space") == []
    ledger.close()


def test_delete_outputs_retains_when_conditional_delete_fails(tmp_path):
    api = FailingDeleteAPI()
    ledger, engine, security = _written_source(tmp_path, api)
    api.units["u1"] = SimpleNamespace(
        content="hello",
        system_metadata={"sync_created_by": ledger.get_output("u1").created_by_op},
    )
    deleted, retained = engine.delete_outputs(security, ["u1"], space="space")
    assert deleted == []
    assert retained == ["u1"]
    # A delete failure is not proof that the unit is unsafe to remove later;
    # keep it pending rather than permanently protecting it.
    assert ledger.get_output("u1").protected is False
    assert ledger.get_output("u1").retained_reason == ""
    ledger.close()


def test_pending_cleanup_survives_reopen_and_is_recovered(tmp_path):
    api = API()
    ledger, engine, security = _written_source(tmp_path, api)
    source = ledger.sources_for_install("install")[0]
    key = f"{source.grant_id}|{source.target_space}|{source.root}|{source.item_id}"
    ledger.put_pending(PendingCleanup("u1", "space", key, "discard"))
    ledger.close()

    reopened = SyncLedger(tmp_path / "l.db")
    engine = SyncEngine(api, reopened)
    report = engine.recover_space(security, "space", data_dir=tmp_path)
    assert "u1" in report.deleted
    assert api.deleted == ["u1"]
    reopened.close()


class ReceiptAfterFailureAPI(API):
    def __init__(self) -> None:
        super().__init__()
        self.receipt = None

    def add(self, text, scope, **kwargs):
        unit = SimpleNamespace(
            id="u1", text=text,
            system_metadata={"sync_created_by": kwargs["operation_id"]},
        )
        self.units["u1"] = unit
        self.receipt = SimpleNamespace(outputs=[{"unit_id": "u1"}])
        raise RuntimeError("commit acknowledgement lost")

    def operation_receipt(self, *args, **kwargs):
        return self.receipt


def test_scan_uses_receipt_after_lost_acknowledgement(tmp_path):
    ledger, _engine, _security_ctx, source, _key = _sync_item(
        tmp_path, ReceiptAfterFailureAPI()
    )
    assert source.state == "ok"
    assert source.refs == ["u1"]
    assert ledger.get_output("u1") is not None
    ledger.close()


class FailingAddAPI(API):
    def add(self, text, scope, **kwargs):
        raise RuntimeError("write failed before commit")


def test_scan_marks_unconfirmed_without_receipt(tmp_path):
    ledger = SyncLedger(tmp_path / "l.db")
    engine = SyncEngine(FailingAddAPI(), ledger)
    security = _security()
    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="space")
    item = ImportItem(item_id=ItemId("fact", "c", "x"), text="hello", root=str(tmp_path))
    report = engine.run_scan(
        security, _install(), Reader(item, str(tmp_path)), Access(), grant
    )
    assert not report.failed and report.unconfirmed == 1
    assert report.as_dict()["failed"] == [
        [f"{grant.grant_id}|space|{tmp_path}|fact|c|x", "RuntimeError"],
    ]
    stored = ledger.get_source("install", str(tmp_path), "fact|c|x", "space")
    assert stored is not None and stored.state == "unconfirmed"
    assert stored.refs == []
    assert ledger.outputs_by_op(stored.op_id) == []
    ledger.close()


def test_partial_output_registration_cannot_confirm_a_write_without_a_receipt(tmp_path):
    key = "g|space|root|session_turn|s|1"
    source = SourceRow(
        "install", "root", "session_turn|s|1", "space", "digest", op_id="op",
        grant_id="g", state="writing",
    )
    with closing(SyncLedger(tmp_path / "l.db")) as ledger:
        ledger.put_source(source)
        # The old write path committed the output list before each individual reference.
        ledger.upsert("install", key, ["first", "second"], "digest", 1.0)
        ledger.put_output(OutputRow("first", "space", "sync", "op", "d1"))
        ledger.add_refs(key, ["first"])
        ledger.put_output(OutputRow("other", "space", "sync", "other-op", "d2"))
        ledger.put_pending(PendingCleanup("other", "space", "other-source", "discard"))
        engine = SyncEngine(API(), ledger)
        security = _security()
        verdict = engine.recover_source(source, security)
        report = engine.recover_space(security, "space")
        assert verdict.kind == "unconfirmed"
        assert report.unconfirmed == ["op"] and not report.recovered
        assert ledger.get_source(*source.key).needs_confirmation
        assert ledger.get("install", key).unit_ids == ["first", "second"]
        assert report.pending_cleanups == 1 and report.deleted == []


@pytest.mark.parametrize("action", ["abandon", "discard"])
def test_resolve_interrupted_replace_restores_old_and_releases_partial_refs(tmp_path, action):
    ledger, engine, security, source, key = _sync_item(tmp_path, API())
    with closing(ledger):
        source.intent, source.state, source.op_id = "replace", "writing", "replace-op"
        source.old_refs, source.refs, source.digest = source.refs, [], "changed"
        ledger.put_source(source)
        ledger.release_refs(key, source.old_refs)
        ledger.put_pending(PendingCleanup("u1", "space", key, "replaced old output", source.op_id))
        ledger.upsert("install", key, ["created", "reused"], source.digest, 2.0)
        ledger.put_output(OutputRow("created", "space", "sync", source.op_id, "d2"))
        ledger.put_output(OutputRow("reused", "space", "sync", "other-op", "d3"))
        ledger.add_refs("another-source", ["reused"])
        ledger.add_refs(key, ["created", "reused"])

        engine.resolve(security, source.op_id, action, space="space")
        assert ledger.get_source(*source.key).state == "abandoned"
        assert ledger.get_output("u1").refcount == 1
        assert ledger.get("install", key).unit_ids == ["u1"]
        created, reused = ledger.get_output("created"), ledger.get_output("reused")
        assert (created.refcount, reused.refcount) == (0, 1)
        assert reused.created_by_op == "other-op" and not reused.protected
        ledger.release_refs("another-source", ["reused"])
        assert ledger.get_output("reused").refcount == 0
        assert created.protected is (action == "abandon")
        pending = {row.unit_id for row in ledger.pending_for_space("space")}
        assert pending == ({"created", "reused"} if action == "discard" else set())


def test_adopt_without_receipt_keeps_known_pending_output_ownership(tmp_path):
    with closing(SyncLedger(tmp_path / "l.db")) as ledger:
        ledger.put_output(OutputRow("shared", "space", "sync", "other-op", "d"))
        ledger.put_source(SourceRow(
            "install", "root", "fact|c|x", "space", "digest", op_id="op",
            grant_id="g", state="unconfirmed", pending_refs=["shared"],
        ))
        SyncEngine(API(), ledger).resolve(_security(), "op", "adopt", space="space")
        assert ledger.sources_by_op("op")[0].refs == ["shared"]
        output = ledger.get_output("shared")
        assert (output.created_by_op, output.refcount) == ("other-op", 1)


def test_replace_adopt_cleanup_old_queues_old_output(tmp_path):
    ledger = SyncLedger(tmp_path / "l.db")
    ledger.put_output(OutputRow(
        "old", "space", "sync", "old-op", "old-digest", refcount=1
    ))
    api = ReceiptAfterFailureAPI()
    engine = SyncEngine(api, ledger)
    source = SourceRow(
        "install", str(tmp_path), "fact|c|x", "space", "digest",
        op_id="replace-op", intent="replace", old_refs=["old"], state="writing",
    )
    ledger.put_source(source)
    changed = engine.resolve(
        _security(), "replace-op", "adopt", replace_choice="cleanup_old"
    )
    assert changed == ["fact|c|x"]
    assert ledger.sources_by_op("replace-op")[0].state == "cleanup_pending"
    pending = ledger.pending_for_space("space")
    assert [row.unit_id for row in pending] == ["old"]
    ledger.close()


class ConditionalDeleteReceiptAPI(ReceiptAfterFailureAPI):
    def __init__(self, *, include_units: bool = True) -> None:
        super().__init__()
        self.include_units = include_units

    def add(self, text, scope, **kwargs):
        op_id = kwargs["operation_id"]
        first = SimpleNamespace(
            id="u1", content="alpha", system_metadata={"sync_created_by": op_id},
        )
        second = SimpleNamespace(
            id="u2", content="beta", system_metadata={"sync_created_by": op_id},
        )
        self.units["u1"] = SimpleNamespace(
            id="u1", content="alpha", system_metadata={"sync_created_by": op_id},
        )
        self.units["u2"] = SimpleNamespace(
            id="u2", content="beta", system_metadata={"sync_created_by": op_id},
        )
        receipt_units = (first, second) if self.include_units else ()
        self.receipt = SimpleNamespace(
            outputs=[
                {"unit_id": "u1", "created": True},
                {"unit_id": "u2", "created": True},
            ],
            units=receipt_units,
        )
        raise RuntimeError("ledger commit lost after kernel write")

    def delete(self, selector, *, security):
        removed = []
        for unit_id in selector.unit_ids:
            unit = self.units.get(unit_id)
            if unit is None:
                continue
            current = hashlib.sha256(unit.content.strip().encode("utf-8")).hexdigest()
            expected = selector.expected_digests.get(unit_id)
            if expected and current == expected:
                self.units.pop(unit_id)
                self.deleted.append(unit_id)
                removed.append(unit_id)
        return removed


def _ledger_tables_snapshot(db_path):
    tables = ("sync_source", "sync_ref", "sync_output", "sync_pending", "sync_ledger")
    with closing(sqlite3.connect(db_path)) as db:
        return {table: db.execute(f"SELECT * FROM {table}").fetchall() for table in tables}


def test_receipt_recovery_uses_commit_snapshot_and_protects_edited_unit(tmp_path):
    api = ConditionalDeleteReceiptAPI(include_units=True)
    with closing(SyncLedger(tmp_path / "l.db")) as ledger:
        engine = SyncEngine(api, ledger)
        security = _security()
        grant = new_grant([str(tmp_path)], types={"fact"}, target_space="space")
        source = SourceRow(
            "install", str(tmp_path), "fact|c|x", "space", "d1",
            op_id="op-multi", grant_id=grant.grant_id, state="writing",
        )
        ledger.put_source(source)
        with pytest.raises(RuntimeError):
            api.add("alpha beta", Scope(org="acme", space="space"), operation_id="op-multi")
        # User edits u1 after kernel commit but before receipt recovery.
        api.units["u1"].content = "alpha edited by user"
        report = engine.recover_space(security, "space", data_dir=tmp_path)
        assert report.recovered == ["op-multi"]
        u1 = ledger.get_output("u1")
        u2 = ledger.get_output("u2")
        assert u1.initial_digest == hashlib.sha256(b"alpha").hexdigest()
        assert u2.initial_digest == hashlib.sha256(b"beta").hexdigest()

        # Re-running recovery keeps existing initial_digest intact.
        ledger.update_source_state(ledger.get_source(*source.key), "unconfirmed")
        api.units["u2"].content = "mutated later"
        assert engine.recover_space(security, "space", data_dir=tmp_path).recovered == ["op-multi"]
        assert ledger.get_output("u2").initial_digest == hashlib.sha256(b"beta").hexdigest()
        api.units["u2"].content = "beta"

        # Queue cleanup: edited u1 must be protected & kept, untouched u2 deleted.
        key = source.source_key
        ledger.release_refs(key, ["u1", "u2"])
        ledger.put_pending(PendingCleanup("u1", "space", key, "replaced old output"))
        ledger.put_pending(PendingCleanup("u2", "space", key, "replaced old output"))
        cleanup = engine.recover_space(security, "space", data_dir=tmp_path)
        assert cleanup.deleted == ["u2"]
        assert "u1" in api.units and "u2" not in api.units
        assert ledger.get_output("u1").protected is True


def test_receipt_recovery_without_units_snapshot_forbids_auto_delete(tmp_path):
    api = ConditionalDeleteReceiptAPI(include_units=False)
    with closing(SyncLedger(tmp_path / "l.db")) as ledger:
        engine = SyncEngine(api, ledger)
        security = _security()
        source = SourceRow(
            "install", str(tmp_path), "fact|c|x", "space", "d1",
            op_id="op-legacy", grant_id="g", state="writing",
        )
        ledger.put_source(source)
        with pytest.raises(RuntimeError):
            api.add("alpha beta", Scope(org="acme", space="space"), operation_id="op-legacy")
        assert engine.recover_space(security, "space", data_dir=tmp_path).recovered == ["op-legacy"]
        assert ledger.get_output("u1").initial_digest == ""
        key = source.source_key
        ledger.release_refs(key, ["u1"])
        ledger.put_pending(PendingCleanup("u1", "space", key, "replaced old output"))
        cleanup = engine.recover_space(security, "space", data_dir=tmp_path)
        assert cleanup.deleted == []
        assert "u1" in api.units
        assert ledger.get_output("u1").protected is True
        assert ledger.get_output("u1").retained_reason == "missing initial digest"


def test_resolve_state_machine_is_idempotent_and_rejects_conflicting_transitions(tmp_path):
    db_path = tmp_path / "l.db"
    security = _security()

    def setup_replace(op_id: str, item: str) -> tuple[SyncLedger, SyncEngine, SourceRow]:
        ledger = SyncLedger(db_path)
        old_id = f"old-{item}"
        new_id = f"new-{item}"
        source = SourceRow(
            "install", str(tmp_path), f"fact|c|{item}", "space", "d2",
            op_id=op_id, intent="replace", old_refs=[old_id], grant_id="g", state="unconfirmed",
        )
        key = source.source_key
        ledger.put_output(OutputRow(old_id, "space", "sync", f"prev-{item}", "d-old"))
        ledger.add_refs(key, [old_id])
        ledger.put_output(OutputRow(new_id, "space", "sync", op_id, "d-new"))
        ledger.put_source(source)
        return ledger, SyncEngine(API(), ledger), source

    # 1. adopt + cleanup_old repeated twice; conflicting choices rejected.
    ledger, engine, source = setup_replace("op-clean", "1")
    with closing(ledger):
        assert engine.resolve(
            security, "op-clean", "adopt", replace_choice="cleanup_old", space="space",
        ) == ["fact|c|1"]
        snap = _ledger_tables_snapshot(db_path)
        assert engine.resolve(
            security, "op-clean", "adopt", replace_choice="cleanup_old", space="space",
        ) == []
        assert _ledger_tables_snapshot(db_path) == snap
        assert ledger.sources_by_op("op-clean")[0].refs == ["new-1"]
        assert ledger.get_output("old-1").refcount == 0
        for action, choice in (("adopt", "keep_old"), ("abandon", None), ("discard", None)):
            with pytest.raises(ConflictError):
                engine.resolve(
                    security, "op-clean", action, replace_choice=choice, space="space",
                )
        assert _ledger_tables_snapshot(db_path) == snap

    # 2. adopt + keep_old repeated twice; conflicting choices rejected.
    ledger, engine, _source = setup_replace("op-keep", "2")
    with closing(ledger):
        assert engine.resolve(
            security, "op-keep", "adopt", replace_choice="keep_old", space="space",
        ) == ["fact|c|2"]
        snap = _ledger_tables_snapshot(db_path)
        assert engine.resolve(
            security, "op-keep", "adopt", replace_choice="keep_old", space="space",
        ) == []
        assert _ledger_tables_snapshot(db_path) == snap
        assert ledger.get_output("old-2").protected is True
        for action, choice in (("adopt", "cleanup_old"), ("abandon", None), ("discard", None)):
            with pytest.raises(ConflictError):
                engine.resolve(
                    security, "op-keep", action, replace_choice=choice, space="space",
                )
        assert _ledger_tables_snapshot(db_path) == snap

    # 3. abandon & discard repeated twice; cross actions rejected.
    for first_action, opposite in (("abandon", "discard"), ("discard", "abandon")):
        op_id = f"op-{first_action}"
        ledger, engine, _source = setup_replace(op_id, first_action)
        with closing(ledger):
            assert engine.resolve(security, op_id, first_action, space="space") == [
                f"fact|c|{first_action}",
            ]
            snap = _ledger_tables_snapshot(db_path)
            assert engine.resolve(security, op_id, first_action, space="space") == []
            assert _ledger_tables_snapshot(db_path) == snap
            for cross in (opposite, "adopt"):
                with pytest.raises(ConflictError):
                    engine.resolve(
                        security, op_id, cross,
                        replace_choice="keep_old" if cross == "adopt" else None,
                        space="space",
                    )
            assert _ledger_tables_snapshot(db_path) == snap


def test_resolve_enforces_install_ownership_and_grant_scope(tmp_path):
    db_path = tmp_path / "l.db"
    security = _security()
    root_a = str((tmp_path / "a").resolve())
    root_b = str((tmp_path / "b").resolve())
    grant_a = new_grant([root_a], types={"fact"}, target_space="shared")
    grant_b = new_grant([root_b], types={"fact"}, target_space="shared")
    with closing(SyncLedger(db_path)) as ledger:
        engine = SyncEngine(API(), ledger)
        src_b = SourceRow(
            "install-b", root_b, "fact|c|b", "shared", "d-b",
            op_id="op-b", grant_id=grant_b.grant_id, state="unconfirmed",
        )
        ledger.put_output(OutputRow("ub", "shared", "sync", "op-b", "d-b"))
        ledger.put_source(src_b)
        snap = _ledger_tables_snapshot(db_path)

        # Install A cannot resolve Install B's op in the same space; uniform error.
        with pytest.raises(ValueError, match="unknown sync operation: op-b"):
            engine.resolve(
                security, "op-b", "abandon",
                space="shared", install_id="install-a", grant=grant_a,
            )
        with pytest.raises(ValueError, match="unknown sync operation: missing-op"):
            engine.resolve(
                security, "missing-op", "abandon",
                space="shared", install_id="install-a", grant=grant_a,
            )
        assert _ledger_tables_snapshot(db_path) == snap

        # Shrunk grant scope cannot resolve out-of-scope source.
        shrunk = change_grant(grant_b, types={"profile"})
        with pytest.raises(ValueError, match="unknown sync operation: op-b"):
            engine.resolve(
                security, "op-b", "abandon",
                space="shared", install_id="install-b", grant=shrunk,
            )
        assert _ledger_tables_snapshot(db_path) == snap

        # Re-granting via new_grant() rotates grant_id; old ops in scope stay resolvable.
        regranted = new_grant([root_b], types={"fact", "session_turn"}, target_space="shared")
        assert regranted.grant_id != grant_b.grant_id
        src_regrant = SourceRow(
            "install-b", root_b, "fact|c|regrant", "shared", "d-r",
            op_id="op-regrant", grant_id=grant_b.grant_id, state="unconfirmed",
        )
        ledger.put_output(OutputRow("ur", "shared", "sync", "op-regrant", "d-r"))
        ledger.put_source(src_regrant)
        assert engine.resolve(
            security, "op-regrant", "discard",
            space="shared", install_id="install-b", grant=regranted,
        ) == ["fact|c|regrant"]
        assert ledger.get_source(*src_regrant.key).state == "abandoned"

        # Revoked grant forbids adopt, allows abandon/discard for manual cleanup.
        revoked = revoke(grant_b)
        snap = _ledger_tables_snapshot(db_path)
        with pytest.raises(ConflictError):
            engine.resolve(
                security, "op-b", "adopt",
                space="shared", install_id="install-b", grant=revoked,
            )
        assert _ledger_tables_snapshot(db_path) == snap
        assert engine.resolve(
            security, "op-b", "abandon",
            space="shared", install_id="install-b", grant=revoked,
        ) == ["fact|c|b"]
        assert ledger.get_source(*src_b.key).state == "abandoned"


def test_ledger_unconfirmed_sources_is_strictly_read_only_and_scoped(tmp_path):
    empty_db = tmp_path / "empty.db"
    with closing(sqlite3.connect(empty_db)) as db, db:
        db.execute("CREATE TABLE unrelated (id TEXT)")
    before_bytes = empty_db.read_bytes()
    with closing(SyncLedger(empty_db, read_only=True, namespace="portal")) as ledger:
        assert ledger.unconfirmed_sources("inst", "default", "g1") == []
    assert empty_db.read_bytes() == before_bytes

    ledger_db = tmp_path / "sync.db"
    with closing(SyncLedger(ledger_db, namespace="portal")) as writer:
        writer.put_source(SourceRow(
            "inst", "/r", "fact|c|1", "default", "d1", op_id="op1", grant_id="g1", state="writing",
        ))
        writer.put_source(SourceRow(
            "inst", "/r", "fact|c|2", "default", "d2", op_id="op2", grant_id="g1",
            state="unconfirmed",
        ))
        writer.put_source(SourceRow(
            "inst", "/r", "fact|c|3", "default", "d3", op_id="op3", grant_id="g1", state="ok",
        ))
        writer.put_source(SourceRow(
            "inst", "/r", "fact|c|4", "default", "d4", op_id="op4", grant_id="other",
            state="unconfirmed",
        ))
    with closing(SyncLedger(ledger_db, read_only=True, namespace="portal")) as reader:
        found = reader.unconfirmed_sources("inst", "default", "g1")
        assert {row.op_id for row in found} == {"op1", "op2"}
        assert all(row.install_id == "inst" for row in found)
    with closing(SyncLedger(ledger_db, read_only=True, namespace="")) as other_ns:
        assert other_ns.unconfirmed_sources("inst", "default", "g1") == []
