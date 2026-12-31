# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Narrow space maintenance capability assembled from the live space manager."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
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
    """Server bootstrap for local installations and host-derived personal spaces."""

    def ensure_membership(
        self, org: str, space: str, actor: Scope, *, owner_only: bool = False,
    ) -> dict:
        ...

    def ensure_editor_membership(self, org: str, space: str, actor: Scope) -> dict:
        """Ensure experience inspection access through the existing editor policy."""
        ...

    def ensure_contributor(self, org: str, space: str, actor: Scope) -> dict:
        ...

    def recover_admin(self, org: str, space: str, actor: Scope) -> None:
        ...

    def register_continuity_connector(
        self, connector: str, actor: Scope, project: str, *, source_app: str,
    ) -> None:
        """Register an installed host identity in the live trusted connector mapping."""
        ...


@dataclass(frozen=True)
class LocalSpaceMaintenance:
    manager: SpaceManager
    invalidate: Callable[[str, str], None]
    connectors: dict | None = None

    def register_continuity_connector(
        self, connector: str, actor: Scope, project: str, *, source_app: str,
    ) -> None:
        self._validate_actor(actor.org, actor)
        if self.connectors is None or not all((connector, project, source_app)):
            raise ValidationError("continuity connector maintenance is unavailable")
        existing = self.connectors.get(connector)
        if existing is None:
            self.connectors[connector] = {
                "actor": asdict(actor), "projects": [project], "enabled": True,
                "source_app": source_app,
            }
            return
        same_binding = (
            existing.get("actor") == asdict(actor) and project in existing.get("projects", [])
        )
        if (
            not same_binding or not existing.get("enabled", True)
            or existing.get("source_app", source_app) != source_app
        ):
            raise ConflictError("continuity connector identity or project changed")

    @staticmethod
    def _validate_actor(org: str, actor: Scope) -> None:
        if actor.org != org:
            raise ValidationError("space maintenance actor is outside the requested org")
        if not actor.user and not actor.agent:
            raise ValidationError("space maintenance actor requires user or agent")

    def ensure_membership(
        self, org: str, space: str, actor: Scope, *, owner_only: bool = False,
    ) -> dict:
        """Create a space or join it, keeping personal spaces exclusive to their owner."""
        return self._ensure_membership(org, space, actor, create_space=True, owner_only=owner_only)

    def ensure_contributor(self, org: str, space: str, actor: Scope) -> dict:
        """Add a contributor to an existing active space without changing existing roles."""
        return self._ensure_membership(org, space, actor, create_space=False)

    def _ensure_membership(
        self, org: str, space: str, actor: Scope, *, create_space: bool, owner_only: bool = False,
    ) -> dict:
        self._validate_actor(org, actor)
        if owner_only and not actor.user:
            raise ValidationError("personal space requires a user")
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

    def ensure_editor_membership(self, org: str, space: str, actor: Scope) -> dict:
        """Ensure editor access while preserving existing governance membership."""
        self._validate_actor(org, actor)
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
        members = self.manager.list_members(org, space)
        identity = (actor.user, actor.agent)
        current = next(
            (item for item in members if (item.scope.user, item.scope.agent) == identity), None,
        )
        active_member = current is not None and (
            current.expires_at is None or current.expires_at > datetime.now(UTC)
        )
        if active_member and current.content_role is SpaceContentRole.EDITOR:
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
                content_role=SpaceContentRole.EDITOR,
                governance_role=(current.governance_role if current else SpaceGovernanceRole.NONE),
                created_at=(current.created_at if current else None),
            ),
        )
        self.invalidate(org, space)
        return {
            "state": "complete",
            "space": space,
            "created_space": False,
            "member": "editor" if current is None else "upgraded_to_editor",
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
