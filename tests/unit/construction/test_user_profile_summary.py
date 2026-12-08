# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Keep the published profile and cursor when any generated batch is invalid."""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def import MemoryUnit, Scope, Segment
from jiuwen_memory.construction.evolver_impl import user_profile_summary
from jiuwen_memory.construction.profile_merge_impl.llm_profile_merge import LLMProfileMerge
from jiuwen_memory.storage.markdown_impl import profile_document
from jiuwen_memory.storage.security import StorageAccessContext

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "output", ["##", "# 用户画像", "## 用户画像", "用户画像\n---", "-", "1.", "<!-- note -->"],
)
@pytest.mark.parametrize("multiple_batches", [False, True])
def test_invalid_profile_batch_never_publishes(monkeypatch, output, multiple_batches):
    scope = Scope(org="local", user="developer")
    access = StorageAccessContext(actor=scope)
    previous = profile_document.pack("先给结论。\n", 7)
    store = Mock()
    store.profile_snapshot.return_value = previous
    store.profile_input_window.return_value = (9, [scope])
    store.profile_inputs.return_value = [
        MemoryUnit(scope=scope, segments=[Segment(content="新事实甲")]),
    ]
    replies = [output]
    if multiple_batches:
        monkeypatch.setattr(user_profile_summary, "_BATCH_CHARS", 4)
        store.profile_inputs.return_value.append(
            MemoryUnit(scope=scope, segments=[Segment(content="新事实乙")]),
        )
        replies.insert(0, "先给结论。")
    merger = Mock()
    merger.merge.side_effect = replies
    summary = user_profile_summary.UserProfileSummary(merger, store)

    with pytest.raises(ValidationError, match="no substantive Markdown body"):
        summary.summary(scope, lambda scopes: scopes, lambda: None, access)

    assert merger.merge.call_count == len(replies)
    store.publish_profile.assert_not_called()


def test_short_profile_with_body_publishes_with_cursor():
    scope = Scope(org="local", user="developer")
    access = StorageAccessContext(actor=scope)
    store = Mock()
    store.profile_snapshot.return_value = None
    store.profile_input_window.return_value = (1, [scope])
    store.profile_inputs.return_value = [
        MemoryUnit(scope=scope, segments=[Segment(content="偏好")]),
    ]
    merger = Mock()
    merger.merge.return_value = "## 汇报\n- 先讲结论。"
    summary = user_profile_summary.UserProfileSummary(merger, store)

    assert summary.summary(scope, lambda scopes: scopes, lambda: None, access)
    store.publish_profile.assert_called_once_with(
        scope, profile_document.pack("## 汇报\n- 先讲结论。\n", 1), None, access=access,
    )


def test_unversioned_profile_replays_widened_scope_without_losing_manual_body():
    scope = Scope(org="local", user="developer")
    access = StorageAccessContext(actor=scope)
    store = Mock()
    store.profile_snapshot.return_value = profile_document.pack(
        "先给结论。\n", 7, wide_inputs=False,
    )
    store.profile_input_window.return_value = (8, [scope])
    store.profile_inputs.return_value = [
        MemoryUnit(scope=scope, segments=[Segment(content="历史项目中反复复用验证清单")]),
    ]
    merger = Mock()
    merger.merge.return_value = "保留验证清单。"
    summary = user_profile_summary.UserProfileSummary(merger, store)

    summary.summary(scope, list, lambda: None, access)

    store.profile_input_window.assert_called_once_with(scope, 0, access=access)
    merger.merge.assert_called_once_with("先给结论。\n", ["历史项目中反复复用验证清单"])
    published = store.publish_profile.call_args.args[1]
    assert profile_document.unpack(published) == ("保留验证清单。\n", 8)
    assert profile_document.uses_wide_inputs(published)


def test_expired_evidence_is_only_sent_for_review_of_an_existing_profile():
    scope = Scope(org="local", user="developer")
    access = StorageAccessContext(actor=scope)
    expired = MemoryUnit(scope=scope, segments=[Segment(content="我喜欢吃苹果")])
    expired.temporal.t_invalid = datetime.now(UTC) - timedelta(days=1)
    assert not profile_document.eligible(expired, profile_document.candidates(scope).child.filters)
    store = Mock()
    store.profile_snapshot.return_value = profile_document.pack("你喜欢吃苹果。\n", 3)
    store.profile_input_window.return_value = (4, [scope])
    store.profile_inputs.return_value = [expired]
    merger = Mock()
    merger.merge.return_value = "暂无可保留的长期偏好。"
    summary = user_profile_summary.UserProfileSummary(merger, store)

    summary.summary(scope, list, lambda: None, access)

    (previous, evidence), _ = merger.merge.call_args
    assert "苹果" in previous
    assert evidence[0].startswith("[已失效的记忆")
    assert "我喜欢吃苹果" in evidence[0]
    assert store.publish_profile.call_args.args[1] == profile_document.pack(
        "暂无可保留的长期偏好。\n", 4,
    )


def test_heading_only_legacy_profile_is_empty_and_keeps_cursor():
    legacy = "<!-- profile-cursor: 7; scope=v2 -->\n\n# 用户画像\n\n"
    body = "# 用户画像\n\n## 偏好\n先说结论。\n"
    assert profile_document.unpack(legacy) == ("", 7)
    assert profile_document.unpack(profile_document.pack("# 用户画像", 7)) == ("", 7)
    assert profile_document.unpack("# 用户画像\n\n## 偏好\n") == ("", 0)
    assert profile_document.unpack(profile_document.pack(body, 7)) == ("## 偏好\n先说结论。\n", 7)


def test_profile_with_real_sections_drops_only_root_title():
    sections = "#### 用户概况\n\n用 Python。\n\n#### 协作偏好\n\n- 先说结论。\n"
    legacy = f"<!-- profile-cursor: 8; scope=v2 -->\n\n### 用户画像\n\n{sections}"
    assert profile_document.unpack(legacy) == (sections, 8)
    packed = profile_document.pack(f"### 用户画像\n\n{sections}", 8)
    assert packed == f"<!-- profile-cursor: 8; scope=v2 -->\n\n{sections}"



@pytest.mark.parametrize("valid_format", [True, False])
def test_old_profile_is_reformatted_without_new_evidence(valid_format):
    scope = Scope(org="local", user="developer")
    access = StorageAccessContext(actor=scope)
    previous = profile_document.pack("## 用户偏好\n先说结论。\n", 7)
    formatted = "## 个人偏好与协作方式\n先说结论。\n"
    store = Mock()
    store.profile_snapshot.return_value = previous
    store.profile_input_window.return_value = (7, [])
    store.profile_inputs.return_value = []
    llm = Mock()
    llm.chat.return_value = formatted if valid_format else "旧格式正文"
    summary = user_profile_summary.UserProfileSummary(LLMProfileMerge(lambda: llm), store)

    if not valid_format:
        with pytest.raises(ValidationError, match="invalid revised Markdown structure"):
            summary.summary(scope, list, lambda: None, access)
        store.publish_profile.assert_not_called()
        return

    assert summary.summary(scope, list, lambda: None, access)
    published = profile_document.pack(formatted, 7)
    store.publish_profile.assert_called_once_with(scope, published, previous, access=access)
    store.profile_snapshot.return_value = published
    summary.summary(scope, list, lambda: None, access)
    llm.chat.assert_called_once()
