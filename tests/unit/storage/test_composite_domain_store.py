"""CompositeDomainStore.read_md_file / edit_md_file / _supersede_shadow_for_md（F08）。

文档模式数据面的 md 文件级读写：read 按块算 content_hash 反查 shadow；
edit 走继承式 SUPERSEDE（元数据继承 + supersedes 版本链 + 旧版标记 SUPERSEDED）。
跨块对齐（块数一致按 index 继承）+ 不对齐退化兜底（无 supersedes）+ 写窗保护 + 非文档模式拒绝。

失效方向：
- edit 的 SUPERSEDE 不继承元数据 → 版本链断、元数据丢失（与看门狗删旧建新同病）；
- 不对齐退化用 latest_scope_by_md 而非发起者 scope → fallback unit 落他 scope，
  get_units(scope,[id]) 返回空、违反返回契约（F08 D4.1 已修正）；
- 非文档模式未拒绝 → InMemoryEngine 无 md 文件却返回空/静默成功，掩盖配置错误。
"""

from __future__ import annotations

# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
from dataclasses import replace

import pytest

from jiuwen_memory.common.bootstrap import register_plugins
from jiuwen_memory.common.errors import NotFoundError, PermissionDeniedError, ValidationError
from jiuwen_memory.common.type_def import (
    COORDS_KEY,
    MD_FILENAME_KEY,
    MD_TITLE_KEY,
    MEMORY_CLASS_KEY,
    LifecycleState,
    MemoryUnit,
    Scope,
    Segment,
)
from jiuwen_memory.config.context import AssemblyContext
from jiuwen_memory.storage import bootstrap as sb
from jiuwen_memory.storage.domain_store_impl.composite_domain_store import (
    CompositeDomainStore,
)
from jiuwen_memory.storage.store_manager import StoreManagerProducer

pytestmark = pytest.mark.unit

SCOPE = Scope(org="acme", user="u1")


def _build_doc_store(tmp_path) -> CompositeDomainStore:
    """装配文档模式 DomainStore（markdown + sqlite shadow + write_document=true）。"""
    sb.register_backends()
    register_plugins()
    StoreManagerProducer.reset_all()
    ctx = AssemblyContext.from_dict(
        {
            "globals": {"write_document": True, "watch_document": False},
            "kv_store": {"default": "memory"},
            "markdown_store": {
                "default": {"target": "local", "params": {"root": str(tmp_path)}}
            },
            "shadow_index": {
                "default": {
                    "target": "sqlite",
                    "params": {"db_path": str(tmp_path / "shadow.db")},
                }
            },
            "store_manager": {
                "default": {
                    "target": "composite",
                    "params": {"domain_stores": {"default": {"kv_store": "default"}}},
                }
            },
        }
    )
    manager = StoreManagerProducer.build_named("default", ctx)
    return manager.domain_store("default")


def _write_unit(
    ds: CompositeDomainStore,
    uid: str,
    content: str,
    scope: Scope = SCOPE,
    metadata: dict | None = None,
) -> MemoryUnit:
    """经 DomainStore.add 写入文档模式 unit（md + shadow 双写）。"""
    unit = MemoryUnit(
        id=uid,
        scope=scope,
        segments=[Segment(content=content)],
        system_metadata=dict(metadata or {MEMORY_CLASS_KEY: "long_term_memory"}),
    )
    ds.add(scope, [unit])
    return unit


# -- read_md_file（F08 §D1）-------------------------------------------------- #


def test_read_md_file_returns_units_matching_blocks(tmp_path) -> None:
    """read 按块算 content_hash 反查 shadow，返回完整 MemoryUnit list。"""
    ds = _build_doc_store(tmp_path)
    _write_unit(ds, "u1", "hello world")
    _write_unit(ds, "u2", "second memory")

    units = ds.read_md_file(SCOPE, "MEMORY.md", project="")
    contents = [u.segments[0].content for u in units]
    assert "hello world" in contents, f"u1 not found in read: {contents}"
    assert "second memory" in contents, f"u2 not found in read: {contents}"
    assert {u.id for u in units} == {"u1", "u2"}, f"ids mismatch: {[u.id for u in units]}"


def test_read_md_file_empty_when_no_content(tmp_path) -> None:
    """文件无内容（无 unit 写入）→ 返回空 list。"""
    ds = _build_doc_store(tmp_path)
    assert ds.read_md_file(SCOPE, "MEMORY.md", project="") == []


def test_read_md_file_line_range_skips_partial_blocks(tmp_path) -> None:
    """line_range 切断块的 hash 匹配不上完整块，自然跳过（F08 已知遗留 6）。"""
    ds = _build_doc_store(tmp_path)
    _write_unit(ds, "u1", "hello world")
    # 完整行切片应命中；只切部分行的切片算出的 hash 匹配不上完整块
    full = ds.read_md_file(SCOPE, "MEMORY.md", project="")
    assert len(full) == 1


def test_read_md_file_line_range_hash_content_not_treated_as_title(tmp_path) -> None:
    """切片首行是 ``#`` 开头正文行时不被当标题丢弃（committer 意见修复）。

    正文 ``#1 里程碑`` 落 md 第二行（首行是标题行 ``# ``）。``line_range=(2, 2)``
    切片首行即该正文行——若把它当标题整行丢弃，hash 反查落空、unit 在读取路径上
    被判「不存在/待删」。修正后 ``read_md_file`` 传 ``first_line_is_title=False``，
    该行算作正文、反查命中返回完整 unit。
    """
    ds = _build_doc_store(tmp_path)
    _write_unit(ds, "u1", "#1 里程碑")
    sliced = ds.read_md_file(SCOPE, "MEMORY.md", project="", line_range=(2, 2))
    assert [u.id for u in sliced] == ["u1"], f"# 开头正文行被当标题丢弃: {[u.id for u in sliced]}"


