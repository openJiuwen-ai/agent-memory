# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Data-plane md file ops (F08): read_md_file / edit_md_file after PEP.

md 文件级操作经 Engine 窄端口（非经现有 ``_commands.write`` / ``_queries.get``），
职责独立于 Write/Query/Admin/Space 四个 mixin，单独成 mixin（F08 D7）。鉴权口径对齐
``get``（READ 单段）/ ``add``（WRITE 单段，D5）——文件级操作不按 unit_id，两段鉴权不
自然（R6）。project 解析在 Engine 层 ``project_from_context``，本层不拆 Context（与
``search`` 同：context 整体下推，鉴权轴是 ``context.scope``）。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

from jiuwen_memory.api.collective import (
    collective_profile_scope,
    dimensions_of,
    select_collective_coordinates,
)
from jiuwen_memory.common.errors import NotFoundError, PermissionDeniedError, ValidationError
from jiuwen_memory.common.loop_runner import run_coro_sync
from jiuwen_memory.common.security import principal
from jiuwen_memory.common.security.authorization.collective_read import diary_coordinates
from jiuwen_memory.common.security.types import Action, RequestSecurityContext
from jiuwen_memory.common.type_def import COORDS_KEY, Context, MemoryUnit, Scope
from jiuwen_memory.common.type_def.memory_filter import matches_memory_unit
from jiuwen_memory.storage.markdown import MarkdownStore
from jiuwen_memory.storage.markdown_impl._md_path import (
    collective_document_path,
    is_agent_capability_document,
    is_diary_filename,
)
from jiuwen_memory.storage.markdown_impl.profile_document import BASENAME as PROFILE_BASENAME
from jiuwen_memory.storage.markdown_impl.profile_document import LONG_TERM_BASENAME

from .local_support import _strip_transient_metadata, space_scope_for_md_read


def _unique_scopes(scopes):
    return list({(s.org, s.space, s.user, s.agent, s.session): s for s in scopes}.values())


def _require_profile_document(context: Context, md_filename: str) -> None:
    if md_filename != PROFILE_BASENAME or context.extensions:
        raise ValidationError("Whole-document mode requires user_profile.md and an owner scope")


