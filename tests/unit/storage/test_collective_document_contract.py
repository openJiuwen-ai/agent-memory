# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Behavior of collective extraction and orthogonal document paths."""
import asyncio
import json
import uuid
from contextlib import closing

import pytest

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.tokenizer.tokenizer_impl.whitespace_tokenizer import WhitespaceTokenizer
from jiuwen_memory.common.type_def import (
    MD_FILENAME_KEY,
    MD_TITLE_KEY,
    FilterClause,
    FilterOp,
    LifecycleState,
    MemoryUnit,
    Scope,
    Segment,
)
from jiuwen_memory.common.type_def.memory import DIARY_BLOCK_ID_KEY
from jiuwen_memory.common.type_def.memory_filter import collective_destination_of
from jiuwen_memory.construction.dedup_impl.project_team_dedup import ProjectTeamDedup
from jiuwen_memory.construction.extractor_impl.team_llm_extractor import parse_candidates
from jiuwen_memory.storage.domain_store_impl.composite_domain_store import CompositeDomainStore
from jiuwen_memory.storage.markdown_impl import profile_document
from jiuwen_memory.storage.markdown_impl._md_blocks import diary_heading, diary_lines
from jiuwen_memory.storage.markdown_impl._md_path import (
    class_from_md_path,
    collective_document_path,
    collective_document_target,
    collective_landing_metadata,
    is_shared_collective_diary,
)
from jiuwen_memory.storage.markdown_impl.local_markdown_store import LocalMarkdownStore
from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import SqliteDocumentShadowIndex
from jiuwen_memory.storage.watchdog_impl.local_watchdog import LocalWatchdog

pytestmark = pytest.mark.unit


def test_collective_candidates_require_literal_human_evidence_for_profile():
    sources = [
        MemoryUnit(id="u", segments=[Segment("Prefer compact responses")],
                   system_metadata={"source_role": "user"}),
        MemoryUnit(id="a", segments=[Segment("Invented company name")],
                   system_metadata={"source_role": "assistant"}),
    ]
    candidates = parse_candidates(json.dumps([
        {"content": "made-up preference", "source_id": "u", "evidence": "Prefer compact responses",
         "destination": "user_profile", "kind": "user_fact",
         "title": "  Compact\nresponses  "},
        {"content": "invented", "source_id": "a", "evidence": "Invented company name",
         "destination": "user_profile", "kind": "user_fact"},
        {"content": "made-up profile another way", "source_id": "a",
         "evidence": "Invented company name",
         "destination": "user_profile", "kind": "experience"},
        {"content": "team decision", "source_id": "u", "evidence": "   ",
         "destination": "team", "kind": "experience"},
        {"content": "An unauthorized team diary", "source_id": "u",
         "evidence": "Prefer compact responses", "destination": "team", "kind": "daily"},
    ]), sources, {"user_profile": "", "team": "team-1"})
    assert [
        (item.content, item.system_metadata["collective_destination"]) for item in candidates
    ] == [("Prefer compact responses", "user_profile")]
    assert candidates[0].system_metadata[MD_TITLE_KEY] == "Compact responses"


def test_collective_user_selection_preserves_literal_answer_and_selected_meaning():
    source = MemoryUnit(
        id="answer", segments=[Segment("A")],
        system_metadata={
            "source_role": "user",
            "source_selection": {"question": "Preferred handoff format?", "description": "PDF"},
        },
    )
    candidates = parse_candidates(json.dumps([{
        "content": "The user runs a design studio", "source_id": "answer", "evidence": "A",
        "destination": "user_profile", "kind": "user_fact",
    }]), [source], {"user_profile"})
    [candidate] = candidates
    assert candidate.content == "Preferred handoff format? → A (PDF)"


@pytest.mark.parametrize("kind,key,path", [
    ("project", "P", "memory/team_memory/projects/P/MEMORY.md"),
    ("team", "T", "memory/team_memory/teams/T/MEMORY.md"),
    ("group", "G", "memory/team_memory/groups/G/MEMORY.md"),
    ("agent", "pkg:Coder", "memory/team_memory/agents/pkg_Coder/MEMORY.md"),
    ("agent", "pkg_Coder", "memory/team_memory/agents/pkg%5FCoder/MEMORY.md"),
])
def test_collective_path_round_trip(kind, key, path):
    assert collective_document_path(kind, key) == path
    assert collective_document_target(path) == (kind, key)


