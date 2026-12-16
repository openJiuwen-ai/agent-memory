"""文档看门狗（``LocalWatchdog``）——md 路径反推与 unit 粒度增量同步。

看门狗监听 md 变更，把用户手改同步进影子索引：``_sync_one`` 拿旧 (unit_id, content_hash)
与按行算出的新 hash diff，只动变化的 unit（删旧 + 建新，unit 粒度而非整文件重建）。失效方向：

- md 路径反推 project/category 错（如 USER.md 误判进 project 子目录）→ 新建 unit 落错
  归属坐标，召回按 project 隔离丢失。
- ``collect_blocks_from_text`` 未跳过块首标题行 / 空行 → 把标题当正文建幽灵 unit、空行
  参与 hash diff 制造假漂移。
- 整文件重建（而非 unit 粒度）会丢失其他 unit 的 id，破坏 supersedes 版本链（F07 §12）。

本文件测纯函数与 ``_sync_one`` 的三类 diff（纯新增 / 纯删除 / 改一行换 id）。
"""

from __future__ import annotations

# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
import hashlib
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from jiuwen_memory.common.tokenizer.tokenizer_impl.whitespace_tokenizer import (
    WhitespaceTokenizer,
)
from jiuwen_memory.common.type_def import (
    COORDS_KEY,
    MD_FILENAME_KEY,
    MEMORY_CLASS_KEY,
    FilterClause,
    FilterGroup,
    FilterLogic,
    FilterOp,
    LifecycleState,
    MemoryUnit,
    Scope,
    Segment,
    Temporal,
)
from jiuwen_memory.storage.markdown_impl._md_blocks import (
    collect_blocks_from_text,
    collect_md_blocks,
    content_hash,
)
from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import SqliteDocumentShadowIndex
from jiuwen_memory.storage.sync_gate import document_operation
from jiuwen_memory.storage.types import TextQuery
from jiuwen_memory.storage.watchdog_impl import local_watchdog
from jiuwen_memory.storage.watchdog_impl.local_watchdog import (
    LocalWatchdog,
    _class_from_md_path,
    _is_watched_md,
    _project_from_md_path,
)

pytestmark = pytest.mark.unit

SCOPE = Scope(org="acme")


def _watchdog(tmp_path) -> LocalWatchdog:
    return LocalWatchdog(
        shadow=SqliteDocumentShadowIndex(
            db_path=str(tmp_path / "shadow.db"), tokenizer=WhitespaceTokenizer()
        ),
        markdown_root=str(tmp_path),
        scope=SCOPE,
    )


# -- md 路径反推 ------------------------------------------------------------- #


def test_content_hash_matches_shadow_index_sha256() -> None:
    assert content_hash("hello") == hashlib.sha256(b"hello").hexdigest()


def test_project_from_md_path_scopes_into_project() -> None:
    """有 project 的记忆：``memory/{project}/...`` 第二段即 project。"""
    assert _project_from_md_path("memory/p1/MEMORY.md") == "p1"
    assert _project_from_md_path("memory/p1/daily_memory/2026-09-01.md") == "p1"
    assert _project_from_md_path(r"memory\p1\MEMORY.md") == "p1"  # 反斜杠归一


@pytest.mark.parametrize(
    "path",
    [
        "USER.md",  # root 顶层用户画像
        "memory/USER.md",  # 历史路径形态（USER.md 上移前）
        "memory/MEMORY.md",  # 无 project long_term（memory 根下，跨项目可见）
        "memory/daily_memory/2026-10-26.md",  # 无 project daily（daily_memory 目录非 project）
        "memory/p1",  # 裸目录不是合法 md_filename（事件必带文件名）
        "other/file.md",  # 未知形态
    ],
)
def test_project_from_md_path_projectless_falls_back_to_empty(path: str) -> None:
    """无 project 的路径不误把文件名/目录名当 project，落空串（跨项目可见）。"""
    assert _project_from_md_path(path) == ""


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("memory/p1/daily_memory/x.md", "daily_memory"),
        ("memory/USER.md", "user_profile"),
        ("USER.md", "user_profile"),  # root 顶层（USER.md 上移后实际形态）
        ("memory/p1/MEMORY.md", "long_term_memory"),
        ("memory/p1/unknown.md", "long_term_memory"),  # 未知兜底
    ],
)
def test_class_from_md_path_maps_file_to_memory_class(path: str, expected: str) -> None:
    assert _class_from_md_path(path) == expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("memory/USER.md", True),
        ("USER.md", True),  # root 顶层（USER.md 上移后实际形态）
        ("memory/p1/MEMORY.md", True),
        ("MEMORY.md", True),
        ("memory/p1/daily_memory/2026-09-30.md", True),
        ("2026-09-30.md", True),
        (r"memory\p1\MEMORY.md", True),  # 反斜杠归一
        ("memory/p1/notes.md", False),
        ("README.md", False),
        ("memory/foo.md", False),
        ("2026-9-30.md", False),  # 月/日非两位，不符 YYYY-MM-DD.md
        ("20260930.md", False),
        ("memory/p1/MEMORY.txt", False),  # 非 md
        ("memory/.shadow/shadow.db", False),
    ],
)
def test_is_watched_md_recognizes_only_memory_files(path: str, expected: bool) -> None:
    """看门狗只认 USER.md / MEMORY.md / YYYY-MM-DD.md 三类记忆文件，其余忽略。"""
    assert _is_watched_md(path) is expected


# -- 按行收集 ---------------------------------------------------------------- #


