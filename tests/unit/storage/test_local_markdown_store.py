"""本地 md 视图存储（``LocalMarkdownStore``）——路径分流、落盘回填与块替换/删除。

md 是文档记忆的人类可读视图，落盘路径由 memory_class + coords.project 映射（F08 §3），
``write`` 落盘后回填 ``unit.system_metadata[md_filename]`` 供影子索引落库。失效方向：

- memory_class 空未兜底 → md 路径与影子索引 category 列落值分叉，召回按 project+category
  隔离时丢条目。
- ``replace_content`` / ``remove_content`` 块定位靠「标题行后的正文 == 目标 content」，
  正文多行或含换行会让切块失锚——文档路径入口已 `_sanitize_document_content` 折叠单行。
- 回填的 md_filename 是相对根路径，写坏会导致影子索引 md_filename 列与看门狗定位失锚。
"""

from __future__ import annotations

# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
import datetime
import logging
import os
from pathlib import PurePosixPath

import pytest

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def import (
    COORDS_KEY,
    MD_FILENAME_KEY,
    MD_TITLE_KEY,
    MEMORY_CLASS_KEY,
    MemoryUnit,
    Scope,
    Segment,
)
from jiuwen_memory.storage.base import StoreType
from jiuwen_memory.storage.markdown_impl.local_markdown_store import LocalMarkdownStore

pytestmark = pytest.mark.unit

SCOPE = Scope(org="acme", user="u1")


def _store(tmp_path) -> LocalMarkdownStore:
    return LocalMarkdownStore(root=str(tmp_path))


def _unit(uid: str, content: str, metadata: dict | None = None) -> MemoryUnit:
    return MemoryUnit(
        id=uid,
        scope=SCOPE,
        segments=[Segment(content=content)],
        system_metadata=dict(metadata or {}),
    )


# -- 路径映射（F08 §3） ------------------------------------------------------ #


def test_md_path_for_user_profile_ignores_project() -> None:
    """user_profile 跨 project 落 root 顶层 USER.md（不进 memory/、无 project 段）。"""
    store = _store(None)
    unit = _unit("u1", "x", {MEMORY_CLASS_KEY: "user_profile", COORDS_KEY: {"project": "p1"}})
    assert store._md_path(unit) == "USER.md"


