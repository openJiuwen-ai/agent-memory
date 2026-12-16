"""Startup reconcile (D7): downtime edits reach the shadow index before events open."""

from __future__ import annotations

# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
import asyncio
import ntpath
import os
import sqlite3

import pytest

from jiuwen_memory.common.errors import HealthCheckError
from jiuwen_memory.common.tokenizer.tokenizer_impl.whitespace_tokenizer import (
    WhitespaceTokenizer,
)
from jiuwen_memory.common.type_def import FilterClause, FilterOp, Scope
from jiuwen_memory.storage.markdown_impl._md_blocks import content_hash
from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import SqliteDocumentShadowIndex
from jiuwen_memory.storage.types import TextQuery
from jiuwen_memory.storage.watchdog_impl.local_watchdog import LocalWatchdog

pytestmark = pytest.mark.unit

SCOPE = Scope(org="acme")
DAILY = "memory/p1/daily_memory/2026-01-01.md"
MEMORY = "memory/p1/MEMORY.md"
USER = "USER.md"


def _watchdog(root, scope=SCOPE) -> LocalWatchdog:
    return LocalWatchdog(
        shadow=SqliteDocumentShadowIndex(
            db_path=str(root / "shadow.db"), tokenizer=WhitespaceTokenizer()
        ),
        markdown_root=str(root),
        scope=scope,
    )


