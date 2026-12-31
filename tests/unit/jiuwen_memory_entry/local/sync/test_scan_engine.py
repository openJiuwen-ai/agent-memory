"""The scan path writes through the API and only deletes complete ranges."""

from __future__ import annotations

import hashlib
import json
from contextlib import closing, contextmanager
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from jiuwen_memory.api import (
    ConflictError,
    LLMServiceError,
    LLMTimeoutError,
    NotFoundError,
    PermissionDeniedError,
    Scope,
)
from jiuwen_memory_entry.local.capture_filter import CONTEXT_CLOSE, CONTEXT_OPEN
from jiuwen_memory_entry.local.locks import file_lock
from jiuwen_memory_entry.local.sync.access import SourceAccess
from jiuwen_memory_entry.local.sync.engine import SyncEngine
from jiuwen_memory_entry.local.sync.grant import change_grant, new_grant
from jiuwen_memory_entry.local.sync.ledger import PendingCleanup, SourceRow, SyncLedger
from jiuwen_memory_entry.local.sync.model import ImportItem, ItemId, RangeKey, ScanResult
from jiuwen_memory_entry.local.sync.plan import PlanChanged, SyncPlan
from jiuwen_memory_entry.local.sync.readers import split_markdown
from jiuwen_memory_entry.local.sync.readers.codex import CodexReader
from jiuwen_memory_entry.local.sync.readers.hermes import HermesReader
from jiuwen_memory_entry.local.sync.readers.workbuddy import WorkBuddyReader

pytestmark = pytest.mark.unit


class API:
    def __init__(self):
        self.added = []
        self.deleted = []

    def add(self, text, scope, **kwargs):
        self.added.append(text)
        return [SimpleNamespace(id=f"u{len(self.added)}")]

    @staticmethod
    def supports_operation_receipt():
        return False

    @staticmethod
    def batch_update(*args, **kwargs):
        raise AssertionError("unexpected update")

    def delete(self, selector, *, security):
        self.deleted.extend(selector.unit_ids)
        return list(selector.unit_ids)


class Reader:
    def __init__(self, result):
        self.result = result

    def scan(self, access, *, types, since, limit):
        return self.result


class Access:
    opened = []
    skipped = []
    truncated = []


def _install():
    return SimpleNamespace(
        install_id="i", host="hermes", actor=Scope(org="o", user="u")
    )


def test_scan_writes_and_skips_repeat(tmp_path):
    ledger = SyncLedger(tmp_path / "l.db")
    api = API()
    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="init")
    item = ImportItem(item_id=ItemId("fact", "MEMORY", "a"), text="hello")
    result = ScanResult(
        items=[item], complete={RangeKey(str(tmp_path), "fact"): True}
    )
    engine = SyncEngine(api, ledger)
    first = engine.run_scan(None, _install(), Reader(result), Access(), grant)
    second = engine.run_scan(None, _install(), Reader(result), Access(), grant)
    assert first.added == 1
    assert second.skipped == 1
    assert api.added == ["hello"]
    conn = getattr(ledger, "_conn")
    state = conn.execute("SELECT state, refs FROM sync_source").fetchone()
    assert state[0] == "ok"
    assert state[1] == '["u1"]'
    assert conn.execute("SELECT COUNT(*) FROM sync_output").fetchone()[0] == 1
    ledger.close()


def test_preview_records_frozen_pending_kinds_without_changing_wire_result(tmp_path):
    ledger = SyncLedger(tmp_path / "l.db")
    api = API()
    grant = new_grant(
        [str(tmp_path)], types={"profile", "fact"}, target_space="init",
    )
    result = ScanResult(
        items=[
            ImportItem(item_id=ItemId("profile", "USER", "profile-one"), text="profile"),
            ImportItem(item_id=ItemId("fact", "MEMORY", "fact-one"), text="fact"),
        ],
        complete={
            RangeKey(str(tmp_path), "profile"): True,
            RangeKey(str(tmp_path), "fact"): True,
        },
    )
    try:
        report = SyncEngine(api, ledger).run_scan(
            None, _install(), Reader(result), Access(), grant, dry_run=True,
        )
    finally:
        ledger.close()
    assert report.pending_kinds == frozenset({"profile", "fact"})
    assert "pending_kinds" not in report.as_dict()


def test_codex_oversized_event_cannot_shift_existing_ledger_ids(tmp_path):
    root = tmp_path / "codex"
    session = root / "sessions" / "rollout-test.jsonl"
    session.parent.mkdir(parents=True)

    def event(role, text):
        return {"type": "response_item", "payload": {
            "type": "message", "role": role,
            "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}],
        }}

    def write(first):
        events = [event("user", first), event("assistant", "answer A"),
                  event("user", "question B"), event("assistant", "answer B")]
        session.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")

    grant = new_grant([str(root)], types={"session_turn"}, target_space="init")
    api = API()
    with closing(SyncLedger(tmp_path / "ledger.db")) as ledger:
        engine = SyncEngine(api, ledger)
        write("x" * (16 * 1024 * 1024 + 1))
        limited = engine.run_scan(None, _install(), CodexReader(), SourceAccess(grant), grant)
        assert limited.added == 0 and limited.truncated_sources == {str(session)}
        assert api.added == []
        write("question A")
        restored = engine.run_scan(None, _install(), CodexReader(), SourceAccess(grant), grant)
        assert (restored.added, restored.updated) == (2, 0)
        refs = [
            ledger.get_source(
                "i", str(root), f"session_turn|{session.name}|turn:{index}", "init",
            ).refs
            for index in range(2)
        ]
        write("x" * (16 * 1024 * 1024 + 1))
        limited_again = engine.run_scan(None, _install(), CodexReader(), SourceAccess(grant), grant)
        assert (limited_again.added, limited_again.updated) == (0, 0)
        write("question A")
        final = engine.run_scan(None, _install(), CodexReader(), SourceAccess(grant), grant)
        assert (final.added, final.updated, final.already_imported) == (0, 0, 2)
        assert [
            ledger.get_source(
                "i", str(root), f"session_turn|{session.name}|turn:{index}", "init",
            ).refs
            for index in range(2)
        ] == refs
        assert api.deleted == []


@pytest.mark.parametrize("existing,new", [(9, 1), (5, 0), (0, 0)])
def test_progress_counts_processed_sources_including_unchanged_items(tmp_path, existing, new):
    api = API()
    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="init")
    items = [
        ImportItem(item_id=ItemId("fact", "MEMORY", str(index)), text=f"fact {index}")
        for index in range(existing + new)
    ]
    progress = []
    with closing(SyncLedger(tmp_path / "ledger.db")) as ledger:
        engine = SyncEngine(api, ledger)
        engine.run_scan(
            None, _install(), Reader(ScanResult(items=items[:existing])), Access(), grant,
        )

        def report(done, total):
            progress.append((done, total))
            if done == existing:
                assert len(api.added) == existing, "skipped sources have not written new outputs"

        result = engine.run_scan(
            None, _install(), Reader(ScanResult(items=items)), Access(), grant,
            progress_callback=report,
        )
    assert (result.added, result.skipped) == (new, existing)
    assert progress == [(index, existing + new) for index in range(existing + new + 1)]


