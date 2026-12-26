# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Narrow space maintenance capability assembled from the live space manager."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from jiuwen_memory.common.errors import ConflictError, NotFoundError, ValidationError
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.control.space import SpaceManager
from jiuwen_memory.control.types import (
    SpaceContentRole,
    SpaceGovernanceRole,
    SpaceMember,
    SpaceSpec,
    SpaceStatus,
)


@runtime_checkable
class SpaceMaintenancePort(Protocol):
    """Server bootstrap for local installations and host-derived personal spaces."""

    def ensure_membership(
        self, org: str, space: str, actor: Scope, *, owner_only: bool = False,
    ) -> dict:
        ...

    def recover_admin(self, org: str, space: str, actor: Scope) -> None:
        ...


@dataclass(frozen=True)
class LocalSpaceMaintenance:
    manager: SpaceManager
    invalidate: Callable[[str, str], None]

    @staticmethod
    def _validate_actor(org: str, actor: Scope) -> None:
        if actor.org != org:
            raise ValidationError("space maintenance actor is outside the requested org")
        if not actor.user and not actor.agent:
            raise ValidationError("space maintenance actor requires user or agent")

    def ensure_membership(
        self, org: str, space: str, actor: Scope, *, owner_only: bool = False,
    ) -> dict:
        """In owner-only mode, never turn a personal space into a shared space."""
        self._validate_actor(org, actor)
        if owner_only and not actor.user:
            raise ValidationError("personal space requires a user")
        try:
            info = self.manager.get(org, space)
        except NotFoundError:
            try:
                self.manager.create(SpaceSpec(org=org, space=space, owner=actor))
            except ConflictError:
                info = self.manager.get(org, space)
            else:
                self.invalidate(org, space)
                return {
                    "state": "complete",
                    "space": space,
                    "created_space": True,
                    "member": "owner",
                }
        if info.status in (SpaceStatus.DELETING, SpaceStatus.DELETED):
            raise ValidationError(
                f"space is being deleted: {org}/{space} status={info.status.value}"
            )
        if info.status != SpaceStatus.ACTIVE:
            raise ValidationError(
                f"space is not writable: {org}/{space} status={info.status.value}"
            )
        if owner_only:
            expected = Scope(org=org, space=space, user=actor.user)
            if info.owners != [expected]:
                raise ValidationError("personal space owner mismatch")
            return {
                "state": "complete",
                "space": space,
                "created_space": False,
                "member": "owner",
            }
        members = self.manager.list_members(org, space)
        identity = (actor.user, actor.agent)
        if any((item.scope.user, item.scope.agent) == identity for item in members):
            return {
                "state": "complete",
                "space": space,
                "created_space": False,
                "member": "existing",
            }
        self.manager.add_member(
            org,
            space,
            SpaceMember(
                scope=actor,
                content_role=SpaceContentRole.CONTRIBUTOR,
                governance_role=SpaceGovernanceRole.NONE,
            ),
        )
        self.invalidate(org, space)
        return {
            "state": "complete",
            "space": space,
            "created_space": False,
            "member": "contributor",
        }

    def recover_admin(self, org: str, space: str, actor: Scope) -> None:
        self._validate_actor(org, actor)
        self.manager.add_member(
            org,
            space,
            SpaceMember(
                scope=actor,
                content_role=SpaceContentRole.CONTRIBUTOR,
                governance_role=SpaceGovernanceRole.MANAGER,
            ),
        )
        self.invalidate(org, space)