class MdOpsMixin:
    """Data-plane md file ops (F08): ``read_md_file`` / ``edit_md_file`` after PEP."""

    def read_md_file(
        self,
        context: Context,
        md_filename: str,
        *,
        security: RequestSecurityContext,
        line_range: tuple[int, int] | None = None,
        whole_document: bool = False,
    ) -> list[MemoryUnit] | dict[str, str]:
        """按 ``md_filename`` + 行范围读 md 文件原文，返回命中的 MemoryUnit 列表（F08）。

        鉴权 ``READ`` 单段（与 ``get`` / ``list`` 同口径，D5），target 是折算后的反查
        scope：路由启用时数据面反查 scope 经 :meth:`_md_read_scope` 折算为空间级
        （org+space），鉴权与审计（``target_scope``）对同一折算 scope 执行——与写入侧
        「先定落点、对落盘空间判权 + 审计」（``add`` 对 ``_write_target`` 落点判权）
        对称。折算不出时退回 raw ``context.scope``，判权/审计/反查三者同轴。project
        解析在 Engine 层，本层不拆 Context。返回前剥瞬态键（coords 等是判定输入 /
        路径解析依据，不是条目属性），与 ``add`` 出口同处置。
        """
        if is_agent_capability_document(md_filename):
            raise PermissionDeniedError("Agent capability documents require profile access")
        if whole_document:
            if line_range is not None:
                raise ValidationError("Whole-document reads do not accept line_range")
            if md_filename == LONG_TERM_BASENAME:
                return self._read_long_term_document(context, security)
            _require_profile_document(context, md_filename)
            return self._read_profile_summary(context.scope, security=security)
        if "collective_target" in context.extensions:
            paths, scopes, visibility = self._collective_document_scope(
                context, md_filename, security, Action.READ,
            )
            units = []
            for path in paths:
                units.extend(self._collective_document_units(path, scopes, md_filename, line_range))
            return [
                _strip_transient_metadata(unit)
                for unit in units if matches_memory_unit(unit, visibility)
            ]
        self._reject_internal_document_options(context)
        identity = security.auth.actor
        read_scope = self._md_read_scope(context, md_filename, security)
        auth = self._authorize(security, read_scope, Action.READ, "read_md_file")
        if self._shared_profile(read_scope, md_filename) and read_scope == context.scope:
            authorized_scopes = self._authorized_read_profile_scopes(
                security, read_scope, relax_session=not read_scope.session,
            )
            units = self._collective_document_units(
                "USER.md", authorized_scopes, md_filename, line_range,
            )
        else:
            units = run_coro_sync(
                self._queries.read_md_file(
                    replace(context, scope=read_scope), md_filename, line_range=line_range
                )
            )
        self._log(identity, "read_md_file", target_scope=read_scope, detail=auth)
        return [_strip_transient_metadata(unit) for unit in units]

    def _read_long_term_document(
        self, context: Context, security: RequestSecurityContext,
    ) -> dict[str, str]:
        scope = context.scope
        extensions = context.extensions
        if set(extensions) == {"collective_target"}:
            target = extensions["collective_target"]
            if target not in ("project", "team"):
                raise ValidationError("Long-term summary target must be project or team")
            paths, _, _ = self._collective_document_scope(
                context, "MEMORY.md", security, Action.READ,
            )
            if target == "team":
                # Prefer the team-wide summary before its project-specific copy.
                paths = paths[::-1]
        else:
            coords = extensions.get(COORDS_KEY, {})
            if not isinstance(coords, dict) or extensions.keys() - {COORDS_KEY}:
                raise ValidationError("Invalid long-term summary document options")
            project = coords.get("project", "")
            if coords.keys() - {"project"} or not isinstance(project, str):
                raise ValidationError("Invalid long-term summary document options")
            if project in {".", ".."} or any(char in project for char in "/\\\x00"):
                raise ValidationError("Long-term summary requires a project basename")
            self._authorize_profile_owner(scope, security)
            paths = (MarkdownStore.resolve_md_path("MEMORY.md", project),)
        return self._read_long_term_summary(scope, paths, security=security)

    def _md_read_scope(
        self, context: Context, md_filename: str, security: RequestSecurityContext
    ) -> Scope:
        """路由启用时，把 ``read_md_file`` 的反查/鉴权/审计 scope 折算为空间级（org+space）。

        与写入侧同一坐标口径：``principal.kernel_coords`` 以身份覆盖内核三项
        （user/agent/session），使 ``u_{user}`` 这类内核坐标模板也能渲染出空间名——只拿
        调用方业务 coords 时该模板必缺 user 键、渲染空串退回 raw scope，user_profile 的
        读回仍落空。折算出的空间级 scope 同时是鉴权（READ）与审计的 target：调用方须对
        该空间有读权，否则在 PEP 拒绝。只把数据面反查 axis 折到落盘形态、鉴权仍留在
        raw scope 的话，空 space 绕过空间轴判权（越权读取）且审计看不出实际访问的空间
        （审计盲区）。路由未启用或坐标缺失/渲染不出时退回 raw scope——判权/审计/反查
        同轴，行为与未折算部署一致。
        """
        if not self._routing_enabled():
            return context.scope
        coords = context.extensions.get(COORDS_KEY)
        if not isinstance(coords, dict):
            return context.scope
        identity = self._resource_principal(security, Action.READ)
        return space_scope_for_md_read(
            self._route_table.naming,
            context.scope,
            md_filename,
            principal.kernel_coords(coords, identity),
        )

    def edit_md_file(
        self,
        context: Context,
        md_filename: str,
        old_text: str,
        new_text: str,
        *,
        security: RequestSecurityContext,
        revision: str | None = None,
    ) -> list[MemoryUnit] | dict[str, str]:
        """按 ``md_filename`` + ``old_text`` 在文件内做唯一替换，返回受影响的新 unit 列表（F08）。

        鉴权 ``WRITE`` 对 ``context.scope`` 单段（与 ``add`` 同口径，D5）——edit 走继承式
        SUPERSEDE，本质是写入新记忆，语义对齐 ``add``（WRITE）而非修正已有（UPDATE，R6）。
        写入前置状态校验经 ``_ensure_space_writable``（与 ``add`` 同，装配空间级判定时由
        ``ENTRY_RULES`` 登记 ``edit_md_file`` 触发 ``_ensure_space_state_allows``）。返回
        新 unit（旧版已标 SUPERSEDED）并剥瞬态键。
        """
        if is_agent_capability_document(md_filename):
            raise PermissionDeniedError("Agent capability documents require profile access")
        if revision is not None:
            _require_profile_document(context, md_filename)
            if old_text != "":
                raise ValidationError("Whole-document edits require empty old_text")
            return self._edit_profile_summary(context.scope, new_text, revision, security=security)
        if "collective_target" in context.extensions:
            if not isinstance(old_text, str) or not old_text or not isinstance(new_text, str):
                raise ValidationError(
                    "Collective edit requires a non-empty old_text and a string new_text"
                )
            paths, scopes, visibility = self._collective_document_scope(
                context, md_filename, security, Action.WRITE,
            )
            self._ensure_space_writable(context.scope)
            self._ensure_audit_integrity_healthy()
            return self._edit_shared_document(
                paths, scopes, md_filename, old_text, new_text, security, visibility=visibility,
            )
        self._reject_internal_document_options(context)
        identity = security.auth.actor
        auth = self._authorize(security, context.scope, Action.WRITE, "edit_md_file")
        self._ensure_space_writable(context.scope)
        self._ensure_audit_integrity_healthy()
        if self._shared_profile(context.scope, md_filename):
            return self._edit_shared_document(
                ("USER.md",), self._profile_scopes(context.scope),
                md_filename, old_text, new_text, security,
            )
        units = run_coro_sync(
            self._commands.edit_md_file(context, md_filename, old_text, new_text)
        )
        self._log(identity, "edit_md_file", target_scope=context.scope, detail=auth)
        return [_strip_transient_metadata(unit) for unit in units]

    def _shared_profile(self, scope: Scope, filename: str) -> bool:
        return (
            self._document_mode and not self._routing_enabled()
            and filename == "USER.md" and bool(scope.user)
        )

    def _profile_scopes(
        self, scope: Scope, *, relax_session: bool = False,
    ) -> list[Scope]:
        home = (scope.org, scope.space, scope.user)
        scopes: list[Scope] = []
        for item in self._queries.candidate_scopes():
            if (item.org, item.space, item.user) != home:
                continue
            if not relax_session and item.session != scope.session:
                continue
            scopes.append(item)
        return _unique_scopes([scope, replace(scope, agent=""), *scopes])

    def _authorized_read_profile_scopes(
        self,
        security: RequestSecurityContext,
        scope: Scope,
        *,
        relax_session: bool = False,
    ) -> list[Scope]:
        """仅保留经 PEP 逐一放行 ``Action.READ`` 的共享画像展开 Scope，防跨 agent/session 越权。"""
        candidates = self._profile_scopes(scope, relax_session=relax_session)
        allowed: list[Scope] = []
        for candidate in candidates:
            if candidate == scope:
                allowed.append(candidate)
                continue
            try:
                self._authorize(security, candidate, Action.READ, "read_md_file")
            except PermissionDeniedError:
                continue
            allowed.append(candidate)
        return allowed

    def _edit_shared_document(
        self, paths, scopes, filename, old_text, new_text, security, *, visibility=None,
    ):
        if not isinstance(old_text, str) or not old_text or not isinstance(new_text, str):
            raise ValidationError(
                "Shared document edit requires a non-empty old_text and a string new_text"
            )
        matches = []
        for path in paths:
            units = self._collective_document_units(path, scopes, filename, None)
            for unit in units:
                if old_text in unit.content and matches_memory_unit(unit, visibility):
                    matches.append((path, unit))
        if not matches:
            raise NotFoundError(message="No matching visible document memory")
        shared_profile = filename == "USER.md" and all(path == "USER.md" for path, _ in matches)
        distinct_blocks = {(path, unit.content) for path, unit in matches}
        if len(matches) != 1 and (not shared_profile or len(distinct_blocks) != 1):
            raise ValidationError("Shared document edit requires one visible original memory")
        path, original = matches[0]
        if visibility is not None:
            # Resolve the passage inside the authorized unit before editing the shared file.
            if original.content.count(old_text) != 1:
                raise ValidationError("Collective diary edit requires one unique body passage")
            new_text = original.content.replace(old_text, new_text, 1)
            old_text = original.content
        target = Context(scope=original.scope, extensions={"_authorized_collective_document": path})
        if shared_profile:
            for scope in scopes:
                self._authorize(security, scope, Action.WRITE, "edit_md_file")
            target.extensions["_authorized_profile_scopes"] = scopes
        units = run_coro_sync(self._commands.edit_md_file(target, filename, old_text, new_text))
        self._log(security.auth.actor, "edit_md_file", target_scope=target.scope,
                  detail={"previous_unit": original.id, "document": path})
        return [_strip_transient_metadata(unit) for unit in units]

    def delete_md_file(
        self,
        context: Context,
        md_filename: str,
        old_text: str = "",
        *,
        security: RequestSecurityContext,
        item_id: str = "",
    ) -> list[str]:
        """删除 ``md_filename`` 中的一个完整记忆块，返回被删除的 unit_id（F08）。

        鉴权 ``DELETE`` 对 ``context.scope`` 单段（与 ``delete`` 同口径）；USER.md 共享
        画像与群体文档沿用 ``edit_md_file`` 的多 scope 授权口径（对每个关联 scope 判权）。
        删除是整块遗忘，不产生继任版本，故不走 edit 的「必须保留一个非空块」校验。
        """
        if "collective_target" in context.extensions:
            paths, scopes, visibility = self._collective_document_scope(
                context, md_filename, security, Action.DELETE,
                operation="delete_md_file",
            )
            self._require_document_delete_selector(old_text, item_id)
            self._ensure_space_writable(context.scope)
            self._ensure_audit_integrity_healthy()
            return self._delete_shared_document(
                paths, scopes, md_filename, old_text, item_id, security, visibility=visibility,
            )
        self._reject_internal_document_options(context)
        identity = security.auth.actor
        auth = self._authorize(security, context.scope, Action.DELETE, "delete_md_file")
        self._require_document_delete_selector(old_text, item_id)
        self._ensure_space_writable(context.scope)
        self._ensure_audit_integrity_healthy()
        if self._shared_profile(context.scope, md_filename):
            return self._delete_shared_document(
                ("USER.md",), self._profile_scopes(context.scope),
                md_filename, old_text, item_id, security,
            )
        deleted = run_coro_sync(
            self._commands.delete_md_file(context, md_filename, old_text, item_id)
        )
        self._log(identity, "delete_md_file", target_scope=context.scope, detail=auth)
        return deleted

    def _delete_shared_document(
        self, paths, scopes, filename, old_text, item_id, security, *, visibility=None,
    ):
        units = []
        for path in paths:
            path_units = self._collective_document_units(
                path, scopes, filename, None,
                **({"body_contains": old_text} if not item_id else {}),
            )
            for unit in path_units:
                units.append((path, unit))
        selected = [
            (path, unit) for path, unit in units
            if (not item_id or unit.id == item_id) and matches_memory_unit(unit, visibility)
        ]
        if not selected:
            raise NotFoundError(message="No matching visible document memory")
        shared_profile = filename == "USER.md" and all(path == "USER.md" for path, _ in selected)
        matched_paths = {path for path, _ in selected}
        matched_scopes = {
            (unit.scope.org, unit.scope.space, unit.scope.user,
             unit.scope.agent, unit.scope.session)
            for _, unit in selected
        }
        if len(matched_paths) != 1 or (not shared_profile and len(matched_scopes) != 1):
            raise ValidationError("Shared document delete requires one visible original memory")
        path, original = selected[0]
        target = Context(scope=original.scope, extensions={"_authorized_collective_document": path})
        if filename == "USER.md" and all(item == "USER.md" for item in paths):
            for scope in scopes:
                self._authorize(security, scope, Action.DELETE, "delete_md_file")
            target.extensions["_authorized_profile_scopes"] = scopes
        deleted = run_coro_sync(
            self._commands.delete_md_file(target, filename, old_text, item_id)
        )
        self._log(security.auth.actor, "delete_md_file", target_scope=target.scope,
                  detail={"previous_unit": original.id, "document": path})
        return deleted

    @staticmethod
    def _require_document_delete_selector(old_text, item_id) -> None:
        """入参校验；须在鉴权之后调用，保证不可信上下文先被拒。"""
        if (
            not isinstance(old_text, str) or not isinstance(item_id, str)
            or not (old_text or item_id)
        ):
            raise ValidationError("Document delete requires old_text or item_id")

    @staticmethod
    def _reject_internal_document_options(context):
        if "_authorized_collective_document" in context.extensions:
            raise ValidationError("Invalid document options")
        if "_authorized_profile_scopes" in context.extensions:
            raise ValidationError("Invalid document options")

    def _collective_document_scope(
        self, context, filename, security, action, *, operation: str = "",
    ):
        self._reject_internal_document_options(context)
        scope = context.scope
        operation = operation or (
            "read_md_file" if action == Action.READ else "edit_md_file"
        )
        coordinates = self._require_collective_subject(scope, security, action, operation)
        auth = self._authorize(security, scope, action, operation)
        target = context.extensions["collective_target"]
        visibility = None
        legacy_path = ""
        has_stable_agent = scope.agent not in ("", "main_agent")
        if target == "profile" and filename == "USER.md":
            profile = collective_profile_scope(scope, security)
            if profile is None:
                raise ValidationError("Invalid collective document target or filename")
            if scope.user:
                scopes = (
                    self._authorized_read_profile_scopes(
                        security, scope, relax_session=not scope.session,
                    )
                    if action == Action.READ
                    else self._profile_scopes(scope)
                )
            else:
                scopes = [profile]
            path = "USER.md"
        elif target == "agent" and has_stable_agent:
            if filename != "MEMORY.md":
                raise ValidationError("Invalid collective document target or filename")
            scopes = [scope]
            parents = self._collective_document_parents(scope, coordinates, target)
            path = collective_document_path(target, scope.agent, filename, **parents)
            legacy_path = collective_document_path(target, scope.agent, filename) if parents else ""
        elif target in ("project", "team", "group"):
            if filename != "MEMORY.md" and (target != "project" or not is_diary_filename(filename)):
                raise ValidationError("Invalid collective document target or filename")
            bound = dimensions_of(scope, coordinates)
            members = self._member_store()
            active = members.active_dimensions(scope)
            dimension = next((d for d in bound if d.kind == target), None)
            if dimension is None or dimension not in active:
                raise PermissionDeniedError("Collective document requires active membership")
            if filename != "MEMORY.md":
                selected = select_collective_coordinates(
                    coordinates, context.extensions.get(COORDS_KEY),
                )
                allowed = set(active).intersection(dimensions_of(scope, selected))
                visibility = diary_coordinates(bound, allowed)
                if visibility is None:
                    raise PermissionDeniedError("Collective diary needs active source membership")
            scopes = [
                member.scope for member in members.members(dimension)
                if member.scope.user == scope.user
            ]
            parents = self._collective_document_parents(scope, coordinates, target)
            path = collective_document_path(target, dimension.id, filename, **parents)
            if parents:
                legacy_path = collective_document_path(target, dimension.id, filename)
        else:
            raise ValidationError("Invalid collective document target or filename")
        self._log(security.auth.actor, operation, target_scope=scope, detail=auth)
        paths = tuple(value for value in (path, legacy_path) if value)
        return paths, _unique_scopes(scopes), visibility

    def _collective_document_units(
        self, path, scopes, filename, line_range, *, body_contains=None,
    ):
        async def read():
            results = await asyncio.gather(*(
                self._queries.read_md_file(
                    Context(scope=scope, extensions={"_authorized_collective_document": path}),
                    filename, line_range=line_range,
                    **({"body_contains": body_contains} if body_contains is not None else {}),
                )
                for scope in scopes
            ))
            return list({unit.id: unit for units in results for unit in units}.values())

        return run_coro_sync(read())