def test_read_md_file_scope_projection_is_required_for_routed_units(tmp_path) -> None:
    """routed 落盘 scope=Scope(org, space)（主体维空）时，raw scope（org+user）反查返空。

    read_md_file 与 routing 互操作缝隙的存储层根因：写入侧 router 把落盘 scope 归一为
    ``Scope(org, space)``，read_md_file 的 hash 反查（``find_unit_ids_by_content_hash``
    5 段等值）拿调用方 raw scope（org+user）去匹配 → space/user 两段结构错位 → 静默返空。
    方案甲在 API 层把 raw scope 折算成空间级 scope，本测试第二段证明折算后的形态命中。
    """
    ds = _build_doc_store(tmp_path)
    landed = Scope(org="acme", space="p_p1")  # router 判定后的落盘形态（主体维恒空）
    _write_unit(
        ds,
        "u1",
        "project memory",
        scope=landed,
        metadata={MEMORY_CLASS_KEY: "long_term_memory", "project": "p1"},
    )

    # 调用方自然上下文（org+user）：反查 5 段等值错位 → 静默返空（修改前现象）
    assert ds.read_md_file(SCOPE, "MEMORY.md", project="p1") == []

    # 空间级 scope（方案甲折算后的形态）：命中
    units = ds.read_md_file(landed, "MEMORY.md", project="p1")
    assert [u.id for u in units] == ["u1"]


def test_read_md_file_rejects_non_document_mode(tmp_path) -> None:
    """非文档模式（write_document=false）→ ValidationError。"""
    sb.register_backends()
    register_plugins()
    StoreManagerProducer.reset_all()
    ctx = AssemblyContext.from_dict(
        {
            "globals": {"write_document": False},
            "kv_store": {"default": "memory"},
            "store_manager": {
                "default": {
                    "target": "composite",
                    "params": {"domain_stores": {"default": {"kv_store": "default"}}},
                }
            },
        }
    )
    manager = StoreManagerProducer.build_named("default", ctx)
    ds = manager.domain_store("default")
    with pytest.raises(ValidationError, match="document mode"):
        ds.read_md_file(SCOPE, "MEMORY.md", project="")


# -- edit_md_file：继承式 SUPERSEDE（F08 §D4）------------------------------- #


def test_profile_read_excludes_superseded_version_when_body_is_restored(tmp_path) -> None:
    ds = _build_doc_store(tmp_path)
    metadata = {MEMORY_CLASS_KEY: "user_profile"}
    _write_unit(ds, "old", "用户的居住城市是呼伦贝尔。", metadata=metadata)
    ds.edit_md_file(SCOPE, "USER.md", "呼伦贝尔", "克拉玛依")
    _write_unit(ds, "restored", "用户的居住城市是呼伦贝尔。", metadata=metadata)

    units = ds.read_md_file(SCOPE, "USER.md")
    assert {unit.content for unit in units} == {
        "用户的居住城市是呼伦贝尔。", "用户的居住城市是克拉玛依。",
    }
    assert "old" not in {unit.id for unit in units}


def test_profile_edit_supersedes_all_duplicate_versions_in_own_scope(tmp_path) -> None:
    ds = _build_doc_store(tmp_path)
    metadata = {MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "居住城市"}
    _write_unit(ds, "old1", "用户的居住城市是呼伦贝尔。", metadata=metadata)
    duplicate = MemoryUnit(
        id="old2", scope=SCOPE, segments=[Segment(content="用户的居住城市是呼伦贝尔。")],
        system_metadata={**metadata, "md_filename": "USER.md"},
    )
    ds._raw_shadow_index().insert_units(SCOPE, [duplicate])

    (updated,) = ds.edit_md_file(SCOPE, "USER.md", "呼伦贝尔", "克拉玛依")

    assert updated.supersedes in {"old1", "old2"}
    assert updated.system_metadata[MD_TITLE_KEY] == "居住城市"
    assert all(unit.lifecycle is LifecycleState.SUPERSEDED
               for unit in ds.get(SCOPE, ["old1", "old2"]))
    assert all(unit.temporal.t_invalid is not None
               for unit in ds.get(SCOPE, ["old1", "old2"]))


def test_profile_edit_inherits_active_metadata_instead_of_later_history(tmp_path) -> None:
    from datetime import UTC, datetime

    ds = _build_doc_store(tmp_path)
    metadata = {MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "current"}
    _write_unit(ds, "active", "用户住在上海。", metadata=metadata)
    historical = MemoryUnit(
        id="historical", scope=SCOPE, segments=[Segment(content="用户住在上海。")],
        lifecycle=LifecycleState.SUPERSEDED,
        system_metadata={**metadata, MD_TITLE_KEY: "stale", "md_filename": "USER.md"},
    )
    historical.temporal.t_invalid = datetime.now(UTC)
    ds._raw_shadow_index().insert_units(SCOPE, [historical])

    (updated,) = ds.edit_md_file(SCOPE, "USER.md", "上海", "杭州")

    assert updated.supersedes == "active"
    assert updated.system_metadata[MD_TITLE_KEY] == "current"


