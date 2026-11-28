# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidate eligible memories into a user-facing memory summary."""

import hashlib
import re
from collections.abc import Callable

from jiuwen_memory.common.errors import ConflictError, ValidationError
from jiuwen_memory.common.type_def import CandidateGroup, MemoryUnit, Scope
from jiuwen_memory.construction.profile_merge import ProfileMerge
from jiuwen_memory.storage.domain_store import DomainStore
from jiuwen_memory.storage.markdown_impl import profile_document
from jiuwen_memory.storage.security import StorageAccessContext, StorageAction

_BATCH_CHARS = 12000


def _revision(text: str | None) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest() if text is not None else ""


class UserProfileSummary:
    def __init__(self, merger: ProfileMerge, store: DomainStore) -> None:
        self._merger = merger
        self._store = store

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
        text = profile_document.pack(body.replace("\r\n", "\n").replace("\r", "\n"), cursor)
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
    ) -> str | None:
        previous = self._store.profile_snapshot(scope, access=access)
        body, start = profile_document.unpack(previous)
        if groups is None:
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
            for offset in range(0, len(unit.content), _BATCH_CHARS):
                part = unit.content[offset:offset + _BATCH_CHARS]
                if batch and length + len(part) > _BATCH_CHARS:
                    check_cancelled()
                    body = self._merge(body, batch)
                    batch, length = [], 0
                batch.append(part)
                length += len(part)
        if not batch:
            return profile_document.relative_path(scope) if previous is not None else None
        check_cancelled()
        body = self._merge(body, batch)
        check_cancelled()
        text = profile_document.pack(body, upper)
        if not self._store.publish_profile(scope, text, previous, access=access):
            raise ConflictError("user profile", profile_document.profile_id(scope))
        return profile_document.relative_path(scope)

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
                    if unit.scope == bucket and profile_document.eligible(unit, filters)
                )
        return selected

    def _merge(self, profile: str, evidence: list[str]) -> str:
        result = self._merger.merge(profile, evidence).strip()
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
        return result + "\n"
