# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A previous summary is reusable only for the same candidates and synthesis prompt."""

import hashlib
import json
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jiuwen_memory.common.errors import LLMServiceError
from jiuwen_memory.common.type_def import MemoryTier, MemoryUnit, Scope, Segment
from jiuwen_memory.construction.evolver_impl import long_term_memory_summary
from jiuwen_memory.storage.security import StorageAccessContext
from tests.support.whitebox import private, private_method

pytestmark = pytest.mark.unit


def test_summary_cache_invalidates_on_prompt_change_and_keeps_last_valid_file(monkeypatch):
    owner = Scope(org="local", user="developer")
    unit = MemoryUnit(
        id="known", scope=owner, tier=MemoryTier.SEMANTIC,
        system_metadata={"md_filename": "memory/MEMORY.md"},
        segments=[Segment(content="稳定事实")],
    )
    store = Mock()
    store.list.return_value = SimpleNamespace(items=[unit], count=1)
    store.personal_summary_sources.return_value = []
    store.profile_snapshot.return_value = None
    model = Mock()
    model.chat.return_value = "稳定结论。"
    summary = long_term_memory_summary.LongTermMemorySummary(store, lambda: model)

    def generate():
        return summary.summarize_documents(
            owner, [owner], None, lambda _: True, lambda _: True, lambda: None,
            StorageAccessContext(actor=owner), authorize_publish=lambda: None,
        )

    assert generate() == ["memory/memory_summary.md"]
    store.profile_snapshot.return_value = store.publish_profile.call_args.args[1]
    store.publish_profile.reset_mock()
    model.chat.reset_mock()
    assert generate() == ["memory/memory_summary.md"]
    model.chat.assert_not_called()

    # A matching first line alone cannot certify an unreadable source ledger.
    header = store.profile_snapshot.return_value.splitlines()[0]
    store.profile_snapshot.return_value = header + "\n<!-- long-term-sources:AAAA -->\n\n旧摘要"
    generate()
    model.chat.assert_called_once()
    store.profile_snapshot.return_value = store.publish_profile.call_args.args[1]
    store.publish_profile.reset_mock()
    model.chat.reset_mock()

    monkeypatch.setattr(long_term_memory_summary, "_SUMMARY_SYSTEM", "updated rules")
    model.chat.return_value = '["1"]'
    with pytest.raises(long_term_memory_summary.ValidationError):
        generate()
    assert model.chat.call_count == 2
    store.publish_profile.assert_not_called()


@pytest.mark.parametrize(("path", "audience"), [
    ("memory/MEMORY.md", "personal"),
    ("memory/sample/MEMORY.md", "project"),
    ("memory/team_memory/teams/sample/MEMORY.md", "team"),
])
def test_summary_selects_prompt_audience_for_the_document(path, audience):
    owner = Scope(org="local", user="developer")
    unit = MemoryUnit(
        id="fact", scope=owner, tier=MemoryTier.SEMANTIC,
        system_metadata={"md_filename": path}, segments=[Segment(content="稳定事实")],
    )
    store = Mock()
    store.list.return_value = SimpleNamespace(items=[unit], count=1)
    store.profile_snapshot.return_value = None
    model = Mock()
    model.chat.return_value = "稳定结论。"
    summary = long_term_memory_summary.LongTermMemorySummary(store, lambda: model)

    assert summary.summarize_documents(
        owner, [owner], path, lambda _: True, lambda _: True, lambda: None,
        StorageAccessContext(actor=owner), authorize_publish=lambda: None,
    )
    assert json.loads(model.chat.call_args.args[0][-1].content)["audience"] == audience