@pytest.mark.parametrize("fail_update", [False, True])
def test_authorized_profile_edit_updates_all_agents_atomically(tmp_path, monkeypatch, fail_update):
    ds = _build_doc_store(tmp_path)
    sibling = replace(SCOPE, agent="a2")
    metadata = {MEMORY_CLASS_KEY: "user_profile", "md_filename": "USER.md"}
    _write_unit(ds, "a1", "用户住在上海。", metadata=metadata)
    shadow = ds._raw_shadow_index()
    shadow.insert_units(sibling, [MemoryUnit(
        id="a2", scope=sibling, segments=[Segment(content="用户住在上海。")],
        system_metadata=metadata,
    )])
    if fail_update:
        original = shadow._store._update_one

        def fail_second(conn, unit):
            if unit.id == "a2":
                raise RuntimeError("second agent update failed")
            return original(conn, unit)

        monkeypatch.setattr(shadow._store, "_update_one", fail_second)
        with pytest.raises(RuntimeError, match="second agent"):
            ds.edit_md_file(SCOPE, "USER.md", "上海", "杭州",
                            collective_path="USER.md", profile_scopes=[SCOPE, sibling])
        assert shadow.get_units(SCOPE, ["a1"])[0].lifecycle is LifecycleState.ACTIVE
        assert shadow.get_units(sibling, ["a2"])[0].lifecycle is LifecycleState.ACTIVE
        assert "上海" in ds._raw_markdown().read_content(SCOPE, "USER.md")
        assert len(shadow.list_units_by_md(SCOPE, "USER.md")) == 2
        return

    ds.edit_md_file(SCOPE, "USER.md", "上海", "杭州",
                    collective_path="USER.md", profile_scopes=[SCOPE, sibling])
    for scope, uid in ((SCOPE, "a1"), (sibling, "a2")):
        old = shadow.get_units(scope, [uid])[0]
        assert old.lifecycle is LifecycleState.SUPERSEDED
        assert old.system_metadata["md_edit_superseded"] is True


@pytest.mark.parametrize("axis", ["org", "space", "user", "session"])
def test_shared_profile_edit_rejects_unrelated_scope(tmp_path, axis):
    ds = _build_doc_store(tmp_path)
    _write_unit(ds, "old", "用户住在上海。", metadata={MEMORY_CLASS_KEY: "user_profile"})
    unrelated = replace(SCOPE, **{axis: "another"})
    with pytest.raises(ValidationError, match="cannot cross"):
        ds.edit_md_file(SCOPE, "USER.md", "上海", "杭州",
                        profile_scopes=[SCOPE, unrelated])
    assert ds.get(SCOPE, ["old"])[0].lifecycle is LifecycleState.ACTIVE


@pytest.mark.parametrize("memory_class,filename", [
    ("user_profile", "USER.md"), ("long_term_memory", "MEMORY.md"),
])
def test_edit_md_file_refreshes_stale_heading_and_shadow(tmp_path, memory_class, filename) -> None:
    ds = _build_doc_store(tmp_path)
    _write_unit(ds, "u1", "用户居住在上海。", metadata={
        MEMORY_CLASS_KEY: memory_class, MD_TITLE_KEY: "居住地上海",
    })
    _write_unit(ds, "u2", "喜欢游泳", metadata={
        MEMORY_CLASS_KEY: memory_class, MD_TITLE_KEY: "爱好",
    })

    (updated,) = ds.edit_md_file(SCOPE, filename, "用户居住在上海。", "用户居住在杭州。")

    assert (tmp_path / updated.system_metadata["md_filename"]).read_text(encoding="utf-8") == (
        "# 居住地杭州\n用户居住在杭州。\n\n# 爱好\n喜欢游泳\n\n"
    )
    assert updated.system_metadata[MD_TITLE_KEY] == "居住地杭州"
    assert updated.supersedes == "u1"
    assert ds.get(SCOPE, ["u1"])[0].lifecycle is LifecycleState.SUPERSEDED


def test_explicit_title_edit_updates_shadow_anchor_for_next_body_edit(tmp_path) -> None:
    ds = _build_doc_store(tmp_path)
    _write_unit(ds, "u1", "用户居住在上海。", metadata={
        MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "居住地上海",
    })

    (title_updated,) = ds.edit_md_file(
        SCOPE, "USER.md", "# 居住地上海", "# 常住城市上海",
    )
    (body_updated,) = ds.edit_md_file(
        SCOPE, "USER.md", "用户居住在上海。", "用户居住在杭州。",
    )

    assert title_updated.id == "u1"
    assert title_updated.system_metadata[MD_TITLE_KEY] == "常住城市上海"
    assert (tmp_path / "USER.md").read_text(encoding="utf-8") == (
        "# 常住城市杭州\n用户居住在杭州。\n\n"
    )
    assert body_updated.system_metadata[MD_TITLE_KEY] == "常住城市杭州"
    assert body_updated.supersedes == "u1"


def test_title_edit_targets_duplicate_body_by_old_heading(tmp_path) -> None:
    ds = _build_doc_store(tmp_path)
    for uid, title in (("u1", "# 上海"), ("u2", "杭州")):
        _write_unit(ds, uid, "相同正文", metadata={
            MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: title,
        })
    (updated,) = ds.edit_md_file(SCOPE, "USER.md", "# # 上海", "# # 北京")
    assert updated.id == "u1"
    units = {unit.id: unit for unit in ds.get(SCOPE, ["u2", "u1"])}
    assert units["u1"].system_metadata[MD_TITLE_KEY] == "# 北京"
    assert units["u2"].system_metadata[MD_TITLE_KEY] == "杭州"


