# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""md 文件块解析共享逻辑：看门狗（``LocalWatchdog``）与 DomainStore（``edit_md_file``）
按同一口径从 md 文件读出 ``[(content_hash, content, block_index)]``。

口径对齐（文档记忆根设计 §D4 / 文档记忆根设计 §12.3-12.4）：

- md 块结构是 ``# {标题}\\n{正文}\\n\\n``（``LocalMarkdownStore._render_block``），单段 unit
  约束下一行正文 = 一个块 = 一个 content_hash 候选。
- 按块结构解析（块间空行切块、每块首行为标题、其余为正文），而非逐行遍历——``#`` 开头
  的标题行与 ``#`` 开头的正文行（如 ``#1 里程碑``）在文本上不可区分，只能靠块结构区分
  （标题是块首行，正文在块内首行之后）。正文行不判 ``#`` 前缀，算 sha256。标题内容对
  diff / hash 无影响（标题行在任何读回路径中不被解析，见 ``_render_block`` 注释）。
- content_hash 算法与影子索引 ``SqliteDocumentShadowIndex._content_hash`` 同口径
  （``sqlite_shadow_index.py``）：``sha256(content.encode("utf-8")).hexdigest()``，不归一化。
  read_md_file / edit_md_file 侧算 hash 必须用本口径，否则与 shadow 落库的 content_hash
  对不上、``find_unit_ids_by_content_hash`` 反查落空。

本模块是「md 文件 → (content_hash, content, block_index)」的唯一定义点，看门狗与
``CompositeDomainStore._supersede_shadow_for_md`` 共用，避免两处各自抄一份按块解析逻辑
产生口径分叉。
"""

from __future__ import annotations

import hashlib
import os
from typing import Any

from jiuwen_memory.common.errors import NotFoundError, PermissionDeniedError, ValidationError
from jiuwen_memory.common.type_def import COORDS_KEY, MD_TITLE_KEY, LifecycleState, MemoryUnit
from jiuwen_memory.common.type_def.memory import MD_BLOCK_RETIRED_KEY


def has_document_block(unit: MemoryUnit) -> bool:
    """An ordinary archive keeps its block, a Dreaming duplicate only keeps history."""
    if unit.lifecycle is LifecycleState.ARCHIVED:
        return unit.system_metadata.get(MD_BLOCK_RETIRED_KEY) is not True
    return unit.lifecycle is LifecycleState.ACTIVE


def memory_block_title(unit: MemoryUnit, *, daily: bool) -> str:
    """Resolve the heading used to render and identify a unit's Markdown block."""
    metadata = unit.system_metadata
    title = str(metadata.get(MD_TITLE_KEY) or "").strip()
    if not daily:
        return title
    coords = metadata.get(COORDS_KEY)
    if isinstance(coords, dict) and metadata.get("collective_destination") != "project":
        team = str(coords.get("team") or "").strip()
        if team:
            return team
    return " ".join(title.split())


def document_line(content: str) -> str:
    """Fold multiline text into the single line stored by document memory."""
    return " ".join(content.split()) if "\n" in content else content


