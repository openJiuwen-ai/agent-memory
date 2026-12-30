"""Reader scans expose stable item ids and do not expose excluded role files."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from jiuwen_memory_entry.local.sync.access import MAX_READ_BYTES, SourceAccess
from jiuwen_memory_entry.local.sync.grant import new_grant
from jiuwen_memory_entry.local.sync.model import RangeKey
from jiuwen_memory_entry.local.sync.readers.codex import CodexReader
from jiuwen_memory_entry.local.sync.readers.hermes import HermesReader
from jiuwen_memory_entry.local.sync.readers.workbuddy import WorkBuddyReader

pytestmark = pytest.mark.unit

_HERMES_FILES = (
    ("memories", "MEMORY.md"),
    ("profiles/work/memories", "MEMORY.md"),
    ("profiles/work/memories", "USER.md"),
    ("profiles/life/memories", "USER.md"),
)
_MISSING = object()


def _access(root: Path, types: set[str]) -> SourceAccess:
    return SourceAccess(new_grant([str(root)], types=types, target_space="init"))


def _hermes_tree(tmp_path) -> Path:
    home = tmp_path / "hermes"
    for relative, name in _HERMES_FILES:
        path = home / relative / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"entry kept in {path.parent}\n", encoding="utf-8")
    return home


def test_codex_imports_v2_consolidated_memory_as_existing_facts(tmp_path):
    v2 = tmp_path / "memories_v2"
    summaries = v2 / "rollout_summaries"
    summaries.mkdir(parents=True)
    (summaries / "one.md").write_text("per-session material", encoding="utf-8")
    summary = v2 / "memory_summary.md"
    summary.write_text("# User preferences\n\n- Prefers numbered checklists.\n", encoding="utf-8")
    reader = CodexReader()
    access = _access(tmp_path, {"fact"})
    result = reader.scan(access, types=access.grant.types, since=None, limit=None)

    assert [item.text for item in result.items] == ["Prefers numbered checklists."]
    assert result.items[0].item_id.collection == "memories_v2/memory_summary.md"
    assert access.opened == [str(summary)]
    assert result.complete == {RangeKey(str(tmp_path), "fact"): True}
    assert [file.path for file in reader.discover(tmp_path, sessions=False)] == [summary]


def test_memory_item_id_survives_insertion_and_reorder(tmp_path):
    root = tmp_path / "hermes"
    memories = root / "memories"
    memories.mkdir(parents=True)
    (memories / "MEMORY.md").write_text("# A\nfact a\n\n# B\nfact b\n", encoding="utf-8")
    grant_types = {"fact"}
    first = HermesReader().scan(
        _access(root, grant_types), types=frozenset(grant_types), since=None, limit=None
    )
    ids = {item.item_id.inner for item in first.items}
    (memories / "MEMORY.md").write_text(
        "# NEW\nnew\n\n# B\nfact b\n\n# A\nfact a\n", encoding="utf-8"
    )
    second = HermesReader().scan(
        _access(root, grant_types), types=frozenset(grant_types), since=None, limit=None
    )
    assert ids <= {item.item_id.inner for item in second.items}


def test_hermes_reader_accepts_memories_dir_as_root(tmp_path):
    home = _hermes_tree(tmp_path)
    work = home / "profiles" / "work" / "memories"
    (work / "state.db").write_text("not a database", encoding="utf-8")
    types = {"fact", "profile", "session_turn"}
    for root, expected, kinds in (
        (work, {"work:MEMORY", "work:USER"}, {"fact", "profile"}),
        (home / "memories", {"default:MEMORY"}, {"fact"}),
    ):
        access = _access(root, types)
        result = HermesReader().scan(
            access, types=frozenset(types), since=None, limit=None
        )
        collections = {item.item_id.collection for item in result.items}
        assert collections == expected, (
            f"a memories root must only yield its own profile: {sorted(collections)}"
        )
        assert {item.root for item in result.items} == {str(root)}, (
            "items are attributed to the memories root itself"
        )
        assert set(result.complete) == {RangeKey(str(root), kind) for kind in kinds}, (
            f"only the files present were scanned, no session database: {result.complete}"
        )
        assert all(result.complete.values()), f"every file was read in full: {result.complete}"
        assert str(root / "state.db") not in access.opened, (
            "a memories root must never open a session database"
        )


def test_hermes_reader_scans_every_profile_from_home_root(tmp_path):
    home = _hermes_tree(tmp_path)
    with closing(sqlite3.connect(home / "state.db")) as database:
        database.execute(
            "CREATE TABLE messages (session_id TEXT, role TEXT, content TEXT, created_at REAL)"
        )
    types = {"fact", "profile", "session_turn"}
    access = _access(home, types)
    result = HermesReader().scan(
        access, types=frozenset(types), since=None, limit=None
    )
    collections = {item.item_id.collection for item in result.items}
    assert collections == {"default:MEMORY", "work:MEMORY", "work:USER", "life:USER"}, (
        f"a hand-granted Hermes home still covers the default and every profile: "
        f"{sorted(collections)}"
    )
    assert result.complete[RangeKey(str(home), "session_turn")] is True, (
        "a Hermes home root still reads its own session database"
    )
    assert str(home / "state.db") in access.opened, "sessions were not read from the home"


@pytest.mark.parametrize("time_column", ["timestamp", "created_at"])
def test_hermes_sessions_pair_messages_inside_the_authorized_database(tmp_path, time_column):
    home = _hermes_tree(tmp_path / "home #1")
    database = home / "profiles" / "work" / "state.db"
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute(
            "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, "
            f"content TEXT, {time_column} REAL, observed INTEGER DEFAULT 0)"
        )
        conn.executemany(
            "INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, "a", "user", "Question A", 1, 0),
                (2, "b", "user", "Question B", 2, 0),
                (3, "c", "assistant", "Orphan answer", 3, 0),
                (4, "a", "assistant", "Answer A", 4, 0),
                (5, "b", "tool", "Tool result", 5, 0),
                (6, "b", "assistant", "Answer B", 6, 0),
                (7, "a", "user", "Injected observation", 7, 1),
                (8, "c", "user", "Unanswered question", 8, 0),
            ],
        )
    types = {"session_turn"}
    access = _access(database, types)
    result = HermesReader().scan(access, types=frozenset(types), since=None, limit=None)
    assert access.opened == [str(database)]
    assert result.complete == {RangeKey(str(database), "session_turn"): True}
    assert [item.text for item in result.items] == [
        "user: Question A\nassistant: Answer A",
        "user: Question B\nassistant: Answer B",
    ]

    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("INSERT INTO messages VALUES (9,'b','assistant','Final answer B',9,0)")
    cutoff = datetime.fromtimestamp(5, UTC)
    updated = HermesReader().scan(
        _access(database, types), types=frozenset(types), since=cutoff, limit=1,
    )
    assert [item.text for item in updated.items] == ["user: Question B\nassistant: Final answer B"]
    assert updated.items[0].item_id == result.items[1].item_id
    assert updated.items[0].occurred_at == datetime.fromtimestamp(9, UTC)
    assert not updated.complete[RangeKey(str(database), "session_turn")]


def test_hermes_unsupported_session_database_is_an_incomplete_scan(tmp_path):
    database = tmp_path / "state.db"
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("CREATE TABLE messages (role TEXT, content TEXT, timestamp REAL)")
    types = {"session_turn"}
    result = HermesReader().scan(_access(database, types), types=types, since=None, limit=None)
    assert not result.items
    assert result.complete == {RangeKey(str(database), "session_turn"): False}
    assert len(result.skipped) == 1


def test_profile_detection_ignores_ancestor_named_profiles(tmp_path):
    root = tmp_path / "profiles" / "x" / ".hermes" / "memories"
    root.mkdir(parents=True)
    (root / "MEMORY.md").write_text("# A\nfact a\n", encoding="utf-8")
    types = {"fact"}
    result = HermesReader().scan(
        _access(root, types), types=frozenset(types), since=None, limit=None
    )
    collections = {item.item_id.collection for item in result.items}
    assert collections == {"default:MEMORY"}, (
        f"an ancestor directory named profiles must not pick a profile: {collections}"
    )


def test_workbuddy_ignores_empty_profile_boilerplate_and_imports_local_facts(tmp_path):
    (tmp_path / "USER.md").write_text(
        '---\nsummary: "User profile record"\nread_when:\n  - Bootstrapping a workspace manually\n'
        "---\n# USER.md - About Your Human\n\n"
        "_Learn about the person you're helping. Update this as you go._\n\n"
        "- **Name:**\n- **What to call them:**\n- **Occupation:**\n- **Pronouns:** _(optional)_\n"
        "- **City:**\n- **Notes:**\n\n## Context\n\n"
        "_(What do they care about? What projects are they working on? What annoys them? "
        "What makes them laugh? Build this over time.)_\n\n---\n\n"
        "The more you know, the better you can help. But remember - you're learning about "
        "a person, not building a dossier. Respect the difference.\n",
        encoding="utf-8",
    )
    (tmp_path / "MEMORY.md").write_text(
        "# 用户长期记忆\n\n- 用户最喜欢的小动物是猫咪。\n"
        "<agent-memory-context>\n- recalled\n</agent-memory-context>\n",
        encoding="utf-8",
    )
    directory = tmp_path / "memory"
    directory.mkdir()
    cache = directory / "demo_memory.md"
    cache.write_text(
        "# User Memory Profile\n> Last updated: today\n> Version: 0\n\n## Memory Block\n\n"
        '\n\n---\n\n<!-- RAW_JSON_START\n{"uid":"demo","memoryBlock":""}\nRAW_JSON_END -->',
        encoding="utf-8",
    )
    types = {"profile", "fact", "daily_log"}
    reader = WorkBuddyReader()
    result = reader.scan(_access(tmp_path, types), types=types, since=None, limit=None)
    expected = [("fact", "用户最喜欢的小动物是猫咪。")]
    assert [(item.kind, item.text) for item in result.items] == expected
    assert result.complete[RangeKey(str(tmp_path), "profile")] and not result.skipped
    files = reader.discover(tmp_path, sessions=False)
    assert [(item.kind, item.text) for file in files for item in reader.read(file)] == expected


def test_workbuddy_profile_fields_and_cache_are_not_logs(tmp_path):
    user = tmp_path / "USER.md"
    user.write_text(
        "# USER.md - About Your Human\n- **Name:** An\n- **Notes:**\n## Context\n"
        "Prefers Python.\n", encoding="utf-8",
    )
    directory = tmp_path / "memory" / "platform" / "personal"
    directory.mkdir(parents=True)
    cache = directory / "demo_memory.md"
    cache.write_text(
        "# User Memory Profile\n> Version: 1\n\n## Memory Block\n\n- 喜欢短句。\n- 喜欢表格。\n"
        '\n---\n\n<!-- RAW_JSON_START\n{"uid":"demo","memoryBlock":"private"}',
        encoding="utf-8",
    )
    log = tmp_path / "memory" / "2026-12-14.md"
    log.write_text("已完成导入验证。", encoding="utf-8")
    reader = WorkBuddyReader()
    access = _access(tmp_path, {"daily_log"})
    logs = reader.scan(access, types=access.grant.types, since=None, limit=None)
    assert access.opened == [str(log)]
    assert [(i.text, i.occurred_at) for i in logs.items] == [
        ("已完成导入验证。", datetime(2026, 12, 14))
    ]
    access = _access(tmp_path, {"profile"})
    profiles = reader.scan(access, types=access.grant.types, since=None, limit=None)
    assert access.opened == [str(user), str(cache)]
    assert profiles.complete[RangeKey(str(tmp_path), "profile")] and not profiles.skipped
    assert [i.text for i in profiles.items] == [
        "Name: An", "Context\nPrefers Python.", "喜欢短句。", "喜欢表格。",
    ]


@pytest.mark.parametrize(
    "body",
    [
        "## Unknown Block\n- private\n<!-- RAW_JSON_START\n{}",
        "## Memory Block\n- private\nRAW_JSON_START\n{}",
    ],
)
def test_workbuddy_unrecognized_archive_marks_only_profile_incomplete(tmp_path, body):
    directory = tmp_path / "memory"
    directory.mkdir()
    cache = directory / "demo_memory.md"
    cache.write_text(f"# User Memory Profile\n{body}", encoding="utf-8")
    (directory / "USER.md").write_text("Valid profile", encoding="utf-8")
    (directory / "MEMORY.md").write_text("Valid fact", encoding="utf-8")
    access = _access(tmp_path, {"fact", "profile"})
    reader = WorkBuddyReader()
    result = reader.scan(access, types=access.grant.types, since=None, limit=None)
    assert {item.text for item in result.items} == {"Valid profile", "Valid fact"}
    assert result.complete == {
        RangeKey(str(tmp_path), "profile"): False,
        RangeKey(str(tmp_path), "fact"): True,
    }
    assert result.skipped == [(str(cache), "unrecognized WorkBuddy profile archive")]
    source = next(file for file in reader.discover(tmp_path, sessions=False) if file.path == cache)
    assert not list(reader.read(source))


@pytest.mark.parametrize("types", [{"fact", "profile", "daily_log"}, {"daily_log"}])
def test_workbuddy_unreadable_home_does_not_block_project(tmp_path, monkeypatch, types):
    home = tmp_path / ".workbuddy"
    home.mkdir()
    (home / "MEMORY.md").write_text("No account fallback", encoding="utf-8")
    project = tmp_path / "project" / ".workbuddy" / "memory"
    project.mkdir(parents=True)
    (project / "2026-12-14.md").write_text("Project entry", encoding="utf-8")
    grant = new_grant([str(home), str(project)], types=types, target_space="init")
    iterdir = Path.iterdir

    def deny_home(path):
        if path == home:
            raise PermissionError("access denied")
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", deny_home)
    result = WorkBuddyReader().scan(SourceAccess(grant), types=types, since=None, limit=None)
    assert [item.text for item in result.items] == ["Project entry"]
    expected = {RangeKey(str(home), kind): False for kind in types}
    expected[RangeKey(str(project), "daily_log")] = True
    assert result.complete == expected
    assert result.skipped == [(str(home), "WorkBuddy account directory unreadable")]


@pytest.mark.parametrize("edition", [".workbuddy", ".codebuddy"])
def test_workbuddy_project_memory_is_fact_and_respects_limits(tmp_path, edition):
    root = tmp_path / edition / "memory"
    root.mkdir(parents=True)
    memory = root / "MEMORY.md"
    memory.write_text("- first\n- second", encoding="utf-8")
    (root / "2026-12-14.md").write_text("log", encoding="utf-8")
    access = _access(root, {"fact"})
    result = WorkBuddyReader().scan(access, types=access.grant.types, since=None, limit=1)
    assert access.opened == [str(memory)]
    assert [(i.kind, i.text) for i in result.items] == [("fact", "first")]
    assert result.complete == {RangeKey(str(root), "fact"): False}


def test_workbuddy_personal_files_take_precedence_per_file(tmp_path):
    account = tmp_path / "user-test-123-personal"
    account.mkdir()
    (account / "MEMORY.md").write_text("- personal fact", encoding="utf-8")
    (account / "BOOTSTRAP.md").write_text("do not import", encoding="utf-8")
    (tmp_path / "MEMORY.md").write_text("stale copy", encoding="utf-8")
    (tmp_path / "USER.md").write_text("legacy profile", encoding="utf-8")
    (tmp_path / "memory").mkdir()
    for uid in ("test-123", "test-123_other"):
        (tmp_path / "memory" / f"{uid}_memory.md").write_text(
            f"# User Memory Profile\n## Memory Block\n\n{uid}\n\n---", encoding="utf-8",
        )
    access = _access(tmp_path, {"fact", "profile", "daily_log"})
    result = WorkBuddyReader().scan(access, types=access.grant.types, since=None, limit=None)
    assert [(item.kind, item.text) for item in result.items] == [
        ("fact", "personal fact"), ("profile", "legacy profile"), ("profile", "test-123"),
    ]
    assert result.items[0].item_id.collection == "user-test-123-personal/MEMORY.md"
    assert len(access.opened) == 3


def test_workbuddy_does_not_mix_multiple_personal_accounts(tmp_path):
    (tmp_path / "memory").mkdir()
    for uid in ("a", "b"):
        account = tmp_path / f"user-{uid}-personal"
        account.mkdir()
        (account / "MEMORY.md").write_text(uid, encoding="utf-8")
        (tmp_path / "memory" / f"{uid}_memory.md").write_text(
            f"## Memory Block\n\n{uid}", encoding="utf-8",
        )
    access = _access(tmp_path, {"fact", "profile"})
    result = WorkBuddyReader().scan(access, types=access.grant.types, since=None, limit=None)
    assert not result.items and not access.opened
    assert result.skipped and result.complete and not any(result.complete.values())
    access = _access(tmp_path / "user-a-personal", {"fact"})
    selected = WorkBuddyReader().scan(access, types=access.grant.types, since=None, limit=None)
    assert [item.text for item in selected.items] == ["a"]


def test_workbuddy_log_uses_file_mtime_for_aware_since_and_keeps_invalid_date(tmp_path):
    directory = tmp_path / "memory"
    directory.mkdir()
    log = directory / "2026-02-30.md"
    log.write_text("still useful", encoding="utf-8")
    access = _access(tmp_path, {"daily_log"})
    reader = WorkBuddyReader()
    modified = datetime.fromtimestamp(log.stat().st_mtime, tz=UTC)
    result = reader.scan(access, types=access.grant.types, since=modified, limit=None)
    assert [(item.text, item.occurred_at) for item in result.items] == [("still useful", None)]
    later = datetime(2100, 1, 1, tzinfo=UTC)
    result = reader.scan(access, types=access.grant.types, since=later, limit=None)
    assert not result.items and not result.complete[RangeKey(str(tmp_path), "daily_log")]


def test_workbuddy_user_and_daily_same_text_are_distinct(tmp_path):
    root = tmp_path / "wb"
    (root / ".workbuddy" / "memory").mkdir(parents=True)
    (root / "USER.md").write_text("same fact", encoding="utf-8")
    (root / ".workbuddy" / "memory" / "2026-11-20.md").write_text(
        "same fact", encoding="utf-8"
    )
    (root / "SOUL.md").write_text("role", encoding="utf-8")
    types = {"profile", "daily_log"}
    result = WorkBuddyReader().scan(
        _access(root, types), types=frozenset(types), since=None, limit=None
    )
    assert len(result.items) == 2
    assert str(result.items[0].item_id).split("|")[0] != str(result.items[1].item_id).split("|")[0]
    assert all("SOUL" not in str(item.item_id) for item in result.items)


@pytest.mark.parametrize(
    ("reader", "types", "large_name", "small_name"),
    [
        (CodexReader, {"fact"}, "memories/a.md", "memories/b.md"),
        (HermesReader, {"fact", "profile"}, "memories/MEMORY.md", "memories/USER.md"),
        (WorkBuddyReader, {"profile", "daily_log"}, "USER.md", "memory/b.md"),
        (WorkBuddyReader, {"daily_log"}, "memory/a.md", "memory/b.md"),
        (WorkBuddyReader, {"fact"}, "MEMORY.md", "memory/MEMORY.md"),
    ],
)
def test_strict_reader_skips_only_oversize_file(tmp_path, reader, types, large_name, small_name):
    large = tmp_path / large_name
    large.parent.mkdir(parents=True, exist_ok=True)
    large.write_bytes(b"x" * (MAX_READ_BYTES + 1))
    small = tmp_path / small_name
    small.parent.mkdir(parents=True, exist_ok=True)
    if small.suffix == ".jsonl":
        messages = (
            ("user", "input_text", "short conversation"),
            ("assistant", "output_text", "answer"),
        )
        events = [
            {
                "type": "response_item",
                "payload": {
                    "type": "message", "role": role,
                    "content": [{"type": part, "text": text}],
                },
            }
            for role, part, text in messages
        ]
        small.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
        expected = "user: short conversation\nassistant: answer"
    else:
        expected = "short memory"
        small.write_text(expected, encoding="utf-8")

    grant = new_grant([str(tmp_path)], types=types, target_space="init")
    access = SourceAccess(grant, skip_truncated=True)
    result = reader().scan(access, types=grant.types, since=None, limit=None)
    assert [item.text for item in result.items] == [expected]
    assert result.skipped == [(str(large), "file exceeds 2 MiB")]
    assert str(small) in access.opened and str(large) not in access.opened
    assert not all(result.complete.values())


@pytest.mark.parametrize(
    ("reader", "types", "selected", "unselected"),
    [
        (HermesReader, {"fact"}, "memories/MEMORY.md", "memories/USER.md"),
        (HermesReader, {"profile"}, "memories/USER.md", "memories/MEMORY.md"),
        (WorkBuddyReader, {"profile"}, "USER.md", "memory/daily.md"),
        (WorkBuddyReader, {"daily_log"}, "memory/daily.md", "USER.md"),
        (WorkBuddyReader, {"fact"}, "MEMORY.md", "memory/demo_memory.md"),
        (WorkBuddyReader, {"daily_log"}, "memory/daily.md", "MEMORY.md"),
    ],
)
def test_unselected_memory_file_never_affects_scan(tmp_path, reader, types, selected, unselected):
    path = tmp_path / selected
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("selected memory", encoding="utf-8")
    access = _access(tmp_path, types)
    before = reader().scan(access, types=types, since=None, limit=None)

    other = tmp_path / unselected
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text("unselected memory", encoding="utf-8")
    access = _access(tmp_path, types)
    after = reader().scan(access, types=types, since=None, limit=None)

    assert after == before
    assert not after.skipped
    assert access.opened == [str(path)]


def _rollout_text() -> str:
    events = [
        {"type": "response_item", "payload": {
            "type": "message", "role": "user",
            "content": [{"type": "input_text", "text": "hi"}],
        }},
        {"type": "response_item", "payload": {
            "type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": "hello"}],
        }},
    ]
    return "\n".join(json.dumps(event) for event in events)


def _codex_event(role: str, text: str, timestamp=_MISSING) -> dict:
    event = {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": role,
            "content": [
                {"type": "input_text" if role == "user" else "output_text", "text": text}
            ],
        },
    }
    if timestamp is not _MISSING:
        event["timestamp"] = timestamp
    return event


def test_codex_rollout_streams_files_larger_than_the_read_limit(tmp_path):
    codex = tmp_path / "codex"
    session = codex / "sessions" / "rollout-large.jsonl"
    session.parent.mkdir(parents=True)
    answer = "a" * 6000
    turns = 420
    with session.open("w", encoding="utf-8") as stream:
        for index in range(turns):
            stream.write(json.dumps(_codex_event("user", f"question {index}")) + "\n")
            stream.write(json.dumps(_codex_event("assistant", answer)) + "\n")
    assert session.stat().st_size > MAX_READ_BYTES

    access = _access(codex, {"session_turn"})
    result = CodexReader().scan(
        access, types=frozenset({"session_turn"}), since=None, limit=None,
    )
    assert len(result.items) == turns
    assert result.items[0].item_id.inner == "turn:0"
    assert result.items[-1].item_id.inner == f"turn:{turns - 1}"
    assert not result.skipped and not access.truncated
    assert all(result.complete.values())
    assert access.opened == [str(session)]


def test_codex_rollout_stops_file_at_an_oversized_event(tmp_path):
    codex = tmp_path / "codex"
    session = codex / "sessions" / "rollout-oversized-event.jsonl"
    session.parent.mkdir(parents=True)
    oversized = {
        "type": "response_item",
        "payload": {
            "type": "function_call_output", "call_id": "large",
            "output": "x" * (16 * 1024 * 1024 + 1),
        },
    }
    events = [
        _codex_event("user", "question before"),
        _codex_event("assistant", "answer before"),
        oversized,
        _codex_event("user", "question after the large event"),
        _codex_event("assistant", "answer after the large event"),
    ]
    with session.open("w", encoding="utf-8") as stream:
        for event in events:
            stream.write(json.dumps(event) + "\n")

    access = _access(codex, {"session_turn"})
    result = CodexReader().scan(
        access, types=frozenset({"session_turn"}), since=None, limit=None,
    )
    assert [item.text for item in result.items] == [
        "user: question before\nassistant: answer before",
    ]
    assert result.skipped == [(str(session), "session event exceeds 16 MiB")]
    assert access.truncated == [str(session)]
    assert not all(result.complete.values())


@pytest.mark.parametrize("oversized_role", ["user", "assistant"])
def test_codex_rollout_oversized_message_does_not_pair_across_gap(tmp_path, oversized_role):
    codex = tmp_path / "codex"
    session = codex / "sessions" / "rollout-gap.jsonl"
    session.parent.mkdir(parents=True)
    events = [
        _codex_event("user", "question A"),
        _codex_event(oversized_role, "x" * (16 * 1024 * 1024 + 1)),
        _codex_event("assistant", "answer after skipped event"),
        _codex_event("user", "question C"),
        _codex_event("assistant", "answer C"),
    ]
    with session.open("w", encoding="utf-8") as stream:
        for event in events:
            stream.write(json.dumps(event) + "\n")

    result = CodexReader().scan(
        _access(codex, {"session_turn"}), types=frozenset({"session_turn"}),
        since=None, limit=None,
    )
    assert result.items == []
    assert result.skipped == [(str(session), "session event exceeds 16 MiB")]
    assert not all(result.complete.values())


def test_codex_rollout_continues_other_files_after_oversized_event(tmp_path):
    root = tmp_path / "codex"
    directory = root / "sessions"
    directory.mkdir(parents=True)
    large = directory / "rollout-a.jsonl"
    large.write_text(json.dumps(_codex_event("user", "x" * (16 * 1024 * 1024 + 1))),
                     encoding="utf-8")
    other = directory / "rollout-b.jsonl"
    other.write_text("\n".join(map(json.dumps, [
        _codex_event("user", "question"), _codex_event("assistant", "answer"),
    ])), encoding="utf-8")
    access = _access(root, {"session_turn"})
    result = CodexReader().scan(access, types=access.grant.types, since=None, limit=None)
    assert [item.text for item in result.items] == ["user: question\nassistant: answer"]
    assert result.items[0].item_id.collection == other.name
    assert access.truncated == [str(large)]


def test_codex_read_and_scan_preserve_their_source_identifiers(tmp_path):
    codex = tmp_path / "codex"
    session = codex / "sessions" / "rollout-identifiers.jsonl"
    session.parent.mkdir(parents=True)
    events = []
    for index in range(2):
        events.extend((_codex_event("user", f"question {index}"),
                       _codex_event("assistant", f"answer {index}")))
    session.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
    reader = CodexReader()
    source = next(iter(reader.discover(codex, sessions=True)))
    read = list(reader.read(source))
    scanned = reader.scan(
        _access(codex, {"session_turn"}), types=frozenset({"session_turn"}),
        since=None, limit=None,
    ).items
    assert [(item.text, item.occurred_at) for item in read] == [
        (item.text, item.occurred_at) for item in scanned
    ]
    assert [item.source_key for item in read] == [
        f"codex:{session.name}#turn:{index}" for index in range(2)
    ]
    assert [item.source_key for item in scanned] == [
        f"session_turn|{session.name}|turn:{index}" for index in range(2)
    ]


def _codex_turn_results(
    tmp_path, user_timestamp=_MISSING, assistant_timestamp=_MISSING,
) -> tuple[list, list]:
    codex = tmp_path / "codex"
    session = codex / "sessions" / "rollout-x.jsonl"
    session.parent.mkdir(parents=True)
    events = [
        _codex_event("user", "question", user_timestamp),
        _codex_event("assistant", "answer", assistant_timestamp),
    ]
    session.write_text("\n".join(json.dumps(event) for event in events), encoding="utf-8")
    scanned = CodexReader().scan(
        _access(codex, {"session_turn"}), types=frozenset({"session_turn"}),
        since=None, limit=None,
    )
    source = next(iter(CodexReader.discover(codex, sessions=True)))
    read = list(CodexReader().read(source))
    assert [(item.text, item.occurred_at) for item in scanned.items] == [
        (item.text, item.occurred_at) for item in read
    ]
    return scanned.items, read


@pytest.mark.parametrize(
    ("timestamp", "occurred"),
    [
        ("2026-01-01T19:04:09Z", datetime(2026, 1, 1, 19, 4, 9, tzinfo=UTC)),
        (
            "2026-01-02T03:04:09+08:00",
            datetime.fromisoformat("2026-01-02T03:04:09+08:00"),
        ),
    ],
)
def test_codex_session_turn_keeps_its_original_message_time(tmp_path, timestamp, occurred):
    scanned, read = _codex_turn_results(
        tmp_path,
        user_timestamp="2025-12-31T00:00:00+08:00",
        assistant_timestamp=timestamp,
    )

    assert scanned[0].occurred_at == occurred
    assert read[0].occurred_at == occurred
    assert scanned[0].occurred_at.utcoffset() == occurred.utcoffset()


@pytest.mark.parametrize(
    ("user_timestamp", "assistant_timestamp"),
    [
        ("2026-01-02T03:04:06", "2026-01-02"),
        ("2026-01-02", "2026-01-02T03:04:09"),
        ("2026-01-02T03:04:06", "2026-01-02T03:04:09"),
    ],
)
def test_codex_rollout_ignores_naive_timestamps_and_keeps_turn(
    tmp_path, user_timestamp, assistant_timestamp,
):
    scanned, read = _codex_turn_results(tmp_path, user_timestamp, assistant_timestamp)

    assert [item.text for item in scanned] == ["user: question\nassistant: answer"]
    assert [item.occurred_at for item in scanned] == [None]
    assert [item.occurred_at for item in read] == [None]


@pytest.mark.parametrize(
    "assistant_timestamp",
    [_MISSING, None, 123, "not-a-time", "2026-01-02T03:04:09", "2026-01-02"],
)
def test_codex_rollout_falls_back_to_user_time(tmp_path, assistant_timestamp):
    occurred = datetime.fromisoformat("2026-01-02T03:04:06+08:00")
    scanned, read = _codex_turn_results(
        tmp_path,
        user_timestamp=occurred.isoformat(),
        assistant_timestamp=assistant_timestamp,
    )

    assert [item.occurred_at for item in scanned] == [occurred]
    assert [item.occurred_at for item in read] == [occurred]


def test_codex_aware_assistant_time_wins_when_user_time_is_invalid(tmp_path):
    occurred = datetime.fromisoformat("2026-01-02T03:04:09+08:00")
    scanned, read = _codex_turn_results(
        tmp_path,
        user_timestamp="2026-01-02T03:04:06",
        assistant_timestamp=occurred.isoformat(),
    )

    assert [item.occurred_at for item in scanned] == [occurred]
    assert [item.occurred_at for item in read] == [occurred]


def test_codex_rollout_without_valid_time_keeps_turn(tmp_path):
    scanned, read = _codex_turn_results(
        tmp_path,
        user_timestamp="2026-01-02",
        assistant_timestamp=123,
    )

    assert [item.text for item in scanned] == ["user: question\nassistant: answer"]
    assert scanned[0].occurred_at is None
    assert read[0].occurred_at is None


@pytest.mark.parametrize("since_text", ["2026-01-01T00:00:00Z", "2026-01-01T00:00:00+08:00"])
def test_aware_since_is_accepted_by_read_and_scan(tmp_path, since_text):
    """Issue #380: 带时区的 --since 不应把增量扫描打成 TypeError 失败。"""
    cutoff = datetime.fromisoformat(since_text)
    codex = tmp_path / "codex"
    (codex / "sessions").mkdir(parents=True)
    (codex / "sessions" / "rollout-x.jsonl").write_text(_rollout_text(), encoding="utf-8")
    reader = CodexReader()
    source = next(iter(reader.discover(codex, sessions=True)))
    assert len(list(reader.read(source, since=cutoff))) == 1
    scanned = reader.scan(
        _access(codex, {"session_turn"}), types=frozenset({"session_turn"}),
        since=cutoff, limit=None,
    )
    assert [item.kind for item in scanned.items] == ["session_turn"]

    workbuddy = tmp_path / "workbuddy"
    daily = workbuddy / "memory" / "2026-01-02.md"
    daily.parent.mkdir(parents=True)
    daily.write_text("daily note", encoding="utf-8")
    workbuddy_scan = WorkBuddyReader().scan(
        _access(workbuddy, {"daily_log"}), types=frozenset({"daily_log"}),
        since=cutoff, limit=None,
    )
    assert [item.text for item in workbuddy_scan.items] == ["daily note"]

    hermes = _hermes_tree(tmp_path)
    hermes_scan = HermesReader().scan(
        _access(hermes, {"fact"}), types=frozenset({"fact"}), since=cutoff, limit=None,
    )
    assert hermes_scan.items and all(
        str(hermes) in item.text for item in hermes_scan.items
    ), "带时区的 since 不应让已授权目录里的记忆文件整体丢失"