def test_source_lock_blocks_another_ledger_from_reading_the_same_history(tmp_path):
    entered, release = Event(), Event()
    reads = []
    completed = []
    errors = []

    class BlockingReader(Reader):
        def scan(self, access, *, types, since, limit):
            reads.append("first")
            entered.set()
            assert release.wait(5)
            return self.result

    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="shared")
    result = ScanResult(
        items=[ImportItem(item_id=ItemId("fact", "MEMORY", "a"), text="hello")],
        complete={RangeKey(str(tmp_path), "fact"): True},
    )
    lock = tmp_path / "source-sync" / "same-source.lock"
    lock.parent.mkdir()

    def sync(ledger_path):
        with closing(SyncLedger(ledger_path)) as ledger:
            try:
                return SyncEngine(API(), ledger).run_scan(
                    None, _install(), BlockingReader(result), Access(), grant,
                    source_lock_path=lock,
                )
            except BaseException as exc:
                errors.append(exc)
                return None

    first = Thread(target=lambda: completed.append(sync(tmp_path / "one.db")))
    first.start()
    try:
        assert entered.wait(5)
        with closing(SyncLedger(tmp_path / "preview.db")) as ledger:
            preview = SyncEngine(API(), ledger).run_scan(
                None, _install(), Reader(result), Access(), grant,
                source_lock_path=lock, dry_run=True,
            )
        assert preview.added == 1
        second = sync(tmp_path / "two.db")
        assert second is None
        assert isinstance(errors.pop(), ConflictError)
        assert reads == ["first"]
    finally:
        release.set()
        first.join(timeout=5)
    assert not first.is_alive() and errors == []
    assert reads == ["first"]
    assert completed[0].added == 1


def test_source_lock_io_error_propagates(tmp_path, monkeypatch):
    def fail_lock(*_args, **_kwargs):
        raise OSError("source lock directory is not writable")

    monkeypatch.setattr("jiuwen_memory_entry.local.sync.engine.file_lock", fail_lock)
    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="shared")
    with closing(SyncLedger(tmp_path / "ledger.db")) as ledger:
        with pytest.raises(OSError, match="not writable"):
            SyncEngine(API(), ledger).run_scan(
                None, _install(), Reader(ScanResult()), Access(), grant,
                source_lock_path=tmp_path / "source.lock",
            )


@pytest.mark.parametrize("outcome", ["complete", "error", "interrupted"])
def test_source_lock_is_released_after_scan(tmp_path, outcome):
    class TestReader(Reader):
        def scan(self, access, *, types, since, limit):
            if outcome == "error":
                raise OSError("unreadable source")
            return self.result

    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="shared")
    lock = tmp_path / "source.lock"
    with closing(SyncLedger(tmp_path / "ledger.db")) as ledger:
        engine = SyncEngine(API(), ledger, grant_check=lambda _: outcome != "interrupted")
        engine.run_scan(
            None, _install(), TestReader(ScanResult()), Access(), grant, source_lock_path=lock,
        )
    with file_lock(lock, timeout=0):
        assert lock.exists()


def test_install_lock_is_acquired_before_source_lock(tmp_path, monkeypatch):
    events = []

    @contextmanager
    def record_lock(path, **_kwargs):
        label = "source" if path.name == "source.lock" else "install"
        events.append(f"{label}:enter")
        try:
            yield
        finally:
            events.append(f"{label}:exit")

    monkeypatch.setattr("jiuwen_memory_entry.local.sync.engine.file_lock", record_lock)
    grant = new_grant([], types={"fact"}, target_space="shared")
    with closing(SyncLedger(tmp_path / "ledger.db")) as ledger:
        SyncEngine(API(), ledger, lock_path=tmp_path / "install.lock").run_scan(
            None, _install(), Reader(ScanResult()), Access(), grant,
            source_lock_path=tmp_path / "source.lock",
        )

    assert events == [
        "install:enter", "source:enter", "source:exit", "install:exit",
    ]


def test_scan_accepts_a_successful_empty_extraction_without_receipts(tmp_path, monkeypatch):
    api = API()
    monkeypatch.setattr(api, "add", lambda *_args, **_kwargs: [])
    grant = new_grant([str(tmp_path)], types={"session_turn"}, target_space="space")
    item = ImportItem(item_id=ItemId("session_turn", "c", "x"), text="hello")
    reader = Reader(ScanResult(items=[item]))
    with closing(SyncLedger(tmp_path / "l.db")) as ledger:
        report = SyncEngine(api, ledger).run_scan(None, _install(), reader, Access(), grant)
        source = ledger.get_source("i", grant.roots[0], str(item.item_id), grant.target_space)
        assert (report.added, report.failed, report.unconfirmed) == (0, [], 0)
        assert source.state == "ok" and source.refs == []


def test_scan_failure_during_apply_is_reported_without_claiming_plan_drift(tmp_path, caplog):
    class BrokenReader:
        @staticmethod
        def scan(*_args, **_kwargs):
            raise RuntimeError("private source detail")

    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="space")
    api = API()
    with closing(SyncLedger(tmp_path / "l.db")) as ledger:
        report = SyncEngine(api, ledger).run_scan(
            None, _install(), BrokenReader(), Access(), grant, plan=SyncPlan(),
        )
        assert report.failed == [("", "source scan: RuntimeError")]
        assert not api.added
        assert "Sync source scan failed (RuntimeError)" in caplog.text
        assert "private source detail" not in caplog.text


def test_confirmed_plan_writes_the_scan_that_was_validated(tmp_path):
    ledger = SyncLedger(tmp_path / "l.db")
    api = API()
    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="test")
    original = ScanResult(items=[ImportItem(item_id=ItemId("fact", "MEMORY", "a"), text="agreed")])
    modified = ScanResult(items=[ImportItem(item_id=ItemId("fact", "MEMORY", "a"), text="changed")])
    engine = SyncEngine(api, ledger, lock_path=tmp_path / "sync.lock")
    try:
        preview = engine.run_scan(None, _install(), Reader(original), Access(), grant, dry_run=True)
        snapshots = iter([original, modified])
        reader = SimpleNamespace(scan=lambda *_args, **_kwargs: next(snapshots))
        plan = SyncPlan(writes=preview.pending, pending_only=True)
        report = engine.run_scan(None, _install(), reader, Access(), grant, plan=plan)
        assert report.added == 1
        assert api.added == ["agreed"]
        assert next(snapshots) is modified
    finally:
        ledger.close()


class TargetAPI(API):
    def __init__(self, scope):
        super().__init__()
        self.scope = scope
        self.output_scope = scope
        self.trajectory_ids = []
        self.units = {}
        self.read_error = None

    def add(self, text, scope, **kwargs):
        assert scope == self.scope
        tid = kwargs["system_metadata"].get("trajectory_id")
        if tid:
            assert tid not in self.trajectory_ids, "恢复已删除的经验不能命中原轨迹的完成记录"
            self.trajectory_ids.append(tid)
        self.added.append(text)
        units = [
            SimpleNamespace(id=f"u{len(self.added)}-{index}", lifecycle="active")
            for index in range(2)
        ]
        self.units.update((unit.id, unit) for unit in units)
        return units

    def get(self, unit_id, scope, *, security):
        assert scope == self.output_scope
        if self.read_error is not None:
            raise self.read_error
        if unit_id not in self.units:
            raise NotFoundError("memory_unit", unit_id)
        return self.units[unit_id]