def test_edit_md_file_aligned_inherits_metadata_and_supersedes(tmp_path) -> None:
    """对齐场景（块数不变）：新 unit 继承旧 unit 元数据 + supersedes 指向旧 id。

    旧版标记 SUPERSEDED + t_invalid。
    """
    ds = _build_doc_store(tmp_path)
    _write_unit(
        ds,
        "u1",
        "hello world",
        metadata={
            MEMORY_CLASS_KEY: "long_term_memory",
            COORDS_KEY: {"project": ""},
            "user_key": "preserved",
        },
    )

    new_units = ds.edit_md_file(SCOPE, "MEMORY.md", "hello world", "hello NEW", project="")
    assert len(new_units) == 1, f"expect 1 new unit, got {len(new_units)}"
    new_u = new_units[0]
    # 新 content
    assert new_u.segments[0].content == "hello NEW", (
        f"content mismatch: {new_u.segments[0].content!r}"
    )
    # supersedes 指向旧 id
    assert new_u.supersedes == "u1", f"supersedes mismatch: {new_u.supersedes!r}"
    # 元数据继承（user_key 保留）
    assert new_u.system_metadata.get("user_key") == "preserved", (
        f"metadata not inherited: {new_u.system_metadata}"
    )
    # 新版 ACTIVE
    assert new_u.lifecycle is LifecycleState.ACTIVE

    # 旧版标记 SUPERSEDED（经 shadow 读回验证）
    shadow = ds._raw_shadow_index()
    old = shadow.get_units(SCOPE, ["u1"])[0]
    assert old.lifecycle is LifecycleState.SUPERSEDED, f"old not SUPERSEDED: {old.lifecycle}"
    assert old.temporal.t_invalid is not None, "old t_invalid not set"


def test_edit_md_file_returns_new_unit_not_old(tmp_path) -> None:
    """返回新 unit（新 id），非旧 unit——旧版已失效，返回它会让调用方误用失效 id。"""
    ds = _build_doc_store(tmp_path)
    _write_unit(ds, "u1", "hello")
    new_units = ds.edit_md_file(SCOPE, "MEMORY.md", "hello", "goodbye", project="")
    assert new_units[0].id != "u1", "edit returned old unit id"
    assert new_units[0].id  # 新 id 非空


def test_edit_md_file_unaligned_fallback_no_supersedes(tmp_path) -> None:
    """不对齐场景（合并/拆分）：退化兜底，新 unit 无 supersedes，scope 取发起者。"""
    ds = _build_doc_store(tmp_path)
    _write_unit(ds, "u1", "alpha")
    _write_unit(ds, "u2", "beta")
    # 跨块合并：old_text 跨两个块，替换后合并成一个块 → 块数减 1（不对齐）
    full = ds._raw_markdown().read_content(SCOPE, "MEMORY.md", project="")
    # md 结构：`# \nalpha\n\n# \nbeta\n\n`，跨块 old_text 跨块间 ``\n\n`` + 标题行
    assert "alpha" in full and "beta" in full
    old_cross = "alpha\n\n# \nbeta"
    assert full.count(old_cross) == 1, f"cross-block old not unique: {full!r}"

    new_units = ds.edit_md_file(SCOPE, "MEMORY.md", old_cross, "merged", project="")
    # 不对齐 → fallback unit 无 supersedes
    assert len(new_units) >= 1
    for u in new_units:
        assert u.supersedes is None or u.supersedes == "", (
            f"fallback unit should have no supersedes, got {u.supersedes!r}"
        )
        # scope 取发起者（当前 scope）
        assert u.scope == SCOPE, f"fallback scope not originator: {u.scope}"
        # provenance 标 md_edit_fallback
        assert "md_edit_fallback" in (u.provenance or []), (
            f"fallback provenance missing: {u.provenance}"
        )


def test_edit_md_file_unaligned_fallback_keeps_empty_project_searchable(tmp_path) -> None:
    """无 project 文件跨块合并：fallback unit project 落空串，全文检索可召回。

    回归（检视意见）：fallback project 反推曾把 ``memory/MEMORY.md`` 第二段
    "MEMORY.md" 当 project，落错 project 列后检索兜底 ``project=''`` 召不回。
    """
    from jiuwen_memory.storage.types import TextQuery

    ds = _build_doc_store(tmp_path)
    _write_unit(ds, "u1", "alpha")
    _write_unit(ds, "u2", "beta")
    old_cross = "alpha\n\n# \nbeta"
    full = ds._raw_markdown().read_content(SCOPE, "MEMORY.md", project="")
    assert full.count(old_cross) == 1, f"cross-block old not unique: {full!r}"

    new_units = ds.edit_md_file(SCOPE, "MEMORY.md", old_cross, "merged", project="")
    assert len(new_units) == 1, f"expect 1 merged unit, got {len(new_units)}"
    new_u = new_units[0]
    # project 落空串（而非误判成 "MEMORY.md"），跨项目可见
    assert new_u.system_metadata.get("project") == "", (
        f"fallback project should be empty, got {new_u.system_metadata.get('project')!r}"
    )

    # 无 project 谓词全文检索能召回合并后的新 unit（检索兜底 project=''）
    shadow = ds._raw_shadow_index()
    hits = shadow.search_fulltext(SCOPE, TextQuery(text="merged", top_k=10))
    hit_ids = {h.id for h in hits}
    assert new_u.id in hit_ids, (
        f"merged unit not searchable by fulltext: {new_u.id} not in {hit_ids}"
    )


def test_edit_md_file_old_text_not_unique_raises(tmp_path) -> None:
    """old_text 不唯一（count>1）→ ValidationError。"""
    ds = _build_doc_store(tmp_path)
    _write_unit(ds, "u1", "dup")
    _write_unit(ds, "u2", "dup")
    with pytest.raises(ValidationError, match="not unique"):
        ds.edit_md_file(SCOPE, "MEMORY.md", "dup", "unique", project="")


