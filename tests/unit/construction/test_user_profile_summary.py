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
    ("configured", "explicit", "capability", "expected"),
    [
        (None, None, None, 16384), (None, 4096, 32768, 4096), (2048, 4096, None, 2048),
        (6000, None, 8192, 6000), (None, None, 8192, 8192), (None, None, 32768, 16384),
        (None, 32768, None, 32768), (32768, None, None, 32768), (32768, 4096, None, 4096),
        (None, None, 4096, 4096),
    ],
)
def test_profile_retries_with_consolidation_budget(
    configured, explicit, capability, expected, monkeypatch,
):
    monkeypatch.setattr("jiuwen_memory.construction.llm_retry.time.sleep", lambda _: None)
    model = Mock(output_token_limit=explicit, max_output_tokens=capability, context_window=None)
    model.chat.side_effect = ["", "偏好中文。"]
    merger = LLMProfileMerge(lambda: model, max_tokens=configured)
    assert merger.merge("", ["中文交流。"]) == "偏好中文。"
    assert [call.kwargs["max_tokens"] for call in model.chat.call_args_list] == [expected, expected]
    assert model.output_token_limit == explicit


def test_profile_reserves_space_for_previous_body_and_evidence():
    model = Mock(context_window=16384, output_token_limit=16384, count_tokens=len)
    model.chat.return_value = "偏好中文。"
    merger = LLMProfileMerge(lambda: model)
    assert merger.merge("旧画像" * 2500, ["中文交流。" * 400]) == "偏好中文。"
    messages = model.chat.call_args.args[0]
    remaining = model.context_window - sum(len(message.content) for message in messages) - 64
    assert 0 < remaining < model.context_window // 2
    assert model.chat.call_args.kwargs["max_tokens"] == remaining
    with pytest.raises(ValidationError, match="context window"):
        merger.merge("", ["测" * 16384])
    model.chat.assert_called_once()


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
@pytest.mark.parametrize("old_body", [
    "## 用户偏好\n先说结论。\n", "## 个人偏好与协作方式\n- 先说结论。\n",
])
def test_old_profile_is_reformatted_without_new_evidence(valid_format, old_body):
    scope = Scope(org="local", user="developer")
    access = StorageAccessContext(actor=scope)
    previous = profile_document.pack(old_body, 7)
    formatted = "## 个人偏好与协作方式\n先说结论。\n"
    store = Mock()
    store.profile_snapshot.return_value = previous
    store.profile_input_window.return_value = (7, [])
    store.profile_inputs.return_value = []
    llm = Mock()
    llm.chat.return_value = formatted if valid_format else old_body
    summary = user_profile_summary.UserProfileSummary(LLMProfileMerge(lambda: llm), store)

    if not valid_format:
        assert summary.summary(scope, list, lambda: None, access)
        store.publish_profile.assert_not_called()
        return

    assert summary.summary(scope, list, lambda: None, access)
    published = profile_document.pack(formatted, 7)
    store.publish_profile.assert_called_once_with(scope, published, previous, access=access)
    store.profile_snapshot.return_value = published
    summary.summary(scope, list, lambda: None, access)
    llm.chat.assert_called_once()


def test_profile_keywords_on_line_with_visible_text_preserve_body():
    page = "## 人物档案\n<!-- keywords: 中文交流 -->只能用中文回复。\n"
    assert profile_document.split_keywords(page) == ("## 人物档案\n只能用中文回复。\n", "")


@pytest.mark.parametrize("valid_format", [True, False])
def test_profile_empty_trailing_chapter_is_not_filled_by_keywords(valid_format):
    scope = Scope(org="local", user="developer")
    access = StorageAccessContext(actor=scope)
    formatted = "## 个人偏好与协作方式\n先说结论。\n"
    tags = "<!-- keywords: 直奔主题 -->"
    body = formatted + "\n## 工作背景与常用环境\n" + tags
    previous = profile_document.pack(body, 7)
    store = Mock()
    store.profile_snapshot.return_value = previous
    store.profile_input_window.return_value = (7, [])
    store.profile_inputs.return_value = []
    llm = Mock()
    llm.chat.return_value = formatted + tags if valid_format else body
    summary = user_profile_summary.UserProfileSummary(LLMProfileMerge(lambda: llm), store)

    assert summary.summary(scope, list, lambda: None, access)
    llm.chat.assert_called_once()
    if valid_format:
        published = store.publish_profile.call_args.args[1]
        assert profile_document.split_keywords(profile_document.unpack(published)[0]) == (
            formatted, "直奔主题",
        )
    else:
        store.publish_profile.assert_not_called()


@pytest.mark.parametrize(("suffix", "tags"), [
    ("", ""),
    ("<!-- keywords: 技术调研 | 证据优先 -->", "技术调研 | 证据优先"),
    ("<!-- keywords: 只有开头", ""),
    ("<!-- keywords: 16 | -->", ""),
])
def test_optional_profile_keywords_do_not_gate_markdown(suffix, tags):
    merger = Mock()
    merger.merge.return_value = "## 人物档案\n维护记忆服务。\n" + suffix
    scope = Scope(org="local", user="developer")
    access = StorageAccessContext(actor=scope)
    store = Mock()
    store.profile_snapshot.return_value = profile_document.pack(
        "旧画像\n<!-- keywords: 以前的主题 -->", 1,
    )
    store.profile_input_window.return_value = (2, [scope])
    store.profile_inputs.return_value = [
        MemoryUnit(
            scope=scope, segments=[Segment(content="材料")],
            system_metadata={"project": "研发]\n[伪造标签"},
        ),
    ]

    summary = user_profile_summary.UserProfileSummary(merger, store)
    assert summary.summary(scope, list, lambda: None, access)
    published, _ = profile_document.unpack(store.publish_profile.call_args.args[1])
    assert profile_document.split_keywords(published) == ("## 人物档案\n维护记忆服务。\n", tags)
    merger.merge.assert_called_once_with("旧画像\n", ["[project=研发 伪造标签]材料"])


@pytest.mark.parametrize("destination", ["project", "team", "agent"])
def test_collective_diaries_are_excluded_from_personal_profile(destination):
    unit = MemoryUnit(system_metadata={
        "collective_destination": destination, "memory_class": "daily_memory", "shareable": True,
    })
    assert not profile_document.accepts_input(unit)