def test_collect_new_contents_skips_titles_blanks_and_dedups(tmp_path) -> None:
    md = tmp_path / "memory" / "p1" / "MEMORY.md"
    md.parent.mkdir(parents=True)
    # 含 # 开头正文行（#1 里程碑）——块首 # 行是标题（跳过）、块内 # 行是正文（不判 # 前缀）。
    # 旧逐行遍历会把 #1 里程碑 也当标题跳过，本用例数据直接锁死「块首=标题、块内其余=正文」。
    md.write_text(
        "# title\n#1 里程碑\n\n# title2\nworld\n\n# title3\n#1 里程碑\n",
        encoding="utf-8",
    )

    # collect_md_blocks 返回三元组 (hash, content, block_index)，取前两元；口径（按块
    # 结构跳过块首标题行/空行、去重、保序）——# 开头正文行不再被当标题跳过。
    result = collect_md_blocks(str(md))
    pairs = [(h, c) for h, c, _ in result]

    # 块首 # 行（# title/# title2/# title3）跳过；块内 # 正文行（#1 里程碑）保留；
    # 裸正文块（world）保留；重复的 #1 里程碑去重；保序
    assert [content for _, content in pairs] == ["#1 里程碑", "world"]
    assert [h for h, _ in pairs] == [content_hash("#1 里程碑"), content_hash("world")]


def test_collect_blocks_from_text_first_line_is_title_false(tmp_path) -> None:
    """切片首行是 ``#`` 开头正文行时，``first_line_is_title=False`` 不把该行当标题丢弃。

    复现 committer 意见的失败模式：``read_md_file`` 的 ``line_range`` 切片起点不一定落在
    块边界，首行可能是上一块以 ``#`` 开头的正文行（如 ``#1 里程碑``）。默认口径（首块首行
    视作标题）会整行丢弃、缺 hash 反查落空；声明 ``first_line_is_title=False`` 后该行算作
    正文进入 result，hash 匹配得上完整块。
    """
    # 模拟 line_range 切片：首行是 # 开头正文行，其后跟一个完整块（标题 + 正文）。
    text = "#1 里程碑\n\n# 标题\nsecond memory\n"
    blocks = collect_blocks_from_text(text, first_line_is_title=False)
    contents = [c for _, c, _ in blocks]
    # 首块首行没被当标题丢掉；第二个完整块的标题行仍被正常跳过
    assert contents == ["#1 里程碑", "second memory"]
    hashes = [h for h, _, _ in blocks]
    assert hashes == [content_hash("#1 里程碑"), content_hash("second memory")]


def test_collect_blocks_from_text_default_keeps_title_skipped(tmp_path) -> None:
    """默认口径（全文读）：首行是标题仍按标题跳过，行为不回退。"""
    text = "# 标题\n#1 里程碑\n"
    blocks = collect_blocks_from_text(text)
    # 默认 first_line_is_title=True：首块首行 "# 标题" 是标题被跳过，正文 "#1 里程碑" 保留
    assert [c for _, c, _ in blocks] == ["#1 里程碑"]


def test_collect_blocks_title_sinks_to_content_when_blocks_merge(tmp_path) -> None:
    """块粘连（删块间空行）后原标题沉到块中间，被当正文产出——幽灵 unit 的已知代价。

    按块结构解析的「块首=标题、块内其余=正文」靠块结构判定、不靠 ``#`` 前缀。删掉
    块间空行（或块首标题行前手加一行正文）后，下一块标题行会沉到上一块内、成为
    「块内首行之后」的正文行，按正文算 hash 产出「标题原文」——这是「宁可多算、
    不可漏算」取舍的固有代价，本用例固化该契约，防止后人改回逐行跳过让 ``#`` 正文
    再次被静默丢弃。
    """
    # 两块粘连：原本 "# t2" 是块首标题（跳过），删空行后沉到块中间变成正文
    text = "# t1\ncontent1\n# t2\ncontent2\n"
    blocks = collect_blocks_from_text(text)
    # 单个粘连块：block[0]="# t1" 是标题跳过，其余三行全是正文（含沉中间的 # t2）
    assert [c for _, c, _ in blocks] == ["content1", "# t2", "content2"]


# -- 建 unit 缺省元数据 ------------------------------------------------------ #


def test_build_unit_derives_coords_and_class_from_md_path(tmp_path) -> None:
    wd = _watchdog(tmp_path)
    unit = wd._build_unit("memory/p1/MEMORY.md", "hello world", SCOPE)

    assert unit.scope is SCOPE
    assert unit.segments[0].content == "hello world"
    assert unit.system_metadata[COORDS_KEY] == {"project": "p1"}
    assert unit.system_metadata[MEMORY_CLASS_KEY] == "long_term_memory"
    assert unit.system_metadata[MD_FILENAME_KEY] == "memory/p1/MEMORY.md"
    assert unit.provenance == ["watchdog_sync"]


# -- 相对路径转换 ------------------------------------------------------------ #


def test_to_rel_path_normalizes_into_memory_prefix(tmp_path) -> None:
    wd = _watchdog(tmp_path)
    abs_path = str(tmp_path / "memory" / "p1" / "MEMORY.md")
    assert wd._to_rel_path(abs_path) == "memory/p1/MEMORY.md"


def test_to_rel_path_rejects_escape(tmp_path) -> None:
    wd = _watchdog(tmp_path)
    outside = os.path.join(str(tmp_path), "..", "other.md")
    assert wd._to_rel_path(outside) is None