@pytest.mark.parametrize("path", ["memory/MEMORY.md", "memory/sample/MEMORY.md"])
def test_summary_extends_only_verified_additions_and_rebuilds_on_changes(path):
    owner = Scope(user="developer")
    access = StorageAccessContext(actor=owner)
    store, model = Mock(), Mock()
    store.profile_snapshot.return_value = None
    summary = long_term_memory_summary.LongTermMemorySummary(store, lambda: model)
    old = MemoryUnit(
        id="z", scope=owner, tier=MemoryTier.SEMANTIC,
        system_metadata={"md_filename": path}, segments=[Segment(content="旧原文")],
    )
    added = replace(old, id="a", segments=[Segment(content="新增")])

    def generate():
        return summary.summarize_documents(
            owner, [owner], path, lambda _: True, lambda _: True, lambda: None,
            access, authorize_publish=lambda: None,
        )

    def update(units, reply):
        store.list.return_value = SimpleNamespace(items=units, count=len(units))
        store.get.return_value = units
        model.chat.reset_mock()
        model.chat.return_value = reply
        generate()
        model.chat.assert_called_once()
        store.publish_profile.call_args.kwargs["verify_inputs"]()
        store.profile_snapshot.return_value = store.publish_profile.call_args.args[1]
        return json.loads(model.chat.call_args.args[0][-1].content)["memories"]

    assert update([old], "A & B") == ["旧原文"]
    assert update([old, added], "NO_MEMORY") == ["A & B", "新增"]
    assert "A &amp; B" in summary.read(owner, path, lambda _: True, access)["body"]
    assert not summary.read(owner, path, lambda unit: unit.id != "z", access)["body"]
    generate()
    model.chat.assert_called_once()
    extra = replace(old, id="b", segments=[Segment(content="后续")])
    assert update([old, added, extra], "新版摘要") == ["A & B", "后续"]
    changed = replace(old, segments=[Segment(content="修改")])
    assert update([changed, added, extra], "重建") == ["新增", "后续", "修改"]
    assert update([added], "NO_MEMORY") == ["新增"]
    assert "暂无可保留的长期记忆。" in summary.read(owner, path, lambda _: True, access)["body"]


def test_summary_keeps_boundary_record_when_equal_delete_and_insert_shift_offsets():
    owner = Scope(user="developer")

    def fact(index):
        return MemoryUnit(
            id=str(index), scope=owner, tier=MemoryTier.SEMANTIC,
            system_metadata={"md_filename": "memory/MEMORY.md"},
            segments=[Segment(content=f"fact {index}")],
        )

    rows = [fact(index) for index in range(513)]
    store, model = Mock(), Mock()
    store.profile_snapshot.return_value = None
    model.chat.return_value = "Complete summary"

    def scan(bucket, *, offset, limit, **kwargs):
        assert bucket == owner and kwargs["require_complete"]
        items = rows[offset:offset + limit]
        if offset == 0:
            # Row 0 is outside the audience, so checking published sources cannot
            # detect its deletion. Row 512 now precedes the old second offset.
            rows.pop(0)
            rows.append(fact(513))
        return SimpleNamespace(items=items, count=len(rows))

    def get_rows(bucket, ids, **kwargs):
        return [unit for unit in rows if unit.scope == bucket and unit.id in ids]

    def publish(*args, verify_inputs, **kwargs):
        verify_inputs()
        return True

    store.list.side_effect = scan
    store.get.side_effect = get_rows
    store.publish_profile.side_effect = publish
    summary = long_term_memory_summary.LongTermMemorySummary(store, lambda: model)
    paths = summary.summarize_documents(
        owner, [owner], "memory/MEMORY.md", lambda unit: unit.id != "0", lambda _: True,
        lambda: None, StorageAccessContext(actor=owner), authorize_publish=lambda: None,
    )
    assert paths == ["memory/memory_summary.md"]
    inputs = json.loads(model.chat.call_args.args[0][-1].content)["memories"]
    assert "fact 512" in inputs
    assert set(inputs) == {f"fact {index}" for index in range(1, 513)}
    store.list.assert_called_once()


def test_incomplete_summary_page_stops_before_publishing():
    owner = Scope(user="developer")
    store, model = Mock(), Mock()
    store.list.return_value = SimpleNamespace(items=[], count=1)
    summary = long_term_memory_summary.LongTermMemorySummary(store, lambda: model)
    with pytest.raises(long_term_memory_summary.ConflictError):
        summary.summarize_documents(
            owner, [owner], "memory/MEMORY.md", lambda _: True, lambda _: True, lambda: None,
            StorageAccessContext(actor=owner), authorize_publish=lambda: None,
        )
    model.chat.assert_not_called()
    store.publish_profile.assert_not_called()


