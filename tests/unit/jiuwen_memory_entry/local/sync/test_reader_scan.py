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
        (CodexReader, {"session_turn"}, "sessions/rollout-a.jsonl", "sessions/rollout-b.jsonl"),
        (HermesReader, {"fact", "profile"}, "memories/MEMORY.md", "memories/USER.md"),
        (WorkBuddyReader, {"profile", "daily_log"}, "USER.md", "memory/b.md"),
        (WorkBuddyReader, {"daily_log"}, "memory/a.md", "memory/b.md"),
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