def test_to_rel_path_normalizes_symlinked_root_and_rejects_symlink_escape(tmp_path) -> None:
    """根路径经软链传入（如 macOS /tmp → /private/tmp）时，与真实路径回调同口径归一。"""
    real_root = tmp_path / "real_root"
    (real_root / "memory" / "p1").mkdir(parents=True)
    md_file = real_root / "memory" / "p1" / "MEMORY.md"
    md_file.write_text("# t\nhello\n", encoding="utf-8")

    link_root = tmp_path / "link_root"
    os.symlink(real_root, link_root)

    wd = LocalWatchdog(
        shadow=SqliteDocumentShadowIndex(
            db_path=str(tmp_path / "shadow.db"), tokenizer=WhitespaceTokenizer()
        ),
        markdown_root=str(link_root),
        scope=SCOPE,
    )
    # 回调传入 realpath（模拟 macOS FSEvents 返回 /private/tmp/...）
    assert wd._to_rel_path(str(md_file.resolve())) == "memory/p1/MEMORY.md"
    # 删除事件叶文件已不存在时，父目录软链仍正确归一
    deleted_path = str((real_root / "USER.md").resolve())
    assert wd._to_rel_path(deleted_path) == "USER.md"
    # 根目录自身不是文件，应忽略
    assert wd._to_rel_path(str(real_root.resolve())) is None
    # 目录内指向外部文件的软链应被拒绝
    outside = tmp_path / "outside.md"
    outside.write_text("# t\nsecret\n", encoding="utf-8")
    escape_link = real_root / "USER.md"
    os.symlink(outside, escape_link)
    assert wd._to_rel_path(str(escape_link)) is None


# -- _sync_one 增量同步 ------------------------------------------------------ #


def test_sync_one_inserts_new_lines(tmp_path) -> None:
    """md 出现影子索引没有的行 → 建新 unit（纯新增）。"""
    wd = _watchdog(tmp_path)
    md = tmp_path / "memory" / "p1" / "MEMORY.md"
    md.parent.mkdir(parents=True)
    md.write_text("# t\nhello world\n\n", encoding="utf-8")

    wd._sync_one("memory/p1/MEMORY.md", deleted=False)

    indexed = wd._shadow.list_units_by_md(SCOPE, "memory/p1/MEMORY.md")
    units = wd._shadow.get_units(SCOPE, [unit_id for unit_id, _hash in indexed])
    assert [u.segments[0].content for u in units] == ["hello world"]


def test_sync_one_indexes_hash_leading_content(tmp_path) -> None:
    """# 开头正文行（块内非首行）经看门狗对账仍被索引，不被当标题丢弃。

    端到端覆盖 PR 缺陷：旧逐行遍历把 ``#1 里程碑`` 当标题跳过 → 影子索引无此 unit →
    记忆从检索丢失。按块结构解析后，块首 ``# t`` 是标题跳过、块内 ``#1 里程碑`` 是
    正文算 hash 建 unit——索引里必须能读到这条记忆。
    """
    wd = _watchdog(tmp_path)
    md = tmp_path / "memory" / "p1" / "MEMORY.md"
    md.parent.mkdir(parents=True)
    md.write_text("# t\n#1 里程碑\n\n", encoding="utf-8")

    wd._sync_one("memory/p1/MEMORY.md", deleted=False)

    indexed = wd._shadow.list_units_by_md(SCOPE, "memory/p1/MEMORY.md")
    units = wd._shadow.get_units(SCOPE, [unit_id for unit_id, _hash in indexed])
    assert [u.segments[0].content for u in units] == ["#1 里程碑"]


def test_sync_one_deletes_removed_lines(tmp_path) -> None:
    """md 删除影子索引登记的行 → 删对应 unit（纯删除）。"""
    wd = _watchdog(tmp_path)
    md_filename = "memory/p1/MEMORY.md"
    old = MemoryUnit(
        id="u1",
        scope=SCOPE,
        segments=[Segment(content="gone content")],
        system_metadata={MD_FILENAME_KEY: md_filename},
    )
    wd._shadow.insert_units(SCOPE, [old])
    # md 文件空（对应行已删）
    md = tmp_path / "memory" / "p1" / "MEMORY.md"
    md.parent.mkdir(parents=True)
    md.write_text("", encoding="utf-8")

    wd._sync_one(md_filename, deleted=False)

    assert wd._shadow.get_units(SCOPE, ["u1"]) == []


def test_sync_one_replaces_changed_line_with_new_id(tmp_path) -> None:
    """改一行 → 旧 hash 消失 + 新 hash 出现 → 删旧 unit + 建新 unit（新 id）。"""
    wd = _watchdog(tmp_path)
    md_filename = "memory/p1/MEMORY.md"
    old = MemoryUnit(
        id="u-old",
        scope=SCOPE,
        segments=[Segment(content="old content")],
        system_metadata={MD_FILENAME_KEY: md_filename},
    )
    wd._shadow.insert_units(SCOPE, [old])
    md = tmp_path / "memory" / "p1" / "MEMORY.md"
    md.parent.mkdir(parents=True)
    md.write_text("# t\nnew content\n\n", encoding="utf-8")

    wd._sync_one(md_filename, deleted=False)

    assert wd._shadow.get_units(SCOPE, ["u-old"]) == []
    remaining = wd._shadow.list_units_by_md(SCOPE, md_filename)
    assert len(remaining) == 1
    new_units = wd._shadow.get_units(SCOPE, [remaining[0][0]])
    assert new_units[0].segments[0].content == "new content"
    assert new_units[0].id != "u-old"  # 新 uuid，不保留旧 id