def test_summary_keeps_same_id_from_two_scopes_as_separate_sources():
    owner = Scope(org="local", user="developer")
    sessions = [replace(owner, session=label) for label in ("a", "b")]
    units = [MemoryUnit(
        id="shared", scope=bucket, tier=MemoryTier.SEMANTIC,
        system_metadata={"md_filename": "memory/MEMORY.md"},
        segments=[Segment(content=f"Fact from {bucket.session}")],
    ) for bucket in sessions]

    def get_unit(bucket, ids, **_kwargs):
        return [unit for unit in units if unit.scope == bucket and unit.id in ids]

    def select(messages, *, max_tokens):
        assert max_tokens == 16384, "未指定模型额度时使用整理额度"
        batch = json.loads(messages[-1].content)
        assert set(batch["memories"]) == {"Fact from a", "Fact from b"}
        return "综合两个会话的结论。"

    def publish(_scope, _text, _previous, *, verify_inputs, **_kwargs):
        verify_inputs()
        return True

    store = Mock()

    def list_units(bucket, **_kwargs):
        return SimpleNamespace(items=get_unit(bucket, ["shared"]), count=1)

    store.get.side_effect = get_unit
    store.list.side_effect = list_units
    store.personal_summary_sources.return_value = []
    store.profile_snapshot.return_value = None
    store.publish_profile.side_effect = publish
    summary = long_term_memory_summary.LongTermMemorySummary(
        store, lambda: SimpleNamespace(chat=select),
    )
    access = StorageAccessContext(actor=owner)
    paths = summary.summarize_documents(
        owner, sessions, None, lambda _: True, lambda _: True, lambda: None,
        access, authorize_publish=lambda: None,
    )
    assert paths == ["memory/memory_summary.md"]
    store.profile_snapshot.return_value = store.publish_profile.call_args.args[1]
    body = summary.read(owner, "memory/MEMORY.md", lambda _: True, access)["body"]
    assert body == "# 长期记忆摘要\n\n综合两个会话的结论。\n"
    assert {call.args[0].session for call in store.get.call_args_list} == {"a", "b"}
    units[1].segments[0].content = "Changed source"
    assert not summary.read(owner, "memory/MEMORY.md", lambda _: True, access)["body"]


def test_plain_summary_keeps_prior_snapshot_if_markdown_replace_fails(tmp_path, monkeypatch):
    from jiuwen_memory.storage.markdown_impl import profile_document

    path = tmp_path / "memory_summary.md"

    def snapshot(digest, body):
        return (
            f"<!-- long-term-memory:{'a' * 64}:{digest * 64} -->\n"
            "<!-- long-term-sources:e30= -->\n\n"
            f"# Long-term memory\n\n- {body}\n"
        )

    legacy = snapshot("b", "legacy")
    previous = snapshot("c", "first")
    pending = snapshot("d", "second")
    path.write_text(legacy, encoding="utf-8")
    headers = {}

    def save_headers(entries):
        headers.clear()
        headers.update(entries)

    def read_summary():
        return profile_document.read_summary(path, lambda: headers)

    assert read_summary() == legacy
    legacy_header, _, legacy_body = legacy.partition("\n\n")
    path.write_text(legacy_body, encoding="utf-8")
    sidecar = path.with_name(".memory_summary.meta.json")
    sidecar.write_text(json.dumps({
        hashlib.sha256(legacy_body.encode("utf-8")).hexdigest(): f"{legacy_header}\n\n",
    }), encoding="utf-8")
    assert read_summary() == legacy
    profile_document.replace_summary(path, previous, legacy, save_headers)
    assert path.read_text(encoding="utf-8") == "# Long-term memory\n\n- first\n"
    assert not sidecar.exists()
    assert read_summary() == previous
    replace_text = profile_document.replace_text

    def fail_markdown(target, text):
        if target == path:
            raise OSError("Markdown replace failed")
        replace_text(target, text)

    with monkeypatch.context() as failed:
        failed.setattr(profile_document, "replace_text", fail_markdown)
        with pytest.raises(OSError, match="Markdown replace failed"):
            profile_document.replace_summary(path, pending, previous, save_headers)
    assert read_summary() == previous
    profile_document.replace_summary(path, pending, previous, save_headers)
    assert read_summary() == pending
    path.write_text("Manual content", encoding="utf-8")
    assert read_summary() == "Manual content"