def test_edit_md_file_rejects_non_document_mode(tmp_path) -> None:
    """非文档模式 → ValidationError（read_md_file 同）。"""
    sb.register_backends()
    register_plugins()
    StoreManagerProducer.reset_all()
    ctx = AssemblyContext.from_dict(
        {
            "globals": {"write_document": False},
            "kv_store": {"default": "memory"},
            "store_manager": {
                "default": {
                    "target": "composite",
                    "params": {"domain_stores": {"default": {"kv_store": "default"}}},
                }
            },
        }
    )
    manager = StoreManagerProducer.build_named("default", ctx)
    ds = manager.domain_store("default")
    with pytest.raises(ValidationError, match="document mode"):
        ds.edit_md_file(SCOPE, "MEMORY.md", "x", "y", project="")


def test_edit_md_file_write_window_protects_against_watchdog(tmp_path) -> None:
    """写窗保护：edit 的操作上下文在退出时保证关窗（即使异常也关）。

    用 edit 成功后验证写窗状态已关闭（写入期间 write_window_open 为真，
    edit 完成后应为假）。这守护看门狗在 edit 同步 shadow 期间误触发 _sync_one。
    """
    from jiuwen_memory.storage.sync_gate import write_window_open

    ds = _build_doc_store(tmp_path)
    _write_unit(ds, "u1", "hello")
    assert not write_window_open(), "window should be closed before edit"
    ds.edit_md_file(SCOPE, "MEMORY.md", "hello", "world", project="")
    assert not write_window_open(), "window must be closed after edit (finally)"


def test_edit_md_file_rolls_back_on_shadow_failure(tmp_path, monkeypatch) -> None:
    """shadow 同步失败 → md 回滚 + shadow 自回滚，等价未发生（S09 §12 写失败补偿）。

    注入 shadow.update_units 抛错（模拟标旧事务失败：新 unit 已落、旧 unit 因事务回滚
    仍 ACTIVE）——应删除刚插的新 unit + md 回写旧全文，且同一 old_text 可重试
    （检视意见 P1：修复前 md 已改、shadow 残留、重试因 old_text 消失报 NotFoundError）。
    """
    ds = _build_doc_store(tmp_path)
    _write_unit(ds, "u1", "hello world")
    shadow = ds._raw_shadow_index()

    def _boom(_scope: Scope, _units: list[MemoryUnit]) -> None:
        raise RuntimeError("injected shadow update failure")

    monkeypatch.setattr(shadow, "update_units", _boom)

    with pytest.raises(RuntimeError, match="injected"):
        ds.edit_md_file(SCOPE, "MEMORY.md", "hello world", "hello NEW", project="")

    # md 回滚：旧全文恢复、new 内容不残留
    md_text = ds._raw_markdown().read_content(SCOPE, "MEMORY.md", project="")
    assert "hello world" in md_text, f"md not rolled back: {md_text!r}"
    assert "hello NEW" not in md_text, f"new content leaked into md: {md_text!r}"

    # shadow 自回滚：该 md 文件下只剩旧 unit u1（刚插的新 unit 已删）
    ids = [uid for uid, _ in shadow.list_units_by_md(SCOPE, "memory/MEMORY.md")]
    assert ids == ["u1"], f"new unit not rolled back: {ids}"

    # 旧 unit 仍 ACTIVE（标旧事务回滚，未被 SUPERSEDED）
    assert shadow.get_units(SCOPE, ["u1"])[0].lifecycle is LifecycleState.ACTIVE

    # 撤销注入后重试可用：补偿后同一 old_text 再次唯一命中
    monkeypatch.undo()
    metadata = {
        "collective_destination": "project", "project": "repo",
        "team": "original", MEMORY_CLASS_KEY: "daily_memory", MD_TITLE_KEY: "Original",
    }
    diary = _write_unit(ds, "diary", "shared wording", metadata=metadata)
    diary_path = tmp_path / diary.system_metadata[MD_FILENAME_KEY]
    before_diary = diary_path.read_text(encoding="utf8")
    with monkeypatch.context() as changes:
        changes.setattr(shadow, "insert_units", _boom)
        with pytest.raises(RuntimeError, match="injected"):
            _write_unit(ds, "duplicate", "shared wording", metadata={
                **metadata, "team": "other", MD_TITLE_KEY: "Other",
            })
    assert diary_path.read_text(encoding="utf8") == before_diary
    diary_path.write_text("shared wording\n", encoding="utf8")
    revision = MemoryUnit(
        id="revision", scope=SCOPE, supersedes=diary.id,
        segments=[Segment("corrected wording")], system_metadata=dict(diary.system_metadata),
    )
    ds.add(SCOPE, [revision])
    diary.lifecycle = LifecycleState.SUPERSEDED
    ds.update(SCOPE, [diary])
    active = shadow.list_units_by_md(
        SCOPE, diary.system_metadata[MD_FILENAME_KEY], lifecycle=LifecycleState.ACTIVE.value,
    )
    assert [unit_id for unit_id, _ in active] == [revision.id]
    assert diary_path.read_text(encoding="utf8") == "# Original\ncorrected wording\n\n"
    forgotten = _write_unit(ds, "forgotten", "Missing note", metadata={
        **metadata, "team": "other", MD_TITLE_KEY: "Other",
    })
    purged = _write_unit(ds, "purged", "Another missing note", metadata=metadata)
    before_overwrite = diary_path.read_text(encoding="utf8")
    overwrite = replace(revision, segments=[Segment(forgotten.content)])
    with pytest.raises(ValidationError, match="cannot duplicate another block"):
        ds.update(SCOPE, [overwrite])
    assert diary_path.read_text(encoding="utf8") == before_overwrite
    assert shadow.get_units(SCOPE, [revision.id])[0].content == revision.content

    diary_path.write_text("corrected wording\n", encoding="utf8")
    forgotten.lifecycle = LifecycleState.FORGOTTEN
    ds.update(SCOPE, [forgotten])
    ds.delete(SCOPE, [purged.id])
    assert shadow.get_units(SCOPE, [forgotten.id])[0].lifecycle is LifecycleState.FORGOTTEN
    assert not shadow.get_units(SCOPE, [purged.id])
    assert diary_path.read_text(encoding="utf8") == "corrected wording\n"
    ds.delete(SCOPE, [revision.id])
    assert not diary_path.read_text(encoding="utf8")

    legacy_file = diary_path.with_name("2020-01-02.md")
    legacy_path = legacy_file.relative_to(tmp_path).as_posix()
    legacy_file.write_text("# Original\nLegacy wording\n\n", encoding="utf8")
    legacy_metadata = {MD_FILENAME_KEY: legacy_path, MEMORY_CLASS_KEY: "daily_memory"}
    legacy = MemoryUnit(
        id="legacy", scope=SCOPE, segments=[Segment("Legacy wording")],
        system_metadata=dict(legacy_metadata),
    )
    shadow.insert_units(SCOPE, [legacy])
    revised = MemoryUnit(
        id="legacy-revision", supersedes=legacy.id, scope=SCOPE,
        segments=[Segment("Revised legacy wording")], system_metadata=dict(legacy_metadata),
    )
    ds.add(SCOPE, [revised])
    legacy.lifecycle = LifecycleState.SUPERSEDED
    ds.update(SCOPE, [legacy])
    assert revised.system_metadata[MD_FILENAME_KEY] == legacy_path
    assert revised.system_metadata["collective_destination"] == "project"
    assert revised.system_metadata["project"] == "repo"
    assert "Revised legacy wording" in legacy_file.read_text(encoding="utf8")
    new_units = ds.edit_md_file(SCOPE, "MEMORY.md", "hello world", "hello NEW", project="")
    assert new_units[0].segments[0].content == "hello NEW"


