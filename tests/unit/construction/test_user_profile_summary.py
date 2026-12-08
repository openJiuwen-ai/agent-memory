# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Keep the published profile and cursor when any generated batch is invalid."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.construction.evolver_impl import user_profile_summary
from jiuwen_memory.storage.markdown_impl import profile_document
from jiuwen_memory.storage.security import StorageAccessContext

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "output", ["##", "## 用户画像", "用户画像\n---", "-", "1.", "<!-- note -->"],
)
@pytest.mark.parametrize("multiple_batches", [False, True])
def test_invalid_profile_batch_never_publishes(monkeypatch, output, multiple_batches):
    scope = Scope(org="local", user="developer")
    access = StorageAccessContext(actor=scope)
    previous = profile_document.pack("先给结论。\n", 7)
    store = Mock()
    store.profile_snapshot.return_value = previous
    store.profile_input_window.return_value = (9, [scope])
    store.profile_inputs.return_value = [SimpleNamespace(content="新事实甲")]
    replies = [output]
    if multiple_batches:
        monkeypatch.setattr(user_profile_summary, "_BATCH_CHARS", 4)
        store.profile_inputs.return_value.append(SimpleNamespace(content="新事实乙"))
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
    store.profile_inputs.return_value = [SimpleNamespace(content="偏好")]
    merger = Mock()
    merger.merge.return_value = "## 汇报\n- 先讲结论。"
    summary = user_profile_summary.UserProfileSummary(merger, store)

    assert summary.summary(scope, lambda scopes: scopes, lambda: None, access)
    store.publish_profile.assert_called_once_with(
        scope, profile_document.pack("## 汇报\n- 先讲结论。\n", 1), None, access=access,
    )
