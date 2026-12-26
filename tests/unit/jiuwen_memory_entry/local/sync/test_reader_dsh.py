"""DSH session identity comes from the file and the turn inside it (F17 D15)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
import zstandard

from jiuwen_memory_entry.local.sync.access import MAX_READ_BYTES, SourceAccess
from jiuwen_memory_entry.local.sync.grant import new_grant
from jiuwen_memory_entry.local.sync.model import RangeKey
from jiuwen_memory_entry.local.sync.readers import dsh
from jiuwen_memory_entry.local.sync.readers.dsh import DshReader

pytestmark = pytest.mark.unit


def _path(root, name: str):
    path = root / "sessions" / "proj" / f"session-{name}" / "session.v4.jsonl.zstd"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _session(root, name: str, turns: int):
    lines: list[str] = []
    for index in range(turns):
        lines.append(
            json.dumps(
                {"type": "user/message", "payload": {"text": f"q{index}", "source": "user"}}
            )
        )
        lines.append(json.dumps({"type": "assistant/message", "payload": {"text": f"a{index}"}}))
        lines.append(json.dumps({"type": "turn/end"}))
    _path(root, name).write_bytes(zstandard.ZstdCompressor().compress("\n".join(lines).encode()))


def _scan(root, *, skip_truncated=False):
    grant = new_grant([str(root)], types={"session_turn"}, target_space="space")
    return DshReader().scan(
        SourceAccess(grant, skip_truncated=skip_truncated),
        types={"session_turn"}, since=None, limit=None,
    )


def _write_events(root, name: str, events: list[dict]) -> None:
    _path(root, name).write_bytes(zstandard.ZstdCompressor().compress("\n".join(
        json.dumps(event) for event in events
    ).encode()))


def test_two_sessions_keep_separate_identity(tmp_path):
    _session(tmp_path, "s1", 2)
    _session(tmp_path, "s2", 1)
    ids = [str(item.item_id) for item in _scan(tmp_path).items]
    assert ids == [
        "session_turn|sessions/proj/session-s1/session.v4.jsonl.zstd|turn:0",
        "session_turn|sessions/proj/session-s1/session.v4.jsonl.zstd|turn:1",
        "session_turn|sessions/proj/session-s2/session.v4.jsonl.zstd|turn:0",
    ]


def test_dsh_session_turns_keep_original_message_time(tmp_path):
    first = datetime(2026, 1, 2, 5, 6, 7, tzinfo=UTC)
    start_ms = int(first.timestamp() * 1000)
    events = [
        {"type": "user/message", "time": start_ms, "data": {
            "text": "first question", "source": "user",
        }},
        {"type": "assistant/message", "time": start_ms + 1000, "data": {
            "text": "first answer",
        }},
        {"type": "turn/end"},
        {"type": "user/message", "time": start_ms + 4000, "data": {
            "text": "third question", "source": "user",
        }},
        {"type": "assistant/message", "time": start_ms + 5000, "data": {
            "text": "third answer",
        }},
        {"type": "turn/end"},
    ]
    path = _path(tmp_path, "timed")
    path.write_bytes(zstandard.ZstdCompressor().compress("\n".join(
        json.dumps(event) for event in events
    ).encode()))

    result = _scan(tmp_path)
    source, = DshReader.discover(tmp_path, sessions=True)

    assert [item.occurred_at for item in result.items] == [
        first + timedelta(seconds=1),
        first + timedelta(seconds=5),
    ]
    assert [item.occurred_at for item in DshReader.read(source)] == [
        first + timedelta(seconds=1),
        first + timedelta(seconds=5),
    ]


def test_dsh_empty_final_does_not_replace_answer_time(tmp_path):
    first = datetime(2026, 1, 2, 5, 6, 7, tzinfo=UTC)
    start_ms = int(first.timestamp() * 1000)
    _write_events(tmp_path, "empty-final", [
        {"type": "user/message", "time": start_ms, "data": {
            "text": "question", "source": "user",
        }},
        {"type": "assistant/message", "time": start_ms + 2000, "data": {
            "text": "answer",
        }},
        {"type": "assistant/final", "time": start_ms + 3000, "data": {}},
        {"type": "turn/end"},
    ])

    item = _scan(tmp_path).items[0]

    assert item.text == "user: question\nassistant: answer"
    assert item.occurred_at == first + timedelta(seconds=2)


def test_dsh_empty_assistant_time_does_not_block_user_fallback(tmp_path):
    first = datetime(2026, 1, 2, 5, 6, 7, tzinfo=UTC)
    start_ms = int(first.timestamp() * 1000)
    _write_events(tmp_path, "user-fallback", [
        {"type": "user/message", "time": start_ms, "data": {
            "text": "question", "source": "user",
        }},
        {"type": "assistant/message", "data": {"text": "answer"}},
        {"type": "assistant/final", "time": start_ms + 3000, "data": {}},
        {"type": "turn/end"},
    ])

    item = _scan(tmp_path).items[0]

    assert item.text == "user: question\nassistant: answer"
    assert item.occurred_at == first


@pytest.mark.parametrize(
    "invalid_time", ["invalid", True, float("nan"), float("inf"), 10**30],
)
def test_dsh_invalid_assistant_time_falls_back_to_user(tmp_path, invalid_time):
    first = datetime(2026, 1, 2, 5, 6, 7, tzinfo=UTC)
    start_ms = int(first.timestamp() * 1000)
    _write_events(tmp_path, "invalid-time", [
        {"type": "user/message", "time": start_ms, "data": {
            "text": "question", "source": "user",
        }},
        {"type": "assistant/message", "time": invalid_time, "data": {
            "text": "answer",
        }},
        {"type": "turn/end"},
    ])

    item = _scan(tmp_path).items[0]

    assert item.text == "user: question\nassistant: answer"
    assert item.occurred_at == first


def test_shrinking_one_session_does_not_renumber_another(tmp_path):
    _session(tmp_path, "s1", 2)
    _session(tmp_path, "s2", 2)
    before = {str(item.item_id) for item in _scan(tmp_path).items if "s2/" in str(item.item_id)}
    _session(tmp_path, "s1", 1)
    after = {str(item.item_id) for item in _scan(tmp_path).items if "s2/" in str(item.item_id)}
    assert after == before, "another session's turns must keep their identity"


def test_desktop_import_reads_all_frames_and_only_visible_dialogue(tmp_path):
    first = datetime(2026, 1, 2, 5, 6, 7, tzinfo=UTC)
    start_ms = int(first.timestamp() * 1000)
    events = [
        {"type": "session", "version": 4},
        {"type": "user/message", "time": start_ms, "data": {
            "source": {"kind": "user"}, "content": [{"type": "text", "text": "question"}],
        }},
        {"type": "user/message", "time": start_ms + 100, "data": {
            "source": {"kind": "runtime-context"},
            "content": [{"type": "text", "text": "injected context"}],
        }},
        {"type": "assistant/message", "time": start_ms + 1000, "data": {"message": {"content": [
            {"type": "reasoning", "text": "internal reasoning"},
            {"type": "text", "text": "answer"},
            {"type": "tool-call", "text": "tool payload"},
        ]}}},
        {"type": "turn/end", "time": start_ms + 1500, "data": {"turn": 1}},
        {"type": "assistant/message", "data": {"message": {"content": [
            {"type": "text", "text": "answer without a user turn"},
        ]}}},
        {"type": "turn/end", "data": {"turn": 2}},
    ]
    compressor = zstandard.ZstdCompressor()
    frames = [compressor.compress((json.dumps(event) + "\n").encode()) for event in events]
    source_path = _path(tmp_path, "desktop")
    source_path.write_bytes(b"".join(frames))

    result = _scan(tmp_path)
    assert [item.text for item in result.items] == ["user: question\nassistant: answer"]
    assert result.items[0].item_id.inner == "turn:0"
    assert result.items[0].occurred_at == first + timedelta(seconds=1)
    assert result.complete == {RangeKey(str(tmp_path), "session_turn"): True}
    assert not result.skipped

    source, = DshReader.discover(tmp_path, sessions=True)
    read = list(DshReader.read(source))
    assert [item.text for item in read] == [result.items[0].text]
    assert read[0].occurred_at == result.items[0].occurred_at

    source_path.write_bytes(b"".join(frames)[:-1])
    truncated = _scan(tmp_path)
    assert not truncated.items
    assert truncated.complete == {RangeKey(str(tmp_path), "session_turn"): False}
    assert truncated.skipped == [(str(source_path), "incomplete DSH compression frame")]


def test_dsh_rejects_session_over_decompressed_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(dsh, "_MAX_SESSION_BYTES", 16)
    _session(tmp_path, "oversize", 1)
    result = _scan(tmp_path)
    assert not result.items
    assert result.complete == {RangeKey(str(tmp_path), "session_turn"): False}
    assert len(result.skipped) == 1


@pytest.mark.parametrize("skip_truncated", [False, True])
def test_dsh_reports_oversize_compressed_file_once(tmp_path, skip_truncated):
    oversize = _path(tmp_path, "oversize")
    oversize.write_bytes(b"x" * (MAX_READ_BYTES + 1))
    _session(tmp_path, "small", 1)

    result = _scan(tmp_path, skip_truncated=skip_truncated)
    assert [item.text for item in result.items] == ["user: q0\nassistant: a0"]
    assert result.skipped == [(str(oversize), "file exceeds 2 MiB")]
    assert result.complete == {RangeKey(str(tmp_path), "session_turn"): False}
