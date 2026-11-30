"""召回注入块在拆分前被整段剔除，且不影响其余条目 ItemId。"""

from __future__ import annotations

import pytest

from jiuwen_memory_entry.local.sync.access import SourceAccess
from jiuwen_memory_entry.local.sync.grant import new_grant
from jiuwen_memory_entry.local.sync.readers import markdown_items, scan_markdown

pytestmark = pytest.mark.unit

_BLOCK = (
    "- 真事实\n"
    "<agent-memory-context>\n"
    "- 召回1\n"
    "- 召回2\n"
    "</agent-memory-context>\n"
    "- 另一事实"
)


def _access(root, types: set[str]) -> SourceAccess:
    return SourceAccess(new_grant([str(root)], types=types, target_space="init"))


def test_multi_item_context_block_is_dropped_before_split(tmp_path):
    path = tmp_path / "MEMORY.md"
    path.write_text(_BLOCK, encoding="utf-8")
    items = markdown_items(path, tmp_path, host="host", kind="fact")
    texts = [item.text for item in items]
    assert texts == ["真事实", "另一事实"], f"召回块整段被剔除: {texts}"
    joined = "\n".join(texts)
    assert "召回1" not in joined, "召回条目不应被当作独立记忆"
    assert "召回2" not in joined, "召回条目不应被当作独立记忆"
    assert "<agent-memory-context>" not in joined, "开标记字面量不应残留"
    assert "</agent-memory-context>" not in joined, "闭标记字面量不应残留"


def test_unclosed_marker_does_not_drop_following_items(tmp_path):
    path = tmp_path / "MEMORY.md"
    path.write_text("- 提到 <agent-memory-context> 标记\n- 后续事实", encoding="utf-8")

    items = markdown_items(path, tmp_path, host="host", kind="fact")

    texts = [item.text for item in items]
    assert any("后续事实" in text for text in texts), (
        f"未闭合标记不得吞掉其后的条目: {texts}"
    )


def test_item_ids_stable_when_block_removed(tmp_path):
    path = tmp_path / "MEMORY.md"
    path.write_text("- 真事实\n- 另一事实", encoding="utf-8")
    before = scan_markdown(
        _access(tmp_path, {"fact"}),
        path,
        host="host",
        kind="fact",
        collection="mem",
    )
    before_ids = {item.item_id.inner for item in before}

    path.write_text(_BLOCK, encoding="utf-8")
    after = scan_markdown(
        _access(tmp_path, {"fact"}),
        path,
        host="host",
        kind="fact",
        collection="mem",
    )
    after_ids = {item.item_id.inner for item in after}

    assert before_ids <= after_ids, "加入召回块后其余条目 ItemId 必须保持不变"
    assert len(after) == 2, "召回块不应产生额外条目"