def content_hash(content: str) -> str:
    """content 整段 sha256，不归一化。

    与 ``SqliteDocumentShadowIndex._content_hash``（``sqlite_shadow_index.py``）同口径——
    影子索引落库时对 ``segments[0].content`` 算此 hash 存进 ``memory_unit.content_hash`` 列，
    本函数算出的 hash 必须与之逐字节相等，``find_unit_ids_by_content_hash`` 才能命中。
    """
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def collect_blocks_from_text(
    text: str, *, first_line_is_title: bool = True, deduplicate: bool = True
) -> list[tuple[str, str, int]]:
    """从文本按块结构解析，返回 ``(content_hash, content, block_index)`` 列表。

    与 :func:`collect_md_blocks` 同口径（按空行切块、每块首行标题跳过、正文行算
    sha256、保序去重、带 block_index），区别仅在接收 ``str`` 而非 ``abs_path``——
    ``read_md_file``（``read_content`` 返回切片 ``str``）与 ``edit_md_file``（edit
    前后读全文 ``str``）拿到文本而非路径，共用本函数按块解析，不重复读文件。

    标题行与 ``#`` 开头的正文行不靠 ``#`` 前缀区分（那会把 ``#1 里程碑`` 等合法
    正文误当标题跳过），而是靠块结构区分：块首行是标题（跳过），块内首行之后的行
    是正文（不判 ``#`` 前缀）。无标题的裸正文块（用户手改直接加一行正文、块首非
    ``#``）整体视作正文；``#`` 开头的孤立单行（无正文）仍按标题跳过（与旧逐行
    口径一致——文本上无法区分「孤立标题」与「# 开头裸正文」）。

    代价/边界：当块粘连（删掉块间空行）或块首标题行之前被手加一行正文时，原标题行
    会沉到块中间、成为「块内首行之后」的正文行而被按正文算 hash 产出「标题原文幽灵
    unit」——这是「宁可多算、不可漏算」取舍的固有代价（见 文档记忆根设计「特殊场景与已知限制」），
    非缺陷；调用方若要避免，须求 md 块间空行完整。

    「块首行是标题」这个前提只在文本从块边界起读时成立。``read_md_file`` 的
    ``line_range`` 切片起点不一定落在块边界——切片首行可能是上一块以 ``#`` 开头的
    正文行（如 ``#1 里程碑``），若仍按标题跳过会整行丢弃、缺 content_hash，导致
    ``find_unit_ids_by_content_hash`` 反查落空、该 unit 在读取路径上被判「不存在/
    待删」。故切片调用方传 ``first_line_is_title=False`` 声明「首块首行不当作标题」：
    宁可把可能是标题的首行多算成正文（标题 hash 反查落空是空集、无害），也不漏算
    正文行。首块之后的块都落在空行切出的真实块边界上，首行角色恢复为标题（本函数
    会在 flush 第一个块后把该 flag 重置为 True）。
    """
    result: list[tuple[str, str, int]] = []
    seen: set[str] | None = set() if deduplicate else None
    block: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            if block:
                _append_block(block, result, seen, first_line_is_title)
                first_line_is_title = True  # 空行之后的块首行必落在真实块边界
                block = []
            continue
        block.append(line)
    if block:
        _append_block(block, result, seen, first_line_is_title)
    return result


def _append_block(
    block: list[str],
    result: list[tuple[str, str, int]],
    seen: set[str] | None,
    first_line_is_title: bool,
) -> None:
    """把一个块内的正文行逐行算 hash 追加进 result。

    ``first_line_is_title`` 为真且 block 首行以 ``#`` 开头时，首行视作标题，取
    ``block[1:]`` 作正文；否则整个 block 都是正文（裸正文块，或切片首块声明
    ``first_line_is_title=False`` 的情况）。正文行不判 ``#`` 前缀，与
    :func:`collect_blocks_from_text` 的块结构口径一致。
    """
    body = block[1:] if first_line_is_title and block[0].startswith("#") else block
    for line in body:
        ch = content_hash(line)
        if seen is not None:
            if ch in seen:
                continue
            seen.add(ch)
        result.append((ch, line, len(result)))


def collect_md_blocks(abs_path: str, *, deduplicate: bool = True) -> list[tuple[str, str, int]]:
    """读 md 文件按块结构解析，返回 ``(content_hash, content, block_index)`` 列表。

    与 :func:`collect_blocks_from_text` 同口径（按空行切块、跳过块首标题行、正文行算
    sha256、保序去重），区别仅在多带 ``block_index``（正文行从 0 起的序号）——供
    ``_supersede_shadow_for_md`` 做跨块对齐（D4.1：替换前后块数一致时按 block_index 一一
    继承对应旧 unit 的元数据）。

    保序、去重（同一 content_hash 只保留首条，后续重复正文行跳过），避免同文件内重复
    正文行被当作多条新块重复建 unit。

    文件不存在视为「无正文块」返回空列表——调用方（看门狗 deleted=True / DomainStore
    容错）按空列表 diff 出「全删」语义，与看门狗 ``deleted=True`` 分支一致。需要区分
    「文件不存在」与「文件为空」的调用方自行先做 ``os.path.isfile`` 判断；本函数对不存在
    文件返回空列表（容错口径，与看门狗 ``os.path.isfile`` 守卫一致），不抛 NotFoundError——
    避免 edit_md_file 在「首次创建后被看门狗抢先同步」的竞态下误抛错。

    :param abs_path: md 文件绝对路径（调用方已 ``_safe_abs_path`` 校验不逃逸 root）。
    """
    if not os.path.isfile(abs_path):
        return []
    with open(abs_path, encoding="utf-8") as fh:
        text = fh.read()
    return collect_blocks_from_text(text, deduplicate=deduplicate)