@pytest.mark.parametrize("kind", ["session_turn", "trajectory"])
def test_portal_reimports_when_all_previous_outputs_are_missing(tmp_path, kind):
    scope = Scope(org="o", user="u", agent="main_agent")
    api = TargetAPI(scope)
    text = "hello"
    if kind == "trajectory":
        api.output_scope = Scope(org="o", space="personal-experience")
        text = '{"messages":[],"context":{"turn":1}}'
    grant = new_grant([str(tmp_path)], types={kind}, target_space="portal:test")
    reader = Reader(ScanResult(items=[
        ImportItem(item_id=ItemId(kind, "session", "a"), text=text),
    ]))
    path = tmp_path / "l.db"
    install = _install()
    options = {
        "write_scope": scope, "experience_space": "personal-experience",
        "check_target_outputs": True,
    }
    with closing(SyncLedger(path)) as ledger:
        engine = SyncEngine(api, ledger, **options)
        first = engine.run_scan(None, install, reader, Access(), grant)
        assert first.added == 1
        key = next(iter(first.pending))
        old_ids = ledger.get(install.install_id, key).unit_ids

    archived = api.units.pop(old_ids[0])
    api.units[old_ids[1]].lifecycle = "forgotten"
    with closing(SyncLedger(path)) as ledger:
        engine = SyncEngine(api, ledger, **options)
        repeat = engine.run_scan(None, install, reader, Access(), grant, dry_run=True)
        assert (repeat.added, repeat.already_imported) == (0, 1)

        api.units.clear()
        preview = engine.run_scan(None, install, reader, Access(), grant, dry_run=True)
        assert (preview.added, preview.updated, preview.already_imported) == (1, 0, 0)
        assert ledger.get(install.install_id, key).unit_ids == old_ids
        plan = SyncPlan(writes=preview.pending, pending_only=True)

        api.units[archived.id] = archived
        with pytest.raises(PlanChanged):
            engine.run_scan(None, install, reader, Access(), grant, plan=plan)
        assert api.added == [text]

        api.units.clear()
        restored = engine.run_scan(None, install, reader, Access(), grant, plan=plan)
        assert (restored.added, restored.updated) == (1, 0)
        if kind == "trajectory":
            assert len(api.trajectory_ids) == 2
        assert set(ledger.get(install.install_id, key).unit_ids) == set(api.units)
        assert all(ledger.get_output(unit_id).refcount == 0 for unit_id in old_ids)
        assert api.deleted == []
        repeat = engine.run_scan(None, install, reader, Access(), grant, dry_run=True)
        assert (repeat.added, repeat.already_imported) == (0, 1)

        for error in (
            TimeoutError(),
            PermissionDeniedError(),
            NotFoundError("document", "unavailable"),
        ):
            api.read_error = error
            preview = engine.run_scan(None, install, reader, Access(), grant, dry_run=True)
            assert (preview.added, preview.already_imported) == (0, 0)
            assert preview.failed == [(key, f"target read: {type(error).__name__}")]


@pytest.mark.parametrize("prompt", ["check", "check-private"])
def test_experience_skips_hook_output_and_retries_reextraction(
    tmp_path, prompt,
):
    from jiuwen_memory_entry.local.sync.readers.sessions import session_items
    from jiuwen_memory_entry.local.trajectory import experience_write

    grant = new_grant(
        [str(tmp_path)], types={"session_turn", "trajectory"}, target_space="default",
    )
    install = _install()
    scope = Scope(org="o", user="u", space="default")
    events = [
        {"type": "message", "role": "user", "content": "earlier"},
        {"type": "message", "role": "user", "content": prompt},
        {"type": "function_call", "call_id": "a", "name": "terminal", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "a", "output": "ok"},
        {"type": "message", "role": "assistant", "content": "answer"},
    ]
    item, = session_items(events, "hermes", "hermes:s1", grant.roots[0], grant.types)
    live = experience_write("hermes", {
        "prompt": "check", "answer": "answer",
        "steps": [{"tool": "terminal", "input": "{}", "result": "ok"}],
    }, from_hook=True)
    live_id = live["system_metadata"]["trajectory_id"]
    assert str(item.item_id) == "trajectory|hermes:s1|turn:2"
    reader = Reader(ScanResult(items=[item]))
    old_id = str(item.item_id)
    key = f"{grant.grant_id}|default|{item.root}|{old_id}"
    ids = []

    def filter_text(text):
        return text.replace("check-private", "check")

    def write(text, target, **kwargs):
        assert text == filter_text(item.text) and target == scope
        ids.append(kwargs["system_metadata"]["trajectory_id"])
        if len(ids) == 2:
            raise LLMTimeoutError("timeout", during_extraction=True)
        return []

    with closing(SyncLedger(tmp_path / "l.db")) as ledger:
        def scan(*, preview=False, **kwargs):
            engine = SyncEngine(
                SimpleNamespace(add=write), ledger, write_scope=scope, filter_text=filter_text,
                check_target_outputs=True, isolate_unconfirmed=True, **kwargs,
            )
            return engine.run_scan(None, install, reader, Access(), grant, dry_run=preview)

        duplicate = scan(preview=True, captured={("s1", live_id): True})
        assert duplicate.already_imported == 1 and not duplicate.pending
        assert scan(preview=True, captured={("other", live_id): True}).added == 1
        empty = {("s1", live_id): False}
        assert scan(preview=True, captured=empty).previously_without_output == 1
        assert scan(preview=True, captured=empty, reextract="without_output").pending
        ledger.put_source(SourceRow(
            install.install_id, item.root, old_id, "default", "a" * 64, state="ok",
            grant_id=grant.grant_id, grant_version=grant.version,
        ))
        ledger.upsert(install.install_id, key, [], "a" * 64, 1.0)
        preview = scan(preview=True)
        assert preview.added == 1 and not preview.updated and set(preview.pending) == {key}
        assert not scan().failed and ids == [live_id]
        assert scan(preview=True).previously_without_output == 1
        failed = scan(reextract="without_output")
        assert len(failed.failed) == 1 and ids[1] != live_id
        assert not scan(retry_writes=failed.pending).failed
        assert len(ids) == 3 and ids[2] != live_id, "retry must not hit the completed appraisal"
        source, = ledger.sources_for_install(install.install_id)
        assert source.state == "ok" and source.item_id == old_id


def test_portal_counts_an_unchanged_session_without_outputs_separately(tmp_path):
    install = _install()
    grant = new_grant([str(tmp_path)], types={"session_turn"}, target_space="portal:test")
    item_id = ItemId("session_turn", "session", "old")
    reader = Reader(ScanResult(items=[ImportItem(item_id=item_id, text="No memory")]))
    key = f"{grant.grant_id}|{grant.target_space}|{grant.roots[0]}|{item_id}"
    content_digest = hashlib.sha256(b"No memory").hexdigest()
    with closing(SyncLedger(tmp_path / "l.db")) as ledger:
        ledger.upsert(install.install_id, key, [], content_digest, 1.0)
        engine = SyncEngine(API(), ledger, check_target_outputs=True)
        report = engine.run_scan(None, install, reader, Access(), grant, dry_run=True)
        assert (report.added, report.already_imported, report.previously_without_output) == (
            0, 0, 1,
        )
        reader.result.items[0] = ImportItem(item_id=item_id, text="Changed conversation")
        report = engine.run_scan(None, install, reader, Access(), grant, dry_run=True)
        assert (report.added, report.previously_without_output) == (1, 0)