@pytest.mark.parametrize(
    "retired_lifecycle",
    [LifecycleState.FORGOTTEN, LifecycleState.ARCHIVED, LifecycleState.SUPERSEDED],
)
def test_sync_one_does_not_reinsert_retired_block(tmp_path, retired_lifecycle) -> None:
    """归档/遗忘/取代后 md 残留块不重插：diff 两侧基准不同（delete 认 active / insert 认全集）。

    FORGET/ARCHIVE 只改 lifecycle + remove(SOFT)（md 不删块）、SUPERSEDE 的 remove_content
    未命中也会留块——shadow 里该行 lifecycle 非 active 但 content_hash 仍在。若 insert 侧
    只用 active 集合作「已知块」扣除，会把残留块重插为 active 重复行（遗忘语义失效 +
    内容重复）——全集扣除命中历史行、跳过 insert。
    """
    wd = _watchdog(tmp_path)
    md_filename = "memory/p1/MEMORY.md"
    content = "retired content"
    # 残留：行 lifecycle 非 active，md 块仍在文件里（非破坏式遗忘 / SUPERSEDE 漂移）
    wd._shadow.insert_units(
        SCOPE,
        [
            MemoryUnit(
                id="u-retired",
                scope=SCOPE,
                lifecycle=retired_lifecycle,
                segments=[Segment(content=content)],
                system_metadata={MD_FILENAME_KEY: md_filename},
            ),
        ],
    )
    md = tmp_path / "memory" / "p1" / "MEMORY.md"
    md.parent.mkdir(parents=True)
    md.write_text(f"# t\n{content}\n\n", encoding="utf-8")

    wd._sync_one(md_filename, deleted=False)

    # 不重插：全集仍只有原 retired 行（旧代码会多出一条 active 重复行）
    remaining = wd._shadow.list_units_by_md(SCOPE, md_filename)
    assert [uid for uid, _ in remaining] == ["u-retired"]
    unit = wd._shadow.get_units(SCOPE, ["u-retired"])[0]
    assert unit.lifecycle == retired_lifecycle


def test_sync_one_does_not_physically_delete_superseded_row(tmp_path) -> None:
    """SUPERSEDE 后 md 已删旧块：看门狗对账不得物理删 SUPERSEDED 旧版行（修复目标本身）。

    旧行 lifecycle=SUPERSEDED、md 已无其块（remove_content 删掉），是正确终态而非
    「用户手删」删除信号。delete 侧只认 active 行 → SUPERSEDED 行不进 to_delete，
    版本链/as_of 不因看门狗对账断裂。
    """
    wd = _watchdog(tmp_path)
    md_filename = "memory/p1/MEMORY.md"
    wd._shadow.insert_units(
        SCOPE,
        [
            MemoryUnit(
                id="u-superseded",
                scope=SCOPE,
                lifecycle=LifecycleState.SUPERSEDED,
                segments=[Segment(content="old content")],
                system_metadata={MD_FILENAME_KEY: md_filename},
            ),
        ],
    )
    # md 已无旧块（SUPERSEDE 的 remove_content 已删），只有空文件
    md = tmp_path / "memory" / "p1" / "MEMORY.md"
    md.parent.mkdir(parents=True)
    md.write_text("", encoding="utf-8")

    wd._sync_one(md_filename, deleted=False)

    # SUPERSEDED 行保留（不物理删），版本链/as_of 不断
    remaining = wd._shadow.list_units_by_md(SCOPE, md_filename)
    assert [uid for uid, _ in remaining] == ["u-superseded"]
    assert wd._shadow.get_units(SCOPE, ["u-superseded"])[0].lifecycle == LifecycleState.SUPERSEDED


def test_sync_removes_all_active_copies_of_missing_body(tmp_path):
    wd = _watchdog(tmp_path)
    try:
        units = [
            wd._build_unit("USER.md", "duplicate", Scope(org="org", user=user))
            for user in ("a", "b", "c")
        ]
        units[-1].lifecycle = LifecycleState.ARCHIVED
        wd._shadow.insert_units(SCOPE, units)
        assert wd._sync_one("USER.md", True)
        assert wd._shadow.list_units_by_md(SCOPE, "USER.md") == [
            (units[-1].id, content_hash("duplicate"))
        ]
    finally:
        wd._shadow.close()


def test_single_replacement_cannot_reuse_empty_owner(tmp_path):
    wd = _watchdog(tmp_path)
    try:
        old = wd._build_unit("USER.md", "old", Scope())
        wd._shadow.insert_units(Scope(), [old])
        (tmp_path / "USER.md").write_text("# title\nnew\n", encoding="utf-8")
        assert wd._sync_one("USER.md", False)
        assert wd._shadow.list_units_by_md(SCOPE, "USER.md") == []
        assert wd._shadow.unowned_hashes_by_md(SCOPE, "USER.md") == {content_hash("new")}
    finally:
        wd._shadow.close()


def test_reimport_does_not_revive_legacy_copy_or_block_other_edits(tmp_path):
    wd = _watchdog(tmp_path)
    shadow = wd._shadow
    path = tmp_path / "USER.md"
    try:
        old = wd._build_unit(path.name, "legacy", Scope())
        copy = wd._build_unit(path.name, "legacy", SCOPE)
        real = wd._build_unit(path.name, "owned", SCOPE)
        shadow.insert_units(Scope(), [old])
        legacy = "# old\nlegacy\n\n"
        path.write_text(legacy, encoding="utf-8")
        wd.reconcile_all()
        shadow.insert_units(SCOPE, [copy, real])
        path.write_text(legacy * 2 + "# fact\nedited\n\n", encoding="utf-8")
        assert wd._sync_one(path.name, False)
        shadow.delete_units(SCOPE, [copy.id])
        path.write_text(legacy + "# fact\nedited\n\n", encoding="utf-8")
        assert not wd._sync_one(path.name, False)
        assert [h for _, h in shadow.list_units_by_md(SCOPE, path.name)] == [
            content_hash("edited")
        ]
        assert shadow.unowned_hashes_by_md(SCOPE, path.name) == {content_hash("legacy")}
    finally:
        shadow.close()


@pytest.mark.parametrize("copies", [1, 2])
def test_overlapping_unowned_copy_edit_or_independent_append(tmp_path, copies):
    wd = _watchdog(tmp_path)
    shadow = wd._shadow
    path = tmp_path / "USER.md"
    try:
        shadow.update_unowned_hashes_by_md(
            SCOPE, path.name, add={content_hash("same")}, remove=set(),
        )
        shadow.insert_units(SCOPE, [wd._build_unit(path.name, "same", SCOPE)])
        path.write_text("# old\nsame\n\n" * copies + "# next\nother\n\n", encoding="utf-8")
        assert wd.reconcile_all() == (1 if copies == 2 else 0)
        owned = {unit.content for unit in shadow.document_units(path.name)}
        assert owned == ({"same", "other"} if copies == 2 else {"same"})
        unowned = shadow.unowned_hashes_by_md(SCOPE, path.name)
        assert (content_hash("other") in unowned) == (copies == 1)
        assert wd.reconcile_all() == 0
    finally:
        shadow.close()


