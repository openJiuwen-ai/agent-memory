# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Owner-scoped Dreaming profile access and consolidation entry points."""

from __future__ import annotations

from collections.abc import Callable

from jiuwen_memory.common.errors import (
    PermissionDeniedError,
    UnsupportedCapabilityError,
    ValidationError,
)
from jiuwen_memory.common.security.space_roles import SpaceAction
from jiuwen_memory.common.security.types import Action, RequestSecurityContext
from jiuwen_memory.common.type_def import CandidateGroup, CandidateSource, Scope
from jiuwen_memory.construction import EvolveMode
from jiuwen_memory.control.types import Channel
from jiuwen_memory.storage.markdown_impl import profile_document
from jiuwen_memory.storage.security import StorageAccessContext


class ProfileOpsMixin:
    """Authorize profile operations and dispatch to the existing profile and Dreaming services."""

    @staticmethod
    def _profile_storage_access(security: RequestSecurityContext) -> StorageAccessContext:
        return StorageAccessContext(actor=security.auth.actor, attributes=dict(security.attributes))

    def _require_profile(self):
        if self._profile_summary is None:
            raise UnsupportedCapabilityError(
                "profile_summary", "document", type(self._engine).__name__,
                self._profile_unavailable_reason,
            )
        return self._profile_summary

    def _validate_profile_evolve_mode(
        self, mode: EvolveMode, candidate: CandidateSource | dict | None,
    ) -> None:
        if mode is EvolveMode.MEMORY_CONSOLIDATE:
            self._require_profile()
        self._engine.validate_evolve_mode(mode, candidate)

    def _authorize_profile_owner(self, scope: Scope, security: RequestSecurityContext) -> None:
        profile_document.profile_id(scope)
        actor = security.auth.actor
        if scope != Scope(org=actor.org, space=actor.space, user=actor.user):
            raise PermissionDeniedError(message="Profile summary requires the owner identity")
        self._authorize(security, scope, Action.READ, "summary")

    def read_profile_summary(
        self, scope: Scope, *, security: RequestSecurityContext,
    ) -> tuple[str, str]:
        self._authorize_profile_owner(scope, security)
        access = self._profile_storage_access(security)
        result = self._require_profile().read(scope, access)
        self._log(security.auth.actor, "summary", target_scope=scope)
        return result

    def edit_profile_summary(
        self, scope: Scope, body: str, revision: str, *, security: RequestSecurityContext,
    ) -> tuple[str, str]:
        if not isinstance(body, str) or not isinstance(revision, str):
            raise ValidationError("Profile summary body and revision must be strings")
        self._authorize_profile_owner(scope, security)
        self._authorize(
            security, scope, Action.WRITE, "summary", space_action=SpaceAction.UPDATE,
        )
        self._ensure_space_writable(scope)
        self._ensure_audit_integrity_healthy()
        result = self._require_profile().edit(
            scope, body, revision, self._profile_storage_access(security),
        )
        self._log(security.auth.actor, "summary", target_scope=scope)
        return result

    def _summarize_profile(
        self, scope: Scope, security: RequestSecurityContext,
        check_cancelled: Callable[[], None],
        groups: list[CandidateGroup] | None = None,
    ) -> str | None:
        self._authorize_profile_owner(scope, security)
        self._authorize(
            security, scope, Action.WRITE, "summary", space_action=SpaceAction.UPDATE,
        )
        self._ensure_space_writable(scope)
        self._ensure_audit_integrity_healthy()

        def authorized(scopes: list[Scope]) -> list[Scope]:
            readable = []
            for bucket in scopes:
                check_cancelled()
                try:
                    self._authorize(security, bucket, Action.READ, "summary")
                except PermissionDeniedError:
                    continue
                readable.append(bucket)
            return readable

        access = self._profile_storage_access(security)
        path = self._require_profile().summary(scope, authorized, check_cancelled, access, groups)
        self._log(security.auth.actor, "summary", target_scope=scope)
        return path

    def ensure_memory_consolidation(
        self,
        scope: Scope,
        *,
        security: RequestSecurityContext,
        interval: int,
    ) -> str:
        if interval <= 0:
            raise ValidationError("Memory consolidation requires a positive interval")
        mode = EvolveMode.MEMORY_CONSOLIDATE
        self._authorize_profile_owner(scope, security)
        self._require_profile()
        self._dreaming.check_authorization(security, scope, mode)
        self.restore_dreaming()
        return self._dreaming.register(
            scope=scope, mode=mode, channel=Channel.BACKGROUND, candidate=None,
            interval=interval, security=security, keep_matching_interval=True,
        )