def test_portal_reextracts_only_selected_processed_sessions_and_keeps_old_on_empty(
    tmp_path, monkeypatch,
):
    scope = Scope(org="o")
    api = TargetAPI(scope)
    install = _install()
    grant = new_grant([str(tmp_path)], types={"session_turn", "fact"}, target_space="portal:test")
    sources = (
        ("session_turn", "empty"), ("session_turn", "saved"),
        ("session_turn", "unseen"), ("fact", "direct"),
    )
    items = [
        ImportItem(item_id=ItemId(kind, "session", name), text=name)
        for kind, name in sources
    ]
    options = dict(check_target_outputs=True, isolate_unconfirmed=True, write_scope=scope)
    install_root = grant.roots[0]
    prefix = f"{grant.grant_id}|{grant.target_space}|{install_root}|"
    with closing(SyncLedger(tmp_path / "l.db")) as ledger:
        existing = SyncEngine(api, ledger, **options)
        existing.run_scan(None, install, Reader(ScanResult(items=items[1:2])), Access(), grant)
        saved_key = prefix + str(items[1].item_id)
        old_refs = ledger.get(install.install_id, saved_key).unit_ids
        ledger.upsert(
            install.install_id, prefix + str(items[0].item_id), [],
            hashlib.sha256(b"empty").hexdigest(), 1.0,
        )
        reader = Reader(ScanResult(items=items))
        normal = existing.run_scan(None, install, reader, Access(), grant, dry_run=True)
        assert normal.previously_without_output == normal.processed_sessions_with_output == 1
        assert len(normal.pending) == 2

        engine = SyncEngine(api, ledger, reextract="without_output", **options)
        preview = engine.run_scan(None, install, reader, Access(), grant, dry_run=True)
        assert set(preview.pending) == {prefix + str(items[0].item_id)}
        plan = SyncPlan(writes=preview.pending, pending_only=True)
        report = engine.run_scan(None, install, reader, Access(), grant, plan=plan)
        assert report.added == 1 and api.added == ["saved", "empty"]

        engine = SyncEngine(api, ledger, reextract="with_output", **options)
        selected = Reader(ScanResult(items=[items[1], items[2], items[3]]))
        api.units[old_refs[0]].lifecycle = "forgotten"
        assert not engine.run_scan(None, install, selected, Access(), grant, dry_run=True).pending
        normal = existing.run_scan(None, install, selected, Access(), grant, dry_run=True)
        assert normal.already_imported == 1 and normal.processed_sessions_with_output == 0
        api.units[old_refs[0]].lifecycle = "active"
        preview = engine.run_scan(None, install, selected, Access(), grant, dry_run=True)
        assert preview.updated == 1 and set(preview.pending) == {saved_key}
        plan = SyncPlan(writes=preview.pending, pending_only=True)

        def timed_out(text, _scope, **_kwargs):
            assert text == "saved"
            raise LLMTimeoutError("timeout", during_extraction=True)

        monkeypatch.setattr(api, "add", timed_out)
        report = engine.run_scan(None, install, selected, Access(), grant, plan=plan)
        assert len(report.failed) == 1 and report.unconfirmed == 0
        assert ledger.get(install.install_id, saved_key).unit_ids == old_refs

        def empty_again(text, _scope, **_kwargs):
            assert text == "saved"
            return []

        monkeypatch.setattr(api, "add", empty_again)
        engine = SyncEngine(api, ledger, retry_writes=plan.writes, **options)
        report = engine.run_scan(None, install, selected, Access(), grant, plan=plan)
        source = ledger.get_source_by_key(install.install_id, saved_key)
        assert not report.failed and report.updated == 0
        assert source.intent == "empty_extract" and source.refs == old_refs
        assert ledger.get(install.install_id, saved_key).unit_ids == old_refs
        assert all(unit_id in api.units for unit_id in old_refs)
        assert api.deleted == []

        source.intent, source.state, source.refs = "replace", "writing", []
        ledger.put_source(source)
        monkeypatch.setattr(api, "supports_operation_receipt", lambda: True)
        monkeypatch.setattr(
            api, "operation_receipt", lambda *_args, **_kwargs: SimpleNamespace(outputs=[]),
            raising=False,
        )
        recovery = engine.recover_space(None, grant.target_space, install_id=install.install_id)
        assert recovery.recovered == [source.op_id]
        assert ledger.get(install.install_id, saved_key).unit_ids == old_refs
        assert api.deleted == []


@pytest.mark.parametrize("text, chunks", [
    ("# Heading\n## Another\n", []),
    ("# Heading\n\n- Body\n", ["Body"]),
])
def test_markdown_headings_do_not_create_new_memories(text, chunks):
    assert split_markdown(text) == chunks


def test_mirror_keeps_legacy_outputs_for_headings_still_in_source(tmp_path):
    api = DedupAPI({})
    root = tmp_path / "memories"
    root.mkdir()
    source = root / "MEMORY.md"
    source.write_text("# Legacy title\n- Body\n- Another fact\n", encoding="utf-8")
    grant = new_grant([str(root)], types={"fact"}, target_space="init", mirror_deletes=True)
    install = _install()
    old_item = ImportItem(
        item_id=ItemId("fact", "default:MEMORY", hashlib.sha256(b"Legacy title").hexdigest()),
        text="Legacy title",
        root=grant.roots[0],
    )
    previous = ScanResult(items=[old_item], complete={RangeKey(grant.roots[0], "fact"): True})
    with closing(SyncLedger(tmp_path / "l.db")) as ledger:
        engine = SyncEngine(api, ledger)
        initial = engine.run_scan(_security(), install, Reader(previous), Access(), grant)
        key = next(iter(initial.writes))
        upgraded = engine.run_scan(_security(), install, HermesReader(), SourceAccess(grant), grant)
        assert upgraded.deleted_in_source == [] and api.deleted == []
        assert api.synced == ["Legacy title", "Body", "Another fact"]
        source.write_text("- Body\n- Another fact\n", encoding="utf-8")
        removed = engine.run_scan(_security(), install, HermesReader(), SourceAccess(grant), grant)
        assert removed.deleted_in_source == [key]
        assert api.deleted == ["u0"]


def test_scan_does_not_delete_when_range_incomplete(tmp_path):
    ledger = SyncLedger(tmp_path / "l.db")
    api = API()
    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="init")
    item = ImportItem(item_id=ItemId("fact", "MEMORY", "a"), text="hello")
    full = ScanResult(items=[item], complete={RangeKey(str(tmp_path), "fact"): True})
    empty = ScanResult(items=[], complete={RangeKey(str(tmp_path), "fact"): False})
    engine = SyncEngine(api, ledger)
    engine.run_scan(None, _install(), Reader(full), Access(), grant)
    report = engine.run_scan(None, _install(), Reader(empty), Access(), grant)
    assert report.deleted_in_source == []
    assert api.deleted == []
    ledger.close()


def test_scan_defers_delete_when_another_op_is_unconfirmed(tmp_path):
    ledger = SyncLedger(tmp_path / "l.db")
    api = API()
    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="init")
    item = ImportItem(item_id=ItemId("fact", "MEMORY", "a"), text="hello")
    full = ScanResult(items=[item], complete={RangeKey(str(tmp_path), "fact"): True})
    engine = SyncEngine(api, ledger)
    engine.run_scan(None, _install(), Reader(full), Access(), grant)
    conn = getattr(ledger, "_conn")
    with conn:
        conn.execute("UPDATE sync_source SET state='writing'")
    second = ImportItem(item_id=ItemId("fact", "MEMORY", "b"), text="world")
    changed = ScanResult(
        items=[item, second], complete={RangeKey(str(tmp_path), "fact"): True}
    )
    report = engine.run_scan(None, _install(), Reader(changed), Access(), grant)
    assert report.deleted_in_source == []
    assert report.truncated == ["sync deferred: unconfirmed operation requires recovery"]
    assert report.writes == {}
    assert api.deleted == []
    ledger.close()


@pytest.mark.parametrize("outcome", ["error", "authorization", "unconfirmed"])
def test_scan_keeps_source_truncation_when_recovery_returns_early(
    tmp_path, monkeypatch, outcome,
):
    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="init")
    access = SimpleNamespace(truncated=["file exceeds 2 MiB"])

    def recover_space(*_args, **_kwargs):
        if outcome == "error":
            raise RuntimeError("recovery failed")
        return SimpleNamespace(
            authorization_changed=outcome == "authorization",
            unconfirmed=["pending"] if outcome == "unconfirmed" else [],
        )

    with closing(SyncLedger(tmp_path / "l.db")) as ledger:
        engine = SyncEngine(API(), ledger)
        monkeypatch.setattr(engine, "recover_space", recover_space)
        report = engine.run_scan(
            None, _install(), Reader(ScanResult()), access, grant,
        )

    assert "file exceeds 2 MiB" in report.truncated
    assert report.truncated_sources == {"file exceeds 2 MiB"}
    if outcome == "error":
        assert report.failed == [("", "recovery: RuntimeError")]
    elif outcome == "authorization":
        assert report.failed == [("", "SyncAuthorizationChanged")]
    else:
        assert report.unconfirmed == 1
        assert "sync deferred: unconfirmed operation requires recovery" in report.truncated