def test_sync_one_noop_when_in_sync(tmp_path) -> None:
    """md 与索引一致时无事可做，不产生额外 insert/delete。"""
    wd = _watchdog(tmp_path)
    md = tmp_path / "memory" / "p1" / "MEMORY.md"
    md.parent.mkdir(parents=True)
    md.write_text("# t\nhello\n\n", encoding="utf-8")

    wd._sync_one("memory/p1/MEMORY.md", deleted=False)  # 首次 insert
    before = wd._shadow.list_units_by_md(SCOPE, "memory/p1/MEMORY.md")
    wd._sync_one("memory/p1/MEMORY.md", deleted=False)  # 再次：无漂移
    after = wd._shadow.list_units_by_md(SCOPE, "memory/p1/MEMORY.md")

    assert before == after


def test_sync_one_deleted_flag_drops_all_units(tmp_path) -> None:
    """文件删除（deleted=True）→ 该文件所有 unit 全删。"""
    wd = _watchdog(tmp_path)
    md_filename = "memory/p1/MEMORY.md"
    wd._shadow.insert_units(
        SCOPE,
        [
            MemoryUnit(
                id="u1", scope=SCOPE, segments=[Segment(content="a")],
                system_metadata={MD_FILENAME_KEY: md_filename},
            ),
            MemoryUnit(
                id="u2", scope=SCOPE, segments=[Segment(content="b")],
                system_metadata={MD_FILENAME_KEY: md_filename},
            ),
        ],
    )

    wd._sync_one(md_filename, deleted=True)

    assert wd._shadow.get_units(SCOPE, ["u1", "u2"]) == []


# -- 生命周期：started 契约 + stop→start 复位 _closed ------------------------- #


def test_started_reflects_lifecycle_and_stop_start_resets_closed(tmp_path) -> None:
    """``started`` 契约（start→True / stop→False）；stop 后再次 start 复位 ``_closed``。

    若不复位，observer 线程重建但 ``_schedule_sync/_arm_timer/_fire_sync`` 全被
    ``_closed`` 拦截 → 事件全部丢弃（半僵尸）。
    """
    import asyncio

    wd = _watchdog(tmp_path)
    assert wd.started is False

    async def run() -> None:
        wd.start()
        assert wd.started is True
        assert wd._closed is False
        wd.stop()
        assert wd.started is False
        assert wd._closed is True
        # stop 后再次 start：_closed 复位、started 恢复
        wd.start()
        assert wd.started is True
        assert wd._closed is False
        wd.stop()

    asyncio.run(run())
    assert wd.started is False


@pytest.mark.parametrize("replace_all", [False, True])
def test_sync_one_inherits_scope_from_latest(tmp_path, replace_all) -> None:
    """sync 补登的 unit 继承该 md 最新一条 unit 的 scope（修正 scope 原生隔离下补登可见性）。

    历史 unit 落 scope_a，手动改 md 加新行 → 看门狗补登的新 unit 应继承 scope_a
    （非看门狗的空 Scope），scope_a 的召回能拉到补登 unit。
    """
    wd = _watchdog(tmp_path)
    md_filename = "memory/p1/MEMORY.md"
    # 历史 unit 落 scope_a（wd.scope 是 SCOPE=Scope(org="acme")，这里另造一个区分）
    scope_a = Scope(org="acme", user="a")
    old = MemoryUnit(
        id="u-old",
        scope=scope_a,
        segments=[Segment(content="old content")],
        system_metadata={MD_FILENAME_KEY: md_filename},
    )
    wd._shadow.insert_units(scope_a, [old])
    # md 文件加新行（看门狗补登）
    md = tmp_path / "memory" / "p1" / "MEMORY.md"
    md.parent.mkdir(parents=True)
    previous = "" if replace_all else "old content\n"
    md.write_text(f"# t\n{previous}new line\n\n", encoding="utf-8")

    wd._sync_one(md_filename, deleted=False)

    # 补登的 unit scope 继承 scope_a（非空 Scope）
    remaining = wd._shadow.list_units_by_md(scope_a, md_filename)
    new_ids = [uid for uid, _ in remaining if uid != "u-old"]
    assert len(new_ids) == 1
    new_unit = wd._shadow.get_units(scope_a, new_ids)[0]
    assert new_unit.segments[0].content == "new line"
    assert new_unit.scope == scope_a  # 继承，非空 Scope
    """watchdog 经 StoreManager 端口取 shadow，与 CompositeDomainStore 是同一实例（读写同源）。

    换 markdown_store / shadow_index 具名实例不再静默断链；markdown root 来自
    MarkdownStore.root（晚绑定解析值），非跨 namespace 摸 params.root。
    """
    from jiuwen_memory.common.bootstrap import register_plugins
    from jiuwen_memory.config.context import AssemblyContext
    from jiuwen_memory.storage import bootstrap as sb
    from jiuwen_memory.storage.store_manager import StoreManagerProducer
    from jiuwen_memory.storage.watchdog import WatchdogProducer

    sb.register_backends()
    register_plugins()
    StoreManagerProducer.reset_all()

    ctx = AssemblyContext.from_dict({
        "globals": {"write_document": True},
        "kv_store": {"default": "memory"},
        "markdown_store": {"default": {"target": "local", "params": {"root": str(tmp_path)}}},
        "shadow_index": {"default": {"target": "sqlite"}},
        "store_manager": {"default": {"target": "composite", "params": {
            "domain_stores": {"default": {"kv_store": "default"}},
        }}},
    })
    manager = StoreManagerProducer.build_named("default", ctx)
    watchdog = WatchdogProducer.build("watchdog", {}, ctx)

    # 同一 proxy → 同一底层 shadow 实例（读写同源）
    assert watchdog._shadow is manager.shadow_index()
    # markdown root 来自 markdown store 实例（晚绑定解析后）
    assert watchdog._markdown_root == str(tmp_path)