def _set_mtime(path: Path, moment: datetime) -> None:
    stamp = moment.timestamp()
    os.utime(path, (stamp, stamp))


@pytest.mark.parametrize("since_text", ["2026-01-01T00:00:00Z", "2026-01-01T00:00:00+08:00"])
def test_scan_cutoff_holds_on_both_sides_of_the_file_mtime(tmp_path, since_text):
    """--since 的截止点按真实时刻判定：截止前 1 秒丢弃、截止后 1 秒纳入。"""
    cutoff = datetime.fromisoformat(since_text)
    root = tmp_path / "workbuddy"
    stale = root / "memory" / "2025-12-31.md"
    fresh = root / "memory" / "2026-01-02.md"
    stale.parent.mkdir(parents=True)
    stale.write_text("stale note", encoding="utf-8")
    fresh.write_text("fresh note", encoding="utf-8")
    _set_mtime(stale, cutoff - timedelta(seconds=1))
    _set_mtime(fresh, cutoff + timedelta(seconds=1))

    result = WorkBuddyReader().scan(
        _access(root, {"daily_log"}), types=frozenset({"daily_log"}), since=cutoff, limit=None,
    )
    assert [item.text for item in result.items] == ["fresh note"]
    assert not result.complete[RangeKey(str(root), "daily_log")], (
        "被 --since 过滤的范围不算完整扫描，判删必须跳过"
    )


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="switching TZ needs time.tzset")
def test_dst_fallback_file_after_the_cutoff_is_not_dropped(tmp_path):
    """夏令时回拨：墙钟 01:15 EST 比截止 01:45 EDT 晚 30 分钟，按墙钟比较会被误过滤。"""
    previous = os.environ.get("TZ")
    os.environ["TZ"] = "America/New_York"
    time.tzset()
    try:
        cutoff = datetime.fromisoformat("2026-11-01T01:45:00-04:00")
        later = datetime.fromisoformat("2026-11-01T01:15:00-05:00")
        assert cutoff < later, "回拨后的墙钟 01:15 实际晚于 01:45"
        root = tmp_path / "workbuddy"
        path = root / "memory" / "2026-11-01.md"
        path.parent.mkdir(parents=True)
        path.write_text("after the cutoff", encoding="utf-8")
        _set_mtime(path, later)

        result = WorkBuddyReader().scan(
            _access(root, {"daily_log"}), types=frozenset({"daily_log"}),
            since=cutoff, limit=None,
        )
        assert [item.text for item in result.items] == ["after the cutoff"]
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()