@pytest.mark.parametrize("failure", [
    LLMTimeoutError("extract timeout", during_extraction=True),
    LLMServiceError(429, during_extraction=True),
    LLMServiceError(503, during_extraction=True),
    LLMServiceError(401, during_extraction=True),
])
def test_portal_retries_extraction_timeout_but_pauses_unknown_write(tmp_path, monkeypatch, failure):
    scope = Scope(org="o", user="u")
    api = TargetAPI(scope)
    install = _install()
    grant = new_grant([str(tmp_path)], types={"session_turn"}, target_space="portal:test")
    root = grant.roots[0]
    items = [
        ImportItem(item_id=ItemId("session_turn", "session", name), text=name)
        for name in ("extraction timeout", "commit timeout", "ready")
    ]
    reader = Reader(ScanResult(items=items))
    path = tmp_path / "l.db"
    engine_options = {
        "lock_path": tmp_path / "sync.lock", "write_scope": scope, "isolate_unconfirmed": True,
    }
    add = api.add
    timeouts = {
        "extraction timeout": failure,
        "commit timeout": LLMTimeoutError("commit timeout"),
    }
    attempted = []

    def add_with_timeouts(text, scope, **kwargs):
        attempted.append(text)
        if text in timeouts:
            raise timeouts.pop(text)
        return add(text, scope, **kwargs)

    monkeypatch.setattr(api, "add", add_with_timeouts)
    with closing(SyncLedger(path)) as ledger:
        engine = SyncEngine(api, ledger, **engine_options)
        report = engine.run_scan(None, install, reader, Access(), grant)
        assert (report.added, len(report.failed), report.unconfirmed) == (1, 1, 1)
        result = report.as_dict()
        assert result["unconfirmed"] == 1 and result["blocked"] == 0
        assert len(result["failed"]) == 2 and not result["truncated"]
        assert [
            ledger.get_source(install.install_id, root, str(item.item_id), grant.target_space).state
            for item in items
        ] == ["retryable", "unconfirmed", "ok"]

    reader.result.items.append(
        ImportItem(item_id=ItemId("session_turn", "session", "unseen"), text="unseen")
    )
    failed_key = next(key for key in report.pending if key.endswith("|extraction timeout"))
    retry_writes = {failed_key: report.pending[failed_key]}
    with closing(SyncLedger(path)) as ledger:
        engine = SyncEngine(api, ledger, **engine_options)
        preview = engine.run_scan(None, install, reader, Access(), grant, dry_run=True)
        assert (preview.added, preview.already_imported, preview.blocked) == (2, 1, 1)
        engine = SyncEngine(api, ledger, **engine_options, retry_writes=retry_writes)
        preview = engine.run_scan(None, install, reader, Access(), grant, dry_run=True)
        assert preview.pending == retry_writes
        plan = SyncPlan(writes=preview.pending, pending_only=True)
        original = reader.result.items[0]
        reader.result.items[0] = ImportItem(item_id=original.item_id, text="changed after preview")
        with pytest.raises(PlanChanged):
            engine.run_scan(None, install, reader, Access(), grant, plan=plan)
        reader.result.items[0] = original
        report = engine.run_scan(None, install, reader, Access(), grant, plan=plan)
        assert (report.added, report.blocked, report.failed) == (1, 1, [])
        assert attempted == ["extraction timeout", "commit timeout", "ready", "extraction timeout"]
        assert api.deleted == []


def test_portal_imports_other_turns_while_old_operations_need_review(tmp_path):
    scope = Scope(org="o", user="u")
    api = TargetAPI(scope)
    install = _install()
    grant = new_grant([str(tmp_path)], types={"session_turn"}, target_space="portal:test")
    root = grant.roots[0]
    items = [
        ImportItem(item_id=ItemId("session_turn", "session", name), text=name)
        for name in ("timed out", "lost response", "ready")
    ]
    reader = Reader(ScanResult(items=items, complete={RangeKey(root, "session_turn"): True}))

    with closing(SyncLedger(tmp_path / "l.db")) as ledger:
        engine = SyncEngine(
            api, ledger, write_scope=scope, lock_path=tmp_path / "sync.lock",
            check_target_outputs=True, isolate_unconfirmed=True,
        )
        previous = [
            SourceRow(
                install.install_id, root, str(item.item_id), grant.target_space, "earlier digest",
                op_id=f"op-{state}", state=state, grant_id=grant.grant_id,
            )
            for item, state in zip(items[:2], ("unconfirmed", "writing"), strict=True)
        ]
        for source in previous:
            ledger.put_source(source)

        preview = engine.run_scan(None, install, reader, Access(), grant, dry_run=True)
        assert (preview.added, preview.blocked) == (1, 2)
        plan = SyncPlan(writes=preview.pending, pending_only=True)
        report = engine.run_scan(None, install, reader, Access(), grant, plan=plan)

        assert (report.added, report.blocked, report.failed) == (1, 2, [])
        result = report.as_dict()
        assert result["unconfirmed"] == result["blocked"] == 2
        assert not result["failed"] and not result["truncated"]
        assert api.added == ["ready"]
        assert api.deleted == []
        for source in previous:
            assert ledger.get_source(*source.key) == source
        repeat = engine.run_scan(None, install, reader, Access(), grant, dry_run=True)
        assert (repeat.added, repeat.already_imported, repeat.blocked) == (0, 1, 2)


class SharedAPI(API):
    def add(self, text, scope, **kwargs):
        self.added.append(text)
        return [SimpleNamespace(
            id="shared", system_metadata={"sync_created_by": kwargs.get("operation_id")}
        )]


def test_scan_counts_references_for_deduped_output(tmp_path):
    ledger = SyncLedger(tmp_path / "l.db")
    api = SharedAPI()
    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="init")
    items = [
        ImportItem(item_id=ItemId("fact", "MEMORY", "a"), text="same"),
        ImportItem(item_id=ItemId("fact", "MEMORY", "b"), text="same"),
    ]
    result = ScanResult(
        items=items, complete={RangeKey(str(tmp_path), "fact"): True}
    )
    engine = SyncEngine(api, ledger)
    report = engine.run_scan(None, _install(), Reader(result), Access(), grant)
    assert report.added == 2
    conn = getattr(ledger, "_conn")
    row = conn.execute("SELECT refcount FROM sync_output WHERE unit_id='shared'").fetchone()
    assert row[0] == 2
    ledger.close()


class ReceiptThenErrorAPI(API):
    def __init__(self):
        super().__init__()
        self.unit = None
        self.receipt = None

    @staticmethod
    def supports_operation_receipt():
        return True

    def add(self, text, scope, **kwargs):
        self.unit = SimpleNamespace(
            id="u1",
            content=text,
            system_metadata={"sync_created_by": kwargs["operation_id"]},
        )
        self.receipt = SimpleNamespace(
            outputs=[{"unit_id": "u1", "created": True}]
        )
        raise RuntimeError("response lost after commit")

    def get(self, unit_id, scope, **kwargs):
        return self.unit

    def operation_receipt(self, *args, **kwargs):
        return self.receipt

    @staticmethod
    def receipt_evicted(*args, **kwargs):
        return False