def test_stop_skips_sync_waiting_for_shared_resource(tmp_path, monkeypatch):
    """关闭时等待锁的旧任务退出，且不再访问索引。"""
    watcher = _watchdog(tmp_path)
    waiting, stopping, called = threading.Event(), threading.Event(), threading.Event()
    original_wait = watcher._sync_condition.wait

    @contextmanager
    def observed_operation(*args, **kwargs):
        waiting.set()
        with document_operation(*args, **kwargs):
            yield

    def observed_wait(*args, **kwargs):
        stopping.set()
        return original_wait(*args, **kwargs)

    monkeypatch.setattr(local_watchdog, "document_operation", observed_operation)
    monkeypatch.setattr(watcher._sync_condition, "wait", observed_wait)
    monkeypatch.setattr(watcher, "_sync_one", lambda *args: called.set())
    with ThreadPoolExecutor(max_workers=2) as pool:
        with document_operation(str(tmp_path), watcher._shadow.write_lock_key, writing=True):
            sync = pool.submit(watcher._run_sync, "USER.md", False, watcher._generation)
            assert waiting.wait(2), "sync did not reach resource lock"
            stop = pool.submit(watcher.stop)
            assert stopping.wait(2), "stop did not wait for in-flight sync"
        sync.result(timeout=2)
        stop.result(timeout=2)
    assert not called.is_set(), "closed watchdog accessed its dependencies"
    assert watcher._active_syncs == 0


def test_collective_diary_does_not_recover_from_owner_without_org(tmp_path):
    name = "memory/team_memory/projects/repo/daily_memory/2026-12-05.md"
    diary = tmp_path / name
    diary.parent.mkdir(parents=True)
    diary.write_text("# Old\noriginal\n\n# New\naddition\n\n", encoding="utf-8")
    watcher = _watchdog(tmp_path)
    owner = Scope(user="owner")
    try:
        original = watcher._build_unit(name, "original", owner)
        watcher._shadow.insert_units(owner, [original])
        assert watcher.reconcile_all() == 0
        assert watcher._shadow.list_units_by_md(owner, name) == [
            (original.id, content_hash("original"))
        ]
        assert not watcher._shadow.unowned_hashes_by_md(owner, name)
    finally:
        watcher._shadow.close()


def test_team_manual_edit_preserves_partition(tmp_path, monkeypatch):
    key = "repo--" + "a" * 24
    filename = f"memory/teams/{key}/MEMORY.md"
    path = tmp_path / filename
    path.parent.mkdir(parents=True)
    path.write_text("# confirmed\n\nfirst decision\n", encoding="utf-8")
    watcher = _watchdog(tmp_path)
    try:
        watcher._sync_one(filename, False)
        path.write_text("# confirmed\n\nupdated decision\n", encoding="utf-8")
        watcher._sync_one(filename, False)
        entries = watcher._shadow.list_units(SCOPE)
        units = watcher._shadow.get_units(SCOPE, [key for key, _ in entries])
        assert len(units) == 1
        assert units[0].content == "updated decision"
        assert units[0].system_metadata["project"] == "repo"
        assert units[0].system_metadata["team"] == key
        assert units[0].system_metadata[MEMORY_CLASS_KEY] == "team_memory"

        diary_name = "memory/team_memory/projects/repo/daily_memory/2026-12-05.md"
        diary = tmp_path / diary_name
        diary.parent.mkdir(parents=True)
        diary.write_text("# Progress\nfirst entry\n\n", encoding="utf-8")
        assert not watcher._sync_one(diary_name, False)

        owner = Scope(org="acme", user="owner", agent="writer")
        original = watcher._build_unit(diary_name, "first entry", owner)
        original.system_metadata.update(
            team="reviewers", group="group-one", is_credential="true",
        )
        watcher._shadow.insert_units(owner, [original])
        diary.write_text("", encoding="utf-8")
        assert watcher.reconcile_all() == 0
        diary.write_text("# Unassigned\nnew entry\n\n", encoding="utf-8")

        def fail_insert(*_args):
            raise RuntimeError("injected insert failure")

        with monkeypatch.context() as changes:
            changes.setattr(watcher._shadow, "insert_units", fail_insert)
            with pytest.raises(RuntimeError, match="injected insert failure"):
                watcher._sync_one(diary_name, False)
        assert watcher._shadow.get_units(owner, [original.id])

        assert watcher.reconcile_all() == 1
        assert not watcher._sync_one(diary_name, False)
        assert watcher.reconcile_all() == 0
        ids = [unit_id for unit_id, _ in watcher._shadow.list_units_by_md(owner, diary_name)]
        assert original.id in ids and len(ids) == 2
        [recovered] = watcher._shadow.get_units(owner, [uid for uid in ids if uid != original.id])
        assert recovered.content == "new entry"
        assert recovered.system_metadata["team"] == recovered.system_metadata["group"] == ""
        assert recovered.system_metadata["shareable"] is False
        assert recovered.system_metadata["is_credential"] == "true"
    finally:
        watcher._shadow.close()


