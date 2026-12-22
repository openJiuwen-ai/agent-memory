# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit, level-limited SDK disclosure. Normal recall never uses this path."""

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from jiuwen_memory.common.errors import (
    AuthenticationError,
    PermissionDeniedError,
    UnsupportedCapabilityError,
)
from jiuwen_memory.common.security.basic_sec.types import Action, RequestSecurityContext
from jiuwen_memory.common.type_def import COORDS_KEY, Context, LifecycleState, MemoryUnit, Scope
from jiuwen_memory.storage.markdown import MarkdownStore
from jiuwen_memory.storage.markdown_impl import profile_document


@dataclass(frozen=True)
class CredentialUse:
    """Installed runtime port supplies the entire plan, never the API caller."""

    scope: Scope
    unit_id: str
    revision: str
    slot: int
    account_slot: int | None
    dispatch: Callable[[str, str | None], Awaitable[None]]


@dataclass(frozen=True)
class AgentViewPorts:
    """Trusted runtime bindings, fixed at construction. No ports means no disclosure."""

    read_policy: Callable[[RequestSecurityContext, Scope], frozenset[str]] | None = None
    claim_credential: Callable[[str, RequestSecurityContext], CredentialUse] | None = None


def _exact_type(value, expected: type) -> bool:
    # Security decisions must not invoke overloaded operations on str or set subclasses.
    actual = type(value)
    return actual is expected