def _write(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_start_reconciles_added_changed_deleted_and_skips_unchanged(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _write(root / DAILY, "# 2026-01-01\n第一行\n")
    _write(root / MEMORY, "# MEMORY\n旧事实\n")
    _write(root / USER, "# USER\n用户名 a\n")
    _write(root / "notes.md", "# notes\n不是记忆文件\n")
    wd = _watchdog(root)
    for rel in (DAILY, MEMORY, USER):
        wd._sync_one(rel, False)
    daily_before = wd._shadow.list_units_by_md(SCOPE, DAILY)
    assert daily_before, "fixture sync did not seed the shadow index"

    # Downtime edits: one modified, one deleted, one added; notes/daily untouched.
    _write(root / MEMORY, "# MEMORY\n新事实\n")
    (root / USER).unlink()
    added = root / "memory/p2/MEMORY.md"
    _write(added, "# MEMORY\n项目二\n")

    loop = asyncio.new_event_loop()
    calls: list[tuple[str, bool]] = []
    try:
        wd._loop = loop
        original = wd._sync_one

        def spy(name: str, deleted: bool = False) -> bool:
            calls.append((name, deleted))
            return original(name, deleted)

        wd._sync_one = spy  # type: ignore[method-assign]
        wd.start()
    finally:
        wd.stop()
        loop.close()

    assert len(calls) == 3, f"unchanged files were reconciled: {calls}"
    assert set(calls) == {
        ("memory/p1/MEMORY.md", False),
        ("memory/p2/MEMORY.md", False),
        ("USER.md", True),
    }, calls
    assert wd._shadow.list_units_by_md(SCOPE, DAILY) == daily_before, "unchanged file rewritten"
    assert wd._shadow.list_units_by_md(SCOPE, USER) == [], "deleted file left stale rows"
    assert not wd._has_drift(MEMORY), "modified file still diverges from the index"
    assert not wd._has_drift("memory/p2/MEMORY.md"), "added file missing from the index"


def test_reconcile_is_idempotent(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _write(root / USER, "# USER\n名\n")
    wd = _watchdog(root)
    assert wd.reconcile_all() == 1
    assert wd.reconcile_all() == 0, "second reconcile repeated an unchanged file"
    assert not wd._has_drift(USER)


@pytest.mark.parametrize("global_failure", [True, False])
@pytest.mark.parametrize("restart", [True, False])
def test_failed_reconcile_cannot_transfer_legacy_text(tmp_path, global_failure, restart):
    wd = _watchdog(tmp_path, Scope())
    shadow = wd._shadow
    loop = asyncio.new_event_loop()
    wd._loop = loop
    try:
        _write(tmp_path / USER, "# old\nlegacy\n\n")
        _write(tmp_path / MEMORY, "# other\nindependent\n\n")
        if global_failure:
            shadow.insert_units(Scope(), [wd._build_unit(DAILY, "polluted", Scope())])
        conn = shadow._ensure_conn()
        conn.execute(
            "CREATE TEMP TRIGGER reject_quarantine BEFORE INSERT ON watchdog_unowned_block "
            "WHEN NEW.md_filename<>'memory/p1/MEMORY.md' "
            "BEGIN SELECT RAISE(ABORT, 'unavailable'); END"
        )
        wd.start()
        assert shadow.pending_watchdog_paths() == ({"."} if global_failure else {USER})
        if global_failure:
            with pytest.raises(HealthCheckError, match="reconcile"):
                wd.health()
        else:
            wd.health()
            assert shadow.unowned_hashes_by_md(SCOPE, MEMORY) == {content_hash("independent")}

        conn.execute("DROP TRIGGER reject_quarantine")
        current = wd._build_unit(USER, "current", SCOPE)
        shadow.insert_units(SCOPE, [current])
        text = "# old\nlegacy\n\n# new\ncurrent\n\n"
        _write(tmp_path / USER, text)
        if restart:
            wd.stop()
            shadow.close()
            wd = _watchdog(tmp_path, Scope())
            shadow = wd._shadow
            wd._loop = loop
            wd.start()
        else:
            wd._run_sync(USER, False, wd._generation)
            assert shadow.pending_watchdog_paths() == ({"."} if global_failure else set())
        assert [uid for uid, _ in shadow.list_units(SCOPE)] == [current.id]
        assert wd.reconcile_all() == 0
        wd.health()
        assert not shadow.pending_watchdog_paths()
        assert shadow.unowned_hashes_by_md(SCOPE, USER) == {content_hash("legacy")}
        assert shadow.list_units_by_md(SCOPE, USER) == [(current.id, content_hash("current"))]
        assert wd.reconcile_all() == 0
        _write(tmp_path / USER, text + "# next\nlater\n\n")
        assert wd.reconcile_all() == 1
    finally:
        wd.stop()
        loop.close()
        shadow.close()


@pytest.fixture(name="wd")
def event_watcher(tmp_path):
    wd = _watchdog(tmp_path)
    loop = asyncio.new_event_loop()
    wd._loop = loop
    try:
        yield wd
    finally:
        wd.stop()
        loop.close()
        wd._shadow.close()


def test_start_stops_observer_if_recovery_cannot_be_recorded(tmp_path, wd):
    (tmp_path / USER).write_bytes(b"\xff")
    wd._shadow._ensure_conn().execute(
        "CREATE TEMP TRIGGER reject_checkpoint BEFORE INSERT ON watchdog_pending_reconcile "
        "BEGIN SELECT RAISE(ABORT, 'cannot record failure'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="cannot record failure"):
        wd.start()
    assert not wd.started


@pytest.mark.usefixtures("windows_paths")
def test_windows_debounce_merges_case_rename_and_checks_disk_before_delete(tmp_path, wd):
    _write(tmp_path / USER, "# title\ncurrent\n\n")
    assert wd.reconcile_all() == 1
    before = wd._shadow.list_units_by_md(SCOPE, USER)
    wd._arm_timer(USER, True)
    first, = wd._watch_timers.values()
    (tmp_path / USER).rename(tmp_path / "user.md")
    wd._arm_timer("user.md", False)
    assert first.cancelled() and len(wd._watch_timers) == 1
    assert not wd._sync_one("user.md", deleted=True)
    assert wd._shadow.list_units_by_md(SCOPE, USER) == before


@pytest.mark.skipif(os.name == "nt", reason="POSIX case-sensitive timer keys")
def test_distinct_project_timers_and_recreated_document(tmp_path, wd):
    wd._arm_timer(MEMORY, True)
    wd._arm_timer("memory/P1/MEMORY.md", False)
    assert len(wd._watch_timers) == 2
    _write(tmp_path / MEMORY, "# title\nold\n\n")
    assert wd.reconcile_all() == 1
    (tmp_path / MEMORY).unlink()
    _write(tmp_path / MEMORY, "# title\nnew\n\n")
    assert wd._sync_one(MEMORY, deleted=True)
    assert [unit.content for unit in wd._shadow.document_units(MEMORY)] == ["new"]


@pytest.fixture
def windows_paths(monkeypatch):
    if os.name != "nt":
        # Use Windows case folding while keeping native separators for realpath/commonpath.
        monkeypatch.setattr(os.path, "normcase", lambda p: ntpath.normcase(p).replace("\\", "/"))


@pytest.mark.usefixtures("windows_paths")
def test_windows_collective_diary_keeps_original_after_extension_case_rename(tmp_path, wd):
    name = "memory/team_memory/projects/ProjA/daily_memory/2026-12-05.md"
    path = tmp_path / name
    _write(path, "# Progress\noriginal\n\n")
    owner = Scope(org="acme", user="owner")
    original = wd._build_unit(name, "original", owner)
    wd._shadow.insert_units(owner, [original])

    renamed = path.rename(path.with_suffix(".MD"))
    _write(renamed, "# Progress\nedited\n\n")
    assert wd.reconcile_all() == 1
    units = wd._shadow.document_units(name)
    assert [unit.content for unit in units] == ["original", "edited"]
    assert units[0].id == original.id
    assert units[1].scope == owner
    assert units[1].system_metadata["collective_destination"] == "project"
    assert units[1].system_metadata["project"] == "ProjA"
    assert units[1].system_metadata["memory_class"] == "daily_memory"
    assert units[1].system_metadata["shareable"] is False
    assert units[1].system_metadata["md_filename"] == renamed.relative_to(tmp_path).as_posix()
    assert wd.reconcile_all() == 0


@pytest.mark.usefixtures("windows_paths")
@pytest.mark.parametrize("offline", [False, True])
def test_windows_aliases_preserve_owned_and_unowned_blocks(tmp_path, offline):
    actual = "memory/PröjA/MEMORY.md"
    alias = r"memory\pröja\MEMORY.md"
    stored = r"memory\PRÖJA\MEMORY.md"
    wd = _watchdog(tmp_path, Scope())
    shadow = wd._shadow
    try:
        old = wd._build_unit(alias, "legacy", Scope())
        current = wd._build_unit(stored, "current", SCOPE)
        shadow.insert_units(Scope(), [old, current])
        text = "# old\nlegacy\n\n# new\ncurrent\n\n"
        _write(tmp_path / actual, text)
        assert wd.reconcile_all() == 0, "case drift must not index old text for the new owner"
        assert shadow.unowned_hashes_by_md(SCOPE, actual) == {content_hash("legacy")}
        assert shadow.list_units_by_md(SCOPE, actual) == [(current.id, content_hash("current"))]
        assert shadow.list_md_filenames(SCOPE) == [stored], "prefer the indexed path spelling"
        assert shadow.latest_scope_by_md(Scope(), actual) == SCOPE
        assert [unit.id for unit in shadow.document_units(actual)] == [current.id]
        assert wd.reconcile_all() == 0
        _write(tmp_path / actual, text + "# edit\nappended\n\n")
        assert wd.reconcile_all() == 1
        units = shadow.document_units(actual)
        assert [(unit.content, unit.scope) for unit in units] == [
            ("current", SCOPE), ("appended", SCOPE),
        ]
        assert units[-1].system_metadata["project"] == "PRÖJA"
        assert units[-1].system_metadata["md_filename"] == actual
        project = FilterClause("system_metadata.project", FilterOp.EQ, "PRÖJA")
        hits = shadow.search_fulltext(SCOPE, TextQuery(text="appended", top_k=1, filters=project))
        assert [hit.id for hit in hits] == [units[-1].id]
        assert len(shadow.list_md_filenames(SCOPE)) == 1
        (tmp_path / actual).unlink()
        if offline:
            assert wd.reconcile_all() == 1
        else:
            assert wd._sync_one("memory/PRÖJA/memory.md", deleted=True)
        assert not shadow.list_units(SCOPE), "case-alias deletion missed active rows"
        assert not shadow.unowned_hashes_by_md(SCOPE, alias), "case-alias deletion missed a hash"
    finally:
        shadow.close()


@pytest.mark.usefixtures("windows_paths")
@pytest.mark.parametrize(("path", "category", "project"), [
    ("user.md", "user_profile", ""),
    ("Memory/Daily_Memory/2026-01-01.md", "daily_memory", ""),
    ("Memory/PröjA/Daily_Memory/2026-01-01.md", "daily_memory", "PröjA"),
])
def test_windows_document_keywords_preserve_project_spelling(tmp_path, path, category, project):
    wd = _watchdog(tmp_path)
    try:
        _write(tmp_path / path, "# title\nnew\n\n")
        assert wd.reconcile_all() == 1
        unit, = wd._shadow.document_units(path)
        assert unit.system_metadata["memory_class"] == category
        assert unit.system_metadata["project"] == project
    finally:
        wd._shadow.close()


@pytest.mark.usefixtures("windows_paths")
@pytest.mark.parametrize(("previous", "expected"), [("PRÖJA", "PRÖJA"), ("other", "PröjA")])
def test_windows_replacement_uses_replaced_project_before_latest(tmp_path, previous, expected):
    path = "memory/PröjA/MEMORY.md"
    wd = _watchdog(tmp_path, Scope())
    try:
        old = wd._build_unit(path, "original", SCOPE)
        old.system_metadata["project"] = previous
        newer = wd._build_unit(path, "kept", SCOPE)
        newer.system_metadata["project"] = "pröja"
        wd._shadow.insert_units(SCOPE, [old, newer])
        _write(tmp_path / path, "# title\nedited\n\n# next\nkept\n\n")
        assert wd.reconcile_all() == 1
        kept, edited = wd._shadow.document_units(path)
        assert kept.system_metadata["project"] == "pröja"
        assert edited.system_metadata["project"] == expected
    finally:
        wd._shadow.close()


def test_unowned_file_survives_restart_and_is_pruned_after_offline_deletion(tmp_path):
    _write(tmp_path / DAILY, "# old\nlegacy\n\n")
    wd = _watchdog(tmp_path, Scope())
    try:
        assert wd.reconcile_all() == 0
        assert wd._shadow.list_units_by_md(Scope(), DAILY) == []
        assert wd._shadow.unowned_hashes_by_md(Scope(), DAILY) == {content_hash("legacy")}
        assert not wd._has_drift(DAILY)
    finally:
        wd._shadow.close()

    wd = _watchdog(tmp_path, Scope())
    try:
        assert not wd._has_drift(DAILY)
        (tmp_path / DAILY).unlink()
        assert wd._has_drift(DAILY)
        assert wd.reconcile_all() == 0
        assert wd._shadow.list_md_filenames(Scope()) == []
        assert not wd._has_drift(DAILY)
    finally:
        wd._shadow.close()


@pytest.mark.parametrize(("body", "remove_owned"), [
    ("owned", False), ("owned", True), ("legacy", True),
])
def test_migrated_block_edit_never_inherits_another_owner(tmp_path, body, remove_owned):
    wd = _watchdog(tmp_path, Scope())
    shadow = wd._shadow
    try:
        legacy = wd._build_unit(USER, "legacy", Scope())
        owned = wd._build_unit(USER, body, SCOPE)
        shadow.insert_units(Scope(), [legacy, owned])
        kept = f"# new\n{body}\n\n"
        _write(tmp_path / USER, "# old\nlegacy\n\n" + kept)
        assert wd.reconcile_all() == 0
        assert shadow.list_units(Scope()) == []
        assert shadow.unowned_hashes_by_md(SCOPE, USER) == {content_hash("legacy")}
        _write(tmp_path / USER, "# old\nedited\n\n" + ("" if remove_owned else kept))
        assert wd._sync_one(USER, False) is remove_owned
        assert shadow.unowned_hashes_by_md(SCOPE, USER) == {content_hash("edited")}
        expected = [] if remove_owned else [(owned.id, content_hash(body))]
        assert shadow.list_units_by_md(SCOPE, USER) == expected
        assert not wd._has_drift(USER)
    finally:
        shadow.close()