def edited_document_text(text: str, md_basename: str, old_text: str, new_text: str) -> str:
    """Build the candidate after the caller has verified one exact occurrence."""
    out = text.replace(old_text, new_text, 1)
    # 文件工具通常只传正文；沿用旧事实标题会让 USER.md 显示相互矛盾的内容。
    # 仅处理块结构未变、正文单行且标题未被显式编辑的情形；daily 标题是团队名。
    if md_basename not in ("USER.md", "MEMORY.md") or "\n" in old_text:
        return out
    old_blocks = text.split("\n\n")
    new_blocks = out.split("\n\n")
    if len(old_blocks) != len(new_blocks):
        return out
    return "\n\n".join(
        _sync_edited_title(before, after) for before, after in zip(old_blocks, new_blocks)
    )


def _sync_edited_title(before: str, after: str) -> str:
    old_parts = before.split("\n")
    new_parts = after.split("\n")
    if len(old_parts) != 2 or len(new_parts) != 2:
        return after
    old_heading, old_body = old_parts
    new_heading, new_body = new_parts
    if old_heading != new_heading or not old_heading.startswith("# "):
        return after
    title = old_heading[2:].strip()
    if not title or not new_body.strip() or old_body == new_body:
        return after
    return f"# {_replace_title_fact(title, old_body, new_body)}\n{new_body}"


def _replace_title_fact(title: str, old_body: str, new_body: str) -> str:
    prefix_len = 0
    while prefix_len < min(len(old_body), len(new_body)):
        if old_body[prefix_len] != new_body[prefix_len]:
            break
        prefix_len += 1
    suffix_len = 0
    while suffix_len < min(len(old_body), len(new_body)) - prefix_len:
        if old_body[-suffix_len - 1] != new_body[-suffix_len - 1]:
            break
        suffix_len += 1
    old_end = len(old_body) - suffix_len
    new_end = len(new_body) - suffix_len
    context_budget = len(title) - (old_end - prefix_len)
    candidates: list[tuple[int, str, str]] = []
    for left_len in range(min(prefix_len, max(context_budget, 0)) + 1):
        max_right = min(suffix_len, max(context_budget - left_len, 0))
        for right_len in range(max_right + 1):
            start = prefix_len - left_len
            original = old_body[start:old_end + right_len]
            if not original or title.count(original) != 1:
                continue
            replacement = new_body[start:new_end + right_len]
            candidates.append((len(original), original, replacement))
    if candidates:
        _, original, replacement = max(candidates)
        return title.replace(original, replacement, 1)
    # “居住地”等概括性标题不含旧事实，无需随正文改写。
    return title


def build_block_units(  # noqa: ARG001  — 保留 kwargs 供未来扩展，当前签名稳定即可
    md_filename: str,
    blocks: list[tuple[str, str, int]],
    scope: Any,
    **kwargs: Any,
) -> list:
    """占位：块 → MemoryUnit 的构造留给 DomainStore（依赖 ``MemoryUnit`` 等类型_def 导入）。

    本函数仅为未来把看门狗 ``_build_unit`` 也收进共享模块预留入口；当前
    ``_supersede_shadow_for_md`` 的「继承式 SUPERSEDE」新 unit 构造需要继承旧 unit 的完整
    元数据（``deepcopy`` 旧 unit + 换 segments + 新 id + supersedes），与看门狗 ``_build_unit``
    的「从路径反推缺省元数据」是两套不同构造逻辑，暂不共用。Step 1 只提取
    ``content_hash`` / ``collect_md_blocks`` 这两个无类型_def 依赖的纯函数。
    """
    raise NotImplementedError(
        "build_block_units 留待后续提取；当前看门狗 _build_unit 与 edit_md_file 的"
        "继承式构造是两套逻辑，未合并到共享模块。"
    )


def edited_block_hashes(text: str, old_text: str) -> set[str]:
    """Return every block touched by an edit, including headings and shared separators."""
    if not isinstance(old_text, str) or not old_text:
        raise ValidationError("Document edit requires non-empty old_text")
    occurrences = text.count(old_text)
    if not occurrences:
        raise NotFoundError("Document edit text not found")
    if occurrences != 1:
        raise ValidationError("Document edit text is not unique")
    start = text.index(old_text)
    end = start + len(old_text)
    hashes: set[str] = set()
    offset = 0
    for block in text.split("\n\n"):
        block_end = offset + len(block)
        # Editing a separator can merge two blocks: both owners must permit the edit.
        if block.strip() and start < block_end + 2 and end > max(0, offset - 2):
            parsed = collect_blocks_from_text(block)
            if not parsed:
                raise PermissionDeniedError("Cannot establish document block ownership")
            hashes.update(block_hash for block_hash, _, _ in parsed)
        offset = block_end + 2
    if not hashes:
        raise PermissionDeniedError("Cannot establish document block ownership")
    return hashes
