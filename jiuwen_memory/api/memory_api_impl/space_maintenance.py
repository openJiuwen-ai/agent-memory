# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Narrow space maintenance capability assembled from the live space manager."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from jiuwen_memory.common.errors import (
    ConflictError,
    NotFoundError,
    SpaceUnavailableError,
    ValidationError,
)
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
    """Explicit bootstrap capability used only by the local maintenance service."""

    def ensure_membership(self, org: str, space: str, actor: Scope) -> dict:
        ...

    def ensure_contributor(self, org: str, space: str, actor: Scope) -> dict:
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

    def ensure_membership(self, org: str, space: str, actor: Scope) -> dict:
        """Create the space owner or add the actor as a contributor."""
        return self._ensure_membership(org, space, actor, create_space=True)

    def ensure_contributor(self, org: str, space: str, actor: Scope) -> dict:
        """Add a contributor to an existing active space without changing existing roles."""
        return self._ensure_membership(org, space, actor, create_space=False)

    def _ensure_membership(
        self, org: str, space: str, actor: Scope, *, create_space: bool,
    ) -> dict:
        self._validate_actor(org, actor)
        try:
            info = self.manager.get(org, space)
        except NotFoundError:
            if not create_space:
                raise SpaceUnavailableError(
                    f"space is not initialized: {org}/{space}"
                ) from None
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
            raise SpaceUnavailableError(
                f"space is being deleted: {org}/{space} status={info.status.value}"
            )
        if info.status != SpaceStatus.ACTIVE:
            raise SpaceUnavailableError(
                f"space is not writable: {org}/{space} status={info.status.value}"
            )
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
