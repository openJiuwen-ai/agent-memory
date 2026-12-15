# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidate eligible memories into a user-facing memory summary."""

import hashlib
import re
from collections import defaultdict
from collections.abc import Callable

from jiuwen_memory.common.errors import ConflictError, ValidationError
from jiuwen_memory.common.type_def import (
    CandidateGroup,
    MemoryUnit,
    Scope,
)
from jiuwen_memory.common.type_def.scope import scoped_unit_key
from jiuwen_memory.construction.evolver import EvolveResult
from jiuwen_memory.construction.profile_merge import ProfileMerge
from jiuwen_memory.storage.domain_store import DomainStore
from jiuwen_memory.storage.markdown_impl import profile_document
from jiuwen_memory.storage.security import StorageAccessContext, StorageAction

_BATCH_CHARS = 12000


def _revision(text: str | None) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest() if text is not None else ""


class UserProfileSummary:
    def __init__(
        self, merger: ProfileMerge, store: DomainStore,
    ) -> None:
        self._merger = merger
        self._store = store

    def refresh_consolidated_groups(
        self, scope: Scope, groups: list[CandidateGroup], result: EvolveResult,
        authorize_inputs: Callable[[list[Scope]], list[Scope]], access: StorageAccessContext,
    ) -> list[CandidateGroup]:
        _, owner_scopes = self._store.profile_input_window(scope, 0, access=access)
        by_scope = defaultdict(set)
        for group in groups:
            for unit in group.units:
                by_scope[scoped_unit_key(unit.scope, "")[:-1]].add(unit.id)
        for change in result.consolidation_changes:
            for role in ("kept", "retired"):
                ref = change[role]
                bucket = Scope(**ref["scope"])
                by_scope[scoped_unit_key(bucket, "")[:-1]].add(ref["unit_id"])
        selected = []
        for bucket in authorize_inputs(owner_scopes):
            ids = by_scope.get(scoped_unit_key(bucket, "")[:-1])
            if ids:
                units = self._store.get(bucket, sorted(ids), access=access)
                selected.append(CandidateGroup(bucket, units))
        return selected

    def read(self, scope: Scope, access: StorageAccessContext) -> tuple[str, str]:
        text = self._store.profile_snapshot(scope, access=access)
        body, _ = profile_document.unpack(text)
        return body, _revision(text)

    def edit(
        self, scope: Scope, body: str, revision: str, access: StorageAccessContext,
    ) -> tuple[str, str]:
        previous = self._store.profile_snapshot(scope, access=access)
        if _revision(previous) != revision:
            raise ConflictError("user profile", profile_document.profile_id(scope))
        _, cursor = profile_document.unpack(previous)
        text = profile_document.pack(
            body.replace("\r\n", "\n").replace("\r", "\n"), cursor,
            wide_inputs=profile_document.uses_wide_inputs(previous),
        )
        if not self._store.publish_profile(scope, text, previous, access=access):
            raise ConflictError("user profile", profile_document.profile_id(scope))
        return profile_document.unpack(text)[0], _revision(text)

    def summary(
        self,
        scope: Scope,
        authorize_inputs: Callable[[list[Scope]], list[Scope]],
        check_cancelled: Callable[[], None],
        access: StorageAccessContext,
        groups: list[CandidateGroup] | None = None,
        *,
        authorize_read: Callable[[MemoryUnit], bool] | None = None,
        on_publish: Callable[[str], None] | None = None,
    ) -> str | None:
        previous = self._store.profile_snapshot(scope, access=access)
        body, start = profile_document.unpack(previous)
        wide_inputs = profile_document.uses_wide_inputs(previous)
        if groups is None:
            if not wide_inputs:
                start = 0
            upper, scopes = self._store.profile_input_window(scope, start, access=access)
            if upper < start:
                start = 0
                upper, scopes = self._store.profile_input_window(scope, start, access=access)
            units = self._store.profile_inputs(
                scope, authorize_inputs(scopes), start, upper, access=access,
            )
        else:
            upper = start  # A selection does not consume the incremental window.
            units = self._selected_inputs(scope, groups, authorize_inputs, access)
        batch: list[str] = []
        length = 0
        for unit in units:
            if authorize_read is not None and not authorize_read(unit):
                continue
            withdrawn = profile_document.withdrawn(unit)
            if withdrawn and not body:
                continue
            prefix = (
                "[已失效的记忆，仅用于复核旧画像。若当前还有有效依据，保留对应描述。]"
                if withdrawn else ""
            )
            metadata = unit.system_metadata
            for key in ("project", "team", "group"):
                value = metadata.get(key)
                if value and not (key == "project" and value == "default"):
                    label = re.sub(r"[\s\[\]]+", " ", str(value)).strip()[:128]
                    if label:
                        prefix += f"[{key}={label}]"
            chunk_size = _BATCH_CHARS - len(prefix)
            for offset in range(0, len(unit.content), chunk_size):
                part = prefix + unit.content[offset:offset + chunk_size]
                if batch and length + len(part) > _BATCH_CHARS:
                    check_cancelled()
                    body = self._merge(body, batch)
                    batch, length = [], 0
                batch.append(part)
                length += len(part)
        refresh_only = not batch
        if refresh_only and not self._merger.needs_refresh(
            profile_document.split_keywords(body)[0],
        ):
            return profile_document.relative_path(scope) if previous is not None else None
        check_cancelled()
        try:
            body = self._merge(body, batch)
        except ValidationError:
            if not refresh_only:
                raise
            return profile_document.relative_path(scope) if previous is not None else None
        if refresh_only and self._merger.needs_refresh(profile_document.split_keywords(body)[0]):
            return profile_document.relative_path(scope) if previous is not None else None
        check_cancelled()
        text = profile_document.pack(body, upper, wide_inputs=groups is None or wide_inputs)
        if not self._store.publish_profile(scope, text, previous, access=access):
            raise ConflictError("user profile", profile_document.profile_id(scope))
        path = profile_document.relative_path(scope)
        if on_publish is not None:
            on_publish(path)
        return path

    def _selected_inputs(
        self, scope: Scope, groups: list[CandidateGroup],
        authorize_inputs: Callable[[list[Scope]], list[Scope]],
        access: StorageAccessContext,
    ) -> list[MemoryUnit]:
        owner = (scope.org, scope.space, scope.user)
        filters = profile_document.candidates(scope).child.filters
        selected = []
        for group in groups:
            bucket = group.scope
            if (bucket.org, bucket.space, bucket.user) != owner:
                continue
            if authorize_inputs([bucket]):
                self._store.security.authorize(access, bucket, StorageAction.GET, "memory_unit")
                selected.extend(
                    unit for unit in group.units
                    if unit.scope == bucket and profile_document.is_profile_change(unit, filters)
                )
        return selected

    def _merge(self, profile: str, evidence: list[str]) -> str:
        profile, _ = profile_document.split_keywords(profile)
        result = self._merger.merge(profile, evidence).strip()
        result, keywords = profile_document.split_keywords(result)
        visible = re.sub(r"<!--.*?-->", "", result, flags=re.DOTALL)
        visible = re.sub(r"(?m)^\S[^\n]*\n[ \t]*(?:=+|-+)[ \t]*$", "", visible)
        for line in visible.splitlines():
            body = line.lstrip(" >\t")
            if body.startswith(("```", "~~~")) or re.match(r"^#{1,6}(?:\s|$)", body):
                continue
            body = re.sub(r"^(?:[-+*]|\d+[.)])(?:\s+|$)", "", body)
            if any(character.isalnum() for character in body):
                break
        else:
            raise ValidationError("Profile model returned no substantive Markdown body")
        result = result.rstrip() + "\n"
        if keywords:
            result += f"\n<!-- keywords: {keywords} -->\n"
        return result