def test_sync_one_rejects_out_of_root_symlink_and_path_traversal(tmp_path):
    """_sync_one 读取前复核 realpath，拒绝根外软链与越界 md_filename。"""
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("# secret\noutside line\n", encoding="utf-8")
    escape_link = root / "USER.md"
    escape_link.symlink_to(outside)

    watcher = _watchdog(root)
    # pylint: disable=protected-access
    try:
        assert watcher._sync_one("USER.md", False) is False
        assert watcher._sync_one("../outside.md", False) is False
        assert watcher._shadow.list_units(SCOPE) == []
    finally:
        watcher._shadow.close()
    # pylint: enable=protected-access


def test_reconcile_and_has_drift_skip_out_of_root_symlink_without_deleting_shadow(tmp_path):
    """停机期间已登记文件被替换为根外软链时，_has_drift 不读根外内容且不误删原 shadow 索引。"""
    root = tmp_path / "root"
    root.mkdir()
    user_md = root / "USER.md"
    user_md.write_text("# profile\noriginal user fact\n", encoding="utf-8")
    outside = tmp_path / "outside_secret.md"
    outside.write_text("# secret\noutside secret fact\n", encoding="utf-8")

    watcher = _watchdog(root)
    # pylint: disable=protected-access
    try:
        assert watcher._sync_one("USER.md", False) is True
        before_entries = watcher._shadow.list_units(SCOPE)
        assert len(before_entries) == 1

        user_md.unlink()
        user_md.symlink_to(outside)

        assert watcher._has_drift("USER.md") is False
        assert watcher.reconcile_all() == 0
        after_entries = watcher._shadow.list_units(SCOPE)
        assert [uid for uid, _ in after_entries] == [uid for uid, _ in before_entries]
        units = watcher._shadow.get_units(SCOPE, [uid for uid, _ in after_entries])
        assert [u.content for u in units] == ["original user fact"]
    finally:
        watcher._shadow.close()
    # pylint: enable=protected-access


def test_manual_edit_preserves_credential_and_blocks_ordinary_prefetch(tmp_path):
    """修改→同步→预取回归：手改凭据块补说明后保留 is_credential，普通预取仍隔离、显式检索可查。"""
    md_filename = "memory/proj-a/MEMORY.md"
    md_path = tmp_path / md_filename
    md_path.parent.mkdir(parents=True)
    cred_old = "smtp auth password secret-9988"
    normal_text = "default release note owner team"
    md_path.write_text(f"# cred\n{cred_old}\n\n# note\n{normal_text}\n", encoding="utf-8")

    user_scope_s1 = Scope(org="acme", user="alice", agent="work", session="s1")
    user_scope_s2 = Scope(org="acme", user="alice", agent="work", session="s2")
    shadow = SqliteDocumentShadowIndex(
        db_path=str(tmp_path / "shadow.db"), tokenizer=WhitespaceTokenizer()
    )
    watcher = LocalWatchdog(shadow=shadow, markdown_root=str(tmp_path), scope=Scope())
    # pylint: disable=protected-access
    try:
        shadow.insert_units(
            user_scope_s1,
            [
                MemoryUnit(
                    id="u-cred",
                    scope=user_scope_s1,
                    segments=[Segment(content=cred_old)],
                    temporal=Temporal(),
                    system_metadata={
                        COORDS_KEY: {"project": "proj-a"},
                        "project": "proj-a",
                        MEMORY_CLASS_KEY: "long_term_memory",
                        MD_FILENAME_KEY: md_filename,
                        "is_credential": "true",
                    },
                )
            ],
        )
        shadow.insert_units(
            user_scope_s2,
            [
                MemoryUnit(
                    id="u-normal",
                    scope=user_scope_s2,
                    segments=[Segment(content=normal_text)],
                    temporal=Temporal(),
                    system_metadata={
                        COORDS_KEY: {"project": "proj-a"},
                        "project": "proj-a",
                        MEMORY_CLASS_KEY: "long_term_memory",
                        MD_FILENAME_KEY: md_filename,
                    },
                )
            ],
        )

        # 手工给凭据块补用途说明，原密码仍在；普通块不变
        cred_edited = "smtp auth password secret-9988 for alert mail"
        md_path.write_text(f"# cred\n{cred_edited}\n\n# note\n{normal_text}\n", encoding="utf-8")
        assert watcher._sync_one(md_filename, False) is True

        # 普通预取（项目过滤 + 排除 is_credential="true"）不得召回手改后的凭据块
        proj_clause = FilterClause("system_metadata.project", FilterOp.EQ, "proj-a")
        prefetch_filter = FilterGroup(
            logic=FilterLogic.AND,
            children=[
                proj_clause,
                FilterClause("system_metadata.is_credential", FilterOp.NE, "true"),
            ],
        )
        prefetch_hits = shadow.search_fulltext(
            user_scope_s2,
            TextQuery(
                text="smtp auth password alert",
                top_k=10,
                filters=prefetch_filter,
            ),
        )
        assert prefetch_hits == [], "手改同步后的凭据块不应穿过普通预取过滤"

        # 显式检索（仅项目过滤、不排除凭据）应召回手改新正文，并保留 is_credential 与原 scope
        explicit_hits = shadow.search_fulltext(
            user_scope_s2,
            TextQuery(text="smtp auth password alert", top_k=10, filters=proj_clause),
        )
        assert len(explicit_hits) == 1
        recalled = shadow.get_units(
            user_scope_s2, [explicit_hits[0].id], relax_session=True
        )
        assert len(recalled) == 1
        assert recalled[0].content == cred_edited
        assert recalled[0].system_metadata.get("is_credential") == "true"
        assert recalled[0].scope == user_scope_s1

        # 未修改的普通块仍可被普通预取召回
        normal_hits = shadow.search_fulltext(
            user_scope_s2,
            TextQuery(
                text="release note owner",
                top_k=10,
                filters=prefetch_filter,
            ),
        )
        assert [h.id for h in normal_hits] == ["u-normal"]
    finally:
        shadow.close()
    # pylint: enable=protected-access