def test_summary_headers_are_persisted_in_existing_shadow_database(tmp_path):
    from jiuwen_memory.common.tokenizer.tokenizer_impl.whitespace_tokenizer import (
        WhitespaceTokenizer,
    )
    from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import SqliteDocumentShadowIndex

    path = str(tmp_path / "shadow.db")
    key = str(tmp_path / "memory_summary.md")
    scope = Scope(org="local", user="developer")
    headers = {"first": "metadata"}

    with closing(SqliteDocumentShadowIndex(path, tokenizer=WhitespaceTokenizer())) as shadow:
        assert shadow.summary_headers(scope, key) == {}
        shadow.save_summary_headers(scope, key, headers)

    with closing(SqliteDocumentShadowIndex(path, tokenizer=WhitespaceTokenizer())) as shadow:
        assert shadow.summary_headers(scope, key) == headers
        assert shadow.summary_headers(scope, f"{key}-different") == {}


def test_summary_uses_one_call_when_seven_entries_fit():
    owner = Scope(org="local", user="developer")
    units = [MemoryUnit(
        id=str(index), scope=owner, tier=MemoryTier.SEMANTIC,
        system_metadata={"md_filename": "memory/MEMORY.md"},
        segments=[Segment(content=f"材料{index}")],
    ) for index in range(7)]
    store = Mock()
    store.list.return_value = SimpleNamespace(items=units, count=len(units))
    store.personal_summary_sources.return_value = []
    store.profile_snapshot.return_value = None
    model = Mock()
    model.chat.return_value = "综合结论。"
    summary = long_term_memory_summary.LongTermMemorySummary(store, lambda: model)
    summary.summarize_documents(
        owner, [owner], None, lambda _: True, lambda _: True, lambda: None,
        StorageAccessContext(actor=owner), authorize_publish=lambda: None,
    )
    model.chat.assert_called_once()
    assert json.loads(model.chat.call_args.args[0][-1].content) == {
        "audience": "personal", "memories": [f"材料{i}" for i in range(7)],
    }
    assert store.publish_profile.call_args.args[1].partition("\n\n")[2] == (
        "# 长期记忆摘要\n\n综合结论。\n"
    )


def _summary_window():
    # System prompt, protocol overhead, reserved output and remaining input.
    return len(private(long_term_memory_summary, "_SUMMARY_SYSTEM")) + 64 + 100 + 100


def _synthesize(summary, inputs, audience):
    return private_method(summary, "_synthesize")(inputs, audience, lambda: None)


def test_summary_reserves_output_and_reduces_parallel_batches_without_losing_inputs():
    from threading import Barrier

    wait = Barrier(2, timeout=5)
    observed = []
    model = SimpleNamespace(count_tokens=len, output_token_limit=100)
    model.context_window = _summary_window()

    def chat(messages, *, max_tokens):
        assert max_tokens == 100
        payload = messages[-1].content
        assert len(payload) <= 100
        batch = json.loads(payload)["memories"]
        observed.append(batch)
        if len(batch[0]) > 10:
            wait.wait()
            return batch[0][0] + " 摘要"
        assert batch == ["A 摘要", "C 摘要"]
        return "## 结论\n\n- 完整正文"

    model.chat = chat
    summary = long_term_memory_summary.LongTermMemorySummary(Mock(), lambda: model)
    inputs = [c * 20 for c in "ABCD"]
    assert _synthesize(summary, inputs, "personal") == "## 结论\n\n- 完整正文"
    assert sorted(observed[:2]) == [inputs[:2], inputs[2:]]
    assert len(observed) == 3


def test_summary_budget_counts_escaped_content_and_splits_single_long_entry():
    entries = ['"\\中文' * 100]
    batches = private(long_term_memory_summary, "_pack")(
        entries, lambda batch: len(json.dumps(batch, ensure_ascii=False).encode()) <= 80,
    )
    assert len(batches) > 1
    assert "".join(text for batch in batches for text in batch) == entries[0]
    assert all(len(json.dumps(batch, ensure_ascii=False).encode()) <= 80 for batch in batches)


def test_summary_reduces_only_the_rejected_request(monkeypatch):
    monkeypatch.setattr("jiuwen_memory.construction.llm_retry.time.sleep", lambda _: None)
    model = Mock(context_window=32768, output_token_limit=None)
    model.chat.side_effect = [
        LLMServiceError(400, output_limit_exceeded=True), "项目摘要", "新摘要",
    ]
    summary = long_term_memory_summary.LongTermMemorySummary(Mock(), lambda: model)
    assert _synthesize(summary, ["输入"], "project") == "项目摘要"
    assert _synthesize(summary, ["更新"], "project") == "新摘要"
    assert [c.kwargs["max_tokens"] for c in model.chat.call_args_list] == [16384, 8192, 16384]