@pytest.mark.parametrize("axis", ["user", "space", "agent"])
@pytest.mark.parametrize("old_text", [
    "private fact", "# victim", "own fact\n\n# victim\nprivate fact", "\n\n# victim",
])
def test_edit_rejects_foreign_blocks_before_writing(tmp_path, monkeypatch, axis, old_text):
    ds = _build_doc_store(tmp_path)
    other = replace(SCOPE, **{axis: "other"})
    _write_unit(ds, "own", "own fact", metadata={MD_TITLE_KEY: "own", "project": "p"})
    _write_unit(ds, "victim", "private fact", scope=other,
                metadata={MD_TITLE_KEY: "victim", "project": "p"})
    document = tmp_path / "memory/p/MEMORY.md"
    before = document.read_bytes()
    shadow = ds._raw_shadow_index()
    rows = shadow.list_units_by_md(SCOPE, "memory/p/MEMORY.md")

    def unexpected_write(*_args, **_kwargs):
        pytest.fail("Unauthorized edit reached the Markdown writer")

    monkeypatch.setattr(ds._raw_markdown(), "edit_content", unexpected_write)
    with pytest.raises(PermissionDeniedError):
        ds.edit_md_file(SCOPE, "MEMORY.md", old_text, "changed", project="p")
    assert document.read_bytes() == before
    assert shadow.list_units_by_md(SCOPE, "memory/p/MEMORY.md") == rows
    assert ds.get(other, ["victim"])[0].lifecycle is LifecycleState.ACTIVE


@pytest.mark.parametrize("foreign_state", [None, LifecycleState.ACTIVE, LifecycleState.ARCHIVED])
def test_edit_rejects_unknown_or_ambiguous_ownership(tmp_path, foreign_state):
    ds = _build_doc_store(tmp_path)
    _write_unit(ds, "own", "known fact", metadata={MEMORY_CLASS_KEY: "user_profile"})
    profile = tmp_path / "USER.md"
    if foreign_state is not None:
        other = Scope(org="acme", user="another")
        ds._raw_shadow_index().insert_units(other, [MemoryUnit(
            id="other", scope=other, lifecycle=foreign_state,
            segments=[Segment(content="known fact")],
            system_metadata={MEMORY_CLASS_KEY: "user_profile", "md_filename": "USER.md"},
        )])
        [visible] = ds.read_md_file(other, "USER.md")
        assert visible.id == "other" and visible.lifecycle is foreign_state
        old_text = "known fact"
    else:
        profile.write_text(profile.read_text(encoding="utf-8") + "# manual\nunknown fact\n\n",
                           encoding="utf-8")
        old_text = "unknown fact"
    before = profile.read_bytes()
    with pytest.raises(PermissionDeniedError):
        ds.edit_md_file(SCOPE, "USER.md", old_text, "changed")
    assert profile.read_bytes() == before
    assert ds.get(SCOPE, ["own"])[0].lifecycle is LifecycleState.ACTIVE


# -- delete_md_file（整块遗忘，不保留继任版本）-------------------------------- #