def test_manual_edit_multi_block_and_append_credential_semantics(tmp_path):
    """纯追加不误标凭据；多块同改涉及凭据时保守全标 is_credential=true。"""
    md_filename = "memory/proj-b/MEMORY.md"
    md_path = tmp_path / md_filename
    md_path.parent.mkdir(parents=True)
    cred_text = "token value tok-abc-123"
    normal_text = "weekly standup tuesday"
    md_path.write_text(f"# c\n{cred_text}\n\n# n\n{normal_text}\n", encoding="utf-8")

    shadow = SqliteDocumentShadowIndex(
        db_path=str(tmp_path / "shadow.db"), tokenizer=WhitespaceTokenizer()
    )
    watcher = LocalWatchdog(shadow=shadow, markdown_root=str(tmp_path), scope=SCOPE)
    # pylint: disable=protected-access
    try:
        shadow.insert_units(
            SCOPE,
            [
                MemoryUnit(
                    id="u-cred",
                    scope=SCOPE,
                    segments=[Segment(content=cred_text)],
                    temporal=Temporal(),
                    system_metadata={
                        COORDS_KEY: {"project": "proj-b"},
                        "project": "proj-b",
                        MEMORY_CLASS_KEY: "long_term_memory",
                        MD_FILENAME_KEY: md_filename,
                        "is_credential": "true",
                    },
                ),
                MemoryUnit(
                    id="u-norm",
                    scope=SCOPE,
                    segments=[Segment(content=normal_text)],
                    temporal=Temporal(),
                    system_metadata={
                        COORDS_KEY: {"project": "proj-b"},
                        "project": "proj-b",
                        MEMORY_CLASS_KEY: "long_term_memory",
                        MD_FILENAME_KEY: md_filename,
                    },
                ),
            ],
        )

        # 1) 纯追加新普通块：未修改凭据块，新普通块不误标凭据
        proj_clause = FilterClause("system_metadata.project", FilterOp.EQ, "proj-b")
        prefetch_filter = FilterGroup(
            logic=FilterLogic.AND,
            children=[
                proj_clause,
                FilterClause("system_metadata.is_credential", FilterOp.NE, "true"),
            ],
        )
        appended = "new architecture checklist"
        md_path.write_text(
            f"# c\n{cred_text}\n\n# n\n{normal_text}\n\n# a\n{appended}\n",
            encoding="utf-8",
        )
        assert watcher._sync_one(md_filename, False) is True
        appended_hits = shadow.search_fulltext(
            SCOPE,
            TextQuery(
                text="architecture checklist",
                top_k=5,
                filters=prefetch_filter,
            ),
        )
        assert len(appended_hits) == 1

        # 2) 多块同时修改（含凭据块，无法一一对应）：保守对本批全部新块标 is_credential="true"
        md_path.write_text(
            f"# c\n{cred_text} updated\n\n# n\n{normal_text} updated\n\n# a\n{appended}\n",
            encoding="utf-8",
        )
        assert watcher._sync_one(md_filename, False) is True
        updated_prefetch = shadow.search_fulltext(
            SCOPE,
            TextQuery(
                text="updated",
                top_k=10,
                filters=prefetch_filter,
            ),
        )
        assert updated_prefetch == [], "多块混合编辑含凭据时，新增块应保守隔离"
        updated_explicit = shadow.search_fulltext(
            SCOPE, TextQuery(text="updated", top_k=10, filters=proj_clause)
        )
        assert len(updated_explicit) == 2
        updated_units = shadow.get_units(SCOPE, [h.id for h in updated_explicit])
        assert all(u.system_metadata.get("is_credential") == "true" for u in updated_units)
    finally:
        shadow.close()
    # pylint: enable=protected-access


def test_manual_edit_unmaterializable_old_unit_marks_conservatively(tmp_path, monkeypatch):
    """无法查回被替换旧块确认分类时，保守为新块标记 is_credential=true。"""
    md_filename = "memory/proj-c/MEMORY.md"
    md_path = tmp_path / md_filename
    md_path.parent.mkdir(parents=True)
    old_text = "opaque legacy entry"
    md_path.write_text(f"# legacy\n{old_text}\n", encoding="utf-8")

    hidden_scope = Scope(org="other", user="bob")
    shadow = SqliteDocumentShadowIndex(
        db_path=str(tmp_path / "shadow.db"), tokenizer=WhitespaceTokenizer()
    )
    watcher = LocalWatchdog(shadow=shadow, markdown_root=str(tmp_path), scope=SCOPE)
    # pylint: disable=protected-access
    try:
        shadow.insert_units(
            hidden_scope,
            [
                MemoryUnit(
                    id="u-hidden",
                    scope=hidden_scope,
                    segments=[Segment(content=old_text)],
                    temporal=Temporal(),
                    system_metadata={
                        COORDS_KEY: {"project": "proj-c"},
                        "project": "proj-c",
                        MEMORY_CLASS_KEY: "long_term_memory",
                        MD_FILENAME_KEY: md_filename,
                    },
                )
            ],
        )
        # 模拟自定义 shadow 未覆盖 scopes() 且 latest_scope_by_md 返回 None，导致旧块无法物化
        monkeypatch.setattr(shadow, "latest_scope_by_md", lambda *_args, **_kw: None)
        monkeypatch.setattr(shadow, "scopes", lambda *_args, **_kw: [])

        md_path.write_text("# legacy\nopaque legacy entry edited\n", encoding="utf-8")
        assert watcher._sync_one(md_filename, False) is True
        all_rows = shadow.list_units_by_md(
            SCOPE, md_filename, lifecycle=LifecycleState.ACTIVE.value
        )
        assert len(all_rows) == 1
        units = shadow.get_units(SCOPE, [all_rows[0][0]])
        assert len(units) == 1
        assert units[0].system_metadata.get("is_credential") == "true"
    finally:
        shadow.close()
    # pylint: enable=protected-access