def test_summary_first_empty_reply_retried_once_then_markdown():
    model = Mock(output_token_limit=4096)
    model.chat.side_effect = [" ", "## 项目\n\n**约束**"]
    summary = long_term_memory_summary.LongTermMemorySummary(Mock(), lambda: model)
    assert _synthesize(summary, ["输入"], "project") == "## 项目\n\n**约束**"
    assert model.chat.call_count == 2
    assert [call.kwargs["max_tokens"] for call in model.chat.call_args_list] == [4096, 4096]
    assert model.output_token_limit == 4096


def test_summary_fills_budget_before_splitting_again():
    pack = private(long_term_memory_summary, "_pack")
    batches = pack(list("abcdefg"), lambda items: len(items) <= 3)
    assert batches == [list("abc"), list("def"), ["g"]]


@pytest.mark.parametrize(
    ("default_limit", "capability", "expected"),
    [
        (None, None, 16384), (4096, None, 4096), (28000, None, 16384),
        (4096, 8192, 4096), (None, 8192, 8192), (28000, 4096, 4096),
        (None, 4096, 4096),
    ],
)
def test_summary_reserves_actual_output_budget(default_limit, capability, expected):
    model = SimpleNamespace(
        context_window=32768, output_token_limit=default_limit, max_output_tokens=capability,
    )
    inputs = ["保留项目的验收规则。" * 4] * 110
    model.chat = Mock(return_value="项目摘要")
    summary = long_term_memory_summary.LongTermMemorySummary(Mock(), lambda: model)
    assert _synthesize(summary, inputs, "personal") == "项目摘要"
    model.chat.assert_called_once()
    messages = model.chat.call_args.args[0]
    limit = model.chat.call_args.kwargs["max_tokens"]
    assert limit == expected
    assert sum(len(m.content.encode()) for m in messages) + limit + 64 <= model.context_window
    assert model.output_token_limit == default_limit


@pytest.mark.parametrize("window", [None, 131072])
def test_explicit_summary_output_can_exceed_default(window):
    model = SimpleNamespace(context_window=window, output_token_limit=32768)
    model.chat = Mock(return_value="项目摘要")
    summary = long_term_memory_summary.LongTermMemorySummary(Mock(), lambda: model)
    assert _synthesize(summary, ["输入"], "project") == "项目摘要"
    assert model.chat.call_args.kwargs["max_tokens"] == 32768


def test_summary_limits_configured_output_to_half_the_window():
    model = Mock(context_window=16384, output_token_limit=16384)
    model.chat.return_value = "项目摘要"
    summary = long_term_memory_summary.LongTermMemorySummary(Mock(), lambda: model)
    assert _synthesize(summary, ["输入"], "project") == "项目摘要"
    assert model.chat.call_args.kwargs["max_tokens"] == 8192


def test_summary_stops_before_repeating_unmergeable_drafts():
    window = _summary_window()
    model = SimpleNamespace(context_window=window, output_token_limit=100, count_tokens=len)
    model.chat = Mock(return_value="A" * 50)
    summary = long_term_memory_summary.LongTermMemorySummary(Mock(), lambda: model, max_tokens=100)
    with pytest.raises(long_term_memory_summary.ValidationError, match="cannot combine"):
        _synthesize(summary, ["B" * 50, "C" * 50], "personal")
    assert model.chat.call_count == 2


def test_summary_carries_single_draft_forward_without_rewriting():
    model = SimpleNamespace(count_tokens=len, output_token_limit=100)
    model.context_window = _summary_window()
    calls = []

    def chat(messages, *, max_tokens):
        assert max_tokens == 100
        batch = json.loads(messages[-1].content)["memories"]
        calls.append(batch)
        return "".join(text.strip(".") for text in batch).ljust(20, ".")

    model.chat = chat
    summary = long_term_memory_summary.LongTermMemorySummary(Mock(), lambda: model, max_tokens=100)
    inputs = [c.ljust(20, ".") for c in "ABCDEF"]
    assert _synthesize(summary, inputs, "personal").strip(".") == "ABCDEF"
    assert len(calls) == 5
    assert all(len(batch) == 2 for batch in calls)