def test_run_scan_recovers_committed_receipt_after_error(tmp_path):
    ledger = SyncLedger(tmp_path / "l.db")
    api = ReceiptThenErrorAPI()
    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="init")
    item = ImportItem(item_id=ItemId("fact", "MEMORY", "a"), text="hello")
    result = ScanResult(
        items=[item], complete={RangeKey(str(tmp_path), "fact"): True}
    )
    report = SyncEngine(api, ledger).run_scan(
        None, _install(), Reader(result), Access(), grant
    )
    source = ledger.get_source("i", str(tmp_path), "fact|MEMORY|a", "init")
    assert report.failed == []
    assert report.added == 1
    assert source is not None and source.state == "ok" and source.refs == ["u1"]
    ledger.close()


def test_sync_ignores_reflowed_context(tmp_path):
    ledger = SyncLedger(tmp_path / "l.db")
    api = API()
    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="init")
    item = ImportItem(
        item_id=ItemId("fact", "MEMORY", "a"),
        text=f"{CONTEXT_OPEN}reflowed recall{CONTEXT_CLOSE}",
    )
    result = ScanResult(
        items=[item], complete={RangeKey(str(tmp_path), "fact"): True}
    )
    report = SyncEngine(api, ledger).run_scan(
        None, _install(), Reader(result), Access(), grant
    )
    assert report.added == 0, "reflowed context must not be written"
    assert report.skipped == 1, "the reflowed entry is reported as skipped"
    assert report.writes == {}, "no planned write for reflowed context"
    assert api.added == [], "add is never called for reflowed context"
    ledger.close()


@pytest.mark.parametrize("collection", ["p:USER", "USER.md"])
def test_reflow_only_profile_entry_does_not_block_legacy_migration(tmp_path, collection):
    ledger = SyncLedger(tmp_path / "l.db")
    api = API()
    root = str(tmp_path)
    grant = new_grant([root], types={"profile"}, target_space="init")
    item = ImportItem(
        item_id=ItemId("profile", collection, "u1"),
        text=f"{CONTEXT_OPEN}reflowed recall{CONTEXT_CLOSE}",
        root=root,
    )
    legacy_key = f"{grant.grant_id}|{grant.target_space}|{root}|profile|{collection}|file"
    ledger.upsert("i", legacy_key, ["oldunit"], "olddigest", 0.0)
    result = ScanResult(items=[item], complete={RangeKey(root, "profile"): True})
    report = SyncEngine(api, ledger).run_scan(
        None, _install(), Reader(result), Access(), grant
    )
    assert report.skipped == 1, "the reflow-only entry is skipped"
    assert api.added == [], "nothing is written for a reflow-only entry"
    assert ledger.get("i", legacy_key) is None, (
        "a pure reflow entry must not block legacy migration"
    )
    pending = {row.unit_id for row in ledger.pending_for_space("init")}
    assert "oldunit" in pending, "the legacy output moves to pending cleanup"
    ledger.close()


class DedupAPI(API):
    def __init__(self, units):
        super().__init__()
        self.units = units
        self.synced = []

    def add(self, text, scope, **kwargs):
        self.synced.append(text)
        for unit in self.units.values():
            if unit.content == text:
                return [unit]
        unit = SimpleNamespace(
            id=f"u{len(self.units)}",
            content=text,
            system_metadata={"sync_created_by": kwargs["operation_id"]},
        )
        self.units[unit.id] = unit
        return [unit]

    def get(self, unit_id, scope, **kwargs):
        return self.units[unit_id]

    @staticmethod
    def supports_conditional_delete():
        return True


def _security():
    return SimpleNamespace(auth=SimpleNamespace(actor=Scope(org="o", user="u")))


@pytest.mark.parametrize(
    "scenario", ["moved", "different", "multiple", "limited", "incomplete", "failed", "retained"]
)
def test_workbuddy_migrates_only_verified_personal_profile(tmp_path, scenario, monkeypatch):
    root = tmp_path / ".workbuddy"
    personal = root / "user-a-personal"
    personal.mkdir(parents=True)
    text = "# USER.md - About Your Human\n- **Name:** An\n- **City:** Shenzhen"
    install = _install()
    install.host = "workbuddy"
    grant = new_grant([str(root)], types={"profile"}, target_space="init")
    if scenario == "different":
        grant = change_grant(grant, mirror_deletes=True)
    old_id = ItemId("profile", "USER.md", "file")
    old_key = f"{grant.grant_id}|init|{root}|{old_id}"
    previous = ScanResult(
        items=[ImportItem(item_id=old_id, root=str(root), text=text)],
        complete={RangeKey(str(root), "profile"): True},
    )
    api = DedupAPI({})
    with closing(SyncLedger(tmp_path / "ledger.db")) as ledger:
        engine = SyncEngine(api, ledger, check_target_outputs=True, isolate_unconfirmed=True)
        first = engine.run_scan(_security(), install, Reader(previous), Access(), grant)
        assert first.added == 1
        if scenario == "multiple":
            (root / "user-b-personal").mkdir()
        if scenario == "incomplete":
            (root / "memory").mkdir()
            (root / "memory" / "a_memory.md").write_text("broken", encoding="utf-8")
        current = text.replace("An", "Bob") if scenario == "different" else text
        (personal / "USER.md").write_text(current, encoding="utf-8")

        def scan(**options):
            return engine.run_scan(
                _security(), install, WorkBuddyReader(), SourceAccess(grant), grant, **options
            )

        preview = scan(dry_run=True)
        assert ledger.get("i", old_key) and not api.deleted
        if scenario == "retained":
            monkeypatch.setattr(api, "supports_conditional_delete", lambda: False)
        if scenario == "failed":
            add = api.add

            def fail_second(value, scope, **kwargs):
                if "Shenzhen" in value:
                    raise RuntimeError("write failed")
                return add(value, scope, **kwargs)

            monkeypatch.setattr(api, "add", fail_second)
            partial = scan()
            assert partial.added == 1 and partial.unconfirmed == 1
            assert scan().blocked == 1
            assert ledger.get("i", old_key) and ledger.get_output("u0").refcount == 1
            assert not api.deleted
            return
        report = scan(limit=1) if scenario == "limited" else scan()
        assert not report.failed
        if scenario not in {"moved", "retained"}:
            assert ledger.get("i", old_key) and ledger.get_output("u0").refcount == 1
            assert not api.deleted and not ledger.pending_for_space("init")
            return
        assert len(preview.pending) == report.added == 2
        assert all("|profile|user-a-personal/USER.md|" in key for key in preview.pending)
        assert ledger.get("i", old_key) is None
        assert ledger.get_source("i", str(root), str(old_id), "init") is None
        if scenario == "retained":
            assert not api.deleted
            assert ledger.get_output("u0").refcount == 0
            assert [row.unit_id for row in ledger.pending_for_space("init")] == ["u0"]
            return
        assert api.deleted == ["u0"]
        assert scan().skipped == 2 and api.deleted == ["u0"]