def test_delete_md_file_removes_block_with_title_and_shadow(tmp_path) -> None:
    """issue #379：删除整条记忆 = md 块（含标题）+ shadow unit 同步删除，不留继任版本。"""
    ds = _build_doc_store(tmp_path)
    _write_unit(ds, "u1", "用户居住在呼伦贝尔", metadata={
        MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "居住城市", "md_filename": "USER.md",
    })
    _write_unit(ds, "u2", "用户喜欢喝咖啡", metadata={
        MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "口味偏好", "md_filename": "USER.md",
    })
    profile = tmp_path / "USER.md"
    assert profile.read_text(encoding="utf8").count("\n\n") == 2

    assert ds.delete_md_file(SCOPE, "USER.md", "呼伦贝尔") == ["u1"]

    text = profile.read_text(encoding="utf8")
    assert "呼伦贝尔" not in text and "居住城市" not in text, text
    assert text == "# 口味偏好\n用户喜欢喝咖啡\n\n"
    shadow = ds._raw_shadow_index()
    assert shadow.get_units(SCOPE, ["u1"]) == []
    assert shadow.get_units(SCOPE, ["u2"])[0].lifecycle is LifecycleState.ACTIVE
    # 删到只剩一条再删一条：允许删空（edit 的「必须保留非空块」校验不适用于整块遗忘）。
    assert ds.delete_md_file(SCOPE, "USER.md", "咖啡", item_id="u2") == ["u2"]
    assert profile.read_text(encoding="utf8") == ""


def test_delete_md_file_shared_profile_removes_block_backed_by_other_agent(tmp_path) -> None:
    """共享画像：块由兄弟 agent scope 的 unit 承载时，经授权的 profile_scopes 一并删除。"""
    ds = _build_doc_store(tmp_path)
    sibling = Scope(org="acme", user="u1", agent="other_agent")
    metadata = {
        MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "居住城市", "md_filename": "USER.md",
    }
    _write_unit(ds, "u1", "用户居住在呼伦贝尔", metadata=metadata)
    _write_unit(ds, "u2", "用户喜欢喝咖啡", scope=sibling, metadata={
        MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "口味偏好", "md_filename": "USER.md",
    })

    with pytest.raises(ValidationError, match="original scope"):
        ds.delete_md_file(
            SCOPE, "USER.md", "咖啡", collective_path="USER.md", profile_scopes=[sibling],
        )
    deleted = ds.delete_md_file(
        SCOPE, "USER.md", "咖啡", collective_path="USER.md", profile_scopes=[SCOPE, sibling],
    )
    assert deleted == ["u2"]
    assert (tmp_path / "USER.md").read_text(encoding="utf8") == "# 居住城市\n用户居住在呼伦贝尔\n\n"


def test_delete_md_file_duplicate_body_requires_item_id(tmp_path) -> None:
    """内容重复的多条记忆：old_text 命中多块时拒绝，按 item_id 才能删指定的一条。"""
    ds = _build_doc_store(tmp_path)
    metadata = {
        MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "旧城市", "md_filename": "USER.md",
    }
    _write_unit(ds, "u1", "用户居住在呼伦贝尔", metadata=metadata)
    _write_unit(ds, "u2", "用户喜欢喝咖啡", metadata={
        MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "口味偏好", "md_filename": "USER.md",
    })
    _write_unit(ds, "u3", "用户居住在呼伦贝尔", metadata={
        MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "新城市", "md_filename": "USER.md",
    })
    profile = tmp_path / "USER.md"
    before = profile.read_text(encoding="utf8")

    with pytest.raises(ValidationError, match="matches 2 memory blocks"):
        ds.delete_md_file(SCOPE, "USER.md", "呼伦贝尔")
    with pytest.raises(NotFoundError, match="not found"):
        ds.delete_md_file(SCOPE, "USER.md", "不存在的记忆")
    with pytest.raises(ValidationError, match="requires old_text or item_id"):
        ds.delete_md_file(SCOPE, "USER.md", "")
    with pytest.raises(NotFoundError):
        ds.delete_md_file(SCOPE, "USER.md", "呼伦贝尔", item_id="missing")
    assert profile.read_text(encoding="utf8") == before

    assert ds.delete_md_file(SCOPE, "USER.md", "", item_id="u3") == ["u3"]
    shadow = ds._raw_shadow_index()
    assert shadow.get_units(SCOPE, ["u3"]) == []
    assert shadow.get_units(SCOPE, ["u1"])[0].lifecycle is LifecycleState.ACTIVE
    assert profile.read_text(encoding="utf8").count("呼伦贝尔") == 1
    assert "# 旧城市\n" in profile.read_text(encoding="utf8")
    assert "# 新城市\n" not in profile.read_text(encoding="utf8")


@pytest.mark.parametrize("by_id", [False, True])
def test_delete_md_file_multiline_block_removes_all_shadow_rows(tmp_path, by_id):
    ds = _build_doc_store(tmp_path)
    for uid, text in (("u1", "first fact"), ("u2", "second fact")):
        _write_unit(ds, uid, text, metadata={
            MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "Facts", "md_filename": "USER.md",
        })
    profile = tmp_path / "USER.md"
    profile.write_text("# Facts\nfirst fact\nsecond fact\n\n", encoding="utf8")

    deleted = ds.delete_md_file(
        SCOPE, "USER.md", "" if by_id else "first fact", item_id="u2" if by_id else "",
    )
    assert set(deleted) == {"u1", "u2"}
    assert profile.read_text(encoding="utf8") == ""
    assert ds._raw_shadow_index().get_units(SCOPE, ["u1", "u2"]) == []


def test_delete_md_file_cannot_remove_another_scope_block(tmp_path):
    ds = _build_doc_store(tmp_path)
    victim = Scope(org="acme", user="victim")
    _write_unit(ds, "private", "private fact", scope=victim)
    path = tmp_path / "memory" / "MEMORY.md"
    before = path.read_text(encoding="utf8")
    with pytest.raises(NotFoundError, match="No matching active memory"):
        ds.delete_md_file(SCOPE, "MEMORY.md", "private fact")
    assert path.read_text(encoding="utf8") == before
    assert ds._raw_shadow_index().get_units(victim, ["private"])[0].content == "private fact"


