# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A previous summary is reusable only for the same candidates and synthesis prompt."""

import hashlib
import json
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jiuwen_memory.common.type_def import MemoryTier, MemoryUnit, Scope, Segment
from jiuwen_memory.construction.evolver_impl import long_term_memory_summary
from jiuwen_memory.storage.security import StorageAccessContext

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
    model.chat.return_value = '{"summary":"稳定结论。"}'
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

    monkeypatch.setattr(long_term_memory_summary, "_SUMMARY_SYSTEM", "updated rules")
    model.chat.return_value = '["1"]'
    assert generate() == []
    model.chat.assert_called_once()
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
    model.chat.return_value = '{"summary":"稳定结论。"}'
    summary = long_term_memory_summary.LongTermMemorySummary(store, lambda: model)

    assert summary.summarize_documents(
        owner, [owner], path, lambda _: True, lambda _: True, lambda: None,
        StorageAccessContext(actor=owner), authorize_publish=lambda: None,
    )
    assert json.loads(model.chat.call_args.args[0][-1].content)["audience"] == audience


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

    def select(messages):
        batch = json.loads(messages[-1].content)
        assert set(batch["memories"]) == {"Fact from a", "Fact from b"}
        return json.dumps({"summary": "综合两个会话的结论。"})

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


def test_summary_rewrites_previous_batch_instead_of_appending():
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
    model.chat.side_effect = ['{"summary":"首批草稿"}', '{"summary":"综合结论。"}']
    summary = long_term_memory_summary.LongTermMemorySummary(store, lambda: model)
    summary.summarize_documents(
        owner, [owner], None, lambda _: True, lambda _: True, lambda: None,
        StorageAccessContext(actor=owner), authorize_publish=lambda: None,
    )
    assert json.loads(model.chat.call_args.args[0][-1].content) == {
        "audience": "personal", "draft": "首批草稿", "memories": ["材料6"],
    }
    assert store.publish_profile.call_args.args[1].partition("\n\n")[2] == (
        "# 长期记忆摘要\n\n综合结论。\n"
    )