@pytest.mark.parametrize("parent", ["projects", "memory"])
def test_workbuddy_nested_project_keeps_identity_when_switching_roots(tmp_path, parent):
    home = tmp_path / ".workbuddy"
    project = home / parent / "demo" / ".workbuddy" / "memory"
    project.mkdir(parents=True)
    (project / "MEMORY.md").write_text("- use FastAPI", encoding="utf-8")
    install = _install()
    install.host = "workbuddy"
    only = new_grant([str(project)], types={"fact"}, target_space="init")
    both = change_grant(only, roots=(str(home), str(project)))
    user = change_grant(only, roots=(str(home),))
    api = DedupAPI({})
    with closing(SyncLedger(tmp_path / "ledger.db")) as ledger:
        engine = SyncEngine(api, ledger, check_target_outputs=True, isolate_unconfirmed=True)

        def scan(grant, **options):
            return engine.run_scan(
                _security(), install, WorkBuddyReader(), SourceAccess(grant), grant, **options
            )

        assert not scan(user, dry_run=True).writes
        assert scan(only).added == 1
        assert not scan(both, dry_run=True).pending
        assert scan(both).skipped == 1
        assert not scan(only, dry_run=True).pending
        assert api.synced == ["use FastAPI"]
        (home / "MEMORY.md").write_text("- use FastAPI", encoding="utf-8")
        report = scan(both)
        assert (report.added, report.skipped) == (1, 1)
        assert {row.root for row in ledger.sources_for_install("i")} == {str(home), str(project)}


def _source_key(grant, inner):
    return f"{grant.grant_id}|{grant.target_space}|{grant.roots[0]}|fact|MEMORY|{inner}"


@pytest.mark.parametrize("pending_only", [False, True], ids=["cli", "portal"])
@pytest.mark.parametrize("change", ["blocked", "edit_blocked", "edit_other", "missing", "extra"])
def test_plan_rechecks_sources_blocked_after_preview(tmp_path, pending_only, change):
    api = API()
    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="init")
    root = grant.roots[0]
    first, second, extra = [
        ImportItem(item_id=ItemId("fact", "MEMORY", key), text=key) for key in "abc"
    ]
    result = ScanResult(items=[first, second], complete={RangeKey(root, "fact"): True})
    args = (None, _install(), Reader(result), Access(), grant)
    with closing(SyncLedger(tmp_path / "l.db")) as ledger:
        engine = SyncEngine(api, ledger, isolate_unconfirmed=True)
        preview = engine.run_scan(*args, dry_run=True)
        assert preview.added == 2
        plan = SyncPlan(
            writes=preview.pending if pending_only else preview.writes, pending_only=pending_only,
        )
        uncertain = SourceRow(
            "i", root, str(first.item_id), "init", hashlib.sha256(b"a").hexdigest(),
            op_id="op", grant_id=grant.grant_id, state="unconfirmed",
        )
        ledger.put_source(uncertain)
        if change == "edit_blocked":
            result.items[0] = ImportItem(item_id=first.item_id, text="changed")
        elif change == "edit_other":
            result.items[1] = ImportItem(item_id=second.item_id, text="changed")
        elif change == "missing":
            result.items.remove(first)
        elif change == "extra":
            result.items.append(extra)

        if change == "blocked":
            report = engine.run_scan(*args, plan=plan)
            assert report.blocked == report.added == 1 and not report.failed
            assert api.added == ["b"]
        else:
            with pytest.raises(PlanChanged) as conflict:
                engine.run_scan(*args, plan=plan)
            assert not api.added
            if change == "edit_blocked":
                assert conflict.value.changed == (_source_key(grant, "a"),)
        assert ledger.get_source(*uncertain.key) == uncertain
        assert not api.deleted


def test_late_unconfirmed_legacy_profile_keeps_approved_fact(tmp_path):
    api = API()
    grant = new_grant([str(tmp_path)], types={"profile", "fact"}, target_space="init")
    root = grant.roots[0]
    profile = ImportItem(
        item_id=ItemId("profile", "p:USER", "entry"),
        text=f"{CONTEXT_OPEN}ignored{CONTEXT_CLOSE}profile",
    )
    fact = ImportItem(item_id=ItemId("fact", "MEMORY", "b"), text="ready")
    result = ScanResult(
        items=[profile, fact], complete={RangeKey(root, kind): True for kind in grant.types},
    )
    args = (None, _install(), Reader(result), Access(), grant)
    with closing(SyncLedger(tmp_path / "l.db")) as ledger:
        engine = SyncEngine(api, ledger, isolate_unconfirmed=True)
        preview = engine.run_scan(*args, dry_run=True)
        assert preview.added == 2
        legacy = SourceRow(
            "i", root, "profile|p:USER|file", "init", "old", op_id="op",
            grant_id=grant.grant_id, state="writing", refs=["previous"],
        )
        ledger.put_source(legacy)
        report = engine.run_scan(*args, plan=SyncPlan(writes=preview.writes))
        assert report.blocked == 1 and api.added == ["ready"]
        saved = ledger.get_source(*legacy.key)
        assert saved is not None and saved.needs_confirmation and saved.refs == ["previous"]
        assert not api.deleted


@pytest.mark.parametrize("source", ["unchanged", "changed", "missing"])
def test_cli_rechecks_approved_changes_after_receipt_recovery(tmp_path, monkeypatch, source):
    api = API()
    grant = new_grant(
        [str(tmp_path)], types={"fact"}, target_space="init", mirror_deletes=source == "missing",
    )
    item = ImportItem(
        item_id=ItemId("fact", "MEMORY", "a"), text="changed" if source == "changed" else "old",
    )
    ready = ImportItem(item_id=ItemId("fact", "MEMORY", "b"), text="ready")
    items = [ready] if source == "missing" else [item, ready]
    reader = Reader(ScanResult(items=items, complete={RangeKey(grant.roots[0], "fact"): True}))
    previous = SourceRow(
        "i", grant.roots[0], str(item.item_id), "init", hashlib.sha256(b"old").hexdigest(),
        op_id="op", grant_id=grant.grant_id, state="writing",
    )
    receipt = SimpleNamespace(outputs=[{"unit_id": "original", "created": True}])
    monkeypatch.setattr(api, "supports_operation_receipt", lambda: True)
    monkeypatch.setattr(api, "operation_receipt", lambda *_a, **_kw: receipt, raising=False)
    with closing(SyncLedger(tmp_path / "l.db")) as ledger:
        ledger.put_source(previous)
        engine = SyncEngine(api, ledger, isolate_unconfirmed=True, lock_path=tmp_path / "sync.lock")
        args = (None, _install(), reader, Access(), grant)
        preview = engine.run_scan(*args, dry_run=True)
        assert preview.blocked == int(source != "missing")
        assert preview.added == 1 and not preview.deletes
        assert ledger.get_source(*previous.key) == previous
        plan = SyncPlan(writes=preview.writes)
        if source != "unchanged":
            with pytest.raises(PlanChanged):
                engine.run_scan(*args, plan=plan)
            assert not api.added and not api.deleted
        else:
            report = engine.run_scan(*args, plan=plan)
            assert (report.blocked, report.skipped, report.added) == (0, 1, 1)
            assert api.added == ["ready"]
        assert ledger.get_source(*previous.key).refs == ["original"]


@pytest.mark.parametrize("mirror, late", [(True, False), (True, True), (False, False)])
def test_new_unconfirmed_op_defers_only_the_approved_delete(tmp_path, monkeypatch, mirror, late):
    api = DedupAPI({})
    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="init", mirror_deletes=mirror)
    old = ImportItem(item_id=ItemId("fact", "MEMORY", "a"), text="old")
    new = ImportItem(item_id=ItemId("fact", "MEMORY", "b"), text="new")
    result = ScanResult(items=[old], complete={RangeKey(grant.roots[0], "fact"): True})
    args = (_security(), _install(), Reader(result), Access(), grant)
    other = SourceRow("other", "elsewhere", "fact|c|x", "init", "d", "op", state="unconfirmed")
    with closing(SyncLedger(tmp_path / "l.db")) as ledger:
        engine = SyncEngine(api, ledger, isolate_unconfirmed=True, lock_path=tmp_path / "sync.lock")
        assert engine.run_scan(*args).added == 1
        result.items = [new]
        preview = engine.run_scan(*args, dry_run=True)
        assert preview.added == 1 and preview.deletes == {_source_key(grant, "a")}
        plan = SyncPlan(writes=preview.writes, deletes=frozenset(preview.deletes))
        if late:
            recover = engine.recover_space

            def recover_then_block(*params, **kwargs):
                recovery = recover(*params, **kwargs)
                ledger.put_source(other)
                return recovery

            monkeypatch.setattr(engine, "recover_space", recover_then_block)
        else:
            ledger.put_source(other)

        report = engine.run_scan(*args, plan=plan)
        assert report.added == 1 and not report.failed and not report.truncated
        assert report.deletion_deferred is mirror
        assert not report.deletes and not report.deleted_in_source
        assert api.synced == ["old", "new"] and not api.deleted
        assert ledger.get_output("u0").refcount == 1
        assert ledger.get_source(*other.key) == other