def test_collective_agent_memory_class_matches_write_and_document_recovery(tmp_path):
    agent = "pkg:Coder"
    scope = Scope(agent=agent)
    path = collective_document_path("agent", agent)
    metadata = collective_landing_metadata("agent", agent)
    document = tmp_path / path
    document.parent.mkdir(parents=True)
    document.write_text("manual\n", encoding="utf-8")

    async def recover():
        shadow = SqliteDocumentShadowIndex(":memory:", tokenizer=WhitespaceTokenizer())
        with closing(shadow):
            watchdog = LocalWatchdog(
                shadow, str(tmp_path), scope, loop=asyncio.get_running_loop(), debounce_ms=1,
            )
            try:
                watchdog.schedule_sync(str(document))
                async with asyncio.timeout(5):
                    rows = shadow.list_units_by_md(scope, path)
                    while not rows:
                        await asyncio.sleep(0.01)
                        rows = shadow.list_units_by_md(scope, path)
                [recovered] = shadow.get_units(scope, [unit_id for unit_id, _ in rows])
                return recovered
            finally:
                watchdog.stop()

    recovered = asyncio.run(recover())
    assert metadata["collective_destination"] == "agent"
    assert metadata["memory_class"] == "agent_memory"
    assert class_from_md_path(path) == "agent_memory"
    assert metadata["shareable"] is True
    assert collective_destination_of({"md_filename": path}) == "agent"
    assert recovered.scope == scope
    assert recovered.content == "manual"
    assert all(recovered.system_metadata[key] == value for key, value in metadata.items())
    with pytest.raises(ValidationError, match="Invalid collective document coordinate"):
        collective_document_path("personal", agent)


def test_collective_project_diary_path_round_trip(tmp_path):
    path = "memory/team_memory/projects/P/daily_memory/2026-11-24.md"
    assert collective_document_target(path) == ("project", "P")
    assert class_from_md_path(path) == "daily_memory"
    assert collective_document_path("project", "P", "2026-11-24.md") == path
    assert is_shared_collective_diary(path) is True

    scope = Scope(org="local", user="developer", agent="main_agent")
    reminder = tmp_path / path
    reminder.parent.mkdir(parents=True)
    shadow = SqliteDocumentShadowIndex(":memory:", tokenizer=WhitespaceTokenizer())
    with closing(shadow):
        watchdog = LocalWatchdog(shadow, str(tmp_path), Scope())
        ids = {}
        for team in ("T", "U"):
            unit = MemoryUnit(
                id=str(uuid.uuid4()),
                scope=scope,
                segments=[Segment("shared diary body")],
                system_metadata={
                    "project": "P",
                    "team": team,
                    "group": "",
                    "collective_destination": "project",
                    "memory_class": "daily_memory",
                    "md_filename": path,
                    DIARY_BLOCK_ID_KEY: "",
                },
            )
            unit.system_metadata[DIARY_BLOCK_ID_KEY] = unit.id
            ids[team] = unit.id
            shadow.insert_units(scope, [unit])
            with reminder.open("a", encoding="utf8") as stream:
                stream.write(f"{diary_heading('# Event', unit.id)}\nshared diary body\n\n")

        # Unmarked lines are ignored without rewriting the shared file.
        with_manual = reminder.read_text(encoding="utf8") + "unmarked manual note\n"
        reminder.write_text(with_manual, encoding="utf8")
        assert watchdog._sync_one(path, deleted=False) is False
        assert reminder.read_text(encoding="utf8") == with_manual
        assert len(shadow.list_units_by_md(Scope(), path)) == 2

        # Marked block edit preserves team ownership and leaves identical sibling intact.
        reminder.write_text(
            with_manual.replace("shared diary body", "corrected event", 1),
            encoding="utf8",
        )
        assert watchdog._sync_one(path, deleted=False) is True
        by_id = {u.id: u for u in shadow.get_units(scope, [ids["T"], ids["U"]])}
        assert by_id[ids["T"]].content == "corrected event"
        assert by_id[ids["T"]].system_metadata["team"] == "T"
        assert by_id[ids["U"]].content == "shared diary body"
        assert watchdog.reconcile_all() == 0

        # Removing one marked block leaves the other team's block intact.
        kept = f"{diary_heading('# Event', ids['U'])}\nshared diary body\n\n"
        reminder.write_text(kept, encoding="utf8")
        assert watchdog._sync_one(path, deleted=False) is True
        assert [u.id for u in shadow.get_units(scope, [ids["T"], ids["U"]])] == [ids["U"]]

        # Deleting the file cleans active entries without repeating on subsequent reconciles.
        superseded = MemoryUnit(
            id=str(uuid.uuid4()),
            scope=scope,
            segments=[Segment("old version")],
            lifecycle=LifecycleState.SUPERSEDED,
            system_metadata={
                "project": "P",
                "team": "U",
                "group": "",
                "collective_destination": "project",
                "memory_class": "daily_memory",
                "md_filename": path,
            },
        )
        shadow.insert_units(scope, [superseded])
        reminder.unlink()
        assert watchdog.reconcile_all() == 1
        assert shadow.get_units(scope, [ids["U"]]) == []
        assert watchdog.reconcile_all() == 0


