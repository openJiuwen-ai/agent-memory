# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""文档模式下 Engine 共用的真源适配辅助。

文档模式（``write_document=true``）下真源是 markdown + 影子索引，KV 不再持有
MemoryUnit。Engine 读取经 ``DomainStore`` 分流到影子索引，lifecycle 改写
（supersede/transition）在 Engine 侧绕过 KV LifecycleManager 直接落影子索引
（KVLifecycleManager 的 supersede/transition/sweep 都从 KVStore 取 unit，文档模式
下走它必 NotFoundError / 静默失效，见 doc-mode-supersede-kv-lifecycle-break）。
本模块收 CloudEngine / AgentEngine 两类 Engine 共用的纯函数，避免复制分叉。
"""

from __future__ import annotations

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def import COORDS_KEY, MD_FILENAME_KEY, Context, MemoryUnit
from jiuwen_memory.storage.domain_store import DomainStore


def edit_document(
    domain: DomainStore, context: Context, filename: str, old_text: str, new_text: str,
) -> list[MemoryUnit]:
    """Dispatch shared edits through their optional contract, preserving legacy edits."""
    scopes = context.extensions.get("_authorized_profile_scopes")
    if scopes is not None:
        if filename != "USER.md":
            raise ValidationError("Shared profile editing requires USER.md")
        return domain.edit_shared_profile(
            context.scope, old_text, new_text, profile_scopes=scopes,
        )
    return domain.edit_md_file(
        context.scope, filename, old_text, new_text, **document_options(context),
    )


def delete_document(
    domain: DomainStore, context: Context, filename: str, old_text: str, item_id: str,
) -> list[str]:
    """Dispatch shared-profile deletes through the API-authorized scope collection."""
    scopes = context.extensions.get("_authorized_profile_scopes")
    if scopes is not None:
        if filename != "USER.md":
            raise ValidationError("Shared profile delete requires USER.md")
        return domain.delete_md_file(
            context.scope, filename, old_text, item_id,
            collective_path="USER.md", profile_scopes=scopes,
        )
    return domain.delete_md_file(
        context.scope, filename, old_text, item_id, **document_options(context),
    )


def project_from_context(context: Context) -> str:
    """从 ``context.extensions["coords"]["project"]`` 取 project 标量，空落空串（F08）。

    ``read_md_file`` / ``edit_md_file`` 的 project 解析落点：Engine 层从 Context 拆 project
    标量显式传给 DomainStore（Context 不下沉存储层）。与 ``LocalMarkdownStore._project_of``
    的 coords 兜底口径一致——``coords["project"]`` 缺失或非 str 落空串（跨项目可见）。

    read/edit 用 project 解析路径。search 在无路由文档模式直接用 project 生成收窄谓词，
    启用路由时按判定表的收窄维生成谓词。
    """
    coords = context.extensions.get("coords")
    if not isinstance(coords, dict):
        return ""
    project = coords.get("project")
    if isinstance(project, str):
        return project.strip()
    return ""


def restore_coords_from_md_filename(new: MemoryUnit, old: MemoryUnit) -> None:
    """文档模式 supersede：从 old 的 ``md_filename``（落盘键，dumps 不剥除）反推
    project，回写进 ``new.system_metadata[COORDS_KEY]``。

    背景：old 经 ``shadow.get_units`` 读回，``coords`` 是 TRANSIENT 键（dumps 剥除），
    读回的 old 无 coords → deepcopy 的 new 也无 → ``domain_store.add`` 内
    ``_md_path._project_of`` 读 coords 落空 → md_filename 重算成 ``memory/MEMORY.md``
    （memory 根下，跨项目可见），
    新版与旧版不同文件、project 维丢失。md_filename 形如 ``memory/{project}/MEMORY.md``
    或 ``memory/{project}/daily_memory/YYYY-MM-DD.md``（user_profile 是 ``USER.md``
    落 root 顶层无 project 段，不回写）。已在 new.system_metadata 有 coords 时不覆盖。
    """
    meta = dict(new.system_metadata or {})
    if isinstance(meta.get(COORDS_KEY), dict) and meta[COORDS_KEY]:
        return  # new 已带 coords，无需回写
    old_meta = old.system_metadata or {}
    md_filename = str(old_meta.get(MD_FILENAME_KEY) or "")
    if not md_filename:
        return
    from jiuwen_memory.storage.markdown_impl._md_path import project_from_md_path

    project = project_from_md_path(md_filename)
    if project:
        old_coords = old_meta.get(COORDS_KEY)
        coords = dict(old_coords) if isinstance(old_coords, dict) else {}
        coords["project"] = project
        meta[COORDS_KEY] = coords
        new.system_metadata = meta


def document_options(context: Context) -> dict[str, str]:
    """Pass explicit document coordinates without changing public API signatures."""
    path = context.extensions.get("_authorized_collective_document")
    if path:
        return {"collective_path": path}
    options = {"project": project_from_context(context)}
    coords = context.extensions.get(COORDS_KEY)
    if isinstance(coords, dict) and coords.get("team"):
        if not isinstance(coords["team"], str):
            raise ValidationError("Team coordinate must be a string")
        options["team"] = coords["team"]
    return options