@pytest.mark.parametrize("change", ["content", "incomplete", "retained", "extra_delete"])
def test_deletion_hold_does_not_mask_a_changed_plan(tmp_path, change):
    api = DedupAPI({})
    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="init", mirror_deletes=True)
    root = grant.roots[0]
    first, second, new, extra = [
        ImportItem(item_id=ItemId("fact", "MEMORY", key), text=key) for key in "abcd"
    ]
    result = ScanResult(items=[first, second], complete={RangeKey(root, "fact"): True})
    args = (_security(), _install(), Reader(result), Access(), grant)
    with closing(SyncLedger(tmp_path / "l.db")) as ledger:
        engine = SyncEngine(api, ledger, isolate_unconfirmed=True)
        assert engine.run_scan(*args).added == 2
        result.items = [new, extra]
        result.retained_items = {(root, second.item_id)}
        preview = engine.run_scan(*args, dry_run=True)
        assert preview.deletes == {_source_key(grant, "a")}
        plan = SyncPlan(writes=preview.writes, deletes=frozenset(preview.deletes))
        ledger.put_source(SourceRow(
            "other", "elsewhere", "fact|c|x", "init", "d", "op", state="unconfirmed",
        ))
        if change == "content":
            result.items[0] = ImportItem(item_id=new.item_id, text="changed")
        elif change == "incomplete":
            result.complete.clear()
        elif change == "retained":
            result.retained_items.add((root, first.item_id))
        else:
            result.retained_items.clear()
        with pytest.raises(PlanChanged):
            engine.run_scan(*args, plan=plan)
        assert api.synced == ["a", "b"] and not api.deleted


@pytest.mark.parametrize("mirror", [False, True])
def test_unconfirmed_operation_only_defers_real_deletions(tmp_path, mirror):
    api = DedupAPI({})
    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="init", mirror_deletes=mirror)
    kept = ImportItem(item_id=ItemId("fact", "MEMORY", "a"), text="keep")
    gone = ImportItem(item_id=ItemId("fact", "MEMORY", "b"), text="remove")
    complete = {RangeKey(grant.roots[0], "fact"): True}
    reader = Reader(ScanResult(items=[kept, gone], complete=complete))
    with closing(SyncLedger(tmp_path / "l.db")) as ledger:
        engine = SyncEngine(api, ledger, isolate_unconfirmed=True)
        args = (_security(), _install(), reader, Access(), grant)
        assert engine.run_scan(*args).added == 2
        other = SourceRow("other", "elsewhere", "fact|c|x", "init", "d", "op", state="writing")
        ledger.put_source(other)
        unrelated = PendingCleanup("u2", "init", "other-grant|init|elsewhere|fact|c|x", "replace")
        ledger.put_pending(unrelated)
        preview = engine.run_scan(*args, dry_run=True)
        assert not preview.deletion_deferred and not preview.truncated
        reader.result.items = [kept]
        preview = engine.run_scan(*args, dry_run=True)
        assert preview.deletion_deferred is mirror
        assert not preview.deletes and not preview.truncated
        plan = SyncPlan(writes=preview.writes, deletes=frozenset(preview.deletes))
        report = engine.run_scan(*args, plan=plan)
        assert report.deletion_deferred is mirror
        assert not report.truncated and not api.deleted
        assert ledger.get_output("u1").refcount == 1
        assert ledger.pending_for_space("init") == [unrelated]
        ledger.update_source_state(other, "ok")
        fresh = engine.run_scan(*args, dry_run=True)
        assert fresh.deletes == {_source_key(grant, "b")}
        engine.run_scan(*args, plan=SyncPlan(writes=fresh.writes, deletes=frozenset(fresh.deletes)))
        assert api.deleted == (["u1"] if mirror else [])
        assert ledger.pending_for_space("init") == [unrelated]


def test_replacement_waits_for_space_recovery_without_blocking_new_content(tmp_path):
    api = DedupAPI({})
    grant = new_grant([str(tmp_path)], types={"fact"}, target_space="init")
    item = ItemId("fact", "MEMORY", "a")
    reader = Reader(ScanResult(items=[ImportItem(item_id=item, text="old")]))
    with closing(SyncLedger(tmp_path / "l.db")) as ledger:
        engine = SyncEngine(api, ledger, isolate_unconfirmed=True)
        args = (_security(), _install(), reader, Access(), grant)
        assert engine.run_scan(*args).added == 1
        other = SourceRow("other", "elsewhere", "fact|c|x", "init", "d", "op", state="unconfirmed")
        ledger.put_source(other)
        reader.result.items = [ImportItem(item_id=item, text="updated")]
        report = engine.run_scan(*args)
        assert report.updated == 1 and report.deletion_deferred
        assert not api.deleted and not report.truncated
        assert [p.unit_id for p in ledger.pending_for_space("init")] == ["u0"]
        assert engine.run_scan(*args, dry_run=True).deletion_deferred
        ledger.update_source_state(other, "ok")
        assert not engine.run_scan(*args).deletion_deferred
        assert api.synced == ["old", "updated"] and api.deleted == ["u0"]
        assert not ledger.pending_for_space("init")


def test_identical_content_from_other_source_is_reused(tmp_path):
    ledger = SyncLedger(tmp_path / "l.db")
    api = DedupAPI({
        "existing": SimpleNamespace(
            id="existing",
            content="same fact",
            system_metadata={"sync_created_by": "another-install"},
        )
    })
    grant = new_grant(
        [str(tmp_path)], types={"fact"}, target_space="init", mirror_deletes=True
    )
    engine = SyncEngine(api, ledger)
    shared = ImportItem(item_id=ItemId("fact", "MEMORY", "shared"), text="same fact")
    kept = ImportItem(item_id=ItemId("fact", "MEMORY", "kept"), text="kept fact")
    complete = {RangeKey(str(tmp_path), "fact"): True}
    full = ScanResult(items=[shared, kept], complete=complete)
    report = engine.run_scan(_security(), _install(), Reader(full), Access(), grant)
    assert report.added == 2, "both entries complete"
    assert sorted(api.units) == ["existing", "u1"], "identical text reuses the unit"
    output = ledger.get_output("existing")
    assert output is not None and output.origin == "external", "reuse is external"
    assert output.refcount == 1, "a reference is recorded, the unit is not owned"
    source = ledger.get_source("i", grant.roots[0], "fact|MEMORY|shared", "init")
    assert source is not None and source.refs == ["existing"], "reference only"

    only_kept = ScanResult(items=[kept], complete=complete)
    report = engine.run_scan(_security(), _install(), Reader(only_kept), Access(), grant)
    assert report.deletes == {_source_key(grant, "shared")}, "the source entry is gone"
    assert api.deleted == [], "a unit created elsewhere survives a mirror delete"
    retained = ledger.get_output("existing")
    assert retained is not None and retained.protected, "the external unit is kept"
    ledger.close()