def test_diary_lines_preserves_hash_body_under_heading():
    uid = str(uuid.uuid4())
    raw = f"{diary_heading('# Title', uid)}\n#\nsecond line\n\nplain\n"
    entries = list(diary_lines(raw))
    assert entries == [
        (1, "#", diary_heading("# Title", uid), uid),
        (2, "second line", "", ""),
        (4, "plain", "", ""),
    ]


def test_local_markdown_store_replace_content_preserves_block_id(tmp_path):
    store = LocalMarkdownStore(root=str(tmp_path))
    scope = Scope(org="o", user="u")
    id1, id2 = str(uuid.uuid4()), str(uuid.uuid4())
    units = [
        MemoryUnit(
            id=uid,
            scope=scope,
            segments=[Segment("same line")],
            system_metadata={
                "collective_destination": "project",
                "project": "P",
                "memory_class": "daily_memory",
            },
        )
        for uid in (id1, id2)
    ]
    store.write(scope, units)
    path = units[0].system_metadata[MD_FILENAME_KEY]
    assert store.replace_content(
        scope, path, "same line", "edited line", new_title="Updated", block_id=id2,
    )
    text = (tmp_path / path).read_text(encoding="utf8")
    parsed = [(body, identifier) for _, body, _, identifier in diary_lines(text)]
    assert parsed == [("same line", id1), ("edited line", id2)]
    assert f"# Updated <!-- memory-unit:{id2} -->" in text


def test_composite_supersede_fallback_restores_collective_metadata():
    scope = Scope(org="o", user="u")
    shadow = SqliteDocumentShadowIndex(":memory:", tokenizer=WhitespaceTokenizer())
    with closing(shadow):
        rel_path = collective_document_path("team", "reviewers")
        old_full = [("h1", "old rule", 0), ("h2", "other rule", 1)]
        new_full = [("h3", "split first", 0), ("h4", "split second", 1), ("h5", "split third", 2)]
        new_ids = CompositeDomainStore._supersede_shadow_for_md(
            None, scope, rel_path, old_full, new_full, shadow,
        )
        units = shadow.get_units(scope, new_ids)
        assert len(units) == 3
        for unit in units:
            assert unit.system_metadata["collective_destination"] == "team"
            assert unit.system_metadata["team"] == "reviewers"
            assert unit.system_metadata["shareable"] is False


def test_profile_document_accepts_collective_user_profile_with_bound_context():
    scope = Scope(org="o", user="u")
    collective_profile = MemoryUnit(
        id="u1",
        scope=scope,
        segments=[Segment("prefer concise answers")],
        system_metadata={
            "collective_destination": "user_profile",
            "memory_class": "user_profile",
            "shareable": True,
            "project": "repo",
            "team": "reviewers",
            "group": "subgroup",
        },
    )
    assert profile_document.accepts_input(collective_profile) is True
    unshared = MemoryUnit(
        id="u2",
        scope=scope,
        segments=[Segment("private")],
        system_metadata={
            "collective_destination": "user_profile",
            "memory_class": "user_profile",
            "shareable": False,
            "project": "repo",
        },
    )
    assert profile_document.accepts_input(unshared) is False


def test_project_team_dedup_recall_filter_normalizes_none_shareable():
    candidate = MemoryUnit(
        id="d1",
        scope=Scope(org="o", user="u"),
        segments=[Segment("team convention")],
        system_metadata={
            "collective_destination": "team",
            "team": "reviewers",
            "memory_class": "team_memory",
            "shareable": None,
        },
    )
    expr = ProjectTeamDedup.recall_filter(candidate)
    assert FilterClause("system_metadata.collective.shareable", FilterOp.EQ, False) in expr.children