def test_codex_stage1_fact_keeps_the_source_offset_in_occurred_at(tmp_path):
    """occurred_at 保留源端偏移：同一记录不因导入机器的时区得到不同消息时间。"""
    database = tmp_path / "memories_1.sqlite"
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute(
            "CREATE TABLE stage1_outputs "
            "(thread_id TEXT, source_updated_at TEXT, raw_memory TEXT)"
        )
        conn.execute(
            "INSERT INTO stage1_outputs VALUES "
            "('t1', '2026-01-02T03:04:05+08:00', 'fact one')"
        )
    occurred = datetime.fromisoformat("2026-01-02T03:04:05+08:00")

    kept = CodexReader().scan(
        _access(tmp_path, {"fact"}), types=frozenset({"fact"}), since=None, limit=None,
    )
    assert [item.text for item in kept.items] == ["fact one"]
    assert kept.items[0].occurred_at == occurred
    assert kept.items[0].occurred_at.utcoffset() == occurred.utcoffset(), (
        "带偏移的源端时间不能被折算成本地 naive 时间"
    )

    inside = CodexReader().scan(
        _access(tmp_path, {"fact"}), types=frozenset({"fact"}),
        since=occurred - timedelta(seconds=1), limit=None,
    )
    assert [item.text for item in inside.items] == ["fact one"]

    after = CodexReader().scan(
        _access(tmp_path, {"fact"}), types=frozenset({"fact"}),
        since=occurred + timedelta(seconds=1), limit=None,
    )
    assert not after.items, "截止时间晚于该条时不应再导入"
    assert not after.complete[RangeKey(str(tmp_path), "fact")]