def test_delete_md_file_rejects_non_document_mode(tmp_path) -> None:
    """非文档模式（write_document=false）→ ValidationError。"""
    sb.register_backends()
    register_plugins()
    StoreManagerProducer.reset_all()
    ctx = AssemblyContext.from_dict(
        {
            "globals": {"write_document": False},
            "kv_store": {"default": "memory"},
            "store_manager": {
                "default": {
                    "target": "composite",
                    "params": {"domain_stores": {"default": {"kv_store": "default"}}},
                }
            },
        }
    )
    ds = StoreManagerProducer.build_named("default", ctx).domain_store("default")
    with pytest.raises(ValidationError, match="document mode"):
        ds.delete_md_file(SCOPE, "MEMORY.md", "anything")


def test_delete_md_file_rolls_back_md_on_shadow_failure(tmp_path, monkeypatch) -> None:
    ds = _build_doc_store(tmp_path)
    _write_unit(ds, "u1", "rollback wording", metadata={
        MEMORY_CLASS_KEY: "long_term_memory", MD_TITLE_KEY: "Title", "md_filename": "MEMORY.md",
    })
    path = tmp_path / "memory" / "MEMORY.md"
    before = path.read_text(encoding="utf8")
    shadow = ds._raw_shadow_index()

    def _boom(*_args, **_kwargs):
        raise RuntimeError("injected delete failure")

    with monkeypatch.context() as changes:
        changes.setattr(shadow, "delete_units", _boom)
        with pytest.raises(RuntimeError, match="injected"):
            ds.delete_md_file(SCOPE, "MEMORY.md", "rollback")
    assert path.read_text(encoding="utf8") == before
    assert shadow.get_units(SCOPE, ["u1"])[0].lifecycle is LifecycleState.ACTIVE


@pytest.mark.parametrize("by_id", [False, True])
def test_delete_unique_body_after_manual_title_change(tmp_path, by_id):
    ds = _build_doc_store(tmp_path)
    _write_unit(ds, "renamed", "unique fact", metadata={
        MEMORY_CLASS_KEY: "user_profile", MD_TITLE_KEY: "Old title", "md_filename": "USER.md",
    })
    profile = tmp_path / "USER.md"
    profile.write_text("# New title\nunique fact\n\n", encoding="utf8")
    assert ds.read_md_file(SCOPE, "USER.md")[0].id == "renamed"
    assert ds.delete_md_file(
        SCOPE, "USER.md", "" if by_id else "unique fact", item_id="renamed" if by_id else "",
    ) == ["renamed"]
    assert profile.read_text(encoding="utf8") == ""
    assert ds.get(SCOPE, ["renamed"]) == []


@pytest.mark.parametrize("foreign_duplicate", [False, True])
def test_delete_rejects_unknown_or_foreign_shadow_ownership(tmp_path, foreign_duplicate):
    ds = _build_doc_store(tmp_path)
    _write_unit(ds, "own", "known fact", metadata={MEMORY_CLASS_KEY: "user_profile"})
    profile = tmp_path / "USER.md"
    if foreign_duplicate:
        other = Scope(org="acme", user="another")
        ds._raw_shadow_index().insert_units(other, [MemoryUnit(
            id="foreign", scope=other, segments=[Segment(content="known fact")],
            system_metadata={MEMORY_CLASS_KEY: "user_profile", "md_filename": "USER.md"},
        )])
    else:
        profile.write_text("# Mixed\nknown fact\nunknown fact\n\n", encoding="utf8")
    before = profile.read_bytes()
    with pytest.raises(PermissionDeniedError):
        ds.delete_md_file(SCOPE, "USER.md", "known fact")
    assert profile.read_bytes() == before
    assert ds.get(SCOPE, ["own"])[0].content == "known fact"
    if foreign_duplicate:
        assert ds.get(other, ["foreign"])[0].content == "known fact"


@pytest.mark.parametrize("selector, expected", [
    ("first fact\nsecond fact", {"first", "second"}),
    ("A\nB", set()),
    (None, {"first", "second", "separate-a", "separate-b", "heading-alias"}),
])
def test_read_md_file_filters_actual_blocks_before_index_lookup(tmp_path, selector, expected):
    """An internal full-text selector cannot concatenate separate Markdown blocks."""
    store = _build_doc_store(tmp_path)
    _write_unit(store, "first", "first fact")
    _write_unit(store, "second", "second fact")
    _write_unit(store, "separate-a", "A")
    _write_unit(store, "separate-b", "B")
    _write_unit(store, "heading-alias", "# Facts")
    (tmp_path / "memory/MEMORY.md").write_text(
        "# Facts\nfirst fact\nsecond fact\n\n# One\nA\n\n# Two\nB\n\n"
        "# Other\n# Facts\n\n", encoding="utf8",
    )
    matching_units = store.read_md_file(SCOPE, "MEMORY.md", body_contains=selector)
    assert {unit.id for unit in matching_units} == expected


def test_read_md_file_rejects_block_filter_with_line_range(tmp_path):
    """Full-block selection requires a complete file rather than an arbitrary slice."""
    store = _build_doc_store(tmp_path)
    _write_unit(store, "fact", "A\nB")
    with pytest.raises(ValidationError, match="complete document"):
        store.read_md_file(SCOPE, "MEMORY.md", body_contains="A\nB", line_range=(1, 2))