class AgentViewOpsMixin:
    _agent_view_ports: AgentViewPorts

    def credential_slots(
        self, unit_id: str, scope: Scope, *, revision: str, security: RequestSecurityContext,
    ) -> tuple[int, ...]:
        if not isinstance(security, RequestSecurityContext):
            raise AuthenticationError("credential authentication required")
        if self._agent_view_ports.claim_credential is None or self._privacy is None:
            raise PermissionDeniedError(message="credential discovery denied")
        if security.auth.actor != scope or not scope.user or security.auth.delegation_id:
            raise PermissionDeniedError(message="credential discovery denied")
        unit = self._credential_snapshot(unit_id, scope, revision, security)
        return self._privacy.credential_slots(unit)

    def _credential_snapshot(self, unit_id, scope, revision, security):
        unit = self.get(unit_id, scope, security=security)
        if (unit.id, unit.scope) != (unit_id, scope):
            raise PermissionDeniedError(message="credential snapshot unavailable")
        if (
            unit.lifecycle is not LifecycleState.ACTIVE
            or not revision or unit.system_metadata.get("privacy_revision") != revision
        ):
            raise PermissionDeniedError(message="credential snapshot unavailable")
        return unit

    def _load_credential(self, plan, security):
        unit = self._credential_snapshot(plan.unit_id, plan.scope, plan.revision, security)
        return self._privacy.credential_fields(unit, plan.slot, plan.account_slot)

    async def use_credential(self, ticket: str, *, security: RequestSecurityContext) -> None:
        if not isinstance(security, RequestSecurityContext):
            raise AuthenticationError("credential authentication required")
        actor = security.auth.actor
        try:
            claim = self._agent_view_ports.claim_credential
            if self._privacy is None or claim is None or security.auth.delegation_id:
                raise PermissionDeniedError(message="credential execution unavailable")
            if not _exact_type(ticket, str) or not ticket:
                raise PermissionDeniedError(message="credential execution unavailable")
            plan = claim(ticket, security)
            if not isinstance(plan, CredentialUse) or actor != plan.scope or not actor.user:
                raise PermissionDeniedError(message="credential execution denied")
            fields = await asyncio.to_thread(self._load_credential, plan, security)
            await plan.dispatch(*fields)
        except (Exception, asyncio.CancelledError) as error:
            self._log(actor, "credential_use", target_scope=actor, decision="deny")
            if isinstance(error, asyncio.CancelledError):
                raise
            raise PermissionDeniedError(message="credential execution denied") from None
        self._log(actor, "credential_use", target_scope=actor)

    def _agent_view(self, kind, scope, revision, levels, security, load):
        if not isinstance(security, RequestSecurityContext):
            raise AuthenticationError("agent authentication required")
        actor = security.auth.actor
        try:
            policy = self._agent_view_ports.read_policy
            unavailable = "agent original access unavailable"
            if self._privacy is None or policy is None:
                raise PermissionDeniedError(message=unavailable)
            if not _exact_type(levels, frozenset) or not levels or levels - {"S2", "S3"}:
                raise PermissionDeniedError(message=unavailable)
            if not _exact_type(revision, str) or not revision:
                raise PermissionDeniedError(message=unavailable)
            unit, current = load()
            if (
                unit.scope != scope or unit.lifecycle is not LifecycleState.ACTIVE
                or current != revision
            ):
                raise PermissionDeniedError(message="agent memory snapshot unavailable")
            allowed = policy(security, scope)
            if not _exact_type(allowed, frozenset) or not levels <= allowed:
                raise PermissionDeniedError(message="agent disclosure denied")
            result = self._privacy.render_agent(
                unit, levels,
                protect_credentials=self._agent_view_ports.claim_credential is not None,
            )
        except Exception:
            self._log(actor, kind, target_scope=scope, decision="deny")
            raise
        self._log(actor, kind, target_scope=scope, detail={
            "levels": ",".join(sorted(levels)), "revision": revision,
        })
        return result

    def read_agent_original(
        self, unit_id: str, scope: Scope, *, revision: str, levels: frozenset[str],
        security: RequestSecurityContext,
    ) -> str:
        def load():
            unit = self.get(unit_id, scope, security=security)
            if unit.id != unit_id:
                raise PermissionDeniedError(message="agent memory snapshot unavailable")
            return unit, unit.system_metadata.get("privacy_revision")

        return self._agent_view("agent_disclosure", scope, revision, levels, security, load)

    def _summary_snapshot(self, context, filename, security):
        scope = context.scope
        if (
            filename not in {profile_document.BASENAME, profile_document.LONG_TERM_BASENAME}
            or "collective_target" in context.extensions
        ):
            raise PermissionDeniedError(message="summary disclosure unavailable")
        current = self.read_md_file(context, filename, whole_document=True, security=security)
        if filename == profile_document.BASENAME:
            relative = profile_document.relative_path(scope)
        else:
            project = context.extensions.get(COORDS_KEY, {}).get("project", "")
            relative = profile_document.long_term_path(
                MarkdownStore.resolve_md_path("MEMORY.md", project),
            )
        unit = profile_document.summary_unit(scope, relative, current["body"])
        return unit, current["revision"]

    def get_agent_artifact(
        self, context: Context, kind: str, name: str, *, security: RequestSecurityContext,
    ) -> tuple[MemoryUnit, str] | None:
        if not isinstance(security, RequestSecurityContext):
            raise AuthenticationError("agent authentication required")
        if self._privacy is None or "collective_target" in context.extensions:
            raise PermissionDeniedError(message="agent artifact unavailable")
        scope = context.scope
        if kind == "summary":
            if not self._document_mode:
                return None
            try:
                unit, revision = self._summary_snapshot(context, name, security)
            except UnsupportedCapabilityError:
                return None
        elif kind == "skill":
            self._authorize(security, scope, Action.READ, "get")
            unit = self._agent_skills and self._agent_skills.current(scope, name)
            if unit is None:
                return None
            revision = hashlib.sha256(unit.content.encode()).hexdigest()
        else:
            raise PermissionDeniedError(message="unknown agent artifact")
        if not unit.content.strip() or not revision:
            return None
        # A skill path alone does not establish ownership. Require the exact signed
        # snapshot in this Scope before releasing even the masked document.
        self._privacy.refresh_revision(unit)
        if not unit.system_metadata.get("privacy_revision"):
            return None
        self._privacy.validate_existing(unit)
        return unit, revision

    def _read_artifact(self, context, kind, name, revision, levels, security):
        def load():
            current = self.get_agent_artifact(context, kind, name, security=security)
            if current is None:
                raise PermissionDeniedError(message="agent artifact unavailable")
            return current

        return self._agent_view(
            "agent_" + kind, context.scope, revision, levels, security, load,
        )

    def read_agent_summary(
        self, context: Context, filename: str, *, revision: str, levels: frozenset[str],
        security: RequestSecurityContext,
    ) -> str:
        return self._read_artifact(context, "summary", filename, revision, levels, security)

    def read_agent_skill(
        self, name: str, scope: Scope, *, revision: str, levels: frozenset[str],
        security: RequestSecurityContext,
    ) -> str:
        return self._read_artifact(Context(scope=scope), "skill", name, revision, levels, security)