def test_md_path_for_long_term_memory_scopes_by_project() -> None:
    store = _store(None)
    unit = _unit("u1", "x", {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": "p1"}})
    assert store._md_path(unit) == "memory/p1/MEMORY.md"


def test_md_path_for_long_term_memory_without_project_lands_at_memory_root() -> None:
    """long_term_memory + coords={}（无 project）→ 落 memory 根下 MEMORY.md（跨项目可见）。

    agent-core provider 无 project 时传 coords={}（空字典）请求判定；判定为 long_term_memory 后，
    md 落点取 coords.project，空串即落 memory 根下（跨项目可见）——不是 default/ 子目录。
    user_profile 的 USER.md 落 root 顶层（不进 memory/），二者不再同目录——USER.md 上移后
    这是「无 project 落 memory 根下」契约的直接守卫：一旦 _md_path 改成空 project 进
    default/ 或别的子目录，这里立即捕获。
    """
    store = _store(None)
    proj = _unit("u1", "x", {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {}})
    user = _unit("u2", "y", {MEMORY_CLASS_KEY: "user_profile", COORDS_KEY: {}})
    assert store._md_path(proj) == "memory/MEMORY.md"
    assert store._md_path(user) == "USER.md"
    # long_term_memory 无 project 落 memory 根下（memory/MEMORY.md，跨项目可见）
    proj_path = store._md_path(proj)
    assert "default" not in proj_path
    assert proj_path.startswith("memory/") and proj_path.count("/") == 1


def test_md_path_for_daily_memory_uses_daily_file() -> None:
    store = _store(None)
    unit = _unit("u1", "x", {MEMORY_CLASS_KEY: "daily_memory", COORDS_KEY: {"project": "p1"}})
    today = datetime.date.today().isoformat()
    assert store._md_path(unit) == f"memory/p1/daily_memory/{today}.md"


@pytest.mark.parametrize("project", ["", "p1"])
def test_only_authorized_imports_select_the_source_calendar_day(tmp_path, project):
    store = _store(tmp_path)
    metadata = {
        MEMORY_CLASS_KEY: "daily_memory", "project": project,
        "source_key": "daily_log|2001-02-03.md|item", "sync_created_by": "operation",
    }
    source_time = datetime.datetime.fromisoformat("2001-02-03T00:00:00+08:00")
    imported = {**metadata, "_direct_kind": "daily_log"}
    ordinary = _unit("ordinary", "ordinary", metadata)
    dated = _unit("dated", "dated", imported)
    undated = _unit("undated", "undated", imported)
    for unit in (ordinary, dated, undated):
        unit.temporal.t_event = datetime.datetime(2001, 5, 6, tzinfo=datetime.UTC)
    ordinary.temporal.t_message = dated.temporal.t_message = source_time
    store.write(SCOPE, [ordinary, dated, undated])
    directory = PurePosixPath("memory", project, "daily_memory")
    current = directory / f"{datetime.date.today()}.md"
    original = directory / "2001-02-03.md"
    assert ordinary.system_metadata[MD_FILENAME_KEY] == current.as_posix()
    assert dated.system_metadata[MD_FILENAME_KEY] == original.as_posix()
    assert undated.system_metadata[MD_FILENAME_KEY] == current.as_posix()
    assert (tmp_path / original).is_file() and (tmp_path / current).is_file()


def test_md_path_defaults_missing_class_and_project() -> None:
    """空 memory_class → long_term_memory；空 project → 落 memory 根下（跨项目可见）。"""
    store = _store(None)
    unit = _unit("u1", "x", {})
    assert store._md_path(unit) == "memory/MEMORY.md"


def test_unknown_memory_class_falls_back_to_long_term_memory() -> None:
    store = _store(None)
    unit = _unit("u1", "x", {MEMORY_CLASS_KEY: "weird", COORDS_KEY: {"project": "p1"}})
    assert store._md_path(unit) == "memory/p1/MEMORY.md"


def test_md_path_for_agent_llm_classes_share_routes() -> None:
    """agent_llm 抽取产出的三类（F09）收敛后单一命名口径，各自映射到对应 md 路径。

    user_profile（跨 project USER.md，落 root 顶层）、long_term_memory
    （{project}/MEMORY.md，无 project 落 memory 根下）、daily_memory
    （{project}/daily_memory/日期.md）。
    """
    store = _store(None)
    today = datetime.date.today().isoformat()
    profile = _unit("u1", "x", {MEMORY_CLASS_KEY: "user_profile", COORDS_KEY: {"project": "p1"}})
    long_term = _unit(
        "u2", "y", {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": "p1"}}
    )
    long_term_root = _unit("u3", "z", {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {}})
    daily = _unit("u4", "w", {MEMORY_CLASS_KEY: "daily_memory", COORDS_KEY: {"project": "p1"}})
    assert store._md_path(profile) == "USER.md"
    assert store._md_path(long_term) == "memory/p1/MEMORY.md"
    assert store._md_path(long_term_root) == "memory/MEMORY.md"
    assert store._md_path(daily) == f"memory/p1/daily_memory/{today}.md"


def test_resolved_memory_class_defaults_to_long_term_memory() -> None:
    assert LocalMarkdownStore._resolved_memory_class({}) == "long_term_memory"
    assert LocalMarkdownStore._resolved_memory_class({MEMORY_CLASS_KEY: ""}) == "long_term_memory"
    assert (
        LocalMarkdownStore._resolved_memory_class({MEMORY_CLASS_KEY: "long_term_memory"})
        == "long_term_memory"
    )


def test_project_of_reads_scalar_or_coords() -> None:
    # agent 场景：project 作标量直传 system_metadata（coords dict 会被标量校验拒）
    assert LocalMarkdownStore._project_of(_unit("u1", "x", {"project": "p1"})) == "p1"
    assert LocalMarkdownStore._project_of(_unit("u1", "x", {"project": ""})) == ""
    # router 场景：coords.project（_route 回写）
    assert LocalMarkdownStore._project_of(_unit("u1", "x", {COORDS_KEY: {"project": "p1"}})) == "p1"
    assert LocalMarkdownStore._project_of(_unit("u1", "x", {COORDS_KEY: {"project": ""}})) == ""
    # coords 非 dict（如字符串）→ 空串兜底，不抛错
    assert LocalMarkdownStore._project_of(_unit("u1", "x", {COORDS_KEY: "p1"})) == ""
    assert LocalMarkdownStore._project_of(_unit("u1", "x", {})) == ""
    # scalar 优先于 coords（两者并有时标量胜出）
    assert (
        LocalMarkdownStore._project_of(
            _unit("u1", "x", {"project": "s", COORDS_KEY: {"project": "c"}})
        )
        == "s"
    )


# -- 渲染 -------------------------------------------------------------------- #


def test_render_block_uses_md_title_for_non_daily_files() -> None:
    unit = _unit("u1", "hello", {MD_TITLE_KEY: "Frontend framework"})
    block = LocalMarkdownStore._render_block(unit, "hello", "long_term_memory")
    assert block == "# Frontend framework\nhello\n\n"


def test_render_block_falls_back_to_empty_title_when_no_title() -> None:
    # 空标题不再用 unit_id 兜底——标题行保留作 block 结构锚点（split("\n",1)），
    # 内容空串；read-back 路径不解析标题内容，shadow 不存标题，无副作用。
    unit = _unit("u1", "hello", {})
    block = LocalMarkdownStore._render_block(unit, "hello", "long_term_memory")
    assert block == "# \nhello\n\n"


def test_render_block_uses_team_coord_for_daily_files() -> None:
    unit = _unit("u1", "hello", {COORDS_KEY: {"team": "infra"}})
    block = LocalMarkdownStore._render_block(unit, "hello", "daily_memory")
    assert block == "# infra\nhello\n\n"


def test_render_block_falls_back_to_md_title_when_no_team() -> None:
    unit = _unit("u1", "hello", {})
    assert LocalMarkdownStore._render_block(unit, "hello", "daily_memory") == "# \nhello\n\n"

    unit.system_metadata[MD_TITLE_KEY] = "Frontend\nframework"
    assert LocalMarkdownStore._render_block(unit, "hello", "daily_memory") == (
        "# Frontend framework\nhello\n\n"
    )


# -- write 落盘与回填 -------------------------------------------------------- #


def test_write_persists_blocks_and_backfills_md_filename(tmp_path) -> None:
    store = _store(tmp_path)
    unit = _unit(
        "u1", "hello", {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": "p1"}}
    )

    store.write(SCOPE, [unit])

    assert unit.system_metadata[MD_FILENAME_KEY] == "memory/p1/MEMORY.md"
    # 兜底后的 memory_class 写回
    assert unit.system_metadata[MEMORY_CLASS_KEY] == "long_term_memory"
    written = (tmp_path / "memory" / "p1" / "MEMORY.md").read_text(encoding="utf-8")
    assert "# \nhello\n\n" in written


def test_write_backfills_default_class_when_missing(tmp_path) -> None:
    store = _store(tmp_path)
    unit = _unit("u1", "hello", {})  # 无 memory_class / coords

    store.write(SCOPE, [unit])

    assert unit.system_metadata[MEMORY_CLASS_KEY] == "long_term_memory"
    assert unit.system_metadata[MD_FILENAME_KEY] == "memory/MEMORY.md"


def test_write_groups_same_file_units_into_one_append(tmp_path) -> None:
    store = _store(tmp_path)
    meta = {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": "p1"}}
    units = [
        _unit("u1", "first", meta),
        _unit("u2", "second", meta),
    ]

    store.write(SCOPE, units)

    text = (tmp_path / "memory" / "p1" / "MEMORY.md").read_text(encoding="utf-8")
    assert "# \nfirst\n\n" in text
    assert "# \nsecond\n\n" in text


# -- replace_content --------------------------------------------------------- #


def test_replace_content_replaces_matching_block(tmp_path) -> None:
    store = _store(tmp_path)
    unit = _unit("u1", "old", {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": "p1"}})
    store.write(SCOPE, [unit])

    replaced = store.replace_content(SCOPE, "memory/p1/MEMORY.md", "old", "new")

    assert replaced is True
    text = (tmp_path / "memory" / "p1" / "MEMORY.md").read_text(encoding="utf-8")
    assert "# \nnew\n\n" in text
    assert "old" not in text


def test_replace_content_returns_false_when_no_match(tmp_path) -> None:
    store = _store(tmp_path)
    unit = _unit(
        "u1", "hello", {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": "p1"}}
    )
    store.write(SCOPE, [unit])

    assert store.replace_content(SCOPE, "memory/p1/MEMORY.md", "not there", "x") is False


@pytest.mark.parametrize("new_title", [None, "", "杭州\n居民"])
def test_replace_content_handles_optional_title(tmp_path, new_title) -> None:
    store = _store(tmp_path)
    unit = _unit("u1", "old", {MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "上海居民"})
    store.write(SCOPE, [unit])

    assert store.replace_content(SCOPE, "USER.md", "old", "new", new_title=new_title)

    title = "上海居民" if new_title is None else " ".join(new_title.split())
    assert (tmp_path / "USER.md").read_text(encoding="utf-8") == f"# {title}\nnew\n\n"


def test_replace_content_returns_false_when_file_missing(tmp_path) -> None:
    store = _store(tmp_path)
    assert store.replace_content(SCOPE, "memory/nope/MEMORY.md", "a", "b") is False


# -- remove_content ---------------------------------------------------------- #


def test_remove_content_deletes_matching_block(tmp_path) -> None:
    store = _store(tmp_path)
    store.write(
        SCOPE,
        [
            _unit(
                "u1", "keep", {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": "p1"}}
            ),
            _unit(
                "u2", "drop", {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": "p1"}}
            ),
        ],
    )

    removed = store.remove_content(SCOPE, "memory/p1/MEMORY.md", "drop")

    assert removed is True
    text = (tmp_path / "memory" / "p1" / "MEMORY.md").read_text(encoding="utf-8")
    assert "drop" not in text
    assert "# \nkeep\n\n" in text


def test_remove_content_returns_false_when_no_match(tmp_path) -> None:
    store = _store(tmp_path)
    store.write(
        SCOPE,
        [_unit("u1", "hello", {
            MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": "p1"},
        })],
    )

    assert store.remove_content(SCOPE, "memory/p1/MEMORY.md", "missing") is False


# -- 契约 -------------------------------------------------------------------- #


def test_store_type_and_health(tmp_path) -> None:
    store = _store(tmp_path)
    assert store.store_type() is StoreType.MARKDOWN
    assert store.health() is None


def test_health_reports_missing_root() -> None:
    from jiuwen_memory.common.errors import HealthCheckError

    store = LocalMarkdownStore(root="")  # 空 root 解析为非目录
    with pytest.raises(HealthCheckError):
        store.health()


# -- 路径安全（_safe_abs_path 收口）------------------------------------------- #


def test_replace_content_rejects_dotdot_escape(tmp_path) -> None:
    """md_filename 含 .. 逃逸 root → ValidationError（md_filename 源于调用方可写
    的 system_metadata，不可信——逃逸是非法输入，fail-closed 而非返 False）。
    """
    store = _store(tmp_path)
    with pytest.raises(ValidationError):
        store.replace_content(SCOPE, "../escape.md", "a", "b")


def test_remove_content_rejects_dotdot_escape(tmp_path) -> None:
    store = _store(tmp_path)
    with pytest.raises(ValidationError):
        store.remove_content(SCOPE, "memory/../../escape.md", "a")


def test_replace_content_rejects_absolute_path(tmp_path) -> None:
    """绝对路径整体替换 join 的 root——直接拒绝。

    用 os.path.abspath 产出平台无关的绝对路径（与 remove 侧同款），
    避免硬编码 Windows 盘符在 POSIX 上不被 isabs 识别而漏拒。
    """
    store = _store(tmp_path)
    with pytest.raises(ValidationError):
        store.replace_content(SCOPE, os.path.abspath("evil.md"), "a", "b")


def test_remove_content_rejects_absolute_path(tmp_path) -> None:
    store = _store(tmp_path)
    with pytest.raises(ValidationError):
        store.remove_content(SCOPE, os.path.abspath("evil.md"), "a")


def test_write_rejects_project_coord_escape(tmp_path) -> None:
    """write 的第三条注入路径：coords.project 拼进 md 路径——../../evil 同样穿透，
    _safe_abs_path 收口后抛 ValidationError，不落盘任何文件。
    """
    store = _store(tmp_path)
    unit = _unit(
"u1",
        "evil",
        {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": "../../evil"}},
    )

    with pytest.raises(ValidationError):
        store.write(SCOPE, [unit])
    # 未在 root 外产生任何文件（root 下也没有——写入前即被拒）。
    assert not (tmp_path / "evil.md").exists()
    assert not (tmp_path.parent / "evil.md").exists()


def test_safe_abs_path_rejects_symlink_escape(tmp_path) -> None:
    """symlink 指向 root 外的文件——realpath 解析出真实位置后同样被拒。"""
    import os as _os

    root = tmp_path / "md_root"
    root.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("# target\n", encoding="utf-8")
    link = root / "memory" / "link.md"
    link.parent.mkdir(parents=True)
    try:
        _os.symlink(outside, link)
    except OSError as exc:
        if _os.name == "nt" and exc.winerror == 1314:
            pytest.skip("Windows host lacks the privilege required to create symlinks")
        raise

    store = LocalMarkdownStore(root=str(root))
    with pytest.raises(ValidationError):
        store._safe_abs_path(str(root), "memory/link.md")


def test_safe_abs_path_allows_normal_relative_path(tmp_path) -> None:
    """正常相对路径不受影响：返回 root 内的规范化绝对路径。"""
    store = _store(tmp_path)
    resolved = store._safe_abs_path(str(tmp_path), "memory/p1/MEMORY.md")
    assert resolved == os.path.realpath(str(tmp_path / "memory" / "p1" / "MEMORY.md"))
    assert resolved.startswith(os.path.realpath(str(tmp_path)))


# -- read_content（F08 §D1）-------------------------------------------------- #


def test_resolve_md_path_maps_basename_and_project() -> None:
    """``resolve_md_path``（ABC 静态法）：basename + project → 相对路径。

    与 ``_md_path`` 同口径。
    """
    from jiuwen_memory.storage.markdown import MarkdownStore

    assert MarkdownStore.resolve_md_path("USER.md", "p1") == "USER.md"
    assert MarkdownStore.resolve_md_path("USER.md", "") == "USER.md"
    assert MarkdownStore.resolve_md_path("MEMORY.md", "p1") == "memory/p1/MEMORY.md"
    assert MarkdownStore.resolve_md_path("MEMORY.md", "") == "memory/MEMORY.md"
    assert (
        MarkdownStore.resolve_md_path("2026-10-15.md", "p1")
        == "memory/p1/daily_memory/2026-10-15.md"
    )
    assert (
        MarkdownStore.resolve_md_path("2026-10-15.md", "")
        == "memory/daily_memory/2026-10-15.md"
    )


def test_read_content_returns_full_file_when_no_line_range(tmp_path) -> None:
    """``line_range=None`` 返回整文件原文（保行尾换行）。"""
    store = _store(tmp_path)
    store.write(
        SCOPE,
        [_unit("u1", "hello world", {
            MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": ""},
        })],
    )
    text = store.read_content(SCOPE, "MEMORY.md", project="")
    assert "hello world" in text, f"content not found: {text!r}"


def test_read_content_slices_by_line_range_1_based_closed(tmp_path) -> None:
    """``line_range=(start, end)`` 1-based 闭区间切片。"""
    store = _store(tmp_path)
    meta = {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": ""}}
    store.write(
        SCOPE,
        [_unit("u1", "line A", meta)],
    )
    store.write(
        SCOPE,
        [_unit("u2", "line B", meta)],
    )
    # memory/MEMORY.md 内容：`# \nline A\n\n# \nline B\n\n`（标题行 + 正文 + 块分隔）
    text = store.read_content(SCOPE, "MEMORY.md", project="", line_range=(1, 2))
    lines = text.splitlines(keepends=True)
    assert len(lines) == 2, f"expect 2 lines in slice, got {len(lines)}: {lines!r}"


def test_read_content_clamps_out_of_range(tmp_path) -> None:
    """越界 clamp 到文件实际行数，超界返回空串。"""
    store = _store(tmp_path)
    store.write(
        SCOPE,
        [_unit("u1", "only line", {
            MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": ""},
        })],
    )
    # start 远超文件行数 → lo >= hi → 空串
    text = store.read_content(SCOPE, "MEMORY.md", project="", line_range=(999, 1000))
    assert text == "", f"expect empty for out-of-range start, got {text!r}"


def test_read_content_returns_empty_when_file_missing(tmp_path) -> None:
    """文件不存在返回空串（容错，不抛 NotFoundError）。"""
    store = _store(tmp_path)
    text = store.read_content(SCOPE, "MISSING.md", project="")
    assert text == ""


def test_read_content_rejects_path_escape(tmp_path) -> None:
    """basename 逃逸 ``..`` 足够深（逃出 root）由 ``_safe_abs_path`` 拒绝。

    ``resolve_md_path`` 在路径拼接前拒绝文件名中的路径分隔符，
    即使归一化后仍在 root 内也不允许；最终路径仍由 ``_safe_abs_path`` 校验。
    """
    store = _store(tmp_path)
    # daily_memory/ 前缀吃掉两层 ..，需足够深才逃出 root（tmp_path 上一层之外）
    with pytest.raises(ValidationError):
        store.read_content(SCOPE, "../../../../../etc/passwd", project="")


# -- edit_content（F08 §D5 / R5）-------------------------------------------- #


def test_edit_content_replaces_unique_substring(tmp_path) -> None:
    """唯一 old_text 精确替换一处 + 原子写。"""
    store = _store(tmp_path)
    store.write(
        SCOPE,
        [_unit("u1", "hello world", {
            MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": ""},
        })],
    )
    store.edit_content(SCOPE, "MEMORY.md", "hello", "goodbye", project="")
    text = store.read_content(SCOPE, "MEMORY.md", project="")
    assert "goodbye" in text, f"replacement not written: {text!r}"
    assert "hello world" not in text, f"old content still present: {text!r}"


@pytest.mark.parametrize(
    "memory_class,basename",
    [("user_profile", "USER.md"), ("long_term_memory", "MEMORY.md")],
)
def test_edit_content_refreshes_matching_fact_in_heading(
    tmp_path, memory_class, basename,
) -> None:
    store = _store(tmp_path)
    store.write(SCOPE, [_unit("u1", "用户居住在上海。", {
        MEMORY_CLASS_KEY: memory_class,
        MD_TITLE_KEY: "居住地上海",
        COORDS_KEY: {"project": ""},
    })])

    store.edit_content(
        SCOPE, basename, "用户居住在上海。", "用户居住在杭州。", project="",
    )

    assert store.read_content(SCOPE, basename, project="") == (
        "# 居住地杭州\n用户居住在杭州。\n\n"
    )


def test_edit_content_preserves_explicitly_edited_heading(tmp_path) -> None:
    store = _store(tmp_path)
    store.write(SCOPE, [_unit("u1", "用户居住在上海。", {
        MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "居住地上海",
    })])

    store.edit_content(
        SCOPE, "USER.md",
        "# 居住地上海\n用户居住在上海。",
        "# 常住城市杭州\n用户居住在杭州。",
    )

    assert store.read_content(SCOPE, "USER.md") == "# 常住城市杭州\n用户居住在杭州。\n\n"


def test_edit_content_uses_unique_context_for_ambiguous_minimal_diff(tmp_path) -> None:
    store = _store(tmp_path)
    store.write(SCOPE, [_unit("u1", "用户居住在上海。", {
        MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "海边工作，常住上海",
    })])

    store.edit_content(SCOPE, "USER.md", "用户居住在上海。", "用户居住在上饶。")

    assert store.read_content(SCOPE, "USER.md") == (
        "# 海边工作，常住上饶\n用户居住在上饶。\n\n"
    )


def test_edit_content_preserves_generic_heading_without_old_fact(tmp_path) -> None:
    store = _store(tmp_path)
    store.write(SCOPE, [_unit("u1", "用户居住在上海。", {
        MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "居住地",
    })])

    store.edit_content(SCOPE, "USER.md", "用户居住在上海。", "用户居住在杭州。")

    assert store.read_content(SCOPE, "USER.md") == (
        "# 居住地\n用户居住在杭州。\n\n"
    )


def test_replace_content_falls_back_when_heading_drifted(tmp_path) -> None:
    store = _store(tmp_path)
    store.write(SCOPE, [_unit("u1", "上海", {
        MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "手改标题",
    })])
    assert store.replace_content(
        SCOPE, "USER.md", "上海", "杭州", old_title="原始标题", new_title="居住地杭州",
    )
    assert store.read_content(SCOPE, "USER.md") == "# 居住地杭州\n杭州\n\n"


def test_cross_block_edit_does_not_infer_titles_from_block_positions(tmp_path) -> None:
    store = _store(tmp_path)
    store.write(SCOPE, [
        _unit("u1", "上海", {MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "上海"}),
        _unit("u2", "杭州", {MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "上海"}),
    ])
    old = store.read_content(SCOPE, "USER.md")
    new = "# 上海\n杭州\n\n# 上海\n上海\n\n"
    store.edit_content(SCOPE, "USER.md", old, new)
    assert store.read_content(SCOPE, "USER.md") == new


def test_replace_content_ignores_bare_body_when_counting_fallback_candidates(tmp_path) -> None:
    store = _store(tmp_path)
    store.write(SCOPE, [_unit("u1", "上海", {
        MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "手改标题",
    })])
    with (tmp_path / "USER.md").open("a", encoding="utf-8") as stream:
        stream.write("上海\n\n")

    assert store.replace_content(
        SCOPE, "USER.md", "上海", "杭州", old_title="原始标题", new_title="居住地杭州",
    )
    assert store.read_content(SCOPE, "USER.md") == "# 居住地杭州\n杭州\n\n上海\n\n"


def test_edit_content_preserves_daily_team_heading(tmp_path) -> None:
    store = _store(tmp_path)
    unit = _unit("u1", "用户居住在上海。", {
        MEMORY_CLASS_KEY: "daily_memory",
        COORDS_KEY: {"team": "研发组", "project": ""},
    })
    store.write(SCOPE, [unit])
    basename = unit.system_metadata[MD_FILENAME_KEY].rsplit("/", 1)[-1]

    store.edit_content(SCOPE, basename, "上海", "杭州", project="")

    assert store.read_content(SCOPE, basename, project="") == (
        "# 研发组\n用户居住在杭州。\n\n"
    )


def test_edit_content_accepts_cross_block_text(tmp_path) -> None:
    """old_text 任意文本（跨块均可），不强制对齐块边界。"""
    store = _store(tmp_path)
    meta = {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": ""}}
    store.write(SCOPE, [_unit("u1", "alpha", meta)])
    store.write(SCOPE, [_unit("u2", "beta", meta)])
    # 跨块子串（含块间 ``\n\n`` + 标题行）
    old = "alpha\n\n# \nbeta"
    # 确认 old 在文件中唯一存在
    full = store.read_content(SCOPE, "MEMORY.md", project="")
    assert full.count(old) == 1, f"old_text not unique or missing: {full!r}"
    store.edit_content(SCOPE, "MEMORY.md", old, "merged", project="")
    new_full = store.read_content(SCOPE, "MEMORY.md", project="")
    assert "merged" in new_full, f"cross-block replace failed: {new_full!r}"
    assert old not in new_full, f"old cross-block text still present: {new_full!r}"


def test_edit_content_raises_not_found_when_old_text_absent(tmp_path) -> None:
    """old_text 不存在（count==0）抛 NotFoundError。"""
    from jiuwen_memory.common.errors import NotFoundError

    store = _store(tmp_path)
    store.write(
        SCOPE,
        [_unit("u1", "hello", {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": ""}})],
    )
    with pytest.raises(NotFoundError):
        store.edit_content(SCOPE, "MEMORY.md", "nonexistent", "x", project="")


def test_edit_content_raises_validation_when_old_text_not_unique(tmp_path) -> None:
    """old_text 不唯一（count>1）抛 ValidationError。"""
    store = _store(tmp_path)
    meta = {MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": ""}}
    store.write(SCOPE, [_unit("u1", "dup", meta)])
    store.write(SCOPE, [_unit("u2", "dup", meta)])
    with pytest.raises(ValidationError):
        store.edit_content(SCOPE, "MEMORY.md", "dup", "unique", project="")


def test_edit_content_raises_not_found_when_file_missing(tmp_path) -> None:
    """文件不存在抛 NotFoundError（edit 不容错，与 read 区分）。"""
    from jiuwen_memory.common.errors import NotFoundError

    store = _store(tmp_path)
    with pytest.raises(NotFoundError):
        store.edit_content(SCOPE, "MISSING.md", "x", "y", project="")


def test_edit_content_resolves_project_subdir(tmp_path) -> None:
    """project 非空时解析到 ``memory/{project}/MEMORY.md`` 子目录。"""
    store = _store(tmp_path)
    store.write(
        SCOPE,
        [_unit("u1", "project content", {
            MEMORY_CLASS_KEY: "long_term_memory", COORDS_KEY: {"project": "p1"},
        })],
    )
    store.edit_content(SCOPE, "MEMORY.md", "project content", "edited", project="p1")
    text = store.read_content(SCOPE, "MEMORY.md", project="p1")
    assert "edited" in text, f"project-scoped edit failed: {text!r}"


@pytest.mark.parametrize("restore", [False, True])
@pytest.mark.parametrize(
    "memory_class", ["long_term_memory", "daily_memory", "private-client@example.test"]
)
def test_title_logs_redact_pii_without_changing_document(
    tmp_path, caplog, monkeypatch, restore, memory_class,
):
    """Both normal writes and compensation must keep PII out of INFO logs."""
    from jiuwen_memory.storage.markdown_impl.local_markdown_store import logger

    title = "Alice alice@example.test 13800138000"
    team = "Bob bob@example.test 13900139000"
    unit = _unit(
        "technical-id",
        "original body",
        {
            MEMORY_CLASS_KEY: memory_class,
            MD_TITLE_KEY: title,
            COORDS_KEY: {"team": team},
        },
    )
    store = _store(tmp_path)
    if restore:
        unit.system_metadata[MD_FILENAME_KEY] = "restored.md"
    # Assembly stops propagation at agent_memory; capture at the emitting logger and
    # also avoid duplicate records when this file is run without earlier assembly.
    logger.addHandler(caplog.handler)
    try:
        with monkeypatch.context() as logging_state:
            logging_state.setattr(logger, "propagate", False)
            with caplog.at_level(logging.INFO, logger=logger.name):
                if restore:
                    store.restore_blocks(SCOPE, [unit])
                else:
                    store.write(SCOPE, [unit])
    finally:
        logger.removeHandler(caplog.handler)
    trace = [record.getMessage() for record in caplog.records if "[trace/md]" in record.msg]
    assert len(trace) == 1, "render must still emit its diagnostic event"
    assert all(
        value not in trace[0]
        for value in (title, team, memory_class, "alice@", "bob@", "13800138000", "13900139000")
    ), "PII must not appear in rendered logs"
    assert "memory_class=*" in trace[0] and "technica" in trace[0], (
        "technical diagnostics must remain visible"
    )
    document = (tmp_path / unit.system_metadata[MD_FILENAME_KEY]).read_text(encoding="utf-8")
    expected_title = team if memory_class == "daily_memory" else title
    assert document == f"# {expected_title}\noriginal body\n\n", "redaction must affect logs only"
    assert unit.system_metadata[MEMORY_CLASS_KEY] == memory_class, (
        "log redaction must not normalize or overwrite business categories"
    )
    assert unit.system_metadata[MD_TITLE_KEY] == title, "business metadata must remain intact"
    assert unit.system_metadata[COORDS_KEY]["team"] == team, (
        "business coordinates must remain intact"
    )


@pytest.mark.parametrize("filename,project", [
    ("../../USER.md", ""), ("..\\..\\USER.md", ""), ("/USER.md", ""),
    ("C:USER.md", ""), ("MEMORY.md", "../victim"), ("MEMORY.md", "p/../victim"),
])
@pytest.mark.parametrize("operation", ["read", "edit", "restore"])
def test_file_operations_reject_non_basename_coordinates(tmp_path, filename, project, operation):
    store = _store(tmp_path)
    profile = tmp_path / "USER.md"
    profile.write_text("# profile\nprivate fact\n\n", encoding="utf-8")
    original = profile.read_bytes()
    with pytest.raises(ValidationError):
        if operation == "read":
            store.read_content(SCOPE, filename, project=project)
        elif operation == "edit":
            store.edit_content(SCOPE, filename, "private fact", "changed", project=project)
        else:
            store.restore_content(SCOPE, filename, "changed", project=project)
    assert profile.read_bytes() == original