def test_naive_since_before_1970_still_scans(tmp_path):
    """Windows 上 datetime.timestamp() 对 1970 前的 naive 时间抛 OSError：--since 1960-01-01
    这类无时区输入不能因此让整个扫描失败（文件按本地墙钟比较即可）。
    """
    since = datetime(1960, 1, 1)

    root = tmp_path / "workbuddy"
    daily = root / "memory" / "2026-01-02.md"
    daily.parent.mkdir(parents=True)
    daily.write_text("old enough", encoding="utf-8")
    scanned = WorkBuddyReader().scan(
        _access(root, {"daily_log"}), types=frozenset({"daily_log"}), since=since, limit=None,
    )
    assert [item.text for item in scanned.items] == ["old enough"]

    codex = tmp_path / "codex"
    (codex / "sessions").mkdir(parents=True)
    (codex / "sessions" / "rollout-x.jsonl").write_text(_rollout_text(), encoding="utf-8")
    reader = CodexReader()
    source = next(iter(reader.discover(codex, sessions=True)))
    assert len(list(reader.read(source, since=since))) == 1


def test_naive_since_keeps_the_local_wall_clock_cutoff(tmp_path):
    """无时区 --since 沿用本地墙钟语义：截止前 1 秒丢弃、截止后 1 秒纳入。"""
    cutoff = datetime(2026, 1, 1, 12, 0)
    root = tmp_path / "workbuddy"
    stale = root / "memory" / "2026-01-01.md"
    fresh = root / "memory" / "2026-01-02.md"
    stale.parent.mkdir(parents=True)
    stale.write_text("stale note", encoding="utf-8")
    fresh.write_text("fresh note", encoding="utf-8")
    _set_mtime(stale, cutoff - timedelta(seconds=1))
    _set_mtime(fresh, cutoff + timedelta(seconds=1))

    result = WorkBuddyReader().scan(
        _access(root, {"daily_log"}), types=frozenset({"daily_log"}), since=cutoff, limit=None,
    )
    assert [item.text for item in result.items] == ["fresh note"]
